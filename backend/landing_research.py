"""Researcher agent: Gemini through OpenRouter, with the openrouter:web_search server tool.

The prompt (prompts/researcher.md) defines the slots, the rules and the output JSON. What it
returns is untrusted: landing_content.build_content enforces the rules in code.
"""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import httpx

PROMPT_PATH = Path(__file__).parent / "prompts" / "researcher.md"
LANGUAGE_NAMES = {"fr": "French", "en": "English"}
MAX_PAGE_TEXT = 14_000
MAX_TOTAL_TEXT = 30_000


class ResearchError(Exception):
    pass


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
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[str, Any], float]:
    """Run the researcher. Returns its JSON and the cost reported by OpenRouter, in dollars."""
    body = {
        "model": model,
        "messages": build_research_messages(
            domain=domain, today=today, language=language, job_posting_url=job_posting_url, pages=pages
        ),
        "tools": [
            {
                "type": "openrouter:web_search",
                "parameters": {
                    "engine": "native",
                    "max_results": 8,
                    "max_total_results": max_searches,
                    "search_context_size": "medium",
                },
            }
        ],
        "max_tokens": 16000,
        "usage": {"include": True},
    }
    async with httpx.AsyncClient(timeout=420, transport=transport) as client:
        response = await client.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
        )
    if response.is_error:
        raise ResearchError(f"OpenRouter answered {response.status_code}: {response.text[:300]}")
    payload = response.json()
    content = (payload["choices"][0]["message"].get("content") or "")
    return parse_research_json(content), float((payload.get("usage") or {}).get("cost") or 0)
