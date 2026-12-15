import re
from dataclasses import dataclass

from openai.types.chat import ChatCompletionContentPartParam, ChatCompletionMessageParam

from prompts import system_prompt
from prompts.policies import build_selected_stack_policy, build_user_image_policy

# Single source of truth for the variables of a landing page. The researcher
# agent fills RESEARCH_SLOTS, the caller provides STATIC_SLOTS. Keep the names
# in sync with the slot table of prompts/researcher.md.
STATIC_SLOTS = ("author_name", "cta_label", "cta_url", "repo_label", "repo_url", "logo_url", "image_1_url", "image_2_url")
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
# Best person to reach at each lookalike (Apollo): name, job title, photo URL, LinkedIn URL. Filled by code
# from the contact tool's results, never by the researcher's text.
CONTACT_SLOTS = tuple(
    f"lookalike_{n}_contact_{part}"
    for n in range(1, LOOKALIKE_COUNT + 1)
    for part in ("name", "title", "photo", "linkedin")
)
ALL_SLOTS_ORDERED = (*STATIC_SLOTS, *RESEARCH_SLOTS, *CONTACT_SLOTS)
ALL_SLOTS = frozenset(ALL_SLOTS_ORDERED)

# Site photos: image_1 and image_2 always exist. A site with many photos gets more, up to MAX_IMAGES, and the
# template of that page must use every one it was given (the extra slots are not required elsewhere).
MAX_IMAGES = 10
MIN_IMAGES = 2
EXTRA_IMAGE_SLOTS = tuple(f"image_{n}_url" for n in range(MIN_IMAGES + 1, MAX_IMAGES + 1))
ALLOWED_SLOTS = ALL_SLOTS | frozenset(EXTRA_IMAGE_SLOTS)
_IMAGE_SLOT_RE = re.compile(r"image_(\d+)_url")


def image_count_of(html: str) -> int:
    """How many photo slots a template uses (at least MIN_IMAGES): what a retouch must keep."""
    used = [int(n) for n in _IMAGE_SLOT_RE.findall(html)]
    return max([MIN_IMAGES, *(n for n in used if n <= MAX_IMAGES)])


@dataclass
class ImageInfo:
    """One photo of the company's site: its measured size and a small preview the template model looks at."""

    url: str
    width: int
    height: int
    preview: str = ""  # JPEG data URL, longest side <= 768 px; "" when none could be made

    @property
    def orientation(self) -> str:
        ratio = self.width / self.height
        return "landscape" if ratio > 1.1 else "portrait" if ratio < 0.9 else "square"

    @property
    def size_text(self) -> str:
        return f"{self.width}x{self.height}"


def image_caption(n: int, info: ImageInfo) -> str:
    """The text part that precedes a photo in the model request."""
    return f"image_{n}_url \u2014 natural size {info.width}x{info.height} px, {info.orientation}"


def image_parts(infos: list[ImageInfo]) -> list[ChatCompletionContentPartParam]:
    """A caption then the preview of each photo that has one, numbered in page order."""
    parts: list[ChatCompletionContentPartParam] = []
    for n, info in enumerate(infos[:MAX_IMAGES], start=1):
        if info.preview:
            parts.append({"type": "text", "text": image_caption(n, info)})
            parts.append({"type": "image_url", "image_url": {"url": info.preview, "detail": "low"}})
    return parts


def parse_image_notes(raw: object) -> dict[str, str]:
    """`image_notes` of create_file ("image_N_url: kind \u00b7 subject" per line) as {slot: text}. Never raises."""
    notes: dict[str, str] = {}
    if not isinstance(raw, str):
        return notes
    for line in raw.splitlines():
        slot, sep, text = line.partition(":")
        slot, text = slot.strip().strip("-* `").lower(), " ".join(text.split())[:140]
        if sep and text and re.fullmatch(r"image_\d{1,2}_url", slot) and slot in IMAGE_SLOTS:
            notes[slot] = text
    return notes


