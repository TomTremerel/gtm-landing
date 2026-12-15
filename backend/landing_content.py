"""Turn the researcher's raw JSON into the final landing content.

The researcher is an LLM and does not reliably follow its own rules (confidence
on hypotheses, lengths, "not already a customer", signal freshness). This module
enforces them in code, so the page never shows content that breaks them.
"""

import asyncio
import base64
import html as html_lib
import io
import logging
import re
from urllib.parse import quote, urljoin
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx
from PIL import Image

from prompts.landing import (
    ImageInfo,
    MAX_IMAGES,
    LOOKALIKE_COUNT,
    RESEARCH_SLOTS,
    SLOT_LIMITS,
)

logger = logging.getLogger(__name__)

Slot = dict[str, Any]

_SIGNAL_DATE_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_PAGE_LINK_RE = re.compile(r'href="([^"#?]*(?:customer|case-stud|success-stor|testimonial)[^"#?]*)"', re.I)
MAX_PAGES = 6
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.I)
# Customer listing pages first: logo walls live there, not on single case studies.
CUSTOMER_PATHS = ("/customers", "/customer-stories", "/case-studies", "/customers/all")


@dataclass
class ContentResult:
    slots: list[Slot]
    # Slots whose value was dropped because it exceeded its limit: re-ask the researcher.
    too_long: list[str] = field(default_factory=list)
    # One line per rejected lookalike candidate, for logs and tuning.
    rejected: list[str] = field(default_factory=list)


def _null_slot(name: str) -> Slot:
    return {"slot": name, "value": None, "kind": "unknown", "confidence": "low", "source_urls": [], "evidence_quote": None}


def normalize_confidence(slot: Slot) -> Slot:
    """`high` is only for a fact backed by a quote; a hypothesis is medium with 2+ sources, else low."""
    if slot["value"] is None:
        return _null_slot(slot["slot"])
    out = dict(slot)
    if out["kind"] == "fact":
        if out["confidence"] == "high" and not out.get("evidence_quote"):
            out["confidence"] = "medium"
    elif out["confidence"] == "high":
        out["confidence"] = "medium" if len(set(out["source_urls"])) >= 2 else "low"
    return out


def _host(domain: str) -> str:
    host = re.sub(r"^[a-z]+://", "", domain.strip().lower()).split("/")[0]
    return host.removeprefix("www.")


def _mentions(page_text: str, term: str) -> bool:
    """Whole-word match; spaces in the term also match '-', '_' and '.' (logo file names)."""
    words = [re.escape(w) for w in re.split(r"[^a-z0-9]+", term.lower()) if w]
    if not words:
        return False
    pattern = r"(?<![a-z0-9])" + r"[\W_]*".join(words) + r"(?![a-z0-9])"
    return re.search(pattern, page_text) is not None


def _month_index(year: int, month: int) -> int:
    return year * 12 + month


def _check_candidate(
    cand: dict[str, Any],
    *,
    employer_host: str,
    pages: dict[str, str],
    excluded_names: set[str],
    excluded_hosts: set[str],
    today: date,
) -> str | None:
    """Return the reason a lookalike candidate is rejected, or None if it is valid."""
    name = (cand.get("name") or "").strip()
    domain = _host(cand.get("domain") or "")
    why = (cand.get("why") or "").strip()
    if not (name and domain and why):
        return "missing name, domain or why"
    for field_name, text in (("name", name), ("domain", domain), ("why", why)):
        if len(text) > SLOT_LIMITS[f"lookalike_1_{field_name}"]:
            return f"{field_name} too long ({len(text)})"
    if not cand.get("source_urls") or not (cand.get("evidence_quote") or "").strip():
        return "no source or no evidence quote"

    match = _SIGNAL_DATE_RE.match(str(cand.get("signal_date") or ""))
    if not match:
        return "signal_date missing or not YYYY-MM"
    signal = _month_index(int(match[1]), int(match[2]))
    if signal > _month_index(today.year, today.month):
        return "signal_date is in the future"
    if signal < _month_index(today.year - 1, today.month):
        return f"signal_date {cand['signal_date']} older than 12 months"

    if domain == employer_host or name.lower() in excluded_names or domain in excluded_hosts:
        return "is the employer, a known customer or a competitor"
    for page, text in pages.items():
        if _mentions(text, name) or _mentions(text, domain):
            return f"appears on the employer's site ({page})"
    return None


