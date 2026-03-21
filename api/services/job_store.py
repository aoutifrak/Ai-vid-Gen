"""Persistent queue and job metadata store used by API and worker."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

from api.file_lock import LockedJsonStore


class JobStore:
    def __init__(self, data_dir: Path):
        self.store = LockedJsonStore(data_dir / "api" / "jobs.json")

    @staticmethod
    def _now() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S")

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"jobs": {}, "queue": []}

    def list_jobs(self) -> list[dict[str, Any]]:
        data = self.store.load(self._empty())
        jobs = list(data.get("jobs", {}).values())
        jobs.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return jobs

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        data = self.store.load(self._empty())
        return data.get("jobs", {}).get(job_id)

    def create_job(self, job_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        now = self._now()
        job_id = f"job_{uuid.uuid4().hex[:12]}"

        def _updater(data: dict[str, Any]) -> dict[str, Any]:
            jobs = data.setdefault("jobs", {})
            queue = data.setdefault("queue", [])
            jobs[job_id] = {
                "job_id": job_id,
                "job_type": job_type,
                "status": "queued",
                "created_at": now,
                "updated_at": now,
                "payload": payload,
                "result": {},
                "error": "",
            }
            queue.append(job_id)
            return data

        updated = self.store.update(self._empty(), _updater)
        return updated["jobs"][job_id]

    def pop_next_queued(self) -> dict[str, Any] | None:
        picked: dict[str, Any] | None = None

        def _updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal picked
            queue = data.setdefault("queue", [])
            jobs = data.setdefault("jobs", {})
            while queue:
                job_id = queue.pop(0)
                job = jobs.get(job_id)
                if not job:
                    continue
                if job.get("status") != "queued":
                    continue
                job["status"] = "running"
                job["updated_at"] = self._now()
                picked = dict(job)
                break
            return data

        self.store.update(self._empty(), _updater)
        return picked

    def mark_completed(self, job_id: str, result: dict[str, Any] | None = None) -> None:
        result = result or {}

        def _updater(data: dict[str, Any]) -> dict[str, Any]:
            job = data.setdefault("jobs", {}).get(job_id)
            if not job:
                return data
            job["status"] = "completed"
            job["updated_at"] = self._now()
            job["result"] = result
            return data

        self.store.update(self._empty(), _updater)

    def mark_failed(self, job_id: str, error: str) -> None:
        def _updater(data: dict[str, Any]) -> dict[str, Any]:
            job = data.setdefault("jobs", {}).get(job_id)
            if not job:
                return data
            job["status"] = "failed"
            job["updated_at"] = self._now()
            job["error"] = error
            return data

        self.store.update(self._empty(), _updater)

    def mark_cancelled(self, job_id: str) -> bool:
        cancelled = False

        def _updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal cancelled
            job = data.setdefault("jobs", {}).get(job_id)
            if not job:
                return data
            if job.get("status") == "queued":
                job["status"] = "cancelled"
                job["updated_at"] = self._now()
                cancelled = True
            return data

        self.store.update(self._empty(), _updater)
        return cancelled
