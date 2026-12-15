"""Admin API for proposal pages. Every route needs the X-Admin-Key header."""

import asyncio
import hmac
import ipaddress
import os
import re
import time
import socket
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from landing_pipeline import STYLES, JobRequest, Pipeline
from landing_store import AGENT_NOTE_SLOT
from landing_usage import USAGE_SLOT, parse_log, summarize
from landing_template import CaptureError, capture_url_bytes
from prompts.landing import CONTACT_SLOTS, MAX_IMAGES, EXTRA_IMAGE_SLOTS, RESEARCH_SLOTS, SLOT_LIMITS

_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
# Slots an admin may edit by hand. The author, CTA and repo link live elsewhere.
EDITABLE_SLOTS = (*RESEARCH_SLOTS, *CONTACT_SLOTS, "logo_url", "image_1_url", "image_2_url", *EXTRA_IMAGE_SLOTS, "repo_label", "repo_url")


def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    expected = os.environ.get("LANDING_ADMIN_KEY", "")
    if not expected:
        raise HTTPException(503, "LANDING_ADMIN_KEY is not configured")  # fail closed
    if not x_admin_key or not hmac.compare_digest(x_admin_key, expected):
        raise HTTPException(401, "invalid admin key")


router = APIRouter(prefix="/api/landing", dependencies=[Depends(require_admin)])


def pipeline_of(request: Request) -> Pipeline:
    return request.app.state.pipeline


class CreateRequest(BaseModel):
    domain: str
    language: str = Field(default="fr", pattern="^(fr|en)$")
    style: str = "screenshot"
    job_posting_url: str | None = Field(default=None, pattern=r"^https://\S+$", max_length=500)
    screenshot_data_url: str | None = Field(default=None, pattern=r"^data:image/(jpeg|png|webp);base64,", max_length=12_000_000)
    author_name: str | None = Field(default=None, max_length=60)
    max_images: int = Field(default=MAX_IMAGES, ge=0, le=MAX_IMAGES)


class RetouchRequest(BaseModel):
    instruction: str = Field(min_length=3, max_length=1000)


class ContentEdit(BaseModel):
    slot: str
    value: str | None = Field(max_length=500)


async def _public_domain(raw: str) -> str:
    """Normalize to a bare host and refuse anything that does not resolve to a public address."""
    host = re.sub(r"^[a-z]+://", "", raw.strip().lower()).split("/")[0].removeprefix("www.")
    if not _DOMAIN_RE.match(host):
        raise HTTPException(422, "domain must be a public host name such as acme.com")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise HTTPException(422, f"{host} does not resolve") from None
    if not all(ipaddress.ip_address(info[4][0]).is_global for info in infos):
        raise HTTPException(422, f"{host} does not point to a public address")
    return host


def _with_url(job: dict[str, Any], pipeline: Pipeline) -> dict[str, Any]:
    return {**job, "page_url": pipeline.page_url(job["id"])}


@router.get("/meta")
async def meta() -> dict[str, Any]:
    """What the admin form needs to know: editable slots with their length limits, and the choices."""
    return {
        "slots": [{"slot": slot, "limit": SLOT_LIMITS.get(slot, 500)} for slot in EDITABLE_SLOTS],
        "styles": list(STYLES),
        "languages": ["fr", "en"],
    }


@router.post("", status_code=202)
async def create_page(body: CreateRequest, pipeline: Pipeline = Depends(pipeline_of)) -> dict[str, Any]:
    if body.style not in STYLES:
        raise HTTPException(422, f"style must be one of {STYLES}")
    request = JobRequest(
        domain=await _public_domain(body.domain),
        language=body.language,
        style=body.style,
        job_posting_url=body.job_posting_url,
        screenshot_data_url=body.screenshot_data_url,
        author_name=body.author_name,
        max_images=body.max_images,
    )
    job_id = await pipeline.create(request)
    pipeline.start(job_id, request)
    return {"id": job_id, "page_url": pipeline.page_url(job_id), "status": "pending"}


@router.get("")
async def list_pages(pipeline: Pipeline = Depends(pipeline_of)) -> list[dict[str, Any]]:
    usage = await pipeline.store.list_usage()
    visits = await pipeline.store.visit_totals()
    return [
        {**_with_url(job, pipeline), "visits": visits.get(job["id"], {"visits": 0, "seconds": 0, "last_visit": None}), "usage": {k: v for k, v in summarize(usage.get(job["id"], [])).items() if k != "entries"}}
        for job in await pipeline.store.list_jobs()
    ]


