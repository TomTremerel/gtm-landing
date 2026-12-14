"""Can the target company's own site be shown in an iframe next to the generated page?"""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

MAX_REDIRECTS = 3
TIMEOUT_SECONDS = 15
REDIRECT_STATUSES = (301, 302, 303, 307, 308)


def embedding_blocker(headers: Mapping[str, str]) -> str | None:
    """A short French reason when the response forbids framing, None when a browser would show it."""
    lowered = {name.lower(): value for name, value in headers.items()}
    if "x-frame-options" in lowered:
        return f"Le site interdit l'affichage dans un cadre (X-Frame-Options : {lowered['x-frame-options'].strip()})."
    # Several policies may be joined with commas; the browser enforces all of them, so one block is enough.
    for policy in lowered.get("content-security-policy", "").split(","):
        for directive in policy.split(";"):
            name, *sources = directive.split() or [""]
            if name.lower() == "frame-ancestors" and not {"*", "https:"} & set(sources):
                return "Le site limite les cadres autorisés (CSP frame-ancestors)."
    return None


def _answer(url: str, embeddable: bool, reason: str | None) -> dict[str, Any]:
    return {"url": url, "embeddable": embeddable, "reason": reason}


async def inspect_original(
    domain: str,
    validate_host: Callable[[str], Awaitable[Any]],
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Fetch the headers of https://domain, following up to MAX_REDIRECTS redirects by hand so that every
    hop is checked by validate_host (it raises ValueError for a non-public host). Never raises."""
    url = f"https://{domain}"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=transport, follow_redirects=False) as client:
            for _ in range(MAX_REDIRECTS + 1):
                parts = urlsplit(url)
                if parts.scheme != "https" or not parts.hostname or parts.port not in (None, 443):
                    return _answer(url, False, "Le site redirige vers une adresse non sécurisée.")
                await validate_host(parts.hostname)
                async with client.stream("GET", url) as response:  # the body is never read
                    location = response.headers.get("location")
                    if response.status_code not in REDIRECT_STATUSES or not location:
                        reason = embedding_blocker(response.headers)
                        return _answer(url, reason is None, reason)
                url = urljoin(url, location)
    except ValueError:
        return _answer(url, False, "Le site redirige vers une adresse non publique.")
    except httpx.HTTPError:
        return _answer(url, False, "Le site est injoignable pour vérifier son affichage.")
    return _answer(url, False, "Le site enchaîne trop de redirections.")
