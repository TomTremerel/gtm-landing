from typing import Any

import pytest

import landing_pipeline
from landing_pipeline import JobRequest, Pipeline, Settings
from tests.landing_fakes import JOB_ID, FakeLLM, FakeStore, research_json, valid_html

SETTINGS = Settings(
    openrouter_key="k", openrouter_base_url="https://or.test", screenshot_key="s",
    cta_email="me@x.co", author_name="Tom", page_base_url="https://pages.test/",
)


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def pages(domain: str) -> dict[str, str]:
        return {f"https://{domain}": "<p>home</p>"}

    async def none(*_: Any, **__: Any) -> None:
        return None

    async def no_images(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(landing_pipeline, "fetch_employer_pages", pages)
    monkeypatch.setattr(landing_pipeline, "find_logo", none)
    monkeypatch.setattr(landing_pipeline, "find_images", no_images)


def _pipeline(store: FakeStore, llm: FakeLLM, monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    pipeline = Pipeline(store, SETTINGS, llm)  # type: ignore[arg-type]

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, Any]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    async def research(request: JobRequest, pages: dict[str, str]) -> dict[str, Any]:
        return research_json()

    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)
    return pipeline


async def test_job_goes_through_every_status_and_ends_ready(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    store, request = FakeStore(), JobRequest(domain="acme.fr", language="fr")
    pipeline = _pipeline(store, FakeLLM(valid_html()), monkeypatch)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)

    assert store.statuses == ["capturing", "coding", "researching", "ready"]
    assert store.templates[0]["html"] == valid_html() and store.content["company_name"]["value"] == "Acme"
    assert store.jobs[JOB_ID]["cta_label"] == "Répondre à Tom"
    # The mailto is rebuilt once the company name is known.
    assert "votre%20proposition%20pour%20Acme" in store.jobs[JOB_ID]["cta_url"]


async def test_a_failure_marks_the_job_failed_with_the_reason(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    store, request = FakeStore(), JobRequest(domain="acme.fr")
    pipeline = _pipeline(store, FakeLLM("<p>no slots</p>", "<p>still none</p>"), monkeypatch)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)

    assert store.jobs[job_id]["status"] == "failed" and "invalid template" in store.jobs[job_id]["error"]
    assert not store.content


async def test_retouch_adds_a_template_version_and_keeps_the_job_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    await store.create_job(domain="acme.fr")
    await store.save_template(JOB_ID, html=valid_html(), model="m", validation_errors=[])
    retouched = valid_html().replace("<body>", '<body class="rounded">')
    pipeline = _pipeline(store, FakeLLM(retouched), monkeypatch)
    await pipeline.retouch(JOB_ID, "rounder corners")

    assert [t["version"] for t in store.templates] == [1, 2] and store.templates[-1]["html"] == retouched
    assert store.jobs[JOB_ID]["status"] == "ready" and store.jobs[JOB_ID]["error"] is None


async def test_failed_retouch_keeps_the_previous_template_and_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    await store.create_job(domain="acme.fr")
    await store.save_template(JOB_ID, html=valid_html(), model="m", validation_errors=[])
    pipeline = _pipeline(store, FakeLLM("<p>x</p>", "<p>y</p>"), monkeypatch)
    await pipeline.retouch(JOB_ID, "rounder corners")

    assert len(store.templates) == 1
    assert store.jobs[JOB_ID]["status"] == "ready" and "retouch failed" in store.jobs[JOB_ID]["error"]
