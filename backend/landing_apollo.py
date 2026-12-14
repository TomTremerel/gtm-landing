"""Apollo contact lookup: the best person to reach at a company, without any way to reach them.

Only four public profile fields leave this module (name, job title, photo, LinkedIn URL). The
enrichment call never asks for emails or phone numbers, and the result is rebuilt from a
whitelist, so even a response that contains them cannot leak them into a page.

People Search costs no credit; the enrichment of the one chosen person may (see Apollo's API
pricing for the plan). `ContactTool` caps the number of enrichments per job.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from landing_content import _host
from prompts.landing import LOOKALIKE_COUNT

APOLLO_BASE = "https://api.apollo.io/api/v1"
CONTACT_PARTS = ("name", "title", "photo", "linkedin")
_LINKEDIN_RE = re.compile(r"^https://([a-z]{2,3}\.)?linkedin\.com/in/[^\s]+$", re.I)
# Words that make a title more senior, in French and English, for ranking search results.
_SENIORITY = ("chief", "head", "vp", "vice", "director", "directeur", "directrice", "responsable", "manager", "chef")

CONTACT_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "find_best_contact",
        "description": (
            "Find the best person to contact at a company, from Apollo: name, job title, photo and LinkedIn URL "
            "(never an email or a phone number). Call it once per lookalike company you keep, with its web domain "
            "and the job titles of the persona that buys this product, most likely first. Returns {found: false} "
            "when Apollo has nobody."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "company_domain": {"type": "string", "description": "Web domain of the company, e.g. acme.fr"},
                "titles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Job titles to look for, in the company's language, most likely first",
                },
            },
            "required": ["company_domain", "titles"],
        },
    },
}


@dataclass
class Contact:
    name: str
    title: str
    photo: str | None
    linkedin: str | None


def _title_rank(title: str, wanted: list[str]) -> tuple[int, int]:
    """Lower is better: position of the first wanted title it contains, then lack of seniority."""
    lowered = title.lower()
    match = next((i for i, w in enumerate(wanted) if w.lower() in lowered), len(wanted))
    return match, 0 if any(word in lowered for word in _SENIORITY) else 1


class ApolloClient:
    def __init__(self, api_key: str, transport: httpx.AsyncBaseTransport | None = None):
        self._client = httpx.AsyncClient(
            base_url=APOLLO_BASE, timeout=30, transport=transport, headers={"x-api-key": api_key}
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def find_best_contact(self, domain: str, titles: list[str]) -> Contact | None:
        host = _host(domain)
        found = await self._client.post(
            "/mixed_people/api_search",
            params={"person_titles[]": titles, "q_organization_domains_list[]": [host], "include_similar_titles": "true", "per_page": 10},
        )
        found.raise_for_status()
        people = [p for p in found.json().get("people", []) if p.get("id") and p.get("title")]
        if not people:
            return None
        best = min(people, key=lambda p: _title_rank(p["title"], titles))
        # No reveal_personal_emails / reveal_phone_number: only profile fields are requested.
        enriched = await self._client.post("/people/match", params={"id": best["id"]})
        enriched.raise_for_status()
        return _contact_from_person(enriched.json().get("person") or {}, host)


def _contact_from_person(person: dict[str, Any], expected_host: str) -> Contact | None:
    """Whitelist of public profile fields. Rejects a person whose employer is not the expected company."""
    organization_host = _host((person.get("organization") or {}).get("primary_domain") or "")
    if organization_host and organization_host != expected_host:
        return None
    name = (person.get("name") or " ".join(filter(None, [person.get("first_name"), person.get("last_name")]))).strip()
    title = (person.get("title") or "").strip()
    if not name or not title:
        return None
    photo = person.get("photo_url") or ""
    # Apollo returns LinkedIn profiles as http://: upgrade to https, which LinkedIn serves.
    linkedin = re.sub(r"^http://", "https://", person.get("linkedin_url") or "", flags=re.I)
    return Contact(
        name=name[:60],
        title=title[:80],
        photo=photo if photo.startswith("https://") else None,
        linkedin=linkedin if _LINKEDIN_RE.match(linkedin) else None,
    )


@dataclass
class ContactTool:
    """The researcher's find_best_contact tool. What it returns is kept by domain, so the page is
    filled from these results and never from what the model writes back."""

    client: ApolloClient
    spec: dict[str, Any] = field(default_factory=lambda: CONTACT_TOOL_SPEC)
    max_calls: int = LOOKALIKE_COUNT + 3
    found: dict[str, Contact] = field(default_factory=dict)
    calls: int = 0

    async def run(self, arguments: str) -> str:
        try:
            args = json.loads(arguments)
            domain, titles = _host(str(args["company_domain"])), [str(t) for t in args.get("titles", [])][:6]
        except (ValueError, KeyError, TypeError):
            return json.dumps({"found": False, "error": "invalid arguments"})
        if not domain or not titles:
            return json.dumps({"found": False, "error": "company_domain and titles are required"})
        if domain in self.found:
            return json.dumps({"found": True, **asdict(self.found[domain])})
        if self.calls >= self.max_calls:
            return json.dumps({"found": False, "error": "contact lookup limit reached"})
        self.calls += 1
        try:
            contact = await self.client.find_best_contact(domain, titles)
        except httpx.HTTPError as error:
            return json.dumps({"found": False, "error": f"Apollo error: {type(error).__name__}"})
        if contact is None:
            return json.dumps({"found": False})
        self.found[domain] = contact
        return json.dumps({"found": True, **asdict(contact)})


def contact_rows(content_slots: list[dict[str, Any]], found: dict[str, Contact]) -> list[dict[str, Any]]:
    """lp_content rows lookalike_N_contact_{name,title,photo,linkedin} for the lookalikes that were kept."""
    domains = {s["slot"]: s["value"] for s in content_slots if s["slot"].endswith("_domain") and s["value"]}
    rows: list[dict[str, Any]] = []
    for n in range(1, LOOKALIKE_COUNT + 1):
        contact = found.get(_host(domains.get(f"lookalike_{n}_domain") or ""))
        if contact is None:
            continue
        values = {"name": contact.name, "title": contact.title, "photo": contact.photo, "linkedin": contact.linkedin}
        rows += [
            {
                "slot": f"lookalike_{n}_contact_{part}",
                "value": value,
                "kind": "fact",
                "confidence": "medium",
                "source_urls": ["https://www.apollo.io"],
                "evidence_quote": None,
            }
            for part, value in values.items()
            if value
        ]
    return rows
