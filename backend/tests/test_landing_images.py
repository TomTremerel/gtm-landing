import pytest

import landing_pipeline
from landing_content import MAX_CANDIDATES, image_candidates
from landing_pipeline import JobRequest, Pipeline
from landing_template import retouch_template
from prompts.landing import (
    EXTRA_IMAGE_SLOTS,
    MAX_IMAGES,
    ImageInfo,
    build_landing_prompt_messages,
    build_retouch_messages,
    image_count_of,
    placeholder,
    validate_landing_html,
)
from tests.landing_fakes import FakeLLM, FakeStore, JOB_ID, research_json, valid_html
from tests.test_landing_pipeline import SETTINGS


def html_with_images(count: int) -> str:
    extras = "".join(f'<img src="{placeholder(slot)}" alt="">' for slot in EXTRA_IMAGE_SLOTS[: max(0, count - 2)])
    return valid_html().replace("</body>", extras + "</body>")


def test_up_to_ten_photos_exist_and_each_page_must_use_the_ones_it_was_given() -> None:
    assert MAX_IMAGES == 10 and EXTRA_IMAGE_SLOTS[0] == "image_3_url" and EXTRA_IMAGE_SLOTS[-1] == "image_10_url"
    assert validate_landing_html(valid_html()) == []  # a plain page still needs only the first two
    assert validate_landing_html(html_with_images(10), image_count=10) == []
    missing = validate_landing_html(html_with_images(4), image_count=6)
    assert missing and "image_5_url" in missing[0] and "image_6_url" in missing[0]
    assert validate_landing_html(html_with_images(6)) == []  # extras are allowed even when not required
    unknown = validate_landing_html(html_with_images(4).replace("</body>", "<p>{{image_11_url}}</p></body>"))
    assert any("unknown placeholders: image_11_url" in e for e in unknown)
    bad_img = html_with_images(2).replace("</body>", '<img src="https://x.co/a.jpg"></body>')
    assert any("<img>" in e for e in validate_landing_html(bad_img))


def test_the_photo_count_of_a_template_is_read_from_its_placeholders() -> None:
    assert image_count_of(valid_html()) == 2 and image_count_of(html_with_images(7)) == 7 and image_count_of(html_with_images(10)) == 10


def test_the_prompt_lists_and_explains_the_extra_photos_only_when_there_are_some() -> None:
    few = build_landing_prompt_messages([], "en")[1]["content"][-1]["text"]
    many = build_landing_prompt_messages([], "en", image_count=5)[1]["content"][-1]["text"]
    assert "image_3_url" not in few and "has many photos" not in few
    assert all(f"image_{n}_url" in many for n in (3, 4, 5)) and "image_6_url" not in many and "Use EVERY one" in many
    capped = build_landing_prompt_messages([], "en", image_count=99)[1]["content"][-1]["text"]
    assert "image_10_url" in capped and "image_11_url" not in capped


def test_size_variants_of_the_same_picture_count_once() -> None:
    html = (
        '<img src="https://cdn.co/team-p-500.webp"><img src="https://cdn.co/team-p-800.webp"><img src="https://cdn.co/team.webp">'
        '<img src="https://cdn.co/office-300x200.jpg"><img src="https://cdn.co/office-1200x800.jpg"><img src="https://cdn.co/lab@2x.png"><img src="https://cdn.co/lab.png">'
    )
    assert image_candidates(html, "https://acme.com/") == ["https://cdn.co/team-p-500.webp", "https://cdn.co/office-300x200.jpg", "https://cdn.co/lab@2x.png"]


def test_the_retouch_prompt_only_lists_the_photo_slots_the_page_has() -> None:
    prompt = build_retouch_messages(html_with_images(4), "x", {"image_3_url": True})[1]["content"]
    assert "{{image_3_url}}: has an image" in prompt and "{{image_4_url}}: EMPTY" in prompt and "image_5_url" not in prompt.split("<current_html>")[0]


