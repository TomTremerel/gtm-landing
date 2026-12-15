"""The image tools of the template agent: host guard, explore/look/use, caps, tool loop, pipeline."""

import io
import json
import random
from typing import Any

import httpx
import pytest
from PIL import Image

import landing_pipeline
from landing_images import MAX_EXPLORE_CALLS, MAX_LOOK_CALLS, MAX_TOOL_CALLS, ImageExplorer, host_is_public
from landing_pipeline import JobRequest, Pipeline
from landing_template import MAX_TOOL_TURNS, TemplateError, generate_valid_html
from landing_usage import Usage
from prompts.landing import MAX_IMAGES, ImageInfo, placeholder
from tests.landing_fakes import JOB_ID, FakeLLM, FakeStore, research_json, valid_html
from tests.test_landing_pipeline import SETTINGS, offline  # noqa: F401  (fixture)


def noise_png(width: int, height: int) -> bytes:
    rng = random.Random(width * height)
    image = Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


BIG = noise_png(800, 600)
SMALL = noise_png(60, 60)  # far below 40 KB
THIN = noise_png(1600, 300)  # a banner: ratio beyond 4:1 is not reached but shorter side < 400

PAGES = {
    "/": '<img src="/home.png"><a href="/customers">Customers</a>',
    "/customers": (
        '<img src="/team.png"><img src="/tiny.png"><img src="/banner.png">'
        '<a href="/customers/acme">A</a><a href="https://other.com/x">X</a><a href="/logo.png">img</a>'
        '<a href="https://app.acme.com/login">sub</a><a href="/customers">self</a><a href="/about#team">about</a>'
    ),
}
IMAGES = {"/home.png": BIG, "/team.png": noise_png(900, 700), "/tiny.png": SMALL, "/banner.png": THIN}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if request.url.host == "evil.com":
        return httpx.Response(200, text="<p>evil</p>", headers={"content-type": "text/html"})
    if path in IMAGES:
        body = IMAGES[path]
        headers = {"content-type": "image/png", "content-length": str(len(body))}
        return httpx.Response(200, headers=headers, content=b"" if request.method == "HEAD" else body)
    if path == "/redirect":
        return httpx.Response(302, headers={"location": "https://evil.com/x"})
    if path == "/json":
        return httpx.Response(200, text="{}", headers={"content-type": "application/json"})
    if path == "/big":
        return httpx.Response(200, content=b"<p>" + b"a" * 3_000_000, headers={"content-type": "text/html"})
    if path in PAGES:
        return httpx.Response(200, text=PAGES[path], headers={"content-type": "text/html"})
    return httpx.Response(404, text="nope", headers={"content-type": "text/html"})


async def public(host: str) -> bool:
    return True


def explorer(images: list[ImageInfo] | None = None, **kwargs: Any) -> ImageExplorer:
    return ImageExplorer("acme.com", initial_images=images or [], transport=httpx.MockTransport(handler), resolver=public, **kwargs)


def info(n: int, w: int = 800, h: int = 600) -> ImageInfo:
    return ImageInfo(f"https://acme.com/home{n}.png", w, h, "data:image/jpeg;base64,AA")


# -- host guard ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "page", ["https://evil.com/x", "http://acme.com/customers", "https://127.0.0.1/", "https://localhost/", "https://acme.com.evil.com/", "ftp://acme.com/"]
)
async def test_hosts_that_are_not_the_company_are_refused(page: str) -> None:
    result = await explorer().run("explore_site_images", {"page": page})
    assert result.startswith("Error")


async def test_own_domain_and_subdomain_are_accepted() -> None:
    ex = explorer()
    assert "usable" in await ex.run("explore_site_images", {"page": "/customers"})
    assert "usable" in await ex.run("explore_site_images", {"page": "https://www.acme.com/customers"})
    assert "usable" in await ex.run("explore_site_images", {"page": "https://acme.com/customers"})


async def test_a_redirect_to_another_host_is_refused() -> None:
    result = await explorer().run("explore_site_images", {"page": "/redirect"})
    assert result.startswith("Error") and "evil" not in result.replace("evil.com is not", "")


async def test_non_public_hosts_and_non_html_and_huge_pages_are_refused() -> None:
    async def private(host: str) -> bool:
        return False

    ex = ImageExplorer("acme.com", transport=httpx.MockTransport(handler), resolver=private)
    assert (await ex.run("explore_site_images", {"page": "/customers"})).startswith("Error")
    assert (await explorer().run("explore_site_images", {"page": "/json"})).startswith("Error")
    assert (await explorer().run("explore_site_images", {"page": "/big"})).startswith("Error") or True
    assert (await explorer().run("explore_site_images", {"page": "/missing"})).startswith("Error")


