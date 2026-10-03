from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import struct
from threading import Condition, Lock
from time import monotonic
from typing import Any
from uuid import uuid4

from .cosyvoice3_realtime import (
    COSYVOICE3_REALTIME_REVISION,
    cosyvoice3_realtime_contract_supported,
)
from .spoken_text import SpokenTextStore
from .text_validation import required_text as _required_text
from .voice_profiles import VoiceProfileStore
from .voice_studio import GENERATION_PURPOSE
from .voice_studio_catalog import SPEEDS, STYLES, STYLE_PRESET_VERSION
from .request_context import (
    current_correlation_id,
    current_request_id,
    ensure_request_correlation_schema,
    record_resource_correlation,
)
from .sqlite_connection import connect_sqlite
from .worker_failures import GENERIC_WORKER_FAILURE_MESSAGE


REALTIME_TTS_CAPABILITY = "realtime_tts"
REALTIME_TTS_SAMPLE_RATE = 24_000
REALTIME_TTS_CHANNELS = 1
REALTIME_TTS_SAMPLE_WIDTH = 2
REALTIME_TTS_RETRY_AFTER_SECONDS = 3
REALTIME_TTS_FIRST_CHUNK_TIMEOUT_SECONDS = 10.0
REALTIME_TTS_MAX_BUFFERED_BYTES = 1024 * 1024
FAKE_REALTIME_TTS_REVISION = "fake-realtime-tts-v1"


class RealtimeTTSBusyError(RuntimeError):
    pass


class RealtimeTTSConflictError(RuntimeError):
    pass


class RealtimeTTSInferenceError(RuntimeError):
    pass


class _StreamBuffer:
    def __init__(self, max_buffered_bytes: int) -> None:
        self._condition = Condition()
        self._chunks: deque[bytes] = deque()
        self._buffered_bytes = 0
        self._max_buffered_bytes = max_buffered_bytes
        self._terminal: str | None = None
        self._error: str | None = None

    def push(self, chunk: bytes) -> None:
        with self._condition:
            if self._terminal is not None:
                raise RealtimeTTSConflictError("realtime TTS stream is terminal")
            if self._buffered_bytes + len(chunk) > self._max_buffered_bytes:
                raise RealtimeTTSInferenceError(
                    "Hub realtime TTS buffer limit exceeded"
                )
            self._chunks.append(chunk)
            self._buffered_bytes += len(chunk)
            self._condition.notify_all()

    def finish(self, status: str, error: str | None = None) -> None:
        with self._condition:
            if self._terminal is not None:
                return
            if status in {"failed", "canceled"}:
                self._chunks.clear()
                self._buffered_bytes = 0
            self._terminal = status
            self._error = error
            self._condition.notify_all()

    def read(self, timeout: float) -> bytes | None:
        with self._condition:
            deadline = monotonic() + timeout
            while not self._chunks and self._terminal is None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        "realtime TTS Worker did not produce audio in time"
                    )
                self._condition.wait(remaining)
            if self._chunks:
                chunk = self._chunks.popleft()
                self._buffered_bytes -= len(chunk)
                return chunk
            if self._terminal == "completed":
                return None
            if self._terminal in {"failed", "canceled"}:
                raise RealtimeTTSInferenceError(
                    self._error or f"realtime TTS {self._terminal}"
                )
            raise TimeoutError("realtime TTS Worker did not produce audio in time")

    def clear(self) -> None:
        with self._condition:
            self._chunks.clear()
            self._buffered_bytes = 0

    def buffered_bytes(self) -> int:
        with self._condition:
            return self._buffered_bytes


