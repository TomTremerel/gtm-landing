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
    assert response.status_code == 502 and "cloudflare" not in response.text and "base de données" in response.json()["detail"]


def _seed_job(client: TestClient) -> None:
    import asyncio

    asyncio.run(client.store.create_job(domain="a.fr"))  # type: ignore[attr-defined]


@pytest.mark.parametrize("suffix", ["original", "original.jpg"])
def test_original_routes_need_the_key_and_a_known_job(client: TestClient, suffix: str) -> None:
    assert client.get(f"/api/landing/{JOB_ID}/{suffix}").status_code == 401
    assert client.get(f"/api/landing/{JOB_ID}/{suffix}", headers=KEY).status_code == 404


def test_original_reports_whether_the_site_can_be_framed(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _seed_job(client)
    seen: list[str] = []

    async def inspect(domain: str, validate_host: Any) -> dict[str, Any]:
        seen.append(domain)
        return {"url": f"https://{domain}", "embeddable": False, "reason": "Le site interdit"}

    monkeypatch.setattr(routes, "inspect_original", inspect)
    response = client.get(f"/api/landing/{JOB_ID}/original", headers=KEY)
    assert response.json() == {"url": "https://a.fr", "embeddable": False, "reason": "Le site interdit"} and seen == ["a.fr"]


async def test_the_redirect_guard_turns_http_errors_into_value_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(raw: str) -> str:
        raise routes.HTTPException(422, "not public")

    monkeypatch.setattr(routes, "_public_domain", refuse)
    with pytest.raises(ValueError):
        await routes._public_host("internal.corp")


def test_screenshot_is_unavailable_without_a_key(client: TestClient) -> None:
    import dataclasses

    _seed_job(client)
    pipeline = client.app.state.pipeline  # type: ignore[attr-defined]
    pipeline.settings = dataclasses.replace(pipeline.settings, screenshot_key="")
    response = client.get(f"/api/landing/{JOB_ID}/original.jpg", headers=KEY)
    assert response.status_code == 503 and "SCREENSHOTONE_ACCESS_KEY" in response.json()["detail"]


def test_screenshot_failure_is_a_502_and_success_is_a_cacheable_jpeg(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    _seed_job(client)
    calls: list[tuple[str, str, str]] = []

    async def capture(domain: str, key: str, *, quality: str = "85") -> bytes:
        calls.append((domain, key, quality))
        if len(calls) == 1:
            raise routes.CaptureError("blocked")
        return b"\xff\xd8jpeg"

    monkeypatch.setattr(routes, "capture_bytes", capture)
    blocked = client.get(f"/api/landing/{JOB_ID}/original.jpg", headers=KEY)
    assert blocked.status_code == 502 and blocked.json()["detail"] == "Le site bloque la capture automatique."
    ok = client.get(f"/api/landing/{JOB_ID}/original.jpg", headers=KEY)
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/jpeg" and ok.content == b"\xff\xd8jpeg"
    assert ok.headers["cache-control"] == "private, max-age=3600"
    assert calls[-1] == ("a.fr", "s", "70")


def test_admin_csp_lets_the_screenshot_blob_show_without_opening_scripts(client: TestClient) -> None:
    csp = client.get("/admin/").headers["content-security-policy"]
    assert "img-src https: data: blob:" in csp and "frame-src https:" in csp and "'unsafe-inline'" not in csp


def test_contact_fields_are_editable_with_their_own_limits(client: TestClient) -> None:
    import asyncio

    asyncio.run(client.store.create_job(domain="a.fr"))  # type: ignore[attr-defined]
    url = f"/api/landing/{JOB_ID}/content"
    assert client.patch(url, headers=KEY, json={"slot": "lookalike_2_contact_name", "value": "Claire Martin"}).status_code == 200
    assert client.patch(url, headers=KEY, json={"slot": "lookalike_2_contact_name", "value": "x" * 61}).status_code == 422
    limits = {s["slot"]: s["limit"] for s in client.get("/api/landing/meta", headers=KEY).json()["slots"]}
    assert limits["lookalike_1_contact_linkedin"] == 300 and "lookalike_6_contact_name" not in limits
