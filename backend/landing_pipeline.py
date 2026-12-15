"""One proposal page, end to end: reference, template, research, content, ready.

Jobs run inside the web process (asyncio background tasks) and report progress through
lp_jobs.status; landing_store.fail_stale_jobs cleans up the ones a restart interrupted.
"""

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from openai import AsyncOpenAI

from landing_apollo import ApolloClient, ContactTool, contact_rows
from landing_content import (
    MAX_CANDIDATES,
    measure_images,
    build_content,
    build_cta_mailto,
    fetch_design_tokens,
    fetch_employer_pages,
    find_images,
    find_logo,
    image_slots,
    logo_slot,
)
from landing_images import Assignment, ImageExplorer
from landing_research import run_research
from landing_snapshot import snapshot_outline
from landing_store import LandingStore
from landing_template import capture_slices, generate_template, retouch_template
from landing_usage import Usage, make_entry
from prompts.landing import IMAGE_SLOTS, MAX_IMAGES, MIN_IMAGES, ImageInfo

logger = logging.getLogger("landing")
STYLES = ("screenshot", "outline")
CTA_LABELS = {"fr": "Répondre à {author}", "en": "Reply to {author}"}


@dataclass
class Settings:
    openrouter_key: str
    openrouter_base_url: str
    screenshot_key: str
    cta_email: str
    author_name: str
    page_base_url: str
    template_model: str = "anthropic/claude-sonnet-5.5"
    research_model: str = "google/gemini-3.8-flash"
    # Optional: without it the researcher has no contact tool and the contact panels stay hidden.
    apollo_key: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            openrouter_key=os.environ["OPENAI_API_KEY"],
            openrouter_base_url=os.environ.get("OPENAI_BASE_URL", "https://openrouter.ai/api/v1"),
            screenshot_key=os.environ.get("SCREENSHOTONE_ACCESS_KEY", ""),
            cta_email=os.environ["CTA_EMAIL"],
            author_name=os.environ.get("AUTHOR_NAME", "Tom"),
            page_base_url=os.environ["PUBLIC_PAGE_BASE_URL"].rstrip("/"),
            template_model=os.environ.get("TEMPLATE_MODEL", "anthropic/claude-sonnet-5.5"),
            research_model=os.environ.get("RESEARCH_MODEL", "google/gemini-3.8-flash"),
            apollo_key=os.environ.get("APOLLO_API_KEY", ""),
        )


def _assignment_row(a: Assignment, domain: str) -> dict[str, Any]:
    source = a.page if a.page.startswith("https://") else f"https://{domain}{a.page if a.page.startswith('/') else '/' + a.page}"
    quote = " \u00b7 ".join(part for part in (f"{a.width}x{a.height}", a.reason) if part)
    return {"slot": a.slot, "value": a.url, "kind": "fact", "confidence": "medium", "source_urls": [source], "evidence_quote": quote}


@dataclass
class JobRequest:
    domain: str
    language: str = "fr"
    style: str = "screenshot"
    job_posting_url: str | None = None
    # A screenshot sent by the caller, for sites that block the capture service.
    screenshot_data_url: str | None = None
    author_name: str | None = None
    # How many photos of the company's site the page may use (0 = none, at most MAX_IMAGES).
    max_images: int = MAX_IMAGES