FINDING_PHOTOS = f"""## Finding more photos

You have three tools besides create_file, to look for better photos on the company's own site (no other source exists):
- explore_site_images(page): reads one page of the company's site ("/customers", "/product", "/about", a case study, the blog, careers...) and lists its usable photos with an id (c1, c2...), their size and orientation, and links worth exploring next.
- look_at_images(ids): shows you up to 4 candidates (attached in the next message). Always look before you use an image.
- use_image(id, slot, reason, replace): puts a candidate in a photo slot image_N_url (N from 1 to {MAX_IMAGES}). A free slot is the next one after the last used slot; replace=true swaps a photo the page already has. Then use the placeholder of that slot in the HTML like any other photo.

Workflow: first look at the photos you were given. When they are few (fewer than about 4) or none of them suits a section that would clearly be better with a real photo of people, customers, the office or the product, you MUST explore before calling create_file (calling create_file straight away is a mistake in that case): start with the most promising page (for example /customers, /about, /product, /careers; the links listed by a previous explore are the safest guesses), then at most two more (three pages is usually enough), look at the candidates, and use only the ones whose content clearly fits the meaning of the section. Stop exploring as soon as the page is good. Do not explore just to fill slots: each explore costs time and tokens, and a section without a fitting image stays without a picture. All the photo rules above and below stay in force for every photo you add (no product UI under Customers, Competitors or Lookalikes, never crop, the real aspect ratio, no upscaling), and `image_notes` must describe every photo of the page, the ones added with use_image included. End with create_file."""


def build_images_section(image_count: int, infos: list[ImageInfo]) -> str:
    """The Images section of the template prompt when the photos are known (measured, and attached to the request)."""
    catalog = "\n".join(
        f"  - {placeholder(f'image_{n}_url')}: {info.width}x{info.height} px, {info.orientation}, aspect-[{info.width}/{info.height}], max natural width {info.width}px"
        for n, info in enumerate(infos, start=1)
    )
    empty = [f"image_{n}_url" for n in range(len(infos) + 1, image_count + 1)]
    empty_line = (
        f"\nNo photo for {', '.join(placeholder(slot) for slot in empty)}: they stay empty at render time. Still write each of them once, inside a wrapper with data-if, so the page is valid and the wrapper disappears."
        if empty
        else ""
    )
    return f"""## Images

The company's own site provides {len(infos)} photo(s), already filtered (low resolution, banners and icons removed). They are attached to this request, each one right after a line "image_N_url \u2014 natural size ..."; look at them to decide what each one shows (people, team, customer, office, product screenshot, illustration, abstract). The slots, numbered in the order of the company's page:
{catalog}{empty_line}

Hard rules for the photos:
1. Place each photo in a section whose meaning matches what it shows. people, team and customer photos go in the persona, customers or closing areas. office photos go in the hero or as backgrounds. Product UI screenshots go ONLY in the hero or a product-style showcase area, NEVER in the Customers, Competitors or Lookalikes sections. Illustrations and abstract images are decoration.
2. NEVER crop a photo. Give its frame the photo's real aspect ratio with a Tailwind arbitrary value taken from its width and height (for example aspect-[1600/900]). Use object-contain for UI screenshots, for any image with readable text and for portraits. Use object-cover only when the frame's ratio is within about 15% of the photo's ratio, and then set object-position (for example object-top, object-left, object-right) at the important part of the photo. Never use a fixed-height crop box.
3. Never upscale a photo beyond about 1.5x its natural width: give the picture a max-width from its natural width (for example max-w-[600px] for a 400 px wide photo) and center it or let the text column fill the rest.
4. If no photo fits a section, leave that section without a picture instead of forcing one.
5. Every photo listed above must still appear somewhere on the page, in its own wrapper carrying data-if="image_N_url" so no empty frame remains. Each as <img src="{placeholder("image_N_url")}" alt="" loading="lazy">. Never write alt text, since it would be visible fixed text.
6. In the `image_notes` field of create_file, write one line per photo: `image_N_url: kind \u00b7 subject`, with kind one of people, team, customer, office, product_ui, illustration, logo, abstract, other and subject a plain description of at most 80 characters.
"""

