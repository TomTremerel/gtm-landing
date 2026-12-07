"""Supabase storage for proposal landing pages (tables lp_jobs, lp_templates, lp_content).

Talks to PostgREST with the service-role key, which bypasses RLS: only the
backend and the Netlify functions hold it, never a browser.
"""

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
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

    async def fail_stale_jobs(self, older_than_minutes: int = 30) -> None:
        """Jobs run inside the web process: after a restart, the ones left in progress will never finish."""
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)).isoformat()
        await self._request(
            "PATCH",
            f"/lp_jobs?status=in.(pending,capturing,coding,researching)&updated_at=lt.{cutoff.replace('+', '%2B')}",
            json={"status": "failed", "error": "interrupted by a restart"},
        )
