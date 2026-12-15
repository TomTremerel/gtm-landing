"""Image explorer: tools the template agent may call to find better photos on the company's own site.

Three function tools wrap the existing photo code (image_candidates, measure_images):
  explore_site_images(page)  fetch one page of the site, list its usable photos (ids c1, c2...) and useful links
  look_at_images(ids)        show up to 4 candidates to the model (as image parts, sent by the tool loop)
  use_image(id, slot, reason, replace)  put a candidate in a photo slot image_N_url

Whitelist: a candidate id exists only for a photo found on a page of this site (the home-page photos given
at the start, or a page explored through the tool). The model never passes a URL: an id it did not get from
a tool result is refused. Every page fetch is guarded against SSRF (https, the company's host or one of its
subdomains, public addresses only, redirects re-checked), without cookies or credentials.

Caps per run (a call over a cap returns a text error, never raises):
  MAX_EXPLORE_CALLS explore_site_images, MAX_LOOK_CALLS look_at_images, MAX_TOOL_CALLS calls in all.
Pages are fetched one at a time, cached per run.
"""

import asyncio
import html as html_lib
import ipaddress
import json
import logging
import re
import socket
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import httpx

from landing_content import (
    MAX_CANDIDATES,
    MIN_IMAGE_BYTES,
    _host,
    image_candidates,
    measure_images,
)
from prompts.landing import MAX_IMAGES, MIN_IMAGES, ImageInfo, placeholder

logger = logging.getLogger(__name__)

MAX_EXPLORE_CALLS = 8
MAX_LOOK_CALLS = 6
MAX_TOOL_CALLS = 12
MAX_LOOK_IDS = 4
MAX_LINKS = 15
MAX_REDIRECTS = 3
MAX_PAGE_BYTES = 2_000_000
FETCH_TIMEOUT = 15
USER_AGENT = "Mozilla/5.0 (compatible; landing-research/1.0)"
_HREF_RE = re.compile(r"""<a\b[^>]*?\bhref=(?:"([^"]+)"|'([^']+)')""", re.I)
_ASSET_EXT_RE = re.compile(r"\.(jpe?g|png|webp|gif|svg|ico|pdf|zip|css|js|xml|json|mp4|woff2?)$", re.I)
_USEFUL_RE = re.compile(r"customer|case|stor|about|team|compan|product|solution|industr|blog|career|job|people|work|client|partner", re.I)

Resolver = Callable[[str], Awaitable[bool]]


async def host_is_public(host: str) -> bool:
    """True when the host name resolves only to public addresses (the same rule as the domain check of the API)."""
    try:
        ipaddress.ip_address(host)
        return False  # an IP literal is never accepted as a site host
    except ValueError:
        pass
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


def spec(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


EXPLORE_SPEC = spec(
    "explore_site_images",
    "Fetch one page of the company's own site and list its usable photos (id, natural size, orientation) and links worth exploring next. "
    "Costs time and tokens: explore only a few useful pages (customers, product, about, case studies, blog, careers).",
    {"page": {"type": "string", "description": 'A path on the company site such as "/customers", or a full https URL on the company\'s domain.'}},
    ["page"],
)
LOOK_SPEC = spec(
    "look_at_images",
    f"Look at up to {MAX_LOOK_IDS} candidate photos by id. They are attached in the next message. Look before you use an image.",
    {"ids": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_LOOK_IDS, "description": 'Candidate ids such as "c3".'}},
    ["ids"],
)
USE_SPEC = spec(
    "use_image",
    f"Put a candidate photo in a photo slot image_N_url (N from 1 to {MAX_IMAGES}). A free slot must be the next one after the last used slot. "
    "To replace a photo the page already has, set replace to true. Then use the slot placeholder in the HTML.",
    {
        "id": {"type": "string", "description": 'Candidate id such as "c3".'},
        "slot": {"type": "string", "description": 'Slot name such as "image_3_url" (or just 3).'},
        "reason": {"type": "string", "description": "One short sentence: what the photo shows and which section it fits."},
        "replace": {"type": "boolean", "description": "True to replace a photo that already occupies the slot."},
    },
    ["id", "slot", "reason"],
)


