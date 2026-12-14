import re
from datetime import date
from pathlib import Path

import pytest

from landing_content import _mentions, build_content, normalize_confidence
from prompts.landing import (
    LOOKALIKE_COUNT,
    RESEARCH_SLOTS,
    SLOT_LIMITS,
)

TODAY = date(2026, 12, 6)
PAGES = {
    "https://acme.com": '<img src="/media/Eight-Sleep.svg"> Notion Shopify',
    "https://acme.com/customers": '<div style="mask:url(/media/Replit.abc.svg)"></div>',
}


def _slot(name: str, value: str | None, kind: str = "hypothesis", confidence: str = "medium", urls=("https://a",)):
    return {
        "slot": name,
        "value": value,
        "kind": kind,
        "confidence": confidence,
        "source_urls": list(urls) if value else [],
        "evidence_quote": "q" if value else None,
    }


def _cand(name: str, **over):
    base = {
        "name": name,
        "domain": f"{name.lower().replace(' ', '')}.com",
        "why": "Hiring a VP Finance",
        "signal_date": "2026-06",
        "source_urls": ["https://news/1"],
        "evidence_quote": "q",
    }
    base.update(over)
    return base


def _raw(candidates, **slot_values):
    slots = [_slot(n, v) for n, v in slot_values.items()]
    return {"domain": "acme.com", "slots": slots, "lookalike_candidates": candidates}


def _lookalike_names(result) -> list[str | None]:
    by = {s["slot"]: s for s in result.slots}
    return [by[f"lookalike_{n}_name"]["value"] for n in range(1, LOOKALIKE_COUNT + 1)]


def test_output_has_every_slot_in_order() -> None:
    result = build_content(_raw([]), PAGES, TODAY)
    assert [s["slot"] for s in result.slots] == list(RESEARCH_SLOTS)


def test_hypothesis_cannot_be_high_confidence() -> None:
    assert normalize_confidence(_slot("icp_logic", "x", confidence="high", urls=("a", "b")))["confidence"] == "medium"
    assert normalize_confidence(_slot("icp_logic", "x", confidence="high", urls=("a",)))["confidence"] == "low"
    fact = _slot("company_name", "Acme", kind="fact", confidence="high")
    assert normalize_confidence(fact)["confidence"] == "high"
    assert normalize_confidence({**fact, "evidence_quote": None})["confidence"] == "medium"


def test_over_long_value_is_dropped_and_reported() -> None:
    raw = _raw([], icp_summary="x" * (SLOT_LIMITS["icp_summary"] + 1))
    result = build_content(raw, PAGES, TODAY)
    assert result.too_long == ["icp_summary"]
    assert {s["slot"]: s for s in result.slots}["icp_summary"]["value"] is None


@pytest.mark.parametrize(
    ("cand", "reason"),
    [
        (_cand("Notion"), "appears on the employer's site"),
        (_cand("Eight Sleep"), "appears on the employer's site"),
        (_cand("Replit"), "appears on the employer's site"),
        (_cand("Zapier", signal_date="2025-11"), "older than 12 months"),
        (_cand("Zapier", signal_date="2027-01"), "future"),
        (_cand("Zapier", signal_date="last year"), "signal_date"),
        (_cand("Zapier", source_urls=[]), "no source"),
        (_cand("Zapier", why="x" * 111), "why too long"),
        (_cand("Acme Corp", domain="www.acme.com"), "employer"),
    ],
)
def test_invalid_candidates_are_rejected(cand, reason) -> None:
    result = build_content(_raw([cand]), PAGES, TODAY)
    assert _lookalike_names(result) == [None] * LOOKALIKE_COUNT
    assert reason in result.rejected[0]


def test_candidate_matching_a_known_customer_or_competitor_is_rejected() -> None:
    raw = _raw(
        [_cand("Globex"), _cand("Initech"), _cand("Hooli")],
        known_customers="Globex, Umbrella",
        competitor_1_name="Initech",
        competitor_1_domain="initech.io",
    )
    raw["lookalike_candidates"][2]["domain"] = "initech.io"
    result = build_content(raw, PAGES, TODAY)
    assert _lookalike_names(result) == [None] * LOOKALIKE_COUNT
    assert len(result.rejected) == 3


def test_first_five_valid_candidates_are_kept_in_order() -> None:
    names = ["Notion", "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Eta"]
    result = build_content(_raw([_cand(n) for n in names]), PAGES, TODAY)
    assert _lookalike_names(result) == ["Alpha", "Beta", "Gamma", "Delta", "Epsilon"]
    assert len(result.rejected) == 1


def test_fewer_valid_candidates_leave_empty_slots() -> None:
    result = build_content(_raw([_cand("Alpha")]), PAGES, TODAY)
    assert _lookalike_names(result) == ["Alpha", None, None, None, None]


def test_accepted_lookalike_is_a_hypothesis_with_its_own_sources() -> None:
    cand = _cand("Alpha", source_urls=["https://n/1", "https://n/2"], domain="https://www.Alpha.com/x")
    by = {s["slot"]: s for s in build_content(_raw([cand]), PAGES, TODAY).slots}
    assert by["lookalike_1_domain"]["value"] == "alpha.com"
    assert by["lookalike_1_why"]["kind"] == "hypothesis"
    assert by["lookalike_1_why"]["confidence"] == "medium"
    assert by["lookalike_1_why"]["source_urls"] == ["https://n/1", "https://n/2"]


