"""In-memory stand-ins for the store and the LLM client, shared by the landing tests."""

import json
from types import SimpleNamespace
from typing import Any

from landing_usage import USAGE_SLOT, append_entry, parse_log
from prompts.landing import ALL_SLOTS_ORDERED, placeholder

JOB_ID = "22222222-2222-2222-2222-222222222222"


def valid_html() -> str:
    body = "".join(f"<p>{placeholder(slot)}</p>" for slot in ALL_SLOTS_ORDERED)
    return f"<html><body>{body}</body></html>"


class FakeStore:
    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.templates: list[dict[str, Any]] = []
        self.content: dict[str, dict[str, Any]] = {}
        self.statuses: list[str] = []
        self.captures: dict[str, bytes] = {}

    async def create_job(self, **fields: Any) -> str:
        self.jobs[JOB_ID] = {"id": JOB_ID, "status": "pending", "error": None, **fields}
        return JOB_ID

    async def set_status(self, job_id: str, status: str, error: str | None = None) -> None:
        self.jobs[job_id].update(status=status, error=error)
        self.statuses.append(status)

    async def update_job(self, job_id: str, **fields: str) -> None:
        self.jobs[job_id].update(fields)

    async def save_template(self, job_id: str, *, html: str, model: str, validation_errors: list[str], **_: Any) -> int:
        self.templates.append({"version": len(self.templates) + 1, "html": html, "model": model, "validation_errors": validation_errors})
        return len(self.templates)

    async def save_content(self, job_id: str, slots: list[dict[str, Any]], research_model: str) -> None:
        self.content.update({s["slot"]: s for s in slots})

    async def set_content_value(self, job_id: str, slot: str, value: str | None) -> None:
        self.content[slot] = {"slot": slot, "value": value}

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs.get(job_id)

    async def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self.jobs.values())

    async def get_content(self, job_id: str) -> list[dict[str, Any]]:
        return list(self.content.values())

    async def get_current_template(self, job_id: str) -> dict[str, Any] | None:
        return self.templates[-1] if self.templates else None

    async def set_agent_note(self, job_id: str, note: str) -> None:
        self.content["agent_note"] = {"slot": "agent_note", "value": note}

    async def add_usage(self, job_id: str, entry: dict[str, Any]) -> None:
        current = self.content.get(USAGE_SLOT, {}).get("value")
        self.content[USAGE_SLOT] = {"slot": USAGE_SLOT, "value": append_entry(current, entry)}

    async def list_usage(self) -> dict[str, list[dict[str, Any]]]:
        row = self.content.get(USAGE_SLOT)
        return {JOB_ID: parse_log(row["value"])} if row else {}

    async def list_visits(self, job_id: str, limit: int = 200) -> list[dict[str, Any]]:
        return list(getattr(self, "visits", []))

    async def visit_totals(self) -> dict[str, dict[str, Any]]:
        rows = getattr(self, "visits", [])
        if not rows:
            return {}
        return {JOB_ID: {"visits": len(rows), "seconds": sum(r["seconds"] for r in rows), "last_visit": rows[0]["started_at"]}}

    def error_free(self, job_id: str) -> bool:
        return not self.jobs[job_id].get("error")

    async def get_capture(self, path: str) -> tuple[bytes, str | None] | None:
        return (self.captures[path], None) if path in self.captures else None

    async def put_capture(self, path: str, image: bytes) -> None:
        self.captures[path] = image

    async def fail_stale_jobs(self, older_than_minutes: int = 30) -> None:
        return None


class FakeLLM:
    """Answers every call with a create_file tool call carrying the next queued HTML."""

    def __init__(self, *htmls: str, comments: list[str] | None = None, usage: tuple[int, int, float] | None = None) -> None:
        self.usage = usage  # (input tokens, output tokens, dollars) sent in the last chunk, like OpenRouter does
        self.htmls = list(htmls)
        self.image_notes: object = None  # sent as `image_notes` of create_file when set
        self.comments = list(comments or [])
        self.calls: list[list[Any]] = []
        self.tools_seen: list[list[str]] = []  # tool names of each request
        self.script: list[list[tuple[str, str, dict[str, Any]]]] = []  # turns answered before the HTMLs: [(call id, tool name, arguments)]
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, *, messages: list[Any], tools: list[Any] | None = None, **_: Any) -> Any:
        self.calls.append(list(messages))
        self.tools_seen.append([t["function"]["name"] for t in tools or []])
        if self.script:
            turn = self.script.pop(0)
            tool_calls = [
                SimpleNamespace(index=n, id=cid, function=SimpleNamespace(name=name, arguments=json.dumps(args)))
                for n, (cid, name, args) in enumerate(turn)
            ]
            return self._stream(SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=tool_calls))]))
        html = self.htmls.pop(0)
        call = SimpleNamespace(function=SimpleNamespace(arguments=json.dumps({"path": "index.html", "content": html, "comment": self.comments.pop(0) if self.comments else "", **({"image_notes": self.image_notes} if self.image_notes is not None else {})})))
        return self._stream(SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=[call]))]))

    def _stream(self, chunk: Any) -> Any:
        async def stream() -> Any:
            yield chunk
            if self.usage:
                used = SimpleNamespace(prompt_tokens=self.usage[0], completion_tokens=self.usage[1], cost=self.usage[2])
                yield SimpleNamespace(choices=[], usage=used)

        return stream()


def research_json() -> dict[str, Any]:
    slot = lambda name, value: {"slot": name, "value": value, "kind": "hypothesis", "confidence": "medium", "source_urls": ["https://a.co"], "evidence_quote": "q"}
    return {"domain": "acme.com", "slots": [slot("company_name", "Acme")], "lookalike_candidates": []}