class Pipeline:
    def __init__(self, store: LandingStore, settings: Settings, llm: Any | None = None, max_parallel: int = 2):
        self.store = store
        self.settings = settings
        self.llm = llm or AsyncOpenAI(
            api_key=settings.openrouter_key, base_url=settings.openrouter_base_url, timeout=900
        )
        self._slots = asyncio.Semaphore(max_parallel)
        self._usage_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self.explorer_transport: Any | None = None  # tests only: the transport the explorer fetches pages with

    @staticmethod
    def image_tools_enabled() -> bool:
        """IMAGE_TOOLS=0 turns the image explorer tools off without a code change (default on)."""
        return os.environ.get("IMAGE_TOOLS", "1").strip() != "0"

    def make_explorer(
        self, domain: str, pages: dict[str, str], images: list[ImageInfo], slots: dict[int, str] | None = None
    ) -> ImageExplorer | None:
        """The image tools of one run, or None when they are off or cannot be built."""
        if not self.image_tools_enabled():
            return None
        try:
            return ImageExplorer(domain, pages=pages, initial_images=images, initial_slots=slots, transport=self.explorer_transport)
        except Exception:
            logger.exception("image explorer unavailable")
            return None

    def page_url(self, job_id: str) -> str:
        return f"{self.settings.page_base_url.rstrip('/')}/{job_id}"

    async def create(self, request: JobRequest) -> str:
        author = request.author_name or self.settings.author_name
        return await self.store.create_job(
            domain=request.domain,
            author_name=author,
            cta_label=CTA_LABELS.get(request.language, CTA_LABELS["en"]).format(author=author),
            cta_url=build_cta_mailto(self.settings.cta_email, None, author, request.language),
            job_posting_url=request.job_posting_url,
        )

    def start(self, job_id: str, request: JobRequest) -> None:
        self._spawn(self.run(job_id, request))

    def start_retouch(self, job_id: str, instruction: str) -> None:
        self._spawn(self.retouch(job_id, instruction))

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)  # keep a reference: a bare task can be garbage collected mid-run
        task.add_done_callback(self._tasks.discard)

    # --- steps (separate methods so tests can replace the network ones) ---

    async def reference_inputs(self, request: JobRequest, pages: dict[str, str]) -> dict[str, Any]:
        """The style reference given to the template model: screenshots + measured tokens, or a rendered outline."""
        if request.style == "outline":
            return {"images": [], "page_outline": await snapshot_outline(f"https://{request.domain}")}
        images = (
            [request.screenshot_data_url]
            if request.screenshot_data_url
            else await capture_slices(request.domain, self.settings.screenshot_key)
        )
        return {"images": images, "design_tokens": await fetch_design_tokens(request.domain, pages)}

    async def record_usage(
        self, job_id: str, step: str, model: str | None = None, usage: Usage | None = None, units: int | None = None
    ) -> None:
        """Log what a step cost. A logging failure must never fail the job, so it is only reported."""
        if usage is not None and not (usage.input_tokens or usage.output_tokens or usage.cost) and not units:
            return  # nothing was spent (the call failed before any token was billed)
        try:
            # The log is one row read then rewritten: the two parallel branches must not interleave.
            async with self._usage_lock:
                await self.store.add_usage(job_id, make_entry(step, model=model, usage=usage, units=units))
        except Exception:
            logger.exception("could not record %s usage for %s", step, job_id)

    async def research(
        self,
        request: JobRequest,
        pages: dict[str, str],
        contact_tool: ContactTool | None = None,
        usage: Usage | None = None,
    ) -> dict[str, Any]:
        raw, usage = await run_research(
            domain=request.domain,
            today=date.today(),
            language=request.language,
            job_posting_url=request.job_posting_url,
            pages=pages,
            api_key=self.settings.openrouter_key,
            base_url=self.settings.openrouter_base_url,
            model=self.settings.research_model,
            contact_tool=contact_tool,
            usage=usage,
        )
        logger.info("research %s cost $%.3f", request.domain, usage.cost or 0)
        return raw

    # --- jobs ---

    async def run(self, job_id: str, request: JobRequest) -> None:
        try:
            async with self._slots:
                await self._run(job_id, request)
        except Exception as error:
            while isinstance(error, BaseExceptionGroup) and error.exceptions:  # a TaskGroup wraps the real cause
                error = error.exceptions[0]
            logger.exception("job %s failed", job_id)
            await self.store.set_status(job_id, "failed", str(error)[:500])

    async def _run(self, job_id: str, request: JobRequest) -> None:
        await self.store.set_status(job_id, "capturing")
        pages = await fetch_employer_pages(request.domain)
        # The researcher only needs the employer's pages and the template only needs the style reference: they run
        # at the same time. The first failure cancels the other branch, so nothing keeps spending after a failure.
        async with asyncio.TaskGroup() as group:
            research = group.create_task(self._research_branch(job_id, request, pages))
            group.create_task(self._template_branch(job_id, request, pages, research))
        author = request.author_name or self.settings.author_name
        await self.store.update_job(
            job_id, cta_url=build_cta_mailto(self.settings.cta_email, research.result(), author, request.language)
        )
        await self.store.set_status(job_id, "ready")

    async def _template_branch(
        self, job_id: str, request: JobRequest, pages: dict[str, str], research: "asyncio.Task[str | None]"
    ) -> None:
        # Found before the template is written: a site with many photos gets a template that uses them all.
        # Measured too: small images and banners are dropped, and the template model sees the ones that remain.
        site_images: list[ImageInfo] = []
        if request.max_images:
            candidates = await find_images(request.domain, pages, MAX_CANDIDATES)
            site_images = (await measure_images(candidates))[: request.max_images]
        reference = await self.reference_inputs(request, pages)
        if request.style == "screenshot" and not request.screenshot_data_url:
            await self.record_usage(job_id, "capture", units=1)

        await self.store.set_status(job_id, "coding")
        usage = Usage()
        notes: dict[str, str] = {}  # the model's description of each photo, shown in the admin
        explorer = self.make_explorer(request.domain, pages, site_images) if request.max_images else None
        try:
            html = await generate_template(
                self.llm,
                self.settings.template_model,
                language=request.language,
                usage=usage,
                image_count=max(MIN_IMAGES, len(site_images)),
                image_infos=site_images,
                notes=notes,
                explorer=explorer,
                **reference,
            )
        finally:
            await self.record_usage(job_id, "template", self.settings.template_model, usage)
            await self._record_image_search(job_id, explorer)
        await self.store.save_template(job_id, html=html, model=self.settings.template_model, validation_errors=[])

        site = f"https://{request.domain}"
        rows = image_slots([i.url for i in site_images], site, notes, [i.size_text for i in site_images])
        rows = self._with_assignments(rows, explorer)
        if logo := await find_logo(request.domain, pages):
            rows.append(logo_slot(logo, site))
        if rows:
            await self.store.save_content(job_id, rows, "site")
        if not research.done():
            await self.store.set_status(job_id, "researching")  # only the research is left to wait for

    async def _record_image_search(self, job_id: str, explorer: ImageExplorer | None) -> None:
        if explorer is not None and explorer.tool_calls:
            try:
                await self.record_usage(job_id, "image_search", units=explorer.tool_calls)
            except Exception:
                logger.exception("job %s: image_search usage not recorded", job_id)

    @staticmethod
    def _with_assignments(rows: list[Any], explorer: ImageExplorer | None) -> list[Any]:
        """The photo rows, with the slots the image explorer assigned or replaced (source = the page, evidence = size and reason)."""
        if explorer is None or not explorer.assignments:
            return rows
        by_slot = {row["slot"]: row for row in rows}
        for slot, a in explorer.assignments.items():
            by_slot[slot] = _assignment_row(a, explorer.domain)
        return sorted(by_slot.values(), key=lambda row: int(re.sub(r"\D", "", row["slot"]) or 0))

    async def _retouch_explorer(self, job_id: str, domain: str, infos: dict[str, ImageInfo]) -> ImageExplorer | None:
        slots = {int(re.sub(r"\D", "", slot)): info.url for slot, info in infos.items()}
        return self.make_explorer(domain, {}, list(infos.values()), slots)

    async def _research_branch(self, job_id: str, request: JobRequest, pages: dict[str, str]) -> str | None:
        """Research the company and store its content. Returns the company name."""
        apollo = ApolloClient(self.settings.apollo_key) if self.settings.apollo_key else None
        contact_tool = ContactTool(apollo) if apollo else None
        usage = Usage()
        try:
            raw = await self.research(request, pages, contact_tool, usage)
        finally:
            await self.record_usage(job_id, "research", self.settings.research_model, usage)
            if contact_tool:
                await self.record_usage(job_id, "contacts", units=contact_tool.calls)
            if apollo:
                await apollo.aclose()
        content = build_content(raw, pages, date.today())
        if content.rejected or content.too_long:
            logger.info("job %s: rejected=%s too_long=%s", job_id, content.rejected, content.too_long)
        rows = [*content.slots, *(contact_rows(content.slots, contact_tool.found) if contact_tool else [])]
        await self.store.save_content(job_id, rows, self.settings.research_model)
        return next((s["value"] for s in content.slots if s["slot"] == "company_name"), None)

    async def _page_images(self, job_id: str, html: str, available: dict[str, bool]) -> dict[str, ImageInfo]:
        """Size and preview of the photos the page uses and has, for the retouch agent. Failures leave a photo out."""
        urls = {row["slot"]: row["value"] for row in await self.store.get_content(job_id) if row.get("value") and available.get(row["slot"])}
        used = [slot for slot in urls if slot.startswith("image_") and f"{{{{{slot}}}}}" in html][:MAX_IMAGES]
        infos = await measure_images([urls[slot] for slot in used])
        by_url = {info.url: info for info in infos}
        return {slot: by_url[urls[slot]] for slot in used if urls[slot] in by_url}

    async def retouch(self, job_id: str, instruction: str) -> None:
        """New template version from the current one, plus the agent's comment for the admin.

        On failure, or when the agent changes nothing, the page keeps serving the previous version.
        """
        try:
            async with self._slots:
                current = await self.store.get_current_template(job_id)
                if current is None:
                    raise ValueError("this job has no template to retouch")
                await self.store.set_status(job_id, "coding")
                filled = {row["slot"] for row in await self.store.get_content(job_id) if row.get("value")}
                available = {slot: slot in filled for slot in IMAGE_SLOTS}
                infos = await self._page_images(job_id, current["html"], available)
                usage = Usage()
                domain = (await self.store.get_job(job_id) or {}).get("domain") or ""
                explorer = await self._retouch_explorer(job_id, domain, infos) if domain else None
                try:
                    html, comment = await retouch_template(
                        self.llm, self.settings.template_model, current["html"], instruction, available, usage, infos, explorer
                    )
                finally:
                    await self.record_usage(job_id, "retouch", self.settings.template_model, usage)
                    await self._record_image_search(job_id, explorer)
                if explorer is not None and html.strip() != current["html"].strip():
                    used = [a for slot, a in explorer.assignments.items() if f"{{{{{slot}}}}}" in html]
                    if used:
                        await self.store.save_content(job_id, [_assignment_row(a, domain) for a in used], "site")
                if html.strip() != current["html"].strip():
                    await self.store.save_template(
                        job_id, html=html, model=self.settings.template_model, validation_errors=[]
                    )
                else:
                    comment = f"No changes were made. {comment}".strip()
                await self.store.set_agent_note(job_id, comment or "The agent left no comment.")
                await self.store.set_status(job_id, "ready")
        except Exception as error:
            logger.exception("retouch %s failed", job_id)
            await self.store.set_status(job_id, "ready", f"retouch failed: {str(error)[:400]}")
