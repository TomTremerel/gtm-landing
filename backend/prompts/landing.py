import re

from openai.types.chat import ChatCompletionContentPartParam, ChatCompletionMessageParam

from prompts import system_prompt
from prompts.policies import build_selected_stack_policy, build_user_image_policy

# Single source of truth for the variables of a landing page. The researcher
# agent fills RESEARCH_SLOTS, the caller provides STATIC_SLOTS. Keep the names
# in sync with the slot table of gtm-landing/researcher_prompt.md.
STATIC_SLOTS = ("author_name", "cta_label", "cta_url", "repo_label", "repo_url", "logo_url")
LOOKALIKE_COUNT = 5
COMPETITOR_COUNT = 3
RESEARCH_SLOTS = (
    "company_name",
    "company_one_liner",
    "icp_summary",
    "icp_industries",
    "icp_company_size",
    "icp_triggers",
    "icp_logic",
    "persona_title",
    "persona_summary",
    "persona_pains",
    "persona_logic",
    "known_customers",
    *(
        f"competitor_{n}_{part}"
        for n in range(1, COMPETITOR_COUNT + 1)
        for part in ("name", "domain", "diff")
    ),
    *(
        f"lookalike_{n}_{part}"
        for n in range(1, LOOKALIKE_COUNT + 1)
        for part in ("name", "domain", "why")
    ),
)
ALL_SLOTS_ORDERED = (*STATIC_SLOTS, *RESEARCH_SLOTS)
ALL_SLOTS = frozenset(ALL_SLOTS_ORDERED)

# Max characters per researcher slot. Must match the slot table of
# gtm-landing/researcher_prompt.md (a test checks it).
LOOKALIKE_CANDIDATES = 8
SLOT_LIMITS: dict[str, int] = {
    "company_name": 40,
    "company_one_liner": 100,
    "icp_summary": 140,
    "icp_industries": 60,
    "icp_company_size": 50,
    "icp_triggers": 130,
    "icp_logic": 200,
    "persona_title": 40,
    "persona_summary": 120,
    "persona_pains": 130,
    "persona_logic": 180,
    "known_customers": 70,
}
for _n in range(1, COMPETITOR_COUNT + 1):
    SLOT_LIMITS.update(
        {f"competitor_{_n}_name": 40, f"competitor_{_n}_domain": 40, f"competitor_{_n}_diff": 100}
    )
for _n in range(1, LOOKALIKE_COUNT + 1):
    SLOT_LIMITS.update(
        {f"lookalike_{_n}_name": 40, f"lookalike_{_n}_domain": 40, f"lookalike_{_n}_why": 110}
    )


def placeholder(slot: str) -> str:
    return "{{" + slot + "}}"


BANNER_TEXT = (
    f"Unofficial proposal by {placeholder('author_name')} for the "
    f"{placeholder('company_name')} team. Not affiliated with {placeholder('company_name')}."
)
FIXED_TEXTS = (
    BANNER_TEXT,
    "Who you sell to (my estimate)",
    "Industries",
    "Typical size",
    "Buying triggers",
    "Why I think so",
    "Who buys",
    "Their pains",
    "Customers you show publicly",
    "Companies that may fit",
    "Why they fit",
    "ICP",
    "Persona",
    "Customers",
    "Competitors",
    "Lookalikes",
    "Who you compete with",
    "How they differ",
)

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z0-9_]+)\s*\}\}")
_DATA_IF_RE = re.compile(r'data-if="([^"]*)"')
_ATTR_WITH_PLACEHOLDER_RE = re.compile(r'([\w:-]+)\s*=\s*"[^"]*\{\{[^"]*"')
# The only image allowed: the header logo, whose src is exactly the logo_url slot.
_LOGO_IMG_RE = re.compile(r'<img\b[^>]*\bsrc="\{\{logo_url\}\}"[^>]*>', re.IGNORECASE)


def validate_landing_html(html: str) -> list[str]:
    """Return the problems that would break rendering. Empty list means valid."""
    errors: list[str] = []

    found = _PLACEHOLDER_RE.findall(html)
    if html.count("{{") != len(found):
        errors.append("malformed placeholder: expected {{slot_name}} (lowercase, a-z0-9_)")
    missing = sorted(ALL_SLOTS - set(found))
    if missing:
        errors.append(f"missing placeholders: {', '.join(missing)}")
    unknown = sorted(set(found) - ALL_SLOTS)
    if unknown:
        errors.append(f"unknown placeholders: {', '.join(unknown)}")

    unknown_data_if = sorted(set(_DATA_IF_RE.findall(html)) - ALL_SLOTS)
    if unknown_data_if:
        errors.append(f"unknown data-if slots: {', '.join(unknown_data_if)}")

    html_without_logo = _LOGO_IMG_RE.sub("", html)
    bad_attrs = sorted(
        {
            name
            for name in _ATTR_WITH_PLACEHOLDER_RE.findall(html_without_logo)
            if name.lower() != "href"
        }
    )
    if bad_attrs:
        errors.append(f"placeholders are only allowed in text and href, found in: {', '.join(bad_attrs)}")

    if re.search(r"<img\b", html_without_logo, re.IGNORECASE):
        errors.append('<img> is only allowed for the header logo: <img src="{{logo_url}}">')

    return errors


