"""What each page cost: tokens and dollars per model call, units for the paid services without a dollar figure.

OpenRouter reports the exact cost of every call (`usage.cost`, web search included), so dollars are never
estimated here. ScreenshotOne captures and Apollo lookups are plan credits with no known price: they are
counted as units and left out of the dollar total.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

USAGE_SLOT = "usage_log"  # one hidden lp_content row per job holding the JSON list of entries
MAX_ENTRIES = 200
UNIT_STEPS = ("capture", "contacts")  # steps counted in units, not dollars


@dataclass
class Usage:
    """Tokens and cost accumulated over the model calls of one step (a repair attempt adds to the same step)."""

    input_tokens: int = 0
    output_tokens: int = 0
    cost: float | None = None  # dollars as reported by OpenRouter; None when it did not report one

    def add(self, usage: Any) -> None:
        """Add an OpenRouter/OpenAI `usage` object or dict; ignores a missing one."""
        if not usage:
            return
        get = usage.get if isinstance(usage, dict) else lambda name: getattr(usage, name, None)
        self.input_tokens += int(get("prompt_tokens") or 0)
        self.output_tokens += int(get("completion_tokens") or 0)
        cost = get("cost")
        if cost is not None:
            self.cost = (self.cost or 0.0) + float(cost)


def make_entry(step: str, *, model: str | None = None, usage: Usage | None = None, units: int | None = None) -> dict[str, Any]:
    return {
        "step": step,
        "model": model,
        "input_tokens": usage.input_tokens if usage else 0,
        "output_tokens": usage.output_tokens if usage else 0,
        "cost": usage.cost if usage else None,
        "units": units,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def parse_log(value: str | None) -> list[dict[str, Any]]:
    """The stored entries; a missing or damaged row reads as no usage rather than breaking the page."""
    try:
        entries = json.loads(value or "[]")
    except ValueError:
        return []
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def append_entry(value: str | None, entry: dict[str, Any]) -> str:
    return json.dumps([*parse_log(value), entry][-MAX_ENTRIES:], separators=(",", ":"))


def summarize(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals for the admin. `cost_complete` is False when a model call did not report its dollar cost."""
    model_calls = [e for e in entries if e.get("step") not in UNIT_STEPS]
    return {
        "total_cost": round(sum(e.get("cost") or 0 for e in model_calls), 6),
        "cost_complete": all(e.get("cost") is not None for e in model_calls),
        "input_tokens": sum(e.get("input_tokens") or 0 for e in model_calls),
        "output_tokens": sum(e.get("output_tokens") or 0 for e in model_calls),
        "captures": sum(e.get("units") or 0 for e in entries if e.get("step") == "capture"),
        "contact_lookups": sum(e.get("units") or 0 for e in entries if e.get("step") == "contacts"),
        "entries": entries,
    }