def build_content(
    raw: dict[str, Any], pages: dict[str, str], today: date
) -> ContentResult:
    """`pages` maps a page URL to its HTML source (employer homepage and customer pages)."""
    by_name: dict[str, Slot] = {s["slot"]: s for s in raw.get("slots", [])}
    pages = {url: text.lower() for url, text in pages.items()}
    result = ContentResult(slots=[])
    lookalike_slots = {
        f"lookalike_{n}_{part}"
        for n in range(1, LOOKALIKE_COUNT + 1)
        for part in ("name", "domain", "why")
    }

    for name in RESEARCH_SLOTS:
        if name in lookalike_slots:
            continue
        slot = normalize_confidence(by_name.get(name) or _null_slot(name))
        if slot["value"] is not None and len(slot["value"]) > SLOT_LIMITS[name]:
            result.too_long.append(name)
            slot = _null_slot(name)
        by_name[name] = slot

    excluded_names = {
        n.strip().lower() for n in (by_name["known_customers"]["value"] or "").split(",") if n.strip()
    }
    excluded_hosts: set[str] = set()
    for i in (1, 2, 3):
        if by_name[f"competitor_{i}_name"]["value"]:
            excluded_names.add(by_name[f"competitor_{i}_name"]["value"].lower())
        if by_name[f"competitor_{i}_domain"]["value"]:
            excluded_hosts.add(_host(by_name[f"competitor_{i}_domain"]["value"]))
    employer_host = _host(raw.get("domain", ""))

    accepted: list[dict[str, Any]] = []
    for cand in raw.get("lookalike_candidates", []):
        if len(accepted) == LOOKALIKE_COUNT:
            break
        reason = _check_candidate(
            cand,
            employer_host=employer_host,
            pages=pages,
            excluded_names=excluded_names,
            excluded_hosts=excluded_hosts,
            today=today,
        )
        if reason:
            result.rejected.append(f"{cand.get('name')!r}: {reason}")
        else:
            accepted.append(cand)

    for n in range(1, LOOKALIKE_COUNT + 1):
        cand = accepted[n - 1] if n <= len(accepted) else None
        for part, key in (("name", "name"), ("domain", "domain"), ("why", "why")):
            slot_name = f"lookalike_{n}_{part}"
            if cand is None:
                by_name[slot_name] = _null_slot(slot_name)
                continue
            urls = list(dict.fromkeys(cand["source_urls"]))
            by_name[slot_name] = {
                "slot": slot_name,
                "value": _host(cand[key]) if part == "domain" else cand[key].strip(),
                "kind": "hypothesis",
                "confidence": "medium" if len(urls) >= 2 else "low",
                "source_urls": urls,
                "evidence_quote": cand["evidence_quote"].strip(),
            }

    result.slots = [by_name[name] for name in RESEARCH_SLOTS]
    return result


async def fetch_employer_pages(domain: str) -> dict[str, str]:
    """Homepage plus the customer / case-study pages it links to, as raw HTML.

    Raw source on purpose: logo walls often carry the customer name only in an
    image file name or alt text, which a text extraction of the page drops.
    """
    base = f"https://{_host(domain)}"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; landing-research/1.0)"}
    pages: dict[str, str] = {}
    async with httpx.AsyncClient(timeout=30, follow_redirects=True, headers=headers) as client:
        async def get(url: str) -> str | None:
            try:
                response = await client.get(url)
            except httpx.HTTPError:
                return None
            return response.text if response.status_code == 200 else None

        home = await get(base)
        if home is None:
            return pages
        pages[base] = home
        discovered = (
            link if link.startswith("http") else base + "/" + link.lstrip("/")
            for link in _PAGE_LINK_RE.findall(home)
        )
        for url in dict.fromkeys([*(base + path for path in CUSTOMER_PATHS), *discovered]):
            if len(pages) == MAX_PAGES:
                break
            if url not in pages and _host(url).endswith(_host(domain)):
                text = await get(url)
                if text is not None:
                    pages[url] = text
    return pages


