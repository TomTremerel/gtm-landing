"""Admin API for proposal pages. Every route needs the X-Admin-Key header."""

import asyncio
import hmac
import ipaddress
import os
import re
import socket
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from landing_original import inspect_original
from landing_pipeline import STYLES, JobRequest, Pipeline
from landing_template import CaptureError, capture_bytes
from prompts.landing import CONTACT_SLOTS, RESEARCH_SLOTS, SLOT_LIMITS

_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
# Slots an admin may edit by hand. The author, CTA and repo link live elsewhere.
EDITABLE_SLOTS = (*RESEARCH_SLOTS, *CONTACT_SLOTS, "logo_url", "image_1_url", "image_2_url", "repo_label", "repo_url")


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
    )
    job_id = await pipeline.create(request)
    pipeline.start(job_id, request)
    return {"id": job_id, "page_url": pipeline.page_url(job_id), "status": "pending"}


@router.get("")
async def list_pages(pipeline: Pipeline = Depends(pipeline_of)) -> list[dict[str, Any]]:
    return [_with_url(job, pipeline) for job in await pipeline.store.list_jobs()]


@router.get("/{job_id}")
async def get_page(job_id: str, pipeline: Pipeline = Depends(pipeline_of)) -> dict[str, Any]:
    job = await _job_or_404(job_id, pipeline)
    template = await pipeline.store.get_current_template(job_id)
    return {
        **_with_url(job, pipeline),
        "template": {k: template[k] for k in ("version", "model", "validation_errors")} if template else None,
        "content": await pipeline.store.get_content(job_id),
    }


async def _public_host(host: str) -> None:
    """SSRF guard for inspect_original: it expects ValueError, not an HTTP error."""
    try:
        await _public_domain(host)
    except HTTPException as error:
        raise ValueError(error.detail) from None


@router.get("/{job_id}/original")
async def original_site(job_id: str, pipeline: Pipeline = Depends(pipeline_of)) -> dict[str, Any]:
    """Whether the company's own site may be framed in the admin comparison."""
    job = await _job_or_404(job_id, pipeline)
    return await inspect_original(job["domain"], _public_host)


@router.get("/{job_id}/original.jpg")
async def original_screenshot(job_id: str, pipeline: Pipeline = Depends(pipeline_of)) -> Response:
    """On-demand capture of the company's own site (one ScreenshotOne credit per call, hence never automatic)."""
    job = await _job_or_404(job_id, pipeline)
    if not pipeline.settings.screenshot_key:
        raise HTTPException(503, "Capture indisponible : SCREENSHOTONE_ACCESS_KEY n'est pas configurée.")
    try:
        image = await capture_bytes(job["domain"], pipeline.settings.screenshot_key, quality="70")
    except CaptureError:
        raise HTTPException(502, "Le site bloque la capture automatique.") from None
    return Response(image, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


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