def test_mentions_is_whole_word_and_matches_file_names() -> None:
    assert _mentions("logo: /media/eight_sleep.svg", "Eight Sleep")
    assert _mentions("shopify, notion", "Notion")
    assert not _mentions("notional value", "Notion")
    assert not _mentions("scale", "Scale AI")


def test_researcher_prompt_table_matches_slot_limits() -> None:
    prompt = Path(__file__).resolve().parents[1] / "prompts" / "researcher.md"
    rows = re.findall(r"^\| ([a-z0-9_]+) \| .*\| (\d+) \|$", prompt.read_text(), re.M)
    table = {slot: int(n) for slot, n in rows}
    expected = {s: n for s, n in SLOT_LIMITS.items() if not s.startswith("lookalike_")}
    assert table == expected


def test_cta_mailto_is_prefilled_and_encoded() -> None:
    from urllib.parse import parse_qs, urlparse

    from landing_content import build_cta_mailto

    url = build_cta_mailto("a@b.co", "Ramp & Co", "Tom")
    parsed = urlparse(url)
    assert parsed.scheme == "mailto" and parsed.path == "a@b.co"
    q = parse_qs(parsed.query)
    assert q["subject"] == ["Re: your proposal for Ramp & Co"]
    assert q["body"][0].startswith("Hi Tom,\r\n") and "Ramp & Co" in q["body"][0]
    assert " " not in url and "\n" not in url
    assert "your team" in parse_qs(urlparse(build_cta_mailto("a@b.co", None, "Tom")).query)["subject"][0]


def test_logo_candidates_prefer_svg_then_largest_and_resolve_urls() -> None:
    from landing_content import logo_candidates, logo_slot

    html = (
        '<link rel="icon" href="/f16.png" sizes="16x16">'
        "<link rel='apple-touch-icon' href='/touch.png' sizes='180x180'>"
        '<link rel="shortcut icon" href="https://cdn.co/a.svg?v=1">'
        '<link rel="stylesheet" href="/style.css">'
        '<link rel="icon" href="/any.ico" sizes="any">'
    )
    assert logo_candidates(html, "https://acme.com/") == [
        "https://cdn.co/a.svg?v=1",
        "https://acme.com/touch.png",
        "https://acme.com/f16.png",
        "https://acme.com/any.ico",
    ]
    assert logo_candidates("<p>no icons</p>", "https://acme.com/") == []
    assert logo_slot("https://a.co/l.png", "https://a.co")["slot"] == "logo_url"


def test_cta_mailto_french() -> None:
    from urllib.parse import parse_qs, urlparse

    from landing_content import build_cta_mailto

    q = parse_qs(urlparse(build_cta_mailto("a@b.co", "Combo", "Tom", "fr")).query)
    assert q["subject"] == ["Re : votre proposition pour Combo"] and q["body"][0].startswith("Bonjour Tom")


def test_image_candidates_keep_photos_only_and_resolve_urls() -> None:
    from landing_content import image_candidates, image_slots

    html = (
        '<meta property="og:image" content="https://cdn.co/og.jpg">'
        '<img src="/media/team.webp?x=1&amp;y=2"><img src="https://cdn.co/Logo-acme.svg">'
        '<img data-src="https://cdn.co/office.jpg"><img src="https://cdn.co/logo-wall.png">'
        '<img src="http://cdn.co/insecure.jpg"><img src="data:image/png;base64,AAA">'
        '<img src="/media/team.webp?x=1&amp;y=2">'
    )
    assert image_candidates(html, "https://acme.com/") == [
        "https://acme.com/media/team.webp?x=1&y=2",
        "https://cdn.co/office.jpg",
        "https://cdn.co/og.jpg",
    ]
    assert [s["slot"] for s in image_slots(["https://a/1.jpg", "https://a/2.jpg"], "https://a")] == ["image_1_url", "image_2_url"]


def test_design_tokens_rank_fonts_colors_and_radii() -> None:
    from landing_content import parse_design_tokens

    css = (
        "a{font-family:Inter,sans-serif;color:#F7F2E9;border-radius:16px}"
        "b{font-family:'Display Condensed',serif;color:#f7f2e9;border-radius:16px}"
        "c{font-family:Inter;color:#2c5e5a;border-radius:8px 8px 0 0}"
        "d{font-family:Arial;border-radius:.5rem}"
    )
    out = parse_design_tokens(css)
    assert "Fonts, most used first: Inter, Display Condensed" in out
    assert "Colors, most used first: #f7f2e9, #2c5e5a" in out
    assert "Corner radii: 16px, .5rem" in out
    assert parse_design_tokens("p{margin:0}") == ""


def test_og_image_is_found_whatever_the_attribute_order() -> None:
    from landing_content import image_candidates

    webflow = '<meta content="https://cdn.co/og-home.png" property="og:image"/><img src="https://cdn.co/Logo-x.svg">'
    assert image_candidates(webflow, "https://acme.com/") == ["https://cdn.co/og-home.png"]
    assert image_candidates("<meta property='og:image' content='/og.jpg'>", "https://acme.com/") == ["https://acme.com/og.jpg"]
    assert image_candidates('<meta content="https://cdn.co/a.png" name="twitter:image">', "https://acme.com/") == []
