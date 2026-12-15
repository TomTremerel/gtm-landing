from datetime import date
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

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: Any = None, usage: Any = None) -> dict[str, Any]:
        return research_json()

    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)
    return pipeline


async def test_job_goes_through_every_status_and_ends_ready(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    store, request = FakeStore(), JobRequest(domain="acme.fr", language="fr")
    pipeline = _pipeline(store, FakeLLM(valid_html()), monkeypatch)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)

    # Research and template run at the same time: "researching" only shows when the research is the one still running.
    assert store.statuses[0] == "capturing" and store.statuses[-1] == "ready" and "coding" in store.statuses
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
    assert not store.templates  # nothing was published; the research that had finished keeps its content


async def test_retouch_adds_a_template_version_and_keeps_the_job_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    await store.create_job(domain="acme.fr")
    await store.save_template(JOB_ID, html=valid_html(), model="m", validation_errors=[])
    retouched = valid_html().replace("<body>", '<body class="rounded">')
    pipeline = _pipeline(store, FakeLLM(retouched, comments=["Rounded corners."]), monkeypatch)
    await pipeline.retouch(JOB_ID, "rounder corners")

    assert [t["version"] for t in store.templates] == [1, 2] and store.templates[-1]["html"] == retouched
    assert store.content["agent_note"]["value"] == "Rounded corners."
    assert store.jobs[JOB_ID]["status"] == "ready" and store.jobs[JOB_ID]["error"] is None


async def test_failed_retouch_keeps_the_previous_template_and_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    await store.create_job(domain="acme.fr")
    await store.save_template(JOB_ID, html=valid_html(), model="m", validation_errors=[])
    pipeline = _pipeline(store, FakeLLM("<p>x</p>", "<p>y</p>"), monkeypatch)
    await pipeline.retouch(JOB_ID, "rounder corners")

    assert len(store.templates) == 1
    assert store.jobs[JOB_ID]["status"] == "ready" and "retouch failed" in store.jobs[JOB_ID]["error"]


class _ToolThatFindsClaire:
    """Stands in for ContactTool: records a contact the way the real tool does, when the researcher 'calls' it."""

    def __init__(self) -> None:
        from landing_apollo import Contact

        self.found = {"beta.fr": Contact("Claire Martin", "Directrice RH", "https://media.licdn.com/a.jpg", "https://www.linkedin.com/in/claire")}


async def test_contacts_found_by_the_tool_become_content_rows(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    store, request = FakeStore(), JobRequest(domain="acme.fr", language="fr")
    pipeline = Pipeline(store, Settings(**{**SETTINGS.__dict__, "apollo_key": "k"}), FakeLLM(valid_html()))  # type: ignore[arg-type]
    tool = _ToolThatFindsClaire()

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, Any]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: Any = None, usage: Any = None) -> dict[str, Any]:
        assert contact_tool is not None  # a key is configured: the researcher gets the tool
        contact_tool.found = tool.found
        raw = research_json()
        raw["lookalike_candidates"] = [
            {"name": "Beta", "domain": "beta.fr", "why": "Recrute", "signal_date": date.today().strftime("%Y-%m"), "source_urls": ["https://n/1"], "evidence_quote": "q"}
        ]
        return raw

    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)
    assert store.jobs[job_id]["status"] == "ready"
    assert store.content["lookalike_1_contact_name"]["value"] == "Claire Martin"
    assert store.content["lookalike_1_contact_linkedin"]["value"] == "https://www.linkedin.com/in/claire"
    assert not any("email" in slot or "phone" in slot for slot in store.content)


async def test_without_an_apollo_key_the_researcher_gets_no_tool_and_no_contact_rows(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    store, request = FakeStore(), JobRequest(domain="acme.fr")
    pipeline = Pipeline(store, SETTINGS, FakeLLM(valid_html()))  # type: ignore[arg-type]
    given: list[Any] = []

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, Any]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: Any = None, usage: Any = None) -> dict[str, Any]:
        given.append(contact_tool)
        return research_json()

    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)
    assert given == [None] and store.jobs[job_id]["status"] == "ready"
    assert not any("contact" in slot for slot in store.content)


async def test_a_retouch_that_changes_nothing_adds_no_version_and_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    await store.create_job(domain="acme.fr")
    await store.save_template(JOB_ID, html=valid_html(), model="m", validation_errors=[])
    pipeline = _pipeline(store, FakeLLM(valid_html(), comments=["No image is available for this page."]), monkeypatch)
    await pipeline.retouch(JOB_ID, "add images")

    assert len(store.templates) == 1 and store.jobs[JOB_ID]["status"] == "ready"
    note = store.content["agent_note"]["value"]
    assert note.startswith("No changes were made") and "No image is available" in note


async def test_the_agent_is_told_only_the_filled_image_slots_are_available(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    await store.create_job(domain="acme.fr")
    await store.save_template(JOB_ID, html=valid_html(), model="m", validation_errors=[])
    await store.set_content_value(JOB_ID, "image_1_url", "https://a.co/i.jpg")
    llm = FakeLLM(valid_html())
    await _pipeline(store, llm, monkeypatch).retouch(JOB_ID, "x" * 5)
    prompt = llm.calls[0][-1]["content"]
    assert "{{image_1_url}}: has an image" in prompt and "{{image_2_url}}: EMPTY for this page" in prompt