def build_landing_prompt_messages(
    image_data_urls: list[str],
) -> list[ChatCompletionMessageParam]:
    slot_list = "\n".join(f"  - {placeholder(slot)}" for slot in ALL_SLOTS_ORDERED)
    fixed_texts = "\n".join(f"  - {text}" for text in FIXED_TEXTS)
    lookalike_example = placeholder("lookalike_1_domain")
    user_prompt = f"""
Generate the code for a landing page that copies the VISUAL STYLE of the provided screenshot(s): colors, typography, spacing, corner radius, shadows, button and card styles, layout rhythm. Do NOT copy its content.

{build_selected_stack_policy("html_tailwind")}

## What this page is

A proposal page that a job candidate sends to the company shown in the screenshot. None of the screenshot's text is reused. Every piece of visible text is either a placeholder or one of the fixed texts listed below.

## Placeholders

- A placeholder is written exactly like {placeholder("slot_name")}: double curly braces, lowercase letters, digits and underscores, no spaces.
- A program replaces each placeholder with plain text and HTML-escapes it. Never put HTML, markdown or line breaks around a placeholder to simulate content.
- Write the placeholders literally in the HTML. Never write sample text, lorem ipsum, or the company's own wording in their place.
- Use ONLY these slot names, and use EACH of them at least once:
{slot_list}
- Placeholders may appear in text content and in exactly three kinds of href: href="{placeholder("cta_url")}", href="{placeholder("repo_url")}" (closing band only) and href="https://{lookalike_example}" (one per lookalike). Plus one image: src="{placeholder("logo_url")}" on the header logo. Never in class, style, alt, id, title, other src or script.
- Values are short: a phrase or one sentence, rarely above 150 characters. Make them prominent (large type, generous spacing) rather than dense. Still let every block grow with its text: no fixed heights, no line clamping, no truncation.

## Hide empty blocks

Any slot may be empty at render time, and the program then removes the elements marked for it. Add data-if="slot_name" to the smallest element that must disappear when that slot is empty, so a label never stays without its value. Wrap each competitor card with data-if="competitor_N_name" (N = 1 to {COMPETITOR_COUNT}), each lookalike card with data-if="lookalike_N_name" (N = 1 to {LOOKALIKE_COUNT}) and the customers block with data-if="known_customers".

## Fixed texts

Besides placeholders you may use only these texts, verbatim:
{fixed_texts}

The navigation labels are "ICP", "Persona", "Customers", "Competitors" and "Lookalikes". No footer text, no other copy of any kind.

## Page structure (top to bottom)

1. Banner: the first fixed text, small and unobtrusive but always visible.
2. Sticky header, styled like the screenshot's header: on the left the logo <img src="{placeholder("logo_url")}" alt="" data-if="logo_url"> (height about 28px, width auto, object-contain) followed by {placeholder("company_name")} as plain text; in the middle a small navigation with five anchor links using the navigation labels, pointing to #icp, #persona, #customers, #competitors and #lookalikes (hide the navigation on mobile, keep logo and button); on the right one button {placeholder("cta_label")} linking to {placeholder("cta_url")}.
3. Hero: {placeholder("company_name")} as the large title and {placeholder("company_one_liner")} as the subtitle. Use the screenshot's hero typography and background treatment.
4. ICP section ("Who you sell to (my estimate)"): {placeholder("icp_summary")}, then "Industries" with {placeholder("icp_industries")}, "Typical size" with {placeholder("icp_company_size")}, "Buying triggers" with {placeholder("icp_triggers")}, then "Why I think so" with {placeholder("icp_logic")}.
5. Persona section ("Who buys"): {placeholder("persona_title")} as the heading, {placeholder("persona_summary")}, "Their pains" with {placeholder("persona_pains")}, then "Why I think so" with {placeholder("persona_logic")}. Pains is one text value; show it as a paragraph.
6. Customers ("Customers you show publicly"): {placeholder("known_customers")} in the style of the screenshot's customer or logo section, as text only.
7. Competitors ("Who you compete with"): {COMPETITOR_COUNT} compact cards. Each shows name, domain as a link, and "How they differ" with the diff text.
8. Lookalikes ("Companies that may fit"): {LOOKALIKE_COUNT} cards in the style of the screenshot's card or feature grid. Each card shows name, domain as a link, and "Why they fit" with the why text.
9. Closing band: {placeholder("repo_label")} as a button linking to {placeholder("repo_url")} (not to cta_url), styled like the screenshot's closing call to action. The header and hero buttons keep {placeholder("cta_label")} and {placeholder("cta_url")}.

## Visual rules

- Reproduce the screenshot's look closely: same palette, fonts (use the closest Google Font), spacing scale, radius, shadow, button shapes, section backgrounds, and a responsive layout that works on mobile.
- The header logo is the ONLY <img>. Do not recreate the company's logo, photos or illustrations anywhere else. Use CSS shapes, gradients and Font Awesome icons for decoration.
- Give the ICP, persona, customers and lookalikes sections the ids icp, persona, customers, competitors and lookalikes (the navigation targets), with scroll-margin-top so the sticky header does not hide them.
- Do not call extract_assets or generate_images.
- {build_user_image_policy(False)}

## Before you finish

Check that every slot above appears at least once, that no other placeholder exists, and that no visible text is outside placeholders and fixed texts.
"""

    user_content: list[ChatCompletionContentPartParam] = [
        {"type": "image_url", "image_url": {"url": url, "detail": "high"}}
        for url in image_data_urls
    ]
    user_content.append({"type": "text", "text": user_prompt})
    return [
        {"role": "system", "content": system_prompt.SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]
