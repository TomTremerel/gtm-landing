"""Supabase storage for proposal landing pages (tables lp_jobs, lp_templates, lp_content).

Talks to PostgREST with the service-role key, which bypasses RLS: only the
backend and the Netlify functions hold it, never a browser.
"""

import os
from typing import Any

import httpx

JOB_STATUSES = ("pending", "capturing", "coding", "researching", "ready", "failed")


class StoreError(Exception):
    pass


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
            f"/lp_jobs?id=eq.{job_id}",
            json={"status": status, "error": error, "updated_at": "now()"},
        )

    async def save_template(
        self, job_id: str, *, html: str, model: str, validation_errors: list[str], screenshot_path: str | None = None
    ) -> int:
        """Store a new template version and make it the current one. Returns the version."""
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
