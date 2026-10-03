from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha256
from io import BytesIO
import base64
import binascii
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import struct
import subprocess
import wave
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from .longform_tts import LongFormStore
from .sqlite_connection import connect_sqlite
from .cosyvoice3_offline import (
    COSYVOICE3_OFFLINE_BACKEND,
    COSYVOICE3_OFFLINE_REVISION,
    COSYVOICE3_PROFILE_BACKEND,
)
from .text_validation import required_text as _required_text

from .spoken_text import SpokenTextStore
from .voice_profile_assets import COSYVOICE3_REFERENCE_PROFILE_BACKEND
from .voice_profile_errors import VoiceProfileConflictError
from .voice_profiles import VoiceProfileStore
from .voice_studio_catalog import (
    DEFAULT_LANGUAGE_MODE,
    DEFAULT_SPEED,
    DEFAULT_STYLE,
    SPEEDS,
    STYLES,
    STYLE_PRESET_VERSION,
)
from .request_context import (
    current_correlation_id,
    current_request_id,
    ensure_request_correlation_schema,
    record_resource_correlation,
)
from .work_scheduling import realtime_work_pending


NATIVE_SAMPLE_RATE = 24_000
BACKEND_VERSION = "fake-tts-v1"
OFFLINE_TTS_CAPABILITY = "offline_tts"
VOICE_GENERATION_LEASE_SECONDS = 120
MAX_FAKE_WAV_BYTES = 32 * 1024 * 1024
GENERATION_PURPOSE = "narration"


@dataclass(frozen=True)
class _ExportPlan:
    export_id: str
    generation_id: str
    format: str
    sample_rate: int
    resample: bool
    temporary_path: Path
    final_path: Path
    created_at: str

    def payload(
        self, *, sha256_digest: str = "", rendered: bool = False
    ) -> dict[str, Any]:
        return {
            "export_id": self.export_id,
            "format": self.format,
            "sample_rate": self.sample_rate,
            "path": str(self.final_path),
            "sha256": sha256_digest,
            "rendered": rendered,
            "created_at": self.created_at,
        }


