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
    llm = FakeLLM(valid_html())
    assert await generate_valid_html(llm, "m", [{"role": "user", "content": "x"}]) == valid_html()
    assert len(llm.calls) == 1


async def test_invalid_html_gets_one_repair_with_the_errors_in_the_prompt() -> None:
    llm = FakeLLM("<html><body>nothing</body></html>", valid_html())
    assert await generate_valid_html(llm, "m", [{"role": "user", "content": "x"}]) == valid_html()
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
