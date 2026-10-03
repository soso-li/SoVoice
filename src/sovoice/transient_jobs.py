from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import re
import shutil
from typing import Any
from uuid import uuid4

from .diagnostics import classify_failure


STEP_ORDER = [
    "download",
    "normalize_audio",
    "transcribe",
]
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class TransientJobStore:
    """Attempt-local files and metadata; authoritative state stays in MediaStore."""

    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = workspace_dir / ".pipeline-transient"
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._sequence = 0

    def create(
        self,
        url: str,
        asr_backend: str,
        *,
        source_key: str | None = None,
        run_signature: str | None = None,
        source_kind: str | None = None,
    ) -> dict[str, Any]:
        job_id = self._new_job_id()
        (self.workspace_dir / job_id).mkdir(parents=True, exist_ok=False)
        self._sequence += 1
        now = datetime.now(UTC).isoformat()
        job = {
            "job_id": job_id,
            "job_dir_name": job_id,
            "sequence": self._sequence,
            "url": url,
            "created_at": now,
            "updated_at": now,
            "status": "running",
            "current_step": None,
            "steps": {step: "pending" for step in STEP_ORDER},
            "settings": {"asr_backend": asr_backend},
            "source_title": None,
            "source_key": source_key,
            "run_signature": run_signature,
            "source_kind": source_kind,
            "duration_sec": None,
            "artifacts": {},
            "errors": [],
            "warnings": [],
            "failure": None,
            "recoverable": True,
            "step_times": {},
        }
        self.save(job)
        return job

    def find_reusable(
        self, *, source_key: str, run_signature: str
    ) -> dict[str, Any] | None:
        matches = [
            job
            for job in self._jobs.values()
            if job.get("source_key") == source_key
            and job.get("run_signature") == run_signature
            and str(job.get("status") or "")
            in {"completed", "running", "queued", "failed"}
        ]
        for status in ("completed", "running", "queued", "failed"):
            candidates = [job for job in matches if job.get("status") == status]
            if candidates:
                return max(candidates, key=lambda job: str(job.get("created_at") or ""))
        return None

    def load(self, job_id: str) -> dict[str, Any]:
        value = self._validate_job_id(job_id)
        try:
            return self._jobs[value]
        except KeyError as exc:
            raise FileNotFoundError(f"job not found: {job_id}") from exc

    def list(self) -> list[dict[str, Any]]:
        return list(self._jobs.values())

    def save(self, job: dict[str, Any]) -> None:
        job_id = self._validate_job_id(str(job.get("job_id") or ""))
        job["updated_at"] = datetime.now(UTC).isoformat()
        job.setdefault("job_dir_name", job_id)
        self._jobs[job_id] = job

    def job_dir(self, job: dict[str, Any]) -> Path:
        return self.workspace_dir / str(job.get("job_dir_name") or job["job_id"])

    def rename_job_dir(self, job: dict[str, Any], new_dir_name: str) -> Path:
        old_dir = self.job_dir(job)
        candidate = str(new_dir_name or "").strip()
        if not candidate:
            raise ValueError("new_dir_name must not be empty")
        new_dir = self.workspace_dir / candidate
        if new_dir.resolve() == old_dir.resolve():
            return old_dir
        if new_dir.exists():
            raise FileExistsError(f"job dir already exists: {new_dir}")
        old_dir.rename(new_dir)
        job["job_dir_name"] = new_dir.name
        return new_dir

    def artifact_path(self, job: dict[str, Any], key: str) -> Path | None:
        relative = job.get("artifacts", {}).get(key)
        return self.job_dir(job) / str(relative) if relative else None

    def delete(self, job_id: str) -> None:
        job = self.load(job_id)
        shutil.rmtree(self.job_dir(job), ignore_errors=True)
        self._jobs.pop(job_id, None)

    @staticmethod
    def _new_job_id() -> str:
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        return f"{timestamp}_{uuid4().hex[:8]}"

    @staticmethod
    def _validate_job_id(job_id: str) -> str:
        value = str(job_id or "").strip()
        if not value or not _JOB_ID_RE.fullmatch(value):
            raise FileNotFoundError(f"job not found: {job_id}")
        return value


def set_artifact(job: dict[str, Any], key: str, path: Path, job_dir: Path) -> None:
    job.setdefault("artifacts", {})[key] = str(path.relative_to(job_dir))


def mark_step(job: dict[str, Any], step: str, status: str) -> None:
    now = datetime.now(UTC).isoformat()
    job["current_step"] = step
    job["steps"][step] = status
    slot = job.setdefault("step_times", {}).setdefault(step, {})
    slot["status"] = status
    if status == "running":
        slot["started_at"] = now
        slot["finished_at"] = None
    if status in {"completed", "failed"}:
        slot.setdefault("started_at", now)
        slot["finished_at"] = now


def append_error(job: dict[str, Any], step: str, message: str) -> None:
    job.setdefault("errors", []).append(
        {"step": step, "message": message, "timestamp": datetime.now(UTC).isoformat()}
    )


def append_warning(job: dict[str, Any], step: str, message: str) -> None:
    job.setdefault("warnings", []).append(
        {
            "step": step,
            "message": str(message),
            "timestamp": datetime.now(UTC).isoformat(),
        }
    )


def set_failure(job: dict[str, Any], step: str, message: str) -> None:
    failure = classify_failure(step, message)
    job["failure"] = failure
    job["recoverable"] = bool(failure.get("recoverable", True))


def clear_failure(job: dict[str, Any]) -> None:
    job["failure"] = None
    job["recoverable"] = True