@pytest.mark.asyncio
async def test_a_retouch_cannot_drop_a_photo_slot_the_page_uses() -> None:
    page = html_with_images(5)
    dropped = html_with_images(3)
    llm = FakeLLM(dropped, page, comments=["", "ok"])
    html, comment = await retouch_template(llm, "m", page, "change something")
    assert html == page and comment == "ok" and "image_4_url" in llm.calls[1][-1]["content"]  # the repair names the missing slots


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def pages(domain: str) -> dict[str, str]:
        return {f"https://{domain}": "<p>home</p>"}

    async def none(*_: object, **__: object) -> None:
        return None

    async def measure(urls: list[str], *_: object, **__: object) -> list[ImageInfo]:
        return [ImageInfo(url=url, width=1600, height=900, preview="data:image/jpeg;base64,AA") for url in urls]

    monkeypatch.setattr(landing_pipeline, "fetch_employer_pages", pages)
    monkeypatch.setattr(landing_pipeline, "find_logo", none)
    monkeypatch.setattr(landing_pipeline, "measure_images", measure)


@pytest.mark.asyncio
@pytest.mark.parametrize(("found", "expected"), [(0, 2), (1, 2), (2, 2), (6, 6), (10, 10)])
async def test_a_site_with_many_photos_gets_a_template_and_content_for_each(offline: None, monkeypatch: pytest.MonkeyPatch, found: int, expected: int) -> None:
    urls = [f"https://cdn.co/photo-{n}.jpg" for n in range(1, found + 1)]

    async def find_images(domain: str, pages: dict[str, str], count: int = 10) -> list[str]:
        assert count == MAX_CANDIDATES
        return urls

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, object]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: object = None, usage: object = None) -> dict[str, object]:
        return research_json()

    async def measure(urls: list[str], *_: object, **__: object) -> list[ImageInfo]:
        return [ImageInfo(url=url, width=1600, height=900, preview="data:image/jpeg;base64,AA") for url in urls]

    monkeypatch.setattr(landing_pipeline, "measure_images", measure)
    monkeypatch.setattr(landing_pipeline, "find_images", find_images)
    store, request = FakeStore(), JobRequest(domain="acme.fr")
    llm = FakeLLM(html_with_images(expected))
    pipeline = Pipeline(store, SETTINGS, llm)  # type: ignore[arg-type]
    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)

    assert store.jobs[job_id]["status"] == "ready"
    stored = sorted(int(slot[6:-4]) for slot in store.content if slot.startswith("image_") and slot.endswith("_url"))
    assert stored == list(range(1, found + 1))
    prompt = llm.calls[0][-1]["content"][-1]["text"]
    assert ("hard rules" in prompt.lower()) == (found > 0)
    assert f"image_{expected}_url" in prompt and f"image_{expected + 1}_url" not in prompt  # exactly the photos it was given


@pytest.mark.asyncio
@pytest.mark.parametrize(("wanted", "found", "stored"), [(0, 8, 0), (3, 8, 3), (10, 8, 8)])
async def test_the_admin_chooses_how_many_photos_a_page_may_use(offline: None, monkeypatch: pytest.MonkeyPatch, wanted: int, found: int, stored: int) -> None:
    asked: list[int] = []

    async def find_images(domain: str, pages: dict[str, str], count: int = 10) -> list[str]:
        asked.append(count)
        return [f"https://cdn.co/p{n}.jpg" for n in range(1, found + 1)]

    async def reference(request: JobRequest, pages: dict[str, str]) -> dict[str, object]:
        return {"images": ["data:image/png;base64,AA"], "design_tokens": ""}

    async def research(request: JobRequest, pages: dict[str, str], contact_tool: object = None, usage: object = None) -> dict[str, object]:
        return research_json()

    async def measure(urls: list[str], *_: object, **__: object) -> list[ImageInfo]:
        return [ImageInfo(url=url, width=1600, height=900, preview="data:image/jpeg;base64,AA") for url in urls]

    monkeypatch.setattr(landing_pipeline, "measure_images", measure)
    monkeypatch.setattr(landing_pipeline, "find_images", find_images)
    store, request = FakeStore(), JobRequest(domain="acme.fr", max_images=wanted)
    pipeline = Pipeline(store, SETTINGS, FakeLLM(html_with_images(max(2, stored))))  # type: ignore[arg-type]
    monkeypatch.setattr(pipeline, "reference_inputs", reference)
    monkeypatch.setattr(pipeline, "research", research)
    job_id = await pipeline.create(request)
    await pipeline.run(job_id, request)
    assert store.jobs[job_id]["status"] == "ready"
    assert asked == ([MAX_CANDIDATES] if wanted else [])  # 0 photos: the site is not even searched
    assert len([s for s in store.content if s.startswith("image_")]) == stored
