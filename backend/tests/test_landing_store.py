import json

import httpx
import pytest

from landing_store import LandingStore, StoreError

JOB_ID = "11111111-1111-1111-1111-111111111111"


def _store(handler) -> LandingStore:
    return LandingStore("https://x.supabase.co/", "key", transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_create_job_returns_id_and_sends_service_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json=[{"id": JOB_ID}])

    job_id = await _store(handler).create_job(
        domain="ramp.com", author_name="Tom", cta_label="Reply", cta_url="mailto:a@b.co"
    )
    assert job_id == JOB_ID
    assert seen[0].url == "https://x.supabase.co/rest/v1/lp_jobs"
    assert seen[0].headers["apikey"] == "key" and seen[0].headers["Authorization"] == "Bearer key"
    assert json.loads(seen[0].content)["domain"] == "ramp.com"


@pytest.mark.asyncio
async def test_set_status_rejects_unknown_status() -> None:
    with pytest.raises(ValueError):
        await _store(lambda r: httpx.Response(204)).set_status(JOB_ID, "done")


@pytest.mark.asyncio
async def test_save_template_bumps_version_and_demotes_previous() -> None:
    calls: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.content))
        if request.method == "GET":
            return httpx.Response(200, json=[{"version": 2}])
        return httpx.Response(204)

    version = await _store(handler).save_template(JOB_ID, html="<p/>", model="m", validation_errors=[])
    assert version == 3
    assert [c[0] for c in calls] == ["GET", "PATCH", "POST"]
    assert json.loads(calls[1][2]) == {"is_current": False}
    assert json.loads(calls[2][2])["version"] == 3 and json.loads(calls[2][2])["is_current"] is True


@pytest.mark.asyncio
async def test_save_content_upserts_every_slot() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201)

    slots = [
        {"slot": "company_name", "value": "Ramp", "kind": "fact", "confidence": "high", "source_urls": ["u"], "evidence_quote": "q"},
        {"slot": "icp_logic", "value": None, "kind": "unknown", "confidence": "low", "source_urls": [], "evidence_quote": None},
    ]
    await _store(handler).save_content(JOB_ID, slots, "haiku")
    assert seen[0].url.query == b"on_conflict=job_id,slot"
    body = json.loads(seen[0].content)
    assert [r["slot"] for r in body] == ["company_name", "icp_logic"]
    assert body[1]["value"] is None and body[0]["research_model"] == "haiku"


@pytest.mark.asyncio
async def test_http_error_carries_status_and_body() -> None:
    with pytest.raises(StoreError, match="401.*bad key"):
        await _store(lambda r: httpx.Response(401, text="bad key")).set_status(JOB_ID, "ready")
