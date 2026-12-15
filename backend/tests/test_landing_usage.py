import json
from types import SimpleNamespace

import pytest

import landing_pipeline
from landing_template import generate_valid_html
from landing_usage import Usage, append_entry, make_entry, parse_log, summarize
from tests.landing_fakes import JOB_ID, FakeLLM, FakeStore, research_json, valid_html
from tests.test_landing_pipeline import SETTINGS, JobRequest, Pipeline


def test_usage_adds_tokens_and_the_dollar_cost_from_objects_and_dicts() -> None:
    usage = Usage()
    usage.add(SimpleNamespace(prompt_tokens=100, completion_tokens=40, cost=0.01))
    usage.add({"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.002})
    usage.add(None)
    assert (usage.input_tokens, usage.output_tokens) == (110, 45) and usage.cost == pytest.approx(0.012)
    unknown = Usage()
    unknown.add({"prompt_tokens": 3, "completion_tokens": 1})  # no cost reported: stays unknown, never guessed
    assert unknown.cost is None and unknown.input_tokens == 3


def test_log_is_damage_tolerant_capped_and_summarized() -> None:
    assert parse_log("not json") == [] and parse_log('{"a": 1}') == [] and parse_log(None) == []
    log = None
    for _ in range(250):
        log = append_entry(log, make_entry("capture", units=1))
    assert len(parse_log(log)) == 200
    entries = [
        make_entry("template", model="m", usage=Usage(1000, 500, 0.10)),
        make_entry("research", model="g", usage=Usage(200, 100, 0.25)),
        make_entry("capture", units=2),
        make_entry("contacts", units=3),
    ]
    total = summarize(entries)
    assert total["total_cost"] == pytest.approx(0.35) and total["cost_complete"] is True
    assert (total["input_tokens"], total["output_tokens"], total["captures"], total["contact_lookups"]) == (1200, 600, 2, 3)
    assert summarize([make_entry("template", usage=Usage(5, 5, None))])["cost_complete"] is False  # units never count as dollars


async def test_every_attempt_of_a_template_call_is_counted_including_the_repair() -> None:
    usage = Usage()
    llm = FakeLLM("<p>no slots</p>", valid_html(), usage=(1000, 200, 0.05))
    await generate_valid_html(llm, "m", [{"role": "user", "content": "x"}], usage=usage)
    assert (usage.input_tokens, usage.output_tokens) == (2000, 400) and usage.cost == pytest.approx(0.10)


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def pages(domain: str) -> dict[str, str]:
        return {f"https://{domain}": "<p>home</p>"}

    async def none(*_: object, **__: object) -> None:
        return None

    async def no_images(*_: object, **__: object) -> list[str]:
        return []

    monkeypatch.setattr(landing_pipeline, "fetch_employer_pages", pages)
    monkeypatch.setattr(landing_pipeline, "find_logo", none)
    monkeypatch.setattr(landing_pipeline, "find_images", no_images)


async def test_a_generation_logs_capture_template_and_research(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    store, request = FakeStore(), JobRequest(domain="acme.fr", language="fr")
    pipeline = Pipeline(store, SETTINGS, FakeLLM(valid_html(), usage=(3000, 900, 0.07)))  # type: ignore[arg-type]

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, object]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: object = None, usage: Usage | None = None) -> dict[str, object]:
        assert usage is not None
        usage.add({"prompt_tokens": 500, "completion_tokens": 200, "cost": 0.3})
        return research_json()

    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)
    entries = parse_log(store.content["usage_log"]["value"])
    # The research and the template run at the same time, so the order they finish in is not fixed.
    assert sorted((e["step"], e["units"] or 0) for e in entries) == [("capture", 1), ("research", 0), ("template", 0)]
    template = next(e for e in entries if e["step"] == "template")
    assert (template["input_tokens"], template["output_tokens"], template["cost"], template["model"]) == (3000, 900, 0.07, "anthropic/claude-sonnet-5.5")
    assert summarize(entries)["total_cost"] == pytest.approx(0.37)


async def test_a_failed_call_is_still_billed_and_a_logging_failure_never_fails_the_job(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    store, request = FakeStore(), JobRequest(domain="acme.fr", style="outline")
    pipeline = Pipeline(store, SETTINGS, FakeLLM("<p>x</p>", "<p>y</p>", usage=(100, 50, 0.01)))  # type: ignore[arg-type]

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, object]:
        return {"images": [], "page_outline": "o"}

    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)
    assert store.jobs[job_id]["status"] == "failed"  # both attempts were invalid
    entries = parse_log(store.content["usage_log"]["value"])
    assert [e["step"] for e in entries] == ["template"] and entries[0]["cost"] == pytest.approx(0.02)

    async def broken(job_id: str, entry: dict[str, object]) -> None:
        raise RuntimeError("database down")

    monkeypatch.setattr(store, "add_usage", broken)
    await pipeline.record_usage(JOB_ID, "template", "m", Usage(1, 1, 0.1))  # must not raise