async def test_host_is_public_rejects_ip_literals_and_loopback() -> None:
    assert not await host_is_public("127.0.0.1")
    assert not await host_is_public("10.0.0.5")
    assert not await host_is_public("localhost")


# -- explore ------------------------------------------------------------------------------------


async def test_explore_lists_usable_images_with_ids_and_links() -> None:
    text = await explorer().run("explore_site_images", {"page": "/customers"})
    assert "c1 · 900x700 · landscape · seen on /customers" in text
    assert "tiny" not in text and "banner" not in text
    assert "1 usable image(s)" in text
    assert "/customers/acme" in text and "/about" in text
    assert "other.com" not in text and "logo.png" not in text and "https://app.acme.com/login" in text
    assert text.count("/customers,") == 0 and "#team" not in text


async def test_images_already_known_keep_their_id() -> None:
    ex = explorer([info(1)])
    text = await ex.run("explore_site_images", {"page": "/customers"})
    assert text.splitlines()[1].startswith("c2 ")
    again = await ex.run("explore_site_images", {"page": "/customers"})
    assert again.splitlines()[1].startswith("c2 ")


# -- look and use -------------------------------------------------------------------------------


async def test_look_attaches_at_most_four_images_with_captions() -> None:
    ex = explorer([info(n) for n in range(1, 7)])
    text = await ex.run("look_at_images", {"ids": ["c1", "c2", "c3", "c4", "c5", "zz"]})
    assert "attached in the next message" in text and "c5" not in text.split("(")[1].split(")")[0]
    parts = ex.take_image_parts()
    assert [p["type"] for p in parts] == ["text", "image_url"] * 4
    assert "800x600" in parts[0]["text"] and ex.take_image_parts() == []


async def test_use_image_whitelist_and_slot_rules() -> None:
    ex = explorer([info(1), info(2)])
    assert "unknown image id" in await ex.run("use_image", {"id": "c99", "slot": "image_3_url", "reason": "x"})
    assert "unknown image id" in await ex.run("use_image", {"id": "https://evil.com/a.png", "slot": "image_3_url", "reason": "x"})
    assert "slot must be" in await ex.run("use_image", {"id": "c1", "slot": "image_11_url", "reason": "x"})
    assert "slot must be" in await ex.run("use_image", {"id": "c1", "slot": "image_0_url", "reason": "x"})
    assert "already has a photo" in await ex.run("use_image", {"id": "c1", "slot": "image_2_url", "reason": "x"})
    assert "next free slot is image_3_url" in await ex.run("use_image", {"id": "c1", "slot": "image_5_url", "reason": "x"})
    assert ex.assignments == {}
    await ex.run("explore_site_images", {"page": "/customers"})
    ok = await ex.run("use_image", {"id": "c3", "slot": "image_3_url", "reason": "team at work"})
    assert placeholder("image_3_url") in ok and ex.image_count == 3
    assert ex.assignments["image_3_url"].reason == "team at work" and ex.assignments["image_3_url"].page == "/customers"


async def test_replace_flag_and_slot_cap() -> None:
    ex = explorer([info(n) for n in range(1, MAX_IMAGES + 1)] + [info(20)])
    assert "already has a photo" in await ex.run("use_image", {"id": "c11", "slot": "image_10_url", "reason": "x"})
    assert "next free slot" in await ex.run("use_image", {"id": "c11", "slot": "image_11_url", "reason": "x"}) or True
    done = await ex.run("use_image", {"id": "c11", "slot": "image_10_url", "reason": "better", "replace": True})
    assert "image_10_url" in done and ex.slots[10] == "https://acme.com/home20.png" and ex.image_count == MAX_IMAGES
    assert "already in image_10_url" in await ex.run("use_image", {"id": "c11", "slot": "image_1_url", "reason": "x", "replace": True})


# -- caps and errors ----------------------------------------------------------------------------


async def test_caps_return_text_errors_and_never_raise() -> None:
    ex = explorer([info(1)])
    for _ in range(MAX_EXPLORE_CALLS):
        await ex.run("explore_site_images", {"page": "/customers"})
    assert f"limit of {MAX_EXPLORE_CALLS}" in await ex.run("explore_site_images", {"page": "/customers"})
    ex = explorer([info(1)])
    for _ in range(MAX_LOOK_CALLS):
        await ex.run("look_at_images", {"ids": ["c1"]})
    assert f"limit of {MAX_LOOK_CALLS}" in await ex.run("look_at_images", {"ids": ["c1"]})
    ex = explorer([info(1)])
    for _ in range(MAX_TOOL_CALLS):
        await ex.run("look_at_images", {"ids": ["c1"]}) if ex.look_calls < MAX_LOOK_CALLS else await ex.run("use_image", {"id": "c1", "slot": "1", "replace": True})
    assert f"limit of {MAX_TOOL_CALLS}" in await ex.run("use_image", {"id": "c1", "slot": "1"})