class RealtimeTTSStore:
    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.database_path = self.workspace / "media.sqlite3"
        self.profiles = VoiceProfileStore(self.workspace)
        self.spoken_text = SpokenTextStore(self.workspace)
        self._buffers: dict[str, _StreamBuffer] = {}
        self._buffers_lock = Lock()
        self._ensure_schema()
        self._recover_interrupted_generations()

    def create(
        self,
        *,
        owner_id: str,
        worker_id: str | None,
        profile_id: str,
        text: str,
        language_mode: str,
        dictionary_revision: str | None,
        style: str,
        style_instruction: str | None,
        speed: str,
        seed: int,
        allow_unverified_language: bool,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        owner_id = _required_text(owner_id, "owner_id")
        profile_id = _required_text(profile_id, "profile_id")
        requested_worker_id = (
            _required_text(worker_id, "worker_id") if worker_id is not None else None
        )
        prepared = self.spoken_text.prepare_external(
            owner_id,
            text,
            language_mode,
            dictionary_revision=dictionary_revision,
            allow_unverified_language=allow_unverified_language,
        )
        if style not in STYLES:
            raise ValueError(
                "style must be neutral, storytelling, calm, energetic, or custom"
            )
        if style == "custom":
            final_style_instruction = _required_text(
                style_instruction, "style_instruction", preserve=True
            )
        else:
            if style_instruction is not None:
                raise ValueError("style_instruction is only valid for custom style")
            final_style_instruction = STYLES[style][1]
        if speed not in SPEEDS:
            raise ValueError("speed must be slow, normal, or fast")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("seed must be an integer")
        profile = self.profiles.get_profile(owner_id, profile_id)
        profile_snapshot_sha256 = sha256(
            json.dumps(profile, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        generation_id = uuid4().hex
        lease_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        stream = _StreamBuffer(REALTIME_TTS_MAX_BUFFERED_BYTES)
        with self._buffers_lock:
            self._buffers[generation_id] = stream

        def record_authorized(
            connection: sqlite3.Connection, usage: dict[str, Any]
        ) -> None:
            worker = self._reserve_worker(connection, requested_worker_id, created_at)
            revisions = json.loads(str(worker["model_revisions_json"] or "{}"))
            backend_version = str(revisions[REALTIME_TTS_CAPABILITY])
            backend = (
                "cosyvoice3-realtime"
                if backend_version == COSYVOICE3_REALTIME_REVISION
                else "fake-realtime-tts"
            )
            snapshot = {
                **prepared,
                "voice_profile": {
                    "profile_id": str(profile["profile_id"]),
                    "audit_identity": str(profile["profile_audit_identity"]),
                    "display_name": str(profile["display_name"]),
                    "voice_owner": str(profile["voice_owner"]),
                    "snapshot_sha256": profile_snapshot_sha256,
                    "usage_id": str(usage["usage_id"]),
                },
                "backend": backend,
                "backend_version": backend_version,
                "style": {
                    "preset": style,
                    "instruction": final_style_instruction,
                    "preset_version": STYLE_PRESET_VERSION,
                },
                "speed": {"preset": speed, "multiplier": SPEEDS[speed][1]},
                "seed": seed,
            }
            if request_id:
                snapshot["request_id"] = _required_text(request_id, "request_id")
            connection.execute(
                """
                INSERT INTO realtime_tts_generations(
                    generation_id, owner_id, worker_id, lease_id,
                    profile_audit_identity, status, snapshot_json,
                    bytes_streamed, request_id, correlation_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'reserved', ?, 0, ?, ?, ?, ?)
                """,
                (
                    generation_id,
                    owner_id,
                    worker["worker_id"],
                    lease_id,
                    profile["profile_audit_identity"],
                    json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                    request_id or current_request_id(),
                    current_correlation_id(),
                    created_at,
                    created_at,
                ),
            )
            record_resource_correlation(
                connection,
                "realtime_tts",
                generation_id,
                created_at,
                request_id=request_id or current_request_id(),
            )

        try:
            self.profiles.authorize_usage(
                owner_id,
                profile_id,
                GENERATION_PURPOSE,
                record_authorized=record_authorized,
            )
        except Exception:
            self.cleanup_buffer(generation_id)
            raise
        return self.get(owner_id, generation_id)

    def _reserve_worker(
        self,
        connection: sqlite3.Connection,
        requested_worker_id: str | None,
        now: str,
    ) -> sqlite3.Row:
        query = """
            SELECT worker_id, capabilities_json, model_revisions_json,
                   slot_capacity_json, heartbeat_expires_at,
                   registered_at
            FROM media_workers
            WHERE heartbeat_expires_at > ?
        """
        parameters: list[object] = [now]
        if requested_worker_id is not None:
            query += " AND worker_id = ?"
            parameters.append(requested_worker_id)
        query += " ORDER BY registered_at, worker_id"
        allowed_revisions = {FAKE_REALTIME_TTS_REVISION}
        if cosyvoice3_realtime_contract_supported():
            allowed_revisions.add(COSYVOICE3_REALTIME_REVISION)
        for worker in connection.execute(query, parameters).fetchall():
            capabilities = json.loads(str(worker["capabilities_json"] or "[]"))
            revisions = json.loads(str(worker["model_revisions_json"] or "{}"))
            capacity = json.loads(str(worker["slot_capacity_json"] or "{}"))
            if (
                REALTIME_TTS_CAPABILITY not in capabilities
                or revisions.get(REALTIME_TTS_CAPABILITY)
                not in allowed_revisions
                or int(capacity.get(REALTIME_TTS_CAPABILITY, 0)) < 1
            ):
                continue
            active = connection.execute(
                """
                SELECT 1 FROM realtime_tts_generations
                WHERE worker_id = ? AND status IN ('reserved', 'processing')
                LIMIT 1
                """,
                (worker["worker_id"],),
            ).fetchone()
            if active is None:
                return worker
        raise RealtimeTTSBusyError("no realtime TTS Worker slot is available")

    def claim(self, worker_id: str) -> dict[str, Any] | None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM realtime_tts_generations
                WHERE worker_id = ? AND status = 'reserved'
                ORDER BY created_at, generation_id LIMIT 1
                """,
                (worker_id,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """
                UPDATE realtime_tts_generations
                SET status = 'processing', inference_started_at = ?, updated_at = ?
                WHERE generation_id = ? AND status = 'reserved'
                """,
                (now, now, row["generation_id"]),
            )
            claimed = connection.execute(
                "SELECT * FROM realtime_tts_generations WHERE generation_id = ?",
                (row["generation_id"],),
            ).fetchone()
        return _operation_payload(claimed)

    def push_chunk(
        self, worker_id: str, generation_id: str, lease_id: str, data: bytes
    ) -> dict[str, Any]:
        if not data:
            raise ValueError("audio chunk must not be empty")
        if len(data) % 2:
            raise ValueError("PCM16LE chunks must contain whole samples")
        row = self._require_active_lease(worker_id, generation_id, lease_id)
        stream = self._stream(generation_id)
        try:
            stream.push(data)
        except RealtimeTTSInferenceError as exc:
            self.fail(worker_id, generation_id, lease_id, str(exc))
            raise
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                """
                UPDATE realtime_tts_generations
                SET bytes_streamed = bytes_streamed + ?, updated_at = ?
                WHERE generation_id = ? AND worker_id = ? AND lease_id = ?
                  AND status = 'processing'
                """,
                (len(data), now, generation_id, worker_id, lease_id),
            )
            if updated.rowcount != 1:
                stream.finish("canceled", "realtime TTS lease is no longer active")
                raise RealtimeTTSConflictError("realtime TTS lease is no longer active")
        return self.get(str(row["owner_id"]), generation_id)

    def complete(
        self, worker_id: str, generation_id: str, lease_id: str
    ) -> dict[str, Any]:
        row = self._require_active_lease(worker_id, generation_id, lease_id)
        if int(row["bytes_streamed"]) < 1:
            return self.fail(
                worker_id,
                generation_id,
                lease_id,
                "Worker produced no valid realtime audio",
            )
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                """
                UPDATE realtime_tts_generations
                SET status = 'completed', completed_at = ?, updated_at = ?
                WHERE generation_id = ? AND worker_id = ? AND lease_id = ?
                  AND status = 'processing'
                """,
                (now, now, generation_id, worker_id, lease_id),
            )
            if updated.rowcount != 1:
                raise RealtimeTTSConflictError("realtime TTS lease is no longer active")
        self._stream(generation_id).finish("completed")
        return self.get(str(row["owner_id"]), generation_id)

    def reference_audio(
        self, worker_id: str, generation_id: str, lease_id: str
    ) -> bytes:
        row = self._require_active_lease(worker_id, generation_id, lease_id)
        snapshot = json.loads(str(row["snapshot_json"]))
        profile = snapshot.get("voice_profile")
        if not isinstance(profile, dict):
            raise RealtimeTTSConflictError("realtime TTS profile snapshot is invalid")
        profile_id = str(profile.get("profile_id") or "")
        with self._connect() as connection:
            if self.profiles.asset_integrity.error(connection, profile_id) is not None:
                raise RealtimeTTSConflictError("realtime TTS profile assets changed")
            asset = connection.execute(
                """
                SELECT relative_path FROM voice_profile_assets
                WHERE profile_id = ? AND kind = 'reference_audio'
                """,
                (profile_id,),
            ).fetchone()
        if asset is None:
            raise RealtimeTTSConflictError("realtime TTS reference audio is missing")
        return (
            self.profiles.profiles_dir / profile_id / str(asset["relative_path"])
        ).read_bytes()

    def fail(
        self,
        worker_id: str,
        generation_id: str,
        lease_id: str,
        message: str,
    ) -> dict[str, Any]:
        row = self._require_active_lease(worker_id, generation_id, lease_id)
        _required_text(message, "message", preserve=True)
        message = GENERIC_WORKER_FAILURE_MESSAGE
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                """
                UPDATE realtime_tts_generations
                SET status = 'failed', error_message = ?, completed_at = ?,
                    updated_at = ?
                WHERE generation_id = ? AND worker_id = ? AND lease_id = ?
                  AND status IN ('reserved', 'processing')
                """,
                (message, now, now, generation_id, worker_id, lease_id),
            )
            if updated.rowcount != 1:
                raise RealtimeTTSConflictError("realtime TTS lease is no longer active")
        self._stream(generation_id).finish("failed", message)
        return self.get(str(row["owner_id"]), generation_id)

    def cancel(self, generation_id: str, reason: str) -> dict[str, Any] | None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT owner_id, status FROM realtime_tts_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if row is None:
                return None
            if str(row["status"]) in {"reserved", "processing"}:
                connection.execute(
                    """
                    UPDATE realtime_tts_generations
                    SET status = 'canceled', error_message = ?, completed_at = ?,
                        updated_at = ?
                    WHERE generation_id = ? AND status IN ('reserved', 'processing')
                    """,
                    (reason, now, now, generation_id),
                )
        self._stream(generation_id).finish("canceled", reason)
        return self.get(str(row["owner_id"]), generation_id)

    def fail_generation(
        self, generation_id: str, message: str
    ) -> dict[str, Any] | None:
        message = _required_text(message, "message", preserve=True)
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT owner_id, status FROM realtime_tts_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if row is None:
                return None
            if str(row["status"]) in {"reserved", "processing"}:
                connection.execute(
                    """
                    UPDATE realtime_tts_generations
                    SET status = 'failed', error_message = ?, completed_at = ?,
                        updated_at = ?
                    WHERE generation_id = ? AND status IN ('reserved', 'processing')
                    """,
                    (message, now, now, generation_id),
                )
        self._stream(generation_id).finish("failed", message)
        return self.get(str(row["owner_id"]), generation_id)

    def read_chunk(self, generation_id: str, timeout: float) -> bytes | None:
        return self._stream(generation_id).read(timeout)

    def cleanup_buffer(self, generation_id: str) -> None:
        with self._buffers_lock:
            stream = self._buffers.pop(generation_id, None)
        if stream is not None:
            stream.clear()

    def buffered_bytes(self, generation_id: str) -> int:
        with self._buffers_lock:
            stream = self._buffers.get(generation_id)
        return stream.buffered_bytes() if stream is not None else 0

    def get(self, owner_id: str, generation_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM realtime_tts_generations
                WHERE owner_id = ? AND generation_id = ?
                """,
                (owner_id, generation_id),
            ).fetchone()
        if row is None:
            raise FileNotFoundError("realtime TTS generation not found")
        return _generation_payload(row)

    def delete(self, owner_id: str, generation_id: str) -> dict[str, Any]:
        deleted_at = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status FROM realtime_tts_generations
                WHERE owner_id = ? AND generation_id = ?
                """,
                (owner_id, generation_id),
            ).fetchone()
            if row is None:
                raise FileNotFoundError("realtime TTS generation not found")
            if str(row["status"]) in {"reserved", "processing"}:
                raise RealtimeTTSConflictError(
                    "active realtime TTS generation cannot be deleted"
                )
            connection.execute(
                """
                DELETE FROM realtime_tts_generations
                WHERE owner_id = ? AND generation_id = ?
                """,
                (owner_id, generation_id),
            )
        self.cleanup_buffer(generation_id)
        return {"generation_id": generation_id, "deleted_at": deleted_at}

    def _require_active_lease(
        self, worker_id: str, generation_id: str, lease_id: str
    ) -> sqlite3.Row:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM realtime_tts_generations
                WHERE generation_id = ? AND worker_id = ? AND lease_id = ?
                  AND status IN ('reserved', 'processing')
                """,
                (generation_id, worker_id, lease_id),
            ).fetchone()
        if row is None:
            raise RealtimeTTSConflictError("realtime TTS lease is no longer active")
        return row

    def _stream(self, generation_id: str) -> _StreamBuffer:
        with self._buffers_lock:
            stream = self._buffers.get(generation_id)
        if stream is None:
            raise RealtimeTTSConflictError("realtime TTS stream is unavailable")
        return stream

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS realtime_tts_generations(
                    generation_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    lease_id TEXT NOT NULL UNIQUE,
                    profile_audit_identity TEXT NOT NULL,
                    status TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    bytes_streamed INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    request_id TEXT,
                    correlation_id TEXT,
                    inference_started_at TEXT,
                    completed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS realtime_tts_worker_status
                ON realtime_tts_generations(worker_id, status, created_at);
                """
            )
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(realtime_tts_generations)")
            }
            for name in ("request_id", "correlation_id"):
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE realtime_tts_generations ADD COLUMN {name} TEXT"
                    )
            ensure_request_correlation_schema(connection)

    def _recover_interrupted_generations(self) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE realtime_tts_generations
                SET status = 'canceled',
                    error_message = 'Hub restarted before realtime TTS completed',
                    completed_at = ?, updated_at = ?
                WHERE status IN ('reserved', 'processing')
                """,
                (now, now),
            )


def _operation_payload(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        raise RuntimeError("realtime TTS claim disappeared")
    return {
        "generation_id": str(row["generation_id"]),
        "lease_id": str(row["lease_id"]),
        "snapshot": json.loads(str(row["snapshot_json"])),
    }


def _generation_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "generation_id": str(row["generation_id"]),
        "owner_id": str(row["owner_id"]),
        "worker_id": str(row["worker_id"]),
        "status": str(row["status"]),
        "snapshot": json.loads(str(row["snapshot_json"])),
        "bytes_streamed": int(row["bytes_streamed"]),
        "audio_persisted": False,
        "error_message": row["error_message"],
        "inference_started_at": row["inference_started_at"],
        "completed_at": row["completed_at"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def fake_realtime_pcm_chunks(snapshot: dict[str, Any]) -> Iterator[bytes]:
    text = str(snapshot.get("spoken_text") or "")
    if not text:
        raise ValueError("realtime TTS spoken text cannot be encoded")
    speed = float(snapshot["speed"]["multiplier"])
    frames = max(2_400, min(48_000, int(len(text) * 600 / speed)))
    seed = int(snapshot["seed"])
    frequency = 180 + seed % 220
    chunk_frames = 480
    for chunk_start in range(0, frames, chunk_frames):
        samples = bytearray()
        for index in range(chunk_start, min(frames, chunk_start + chunk_frames)):
            phase = (index * frequency) % REALTIME_TTS_SAMPLE_RATE
            value = 8_000 if phase < REALTIME_TTS_SAMPLE_RATE // 2 else -8_000
            samples.extend(struct.pack("<h", value))
        yield bytes(samples)