@dataclass
class Candidate:
    id: str
    info: ImageInfo
    page: str  # path or URL of the page it was seen on


@dataclass
class Assignment:
    slot: str
    url: str
    width: int
    height: int
    page: str
    reason: str


@dataclass
class ImageExplorer:
    """The tool state of one generation or retouch run. `specs` are the OpenAI tool definitions, `run` executes a call."""

    domain: str
    pages: dict[str, str] = field(default_factory=dict)  # HTML already fetched, by URL (reused instead of fetched again)
    initial_images: list[ImageInfo] = field(default_factory=list)
    initial_slots: dict[int, str] | None = None  # slot number -> url; default: initial_images in order
    transport: httpx.AsyncBaseTransport | None = None
    resolver: Resolver = host_is_public
    specs: list[dict[str, Any]] = field(default_factory=lambda: [EXPLORE_SPEC, LOOK_SPEC, USE_SPEC])
    candidates: dict[str, Candidate] = field(default_factory=dict)
    slots: dict[int, str] = field(default_factory=dict)
    assignments: dict[str, Assignment] = field(default_factory=dict)
    explore_calls: int = 0
    look_calls: int = 0
    tool_calls: int = 0
    _by_key: dict[str, str] = field(default_factory=dict)
    _pending: list[str] = field(default_factory=list)
    _page_cache: dict[str, str] = field(default_factory=dict)
    _host_ok: dict[str, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.base_host = _host(self.domain)
        for info in self.initial_images:
            self._register(info, "/")
        self.slots = dict(self.initial_slots) if self.initial_slots is not None else {
            n: info.url for n, info in enumerate(self.initial_images[:MAX_IMAGES], start=1)
        }
        self._page_cache.update(self.pages)

    @property
    def names(self) -> set[str]:
        return {s["function"]["name"] for s in self.specs}

    @property
    def image_count(self) -> int:
        """Photo slots the page needs: the highest filled slot, at least MIN_IMAGES."""
        return max([MIN_IMAGES, *self.slots])

    def _register(self, info: ImageInfo, page: str) -> Candidate:
        key = info.url.split("?")[0].lower()
        if key in self._by_key:
            return self.candidates[self._by_key[key]]
        candidate = Candidate(f"c{len(self.candidates) + 1}", info, page)
        self.candidates[candidate.id] = candidate
        self._by_key[key] = candidate.id
        return candidate

    # -- fetching -------------------------------------------------------------------------------

    def _allowed_host(self, host: str) -> bool:
        return host == self.base_host or host.endswith("." + self.base_host)

    async def _public(self, host: str) -> bool:
        if host not in self._host_ok:
            self._host_ok[host] = await self.resolver(host)
        return self._host_ok[host]

    def normalize_page(self, page: str) -> str:
        """The https URL for a path or a full URL of the company's site. Raises ValueError with a short reason."""
        page = (page or "").strip()
        if not page:
            raise ValueError("page is empty")
        if "://" not in page:
            return f"https://{self.base_host}/" + page.lstrip("/")
        parts = urlsplit(page)
        if parts.scheme != "https":
            raise ValueError("only https pages are allowed")
        host = (parts.hostname or "").lower()
        if parts.username or parts.password or not self._allowed_host(host):
            raise ValueError(f"{host or 'that host'} is not the company's site ({self.base_host} or a subdomain)")
        return page.split("#")[0]

    async def fetch_page(self, url: str) -> str:
        """HTML of a page, cached. Raises ValueError with a short reason on any refusal or failure."""
        if url in self._page_cache:
            return self._page_cache[url]
        headers = {"User-Agent": USER_AGENT}
        current = url
        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=False, headers=headers, transport=self.transport, cookies=None) as client:
            for _ in range(MAX_REDIRECTS + 1):
                parts = urlsplit(current)
                host = (parts.hostname or "").lower()
                if parts.scheme != "https" or not self._allowed_host(host):
                    raise ValueError("redirected outside the company's site; refused")
                if not await self._public(host):
                    raise ValueError(f"{host} does not resolve to a public address")
                try:
                    async with client.stream("GET", current) as response:
                        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                            current = urljoin(current, response.headers["location"])
                            continue
                        if response.status_code != 200:
                            raise ValueError(f"HTTP {response.status_code}")
                        if "text/html" not in response.headers.get("content-type", "").lower():
                            raise ValueError("not an HTML page")
                        data = b""
                        async for chunk in response.aiter_bytes():
                            data += chunk
                            if len(data) > MAX_PAGE_BYTES:
                                raise ValueError("page over 2 MB")
                except httpx.HTTPError as error:
                    raise ValueError(f"download failed ({type(error).__name__})") from error
                text = data.decode(response.encoding or "utf-8", errors="replace")
                self._page_cache[url] = text
                return text
        raise ValueError("too many redirects")

    def links_of(self, html: str, page_url: str) -> list[str]:
        """Same-site page paths linked from a page, useful-looking ones first, deduped, at most MAX_LINKS."""
        current = urlsplit(page_url)
        found: dict[str, None] = {}
        for match in _HREF_RE.finditer(html):
            href = html_lib.unescape((match[1] or match[2]).strip())
            if href.startswith(("mailto:", "tel:", "javascript:", "#")):
                continue
            parts = urlsplit(urljoin(page_url, href))
            host = (parts.hostname or "").lower()
            if parts.scheme != "https" or not self._allowed_host(host) or _ASSET_EXT_RE.search(parts.path):
                continue
            path = parts.path.rstrip("/") or "/"
            shown = path if host == current.hostname else f"https://{host}{path}"
            if path != (current.path.rstrip("/") or "/") or host != current.hostname:
                found.setdefault(shown, None)
        links = list(found)
        links.sort(key=lambda link: 0 if _USEFUL_RE.search(link) else 1)
        return links[:MAX_LINKS]

    async def _big_enough(self, client: httpx.AsyncClient, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        if not await self._public(host):
            return False
        try:
            response = await client.head(url, follow_redirects=True)
        except httpx.HTTPError:
            return False
        ok = response.status_code == 200 and response.headers.get("content-type", "").startswith("image/")
        return ok and int(response.headers.get("content-length") or 0) >= MIN_IMAGE_BYTES

    # -- tools ----------------------------------------------------------------------------------

    async def run(self, name: str, arguments: str | dict[str, Any]) -> str:
        """Execute one tool call and return its text result. Never raises."""
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            return "Error: the arguments are not a valid JSON object."
        if name not in self.names:
            return f"Error: unknown tool {name}."
        if self.tool_calls >= MAX_TOOL_CALLS:
            return f"Error: limit of {MAX_TOOL_CALLS} image tool calls reached. Finish the page with create_file."
        self.tool_calls += 1
        try:
            if name == "explore_site_images":
                return await self._explore(str(args.get("page") or ""))
            if name == "look_at_images":
                return self._look(args.get("ids"))
            return self._use(args)
        except Exception as error:  # the model carries on with a short text, whatever went wrong
            logger.exception("image tool %s failed", name)
            return f"Error: {name} failed ({type(error).__name__}). Carry on without it."

    async def _explore(self, page: str) -> str:
        if self.explore_calls >= MAX_EXPLORE_CALLS:
            return f"Error: limit of {MAX_EXPLORE_CALLS} explore_site_images calls reached."
        self.explore_calls += 1
        try:
            url = self.normalize_page(page)
            html = await self.fetch_page(url)
        except ValueError as error:
            return f"Error: could not read {page}: {error}."
        raw = [u for u in image_candidates(html, url)][:MAX_CANDIDATES]
        known = [self.candidates[self._by_key[u.split("?")[0].lower()]] for u in raw if u.split("?")[0].lower() in self._by_key]
        fresh = [u for u in raw if u.split("?")[0].lower() not in self._by_key]
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": USER_AGENT}, transport=self.transport) as client:
            sized = await asyncio.gather(*(self._big_enough(client, u) for u in fresh))
        measured = await measure_images([u for u, ok in zip(fresh, sized) if ok], transport=self.transport)
        shown = path_of(url)
        usable = [*known, *(self._register(info, shown) for info in measured)]
        lines = [f"Page {shown}: {len(usable)} usable image(s) ({len(raw) - len(usable)} other(s) too small, unreadable or not photos)."]
        lines += [
            f"{c.id} · {c.info.size_text} · {c.info.orientation} · seen on {c.page}" for c in usable
        ]
        links = self.links_of(html, url)
        lines.append("Links to explore next: " + (", ".join(links) if links else "none"))
        return "\n".join(lines)

    def _look(self, ids: Any) -> str:
        if self.look_calls >= MAX_LOOK_CALLS:
            return f"Error: limit of {MAX_LOOK_CALLS} look_at_images calls reached."
        if not isinstance(ids, list) or not ids:
            return "Error: ids must be a non-empty list of candidate ids."
        self.look_calls += 1
        wanted = [str(i).strip().lower() for i in ids][:MAX_LOOK_IDS]
        unknown = [i for i in wanted if i not in self.candidates]
        shown = [i for i in wanted if i in self.candidates]
        self._pending.extend(shown)
        note = f" Unknown ids ignored: {', '.join(unknown)}." if unknown else ""
        over = f" Only the first {MAX_LOOK_IDS} ids are shown." if len(ids) > MAX_LOOK_IDS else ""
        return f"{len(shown)} image(s) attached in the next message ({', '.join(shown) or 'none'}).{note}{over}"

    def take_image_parts(self) -> list[dict[str, Any]]:
        """Image parts of the candidates asked for with look_at_images since the last call (caption then image)."""
        parts: list[dict[str, Any]] = []
        for cid in self._pending:
            info = self.candidates[cid].info
            parts.append({"type": "text", "text": f"{cid} — natural size {info.size_text} px, {info.orientation}"})
            if info.preview:
                parts.append({"type": "image_url", "image_url": {"url": info.preview, "detail": "low"}})
        self._pending = []
        return parts

    def _use(self, args: dict[str, Any]) -> str:
        cid = str(args.get("id") or "").strip().lower()
        candidate = self.candidates.get(cid)
        if candidate is None:
            return f"Error: unknown image id {cid or '(empty)'}. Only ids returned by explore_site_images are valid."
        match = re.fullmatch(r"(?:image_)?(\d{1,2})(?:_url)?", str(args.get("slot") or "").strip().lower())
        number = int(match[1]) if match else 0
        if not 1 <= number <= MAX_IMAGES:
            return f"Error: slot must be image_1_url to image_{MAX_IMAGES}_url."
        replace = args.get("replace") is True
        current = self.slots.get(number)
        if current and not replace:
            return f"Error: image_{number}_url already has a photo. Set replace to true to replace it, or choose another slot."
        if not current and number > max([0, *self.slots]) + 1:
            return f"Error: slot image_{number}_url is not next: the next free slot is image_{max([0, *self.slots]) + 1}_url."
        taken = next((n for n, url in self.slots.items() if url == candidate.info.url and n != number), None)
        if taken:
            return f"Error: {cid} is already in image_{taken}_url."
        reason = " ".join(str(args.get("reason") or "").split())[:120]
        slot = f"image_{number}_url"
        self.slots[number] = candidate.info.url
        self.assignments[slot] = Assignment(slot, candidate.info.url, candidate.info.width, candidate.info.height, candidate.page, reason)
        info = candidate.info
        return (
            f"{cid} is now {placeholder(slot)} ({info.size_text} px, {info.orientation}, aspect-[{info.width}/{info.height}], max natural width {info.width}px). "
            f"Use {placeholder(slot)} in the HTML in its own wrapper with data-if=\"{slot}\" and list it in image_notes."
        )


def path_of(url: str) -> str:
    parts = urlsplit(url)
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
