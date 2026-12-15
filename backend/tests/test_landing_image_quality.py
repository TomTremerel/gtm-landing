"""Photos of the company's site: measured, filtered, shown to the template model, and described in the admin."""

import io

import httpx
import pytest
from PIL import Image

import landing_pipeline
from landing_content import MAX_CANDIDATES, image_slots, measure_images, read_image, reject_reason
from landing_pipeline import JobRequest, Pipeline
from landing_template import generate_template
from prompts.landing import (
    ImageInfo,
    build_landing_prompt_messages,
    build_retouch_messages,
    parse_image_notes,
    placeholder,
)
from tests.landing_fakes import FakeLLM, FakeStore, research_json, valid_html
from tests.test_landing_images import html_with_images
from tests.test_landing_pipeline import SETTINGS


def picture(width: int, height: int, fmt: str = "PNG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (120, 80, 200)).save(buffer, fmt)
    return buffer.getvalue()


def site(files: dict[str, bytes]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = files.get(request.url.path.lstrip("/"))
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_small_banner_and_unreadable_photos_are_dropped_and_the_others_measured() -> None:
    files = {
        "ok.png": picture(1600, 900),
        "ok.jpg": picture(900, 1200, "JPEG"),
        "tiny.png": picture(300, 300),
        "thin.png": picture(2000, 300),
        "banner.png": picture(2400, 500),
        "broken.png": b"not an image at all",
        "huge.png": b"\0" * 3_100_000,
    }
    rejected: list[tuple[str, str]] = []
    urls = [f"https://cdn.co/{name}" for name in (*files, "missing.png")]
    kept = await measure_images(urls, rejected, transport=site(files))

    assert [(i.url.rsplit("/", 1)[1], i.width, i.height) for i in kept] == [("ok.png", 1600, 900), ("ok.jpg", 900, 1200)]
    reasons = {url.rsplit("/", 1)[1]: why for url, why in rejected}
    assert reasons["tiny.png"].startswith("too small") and reasons["thin.png"].startswith("too small")
    assert reasons["banner.png"].startswith("banner")
    assert reasons["broken.png"] == "unreadable image" and reasons["huge.png"] == "file over 3 MB" and reasons["missing.png"] == "HTTP 404"


def test_the_thresholds_of_the_dimension_filter() -> None:
    assert reject_reason(400, 500) is None  # 200 000 px, shorter side 400
    assert reject_reason(399, 800) and reject_reason(500, 399)
    assert reject_reason(600, 300)  # area 180 000
    assert reject_reason(2000, 500) is None and reject_reason(2001, 500)  # 4:1 is the limit
    assert reject_reason(500, 2001)


def test_the_preview_is_downscaled_to_768_px_and_keeps_the_real_size() -> None:
    width, height, preview = read_image(picture(2400, 1200))
    assert (width, height) == (2400, 1200) and preview.startswith("data:image/jpeg;base64,")
    sample = Image.open(io.BytesIO(__import__("base64").b64decode(preview.split(",", 1)[1])))
    assert max(sample.size) == 768 and sample.size == (768, 384)
    small = Image.open(io.BytesIO(__import__("base64").b64decode(read_image(picture(500, 500))[2].split(",", 1)[1])))
    assert small.size == (500, 500)  # never upscaled


def info(n: int, width: int = 1600, height: int = 900) -> ImageInfo:
    return ImageInfo(url=f"https://cdn.co/{n}.jpg", width=width, height=height, preview=f"data:image/jpeg;base64,P{n}")


def test_the_images_and_their_sizes_reach_the_template_call_in_the_same_user_message() -> None:
    infos = [info(1), info(2, 900, 1200), info(3, 800, 800)]
    messages = build_landing_prompt_messages(["data:image/png;base64,AA"], "en", "", "", 3, infos)
    content = messages[-1]["content"]
    texts = [p["text"] for p in content if p["type"] == "text"]
    urls = [p["image_url"]["url"] for p in content if p["type"] == "image_url"]
    assert urls == ["data:image/png;base64,AA", "data:image/jpeg;base64,P1", "data:image/jpeg;base64,P2", "data:image/jpeg;base64,P3"]
    assert "image_1_url — natural size 1600x900 px, landscape" in texts
    assert "image_2_url — natural size 900x1200 px, portrait" in texts
    assert "image_3_url — natural size 800x800 px, square" in texts
    prompt = texts[-1]
    for needle in ("aspect-[1600/900]", "object-contain", "object-position", "1.5x", "NEVER in the Customers, Competitors or Lookalikes", "image_N_url", "image_notes"):
        assert needle in prompt
    assert "Every photo listed above" in prompt


def test_the_outline_style_has_the_photos_as_its_only_images_and_a_site_without_photos_none() -> None:
    with_photos = build_landing_prompt_messages([], "en", "", "outline", 2, [info(1), info(2)])[-1]["content"]
    assert len([p for p in with_photos if p["type"] == "image_url"]) == 2
    without = build_landing_prompt_messages(["data:image/png;base64,AA"], "en", "", "", 2, [])[-1]["content"]
    assert len([p for p in without if p["type"] == "image_url"]) == 1 and "hard rules" not in without[-1]["text"].lower()


def test_at_most_ten_images_are_sent() -> None:
    content = build_landing_prompt_messages([], "en", "", "", 10, [info(n) for n in range(1, 14)])[-1]["content"]
    assert len([p for p in content if p["type"] == "image_url"]) == 10


def test_the_retouch_agent_sees_the_photos_of_the_slots_the_page_uses() -> None:
    messages = build_retouch_messages(
        html_with_images(3), "move the team photo to the hero", {"image_1_url": True, "image_2_url": True, "image_3_url": False},
        {"image_1_url": info(1), "image_2_url": info(2, 900, 1200), "image_3_url": info(3)},
    )
    content = messages[-1]["content"]
    assert [p["image_url"]["url"] for p in content if p["type"] == "image_url"] == ["data:image/jpeg;base64,P1", "data:image/jpeg;base64,P2"]
    prompt = content[-1]["text"]
    assert "image_2_url — natural size 900x1200 px, portrait" in [p["text"] for p in content if p["type"] == "text"]
    assert "900x1200 px, portrait" in prompt and "never crop" in prompt and "product_ui" in prompt
    plain = build_retouch_messages(html_with_images(2), "x", {"image_1_url": True})
    assert isinstance(plain[-1]["content"], str)  # without photos the message is plain text, as before


def test_notes_are_parsed_defensively() -> None:
    raw = "image_1_url: customer · Two chefs in a kitchen\n- image_2_url: product_ui · Dashboard\nimage_99_url: ignored\nrandom line\nimage_3_url:"
    assert parse_image_notes(raw) == {"image_1_url": "customer · Two chefs in a kitchen", "image_2_url": "product_ui · Dashboard"}
    for garbage in (None, 12, ["a"], "", "no colon", {"image_1_url": "x"}):
        assert parse_image_notes(garbage) == {}
    assert len(parse_image_notes("image_1_url: " + "x" * 500)["image_1_url"]) == 140


def test_the_content_row_carries_the_description_and_the_size() -> None:
    rows = image_slots(["https://a/1.jpg", "https://a/2.jpg"], "https://a", {"image_1_url": "kind: team · subject: The team"}, ["1600x900", "900x1200"])
    assert rows[0]["evidence_quote"] == "kind: team · subject: The team · 1600x900"
    assert rows[1]["evidence_quote"] == "900x1200"  # no note: the size is kept anyway
    assert image_slots(["https://a/1.jpg"], "https://a")[0]["evidence_quote"] is None


@pytest.mark.asyncio
async def test_generate_template_collects_the_notes_and_garbled_notes_never_fail() -> None:
    llm = FakeLLM(html_with_images(2))
    llm.image_notes = "image_1_url: office · Open space\nimage_2_url: people"
    notes: dict[str, str] = {}
    await generate_template(llm, "m", images=["data:image/png;base64,AA"], language="en", image_count=2, image_infos=[info(1), info(2)], notes=notes)  # type: ignore[arg-type]
    assert notes == {"image_1_url": "office · Open space", "image_2_url": "people"}
    llm = FakeLLM(html_with_images(2))
    llm.image_notes = 42
    notes = {}
    await generate_template(llm, "m", images=["data:image/png;base64,AA"], language="en", image_count=2, notes=notes)  # type: ignore[arg-type]
    assert notes == {}


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(*_: object, **__: object) -> None:
        return None

    async def pages(domain: str) -> dict[str, str]:
        return {"home": "<html></html>"}

    monkeypatch.setattr(landing_pipeline, "fetch_employer_pages", pages)
    monkeypatch.setattr(landing_pipeline, "find_logo", none)


async def run_job(monkeypatch: pytest.MonkeyPatch, found: list[str], measured: list[ImageInfo], llm: FakeLLM) -> tuple[FakeStore, FakeLLM]:
    async def find_images(domain: str, pages: dict[str, str], count: int = 10) -> list[str]:
        assert count == MAX_CANDIDATES
        return found

    async def measure(urls: list[str], *_: object, **__: object) -> list[ImageInfo]:
        assert urls == found
        return measured

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, object]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: object = None, usage: object = None) -> dict[str, object]:
        return research_json()

    monkeypatch.setattr(landing_pipeline, "find_images", find_images)
    monkeypatch.setattr(landing_pipeline, "measure_images", measure)
    store, request = FakeStore(), JobRequest(domain="acme.fr")
    pipeline = Pipeline(store, SETTINGS, llm)  # type: ignore[arg-type]
    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)
    assert store.jobs[job_id]["status"] == "ready"
    return store, llm