# Max characters per researcher slot. Must match the slot table of
# prompts/researcher.md (a test checks it).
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
    SLOT_LIMITS.update(
        {
            f"lookalike_{_n}_contact_name": 60,
            f"lookalike_{_n}_contact_title": 80,
            f"lookalike_{_n}_contact_photo": 500,
            f"lookalike_{_n}_contact_linkedin": 300,
        }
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
    "Who to contact",
    "LinkedIn",
)

# Fixed texts in French, keyed by the English text. Used when the page is written in French.
FIXED_TEXTS_FR = {
    BANNER_TEXT: (
        f"Proposition non officielle de {placeholder('author_name')} pour l'équipe "
        f"{placeholder('company_name')}. Aucun lien avec {placeholder('company_name')}."
    ),
    "Who you sell to (my estimate)": "À qui vous vendez (mon estimation)",
    "Industries": "Secteurs",
    "Typical size": "Taille type",
    "Buying triggers": "Déclencheurs d'achat",
    "Why I think so": "Pourquoi je le pense",
    "Who buys": "Qui achète",
    "Their pains": "Leurs irritants",
    "Customers you show publicly": "Clients que vous affichez publiquement",
    "Companies that may fit": "Entreprises qui pourraient correspondre",
    "Why they fit": "Pourquoi elles correspondent",
    "ICP": "ICP",
    "Persona": "Persona",
    "Customers": "Clients",
    "Competitors": "Concurrents",
    "Lookalikes": "Similaires",
    "Who you compete with": "Vos concurrents",
    "How they differ": "En quoi ils diffèrent",
    "Who to contact": "Qui contacter",
    "LinkedIn": "LinkedIn",
}

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z0-9_]+)\s*\}\}")
_DATA_IF_RE = re.compile(r'data-if="([^"]*)"')
_ATTR_WITH_PLACEHOLDER_RE = re.compile(r'([\w:-]+)\s*=\s*"[^"]*\{\{[^"]*"')
# The only images allowed: the header logo, the two site photos and the contact photos, whose src is exactly their slot.
_SLOT_IMG_RE = re.compile(
    r'<img\b[^>]*\bsrc="\{\{(?:logo_url|image_(?:[1-9]|10)_url|lookalike_[1-5]_contact_photo)\}\}"[^>]*>', re.IGNORECASE
)


def validate_landing_html(html: str, image_count: int = MIN_IMAGES) -> list[str]:
    """Return the problems that would break rendering. Empty list means valid."""
    errors: list[str] = []

    found = _PLACEHOLDER_RE.findall(html)
    if html.count("{{") != len(found):
        errors.append("malformed placeholder: expected {{slot_name}} (lowercase, a-z0-9_)")
    required = ALL_SLOTS | frozenset(EXTRA_IMAGE_SLOTS[: max(0, min(image_count, MAX_IMAGES) - MIN_IMAGES)])
    missing = sorted(required - set(found))
    if missing:
        errors.append(f"missing placeholders: {', '.join(missing)}")
    unknown = sorted(set(found) - ALLOWED_SLOTS)
    if unknown:
        errors.append(f"unknown placeholders: {', '.join(unknown)}")

    unknown_data_if = sorted(set(_DATA_IF_RE.findall(html)) - ALLOWED_SLOTS)
    if unknown_data_if:
        errors.append(f"unknown data-if slots: {', '.join(unknown_data_if)}")

    html_without_logo = _SLOT_IMG_RE.sub("", html)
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
        errors.append(
            '<img> is only allowed with src="{{logo_url}}", "{{image_N_url}}" (N = 1 to 10) '
            'or "{{lookalike_N_contact_photo}}"'
        )

    return errors


