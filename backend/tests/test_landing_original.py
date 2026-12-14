import httpx
import pytest

from landing_original import embedding_blocker, inspect_original


@pytest.mark.parametrize(
    "headers, blocked",
    [
        ({}, False),
        ({"X-Frame-Options": "DENY"}, True),
        ({"x-frame-options": "SAMEORIGIN"}, True),
        ({"Content-Security-Policy": "frame-ancestors 'none'"}, True),
        ({"content-security-policy": "default-src 'self'; frame-ancestors 'self'"}, True),
        ({"Content-Security-Policy": "frame-ancestors *"}, False),
        ({"Content-Security-Policy": "frame-ancestors https:"}, False),
        ({"Content-Security-Policy": "default-src 'self'"}, False),
        ({"Content-Security-Policy": "frame-ancestors *, frame-ancestors 'self'"}, True),
        ({"Content-Security-Policy": "frame-ancestors 'self', script-src 'none'"}, True),
        ({"Content-Security-Policy": "script-src 'none', frame-ancestors https:"}, False),
    ],
)
def test_embedding_blocker_reads_both_headers(headers: dict[str, str], blocked: bool) -> None:
    reason = embedding_blocker(headers)
    assert (reason is not None) == blocked
    assert reason is None or "Le site" in reason


async def _public(host: str) -> None:
    if host.startswith("internal"):
        raise ValueError("not public")


def _transport(routes: dict[str, httpx.Response]) -> tuple[httpx.MockTransport, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return routes[str(request.url)]

    return httpx.MockTransport(handler), seen


def redirect(to: str) -> httpx.Response:
    return httpx.Response(302, headers={"Location": to})


async def test_a_page_without_framing_headers_is_embeddable() -> None:
    transport, _ = _transport({"https://acme.com": httpx.Response(200, text="<p>hi</p>")})
    assert await inspect_original("acme.com", _public, transport) == {"url": "https://acme.com", "embeddable": True, "reason": None}


async def test_a_blocking_header_is_reported_with_a_reason() -> None:
    transport, _ = _transport({"https://acme.com": httpx.Response(200, headers={"X-Frame-Options": "DENY"})})
    result = await inspect_original("acme.com", _public, transport)
    assert result["embeddable"] is False and "X-Frame-Options" in result["reason"]


async def test_redirects_are_followed_and_the_final_headers_decide() -> None:
    transport, seen = _transport({
        "https://acme.com": redirect("https://www.acme.com/fr"),
        "https://www.acme.com/fr": redirect("/home"),
        "https://www.acme.com/home": httpx.Response(200, headers={"Content-Security-Policy": "frame-ancestors 'none'"}),
    })
    validated: list[str] = []

    async def validate(host: str) -> None:
        validated.append(host)

    result = await inspect_original("acme.com", validate, transport)
    assert seen == ["https://acme.com", "https://www.acme.com/fr", "https://www.acme.com/home"]
    assert validated == ["acme.com", "www.acme.com", "www.acme.com"]
    assert result["url"] == "https://www.acme.com/home" and result["embeddable"] is False


async def test_a_redirect_to_a_non_public_host_is_refused_before_any_request() -> None:
    transport, seen = _transport({"https://acme.com": redirect("https://internal.corp/admin")})
    result = await inspect_original("acme.com", _public, transport)
    assert result["embeddable"] is False and "non publique" in result["reason"]
    assert seen == ["https://acme.com"]


async def test_a_redirect_loop_stops_after_three_redirects() -> None:
    transport, seen = _transport({"https://acme.com": redirect("https://acme.com/a"), "https://acme.com/a": redirect("https://acme.com")})
    result = await inspect_original("acme.com", _public, transport)
    assert result["embeddable"] is False and "redirections" in result["reason"]
    assert len(seen) == 4


async def test_a_redirect_to_plain_http_is_refused() -> None:
    transport, seen = _transport({"https://acme.com": redirect("http://acme.com/")})
    result = await inspect_original("acme.com", _public, transport)
    assert result["embeddable"] is False and "non sécurisée" in result["reason"]
    assert seen == ["https://acme.com"]


async def test_a_network_error_never_raises() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    result = await inspect_original("acme.com", _public, httpx.MockTransport(boom))
    assert result["embeddable"] is False and "injoignable" in result["reason"]