class _VoiceGenerationRepository:
    """SQLite persistence and lease state for voice generations."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.ensure_schema()

    def connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def claim(
        self,
        *,
        worker_id: str,
        available_slots: int,
        backend_version: str,
        now: str,
        expires_at: str,
    ) -> sqlite3.Row | None:
        with self.transaction() as connection:
            self.requeue_expired(connection, now)
            if realtime_work_pending(connection, worker_id):
                return None
            active = connection.execute(
                """
                SELECT COUNT(*) AS count FROM voice_generations
                WHERE worker_id = ? AND status = 'processing' AND lease_expires_at > ?
                """,
                (worker_id, now),
            ).fetchone()
            if int(active["count"] if active is not None else 0) >= available_slots:
                return None
            rows = connection.execute(
                """
                SELECT * FROM voice_generations AS generation WHERE status = 'queued'
                  AND NOT EXISTS (
                    SELECT 1 FROM voice_generation_segments AS segment
                    WHERE segment.generation_id = generation.generation_id
                  )
                ORDER BY created_at, generation_id
                """
            ).fetchall()
            row = next(
                (
                    candidate
                    for candidate in rows
                    if json.loads(str(candidate["snapshot_json"])).get(
                        "backend_version"
                    )
                    == backend_version
                ),
                None,
            )
            if row is None:
                return None
            lease_id = uuid4().hex
            connection.execute(
                """
                UPDATE voice_generations
                SET status = 'processing', worker_id = ?, lease_id = ?, leased_at = ?,
                    lease_expires_at = ?, attempts = attempts + 1,
                    error_code = NULL, error_message = NULL, updated_at = ?
                WHERE generation_id = ? AND status = 'queued'
                """,
                (worker_id, lease_id, now, expires_at, now, row["generation_id"]),
            )
            return connection.execute(
                "SELECT * FROM voice_generations WHERE generation_id = ?",
                (row["generation_id"],),
            ).fetchone()

    def active_leases(self, worker_id: str, now: str) -> list[sqlite3.Row]:
        with self.transaction() as connection:
            self.requeue_expired(connection, now)
            return connection.execute(
                """
                SELECT * FROM voice_generations
                WHERE worker_id = ? AND status = 'processing' AND lease_expires_at > ?
                ORDER BY leased_at, generation_id
                """,
                (worker_id, now),
            ).fetchall()

    def renew_leases(
        self,
        worker_id: str,
        lease_ids: list[str],
        *,
        now: str,
        expires_at: str,
    ) -> list[dict[str, str]]:
        renewed = []
        with self.transaction() as connection:
            for lease_id in lease_ids:
                row = self.current_lease(connection, worker_id, lease_id)
                connection.execute(
                    """
                    UPDATE voice_generations SET lease_expires_at = ?, updated_at = ?
                    WHERE generation_id = ?
                    """,
                    (expires_at, now, row["generation_id"]),
                )
                renewed.append({"lease_id": lease_id, "expires_at": expires_at})
        return renewed

    def lease(self, worker_id: str, lease_id: str) -> sqlite3.Row:
        with self.connect() as connection:
            return self.current_lease(connection, worker_id, lease_id)

    def insert(
        self,
        connection: sqlite3.Connection,
        *,
        generation_id: str,
        owner_id: str,
        snapshot: dict[str, Any],
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO voice_generations(
                generation_id, owner_id, profile_audit_identity, status,
                snapshot_json, master_path, master_sha256, sample_rate,
                channels, sample_width, request_id, correlation_id,
                created_at, updated_at
            ) VALUES (?, ?, ?, 'queued', ?, '', '', ?, 1, 2, ?, ?, ?, ?)
            """,
            (
                generation_id,
                owner_id,
                snapshot["voice_profile"]["audit_identity"],
                json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                NATIVE_SAMPLE_RATE,
                snapshot.get("request_id") or current_request_id(),
                snapshot.get("correlation_id") or current_correlation_id(),
                created_at,
                created_at,
            ),
        )
        record_resource_correlation(
            connection,
            "voice_generation",
            generation_id,
            created_at,
            request_id=str(snapshot.get("request_id") or "") or None,
            correlation_id=str(snapshot.get("correlation_id") or "") or None,
        )

    def get(self, owner_id: str, generation_id: str) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM voice_generations WHERE owner_id = ? AND generation_id = ?",
                (owner_id, generation_id),
            ).fetchone()
            if row is None:
                raise FileNotFoundError("voice generation not found")
            exports = connection.execute(
                "SELECT * FROM voice_generation_exports WHERE generation_id = ? ORDER BY created_at",
                (generation_id,),
            ).fetchall()
        return _generation_payload(row, exports)

    def list(self, owner_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT generation_id FROM voice_generations " "WHERE owner_id = ? ORDER BY created_at DESC",
                (owner_id,),
            ).fetchall()
        return [self.get(owner_id, str(row["generation_id"])) for row in rows]

    def exists(self, owner_id: str, generation_id: str) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM voice_generations
                WHERE owner_id = ? AND generation_id = ?
                """,
                (owner_id, generation_id),
            ).fetchone()
        return row is not None

    def add_export(
        self,
        generation_id: str,
        export: dict[str, Any],
        created_at: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        def insert(active: sqlite3.Connection) -> None:
            active.execute(
                """
                INSERT INTO voice_generation_exports(
                    export_id, generation_id, format, sample_rate, path, sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    export["export_id"],
                    generation_id,
                    export["format"],
                    export["sample_rate"],
                    export["path"],
                    export["sha256"],
                    created_at,
                ),
            )

        if connection is not None:
            insert(connection)
        else:
            with self.connect() as connection:
                insert(connection)

    def add_operation(
        self,
        connection: sqlite3.Connection,
        *,
        operation_id: str,
        generation_id: str,
        owner_id: str,
        kind: str,
        worker_id: str = "",
        lease_id: str = "",
        temporary_path: str = "",
        final_path: str = "",
        payload: dict[str, Any],
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO voice_generation_asset_operations(
                operation_id, generation_id, owner_id, kind, worker_id,
                lease_id, temporary_path, final_path, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                operation_id,
                generation_id,
                owner_id,
                kind,
                worker_id,
                lease_id,
                temporary_path,
                final_path,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                created_at,
            ),
        )

    def stage_master_operation(
        self,
        *,
        operation_id: str,
        worker_id: str,
        lease_id: str,
        temporary_path: str,
        final_path: str,
        payload: dict[str, Any],
        created_at: str,
    ) -> sqlite3.Row:
        with self.transaction() as connection:
            row = self.current_lease(connection, worker_id, lease_id)
            self.add_operation(
                connection,
                operation_id=operation_id,
                generation_id=str(row["generation_id"]),
                owner_id=str(row["owner_id"]),
                kind="master",
                worker_id=worker_id,
                lease_id=lease_id,
                temporary_path=temporary_path,
                final_path=final_path,
                payload=payload,
                created_at=created_at,
            )
            return row

    def stage_export_operation(
        self,
        *,
        operation_id: str,
        generation_id: str,
        owner_id: str,
        temporary_path: str,
        final_path: str,
        payload: dict[str, Any],
        created_at: str,
    ) -> None:
        with self.transaction() as connection:
            self.require_exportable(connection, owner_id, generation_id)
            self.add_operation(
                connection,
                operation_id=operation_id,
                generation_id=generation_id,
                owner_id=owner_id,
                kind="export",
                temporary_path=temporary_path,
                final_path=final_path,
                payload=payload,
                created_at=created_at,
            )

    def stage_delete_operation(
        self,
        *,
        operation_id: str,
        generation_id: str,
        owner_id: str,
        temporary_path: str,
        final_path: str,
        deleted_at: str,
    ) -> None:
        with self.transaction() as connection:
            self.require_generation(connection, owner_id, generation_id)
            if self.has_delete_operation(connection, generation_id):
                raise ValueError("voice generation is already being deleted")
            self.add_operation(
                connection,
                operation_id=operation_id,
                generation_id=generation_id,
                owner_id=owner_id,
                kind="delete",
                temporary_path=temporary_path,
                final_path=final_path,
                payload={"deleted_at": deleted_at},
                created_at=deleted_at,
            )

    def update_operation_payload(
        self, operation_id: str, payload: dict[str, Any]
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE voice_generation_asset_operations
                SET payload_json = ? WHERE operation_id = ?
                """,
                (
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    operation_id,
                ),
            )

    def discard_operation(self, operation_id: str) -> None:
        with self.connect() as connection:
            self.remove_operation(connection, operation_id)

    def pending_operations(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM voice_generation_asset_operations
                ORDER BY CASE kind WHEN 'delete' THEN 0 ELSE 1 END,
                         created_at, operation_id
                """
            ).fetchall()
        return [
            {**dict(row), "payload": json.loads(str(row["payload_json"]))}
            for row in rows
        ]

    @staticmethod
    def remove_operation(
        connection: sqlite3.Connection, operation_id: str
    ) -> None:
        connection.execute(
            "DELETE FROM voice_generation_asset_operations WHERE operation_id = ?",
            (operation_id,),
        )

    @staticmethod
    def generation_row(
        connection: sqlite3.Connection, generation_id: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM voice_generations WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()

    @staticmethod
    def require_generation(
        connection: sqlite3.Connection, owner_id: str, generation_id: str
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM voice_generations
            WHERE owner_id = ? AND generation_id = ?
            """,
            (owner_id, generation_id),
        ).fetchone()
        if row is None:
            raise FileNotFoundError("voice generation not found")
        return row

    def require_exportable(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        generation_id: str,
    ) -> sqlite3.Row:
        row = self.require_generation(connection, owner_id, generation_id)
        if str(row["status"]) != "completed":
            raise ValueError("voice generation is not completed")
        if self.has_delete_operation(connection, generation_id):
            raise ValueError("voice generation is being deleted")
        return row

    @staticmethod
    def has_delete_operation(
        connection: sqlite3.Connection, generation_id: str
    ) -> bool:
        return (
            connection.execute(
                """
                SELECT 1 FROM voice_generation_asset_operations
                WHERE generation_id = ? AND kind = 'delete'
                """,
                (generation_id,),
            ).fetchone()
            is not None
        )

    def complete_master(
        self,
        connection: sqlite3.Connection,
        *,
        worker_id: str,
        lease_id: str,
        generation_id: str,
        operation_id: str,
        master_path: str,
        payload: dict[str, Any],
        updated_at: str,
    ) -> sqlite3.Row:
        row = self.require_master_completable(
            connection,
            worker_id=worker_id,
            lease_id=lease_id,
            generation_id=generation_id,
        )
        connection.execute(
            """
            UPDATE voice_generations
            SET status = 'completed', master_path = ?, master_sha256 = ?,
                sample_rate = ?, channels = ?, sample_width = ?,
                worker_id = NULL, lease_id = NULL, leased_at = NULL,
                lease_expires_at = NULL, error_code = NULL,
                error_message = NULL, updated_at = ?
            WHERE generation_id = ?
            """,
            (
                master_path,
                payload["sha256"],
                int(payload["sample_rate"]),
                int(payload["channels"]),
                int(payload["sample_width"]),
                updated_at,
                generation_id,
            ),
        )
        self.remove_operation(connection, operation_id)
        return row

    def require_master_completable(
        self,
        connection: sqlite3.Connection,
        *,
        worker_id: str,
        lease_id: str,
        generation_id: str,
    ) -> sqlite3.Row:
        row = self.current_lease(connection, worker_id, lease_id)
        if str(row["generation_id"]) != generation_id:
            raise ValueError("voice generation lease is not current")
        if self.has_delete_operation(connection, generation_id):
            raise ValueError("voice generation is being deleted")
        return row

    def fail(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        *,
        retryable: bool,
        updated_at: str,
    ) -> tuple[str, str]:
        with self.transaction() as connection:
            row = self.current_lease(connection, worker_id, lease_id)
            status = "queued" if retryable else "failed"
            connection.execute(
                """
                UPDATE voice_generations SET status = ?, worker_id = NULL,
                    lease_id = NULL, leased_at = NULL, lease_expires_at = NULL,
                    error_code = 'voice_generation_failed', error_message = ?, updated_at = ?
                WHERE generation_id = ?
                """,
                (status, message, updated_at, row["generation_id"]),
            )
            return str(row["owner_id"]), str(row["generation_id"])

    def retry(self, owner_id: str, generation_id: str, updated_at: str) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM voice_generations WHERE owner_id = ? AND generation_id = ?",
                (owner_id, generation_id),
            ).fetchone()
            if row is None:
                raise FileNotFoundError("voice generation not found")
            if str(row["status"]) != "failed":
                raise ValueError("only failed voice generations can be retried")
            connection.execute(
                """
                UPDATE voice_generation_segments
                SET status = 'queued', worker_id = NULL, lease_id = NULL,
                    leased_at = NULL, lease_expires_at = NULL, updated_at = ?
                WHERE generation_id = ? AND status = 'failed'
                """,
                (updated_at, generation_id),
            )
            connection.execute(
                """
                UPDATE voice_generations
                SET status = 'queued', worker_id = NULL, lease_id = NULL,
                    leased_at = NULL, lease_expires_at = NULL,
                    error_code = NULL, error_message = NULL, updated_at = ?
                WHERE generation_id = ?
                """,
                (updated_at, generation_id),
            )

    def complete_export(
        self,
        connection: sqlite3.Connection,
        *,
        owner_id: str,
        generation_id: str,
        operation_id: str,
        export: dict[str, Any],
        created_at: str,
    ) -> None:
        self.require_exportable(connection, owner_id, generation_id)
        self.add_export(
            generation_id,
            export,
            created_at,
            connection=connection,
        )
        self.remove_operation(connection, operation_id)

    @staticmethod
    def complete_reconciled_master(
        connection: sqlite3.Connection,
        *,
        generation_id: str,
        master_path: str,
        payload: dict[str, Any],
    ) -> None:
        connection.execute(
            """
            UPDATE voice_generations
            SET status = 'completed', master_path = ?, master_sha256 = ?,
                sample_rate = ?, channels = ?, sample_width = ?,
                worker_id = NULL, lease_id = NULL, leased_at = NULL,
                lease_expires_at = NULL, error_code = NULL,
                error_message = NULL, updated_at = ?
            WHERE generation_id = ?
            """,
            (
                master_path,
                str(payload["sha256"]),
                int(payload["sample_rate"]),
                int(payload["channels"]),
                int(payload["sample_width"]),
                str(payload["completed_at"]),
                generation_id,
            ),
        )

    @staticmethod
    def add_reconciled_export(
        connection: sqlite3.Connection,
        *,
        generation_id: str,
        payload: dict[str, Any],
        sha256_digest: str,
    ) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO voice_generation_exports(
                export_id, generation_id, format, sample_rate, path,
                sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(payload["export_id"]),
                generation_id,
                str(payload["format"]),
                int(payload["sample_rate"]),
                str(payload["path"]),
                sha256_digest,
                str(payload["created_at"]),
            ),
        )

    def delete(
        self,
        owner_id: str,
        generation_id: str,
        deleted_at: str,
        cleanup_path: str,
        operation_id: str,
    ) -> None:
        with self.transaction() as connection:
            deleted = connection.execute(
                "DELETE FROM voice_generations WHERE owner_id = ? AND generation_id = ?",
                (owner_id, generation_id),
            )
            if deleted.rowcount != 1:
                raise FileNotFoundError("voice generation not found")
            connection.execute(
                """
                INSERT INTO voice_generation_deletions(
                    generation_id, owner_id, deleted_at,
                    cleanup_path, cleanup_pending, cleanup_error
                ) VALUES (?, ?, ?, ?, ?, '')
                """,
                (
                    generation_id,
                    owner_id,
                    deleted_at,
                    cleanup_path,
                    1,
                ),
            )
            self.remove_operation(connection, operation_id)

    def pending_deletions(self) -> list[dict[str, str]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT generation_id, cleanup_path
                FROM voice_generation_deletions
                WHERE cleanup_pending = 1
                ORDER BY deleted_at, generation_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def complete_deletion_cleanup(self, generation_id: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE voice_generation_deletions
                SET cleanup_path = '', cleanup_pending = 0, cleanup_error = ''
                WHERE generation_id = ?
                """,
                (generation_id,),
            )

    def record_deletion_cleanup_error(
        self, generation_id: str, message: str
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE voice_generation_deletions SET cleanup_error = ?
                WHERE generation_id = ? AND cleanup_pending = 1
                """,
                (message, generation_id),
            )

    def deletion_events(self, owner_id: str) -> list[dict[str, str]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT generation_id, owner_id, deleted_at " "FROM voice_generation_deletions WHERE owner_id = ?",
                (owner_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def ensure_schema(self) -> None:
        with self.connect() as connection:
            _ensure_generation_schema(connection)

    @staticmethod
    def current_lease(connection: sqlite3.Connection, worker_id: str, lease_id: str) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM voice_generations
            WHERE worker_id = ? AND lease_id = ? AND status = 'processing'
            """,
            (worker_id, lease_id),
        ).fetchone()
        if row is None:
            raise ValueError("voice generation lease is not current")
        if datetime.fromisoformat(str(row["lease_expires_at"])) <= datetime.now(UTC):
            raise ValueError("voice generation lease has expired")
        return row

    @staticmethod
    def requeue_expired(connection: sqlite3.Connection, now: str) -> None:
        connection.execute(
            """
            UPDATE voice_generations
            SET status = 'queued', worker_id = NULL, lease_id = NULL,
                leased_at = NULL, lease_expires_at = NULL,
                error_code = 'lease_expired',
                error_message = 'Worker lease expired', updated_at = ?
            WHERE status = 'processing' AND lease_expires_at <= ?
            """,
            (now, now),
        )


class _VoiceGenerationAssets:
    """Filesystem storage and format conversion for generation audio."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.root = workspace / "voice-generations"
        self.root.mkdir(parents=True, exist_ok=True)
        self.operation_root = self.root / ".operations"
        self.operation_root.mkdir(parents=True, exist_ok=True)

    def write_master(self, operation_id: str, data: bytes) -> Path:
        temporary = self.operation_root / f"{operation_id}.wav"
        try:
            with temporary.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return temporary

    def master_path(self, generation_id: str) -> Path:
        return self.root / generation_id / "master.wav"

    @staticmethod
    def publish(temporary: Path, final: Path) -> None:
        final.parent.mkdir(parents=True, exist_ok=True)
        temporary.replace(final)

    def stage_delete(
        self, generation_id: str, staged: Path | None = None
    ) -> Path | None:
        source = self.root / generation_id
        if not source.exists():
            return None
        staged = staged or self.root / f".delete-{generation_id}-{uuid4().hex}"
        source.replace(staged)
        return staged

    def restore_delete(self, generation_id: str, staged: Path) -> None:
        staged.replace(self.root / generation_id)

    @staticmethod
    def finish_delete(staged: Path) -> None:
        shutil.rmtree(staged)

    def read(self, relative_path: str) -> bytes:
        return (self.workspace / relative_path).read_bytes()

    def build_export_plan(
        self,
        generation_id: str,
        format: str,
        sample_rate: int | None,
        *,
        operation_id: str,
        export_id: str,
        created_at: str,
    ) -> _ExportPlan:
        format = str(format or "").lower()
        if format not in {"wav", "flac", "mp3"}:
            raise ValueError("format must be wav, flac, or mp3")
        if sample_rate is not None and (
            isinstance(sample_rate, bool)
            or not isinstance(sample_rate, int)
            or sample_rate < 8_000
            or sample_rate > 96_000
        ):
            raise ValueError("sample_rate must be between 8000 and 96000")
        target_rate = sample_rate or NATIVE_SAMPLE_RATE
        suffix = f"-{target_rate}" if sample_rate is not None else ""
        target = self.root / generation_id / f"export-{export_id}{suffix}.{format}"
        temporary = self.operation_root / f"{operation_id}.{format}"
        return _ExportPlan(
            export_id=export_id,
            generation_id=generation_id,
            format=format,
            sample_rate=target_rate,
            resample=sample_rate is not None,
            temporary_path=temporary.relative_to(self.workspace),
            final_path=target.relative_to(self.workspace),
            created_at=created_at,
        )

    def write_export(
        self,
        master_data: bytes,
        plan: _ExportPlan,
    ) -> dict[str, Any]:
        temporary = self.workspace / plan.temporary_path
        master = temporary.with_suffix(".source.wav")
        try:
            master.write_bytes(master_data)
            if plan.format == "wav":
                _derive_wav(master, temporary, plan.sample_rate)
            else:
                _ffmpeg_export(
                    master,
                    temporary,
                    plan.format,
                    plan.sample_rate if plan.resample else None,
                )
            _validate_export_file(temporary, plan.format, plan.sample_rate)
            return plan.payload(
                sha256_digest=sha256(temporary.read_bytes()).hexdigest(),
                rendered=True,
            )
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        finally:
            master.unlink(missing_ok=True)


class VoiceStudioStore:
    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.database_path = self.workspace / "media.sqlite3"
        self.profiles = VoiceProfileStore(self.workspace)
        self.spoken_text = SpokenTextStore(self.workspace)
        self.generations = _VoiceGenerationRepository(self.database_path)
        self.longform = LongFormStore(self.workspace)
        self.assets = _VoiceGenerationAssets(self.workspace)
        self.longform.reconcile_accept_operations()
        for generation_id in self.longform.ready_to_finalize():
            try:
                merged, ranges = self.longform.merge_verified(generation_id)
                self.longform.finalize(
                    generation_id, self.assets.master_path(generation_id), merged, ranges
                )
            except Exception as error:
                self.longform.record_finalize_failure(generation_id, str(error))
        try:
            self.longform.cleanup_completed_segments()
        except OSError:
            pass
        self.reconcile_asset_operations()
        self.reconcile_deletions()

    def create_generation(
        self,
        *,
        owner_id: str,
        profile_id: str,
        text: str,
        spoken_text: str | None = None,
        language_mode: str = DEFAULT_LANGUAGE_MODE,
        dictionary_revision: str | None = None,
        style: str = DEFAULT_STYLE,
        style_instruction: str | None = None,
        speed: str = DEFAULT_SPEED,
        seed: int | None = None,
        allow_unverified_language: bool = False,
        source: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        owner_id = _required_text(owner_id, "owner_id")
        prepared = self.spoken_text.prepare_external(
            owner_id,
            text,
            language_mode,
            spoken_text=spoken_text,
            dictionary_revision=dictionary_revision,
            allow_unverified_language=allow_unverified_language,
        )
        if style not in STYLES:
            raise ValueError("style must be neutral, storytelling, calm, energetic, or custom")
        if style == "custom":
            final_style_instruction = _required_text(style_instruction, "style_instruction", preserve=True)
        else:
            if style_instruction is not None:
                raise ValueError("style_instruction is only valid for custom style")
            final_style_instruction = STYLES[style][1]
        if speed not in SPEEDS:
            raise ValueError("speed must be slow, normal, or fast")
        profile = self.profiles.get_profile(owner_id, profile_id)
        cosyvoice_profile_backends = {
            COSYVOICE3_PROFILE_BACKEND,
            COSYVOICE3_REFERENCE_PROFILE_BACKEND,
        }
        if (
            profile.get("backend") in cosyvoice_profile_backends
            and profile.get("backend_revision") != COSYVOICE3_OFFLINE_REVISION
        ):
            raise VoiceProfileConflictError(
                "voice_profile_backend_unsupported",
                "CosyVoice profile revision does not match the production pin",
            )
        real_cosyvoice = (
            profile.get("backend") in cosyvoice_profile_backends
            and profile.get("backend_revision") == COSYVOICE3_OFFLINE_REVISION
        )
        generation_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        final_seed = seed if seed is not None else secrets.randbits(31)
        if isinstance(final_seed, bool) or not isinstance(final_seed, int):
            raise ValueError("seed must be an integer")
        profile_snapshot_sha256 = sha256(
            json.dumps(profile, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        snapshot = {
            **prepared,
            "voice_profile": {
                "profile_id": str(profile["profile_id"]),
                "audit_identity": str(profile["profile_audit_identity"]),
                "display_name": str(profile["display_name"]),
                "voice_owner": str(profile["voice_owner"]),
                "reference_text": str(profile.get("reference_text") or ""),
                "snapshot_sha256": profile_snapshot_sha256,
            },
            "backend": (
                COSYVOICE3_OFFLINE_BACKEND if real_cosyvoice else "fake-tts"
            ),
            "backend_version": (
                COSYVOICE3_OFFLINE_REVISION if real_cosyvoice else BACKEND_VERSION
            ),
            "style": {
                "preset": style,
                "instruction": final_style_instruction,
                "preset_version": STYLE_PRESET_VERSION,
            },
            "speed": {"preset": speed, "multiplier": SPEEDS[speed][1]},
            "seed": final_seed,
        }
        if source is not None:
            snapshot["source"] = _generation_source(source)
        if request_id:
            snapshot["request_id"] = _required_text(request_id, "request_id")
        correlation_id = current_correlation_id()
        if source is not None:
            try:
                with connect_sqlite(self.database_path) as correlation_connection:
                    row = correlation_connection.execute(
                        """
                        SELECT stage.correlation_id
                        FROM processing_stages AS stage
                        JOIN media_summary_versions AS summary
                          ON summary.run_id = stage.analysis_run_id
                        WHERE summary.summary_id = ? AND stage.correlation_id IS NOT NULL
                        """,
                        (snapshot["source"]["summary_id"],),
                    ).fetchone()
            except sqlite3.OperationalError:
                row = None
            if row is not None and row[0]:
                correlation_id = str(row[0])
        snapshot["correlation_id"] = correlation_id

        def record_generation(connection: sqlite3.Connection, usage: dict[str, Any]) -> None:
            snapshot["voice_profile"]["usage_id"] = usage["usage_id"]
            self.generations.insert(
                connection,
                generation_id=generation_id,
                owner_id=owner_id,
                snapshot=snapshot,
                created_at=created_at,
            )
            self.longform.insert_plan(
                connection,
                generation_id=generation_id,
                snapshot=snapshot,
                created_at=created_at,
            )

        self.profiles.authorize_usage(
            owner_id,
            profile_id,
            GENERATION_PURPOSE,
            record_authorized=record_generation,
        )
        return self.get_generation(owner_id, generation_id)

    def create_summary_narration(
        self,
        *,
        owner_id: str,
        profile_id: str,
        media_id: str,
        summary: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        text = _required_text(summary.get("summary"), "summary", preserve=True)
        return self.create_generation(
            owner_id=owner_id,
            profile_id=profile_id,
            text=text,
            style="storytelling",
            speed="normal",
            source={
                "kind": "media_summary",
                "media_id": media_id,
                "summary_id": summary.get("summary_id"),
                "summary_version": summary.get("version"),
            },
            request_id=request_id,
        )

    def claim_generation(self, worker_id: str, worker: dict[str, Any]) -> dict[str, Any] | None:
        worker_id = _required_text(worker_id, "worker_id")
        capabilities = worker.get("capabilities")
        slots = worker.get("slots")
        model_revisions = worker.get("model_revisions")
        if not isinstance(capabilities, list) or OFFLINE_TTS_CAPABILITY not in capabilities:
            raise ValueError("Worker does not declare offline_tts capability")
        if not isinstance(slots, dict) or int(slots.get(OFFLINE_TTS_CAPABILITY, 0)) < 1:
            return None
        if not isinstance(model_revisions, dict):
            raise ValueError("Worker does not declare an offline_tts revision")
        backend_version = str(model_revisions.get(OFFLINE_TTS_CAPABILITY) or "")
        if backend_version not in {BACKEND_VERSION, COSYVOICE3_OFFLINE_REVISION}:
            raise ValueError("Worker offline_tts revision is unsupported")
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        expires_at = (now_dt + timedelta(seconds=VOICE_GENERATION_LEASE_SECONDS)).isoformat()
        total_slots = int(slots[OFFLINE_TTS_CAPABILITY])
        shortform_active = len(self.generations.active_leases(worker_id, now))
        longform_slots = total_slots - shortform_active
        if longform_slots < 1:
            return None
        longform = self.longform.claim(
            worker_id,
            available_slots=longform_slots,
            backend_version=backend_version,
            now=now,
            expires_at=expires_at,
        )
        if longform is not None:
            return longform
        remaining_slots = total_slots - len(
            self.longform.active_leases(worker_id, now)
        )
        if remaining_slots < 1:
            return None
        row = self.generations.claim(
            worker_id=worker_id,
            available_slots=remaining_slots,
            backend_version=backend_version,
            now=now,
            expires_at=expires_at,
        )
        return _generation_lease_payload(row) if row is not None else None

    def active_worker_leases(self, worker_id: str) -> list[dict[str, Any]]:
        now = datetime.now(UTC).isoformat()
        longform = self.longform.active_leases(worker_id, now)
        rows = self.generations.active_leases(worker_id, now)
        return longform + [_generation_lease_payload(row) for row in rows]

    def reference_audio(
        self, worker_id: str, generation_id: str, lease_id: str
    ) -> bytes:
        return self._profile_asset(
            worker_id,
            generation_id,
            lease_id,
            kind="reference_audio",
            missing="voice generation reference audio is missing",
        )

    def speaker_feature(
        self, worker_id: str, generation_id: str, lease_id: str
    ) -> bytes:
        return self._profile_asset(
            worker_id,
            generation_id,
            lease_id,
            kind="voice_feature",
            missing="voice generation speaker feature is missing",
        )

    def _profile_asset(
        self,
        worker_id: str,
        generation_id: str,
        lease_id: str,
        *,
        kind: str,
        missing: str,
    ) -> bytes:
        try:
            lease = self.longform.lease(worker_id, lease_id)
            if datetime.fromisoformat(str(lease["expires_at"])) <= datetime.now(UTC):
                raise ValueError("voice generation lease has expired")
            snapshot = lease["input"]["snapshot"]
            leased_generation_id = str(lease["generation_id"])
        except FileNotFoundError:
            row = self.generations.lease(worker_id, lease_id)
            snapshot = json.loads(str(row["snapshot_json"]))
            leased_generation_id = str(row["generation_id"])
        if leased_generation_id != generation_id:
            raise ValueError("voice generation lease does not match generation")
        if snapshot.get("backend") != COSYVOICE3_OFFLINE_BACKEND:
            raise ValueError("voice generation does not use CosyVoice")
        profile = snapshot.get("voice_profile")
        if not isinstance(profile, dict):
            raise ValueError("voice generation profile snapshot is invalid")
        profile_id = str(profile.get("profile_id") or "")
        with self.generations.connect() as connection:
            if self.profiles.asset_integrity.error(connection, profile_id) is not None:
                raise ValueError("voice generation profile assets changed")
            asset = connection.execute(
                """
                SELECT relative_path FROM voice_profile_assets
                WHERE profile_id = ? AND kind = ?
                """,
                (profile_id, kind),
            ).fetchone()
        if asset is None:
            raise ValueError(missing)
        return (
            self.profiles.profiles_dir / profile_id / str(asset["relative_path"])
        ).read_bytes()

    def heartbeat(self, worker_id: str, lease_ids: list[str]) -> list[dict[str, str]]:
        now_dt = datetime.now(UTC)
        expires_at = (now_dt + timedelta(seconds=VOICE_GENERATION_LEASE_SECONDS)).isoformat()
        renewed, remaining = self.longform.renew(
            worker_id, lease_ids, now=now_dt.isoformat(), expires_at=expires_at
        )
        return renewed + self.generations.renew_leases(
            worker_id,
            remaining,
            now=now_dt.isoformat(),
            expires_at=expires_at,
        )

    def complete_generation(self, worker_id: str, lease_id: str, result: dict[str, Any]) -> dict[str, Any]:
        data = _validated_worker_wav(result)
        now = datetime.now(UTC).isoformat()
        try:
            segment_lease = self.longform.lease(worker_id, lease_id)
        except FileNotFoundError:
            segment_lease = None
        if segment_lease is not None:
            snapshot = segment_lease["input"]["snapshot"]
            if result.get("backend") != snapshot["backend"]:
                raise ValueError("Worker backend does not match generation snapshot")
            if result.get("backend_version") != snapshot["backend_version"]:
                raise ValueError("Worker backend version does not match generation snapshot")
            owner_id, generation_id, finalize = self.longform.complete(worker_id, lease_id, data)
            if finalize:
                try:
                    merged, ranges = self.longform.merge_verified(generation_id)
                    self.longform.finalize(
                        generation_id, self.assets.master_path(generation_id), merged, ranges
                    )
                except Exception as error:
                    self.longform.record_finalize_failure(generation_id, str(error))
                    raise
            return self.get_generation(owner_id, generation_id)
        operation_id = uuid4().hex
        row = self.generations.lease(worker_id, lease_id)
        snapshot = json.loads(str(row["snapshot_json"]))
        if result.get("backend") != snapshot["backend"]:
            raise ValueError("Worker backend does not match generation snapshot")
        if result.get("backend_version") != snapshot["backend_version"]:
            raise ValueError("Worker backend version does not match generation snapshot")
        generation_id = str(row["generation_id"])
        owner_id = str(row["owner_id"])
        final = self.assets.master_path(generation_id)
        temporary = self.assets.operation_root / f"{operation_id}.wav"
        operation_payload = {
            "sha256": sha256(data).hexdigest(),
            "sample_rate": NATIVE_SAMPLE_RATE,
            "channels": 1,
            "sample_width": 2,
            "completed_at": now,
        }
        self.generations.stage_master_operation(
            operation_id=operation_id,
            worker_id=worker_id,
            lease_id=lease_id,
            temporary_path=str(temporary.relative_to(self.workspace)),
            final_path=str(final.relative_to(self.workspace)),
            payload=operation_payload,
            created_at=now,
        )
        try:
            temporary = self.assets.write_master(operation_id, data)
        except Exception:
            self.generations.discard_operation(operation_id)
            raise
        published = False
        try:
            with self.generations.transaction() as connection:
                self.generations.require_master_completable(
                    connection,
                    worker_id=worker_id,
                    lease_id=lease_id,
                    generation_id=generation_id,
                )
                self.assets.publish(temporary, final)
                published = True
                self.generations.complete_master(
                    connection,
                    worker_id=worker_id,
                    lease_id=lease_id,
                    generation_id=generation_id,
                    operation_id=operation_id,
                    master_path=str(final.relative_to(self.workspace)),
                    payload=operation_payload,
                    updated_at=now,
                )
        except Exception:
            temporary.unlink(missing_ok=True)
            if not published:
                self.generations.discard_operation(operation_id)
            raise
        return self.get_generation(owner_id, generation_id)

    def fail_generation(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        *,
        retryable: bool,
    ) -> dict[str, Any]:
        message = _required_text(message, "message")
        now = datetime.now(UTC).isoformat()
        try:
            owner_id, generation_id = self.longform.fail(
                worker_id, lease_id, message, retryable
            )
            return self.get_generation(owner_id, generation_id)
        except FileNotFoundError:
            pass
        owner_id, generation_id = self.generations.fail(
            worker_id,
            lease_id,
            message,
            retryable=retryable,
            updated_at=now,
        )
        return self.get_generation(owner_id, generation_id)

    def preview_generation(
        self,
        *,
        owner_id: str,
        text: str,
        spoken_text: str | None = None,
        language_mode: str = DEFAULT_LANGUAGE_MODE,
    ) -> dict[str, Any]:
        prepared = self.spoken_text.prepare(
            owner_id,
            text,
            language_mode,
            spoken_text=spoken_text,
        )
        return {
            **prepared,
            "warning": (
                None if prepared["language_verified"] else "该朗读语言未经验证，不提供规范化、准确度或音色质量承诺。"
            ),
        }

    def pronunciation_dictionary(self, owner_id: str) -> dict[str, Any]:
        return self.spoken_text.dictionary(owner_id)

    def replace_pronunciation_dictionary(
        self, owner_id: str, entries: object
    ) -> dict[str, Any]:
        return self.spoken_text.replace_dictionary(owner_id, entries)

    def get_generation(self, owner_id: str, generation_id: str) -> dict[str, Any]:
        generation = self.generations.get(owner_id, generation_id)
        generation["segments"] = self.longform.payload(generation_id)
        generation["revisions"] = self.longform.revisions(generation_id)
        return generation

    def create_segment_candidate(
        self, owner_id: str, generation_id: str, segment_index: int, seed: int
    ) -> dict[str, Any]:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("seed must be an integer")
        generation = self.get_generation(owner_id, generation_id)
        if generation["status"] != "completed":
            raise ValueError("voice generation is not completed")
        return self.longform.create_candidate(generation_id, segment_index, seed)

    def preview_segment(
        self, owner_id: str, generation_id: str, segment_index: int, candidate_id: str | None = None
    ) -> bytes:
        self.generations.get(owner_id, generation_id)
        return self.longform.preview(generation_id, segment_index, candidate_id)

    def reject_segment_candidate(
        self, owner_id: str, generation_id: str, segment_index: int, candidate_id: str
    ) -> dict[str, Any]:
        self.generations.get(owner_id, generation_id)
        self.longform.reject_candidate(generation_id, segment_index, candidate_id)
        return self.get_generation(owner_id, generation_id)

    def accept_segment_candidate(
        self, owner_id: str, generation_id: str, segment_index: int,
        candidate_id: str, operator_id: str,
    ) -> dict[str, Any]:
        operator_id = _required_text(operator_id, "operator_id")
        self.generations.get(owner_id, generation_id)
        self.longform.accept_candidate(generation_id, segment_index, candidate_id, operator_id)
        return self.get_generation(owner_id, generation_id)

    def list_generations(self, owner_id: str) -> list[dict[str, Any]]:
        return self.generations.list(owner_id)

    def summary_narrations(self, owner_id: str, media_id: str) -> list[dict[str, Any]]:
        return [
            generation
            for generation in self.list_generations(owner_id)
            if generation.get("snapshot", {}).get("source", {}).get("kind")
            == "media_summary"
            and generation["snapshot"]["source"].get("media_id") == media_id
        ]

    def retry_generation(self, owner_id: str, generation_id: str) -> dict[str, Any]:
        self.generations.retry(
            _required_text(owner_id, "owner_id"),
            _required_text(generation_id, "generation_id"),
            datetime.now(UTC).isoformat(),
        )
        return self.get_generation(owner_id, generation_id)

    def create_export(
        self,
        *,
        owner_id: str,
        generation_id: str,
        format: str,
        sample_rate: int | None = None,
    ) -> dict[str, Any]:
        generation = self.get_generation(owner_id, generation_id)
        if generation["status"] != "completed" or generation["master"] is None:
            raise ValueError("voice generation is not completed")
        operation_id = uuid4().hex
        export_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        plan = self.assets.build_export_plan(
            generation_id,
            format,
            sample_rate,
            operation_id=operation_id,
            export_id=export_id,
            created_at=created_at,
        )
        operation_payload = plan.payload()
        self.generations.stage_export_operation(
            operation_id=operation_id,
            generation_id=generation_id,
            owner_id=owner_id,
            temporary_path=str(plan.temporary_path),
            final_path=str(plan.final_path),
            payload=operation_payload,
            created_at=created_at,
        )
        try:
            export = self.assets.write_export(
                self.longform.read_master(
                    generation_id, str(generation["master"]["path"])
                ),
                plan,
            )
        except Exception:
            self.generations.discard_operation(operation_id)
            raise
        self.generations.update_operation_payload(operation_id, export)
        temporary = self.workspace / plan.temporary_path
        final = self.workspace / plan.final_path
        try:
            with self.generations.transaction() as connection:
                self.generations.require_exportable(
                    connection, owner_id, generation_id
                )
                self.assets.publish(temporary, final)
                self.generations.complete_export(
                    connection,
                    owner_id=owner_id,
                    generation_id=generation_id,
                    operation_id=operation_id,
                    export=export,
                    created_at=created_at,
                )
        except Exception:
            temporary.unlink(missing_ok=True)
            final.unlink(missing_ok=True)
            self.generations.discard_operation(operation_id)
            raise
        return next(
            item
            for item in self.get_generation(owner_id, generation_id)["exports"]
            if item["export_id"] == export["export_id"]
        )

    def asset(self, owner_id: str, generation_id: str, asset_id: str) -> tuple[str, bytes]:
        generation = self.get_generation(owner_id, generation_id)
        if generation["status"] != "completed" or generation["master"] is None:
            raise FileNotFoundError("voice generation asset not found")
        if asset_id == "master":
            return "audio/wav", self.longform.read_master(
                generation_id, str(generation["master"]["path"])
            )
        export = next(
            (item for item in generation["exports"] if item["export_id"] == asset_id),
            None,
        )
        if export is None:
            raise FileNotFoundError("voice generation asset not found")
        content_type = {
            "wav": "audio/wav",
            "flac": "audio/flac",
            "mp3": "audio/mpeg",
        }[str(export["format"])]
        return content_type, self.assets.read(str(export["path"]))

    def delete_generation(self, owner_id: str, generation_id: str) -> dict[str, Any]:
        self.get_generation(owner_id, generation_id)
        deleted_at = datetime.now(UTC).isoformat()
        operation_id = uuid4().hex
        source = self.assets.root / generation_id
        staged_target = self.assets.root / f".delete-{generation_id}-{operation_id}"
        self.generations.stage_delete_operation(
            operation_id=operation_id,
            generation_id=generation_id,
            owner_id=owner_id,
            temporary_path=str(staged_target.relative_to(self.workspace)),
            final_path=str(source.relative_to(self.workspace)),
            deleted_at=deleted_at,
        )
        try:
            staged = self.assets.stage_delete(generation_id, staged_target)
        except Exception:
            self.generations.discard_operation(operation_id)
            raise
        actual_cleanup_path = (
            str(staged.relative_to(self.workspace)) if staged is not None else ""
        )
        try:
            self.generations.delete(
                owner_id,
                generation_id,
                deleted_at,
                actual_cleanup_path,
                operation_id,
            )
        except Exception:
            if staged is not None:
                self.assets.restore_delete(generation_id, staged)
            self.generations.discard_operation(operation_id)
            raise
        cleanup_pending = False
        try:
            if staged is not None:
                self.assets.finish_delete(staged)
            self.longform.cleanup_generation(generation_id)
        except OSError as exc:
            self.generations.record_deletion_cleanup_error(generation_id, str(exc))
            cleanup_pending = True
        else:
            self.generations.complete_deletion_cleanup(generation_id)
        return {
            "generation_id": generation_id,
            "deleted_at": deleted_at,
            "cleanup_pending": cleanup_pending,
        }

    def reconcile_asset_operations(self) -> int:
        completed = 0
        for operation in self.generations.pending_operations():
            kind = str(operation["kind"])
            try:
                if kind == "delete":
                    self._reconcile_delete_operation(operation)
                elif kind == "master":
                    self._reconcile_master_operation(operation)
                elif kind == "export":
                    self._reconcile_export_operation(operation)
                else:
                    self.generations.discard_operation(
                        str(operation["operation_id"])
                    )
                completed += 1
            except (OSError, sqlite3.Error, ValueError):
                continue
        return completed

    def _reconcile_master_operation(self, operation: dict[str, Any]) -> None:
        operation_id = str(operation["operation_id"])
        generation_id = str(operation["generation_id"])
        temporary = self.workspace / str(operation["temporary_path"])
        final = self.workspace / str(operation["final_path"])
        payload = operation["payload"]
        expected_sha256 = str(payload.get("sha256") or "")
        with self.generations.transaction() as connection:
            row = self.generations.generation_row(connection, generation_id)
            current_operation = (
                row is not None
                and str(row["status"]) == "processing"
                and str(row["worker_id"] or "") == str(operation["worker_id"])
                and str(row["lease_id"] or "") == str(operation["lease_id"])
                and not self.generations.has_delete_operation(
                    connection, generation_id
                )
            )
            if current_operation:
                candidate = final if final.exists() else temporary
                if not candidate.exists() or _sha256_path(candidate) != expected_sha256:
                    temporary.unlink(missing_ok=True)
                    self.generations.remove_operation(connection, operation_id)
                    return
                if not final.exists():
                    self.assets.publish(temporary, final)
                self.generations.complete_reconciled_master(
                    connection,
                    generation_id=generation_id,
                    master_path=str(operation["final_path"]),
                    payload=payload,
                )
            elif not (
                row is not None
                and str(row["status"]) == "completed"
                and str(row["master_path"]) == str(operation["final_path"])
                and str(row["master_sha256"]) == expected_sha256
            ):
                if (
                    final.exists()
                    and _sha256_path(final) == expected_sha256
                    and (row is None or str(row["status"]) != "completed")
                ):
                    final.unlink()
            temporary.unlink(missing_ok=True)
            self.generations.remove_operation(connection, operation_id)

    def _reconcile_export_operation(self, operation: dict[str, Any]) -> None:
        operation_id = str(operation["operation_id"])
        generation_id = str(operation["generation_id"])
        temporary = self.workspace / str(operation["temporary_path"])
        source = temporary.with_suffix(".source.wav")
        final = self.workspace / str(operation["final_path"])
        payload = operation["payload"]
        with self.generations.transaction() as connection:
            row = self.generations.generation_row(connection, generation_id)
            can_publish = (
                row is not None
                and str(row["owner_id"]) == str(operation["owner_id"])
                and str(row["status"]) == "completed"
                and not self.generations.has_delete_operation(
                    connection, generation_id
                )
            )
            candidate = final if final.exists() else temporary
            expected_sha256 = str(payload.get("sha256") or "")
            rendered = payload.get("rendered") is True
            valid_candidate = False
            actual_sha256 = ""
            if (
                can_publish
                and rendered
                and len(expected_sha256) == 64
                and candidate.exists()
            ):
                actual_sha256 = _sha256_path(candidate)
                try:
                    _validate_export_file(
                        candidate,
                        str(payload.get("format") or ""),
                        int(payload.get("sample_rate") or 0),
                    )
                except (OSError, ValueError, wave.Error):
                    pass
                else:
                    valid_candidate = actual_sha256 == expected_sha256
            if valid_candidate:
                if not final.exists():
                    self.assets.publish(temporary, final)
                self.generations.add_reconciled_export(
                    connection,
                    generation_id=generation_id,
                    payload=payload,
                    sha256_digest=actual_sha256,
                )
            else:
                final.unlink(missing_ok=True)
            temporary.unlink(missing_ok=True)
            source.unlink(missing_ok=True)
            self.generations.remove_operation(connection, operation_id)

    def _reconcile_delete_operation(self, operation: dict[str, Any]) -> None:
        operation_id = str(operation["operation_id"])
        generation_id = str(operation["generation_id"])
        owner_id = str(operation["owner_id"])
        source = self.workspace / str(operation["final_path"])
        staged = self.workspace / str(operation["temporary_path"])
        deleted_at = str(operation["payload"]["deleted_at"])
        if self.generations.exists(owner_id, generation_id):
            if source.exists() and not staged.exists():
                self.assets.stage_delete(generation_id, staged)
            self.generations.delete(
                owner_id,
                generation_id,
                deleted_at,
                (
                    str(staged.relative_to(self.workspace))
                    if staged.exists()
                    else ""
                ),
                operation_id,
            )
        else:
            self.generations.discard_operation(operation_id)
        if staged.exists():
            self.assets.finish_delete(staged)
        self.longform.cleanup_generation(generation_id)
        self.generations.complete_deletion_cleanup(generation_id)

    def reconcile_deletions(self) -> int:
        completed = 0
        for deletion in self.generations.pending_deletions():
            generation_id = str(deletion["generation_id"])
            staged = self.workspace / str(deletion["cleanup_path"])
            try:
                if staged.exists():
                    self.assets.finish_delete(staged)
                self.longform.cleanup_generation(generation_id)
            except OSError as exc:
                self.generations.record_deletion_cleanup_error(
                    generation_id, str(exc)
                )
                continue
            self.generations.complete_deletion_cleanup(generation_id)
            completed += 1
        return completed

    def deletion_events(self, owner_id: str) -> list[dict[str, str]]:
        return self.generations.deletion_events(owner_id)

def _generation_source(source: dict[str, Any]) -> dict[str, Any]:
    if set(source) != {"kind", "media_id", "summary_id", "summary_version"}:
        raise ValueError("generation source fields are invalid")
    if source.get("kind") != "media_summary":
        raise ValueError("generation source kind must be media_summary")
    version = source.get("summary_version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("summary_version must be a positive integer")
    return {
        "kind": "media_summary",
        "media_id": _required_text(source.get("media_id"), "media_id"),
        "summary_id": _required_text(source.get("summary_id"), "summary_id"),
        "summary_version": version,
    }


def _ensure_generation_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS voice_generations(
            generation_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            profile_audit_identity TEXT NOT NULL,
            status TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            master_path TEXT NOT NULL,
            master_sha256 TEXT NOT NULL,
            sample_rate INTEGER NOT NULL,
            channels INTEGER NOT NULL,
            sample_width INTEGER NOT NULL,
            worker_id TEXT,
            lease_id TEXT,
            leased_at TEXT,
            lease_expires_at TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            error_code TEXT,
            error_message TEXT,
            request_id TEXT,
            correlation_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS voice_generation_exports(
            export_id TEXT PRIMARY KEY,
            generation_id TEXT NOT NULL REFERENCES voice_generations(generation_id) ON DELETE CASCADE,
            format TEXT NOT NULL,
            sample_rate INTEGER NOT NULL,
            path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS voice_generation_deletions(
            generation_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            deleted_at TEXT NOT NULL,
            cleanup_path TEXT NOT NULL DEFAULT '',
            cleanup_pending INTEGER NOT NULL DEFAULT 0,
            cleanup_error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS voice_generation_asset_operations(
            operation_id TEXT PRIMARY KEY,
            generation_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            worker_id TEXT NOT NULL DEFAULT '',
            lease_id TEXT NOT NULL DEFAULT '',
            temporary_path TEXT NOT NULL DEFAULT '',
            final_path TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(voice_generations)").fetchall()}
    additions = {
        "worker_id": "TEXT",
        "lease_id": "TEXT",
        "leased_at": "TEXT",
        "lease_expires_at": "TEXT",
        "attempts": "INTEGER NOT NULL DEFAULT 0",
        "error_code": "TEXT",
        "error_message": "TEXT",
        "updated_at": "TEXT",
        "request_id": "TEXT",
        "correlation_id": "TEXT",
    }
    for name, definition in additions.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE voice_generations ADD COLUMN {name} {definition}")
    deletion_columns = {
        str(row["name"])
        for row in connection.execute(
            "PRAGMA table_info(voice_generation_deletions)"
        ).fetchall()
    }
    deletion_additions = {
        "cleanup_path": "TEXT NOT NULL DEFAULT ''",
        "cleanup_pending": "INTEGER NOT NULL DEFAULT 0",
        "cleanup_error": "TEXT NOT NULL DEFAULT ''",
    }
    for name, definition in deletion_additions.items():
        if name not in deletion_columns:
            connection.execute(
                f"ALTER TABLE voice_generation_deletions ADD COLUMN {name} {definition}"
            )
    connection.execute("UPDATE voice_generations SET updated_at = created_at WHERE updated_at IS NULL")
    connection.execute("CREATE INDEX IF NOT EXISTS voice_generations_queue " "ON voice_generations(status, created_at)")
    ensure_request_correlation_schema(connection)


def _sha256_path(path: Path) -> str:
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def fake_voice_generation_result(lease: dict[str, Any]) -> dict[str, Any]:
    lease_input = lease.get("input")
    snapshot = lease_input.get("snapshot") if isinstance(lease_input, dict) else None
    if not isinstance(snapshot, dict):
        raise ValueError("voice generation lease snapshot is missing")
    text = str(snapshot.get("spoken_text") or "")
    if not text:
        raise ValueError("voice generation spoken text cannot be encoded")
    data = _fake_wav_bytes(text, snapshot)
    return {
        "audio_base64": base64.b64encode(data).decode("ascii"),
        "sha256": sha256(data).hexdigest(),
        "sample_rate": NATIVE_SAMPLE_RATE,
        "channels": 1,
        "sample_width": 2,
        "backend": str(snapshot.get("backend") or ""),
        "backend_version": str(snapshot.get("backend_version") or ""),
    }


def _fake_wav_bytes(text: str, snapshot: dict[str, Any]) -> bytes:
    speed = float(snapshot["speed"]["multiplier"])
    frames = max(2_400, min(240_000, int(len(text) * 1_200 / speed)))
    seed = int(snapshot["seed"])
    frequency = 180 + seed % 220
    amplitude = 8_000
    buffer = BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(NATIVE_SAMPLE_RATE)
        samples = bytearray()
        for index in range(frames):
            phase = (index * frequency) % NATIVE_SAMPLE_RATE
            value = amplitude if phase < NATIVE_SAMPLE_RATE // 2 else -amplitude
            samples.extend(struct.pack("<h", value))
        output.writeframes(bytes(samples))
    return buffer.getvalue()


def _validated_worker_wav(result: dict[str, Any]) -> bytes:
    if not isinstance(result, dict):
        raise ValueError("Worker result must be an object")
    encoded = result.get("audio_base64")
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("Worker result audio_base64 is required")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Worker WAV is not valid base64") from exc
    if not data or len(data) > MAX_FAKE_WAV_BYTES:
        raise ValueError("Worker WAV is empty or exceeds the size limit")
    if sha256(data).hexdigest() != str(result.get("sha256") or ""):
        raise ValueError("Worker WAV checksum does not match")
    if (
        result.get("sample_rate") != NATIVE_SAMPLE_RATE
        or result.get("channels") != 1
        or result.get("sample_width") != 2
    ):
        raise ValueError("Worker WAV metadata must be native 24 kHz mono PCM16")
    try:
        with wave.open(BytesIO(data), "rb") as audio:
            if (
                audio.getframerate() != NATIVE_SAMPLE_RATE
                or audio.getnchannels() != 1
                or audio.getsampwidth() != 2
                or audio.getcomptype() != "NONE"
                or audio.getnframes() < 1
            ):
                raise ValueError("Worker WAV must be native 24 kHz mono PCM16")
            expected_bytes = (
                audio.getnframes() * audio.getnchannels() * audio.getsampwidth()
            )
            frames = audio.readframes(audio.getnframes())
            if len(frames) != expected_bytes:
                raise ValueError("Worker WAV is truncated or invalid")
    except (EOFError, wave.Error) as exc:
        raise ValueError("Worker WAV is invalid") from exc
    return data


def _derive_wav(source: Path, target: Path, sample_rate: int) -> None:
    with wave.open(str(source), "rb") as input_file:
        frames = input_file.readframes(input_file.getnframes())
        source_rate = input_file.getframerate()
    if sample_rate != source_rate:
        samples = struct.unpack(f"<{len(frames) // 2}h", frames)
        output_count = max(1, round(len(samples) * sample_rate / source_rate))
        converted = []
        for index in range(output_count):
            position = index * source_rate / sample_rate
            left = min(int(position), len(samples) - 1)
            right = min(left + 1, len(samples) - 1)
            fraction = position - left
            converted.append(
                round(samples[left] * (1 - fraction) + samples[right] * fraction)
            )
        frames = struct.pack(f"<{len(converted)}h", *converted)
    with wave.open(str(target), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(frames)


def _validate_export_file(path: Path, format: str, sample_rate: int) -> None:
    if path.stat().st_size < 1:
        raise ValueError("voice export is empty")
    if format == "wav":
        with wave.open(str(path), "rb") as audio:
            if (
                audio.getframerate() != sample_rate
                or audio.getnchannels() != 1
                or audio.getsampwidth() != 2
                or audio.getcomptype() != "NONE"
                or audio.getnframes() < 1
            ):
                raise ValueError("voice WAV export is invalid")
            expected_bytes = audio.getnframes() * 2
            if len(audio.readframes(audio.getnframes())) != expected_bytes:
                raise ValueError("voice WAV export is truncated")
        return
    header = path.read_bytes()[:4]
    if format == "flac" and header != b"fLaC":
        raise ValueError("voice FLAC export is invalid")
    if format == "mp3" and not (
        header.startswith(b"ID3")
        or (len(header) >= 2 and header[0] == 0xFF and header[1] & 0xE0 == 0xE0)
    ):
        raise ValueError("voice MP3 export is invalid")
    if format not in {"flac", "mp3"}:
        raise ValueError("voice export format is invalid")


def _ffmpeg_export(
    source: Path, target: Path, format: str, sample_rate: int | None
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError(f"ffmpeg is required for {format} export")
    command = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(source)]
    if sample_rate is not None:
        command.extend(["-ar", str(sample_rate)])
    command.append(str(target))
    subprocess.run(command, check=True)


def _generation_payload(
    row: sqlite3.Row, exports: list[sqlite3.Row]
) -> dict[str, Any]:
    return {
        "generation_id": str(row["generation_id"]),
        "status": str(row["status"]),
        "created_at": str(row["created_at"]),
        "snapshot": json.loads(str(row["snapshot_json"])),
        "master": {
            "format": "wav",
            "path": str(row["master_path"]),
            "sha256": str(row["master_sha256"]),
            "sample_rate": int(row["sample_rate"]),
            "channels": int(row["channels"]),
            "sample_width": int(row["sample_width"]),
            "native": True,
        } if str(row["status"]) == "completed" and str(row["master_path"]) else None,
        "error": (
            {
                "code": str(row["error_code"]),
                "message": str(row["error_message"]),
            }
            if row["error_code"]
            else None
        ),
        "exports": [
            {
                "export_id": str(item["export_id"]),
                "format": str(item["format"]),
                "sample_rate": int(item["sample_rate"]),
                "path": str(item["path"]),
                "sha256": str(item["sha256"]),
                "created_at": str(item["created_at"]),
                "native": False,
            }
            for item in exports
        ],
    }


def _generation_lease_payload(
    row: sqlite3.Row,
    *,
    lease_id: str | None = None,
    worker_id: str | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    return {
        "lease_id": lease_id or str(row["lease_id"]),
        "generation_id": str(row["generation_id"]),
        "worker_id": worker_id or str(row["worker_id"]),
        "expires_at": expires_at or str(row["lease_expires_at"]),
        "kind": OFFLINE_TTS_CAPABILITY,
        "input": {"snapshot": json.loads(str(row["snapshot_json"]))},
    }
