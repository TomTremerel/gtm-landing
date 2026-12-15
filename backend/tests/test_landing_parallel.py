import asyncio
from typing import Any

import pytest

import landing_pipeline
from landing_pipeline import JobRequest, Pipeline
from landing_usage import Usage
from tests.landing_fakes import FakeLLM, FakeStore, research_json, valid_html
from tests.test_landing_pipeline import SETTINGS


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def pages(domain: str) -> dict[str, str]:
        return {f"https://{domain}": "<p>home</p>"}

    async def no_images(*_: object, **__: object) -> list[str]:
        return []

    async def none(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(landing_pipeline, "fetch_employer_pages", pages)
    monkeypatch.setattr(landing_pipeline, "find_images", no_images)
    monkeypatch.setattr(landing_pipeline, "find_logo", none)


class SignalLLM(FakeLLM):
    """A model call that tells the test it has started, then either answers or never does."""

    def __init__(self, *htmls: str, block: bool = False) -> None:
        super().__init__(*htmls)
        self.started = asyncio.Event()
        self.block = block
        self.cancelled = False

    async def _create(self, **kwargs: Any) -> Any:
        self.started.set()
        if self.block:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return await super()._create(**kwargs)


def _wire(pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch, research: Any) -> None:
    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, Any]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)


@pytest.mark.asyncio
async def test_research_and_template_run_at_the_same_time(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    llm = SignalLLM(valid_html())
    store, request = FakeStore(), JobRequest(domain="acme.fr")
    pipeline = Pipeline(store, SETTINGS, llm)  # type: ignore[arg-type]

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: Any = None, usage: Any = None) -> dict[str, Any]:
        # Sequential code would never get here before the template finished: it would wait forever.
        await asyncio.wait_for(llm.started.wait(), timeout=3)
        return research_json()

    _wire(pipeline, monkeypatch, research)
    job_id = await pipeline.create(request)
    await asyncio.wait_for(pipeline.run(job_id, request), timeout=10)
    assert store.jobs[job_id]["status"] == "ready" and store.error_free(job_id)
    assert store.templates and store.content["company_name"]["value"] == "Acme"


@pytest.mark.asyncio
async def test_status_says_researching_when_only_the_research_is_left(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    store, request = FakeStore(), JobRequest(domain="acme.fr")
    pipeline = Pipeline(store, SETTINGS, FakeLLM(valid_html()))  # type: ignore[arg-type]

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: Any = None, usage: Any = None) -> dict[str, Any]:
        await release.wait()
        return research_json()

    _wire(pipeline, monkeypatch, research)
    job_id = await pipeline.create(request)
    task = asyncio.ensure_future(pipeline.run(job_id, request))
    for _ in range(200):
        if store.jobs[job_id]["status"] == "researching":
            break
        await asyncio.sleep(0.01)
    assert store.jobs[job_id]["status"] == "researching" and store.templates  # the template is done, the research is not
    release.set()
    await asyncio.wait_for(task, timeout=10)
    assert store.jobs[job_id]["status"] == "ready"


@pytest.mark.asyncio
async def test_a_failing_research_cancels_the_template_and_reports_its_own_error(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    llm = SignalLLM(block=True)
    store, request = FakeStore(), JobRequest(domain="acme.fr")
    pipeline = Pipeline(store, SETTINGS, llm)  # type: ignore[arg-type]

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: Any = None, usage: Any = None) -> dict[str, Any]:
        await asyncio.wait_for(llm.started.wait(), timeout=3)  # both are running
        usage.add({"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.01})
        raise RuntimeError("research boom")

    _wire(pipeline, monkeypatch, research)
    job_id = await pipeline.create(request)
    await asyncio.wait_for(pipeline.run(job_id, request), timeout=10)
    assert store.jobs[job_id]["status"] == "failed" and store.jobs[job_id]["error"] == "research boom"
    assert llm.cancelled and not store.templates  # the template call was stopped instead of left running
    assert "usage_log" in store.content  # what the research spent before failing is still recorded


@pytest.mark.asyncio
async def test_a_failing_template_cancels_the_research(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    started, cancelled = asyncio.Event(), []
    store, request = FakeStore(), JobRequest(domain="acme.fr")
    pipeline = Pipeline(store, SETTINGS, FakeLLM("<p>x</p>", "<p>y</p>"))  # type: ignore[arg-type]

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: Any = None, usage: Any = None) -> dict[str, Any]:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return research_json()

    _wire(pipeline, monkeypatch, research)
    job_id = await pipeline.create(request)
    await asyncio.wait_for(pipeline.run(job_id, request), timeout=10)
    assert store.jobs[job_id]["status"] == "failed" and "invalid template" in store.jobs[job_id]["error"]
    assert started.is_set() and cancelled == [True]


@pytest.mark.asyncio
async def test_usage_entries_written_at_the_same_time_are_all_kept() -> None:
    class RacyStore(FakeStore):
        async def add_usage(self, job_id: str, entry: dict[str, Any]) -> None:
            before = self.content.get("usage_log", {}).get("value")
            await asyncio.sleep(0.01)  # a real database round trip between the read and the write
            self.content["usage_log"] = {"slot": "usage_log", "value": __import__("landing_usage").append_entry(before, entry)}

    store = RacyStore()
    pipeline = Pipeline(store, SETTINGS, FakeLLM())  # type: ignore[arg-type]
    await asyncio.gather(
        pipeline.record_usage("22222222-2222-2222-2222-222222222222", "template", "m", Usage(10, 5, 0.1)),
        pipeline.record_usage("22222222-2222-2222-2222-222222222222", "research", "g", Usage(20, 5, 0.2)),
    )
    from landing_usage import parse_log

    assert sorted(e["step"] for e in parse_log(store.content["usage_log"]["value"])) == ["research", "template"]
