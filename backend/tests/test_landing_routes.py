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