def _attr(tag: str, name: str) -> str:
    match = re.search(rf"""\b{name}\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag, re.I)
    return (match[1] or match[2] or "") if match else ""


def logo_candidates(home_html: str, base_url: str) -> list[str]:
    """Icon URLs declared by the page, best first: SVG, then the largest raster icon."""
    ranked: list[tuple[tuple[int, int], str]] = []
    for tag in _LINK_TAG_RE.findall(home_html):
        rel, href = _attr(tag, "rel").lower().split(), _attr(tag, "href")
        if not href or not ({"icon", "apple-touch-icon"} & set(rel)):
            continue
        size = re.match(r"(\d+)x\d+", _attr(tag, "sizes").lower())
        is_svg = href.split("?")[0].lower().endswith(".svg") or "svg" in _attr(tag, "type").lower()
        # Smaller key sorts first: SVG, then bigger size; an "any" size counts as small.
        ranked.append(((0 if is_svg else 1, -(int(size[1]) if size else 0)), urljoin(base_url, href)))
    return list(dict.fromkeys(url for _, url in sorted(ranked, key=lambda item: item[0])))


async def find_logo(domain: str, pages: dict[str, str]) -> str | None:
    """First declared icon that really loads as an image, or None (the page then falls back to a generic favicon)."""
    base = f"https://{_host(domain)}"
    home = pages.get(base)
    if home is None:
        return None
    headers = {"User-Agent": "Mozilla/5.0 (compatible; landing-research/1.0)"}
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers=headers) as client:
        for url in logo_candidates(home, base + "/"):
            try:
                response = await client.get(url)
            except httpx.HTTPError:
                continue
            if response.status_code == 200 and response.content and response.headers.get("content-type", "").startswith("image/"):
                return str(response.url)
    return None


MIN_IMAGE_BYTES = 40_000
_IMG_SRC_RE = re.compile(r"""<img\b[^>]*?\b(?:src|data-src)=(?:"([^"]+)"|'([^']+)')""", re.I)
_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
_NOT_A_PHOTO_RE = re.compile(r"logo|icon|favicon|sprite|avatar|badge|payment|flag", re.I)


_SIZE_SUFFIX_RE = re.compile(r"(-p-\d+|[-_]\d{2,4}x\d{2,4}|@\dx)(?=\.[a-z]+$)", re.I)


def _image_key(url: str) -> str:
    return _SIZE_SUFFIX_RE.sub("", url.split("?")[0]).lower()


def image_candidates(home_html: str, base_url: str) -> list[str]:
    """Raster image URLs in page order, without logos and icons; the og:image comes last as a fallback."""
    # Webflow writes content= before property=, so read the attributes instead of relying on their order.
    og_images = [_attr(tag, "content") for tag in _META_TAG_RE.findall(home_html) if _attr(tag, "property").lower() == "og:image"]
    found = [m[1] or m[2] for m in _IMG_SRC_RE.finditer(home_html)] + og_images
    urls = (urljoin(base_url, html_lib.unescape(src.strip())) for src in found if not src.startswith("data:"))
    photos = [
        url
        for url in urls
        if url.startswith("https://")
        and url.split("?")[0].lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
        and not _NOT_A_PHOTO_RE.search(url.rsplit("/", 1)[-1])
    ]
    # The same picture is often listed at several sizes (-p-800, -300x200, @2x): keep the first of each.
    unique: dict[str, str] = {}
    for url in photos:
        unique.setdefault(_image_key(url), url)
    return list(unique.values())


