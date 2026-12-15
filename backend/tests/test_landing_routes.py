from typing import Any

import pytest
from fastapi.testclient import TestClient

from landing_app import create_app
from landing_pipeline import JobRequest, Pipeline
from routes import landing as routes
from tests.landing_fakes import JOB_ID, FakeStore, valid_html
from tests.test_landing_pipeline import SETTINGS

KEY = {"X-Admin-Key": "secret"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("LANDING_ADMIN_KEY", "secret")
    store = FakeStore()
    pipeline = Pipeline(store, SETTINGS, llm=object())  # type: ignore[arg-type]
    started: list[tuple[str, JobRequest]] = []
    monkeypatch.setattr(pipeline, "start", lambda job_id, request: started.append((job_id, request)))
    monkeypatch.setattr(pipeline, "start_retouch", lambda job_id, instruction: started.append((job_id, instruction)))  # type: ignore[arg-type]

    async def public(raw: str) -> str:
        return raw.removeprefix("https://").removeprefix("www.").split("/")[0]

    monkeypatch.setattr(routes, "_public_domain", public)
    with TestClient(create_app(pipeline)) as test_client:
        test_client.store, test_client.started = store, started  # type: ignore[attr-defined]
        yield test_client


def test_health_is_open_and_the_original_routes_do_not_exist(client: TestClient) -> None:
    assert client.get("/health").json() == {"ok": True}
    assert client.get("/").status_code == 404 and client.get("/api/screenshot").status_code == 404


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Key": "wrong"}])
def test_every_landing_route_needs_the_admin_key(client: TestClient, headers: dict[str, str]) -> None:
    for method, path in (("get", "/api/landing"), ("post", "/api/landing"), ("get", f"/api/landing/{JOB_ID}")):
        assert getattr(client, method)(path, headers=headers).status_code == 401


def test_without_a_configured_key_the_api_is_closed(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    monkeypatch.delenv("LANDING_ADMIN_KEY")
    assert client.get("/api/landing", headers=KEY).status_code == 503


def test_create_starts_a_job_and_returns_the_page_url(client: TestClient) -> None:
    response = client.post("/api/landing", headers=KEY, json={"domain": "https://www.combohr.com/fr", "language": "fr", "style": "outline"})
    assert response.status_code == 202
    assert response.json() == {"id": JOB_ID, "page_url": f"https://pages.test/{JOB_ID}", "status": "pending"}
    (job_id, request), = client.started  # type: ignore[attr-defined]
    assert request.domain == "combohr.com" and request.style == "outline" and request.language == "fr"


@pytest.mark.parametrize("body", [{"domain": "a.fr", "style": "magic"}, {"domain": "a.fr", "language": "de"}, {"domain": "a.fr", "job_posting_url": "javascript:x"}])
def test_create_rejects_bad_input(client: TestClient, body: dict[str, str]) -> None:
    assert client.post("/api/landing", headers=KEY, json=body).status_code == 422


async def test_public_domain_refuses_internal_hosts() -> None:
    from fastapi import HTTPException

    for host in ("localhost", "169.254.169.254", "10.0.0.1", "http://intranet", "a b.com"):
        with pytest.raises(HTTPException):
            await routes._public_domain(host)


def test_get_returns_status_template_meta_and_content_without_the_html(client: TestClient) -> None:
    store: FakeStore = client.store  # type: ignore[attr-defined]
    import asyncio

    async def seed() -> None:
        await store.create_job(domain="a.fr")
        await store.save_template(JOB_ID, html=valid_html(), model="m", validation_errors=[])
        await store.set_content_value(JOB_ID, "company_name", "Acme")

    asyncio.run(seed())
    body = client.get(f"/api/landing/{JOB_ID}", headers=KEY).json()
    assert body["template"] == {"version": 1, "model": "m", "validation_errors": []}
    assert "html" not in body["template"] and body["content"][0]["value"] == "Acme"
    assert client.get("/api/landing/not-a-uuid", headers=KEY).status_code == 404


def test_edit_content_only_accepts_known_slots_and_short_values(client: TestClient) -> None:
    import asyncio

    asyncio.run(client.store.create_job(domain="a.fr"))  # type: ignore[attr-defined]
    url = f"/api/landing/{JOB_ID}/content"
    assert client.patch(url, headers=KEY, json={"slot": "company_name", "value": "Acme"}).status_code == 200
    assert client.patch(url, headers=KEY, json={"slot": "cta_url", "value": "javascript:x"}).status_code == 422
    assert client.patch(url, headers=KEY, json={"slot": "icp_summary", "value": "x" * 141}).status_code == 422


def test_retouch_only_when_ready(client: TestClient) -> None:
    import asyncio

    store: FakeStore = client.store  # type: ignore[attr-defined]
    asyncio.run(store.create_job(domain="a.fr"))
    url = f"/api/landing/{JOB_ID}/retouch"
    assert client.post(url, headers=KEY, json={"instruction": "rounder buttons"}).status_code == 409
    store.jobs[JOB_ID]["status"] = "ready"
    assert client.post(url, headers=KEY, json={"instruction": "rounder buttons"}).status_code == 202
    assert client.started[-1] == (JOB_ID, "rounder buttons")  # type: ignore[attr-defined]


def test_admin_front_is_served_with_a_strict_csp_and_needs_no_key(client: TestClient) -> None:
    for path in ("/admin/", "/admin/admin.js", "/admin/admin.css"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert "'unsafe-inline'" not in response.headers["content-security-policy"]
        assert response.headers["cache-control"] == "no-store"
    assert "innerHTML" not in client.get("/admin/admin.js").text  # LLM output must stay text
    assert "content-security-policy" not in client.get("/health").headers


def test_meta_lists_editable_slots_with_limits_and_needs_the_key(client: TestClient) -> None:
    assert client.get("/api/landing/meta").status_code == 401
    body = client.get("/api/landing/meta", headers=KEY).json()
    limits = {s["slot"]: s["limit"] for s in body["slots"]}
    assert limits["icp_summary"] == 140 and "image_1_url" in limits and "cta_url" not in limits
    assert body["styles"] == ["screenshot", "outline"] and body["languages"] == ["fr", "en"]


def test_a_failing_stale_job_cleanup_does_not_stop_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()

    async def boom(older_than_minutes: int = 30) -> None:
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(store, "fail_stale_jobs", boom)
    with TestClient(create_app(Pipeline(store, SETTINGS, llm=object()))) as test_client:  # type: ignore[arg-type]
        assert test_client.get("/health").json() == {"ok": True}


def test_a_database_failure_answers_502_with_a_readable_message(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    from landing_store import StoreError

    async def down(limit: int = 50) -> list[dict[str, Any]]:
        raise StoreError("GET /lp_jobs -> 526: <html>cloudflare</html>")

    monkeypatch.setattr(client.store, "list_jobs", down)  # type: ignore[attr-defined]
    response = client.get("/api/landing", headers=KEY)
    assert response.status_code == 502 and "cloudflare" not in response.text and "database is not responding" in response.json()["detail"]


def _seed_job(client: TestClient) -> None:
    import asyncio

    asyncio.run(client.store.create_job(domain="a.fr"))  # type: ignore[attr-defined]


@pytest.mark.parametrize("which", ["original", "generated"])
def test_capture_routes_need_the_key_and_a_known_job(client: TestClient, which: str) -> None:
    assert client.get(f"/api/landing/{JOB_ID}/capture/{which}").status_code == 401
    assert client.get(f"/api/landing/{JOB_ID}/capture/{which}", headers=KEY).status_code == 404


def _capture_stub(monkeypatch: pytest.MonkeyPatch, fail_first: bool = False) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []

    async def capture(url: str, key: str, *, quality: str = "85") -> bytes:
        calls.append((url, key, quality))
        if fail_first and len(calls) == 1:
            raise routes.CaptureError("blocked")
        return b"\xff\xd8jpeg" + str(len(calls)).encode()

    monkeypatch.setattr(routes, "capture_url_bytes", capture)
    return calls


def test_a_capture_is_taken_once_stored_and_then_served_from_the_cache(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _seed_job(client)
    calls = _capture_stub(monkeypatch)
    first = client.get(f"/api/landing/{JOB_ID}/capture/original", headers=KEY)
    again = client.get(f"/api/landing/{JOB_ID}/capture/original", headers=KEY)
    assert first.status_code == 200 and first.headers["content-type"] == "image/jpeg" and first.content == again.content
    assert len(calls) == 1 and calls[0] == ("https://a.fr", "s", "70")  # the second view cost nothing
    assert client.store.captures["original/a.fr.jpg"] == first.content  # type: ignore[attr-defined]
    refreshed = client.get(f"/api/landing/{JOB_ID}/capture/original?refresh=true", headers=KEY)
    assert len(calls) == 2 and refreshed.content != first.content


def test_the_generated_capture_needs_a_ready_page_and_targets_the_public_url(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _seed_job(client)
    calls = _capture_stub(monkeypatch)
    assert client.get(f"/api/landing/{JOB_ID}/capture/generated", headers=KEY).status_code == 409
    client.store.jobs[JOB_ID]["status"] = "ready"  # type: ignore[attr-defined]
    assert client.get(f"/api/landing/{JOB_ID}/capture/generated", headers=KEY).status_code == 200
    target = calls[0][0]
    assert target.startswith(f"https://pages.test/{JOB_ID}?v=") and f"generated/{JOB_ID}.jpg" in client.store.captures  # type: ignore[attr-defined]
    assert client.get(f"/api/landing/{JOB_ID}/capture/nope", headers=KEY).status_code == 404


def test_capture_is_unavailable_without_a_key_but_a_stored_one_is_still_served(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    import dataclasses

    _seed_job(client)
    client.store.captures["original/a.fr.jpg"] = b"stored"  # type: ignore[attr-defined]
    pipeline = client.app.state.pipeline  # type: ignore[attr-defined]
    pipeline.settings = dataclasses.replace(pipeline.settings, screenshot_key="")
    assert client.get(f"/api/landing/{JOB_ID}/capture/original", headers=KEY).content == b"stored"
    response = client.get(f"/api/landing/{JOB_ID}/capture/original?refresh=true", headers=KEY)
    assert response.status_code == 503 and "SCREENSHOTONE_ACCESS_KEY" in response.json()["detail"]


def test_a_failed_capture_is_a_502_and_stores_nothing(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _seed_job(client)
    _capture_stub(monkeypatch, fail_first=True)
    blocked = client.get(f"/api/landing/{JOB_ID}/capture/original", headers=KEY)
    assert blocked.status_code == 502 and "may block" in blocked.json()["detail"] and not client.store.captures  # type: ignore[attr-defined]
    assert client.get(f"/api/landing/{JOB_ID}/capture/original", headers=KEY).status_code == 200  # a later try works


def test_admin_csp_frames_only_the_site_serving_the_pages_and_lets_capture_blobs_show(client: TestClient) -> None:
    csp = client.get("/admin/").headers["content-security-policy"]
    assert "img-src https: data: blob:" in csp and "frame-src https://pages.test;" in csp and "'unsafe-inline'" not in csp
    assert "frame-ancestors 'none'" in csp and "script-src 'self'" in csp


def test_contact_fields_are_editable_with_their_own_limits(client: TestClient) -> None:
    import asyncio

    asyncio.run(client.store.create_job(domain="a.fr"))  # type: ignore[attr-defined]
    url = f"/api/landing/{JOB_ID}/content"
    assert client.patch(url, headers=KEY, json={"slot": "lookalike_2_contact_name", "value": "Claire Martin"}).status_code == 200
    assert client.patch(url, headers=KEY, json={"slot": "lookalike_2_contact_name", "value": "x" * 61}).status_code == 422
    limits = {s["slot"]: s["limit"] for s in client.get("/api/landing/meta", headers=KEY).json()["slots"]}
    assert limits["lookalike_1_contact_linkedin"] == 300 and "lookalike_6_contact_name" not in limits


def test_the_agent_note_is_returned_apart_from_the_editable_content(client: TestClient) -> None:
    import asyncio

    store: FakeStore = client.store  # type: ignore[attr-defined]

    async def seed() -> None:
        await store.create_job(domain="a.fr")
        await store.set_content_value(JOB_ID, "company_name", "Acme")
        await store.set_agent_note(JOB_ID, "I could not find an image.")

    asyncio.run(seed())
    body = client.get(f"/api/landing/{JOB_ID}", headers=KEY).json()
    assert body["agent_note"] == "I could not find an image." and [r["slot"] for r in body["content"]] == ["company_name"]


def test_usage_is_returned_per_page_and_in_the_list_but_not_as_editable_content(client: TestClient) -> None:
    import asyncio

    from landing_usage import Usage, make_entry

    store: FakeStore = client.store  # type: ignore[attr-defined]

    async def seed() -> None:
        await store.create_job(domain="a.fr")
        await store.add_usage(JOB_ID, make_entry("template", model="m", usage=Usage(1000, 500, 0.10)))
        await store.add_usage(JOB_ID, make_entry("capture", units=1))

    asyncio.run(seed())
    body = client.get(f"/api/landing/{JOB_ID}", headers=KEY).json()
    assert body["usage"]["total_cost"] == 0.1 and body["usage"]["captures"] == 1 and len(body["usage"]["entries"]) == 2
    assert all(row["slot"] != "usage_log" for row in body["content"])
    listed = client.get("/api/landing", headers=KEY).json()[0]["usage"]
    assert listed["total_cost"] == 0.1 and "entries" not in listed


def test_a_new_capture_is_logged_as_a_unit_and_a_cached_one_is_not(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    from landing_usage import parse_log

    _seed_job(client)
    _capture_stub(monkeypatch)
    for _ in range(2):  # the second view is served from the cache
        assert client.get(f"/api/landing/{JOB_ID}/capture/original", headers=KEY).status_code == 200
    entries = parse_log(client.store.content["usage_log"]["value"])  # type: ignore[attr-defined]
    assert [(e["step"], e["units"]) for e in entries] == [("capture", 1)]


def test_the_extra_photo_slots_are_editable_https_urls_with_a_limit(client: TestClient) -> None:
    import asyncio

    asyncio.run(client.store.create_job(domain="a.fr"))  # type: ignore[attr-defined]
    url = f"/api/landing/{JOB_ID}/content"
    assert client.patch(url, headers=KEY, json={"slot": "image_10_url", "value": "https://cdn.co/a.jpg"}).status_code == 200
    assert client.patch(url, headers=KEY, json={"slot": "image_11_url", "value": "https://cdn.co/a.jpg"}).status_code == 422
    slots = {s["slot"] for s in client.get("/api/landing/meta", headers=KEY).json()["slots"]}
    assert {f"image_{n}_url" for n in range(1, 11)} <= slots


def test_the_photo_count_is_validated_and_reaches_the_job(client: TestClient) -> None:
    for bad in (-1, 11):
        assert client.post("/api/landing", headers=KEY, json={"domain": "acme.fr", "max_images": bad}).status_code == 422
    assert client.post("/api/landing", headers=KEY, json={"domain": "acme.fr", "max_images": 4}).status_code == 202
    assert client.started[-1][1].max_images == 4  # type: ignore[attr-defined]
    client.post("/api/landing", headers=KEY, json={"domain": "acme.fr"})
    assert client.started[-1][1].max_images == 10  # type: ignore[attr-defined]


def test_visits_are_in_the_page_detail_and_summarized_in_the_list(client: TestClient) -> None:
    import asyncio

    store: FakeStore = client.store  # type: ignore[attr-defined]
    asyncio.run(store.create_job(domain="a.fr"))
    store.visits = [{"id": "v1", "started_at": "2026-12-15T10:00:00Z", "seconds": 95, "city": "Paris", "country": "FR", "ip": "203.0.113.7"}]  # type: ignore[attr-defined]
    detail = client.get(f"/api/landing/{JOB_ID}", headers=KEY).json()
    assert detail["visits"][0]["city"] == "Paris" and detail["visits"][0]["seconds"] == 95
    assert client.get("/api/landing", headers=KEY).json()[0]["visits"] == {"visits": 1, "seconds": 95, "last_visit": "2026-12-15T10:00:00Z"}
