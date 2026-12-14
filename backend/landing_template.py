"""Template generation: capture the target site, ask the model for the HTML, validate and repair it."""

import base64
import io
import json
import math
from typing import Any

import httpx
from PIL import Image

from landing_usage import Usage
from prompts.landing import (
    MIN_IMAGES,
    image_count_of,
    build_landing_prompt_messages,
    build_retouch_messages,
    validate_landing_html,
)

SLICE_HEIGHT = 2400
MAX_SLICES = 4
CREATE_FILE_TOOL: Any = {
    "type": "function",
    "function": {
        "name": "create_file",
        "description": "Create the single HTML file. Call exactly once with the full HTML.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "comment": {"type": "string", "description": "One to three short sentences for the admin: what was done, what could not be."},
            },
            "required": ["path", "content"],
        },
    },
}


class CaptureError(Exception):
    pass


class TemplateError(Exception):
    pass


def slice_to_data_urls(image_bytes: bytes) -> list[str]:
    """Up to MAX_SLICES evenly spread crops of the full-page capture, as JPEG data URLs."""
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    count = min(MAX_SLICES, math.ceil(image.height / SLICE_HEIGHT))
    tops = [0] if count <= 1 else [round(i * (image.height - SLICE_HEIGHT) / (count - 1)) for i in range(count)]
    urls: list[str] = []
    for top in tops:
        buffer = io.BytesIO()
        image.crop((0, top, image.width, min(image.height, top + SLICE_HEIGHT))).save(buffer, "JPEG", quality=85)
        urls.append("data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode())
    return urls


async def capture_url_bytes(
    url: str, access_key: str, *, quality: str = "85", transport: httpx.AsyncBaseTransport | None = None
) -> bytes:
    """Full-page JPEG of a page from ScreenshotOne (one capture credit per call)."""
    params = {
        "access_key": access_key,
        "url": url,
        "full_page": "true",
        "viewport_width": "1440",
        "viewport_height": "900",
        "format": "jpeg",
        "image_quality": quality,
        "block_ads": "true",
        "block_cookie_banners": "true",
        "delay": "3",
    }
    async with httpx.AsyncClient(timeout=180, transport=transport) as client:
        response = await client.get("https://api.screenshotone.com/take", params=params)
    if response.status_code != 200:
        raise CaptureError(
            f"capture of {url.removeprefix('https://')} failed ({response.status_code}); the site may block bots, "
            "send a screenshot with the request instead"
        )
    return response.content


async def capture_bytes(
    domain: str, access_key: str, *, quality: str = "85", transport: httpx.AsyncBaseTransport | None = None
) -> bytes:
    return await capture_url_bytes(f"https://{domain}", access_key, quality=quality, transport=transport)


async def capture_slices(domain: str, access_key: str, transport: httpx.AsyncBaseTransport | None = None) -> list[str]:
    return slice_to_data_urls(await capture_bytes(domain, access_key, transport=transport))


async def call_create_file(
    client: Any, model: str, messages: list[Any], usage: Usage | None = None
) -> tuple[str, str]:
    """One streamed model call that must answer with a create_file tool call; returns the HTML and its comment.

    The tokens and the dollar cost OpenRouter reports in the last chunk are added to `usage`, even when the
    answer turns out unusable: a failed call still costs money.
    """
    # Sonnet refuses a forced tool_choice, so it is left on "auto".
    stream = await client.chat.completions.create(
        model=model,
        messages=messages,
        tools=[CREATE_FILE_TOOL],
        tool_choice="auto",
        max_tokens=24000,
        stream=True,
        stream_options={"include_usage": True},
        extra_body={"usage": {"include": True}},  # makes OpenRouter add the dollar cost to the usage
    )
    arguments = ""
    async for chunk in stream:
        if usage is not None:
            usage.add(getattr(chunk, "usage", None))
        for choice in chunk.choices:
            for call in choice.delta.tool_calls or []:
                if call.function and call.function.arguments:
                    arguments += call.function.arguments
    try:
        data = json.loads(arguments)
        return data["content"], str(data.get("comment") or "").strip()[:600]
    except (ValueError, KeyError, TypeError) as error:
        raise TemplateError(f"the model returned no usable file ({len(arguments)} characters)") from error


async def generate_valid_html(
    client: Any,
    model: str,
    messages: list[Any],
    attempts: int = 2,
    usage: Usage | None = None,
    image_count: int = MIN_IMAGES,
) -> tuple[str, str]:
    """Call the model, validate, and give it one chance to fix the listed problems. Returns HTML and comment."""
    errors: list[str] = []
    for _ in range(attempts):
        html, comment = await call_create_file(client, model, messages, usage)
        errors = validate_landing_html(html, image_count)
        if not errors:
            return html, comment
        messages = [
            *messages,
            {"role": "assistant", "content": html},
            {
                "role": "user",
                "content": "The HTML has these problems:\n- " + "\n- ".join(errors)
                + "\nFix them and call create_file again with the complete corrected HTML.",
            },
        ]
    raise TemplateError("invalid template after repair: " + "; ".join(errors))


async def generate_template(
    client: Any,
    model: str,
    *,
    images: list[str],
    language: str,
    design_tokens: str = "",
    page_outline: str = "",
    usage: Usage | None = None,
    image_count: int = MIN_IMAGES,
) -> str:
    messages = build_landing_prompt_messages(images, language, design_tokens, page_outline, image_count)
    return (await generate_valid_html(client, model, messages, usage=usage, image_count=image_count))[0]


async def retouch_template(
    client: Any,
    model: str,
    html: str,
    instruction: str,
    available_images: dict[str, bool] | None = None,
    usage: Usage | None = None,
) -> tuple[str, str]:
    """The modified HTML and the agent's comment on what it did or could not do."""
    # The retouched page must keep every photo slot the current page uses.
    return await generate_valid_html(
        client, model, build_retouch_messages(html, instruction, available_images), usage=usage, image_count=image_count_of(html)
    )
