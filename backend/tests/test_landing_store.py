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


@pytest.mark.asyncio
async def test_ids_are_checked_before_reaching_a_query_string() -> None:
    store = _store(lambda r: httpx.Response(200, json=[]))
    for call in (store.get_job, store.get_content, store.get_current_template):
        with pytest.raises(ValueError):
            await call("x&select=*")
    with pytest.raises(ValueError):
        await store.set_content_value("../etc", "icp_summary", "v")


@pytest.mark.asyncio
async def test_update_job_only_touches_editable_fields() -> None:
    seen: list[httpx.Request] = []
    store = _store(lambda r: (seen.append(r), httpx.Response(204))[1])
    await store.update_job(JOB_ID, cta_url="mailto:a@b.co")
    assert seen[0].method == "PATCH" and json.loads(seen[0].content)["cta_url"] == "mailto:a@b.co"
    with pytest.raises(ValueError):
        await store.update_job(JOB_ID, status="ready")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_admin_edit_is_an_upsert_marked_as_admin() -> None:
    seen: list[httpx.Request] = []
    store = _store(lambda r: (seen.append(r), httpx.Response(201))[1])
    await store.set_content_value(JOB_ID, "icp_summary", "Mon texte")
    body = json.loads(seen[0].content)
    assert "on_conflict=job_id,slot" in str(seen[0].url) and body["research_model"] == "admin" and body["kind"] == "fact"
    await store.set_content_value(JOB_ID, "icp_summary", None)
    assert json.loads(seen[1].content)["kind"] == "unknown"


@pytest.mark.asyncio
async def test_stale_jobs_are_failed_with_a_cutoff_in_the_url() -> None:
    seen: list[httpx.Request] = []
    store = _store(lambda r: (seen.append(r), httpx.Response(204))[1])
    await store.fail_stale_jobs(30)
    url = str(seen[0].url)
    assert "status=in.(pending,capturing,coding,researching)" in url and "updated_at=lt." in url and "+" not in url.split("updated_at=")[1]


@pytest.mark.asyncio
async def test_captures_go_through_storage_and_a_missing_bucket_is_created_once() -> None:
    seen: list[tuple[str, str]] = []
    state = {"bucket": False}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/storage/v1/bucket":
            state["bucket"] = True
            return httpx.Response(200, json={"name": "lp-captures"})
        if request.method == "POST":
            return httpx.Response(200, json={}) if state["bucket"] else httpx.Response(404, json={"error": "Bucket not found"})
        return httpx.Response(200, content=b"img", headers={"last-modified": "Mon, 14 Dec 2026 21:00:00 GMT"}) if state["bucket"] else httpx.Response(400, json={"error": "Bucket not found"})

    store = LandingStore("https://p.supabase.co", "key", transport=httpx.MockTransport(handler))
    assert await store.get_capture("original/acme.fr.jpg") is None  # nothing cached yet (Storage answers 400)
    await store.put_capture("original/acme.fr.jpg", b"img")
    assert [m for m, _ in seen].count("POST") == 3 and ("POST", "/storage/v1/bucket") in seen
    assert await store.get_capture("original/acme.fr.jpg") == (b"img", "Mon, 14 Dec 2026 21:00:00 GMT")


@pytest.mark.asyncio
async def test_capture_paths_are_whitelisted() -> None:
    store = _store(lambda r: httpx.Response(200))
    for bad in ("../x.jpg", "original/a b.jpg", "other/acme.fr.jpg", "original/acme.fr.png", "generated/not-a-uuid.jpg"):
        with pytest.raises(ValueError):
            await store.get_capture(bad)
        with pytest.raises(ValueError):
            await store.put_capture(bad, b"x")


@pytest.mark.asyncio
async def test_visits_are_read_newest_first_and_a_missing_table_means_none() -> None:
    seen: list[httpx.Request] = []
    rows = [{"job_id": JOB_ID, "seconds": 30, "started_at": "2026-12-15T10:00:00Z"}, {"job_id": JOB_ID, "seconds": 12, "started_at": "2026-12-14T10:00:00Z"}]
    store = _store(lambda r: (seen.append(r), httpx.Response(200, json=rows))[1])
    assert (await store.visit_totals())[JOB_ID] == {"visits": 2, "seconds": 42, "last_visit": "2026-12-15T10:00:00Z"}
    assert len(await store.list_visits(JOB_ID)) == 2 and "order=started_at.desc" in str(seen[-1].url)
    missing = _store(lambda r: httpx.Response(404, json={"code": "PGRST205", "message": "Could not find the table"}))
    assert await missing.list_visits(JOB_ID) == [] and await missing.visit_totals() == {}
    with pytest.raises(ValueError):
        await store.list_visits("x&y")
