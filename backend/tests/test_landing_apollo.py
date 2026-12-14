import json
from urllib.parse import parse_qs

import httpx
import pytest

from landing_apollo import ApolloClient, Contact, ContactTool, _contact_from_person, _title_rank, contact_rows

PERSON = {
    "id": "p1",
    "name": "Claire Martin",
    "first_name": "Claire",
    "last_name": "Martin",
    "title": "Directrice des Ressources Humaines",
    "photo_url": "https://media.licdn.com/dms/x.jpg",
    "linkedin_url": "https://www.linkedin.com/in/claire-martin",
    "organization": {"primary_domain": "acme.fr"},
    # None of these may ever leave the module:
    "email": "claire@acme.fr",
    "personal_emails": ["c@gmail.com"],
    "phone_numbers": [{"raw_number": "+33 1 23 45 67 89"}],
    "sanitized_phone": "+33123456789",
}


def _client(handler):  # type: ignore[no-untyped-def]
    return ApolloClient("key", transport=httpx.MockTransport(handler))


def _apollo(requests: list[httpx.Request], people=None, person=PERSON):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/mixed_people/api_search"):
            return httpx.Response(200, json={"people": people if people is not None else [{"id": "p1", "title": PERSON["title"]}]})
        return httpx.Response(200, json={"person": person})

    return _client(handler)


async def test_best_contact_uses_search_then_enrichment_without_revealing_anything() -> None:
    seen: list[httpx.Request] = []
    contact = await _apollo(seen).find_best_contact("https://www.acme.fr/", ["DRH", "Directrice des Ressources Humaines"])
    assert contact == Contact("Claire Martin", "Directrice des Ressources Humaines", PERSON["photo_url"], PERSON["linkedin_url"])
    search, enrich = seen
    assert search.headers["x-api-key"] == "key"
    query = parse_qs(search.url.query.decode())
    assert query["q_organization_domains_list[]"] == ["acme.fr"] and query["person_titles[]"] == ["DRH", "Directrice des Ressources Humaines"]
    assert "reveal_personal_emails" not in str(enrich.url) and "reveal_phone_number" not in str(enrich.url)
    assert parse_qs(enrich.url.query.decode())["id"] == ["p1"]


def test_nothing_but_the_four_profile_fields_leaves_the_module() -> None:
    contact = _contact_from_person(PERSON, "acme.fr")
    assert contact is not None
    dumped = json.dumps(contact.__dict__)
    for secret in ("claire@acme.fr", "gmail", "+33", "phone", "email"):
        assert secret not in dumped


@pytest.mark.parametrize(
    ("patch", "expected"),
    [
        ({"organization": {"primary_domain": "other.com"}}, None),  # wrong employer
        ({"title": ""}, None),
        ({"name": "", "first_name": "", "last_name": ""}, None),
        ({"photo_url": "http://insecure/x.jpg"}, "no-photo"),
        ({"linkedin_url": "https://evil.com/in/x"}, "no-linkedin"),
        ({"linkedin_url": "javascript:alert(1)"}, "no-linkedin"),
    ],
)
def test_unsafe_or_mismatched_data_is_dropped(patch: dict, expected: str | None) -> None:  # type: ignore[type-arg]
    contact = _contact_from_person({**PERSON, **patch}, "acme.fr")
    if expected is None:
        assert contact is None
    else:
        assert contact is not None
        assert (contact.photo is None) == (expected == "no-photo") and (contact.linkedin is None) == (expected == "no-linkedin")


def test_ranking_prefers_the_asked_title_then_seniority() -> None:
    wanted = ["Directeur RH", "Responsable paie"]
    ranked = sorted(["Assistante paie", "Responsable paie", "Directeur RH groupe", "Chargé RH"], key=lambda t: _title_rank(t, wanted))
    assert ranked[:2] == ["Directeur RH groupe", "Responsable paie"]


async def test_no_search_result_means_no_contact_and_no_enrichment_call() -> None:
    seen: list[httpx.Request] = []
    assert await _apollo(seen, people=[]).find_best_contact("acme.fr", ["DRH"]) is None
    assert len(seen) == 1


async def test_tool_keeps_results_by_domain_caps_calls_and_survives_apollo_errors() -> None:
    seen: list[httpx.Request] = []
    tool = ContactTool(_apollo(seen), max_calls=2)
    args = json.dumps({"company_domain": "acme.fr", "titles": ["DRH"]})
    first = json.loads(await tool.run(args))
    assert first["found"] and first["name"] == "Claire Martin" and "email" not in first
    await tool.run(args)  # same domain: answered from memory, no new Apollo call
    assert tool.calls == 1 and len(seen) == 2
    await tool.run(json.dumps({"company_domain": "b.fr", "titles": ["DRH"]}))
    assert json.loads(await tool.run(json.dumps({"company_domain": "c.fr", "titles": ["DRH"]})))["error"] == "contact lookup limit reached"
    broken = ContactTool(_client(lambda r: httpx.Response(500)))
    assert json.loads(await broken.run(args)) == {"found": False, "error": "Apollo error: HTTPStatusError"}
    for bad in ("not json", "{}", json.dumps({"company_domain": "a.fr", "titles": []})):
        assert json.loads(await ContactTool(_apollo([])).run(bad))["found"] is False


def test_contact_rows_follow_the_kept_lookalikes_only() -> None:
    slots = [{"slot": "lookalike_1_domain", "value": "acme.fr"}, {"slot": "lookalike_2_domain", "value": None}, {"slot": "lookalike_3_domain", "value": "beta.fr"}]
    found = {"acme.fr": Contact("Claire Martin", "DRH", None, "https://www.linkedin.com/in/c"), "gone.fr": Contact("X", "Y", None, None)}
    rows = contact_rows(slots, found)
    assert {r["slot"]: r["value"] for r in rows} == {
        "lookalike_1_contact_name": "Claire Martin",
        "lookalike_1_contact_title": "DRH",
        "lookalike_1_contact_linkedin": "https://www.linkedin.com/in/c",
    }
    assert all(r["source_urls"] == ["https://www.apollo.io"] for r in rows)


def test_apollo_http_linkedin_urls_are_upgraded_to_https() -> None:
    contact = _contact_from_person({**PERSON, "linkedin_url": "http://www.linkedin.com/in/spairet"}, "acme.fr")
    assert contact is not None and contact.linkedin == "https://www.linkedin.com/in/spairet"
