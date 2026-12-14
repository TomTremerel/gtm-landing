import io

import pytest
from PIL import Image

from landing_template import TemplateError, generate_valid_html, retouch_template, slice_to_data_urls
from tests.landing_fakes import FakeLLM, valid_html


def _jpeg(height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (300, height), "white").save(buffer, "JPEG")
    return buffer.getvalue()


@pytest.mark.parametrize(("height", "count"), [(1000, 1), (2400, 1), (4000, 2), (9000, 4), (30000, 4)])
def test_capture_is_cut_into_at_most_four_slices(height: int, count: int) -> None:
    urls = slice_to_data_urls(_jpeg(height))
    assert len(urls) == count and all(u.startswith("data:image/jpeg;base64,") for u in urls)


async def test_valid_html_is_returned_after_one_call() -> None:
    llm = FakeLLM(valid_html(), comments=["fait"])
    assert await generate_valid_html(llm, "m", [{"role": "user", "content": "x"}]) == (valid_html(), "fait")
    assert len(llm.calls) == 1


async def test_invalid_html_gets_one_repair_with_the_errors_in_the_prompt() -> None:
    llm = FakeLLM("<html><body>nothing</body></html>", valid_html())
    assert (await generate_valid_html(llm, "m", [{"role": "user", "content": "x"}]))[0] == valid_html()
    repair = llm.calls[1][-1]["content"]
    assert "missing placeholders" in repair and "create_file" in repair


async def test_still_invalid_after_repair_raises() -> None:
    with pytest.raises(TemplateError, match="invalid template"):
        await generate_valid_html(FakeLLM("<p>a</p>", "<p>b</p>"), "m", [])


async def test_retouch_sends_the_current_html_and_the_instruction() -> None:
    llm = FakeLLM(valid_html())
    await retouch_template(llm, "m", valid_html(), "make the buttons rounder")
    prompt = llm.calls[0][-1]["content"]
    assert "make the buttons rounder" in prompt and "<current_html>" in prompt


async def test_capture_bytes_takes_the_quality_and_capture_slices_keeps_the_default() -> None:
    import httpx

    from landing_template import CaptureError, capture_bytes, capture_slices

    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, content=_jpeg(1000)) if "ok.com" in str(request.url) else httpx.Response(500)

    transport = httpx.MockTransport(handler)
    assert await capture_bytes("ok.com", "k", quality="70", transport=transport) == _jpeg(1000)
    assert seen[0].params["image_quality"] == "70" and seen[0].params["access_key"] == "k"
    assert len(await capture_slices("ok.com", "k", transport)) == 1 and seen[1].params["image_quality"] == "85"
    with pytest.raises(CaptureError):
        await capture_bytes("bad.com", "k", transport=transport)


async def test_retouch_tells_the_agent_which_images_exist_and_asks_for_a_comment() -> None:
    llm = FakeLLM(valid_html(), comments=["Pas d'image disponible, je n'ai rien ajouté."])
    html, comment = await retouch_template(llm, "m", valid_html(), "ajoute des images", {"logo_url": True, "image_1_url": False, "image_2_url": False})
    prompt = llm.calls[0][-1]["content"]
    assert comment == "Pas d'image disponible, je n'ai rien ajouté." and html == valid_html()
    assert "{{image_1_url}}: EMPTY for this page" in prompt and "{{logo_url}}: has an image" in prompt
    assert "Comment. Always fill the `comment` field" in prompt
