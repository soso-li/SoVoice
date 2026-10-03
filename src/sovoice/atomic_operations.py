from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
from typing import Any
from uuid import uuid4

from .sqlite_connection import connect_sqlite
from .worker_failures import GENERIC_WORKER_FAILURE_MESSAGE


LEASE_SECONDS = 120
MAX_ATOMIC_AUDIO_BYTES = 8 * 1024 * 1024 * 1024


class AtomicLeaseConflict(RuntimeError):
    pass


class AtomicOperationStore:
    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()
        self.root = self.workspace / "atomic-operations"
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.workspace / "media.sqlite3"
        self._schema()
        self._cleanup_terminal_inputs()

    def create(
        self, owner_id: str, kind: str, audio: bytes | Path, input: dict[str, Any]
    ) -> dict[str, Any]:
        if kind not in {"transcribe", "align"}:
            raise ValueError("atomic operation kind is unsupported")
        audio_size = (
            audio.stat().st_size
            if isinstance(audio, Path) and audio.is_file()
            else len(audio) if isinstance(audio, bytes) else 0
        )
        if not owner_id or audio_size < 1:
            raise ValueError("owner and audio are required")
        if audio_size > MAX_ATOMIC_AUDIO_BYTES:
            raise ValueError("audio exceeds atomic operation size limit")
        operation_id = uuid4().hex
        path = self.root / f"{operation_id}.input"
        try:
            if isinstance(audio, Path):
                shutil.copyfile(audio, path)
            else:
                path.write_bytes(audio)
            now = datetime.now(UTC).isoformat()
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO atomic_operations VALUES (?, ?, ?, 'queued', ?, NULL, NULL, NULL, ?, NULL, NULL, ?, ?)",
                    (
                        operation_id,
                        owner_id,
                        kind,
                        json.dumps(input, ensure_ascii=False),
                        str(path.relative_to(self.workspace)),
                        now,
                        now,
                    ),
                )
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return self.get(operation_id, owner_id=owner_id)

    def claim(self, worker_id: str, worker: dict[str, Any]) -> dict[str, Any] | None:
        capabilities = worker.get("capabilities")
        slots = worker.get("slots")
        if not isinstance(capabilities, list) or not isinstance(slots, dict):
            return None
        transcribe_slots = slots.get("transcribe")
        if (
            not isinstance(transcribe_slots, int)
            or isinstance(transcribe_slots, bool)
            or transcribe_slots <= 0
        ):
            return None
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE atomic_operations SET status='queued', worker_id=NULL, lease_id=NULL, lease_expires_at=NULL, updated_at=? WHERE status='leased' AND lease_expires_at <= ?",
                (now, now),
            )
            active = connection.execute(
                "SELECT COUNT(*) FROM atomic_operations WHERE worker_id=? AND status='leased'",
                (worker_id,),
            ).fetchone()[0]
            if int(active) >= transcribe_slots:
                return None
            placeholders = ",".join("?" for _ in capabilities)
            if not placeholders:
                return None
            row = connection.execute(
                f"SELECT * FROM atomic_operations WHERE status='queued' AND kind IN ({placeholders}) ORDER BY created_at LIMIT 1",
                tuple(capabilities),
            ).fetchone()
            if row is None:
                return None
            lease_id = uuid4().hex
            expires = (now_dt + timedelta(seconds=LEASE_SECONDS)).isoformat()
            connection.execute(
                "UPDATE atomic_operations SET status='leased', worker_id=?, lease_id=?, lease_expires_at=?, updated_at=? WHERE operation_id=?",
                (worker_id, lease_id, expires, now, row["operation_id"]),
            )
        return {
            "operation_id": row["operation_id"],
            "kind": row["kind"],
            "lease_id": lease_id,
            "expires_at": expires,
            "input": json.loads(row["input_json"]),
        }

    def input_audio(self, worker_id: str, lease_id: str) -> bytes:
        return self.input_path(worker_id, lease_id).read_bytes()

    def input_path(self, worker_id: str, lease_id: str) -> Path:
        row = self._lease(worker_id, lease_id)
        return self.workspace / row["input_path"]

    def copy_input_to(
        self, worker_id: str, lease_id: str, destination: Path
    ) -> None:
        shutil.copyfile(self.input_path(worker_id, lease_id), destination)

    def active(self, worker_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            now = datetime.now(UTC).isoformat()
            connection.execute(
                "UPDATE atomic_operations SET status='queued', worker_id=NULL, lease_id=NULL, lease_expires_at=NULL, updated_at=? WHERE status='leased' AND lease_expires_at <= ?",
                (now, now),
            )
            rows = connection.execute(
                "SELECT * FROM atomic_operations WHERE worker_id=? AND status='leased' ORDER BY created_at",
                (worker_id,),
            ).fetchall()
        return [
            {
                "operation_id": row["operation_id"],
                "kind": row["kind"],
                "lease_id": row["lease_id"],
                "expires_at": row["lease_expires_at"],
                "input": json.loads(row["input_json"]),
            }
            for row in rows
        ]

    def heartbeat(self, worker_id: str, lease_ids: list[str]) -> list[dict[str, str]]:
        now = datetime.now(UTC)
        expires = (now + timedelta(seconds=LEASE_SECONDS)).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for lease_id in lease_ids:
                updated = connection.execute(
                    "UPDATE atomic_operations SET lease_expires_at=?, updated_at=? WHERE worker_id=? AND lease_id=? AND status='leased' AND lease_expires_at > ?",
                    (expires, now.isoformat(), worker_id, lease_id, now.isoformat()),
                )
                if updated.rowcount != 1:
                    raise AtomicLeaseConflict("atomic lease is not current")
        return [{"lease_id": lease_id, "expires_at": expires} for lease_id in lease_ids]

    def complete(
        self, worker_id: str, lease_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        return self._finish(worker_id, lease_id, "completed", result=result)

    def fail(self, worker_id: str, lease_id: str, message: str) -> dict[str, Any]:
        return self._finish(
            worker_id,
            lease_id,
            "failed",
            error=GENERIC_WORKER_FAILURE_MESSAGE,
        )

    def _finish(
        self,
        worker_id: str,
        lease_id: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM atomic_operations WHERE worker_id=? AND lease_id=? AND status='leased'",
                (worker_id, lease_id),
            ).fetchone()
            if row is None or row["lease_expires_at"] <= datetime.now(UTC).isoformat():
                raise AtomicLeaseConflict("atomic lease is not current")
            connection.execute(
                "UPDATE atomic_operations SET status=?, result_json=?, error_message=?, worker_id=NULL, lease_id=NULL, lease_expires_at=NULL, updated_at=? WHERE operation_id=?",
                (
                    status,
                    json.dumps(result, ensure_ascii=False)
                    if result is not None
                    else None,
                    error,
                    datetime.now(UTC).isoformat(),
                    row["operation_id"],
                ),
            )
        self._cleanup_terminal_inputs()
        return self.get(row["operation_id"], owner_id=row["owner_id"])

    def wait(self, operation_id: str, *, owner_id: str) -> dict[str, Any]:
        operation = self.get(operation_id, owner_id=owner_id)
        if operation["status"] == "failed":
            raise RuntimeError(operation["error"])
        return operation

    def get(self, operation_id: str, *, owner_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM atomic_operations WHERE operation_id=? AND owner_id=?",
                (operation_id, owner_id),
            ).fetchone()
        if row is None:
            raise FileNotFoundError("atomic operation not found")
        input_path = self.workspace / row["input_path"]
        return {
            "operation_id": row["operation_id"],
            "kind": row["kind"],
            "status": row["status"],
            "input": json.loads(row["input_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error_message"],
            "cleanup_pending": row["status"] in {"completed", "failed"}
            and input_path.exists(),
        }

    def _cleanup_terminal_inputs(self) -> None:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT input_path FROM atomic_operations WHERE status IN ('completed', 'failed')"
            ).fetchall()
        for row in rows:
            try:
                (self.workspace / row["input_path"]).unlink(missing_ok=True)
            except OSError:
                continue

    def _lease(self, worker_id: str, lease_id: str) -> sqlite3.Row:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM atomic_operations WHERE worker_id=? AND lease_id=? AND status='leased'",
                (worker_id, lease_id),
            ).fetchone()
        if row is None or row["lease_expires_at"] <= datetime.now(UTC).isoformat():
            raise AtomicLeaseConflict("atomic lease is not current")
        return row

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database)
        connection.row_factory = sqlite3.Row
        return connection

    def _schema(self) -> None:
        with self._connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS atomic_operations(operation_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, input_json TEXT NOT NULL, worker_id TEXT, lease_id TEXT, lease_expires_at TEXT, input_path TEXT NOT NULL, result_json TEXT, error_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