def build_landing_prompt_messages(
    image_data_urls: list[str],
    language: str = "en",
    design_tokens: str = "",
    page_outline: str = "",
    image_count: int = MIN_IMAGES,
    image_infos: list[ImageInfo] | None = None,
    tools: bool = False,
) -> list[ChatCompletionMessageParam]:
    image_count = max(MIN_IMAGES, min(image_count, MAX_IMAGES))
    extra_images = EXTRA_IMAGE_SLOTS[: image_count - MIN_IMAGES]
    slot_list = "\n".join(f"  - {placeholder(slot)}" for slot in (*ALL_SLOTS_ORDERED, *extra_images))
    fixed_texts = "\n".join(f"  - {text}" for text in FIXED_TEXTS)
    lookalike_example = placeholder("lookalike_1_domain")
    measured_block = (
        f"\nMeasured from the company's own stylesheets (use these values, they are exact):\n{design_tokens}\n"
        if design_tokens
        else ""
    )
    extra_images_brief = (
        f"""This company's site has many photos, so {len(extra_images)} more are provided, in the order they appear on its site: {", ".join(placeholder(slot) for slot in extra_images)}. Use EVERY one of them, each in its own framed picture (the same picture treatment as the first two), spread through the page where the screenshot's own sections show pictures or cards: alternate picture-and-text rows in the ICP, persona and customers sections, a photo strip or gallery band, picture headers on cards. Each one has its own wrapper with data-if="image_N_url". Vary sizes and positions so the page does not look like a stack of identical blocks, and keep the layout good when any of them is missing.
"""
        if extra_images
        else ""
    )
    images_section = (
        build_images_section(image_count, image_infos)
        if image_infos
        else f"""## Images

Two real photos from the company's own site are provided at render time and may be missing:
- {placeholder("image_1_url")}: the hero visual. Put it where the screenshot's hero shows its main picture, as <img src="{placeholder("image_1_url")}" alt="" loading="lazy">, in the screenshot's picture frame style (radius, shadow, border), with object-cover inside a box of fixed aspect ratio. If the screenshot's hero has no picture, still place it as a framed visual beside or under the title.
- {placeholder("image_2_url")}: a second framed photo, in the persona section or the closing band, same treatment.
Put data-if="image_1_url" (or "image_2_url") on the picture's wrapper element, so no empty frame remains and the layout still looks complete without it. Never write alt text, since it would be visible fixed text.
{extra_images_brief}
"""
    )
    if tools:
        images_section = f"{images_section}\n\n{FINDING_PHOTOS}\n"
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
- Placeholders may appear in text content and in exactly four kinds of href: href="{placeholder("lookalike_N_contact_linkedin")}" (N = 1 to {LOOKALIKE_COUNT}, in the contact panel),  href="{placeholder("cta_url")}", href="{placeholder("repo_url")}" (closing band only) and href="https://{lookalike_example}" (one per lookalike). Plus images: src="{placeholder("logo_url")}" on the header logo, src="{placeholder("image_1_url")}" and src="{placeholder("image_2_url")}" on the two photos (see Images), and src="{placeholder("lookalike_N_contact_photo")}" on each contact photo. Never in class, style, alt, id, title, other src or script.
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
   Each lookalike card also has a contact panel, hidden until the visitor clicks the card's "Who to contact" button (use a <details>/<summary> element styled as the button, or a button toggling a class with a small inline <script> that contains NO placeholder). The panel shows, in the style of the screenshot's cards and in the page's accent colors: the person's photo as <img src="{placeholder("lookalike_N_contact_photo")}" alt="" loading="lazy" referrerpolicy="no-referrer"> (round or with the screenshot's picture radius, object-cover, fixed square size), the name {placeholder("lookalike_N_contact_name")}, the job title {placeholder("lookalike_N_contact_title")}, and a link with the fixed text "LinkedIn" whose href is {placeholder("lookalike_N_contact_linkedin")}. Never show an email address or a phone number. Wrap the whole button + panel in data-if="lookalike_N_contact_name", wrap the photo in data-if="lookalike_N_contact_photo" and the LinkedIn link in data-if="lookalike_N_contact_linkedin". Because this part is opened by a click, it must not change the card's size when closed.
9. Closing band: {placeholder("repo_label")} as a button linking to {placeholder("repo_url")} (not to cta_url), styled like the screenshot's closing call to action. The header and hero buttons keep {placeholder("cta_label")} and {placeholder("cta_url")}.

{images_section}
## Fidelity (most important)

The result must look like the same brand made this page, not like a generic template in the same colors.
- Mirror the screenshot's composition: header style, hero layout (alignment, title size, weight, tracking and line count, button shapes, picture frame), the rhythm of section backgrounds, spacing and heading scale. Map each section of this brief onto the closest section layout visible in the screenshot (feature grid, card row, logo strip, closing band) and reuse its treatment.
- Reuse the screenshot's decorative motifs (sparkles, doodles, underlines, badges, accent shapes, background tints) with CSS shapes, gradients and Font Awesome icons.
- Use the brand's accent colors across sections the way the screenshot does, not only the neutral colors.
- Typography: a display serif is for headings only. Paragraphs, summaries, labels, card text and buttons use the screenshot's text face (usually a sans-serif such as the measured text font), never the display serif. When a measured font name says "condensed" or "display", choose a narrow high-contrast Google Font for headings, with letter-spacing around -0.03em and line-height at or below 1.05, so headings are as tight and heavy as the screenshot's. Match the screenshot's heading size and weight.
{measured_block}
## Visual rules

- Reproduce the screenshot's look closely: same palette, fonts (use the closest Google Font), spacing scale, radius, shadow, button shapes, section backgrounds, and a responsive layout that works on mobile.
- The only <img> elements are the header logo and the two photos described in Images. Do not recreate the company's logo, photos or illustrations anywhere else. Use CSS shapes, gradients and Font Awesome icons for the rest of the decoration.
- Give the ICP, persona, customers and lookalikes sections the ids icp, persona, customers, competitors and lookalikes (the navigation targets), with scroll-margin-top so the sticky header does not hide them.
- Do not call extract_assets or generate_images.
- {build_user_image_policy(False)}

## Before you finish

Check that every slot above appears at least once, that no other placeholder exists, and that no visible text is outside placeholders and fixed texts.
"""

    if page_outline:
        user_prompt += f"""
## Reference: rendered page outline

{"No screenshot is provided. " if not image_data_urls else ""}The company's page was rendered in a browser at 1440px. Each line below is one visible element: tag, width x height, top position y, its own text, and the computed styles that really apply (font family, size/line-height, weight, letter-spacing, color, background, radius, padding, flex/grid). Where this brief says "screenshot", read "this outline". Reproduce its fonts (closest Google Font if not available), sizes, weights, tracking, colors, radii, spacing, alignment and the vertical order and layout of its sections.

{page_outline}
"""
    if language == "fr":
        table = "\n".join(f"  - {en!r} -> {fr!r}" for en, fr in FIXED_TEXTS_FR.items())
        user_prompt += f"""
## Language: French

The page is written in French. Use <html lang="fr">. Wherever this brief names a fixed text (in the banner, headings, labels and navigation), write its French version from this table, verbatim. Placeholders stay unchanged, and nothing else is translated or added:
{table}
"""
    if tools:
        given = len(image_infos or [])
        user_prompt += f"""
## Photo tools reminder

You were given {given} photo(s). {"That is few: before calling create_file, explore at least one page of the company's site with explore_site_images (for example /customers, /about or /product), look at the candidates and use the ones that fit. A 404 or a page without photos does not end the search: follow the links that explore_site_images lists (customer stories, about, product pages) and try two or three pages in total." if given < 4 else "Explore only if a section clearly needs a better photo."} The \"only <img>\" rule above does not apply to photos you add with use_image: they take the next free photo slot, with their own wrapper carrying data-if.
"""
    user_content: list[ChatCompletionContentPartParam] = [
        {"type": "image_url", "image_url": {"url": url, "detail": "high"}}
        for url in image_data_urls
    ]
    user_content.extend(image_parts(image_infos or []))
    user_content.append({"type": "text", "text": user_prompt})
    return [
        {"role": "system", "content": system_prompt.SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


IMAGE_SLOTS = ("logo_url", "image_1_url", "image_2_url", *EXTRA_IMAGE_SLOTS)


def build_retouch_messages(
    html: str,
    instruction: str,
    available_images: dict[str, bool] | None = None,
    image_infos: dict[str, ImageInfo] | None = None,
    tools: bool = False,
) -> list[ChatCompletionMessageParam]:
    """Ask for a modified version of an existing template. The validator stays the safety net."""
    image_infos = image_infos or {}
    slots = ", ".join(placeholder(slot) for slot in ALL_SLOTS_ORDERED)
    in_page = [slot for slot in IMAGE_SLOTS if f"{{{{{slot}}}}}" in html or slot in ("logo_url", "image_1_url", "image_2_url")]
    images = "\n".join(
        f"  - {placeholder(slot)}: "
        + (
            f"has an image, {image_infos[slot].size_text} px, {image_infos[slot].orientation}"
            if (available_images or {}).get(slot) and slot in image_infos
            else "has an image"
            if (available_images or {}).get(slot)
            else "EMPTY for this page"
        )
        for slot in in_page
    )
    images_intro = (
        "Images. You cannot link or upload an image yourself: the images this page can show are filled in at render time into these slots (use the tools below to find more):"
        if tools
        else "Images. You cannot search for, fetch, upload or link any other image: the only images this page can show are filled in at render time into these slots:"
    )
    slot_rule = (
        f"plus <img src> with logo_url and image_1_url to image_{MAX_IMAGES}_url"
        if tools
        else "plus the three allowed <img src> (logo_url, image_1_url, image_2_url)"
    )
    tools_section = f"\n{FINDING_PHOTOS}\nA photo you add takes the next free slot, so its placeholder is new for this page; keep every existing slot.\n" if tools else ""
    user_prompt = f"""
Here is an HTML + Tailwind landing page template with placeholders. Apply this change request and return the COMPLETE modified HTML:

<change_request>
{instruction}
</change_request>

Rules, all mandatory:
- Change only what the request asks for. Keep everything else as it is.
- Keep every placeholder ({slots}) present at least once, and add no other placeholder. Placeholders only in text content and href, {slot_rule}.
- Keep the data-if attributes, the section ids (icp, persona, customers, competitors, lookalikes) and the fixed texts. Do not add visible text of your own.
- Keep the page responsive.

{images_intro}
{images}
The photos with a size above are attached to this request, each after a line starting with image_N_url: look at them, and you can move or reuse a photo where what it shows fits (a team photo in the hero, for example). Whenever you place or move a photo: never crop it (give its frame the real aspect ratio, for example aspect-[1600/900], object-contain for text_heavy or product_ui images and for portraits), do not stretch it beyond about 1.5x its width in pixels (set a max-width), and never put a product_ui image in the Customers, Competitors or Lookalikes sections.
{tools_section}An empty slot hides every block marked with its data-if. So when the request needs an image that is not available, do NOT add frames for it: leave the HTML as it is for that part and say so in the comment.

Comment. Always fill the `comment` field of create_file: one to three short sentences, in the language of the change request, saying what you changed and anything you could not do and why. If you changed nothing, return the HTML unchanged and explain.

<current_html>
{html}
</current_html>
"""
    user_content: list[ChatCompletionContentPartParam] = [
        part
        for slot, info in image_infos.items()
        if (available_images or {}).get(slot) and info.preview
        for part in (
            {"type": "text", "text": f"{slot} \u2014 natural size {info.width}x{info.height} px, {info.orientation}"},
            {"type": "image_url", "image_url": {"url": info.preview, "detail": "low"}},
        )
    ]
    if not user_content:
        return [
            {"role": "system", "content": system_prompt.SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
    user_content.append({"type": "text", "text": user_prompt})
    return [
        {"role": "system", "content": system_prompt.SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]
