"""Supabase storage for proposal landing pages (tables lp_jobs, lp_templates, lp_content).

Talks to PostgREST with the service-role key, which bypasses RLS: only the
backend and the Netlify functions hold it, never a browser.
"""

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from landing_usage import USAGE_SLOT, append_entry, parse_log

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
AGENT_NOTE_SLOT = "agent_note"
CAPTURE_BUCKET = "lp-captures"
_CAPTURE_PATH_RE = re.compile(r"^(original/[a-z0-9.-]{3,253}|generated/[0-9a-f-]{36})\.jpg$")
JOB_STATUSES = ("pending", "capturing", "coding", "researching", "ready", "failed")


class StoreError(Exception):
    pass


def _uuid(job_id: str) -> str:
    """Job ids end up in PostgREST query strings: only accept a plain UUID."""
    if not _UUID_RE.match(job_id):
        raise ValueError(f"not a uuid: {job_id!r}")
    return job_id


class LandingStore:
    def __init__(self, url: str, service_key: str, transport: httpx.AsyncBaseTransport | None = None):
        self._storage = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/storage/v1",
            headers={"apikey": service_key, "Authorization": f"Bearer {service_key}"},
            timeout=60,
            transport=transport,
        )
        self._client = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/rest/v1",
            headers={"apikey": service_key, "Authorization": f"Bearer {service_key}"},
            timeout=30,
            transport=transport,
        )

    @classmethod
    def from_env(cls) -> "LandingStore":
        return cls(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SECRET_KEY"])

    async def aclose(self) -> None:
        await self._client.aclose()
        await self._storage.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._client.request(method, path, **kwargs)
        if response.is_error:
            raise StoreError(f"{method} {path} -> {response.status_code}: {response.text}")
        return response.json() if response.content else None

    async def create_job(
        self, *, domain: str, author_name: str, cta_label: str, cta_url: str, job_posting_url: str | None = None
    ) -> str:
        """Insert a job and return its id, which is the uid of the public page."""
        rows = await self._request(
            "POST",
            "/lp_jobs",
            headers={"Prefer": "return=representation"},
            json={
                "domain": domain,
                "job_posting_url": job_posting_url,
                "author_name": author_name,
                "cta_label": cta_label,
                "cta_url": cta_url,
            },
        )
        return rows[0]["id"]

    async def set_status(self, job_id: str, status: str, error: str | None = None) -> None:
        if status not in JOB_STATUSES:
            raise ValueError(f"unknown status {status!r}")
        await self._request(
            "PATCH",
            f"/lp_jobs?id=eq.{_uuid(job_id)}",
            json={"status": status, "error": error, "updated_at": "now()"},
        )

    async def save_template(
        self, job_id: str, *, html: str, model: str, validation_errors: list[str], screenshot_path: str | None = None
    ) -> int:
        """Store a new template version and make it the current one. Returns the version."""
        _uuid(job_id)
        latest = await self._request(
            "GET", f"/lp_templates?job_id=eq.{job_id}&select=version&order=version.desc&limit=1"
        )
        version = (latest[0]["version"] if latest else 0) + 1
        await self._request("PATCH", f"/lp_templates?job_id=eq.{job_id}", json={"is_current": False})
        await self._request(
            "POST",
            "/lp_templates",
            json={
                "job_id": job_id,
                "version": version,
                "html": html,
                "model": model,
                "screenshot_path": screenshot_path,
                "validation_errors": validation_errors,
                "is_current": True,
            },
        )
        return version

    async def save_content(self, job_id: str, slots: list[dict[str, Any]], research_model: str) -> None:
        """Upsert one row per slot (output of landing_content.build_content)."""
        rows = [
            {
                "job_id": job_id,
                "slot": s["slot"],
                "value": s["value"],
                "kind": s["kind"],
                "confidence": s["confidence"],
                "source_urls": s["source_urls"],
                "evidence_quote": s["evidence_quote"],
                "research_model": research_model,
            }
            for s in slots
        ]
        await self._request(
            "POST",
            "/lp_content?on_conflict=job_id,slot",
            headers={"Prefer": "resolution=merge-duplicates"},
            json=rows,
        )

    async def update_job(self, job_id: str, **fields: str) -> None:
        """Change editable job fields (cta_url, cta_label, author_name)."""
        allowed = {"cta_url", "cta_label", "author_name"}
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"only {sorted(allowed)} can be updated")
        await self._request(
            "PATCH", f"/lp_jobs?id=eq.{_uuid(job_id)}", json={**fields, "updated_at": "now()"}
        )

    async def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        return await self._request("GET", f"/lp_jobs?select=*&order=created_at.desc&limit={int(limit)}")

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        rows = await self._request("GET", f"/lp_jobs?id=eq.{_uuid(job_id)}&select=*&limit=1")
        return rows[0] if rows else None

    async def get_content(self, job_id: str) -> list[dict[str, Any]]:
        return await self._request(
            "GET",
            f"/lp_content?job_id=eq.{_uuid(job_id)}"
            "&select=slot,value,kind,confidence,source_urls,evidence_quote,research_model",
        )

    async def get_current_template(self, job_id: str) -> dict[str, Any] | None:
        rows = await self._request(
            "GET",
            f"/lp_templates?job_id=eq.{_uuid(job_id)}&is_current=eq.true"
            "&select=version,html,model,validation_errors&limit=1",
        )
        return rows[0] if rows else None

    async def set_content_value(self, job_id: str, slot: str, value: str | None) -> None:
        """Admin edit of one value: it becomes a fact stated by the admin, with no source to show."""
        await self._request(
            "POST",
            "/lp_content?on_conflict=job_id,slot",
            headers={"Prefer": "resolution=merge-duplicates"},
            json={
                "job_id": _uuid(job_id),
                "slot": slot,
                "value": value,
                "kind": "fact" if value else "unknown",
                "confidence": "high" if value else "low",
                "source_urls": [],
                "evidence_quote": None,
                "research_model": "admin",
            },
        )

    async def set_agent_note(self, job_id: str, note: str) -> None:
        """The retouch agent's last comment, kept as a content row: no schema change, and the renderer ignores it."""
        await self.set_content_value(job_id, AGENT_NOTE_SLOT, note[:600])

    async def add_usage(self, job_id: str, entry: dict[str, Any]) -> None:
        """Append one entry to the job's usage log, a single hidden lp_content row (no schema change)."""
        rows = await self._request(
            "GET", f"/lp_content?job_id=eq.{_uuid(job_id)}&slot=eq.{USAGE_SLOT}&select=value&limit=1"
        )
        await self.set_content_value(job_id, USAGE_SLOT, append_entry(rows[0]["value"] if rows else None, entry))

    async def list_usage(self) -> dict[str, list[dict[str, Any]]]:
        """The usage entries of every job, in one query: the list view shows the cost of each page."""
        rows = await self._request("GET", f"/lp_content?slot=eq.{USAGE_SLOT}&select=job_id,value")
        return {row["job_id"]: parse_log(row["value"]) for row in rows}

    async def list_visits(self, job_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """Visits of one page, newest first. An empty list when the visits table was not created yet."""
        try:
            return await self._request(
                "GET",
                f"/lp_visits?job_id=eq.{_uuid(job_id)}&order=started_at.desc&limit={int(limit)}"
                "&select=id,started_at,last_seen_at,seconds,ip,country,region,city,timezone,user_agent,referrer",
            )
        except StoreError as error:
            if "PGRST205" in str(error):  # table missing: tracking is simply not set up yet
                return []
            raise

    async def visit_totals(self) -> dict[str, dict[str, Any]]:
        """Per page: number of visits, total seconds and the last visit, for the list view."""
        try:
            rows = await self._request("GET", "/lp_visits?select=job_id,seconds,started_at&order=started_at.desc&limit=10000")
        except StoreError as error:
            if "PGRST205" in str(error):
                return {}
            raise
        totals: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = totals.setdefault(row["job_id"], {"visits": 0, "seconds": 0, "last_visit": row["started_at"]})
            entry["visits"] += 1
            entry["seconds"] += row["seconds"] or 0
        return totals

    async def fail_stale_jobs(self, older_than_minutes: int = 30) -> None:
        """Jobs run inside the web process: after a restart, the ones left in progress will never finish."""
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)).isoformat()
        await self._request(
            "PATCH",
            f"/lp_jobs?status=in.(pending,capturing,coding,researching)&updated_at=lt.{cutoff.replace('+', '%2B')}",
            json={"status": "failed", "error": "interrupted by a restart"},
        )

    # --- capture cache (Supabase Storage, private bucket): a ScreenshotOne credit is paid once, not per view ---

    async def get_capture(self, path: str) -> tuple[bytes, str | None] | None:
        """A cached capture and its last-modified date, or None when there is none."""
        if not _CAPTURE_PATH_RE.match(path):
            raise ValueError(f"bad capture path: {path!r}")
        response = await self._storage.get(f"/object/{CAPTURE_BUCKET}/{path}")
        if response.status_code in (400, 404):  # Storage answers 400 for a missing object or bucket
            return None
        if response.is_error:
            raise StoreError(f"GET storage {path} -> {response.status_code}: {response.text[:200]}")
        return response.content, response.headers.get("last-modified")

    async def put_capture(self, path: str, image: bytes) -> None:
        if not _CAPTURE_PATH_RE.match(path):
            raise ValueError(f"bad capture path: {path!r}")
        for attempt in range(2):
            response = await self._storage.post(
                f"/object/{CAPTURE_BUCKET}/{path}",
                content=image,
                headers={"Content-Type": "image/jpeg", "x-upsert": "true"},
            )
            if not response.is_error:
                return
            if attempt == 0 and response.status_code in (400, 404) and "bucket" in response.text.lower():
                created = await self._storage.post("/bucket", json={"id": CAPTURE_BUCKET, "name": CAPTURE_BUCKET, "public": False})
                if created.is_error and "exists" not in created.text.lower():
                    raise StoreError(f"cannot create storage bucket -> {created.status_code}: {created.text[:200]}")
                continue
            raise StoreError(f"POST storage {path} -> {response.status_code}: {response.text[:200]}")