async def find_images(domain: str, pages: dict[str, str], count: int = MAX_IMAGES) -> list[str]:
    """The first `count` candidates, in page order, that load as images of at least MIN_IMAGE_BYTES (logo walls and icons are smaller)."""
    base = f"https://{_host(domain)}"
    home = pages.get(base)
    if home is None:
        return []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; landing-research/1.0)"}
    gate = asyncio.Semaphore(8)

    async def usable(client: httpx.AsyncClient, url: str) -> str | None:
        async with gate:
            try:
                response = await client.head(url)
            except httpx.HTTPError:
                return None
        size = int(response.headers.get("content-length") or 0)
        ok = response.status_code == 200 and response.headers.get("content-type", "").startswith("image/") and size >= MIN_IMAGE_BYTES
        return str(response.url) if ok else None

    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers=headers) as client:
        checked = await asyncio.gather(*(usable(client, url) for url in image_candidates(home, base + "/")))
    return [url for url in checked if url][:count]


# A photo is kept only when it is sharp enough for a 1440 px page and is not a strip or a banner.
MIN_IMAGE_SIDE = 400  # px, the shorter side
MIN_IMAGE_AREA = 200_000  # px, width x height
MAX_IMAGE_RATIO = 4.0  # longer side / shorter side
MAX_IMAGE_DOWNLOAD = 3_000_000  # bytes read per photo; a larger file is dropped
PREVIEW_SIDE = 768  # px, longest side of the copy the template model looks at
MAX_CANDIDATES = 20  # candidates measured per site, to still reach MAX_IMAGES after the filters


def reject_reason(width: int, height: int) -> str | None:
    """Why a photo of this size is not kept (None when it is)."""
    if min(width, height) < MIN_IMAGE_SIDE or width * height < MIN_IMAGE_AREA:
        return f"too small ({width}x{height})"
    if max(width, height) / min(width, height) > MAX_IMAGE_RATIO:
        return f"banner or strip ({width}x{height})"
    return None


def read_image(data: bytes) -> tuple[int, int, str]:
    """Width, height and a JPEG data URL preview (longest side PREVIEW_SIDE) of image bytes. Raises on unreadable bytes."""
    image = Image.open(io.BytesIO(data))
    width, height = image.size
    preview = image.convert("RGBA")
    background = Image.new("RGB", preview.size, "white")  # transparency becomes white, not black
    background.paste(preview, mask=preview.getchannel("A"))
    background.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
    buffer = io.BytesIO()
    background.save(buffer, "JPEG", quality=80)
    return width, height, "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()


async def measure_images(
    urls: list[str], rejected: list[tuple[str, str]] | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> list[ImageInfo]:
    """The photos that are big enough, in the order of `urls`, with their real size and a preview.

    Tolerant: a photo that cannot be downloaded, is over MAX_IMAGE_DOWNLOAD or cannot be read is dropped. The
    dropped ones are appended to `rejected` as (url, reason) when it is given.
    """
    headers = {"User-Agent": "Mozilla/5.0 (compatible; landing-research/1.0)"}
    gate = asyncio.Semaphore(8)

    async def inspect(client: httpx.AsyncClient, url: str) -> ImageInfo | str:
        async with gate:
            try:
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        return f"HTTP {response.status_code}"
                    data = b""
                    async for chunk in response.aiter_bytes():
                        data += chunk
                        if len(data) > MAX_IMAGE_DOWNLOAD:
                            return "file over 3 MB"
            except httpx.HTTPError as error:
                return f"download failed ({type(error).__name__})"
        try:
            width, height, preview = await asyncio.to_thread(read_image, data)
        except Exception:  # Pillow raises many kinds of errors on a broken or exotic file
            return "unreadable image"
        return reject_reason(width, height) or ImageInfo(url=url, width=width, height=height, preview=preview)

    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=headers, transport=transport) as client:
        results = await asyncio.gather(*(inspect(client, url) for url in urls))
    kept: list[ImageInfo] = []
    for url, result in zip(urls, results):
        if isinstance(result, ImageInfo):
            kept.append(result)
        else:
            logger.info("photo dropped: %s (%s)", url, result)
            if rejected is not None:
                rejected.append((url, result))
    return kept