@router.get("/{job_id}")
async def get_page(job_id: str, pipeline: Pipeline = Depends(pipeline_of)) -> dict[str, Any]:
    job = await _job_or_404(job_id, pipeline)
    template = await pipeline.store.get_current_template(job_id)
    rows = await pipeline.store.get_content(job_id)
    return {
        **_with_url(job, pipeline),
        "template": {k: template[k] for k in ("version", "model", "validation_errors")} if template else None,
        "visits": await pipeline.store.list_visits(job_id),
        "agent_note": next((r["value"] for r in rows if r["slot"] == AGENT_NOTE_SLOT), None),
        "usage": summarize(parse_log(next((r["value"] for r in rows if r["slot"] == USAGE_SLOT), None))),
        "content": [r for r in rows if r["slot"] not in (AGENT_NOTE_SLOT, USAGE_SLOT)],
    }


@router.get("/{job_id}/capture/{which}")
async def capture(
    job_id: str, which: str, refresh: bool = False, pipeline: Pipeline = Depends(pipeline_of)
) -> Response:
    """Capture of the company's own site (`original`) or of the generated page (`generated`).

    A capture costs one ScreenshotOne credit, so it is stored once in Supabase Storage and served from there.
    `refresh=true` takes a new one. Shown by the admin from a blob, because an <img> cannot send the key header.
    """
    job = await _job_or_404(job_id, pipeline)
    if which not in ("original", "generated"):
        raise HTTPException(404, "unknown capture")
    if which == "generated" and job["status"] != "ready":
        raise HTTPException(409, "The page is not ready yet.")
    path = f"original/{job['domain']}.jpg" if which == "original" else f"generated/{job_id}.jpg"
    cached = None if refresh else await pipeline.store.get_capture(path)
    if cached is None:
        if not pipeline.settings.screenshot_key:
            raise HTTPException(503, "Screenshots are unavailable: SCREENSHOTONE_ACCESS_KEY is not configured.")
        # The ?v= makes Netlify serve the page fresh instead of its one-minute cached copy.
        target = f"https://{job['domain']}" if which == "original" else f"{pipeline.page_url(job_id)}?v={int(time.time())}"
        try:
            image = await capture_url_bytes(target, pipeline.settings.screenshot_key, quality="70")
        except CaptureError:
            raise HTTPException(502, "The screenshot failed (the site may block automatic screenshots).") from None
        await pipeline.store.put_capture(path, image)
        await pipeline.record_usage(job_id, "capture", units=1)
        cached = (image, None)
    image, taken_at = cached
    headers = {"Cache-Control": "private, no-cache"}
    if taken_at:
        headers["X-Captured-At"] = taken_at
    return Response(image, media_type="image/jpeg", headers=headers)


@router.patch("/{job_id}/content")
async def edit_content(job_id: str, body: ContentEdit, pipeline: Pipeline = Depends(pipeline_of)) -> dict[str, str]:
    await _job_or_404(job_id, pipeline)
    if body.slot not in EDITABLE_SLOTS:
        raise HTTPException(422, "this slot cannot be edited")
    value = (body.value or "").strip() or None
    if value and len(value) > SLOT_LIMITS.get(body.slot, 500):
        raise HTTPException(422, f"value is longer than {SLOT_LIMITS.get(body.slot, 500)} characters")
    await pipeline.store.set_content_value(job_id, body.slot, value)
    return {"status": "saved"}


@router.post("/{job_id}/retouch", status_code=202)
async def retouch_page(job_id: str, body: RetouchRequest, pipeline: Pipeline = Depends(pipeline_of)) -> dict[str, str]:
    job = await _job_or_404(job_id, pipeline)
    if job["status"] != "ready":
        raise HTTPException(409, f"the page is {job['status']}, wait until it is ready")
    pipeline.start_retouch(job_id, body.instruction)
    return {"status": "coding"}


async def _job_or_404(job_id: str, pipeline: Pipeline) -> dict[str, Any]:
    try:
        job = await pipeline.store.get_job(job_id)
    except ValueError:
        job = None
    if job is None:
        raise HTTPException(404, "unknown page")
    return job