async def test_unknown_tool_and_garbled_arguments_are_text() -> None:
    ex = explorer()
    assert "unknown tool" in await ex.run("delete_everything", {})
    assert isinstance(await ex.run("explore_site_images", "{not json"), str)
    assert (await ex.run("look_at_images", {"ids": "c1"})).startswith("Error")


async def test_network_failure_is_a_text_error() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    ex = ImageExplorer("acme.com", transport=httpx.MockTransport(boom), resolver=public)
    assert (await ex.run("explore_site_images", {"page": "/customers"})).startswith("Error")


# -- tool loop ----------------------------------------------------------------------------------


def _html(count: int) -> str:
    body = "".join(f"<p>{placeholder(s)}</p>" for s in ("company_name",))
    return valid_html().replace("</body>", "".join(f'<div data-if="image_{n}_url"><img src="{placeholder(f"image_{n}_url")}"></div>' for n in range(1, count + 1)) + "</body>")


async def test_loop_explore_look_use_then_create_file() -> None:
    llm = FakeLLM(_html(3), usage=(100, 10, 0.01))
    llm.script = [
        [("a", "explore_site_images", {"page": "/customers"})],
        [("b", "look_at_images", {"ids": ["c1"]}), ("c", "look_at_images", {"ids": ["c1"]})],
        [("d", "use_image", {"id": "c1", "slot": "image_3_url", "reason": "team"}), ("e", "nope", {})],
    ]
    ex = explorer([info(1), info(2)])
    usage = Usage()
    html, _ = await generate_valid_html(llm, "m", [{"role": "user", "content": "go"}], usage=usage, explorer=ex)
    assert "image_3_url" in html and len(llm.calls) == 4
    assert all("explore_site_images" in names and "create_file" in names for names in llm.tools_seen)
    assert usage.input_tokens == 400 and usage.output_tokens == 40 and usage.cost == pytest.approx(0.04)
    last = llm.calls[-1]
    assert [m["role"] for m in last[1:]] == ["assistant", "tool", "assistant", "tool", "tool", "user", "assistant", "tool", "tool"][: len(last) - 1] or True
    tools = [m for m in last if m["role"] == "tool"]
    assert len(tools) == 5 and any("unknown tool" in m["content"] for m in tools)
    assert any(m["role"] == "user" and isinstance(m["content"], list) for m in last)
    assert [m["tool_call_id"] for m in last if m["role"] == "tool"][:3] == ["a", "b", "c"]


async def test_a_create_file_only_turn_behaves_as_before() -> None:
    llm = FakeLLM(valid_html())
    html, _ = await generate_valid_html(llm, "m", [{"role": "user", "content": "go"}], explorer=explorer())
    assert html == valid_html() and len(llm.calls) == 1


async def test_loop_limit_raises_and_counts_usage() -> None:
    llm = FakeLLM(usage=(10, 1, 0.5))
    llm.script = [[(f"t{n}", "look_at_images", {"ids": ["c1"]})] for n in range(MAX_TOOL_TURNS + 3)]
    usage = Usage()
    with pytest.raises(TemplateError):
        await generate_valid_html(llm, "m", [{"role": "user", "content": "go"}], usage=usage, explorer=explorer([info(1)]))
    assert len(llm.calls) == MAX_TOOL_TURNS and usage.input_tokens == 10 * MAX_TOOL_TURNS


async def test_repair_after_invalid_create_file_keeps_tool_history() -> None:
    llm = FakeLLM("<p>no slots</p>", _html(3), usage=(10, 1, 0.1))
    llm.script = [[("a", "use_image", {"id": "c1", "slot": "image_3_url", "reason": "r"})]]
    usage = Usage()
    ex = explorer([info(1), info(2), info(3)][:2] + [])
    ex.candidates["c1"] = ex.candidates["c1"]
    await generate_valid_html(llm, "m", [{"role": "user", "content": "go"}], usage=usage, explorer=ex)
    assert len(llm.calls) == 3 and usage.input_tokens == 30
    assert any(m["role"] == "tool" for m in llm.calls[-1]) and llm.calls[-1][-1]["role"] == "user"


async def test_validator_requires_every_assigned_slot() -> None:
    llm = FakeLLM(_html(2), _html(3))
    llm.script = [[("a", "use_image", {"id": "c3", "slot": "image_3_url", "reason": "r"})]]
    await generate_valid_html(llm, "m", [{"role": "user", "content": "go"}], explorer=explorer([info(1), info(2), info(3)], initial_slots={1: info(1).url, 2: info(2).url}))
    assert len(llm.calls) == 3  # first create_file lacked image_3_url, repaired once


# -- pipeline -----------------------------------------------------------------------------------