def image_slots(urls: list[str], source_url: str, notes: dict[str, str] | None = None, sizes: list[str] | None = None) -> list[Slot]:
    """lp_content rows image_1_url, image_2_url, declared by the employer's own page.

    The evidence_quote of a row is its size (`1600x900`) and, when the template model described it, `kind: ... \u00b7 subject: ...`.
    """
    rows: list[Slot] = []
    for n, url in enumerate(urls, start=1):
        slot = f"image_{n}_url"
        note = (notes or {}).get(slot)
        size = sizes[n - 1] if sizes and n <= len(sizes) else ""
        quote = " \u00b7 ".join(part for part in (note, size) if part) or None
        rows.append({"slot": slot, "value": url, "kind": "fact", "confidence": "medium", "source_urls": [source_url], "evidence_quote": quote})
    return rows


_GENERIC_FONTS = {"sans-serif", "serif", "monospace", "inherit", "initial", "system-ui", "cursive", "arial", "helvetica", "times new roman"}
_STYLESHEET_RE = re.compile(r"<link\b[^>]*rel=[\"']stylesheet[\"'][^>]*>", re.I)
MAX_STYLESHEETS = 3


def parse_design_tokens(css: str) -> str:
    """The fonts, colors and corner radii a stylesheet uses most, as prompt text ('' when nothing is found)."""
    fonts = Counter(
        family.strip().strip("\"'")
        for value in re.findall(r"font-family:\s*([^;}]+)", css)
        for family in value.split(",")[:1]
    )
    colors = Counter(c.lower() for c in re.findall(r"#[0-9a-fA-F]{6}\b", css))
    radii = Counter(r.strip() for r in re.findall(r"border-radius:\s*([^;}]+)", css) if r.strip().count(" ") == 0)
    top_fonts = [f for f, _ in fonts.most_common() if f.lower() not in _GENERIC_FONTS and not f.startswith("var(")][:3]
    lines = [
        ("Fonts, most used first", ", ".join(top_fonts)),
        ("Colors, most used first", ", ".join(c for c, _ in colors.most_common(8))),
        ("Corner radii", ", ".join(r for r, _ in radii.most_common(4))),
    ]
    return "\n".join(f"- {label}: {value}" for label, value in lines if value)


async def fetch_design_tokens(domain: str, pages: dict[str, str]) -> str:
    """Design tokens measured from the employer's own stylesheets, to complement the screenshots."""
    base = f"https://{_host(domain)}"
    home = pages.get(base)
    if home is None:
        return ""
    hrefs = [urljoin(base + "/", _attr(tag, "href")) for tag in _STYLESHEET_RE.findall(home)]
    headers = {"User-Agent": "Mozilla/5.0 (compatible; landing-research/1.0)"}
    css = ""
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=headers) as client:
        for href in [h for h in hrefs if h.startswith("https://")][:MAX_STYLESHEETS]:
            try:
                response = await client.get(href)
            except httpx.HTTPError:
                continue
            if response.status_code == 200:
                css += response.text
    return parse_design_tokens(css)


def logo_slot(logo_url: str, source_url: str) -> Slot:
    """A lp_content row for the logo, declared by the employer's own page."""
    return {"slot": "logo_url", "value": logo_url, "kind": "fact", "confidence": "medium", "source_urls": [source_url], "evidence_quote": None}


def build_cta_mailto(to: str, company_name: str | None, author_name: str, language: str = "en") -> str:
    """mailto: link that opens the visitor's mail client with a ready-to-send reply to the author."""
    if language == "fr":
        company = company_name or "votre équipe"
        subject = f"Re : votre proposition pour {company}"
        body = (
            f"Bonjour {author_name},\r\n\r\n"
            f"J'ai lu votre proposition pour {company} et j'aimerais en discuter.\r\n"
            "Seriez-vous disponible pour un court échange cette semaine ?\r\n\r\n"
            "Bien cordialement,\r\n"
        )
    else:
        company = company_name or "your team"
        subject = f"Re: your proposal for {company}"
        body = (
            f"Hi {author_name},\r\n\r\n"
            f"I looked at your proposal for {company} and I would like to talk about it.\r\n"
            "Are you free for a short call this week?\r\n\r\n"
            "Best,\r\n"
        )
    # quote() with safe="" encodes spaces as %20 and newlines as %0D%0A, as mailto requires.
    return f"mailto:{to}?subject={quote(subject, safe='')}&body={quote(body, safe='')}"
