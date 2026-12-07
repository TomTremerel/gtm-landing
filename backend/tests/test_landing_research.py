import json
from datetime import date

import httpx
import pytest

from landing_research import ResearchError, build_research_messages, pages_to_text, parse_research_json, run_research


def test_pages_to_text_drops_scripts_and_keeps_image_names() -> None:
    text = pages_to_text({"https://a.co": '<script>x()</script><h1>Hello</h1><img src="/Cote-sushi.svg" alt="">'})
    assert "x()" not in text and "Hello" in text and "Cote-sushi.svg" in text


def test_messages_carry_language_and_the_researcher_prompt() -> None:
    system, user = build_research_messages(
        domain="acme.fr", today=date(2026, 12, 7), language="fr", job_posting_url=None, pages={}
    )
    assert "slots" in system["content"] and "French" in user["content"] and "not_found" in user["content"]


def test_parse_accepts_prose_around_the_json_and_rejects_garbage() -> None:
    assert parse_research_json('Here: {"slots": []} done')["slots"] == []
    for bad in ("no json", '{"slots": 3}', "{oops}"):
        with pytest.raises(ResearchError):
            parse_research_json(bad)


async def test_run_research_calls_openrouter_with_the_web_search_tool() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"slots": []}'}}], "usage": {"cost": 0.3}})

    raw, cost = await run_research(
        domain="acme.fr", today=date(2026, 12, 7), language="fr", job_posting_url=None, pages={},
        api_key="k", base_url="https://or.test/api/v1", model="google/gemini-3.8-flash",
        transport=httpx.MockTransport(handler),
    )
    body = json.loads(seen[0].content)
    assert raw == {"slots": []} and cost == 0.3
    assert body["tools"][0]["type"] == "openrouter:web_search" and seen[0].headers["Authorization"] == "Bearer k"


async def test_run_research_turns_an_http_error_into_research_error() -> None:
    with pytest.raises(ResearchError, match="402"):
        await run_research(
            domain="a.fr", today=date(2026, 12, 7), language="en", job_posting_url=None, pages={},
            api_key="k", base_url="https://or.test", model="m",
            transport=httpx.MockTransport(lambda r: httpx.Response(402, text="no credits")),
        )