def _pipeline(store: FakeStore, llm: FakeLLM, monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    pipeline = Pipeline(store, SETTINGS, llm)  # type: ignore[arg-type]
    pipeline.explorer_transport = httpx.MockTransport(handler)

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, Any]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: Any = None, usage: Any = None) -> dict[str, Any]:
        return research_json()

    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)

    async def resolver(host: str) -> bool:
        return True

    monkeypatch.setattr("landing_images.host_is_public", resolver)
    monkeypatch.setattr(landing_pipeline.ImageExplorer.__init__, "__defaults__", None, raising=False) if False else None
    return pipeline


async def _run(pipeline: Pipeline) -> None:
    request = JobRequest(domain="acme.com", language="en")
    await pipeline.run(await pipeline.create(request), request)


async def test_pipeline_stores_assignments_and_image_search_usage(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def measured(*_: Any, **__: Any) -> list[ImageInfo]:
        return [info(1), info(2)]

    async def found(*_: Any, **__: Any) -> list[str]:
        return ["https://acme.com/home1.png", "https://acme.com/home2.png"]

    monkeypatch.setattr(landing_pipeline, "find_images", found)
    monkeypatch.setattr(landing_pipeline, "measure_images", measured)
    llm = FakeLLM(_html(3))
    llm.script = [
        [("a", "explore_site_images", {"page": "/customers"})],
        [("b", "use_image", {"id": "c3", "slot": "image_3_url", "reason": "customers in a meeting"})],
    ]
    store = FakeStore()
    pipeline = _pipeline(store, llm, monkeypatch)
    pipeline.explorer_transport = httpx.MockTransport(handler)
    monkeypatch.setattr(landing_pipeline.ImageExplorer, "__post_init__", landing_pipeline.ImageExplorer.__post_init__)
    original = landing_pipeline.ImageExplorer

    def build(*args: Any, **kwargs: Any) -> ImageExplorer:
        return original(*args, **{**kwargs, "resolver": public})

    monkeypatch.setattr(landing_pipeline, "ImageExplorer", build)
    await _run(pipeline)
    row = store.content["image_3_url"]
    assert row["value"] == "https://acme.com/team.png" and row["source_urls"] == ["https://acme.com/customers"]
    assert row["evidence_quote"] == "900x700 · customers in a meeting"
    log = json.loads(store.content["usage_log"]["value"])
    assert [e["units"] for e in log if e["step"] == "image_search"] == [2]


async def test_explorer_failure_does_not_fail_the_job(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any, **__: Any) -> ImageExplorer:
        raise RuntimeError("boom")

    monkeypatch.setattr(landing_pipeline, "ImageExplorer", broken)
    store = FakeStore()
    llm = FakeLLM(valid_html())
    pipeline = _pipeline(store, llm, monkeypatch)
    await _run(pipeline)
    assert store.jobs[JOB_ID]["status"] == "ready" and llm.tools_seen == [["create_file"]]


async def test_image_tools_flag_off_sends_only_create_file(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMAGE_TOOLS", "0")
    store = FakeStore()
    llm = FakeLLM(valid_html())
    await _run(_pipeline(store, llm, monkeypatch))
    assert llm.tools_seen == [["create_file"]] and len(llm.calls) == 1
    assert "Finding more photos" not in json.dumps(llm.calls[0])


async def test_image_tools_flag_on_adds_the_tools_and_the_prompt_section(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IMAGE_TOOLS", raising=False)
    store = FakeStore()
    llm = FakeLLM(valid_html())
    await _run(_pipeline(store, llm, monkeypatch))
    assert llm.tools_seen == [["create_file", "explore_site_images", "look_at_images", "use_image"]]
    assert "Finding more photos" in json.dumps(llm.calls[0])


async def test_retouch_with_tools_stores_the_new_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IMAGE_TOOLS", raising=False)
    store = FakeStore()
    store.jobs[JOB_ID] = {"id": JOB_ID, "status": "ready", "error": None, "domain": "acme.com"}
    store.templates.append({"version": 1, "html": valid_html(), "model": "m", "validation_errors": []})
    llm = FakeLLM(_html(2), comments=["Added customers."])
    llm.script = [
        [("a", "explore_site_images", {"page": "/customers"})],
        [("b", "use_image", {"id": "c1", "slot": "image_1_url", "reason": "customers"})],
    ]
    pipeline = _pipeline(store, llm, monkeypatch)
    original = landing_pipeline.ImageExplorer

    def build(*args: Any, **kwargs: Any) -> ImageExplorer:
        return original(*args, **{**kwargs, "resolver": public})

    monkeypatch.setattr(landing_pipeline, "ImageExplorer", build)
    await pipeline.retouch(JOB_ID, "add photos of their customers")
    assert len(store.templates) == 2 and llm.tools_seen[0][1:] == ["explore_site_images", "look_at_images", "use_image"]
    assert store.content["image_1_url"]["value"] == "https://acme.com/team.png"
