"""Researcher agent: Gemini through OpenRouter, with the openrouter:web_search server tool.

The prompt (prompts/researcher.md) defines the slots, the rules and the output JSON. What it
returns is untrusted: landing_content.build_content enforces the rules in code.
"""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Protocol

import httpx

from landing_usage import Usage

PROMPT_PATH = Path(__file__).parent / "prompts" / "researcher.md"
LANGUAGE_NAMES = {"fr": "French", "en": "English"}
MAX_PAGE_TEXT = 14_000
MAX_TOTAL_TEXT = 30_000


MAX_TOOL_TURNS = 10


class ResearchError(Exception):
    pass


class ContactFinder(Protocol):
    """A tool the researcher may call. `spec` is its OpenAI function definition, `run` executes one call."""

    spec: dict[str, Any]

    async def run(self, arguments: str) -> str: ...


def pages_to_text(pages: dict[str, str]) -> str:
    """Readable text of the employer's own pages, with image names (logo walls carry customer names)."""
    out = ""
    for url, html in pages.items():
        text = re.sub(r"<(script|style|svg)\b.*?</\1>", " ", html, flags=re.S | re.I)
        text = re.sub(r"<img[^>]*?(?:alt|src)=\"([^\"]*)\"[^>]*>", r" [img:\1] ", text)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))
        out += f"\n### {url}\n{text[:MAX_PAGE_TEXT]}"
    return out[:MAX_TOTAL_TEXT]


def build_research_messages(
    *, domain: str, today: date, language: str, job_posting_url: str | None, pages: dict[str, str]
) -> list[dict[str, str]]:
    job = job_posting_url or 'none (set job_posting_status to "not_found")'
    user = f"""domain: {domain}
today: {today.isoformat()}
job_posting_url: {job}
LANGUAGE: write every slot value and lookalike "why" in {LANGUAGE_NAMES.get(language, "English")}. Keep names, domains and verbatim evidence_quote in their original language.

Extra rules for this run:
- Lookalike candidates must match the ICP you derive: SAME COUNTRY/REGION as the company's customers (infer it from its customers and site language), company size inside the ICP size range, same sectors. Reject large national or international chains and any company with more than 5,000 employees. Prefer small and mid-size operators that are NOT famous.
- Find them with targeted searches (local trade press, regional business news, job postings for the buyer persona's roles, directories), not generic funding news.
- Every lookalike needs a dated signal (within the last 12 months) with its source URL and a verbatim evidence_quote. If you cannot support 5, return fewer. Never invent.
- known_customers: only companies named on the company's own pages, taken from the page text below.
- If you have the find_best_contact tool: once you have chosen your final lookalikes, call it once for each of them, with the company's web domain and the job titles of the persona that buys this product (most likely first, in the company's language). The page is filled from the tool's results by a program: do not copy contact details into your JSON and never invent a person.

Text of the company's own pages (raw, for known customers and ICP):
{pages_to_text(pages)}

Return ONLY the final JSON object, no prose, no markdown fence."""
    return [
        {"role": "system", "content": PROMPT_PATH.read_text()},
        {"role": "user", "content": user},
    ]


def parse_research_json(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ResearchError("the researcher returned no JSON")
    try:
        data = json.loads(match[0])
    except json.JSONDecodeError as error:
        raise ResearchError(f"the researcher returned invalid JSON: {error}") from error
    if not isinstance(data.get("slots"), list):
        raise ResearchError("the researcher JSON has no slots list")
    return data


async def run_research(
    *,
    domain: str,
    today: date,
    language: str,
    job_posting_url: str | None,
    pages: dict[str, str],
    api_key: str,
    base_url: str,
    model: str,
    max_searches: int = 30,
    contact_tool: ContactFinder | None = None,
    usage: Usage | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[str, Any], Usage]:
    """Run the researcher. Returns its JSON and the tokens and dollar cost OpenRouter reported (web search included).

    The web search is an OpenRouter server tool (run by OpenRouter, invisible here). `contact_tool` is a
    function tool: when the model calls it, this loop runs it and sends the result back.
    """
    tools: list[dict[str, Any]] = [
        {
            "type": "openrouter:web_search",
            "parameters": {"engine": "native", "max_results": 8, "max_total_results": max_searches, "search_context_size": "medium"},
        }
    ]
    if contact_tool is not None:
        tools.append(contact_tool.spec)
    messages: list[dict[str, Any]] = list(
        build_research_messages(domain=domain, today=today, language=language, job_posting_url=job_posting_url, pages=pages)
    )
    # The caller may pass its own accumulator so that the cost of a failed run is still known.
    usage = usage if usage is not None else Usage()
    async with httpx.AsyncClient(timeout=420, transport=transport) as client:
        for _ in range(MAX_TOOL_TURNS):
            response = await client.post(
                f"{base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": model, "messages": messages, "tools": tools, "max_tokens": 16000, "usage": {"include": True}},
            )
            if response.is_error:
                raise ResearchError(f"OpenRouter answered {response.status_code}: {response.text[:300]}")
            payload = response.json()
            usage.add(payload.get("usage"))
            message = payload["choices"][0]["message"]
            calls = message.get("tool_calls") or []
            if not calls:
                return parse_research_json(message.get("content") or ""), usage
            messages.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": calls})
            for call in calls:
                if contact_tool is not None and call["function"]["name"] == contact_tool.spec["function"]["name"]:
                    result = await contact_tool.run(call["function"]["arguments"])
                else:
                    result = json.dumps({"error": "unknown tool"})
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
    raise ResearchError("the researcher kept calling tools without answering")