@pytest.mark.asyncio
async def test_pipeline_filters_renumbers_shows_the_photos_and_stores_the_notes(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    found = [f"https://cdn.co/p{n}.jpg" for n in range(1, 6)]
    kept = [info(1), info(4, 900, 1200), info(5)]  # 2 and 3 were rejected by the dimension filter, so 4 and 5 become 2 and 3
    llm = FakeLLM(html_with_images(3))
    llm.image_notes = "image_2_url: people · A portrait"
    store, llm = await run_job(monkeypatch, found, [ImageInfo(url=found[i], width=k.width, height=k.height, preview=k.preview) for i, k in zip((0, 3, 4), kept)], llm)

    content = llm.calls[0][-1]["content"]
    assert len([p for p in content if p["type"] == "image_url"]) == 1 + 3
    assert "image_3_url — natural size 1600x900 px, landscape" in [p["text"] for p in content if p["type"] == "text"]
    assert store.content["image_2_url"]["value"] == found[3] and store.content["image_3_url"]["value"] == found[4]
    assert "image_4_url" not in store.content
    assert store.content["image_2_url"]["evidence_quote"] == "people · A portrait · 900x1200"
    assert store.content["image_1_url"]["evidence_quote"] == "1600x900"  # no note for it: only the size


@pytest.mark.asyncio
async def test_pipeline_with_no_usable_image_still_gives_a_page(offline: None, monkeypatch: pytest.MonkeyPatch) -> None:
    store, llm = await run_job(monkeypatch, ["https://cdn.co/a.jpg"], [], FakeLLM(valid_html()))
    assert not [s for s in store.content if s.startswith("image_")]
    assert len([p for p in llm.calls[0][-1]["content"] if p["type"] == "image_url"]) == 1  # the style screenshot only
