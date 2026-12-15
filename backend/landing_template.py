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
    ImageInfo,
    image_count_of,
    parse_image_notes,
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
                "image_notes": {
                    "type": "string",
                    "description": "Optional. One line per attached photo: `image_N_url: kind \u00b7 subject` (kind: people, team, customer, office, product_ui, illustration, logo, abstract or other; subject: at most 80 characters).",
                },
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


MAX_TOOL_TURNS = 14  # model turns of one call: explorer tool turns, then create_file


async def _stream_turn(client: Any, model: str, messages: list[Any], tools: list[Any], usage: Usage | None) -> tuple[str, dict[int, dict[str, str]]]:
    """One streamed turn: the concatenated tool arguments (as today) and the tool calls collected by index."""
    # Sonnet refuses a forced tool_choice, so it is left on "auto".
    stream = await client.chat.completions.create(
        model=model,
        messages=messages,
        tools=tools,
        tool_choice="auto",
        max_tokens=24000,
        stream=True,
        stream_options={"include_usage": True},
        extra_body={"usage": {"include": True}},  # makes OpenRouter add the dollar cost to the usage
    )
    arguments = ""
    calls: dict[int, dict[str, str]] = {}
    async for chunk in stream:
        if usage is not None:
            usage.add(getattr(chunk, "usage", None))
        for choice in chunk.choices:
            for call in choice.delta.tool_calls or []:
                entry = calls.setdefault(getattr(call, "index", None) or 0, {"id": "", "name": "", "arguments": ""})
                if getattr(call, "id", None):
                    entry["id"] = call.id
                if call.function and getattr(call.function, "name", None):
                    entry["name"] = call.function.name
                if call.function and call.function.arguments:
                    arguments += call.function.arguments
                    entry["arguments"] += call.function.arguments
    return arguments, calls


async def call_create_file(
    client: Any,
    model: str,
    messages: list[Any],
    usage: Usage | None = None,
    notes: dict[str, str] | None = None,
    explorer: Any | None = None,
    transcript: list[Any] | None = None,
) -> tuple[str, str]:
    """The model call that must end with a create_file tool call; returns the HTML and its comment.

    The tokens and the dollar cost OpenRouter reports in the last chunk of EVERY turn are added to `usage`, even
    when the answer turns out unusable: a failed call still costs money. The photo descriptions of the optional
    `image_notes` argument are added to `notes` when it is given (garbled notes are ignored).

    With an `explorer` (landing_images.ImageExplorer) the model may first call its tools, several per turn: each
    call is run, the assistant message and one `tool` message per call are appended, and the photos requested
    with look_at_images follow in a `user` message (tool results are text only). At most MAX_TOOL_TURNS turns,
    then TemplateError. The messages added by the tool turns are also appended to `transcript` when given.
    """
    tools = [CREATE_FILE_TOOL, *(explorer.specs if explorer is not None else [])]
    working = list(messages)
    for _ in range(MAX_TOOL_TURNS if explorer is not None else 1):
        arguments, calls = await _stream_turn(client, model, working, tools, usage)
        ordered = [calls[i] for i in sorted(calls)]
        if explorer is not None:
            create = next((c for c in ordered if c["name"] in ("", "create_file")), None)
            others = [c for c in ordered if c is not create]
            if create is not None or not others:
                arguments = create["arguments"] if create is not None else ""
                return _parse_create(arguments, notes)
            added: list[Any] = [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": c["id"] or f"call_{n}", "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                        for n, c in enumerate(others)
                    ],
                }
            ]
            for n, call in enumerate(others):
                result = await explorer.run(call["name"], call["arguments"] or "{}")
                added.append({"role": "tool", "tool_call_id": call["id"] or f"call_{n}", "content": result})
            parts = explorer.take_image_parts()
            if parts:
                added.append({"role": "user", "content": parts})
            working.extend(added)
            if transcript is not None:
                transcript.extend(added)
            continue
        return _parse_create(arguments, notes)
    raise TemplateError(f"the model did not finish after {MAX_TOOL_TURNS} turns of image tools")


def _parse_create(arguments: str, notes: dict[str, str] | None) -> tuple[str, str]:
    try:
        data = json.loads(arguments)
        if notes is not None:
            notes.update(parse_image_notes(data.get("image_notes")))
        return data["content"], str(data.get("comment") or "").strip()[:600]
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise TemplateError(f"the model returned no usable file ({len(arguments)} characters)") from error


async def generate_valid_html(
    client: Any,
    model: str,
    messages: list[Any],
    attempts: int = 2,
    usage: Usage | None = None,
    image_count: int = MIN_IMAGES,
    notes: dict[str, str] | None = None,
    explorer: Any | None = None,
) -> tuple[str, str]:
    """Call the model, validate, and give it one chance to fix the listed problems. Returns HTML and comment.

    With an explorer, the photo count the validator requires follows the explorer's final slot assignments.
    """
    errors: list[str] = []
    for _ in range(attempts):
        html, comment = await call_create_file(client, model, messages, usage, notes, explorer, transcript=(extra := []) if explorer is not None else None)
        needed = max(image_count, explorer.image_count) if explorer is not None else image_count
        errors = validate_landing_html(html, needed)
        if not errors:
            return html, comment
        messages = [
            *messages,
            *(extra if explorer is not None else []),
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
    image_infos: list[ImageInfo] | None = None,
    notes: dict[str, str] | None = None,
    explorer: Any | None = None,
) -> str:
    """The template HTML. The model sees the photos of `image_infos`; its descriptions of them are added to `notes`."""
    messages = build_landing_prompt_messages(images, language, design_tokens, page_outline, image_count, image_infos, tools=explorer is not None)
    return (await generate_valid_html(client, model, messages, usage=usage, image_count=image_count, notes=notes, explorer=explorer))[0]


async def retouch_template(
    client: Any,
    model: str,
    html: str,
    instruction: str,
    available_images: dict[str, bool] | None = None,
    usage: Usage | None = None,
    image_infos: dict[str, ImageInfo] | None = None,
    explorer: Any | None = None,
) -> tuple[str, str]:
    """The modified HTML and the agent's comment on what it did or could not do."""
    # The retouched page must keep every photo slot the current page uses.
    return await generate_valid_html(
        client, model, build_retouch_messages(html, instruction, available_images, image_infos, tools=explorer is not None),
        usage=usage, image_count=image_count_of(html), explorer=explorer,
    )
