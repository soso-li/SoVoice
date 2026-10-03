from __future__ import annotations

from datetime import UTC, datetime
from difflib import SequenceMatcher
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import wave
from typing import Any
from uuid import uuid4

from .sqlite_connection import connect_sqlite
from .work_scheduling import realtime_work_pending


MIN_LONGFORM_CHARS = 300
TARGET_SEGMENT_CHARS = 240
MAX_SEGMENT_CHARS = 480
SAMPLE_RATE = 24_000


class LongFormStore:
    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace)
        self.database_path = self.workspace / "media.sqlite3"
        self.segment_root = self.workspace / "voice-studio" / ".segments"
        self.segment_root.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    def connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def ensure_schema(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS voice_generation_segments(
                    segment_id TEXT PRIMARY KEY,
                    generation_id TEXT NOT NULL REFERENCES voice_generations(generation_id) ON DELETE CASCADE,
                    segment_index INTEGER NOT NULL,
                    original_start INTEGER NOT NULL,
                    original_end INTEGER NOT NULL,
                    spoken_start INTEGER NOT NULL,
                    spoken_end INTEGER NOT NULL,
                    audio_start_frame INTEGER,
                    audio_end_frame INTEGER,
                    seed INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    frame_count INTEGER NOT NULL DEFAULT 0,
                    temporary_path TEXT NOT NULL DEFAULT '',
                    snapshot_sha256 TEXT NOT NULL,
                    worker_id TEXT,
                    lease_id TEXT,
                    leased_at TEXT,
                    lease_expires_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(generation_id, segment_index)
                );
                CREATE TABLE IF NOT EXISTS voice_generation_segment_attempts(
                    attempt_id TEXT PRIMARY KEY,
                    segment_id TEXT NOT NULL REFERENCES voice_generation_segments(segment_id) ON DELETE CASCADE,
                    attempt_number INTEGER NOT NULL,
                    seed INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    worker_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    error_message TEXT
                );
                CREATE INDEX IF NOT EXISTS voice_generation_segments_queue
                    ON voice_generation_segments(status, generation_id, segment_index);
                CREATE TABLE IF NOT EXISTS voice_generation_segment_candidates(
                    candidate_id TEXT PRIMARY KEY,
                    segment_id TEXT NOT NULL REFERENCES voice_generation_segments(segment_id) ON DELETE CASCADE,
                    seed INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    frame_count INTEGER NOT NULL DEFAULT 0,
                    temporary_path TEXT NOT NULL DEFAULT '',
                    worker_id TEXT, lease_id TEXT, lease_expires_at TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_generation_segment_revisions(
                    revision_id TEXT PRIMARY KEY,
                    generation_id TEXT NOT NULL REFERENCES voice_generations(generation_id) ON DELETE CASCADE,
                    segment_index INTEGER NOT NULL,
                    old_seed INTEGER NOT NULL, new_seed INTEGER NOT NULL,
                    operator_id TEXT NOT NULL, accepted_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_generation_segment_accept_operations(
                    operation_id TEXT PRIMARY KEY,
                    generation_id TEXT NOT NULL UNIQUE REFERENCES voice_generations(generation_id) ON DELETE CASCADE,
                    candidate_id TEXT NOT NULL,
                    master_path TEXT NOT NULL, backup_path TEXT NOT NULL,
                    candidate_path TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'staged',
                    created_at TEXT NOT NULL
                );
                """
            )

    def insert_plan(
        self,
        connection: sqlite3.Connection,
        *,
        generation_id: str,
        snapshot: dict[str, Any],
        created_at: str,
    ) -> bool:
        spoken = str(snapshot["spoken_text"])
        if len(spoken) < MIN_LONGFORM_CHARS:
            return False
        spoken_ranges = semantic_ranges(spoken)
        if len(spoken_ranges) < 2:
            return False
        original = str(snapshot["original_text"])
        snapshot_sha256 = sha256(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        for index, (spoken_start, spoken_end) in enumerate(spoken_ranges):
            original_start, original_end = aligned_original_range(
                original, spoken, spoken_start, spoken_end
            )
            connection.execute(
                """
                INSERT INTO voice_generation_segments(
                    segment_id, generation_id, segment_index,
                    original_start, original_end, spoken_start, spoken_end,
                    seed, status, snapshot_sha256, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)
                """,
                (
                    uuid4().hex,
                    generation_id,
                    index,
                    original_start,
                    original_end,
                    spoken_start,
                    spoken_end,
                    int(snapshot["seed"]) + index,
                    snapshot_sha256,
                    created_at,
                    created_at,
                ),
            )
        return True

    def payload(self, generation_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM voice_generation_segments
                WHERE generation_id = ? ORDER BY segment_index
                """,
                (generation_id,),
            ).fetchall()
            result = []
            for row in rows:
                attempts = connection.execute(
                    """
                    SELECT attempt_number, seed, status, sha256, worker_id,
                           started_at, completed_at, error_message
                    FROM voice_generation_segment_attempts
                    WHERE segment_id = ? ORDER BY attempt_number
                    """,
                    (row["segment_id"],),
                ).fetchall()
                item = segment_payload(row, attempts)
                candidates = connection.execute(
                    "SELECT candidate_id, seed, status, sha256, frame_count FROM voice_generation_segment_candidates WHERE segment_id = ? ORDER BY created_at",
                    (row["segment_id"],),
                ).fetchall()
                item["candidates"] = [dict(candidate) for candidate in candidates]
                result.append(item)
            return result

    def revisions(self, generation_id: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT revision_id, segment_index, old_seed, new_seed, operator_id, accepted_at FROM voice_generation_segment_revisions WHERE generation_id = ? ORDER BY accepted_at",
                (generation_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def ready_to_finalize(self) -> list[str]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT generation.generation_id
                FROM voice_generations AS generation
                WHERE generation.status IN ('processing', 'finalize_pending')
                  AND EXISTS(
                    SELECT 1 FROM voice_generation_segments AS segment
                    WHERE segment.generation_id = generation.generation_id
                  )
                  AND NOT EXISTS(
                    SELECT 1 FROM voice_generation_segments AS segment
                    WHERE segment.generation_id = generation.generation_id
                      AND segment.status != 'verified'
                  )
                """
            ).fetchall()
        return [str(row["generation_id"]) for row in rows]

    def record_finalize_failure(self, generation_id: str, message: str) -> None:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM voice_generation_segments WHERE generation_id = ? AND status = 'verified'",
                (generation_id,),
            ).fetchall()
            corrupt = []
            for row in rows:
                try:
                    data = (self.workspace / str(row["temporary_path"])).read_bytes()
                    with wave.open(BytesIO(data), "rb") as audio:
                        valid = (
                            sha256(data).hexdigest() == str(row["sha256"])
                            and audio.getframerate() == SAMPLE_RATE
                            and audio.getnchannels() == 1
                            and audio.getsampwidth() == 2
                            and audio.getcomptype() == "NONE"
                            and audio.getnframes() == int(row["frame_count"])
                            and len(audio.readframes(audio.getnframes()))
                            == int(row["frame_count"]) * 2
                        )
                except (FileNotFoundError, EOFError, wave.Error):
                    valid = False
                if not valid:
                    corrupt.append(row)
            now = datetime.now(UTC).isoformat()
            for row in corrupt:
                connection.execute(
                    """
                    UPDATE voice_generation_segment_attempts
                    SET status = 'integrity_failed', completed_at = ?, error_message = ?
                    WHERE attempt_id = (
                        SELECT attempt_id FROM voice_generation_segment_attempts
                        WHERE segment_id = ? AND status = 'verified'
                        ORDER BY attempt_number DESC LIMIT 1
                    )
                    """,
                    (now, message, row["segment_id"]),
                )
                connection.execute(
                    """
                    UPDATE voice_generation_segments
                    SET status = 'queued', sha256 = '', frame_count = 0,
                        temporary_path = '', updated_at = ? WHERE segment_id = ?
                    """,
                    (now, row["segment_id"]),
                )
            connection.execute(
                """
                UPDATE voice_generations
                SET status = ?, error_code = ?,
                    error_message = ?, updated_at = ?
                WHERE generation_id = ?
                """,
                (
                    "queued" if corrupt else "finalize_pending",
                    "voice_segment_integrity_failed"
                    if corrupt
                    else "voice_finalize_publish_failed",
                    message,
                    now,
                    generation_id,
                ),
            )
        for row in corrupt:
            if row["temporary_path"]:
                (self.workspace / str(row["temporary_path"])).unlink(missing_ok=True)

    def reconcile_accept_operations(self) -> None:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM voice_generation_segment_accept_operations ORDER BY created_at"
            ).fetchall()
        for row in rows:
            master = self.workspace / str(row["master_path"])
            backup = self.workspace / str(row["backup_path"])
            candidate = self.workspace / str(row["candidate_path"])
            if row["state"] == "staged" and backup.exists():
                if master.exists() and os.path.samefile(backup, master):
                    backup.unlink()
                else:
                    os.replace(backup, master)
            else:
                backup.unlink(missing_ok=True)
            candidate.unlink(missing_ok=True)
            with self.connect() as connection:
                if row["state"] == "staged":
                    connection.execute(
                        "UPDATE voice_generation_segment_candidates SET status = 'verified' WHERE candidate_id = ? AND status = 'accepting'",
                        (row["candidate_id"],),
                    )
                connection.execute(
                    "DELETE FROM voice_generation_segment_accept_operations WHERE operation_id = ?",
                    (row["operation_id"],),
                )

    def cleanup_completed_segments(self) -> None:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT segment.segment_id, segment.generation_id, segment.temporary_path
                FROM voice_generation_segments AS segment
                JOIN voice_generations AS generation
                  ON generation.generation_id = segment.generation_id
                WHERE generation.status = 'completed' AND segment.temporary_path != ''
                """
            ).fetchall()
            for row in rows:
                (self.workspace / str(row["temporary_path"])).unlink(missing_ok=True)
                connection.execute(
                    "UPDATE voice_generation_segments SET temporary_path = '' WHERE segment_id = ?",
                    (row["segment_id"],),
                )
            live_candidates = {
                str(row["temporary_path"])
                for row in connection.execute(
                    "SELECT temporary_path FROM voice_generation_segment_candidates WHERE temporary_path != ''"
                ).fetchall()
            }
            live_generations = {
                str(row["generation_id"])
                for row in connection.execute(
                    "SELECT DISTINCT generation_id FROM voice_generation_segments"
                ).fetchall()
            }
        if self.segment_root.exists():
            for path in self.segment_root.glob("*/candidate-*.wav"):
                if str(path.relative_to(self.workspace)) not in live_candidates:
                    path.unlink(missing_ok=True)
            for directory in self.segment_root.iterdir():
                if not directory.is_dir():
                    continue
                if directory.name not in live_generations:
                    shutil.rmtree(directory)
                elif not any(directory.iterdir()):
                    directory.rmdir()

    def cleanup_generation(self, generation_id: str) -> None:
        directory = self.segment_root / generation_id
        if directory.exists():
            shutil.rmtree(directory)

    def create_candidate(
        self, generation_id: str, segment_index: int, seed: int
    ) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        with self.connect() as connection:
            segment = connection.execute(
                "SELECT * FROM voice_generation_segments WHERE generation_id = ? AND segment_index = ? AND status = 'verified'",
                (generation_id, segment_index),
            ).fetchone()
            if segment is None:
                raise ValueError("verified voice segment not found")
            if int(segment["seed"]) == seed:
                raise ValueError("candidate seed must differ from current seed")
            candidate_id = uuid4().hex
            connection.execute(
                "INSERT INTO voice_generation_segment_candidates(candidate_id, segment_id, seed, status, created_at, updated_at) VALUES (?, ?, ?, 'queued', ?, ?)",
                (candidate_id, segment["segment_id"], seed, now, now),
            )
        return {"candidate_id": candidate_id, "seed": seed, "status": "queued"}

    def preview(
        self, generation_id: str, segment_index: int, candidate_id: str | None = None
    ) -> bytes:
        with self.connect() as connection:
            connection.execute("BEGIN")
            segment = connection.execute(
                "SELECT * FROM voice_generation_segments WHERE generation_id = ? AND segment_index = ?",
                (generation_id, segment_index),
            ).fetchone()
            if segment is None or segment["audio_start_frame"] is None:
                raise ValueError("voice segment audio is unavailable")
            if candidate_id is not None:
                candidate = connection.execute(
                    "SELECT temporary_path FROM voice_generation_segment_candidates WHERE candidate_id = ? AND segment_id = ? AND status = 'verified'",
                    (candidate_id, segment["segment_id"]),
                ).fetchone()
                if candidate is None:
                    raise ValueError("verified candidate not found")
                return (self.workspace / str(candidate["temporary_path"])).read_bytes()
            generation = connection.execute(
                "SELECT master_path, master_sha256 FROM voice_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            master_data = self._read_consistent_master(
                connection, generation_id, str(generation["master_path"])
            )
        with wave.open(BytesIO(master_data), "rb") as audio:
            audio.setpos(int(segment["audio_start_frame"]))
            pcm = audio.readframes(
                int(segment["audio_end_frame"]) - int(segment["audio_start_frame"])
            )
        return wav_bytes(pcm)

    def read_master(self, generation_id: str, master_path: str) -> bytes:
        with self.connect() as connection:
            connection.execute("BEGIN")
            return self._read_consistent_master(connection, generation_id, master_path)

    def _read_consistent_master(
        self, connection: sqlite3.Connection, generation_id: str, master_path: str
    ) -> bytes:
        operation = connection.execute(
            "SELECT backup_path FROM voice_generation_segment_accept_operations WHERE generation_id = ? AND state = 'staged'",
            (generation_id,),
        ).fetchone()
        master = self.workspace / master_path
        if operation is None:
            return master.read_bytes()
        backup = self.workspace / str(operation["backup_path"])
        try:
            return backup.read_bytes()
        except FileNotFoundError:
            master_data = master.read_bytes()
            try:
                return backup.read_bytes()
            except FileNotFoundError:
                return master_data

    def reject_candidate(
        self, generation_id: str, segment_index: int, candidate_id: str
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT candidate.temporary_path FROM voice_generation_segment_candidates AS candidate JOIN voice_generation_segments AS segment ON segment.segment_id = candidate.segment_id WHERE candidate.candidate_id = ? AND segment.generation_id = ? AND segment.segment_index = ? AND candidate.status NOT IN ('processing', 'accepting')",
                (candidate_id, generation_id, segment_index),
            ).fetchone()
            if row is None:
                raise ValueError("voice segment candidate not found")
            connection.execute(
                "DELETE FROM voice_generation_segment_candidates WHERE candidate_id = ?",
                (candidate_id,),
            )
        if row["temporary_path"]:
            (self.workspace / str(row["temporary_path"])).unlink(missing_ok=True)

    def accept_candidate(
        self,
        generation_id: str,
        segment_index: int,
        candidate_id: str,
        operator_id: str,
    ) -> None:
        with self.connect() as connection:
            segment = connection.execute(
                "SELECT * FROM voice_generation_segments WHERE generation_id = ? AND segment_index = ?",
                (generation_id, segment_index),
            ).fetchone()
            candidate = connection.execute(
                "SELECT * FROM voice_generation_segment_candidates WHERE candidate_id = ? AND segment_id = ? AND status = 'verified'",
                (candidate_id, segment["segment_id"] if segment else ""),
            ).fetchone()
            generation = connection.execute(
                "SELECT master_path, master_sha256 FROM voice_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            candidate_paths = connection.execute(
                "SELECT temporary_path FROM voice_generation_segment_candidates WHERE segment_id = ? AND temporary_path != ''",
                (segment["segment_id"] if segment else "",),
            ).fetchall()
        if segment is None or candidate is None or generation is None:
            raise ValueError("verified candidate not found")
        master_path = self.workspace / str(generation["master_path"])
        master_data = master_path.read_bytes()
        if sha256(master_data).hexdigest() != str(generation["master_sha256"]):
            raise ValueError(
                "voice generation master checksum changed before replacement"
            )
        candidate_data = (
            self.workspace / str(candidate["temporary_path"])
        ).read_bytes()
        if sha256(candidate_data).hexdigest() != str(candidate["sha256"]):
            raise ValueError(
                "voice segment candidate checksum changed before replacement"
            )
        with wave.open(BytesIO(master_data), "rb") as audio:
            if (
                audio.getframerate() != SAMPLE_RATE
                or audio.getnchannels() != 1
                or audio.getsampwidth() != 2
                or audio.getcomptype() != "NONE"
            ):
                raise ValueError(
                    "voice generation master format changed before replacement"
                )
            master_pcm = audio.readframes(audio.getnframes())
        with wave.open(BytesIO(candidate_data), "rb") as audio:
            if (
                audio.getframerate() != SAMPLE_RATE
                or audio.getnchannels() != 1
                or audio.getsampwidth() != 2
                or audio.getcomptype() != "NONE"
                or audio.getnframes() != int(candidate["frame_count"])
            ):
                raise ValueError(
                    "voice segment candidate format changed before replacement"
                )
            candidate_pcm = audio.readframes(audio.getnframes())
            if len(candidate_pcm) != int(candidate["frame_count"]) * 2:
                raise ValueError(
                    "voice segment candidate was truncated before replacement"
                )
        start, end = int(segment["audio_start_frame"]), int(segment["audio_end_frame"])
        merged = wav_bytes(
            master_pcm[: start * 2] + candidate_pcm + master_pcm[end * 2 :]
        )
        operation_id = uuid4().hex
        temporary = master_path.with_name(
            f".{master_path.name}.{operation_id}.candidate"
        )
        backup = master_path.with_name(f".{master_path.name}.{operation_id}.backup")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            claimed = connection.execute(
                "UPDATE voice_generation_segment_candidates SET status = 'accepting', updated_at = ? WHERE candidate_id = ? AND segment_id = ? AND status = 'verified'",
                (
                    datetime.now(UTC).isoformat(),
                    candidate_id,
                    segment["segment_id"],
                ),
            )
            if claimed.rowcount != 1:
                raise ValueError("verified candidate is already being accepted")
            try:
                connection.execute(
                    "INSERT INTO voice_generation_segment_accept_operations(operation_id, generation_id, candidate_id, master_path, backup_path, candidate_path, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        operation_id,
                        generation_id,
                        candidate_id,
                        str(master_path.relative_to(self.workspace)),
                        str(backup.relative_to(self.workspace)),
                        str(temporary.relative_to(self.workspace)),
                        datetime.now(UTC).isoformat(),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(
                    "voice generation already has an active candidate acceptance"
                ) from error
        self._after_accept_staged()
        try:
            temporary.write_bytes(merged)
            validate_wav(temporary)
            os.link(master_path, backup)
            self._after_master_backup()
            os.replace(temporary, master_path)
            self._after_candidate_publish()
        except Exception:
            self.reconcile_accept_operations()
            raise
        delta = int(candidate["frame_count"]) - int(segment["frame_count"])
        now = datetime.now(UTC).isoformat()
        try:
            with self.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE voice_generation_segments SET seed = ?, sha256 = ?, frame_count = ?, audio_end_frame = audio_start_frame + ?, updated_at = ? WHERE segment_id = ?",
                    (
                        candidate["seed"],
                        candidate["sha256"],
                        candidate["frame_count"],
                        candidate["frame_count"],
                        now,
                        segment["segment_id"],
                    ),
                )
                connection.execute(
                    "UPDATE voice_generation_segments SET audio_start_frame = audio_start_frame + ?, audio_end_frame = audio_end_frame + ?, updated_at = ? WHERE generation_id = ? AND segment_index > ?",
                    (delta, delta, now, generation_id, segment_index),
                )
                connection.execute(
                    "UPDATE voice_generations SET master_sha256 = ?, updated_at = ? WHERE generation_id = ?",
                    (sha256(merged).hexdigest(), now, generation_id),
                )
                connection.execute(
                    "INSERT INTO voice_generation_segment_revisions(revision_id, generation_id, segment_index, old_seed, new_seed, operator_id, accepted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        uuid4().hex,
                        generation_id,
                        segment_index,
                        segment["seed"],
                        candidate["seed"],
                        operator_id,
                        now,
                    ),
                )
                connection.execute(
                    "DELETE FROM voice_generation_segment_candidates WHERE segment_id = ?",
                    (segment["segment_id"],),
                )
                connection.execute(
                    "UPDATE voice_generation_segment_accept_operations SET state = 'committed' WHERE operation_id = ?",
                    (operation_id,),
                )
        except Exception:
            self.reconcile_accept_operations()
            raise
        self._after_candidate_commit()
        backup.unlink(missing_ok=True)
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM voice_generation_segment_accept_operations WHERE operation_id = ?",
                (operation_id,),
            )
        for row in candidate_paths:
            (self.workspace / str(row["temporary_path"])).unlink(missing_ok=True)

    def _after_candidate_publish(self) -> None:
        """Crash-test seam between file publication and metadata commit."""

    def _after_accept_staged(self) -> None:
        """Crash-test seam between journal commit and backup creation."""

    def _after_master_backup(self) -> None:
        """Crash-test seam between the two atomic master transitions."""

    def _after_candidate_commit(self) -> None:
        """Crash-test seam between metadata commit and backup cleanup."""

    def claim(
        self,
        worker_id: str,
        *,
        now: str,
        expires_at: str,
        available_slots: int,
        backend_version: str,
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._requeue_expired(connection, now)
            if realtime_work_pending(connection, worker_id):
                return None
            active = connection.execute(
                """
                SELECT (
                    SELECT COUNT(*) FROM voice_generation_segments
                    WHERE worker_id = ? AND status = 'processing' AND lease_expires_at > ?
                ) + (
                    SELECT COUNT(*) FROM voice_generation_segment_candidates
                    WHERE worker_id = ? AND status = 'processing' AND lease_expires_at > ?
                ) AS count
                """,
                (worker_id, now, worker_id, now),
            ).fetchone()
            if int(active["count"] or 0) >= available_slots:
                return None
            rows = connection.execute(
                """
                SELECT segment.*, generation.snapshot_json
                FROM voice_generation_segments AS segment
                JOIN voice_generations AS generation
                  ON generation.generation_id = segment.generation_id
                WHERE segment.status = 'queued'
                  AND NOT EXISTS(
                    SELECT 1 FROM voice_generation_segments AS active
                    WHERE active.generation_id = segment.generation_id
                      AND active.status = 'processing'
                  )
                ORDER BY generation.created_at, segment.segment_index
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
                candidates = connection.execute(
                    """
                    SELECT candidate.*, segment.generation_id, segment.segment_index,
                           segment.spoken_start, segment.spoken_end,
                           generation.snapshot_json
                    FROM voice_generation_segment_candidates AS candidate
                    JOIN voice_generation_segments AS segment ON segment.segment_id = candidate.segment_id
                    JOIN voice_generations AS generation ON generation.generation_id = segment.generation_id
                    WHERE candidate.status = 'queued'
                    ORDER BY candidate.created_at
                    """
                ).fetchall()
                candidate = next(
                    (
                        item
                        for item in candidates
                        if json.loads(str(item["snapshot_json"])).get(
                            "backend_version"
                        )
                        == backend_version
                    ),
                    None,
                )
                if candidate is None:
                    return None
                lease_id = uuid4().hex
                connection.execute(
                    "UPDATE voice_generation_segment_candidates SET status = 'processing', worker_id = ?, lease_id = ?, lease_expires_at = ?, updated_at = ? WHERE candidate_id = ?",
                    (worker_id, lease_id, expires_at, now, candidate["candidate_id"]),
                )
                generation = connection.execute(
                    "SELECT snapshot_json FROM voice_generations WHERE generation_id = ?",
                    (candidate["generation_id"],),
                ).fetchone()
                snapshot = json.loads(str(generation["snapshot_json"]))
                snapshot["spoken_text"] = str(snapshot["spoken_text"])[
                    int(candidate["spoken_start"]) : int(candidate["spoken_end"])
                ]
                snapshot["seed"] = int(candidate["seed"])
                return {
                    "lease_id": lease_id,
                    "kind": "offline_tts",
                    "worker_id": worker_id,
                    "generation_id": str(candidate["generation_id"]),
                    "segment_id": str(candidate["segment_id"]),
                    "segment_index": int(candidate["segment_index"]),
                    "candidate_id": str(candidate["candidate_id"]),
                    "expires_at": expires_at,
                    "input": {"snapshot": snapshot},
                }
            lease_id = uuid4().hex
            attempt_number = (
                int(
                    connection.execute(
                        "SELECT COUNT(*) AS count FROM voice_generation_segment_attempts WHERE segment_id = ?",
                        (row["segment_id"],),
                    ).fetchone()["count"]
                )
                + 1
            )
            connection.execute(
                """
                UPDATE voice_generation_segments
                SET status = 'processing', worker_id = ?, lease_id = ?, leased_at = ?,
                    lease_expires_at = ?, updated_at = ? WHERE segment_id = ?
                """,
                (worker_id, lease_id, now, expires_at, now, row["segment_id"]),
            )
            connection.execute(
                """
                INSERT INTO voice_generation_segment_attempts(
                    attempt_id, segment_id, attempt_number, seed, status,
                    worker_id, started_at
                ) VALUES (?, ?, ?, ?, 'processing', ?, ?)
                """,
                (
                    uuid4().hex,
                    row["segment_id"],
                    attempt_number,
                    row["seed"],
                    worker_id,
                    now,
                ),
            )
            connection.execute(
                "UPDATE voice_generations SET status = 'processing', updated_at = ? WHERE generation_id = ?",
                (now, row["generation_id"]),
            )
            current = connection.execute(
                "SELECT * FROM voice_generation_segments WHERE segment_id = ?",
                (row["segment_id"],),
            ).fetchone()
            generation = connection.execute(
                "SELECT owner_id, snapshot_json FROM voice_generations WHERE generation_id = ?",
                (row["generation_id"],),
            ).fetchone()
        snapshot = json.loads(str(generation["snapshot_json"]))
        segment_snapshot = {
            **snapshot,
            "spoken_text": str(snapshot["spoken_text"])[
                int(current["spoken_start"]) : int(current["spoken_end"])
            ],
            "seed": int(current["seed"]),
        }
        return {
            "lease_id": lease_id,
            "kind": "offline_tts",
            "worker_id": worker_id,
            "generation_id": str(current["generation_id"]),
            "segment_id": str(current["segment_id"]),
            "segment_index": int(current["segment_index"]),
            "expires_at": expires_at,
            "input": {"snapshot": segment_snapshot},
        }

    def active_leases(self, worker_id: str, now: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._requeue_expired(connection, now)
            rows = connection.execute(
                """
                SELECT lease_id FROM voice_generation_segments
                WHERE worker_id = ? AND status = 'processing' AND lease_expires_at > ?
                ORDER BY leased_at, segment_index
                """,
                (worker_id, now),
            ).fetchall()
            candidates = connection.execute(
                """
                SELECT lease_id FROM voice_generation_segment_candidates
                WHERE worker_id = ? AND status = 'processing' AND lease_expires_at > ?
                ORDER BY created_at
                """,
                (worker_id, now),
            ).fetchall()
        return [
            self.lease(worker_id, str(row["lease_id"])) for row in [*rows, *candidates]
        ]

    def renew(
        self, worker_id: str, lease_ids: list[str], *, now: str, expires_at: str
    ) -> tuple[list[dict[str, str]], list[str]]:
        renewed = []
        remaining = []
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._requeue_expired(connection, now)
            for lease_id in lease_ids:
                row = connection.execute(
                    """
                    SELECT segment_id FROM voice_generation_segments
                    WHERE worker_id = ? AND lease_id = ? AND status = 'processing'
                    """,
                    (worker_id, lease_id),
                ).fetchone()
                if row is None:
                    candidate = connection.execute(
                        "SELECT candidate_id FROM voice_generation_segment_candidates WHERE worker_id = ? AND lease_id = ? AND status = 'processing'",
                        (worker_id, lease_id),
                    ).fetchone()
                    if candidate is None:
                        remaining.append(lease_id)
                        continue
                    connection.execute(
                        "UPDATE voice_generation_segment_candidates SET lease_expires_at = ?, updated_at = ? WHERE candidate_id = ?",
                        (expires_at, now, candidate["candidate_id"]),
                    )
                    renewed.append({"lease_id": lease_id, "expires_at": expires_at})
                    continue
                connection.execute(
                    "UPDATE voice_generation_segments SET lease_expires_at = ?, updated_at = ? WHERE segment_id = ?",
                    (expires_at, now, row["segment_id"]),
                )
                renewed.append({"lease_id": lease_id, "expires_at": expires_at})
        return renewed, remaining

    def lease(self, worker_id: str, lease_id: str) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM voice_generation_segments
                WHERE worker_id = ? AND lease_id = ? AND status = 'processing'
                """,
                (worker_id, lease_id),
            ).fetchone()
            if row is None:
                candidate = connection.execute(
                    """
                    SELECT candidate.*, segment.generation_id, segment.segment_index,
                           segment.spoken_start, segment.spoken_end
                    FROM voice_generation_segment_candidates AS candidate
                    JOIN voice_generation_segments AS segment ON segment.segment_id = candidate.segment_id
                    WHERE candidate.worker_id = ? AND candidate.lease_id = ? AND candidate.status = 'processing'
                    """,
                    (worker_id, lease_id),
                ).fetchone()
                if candidate is None:
                    raise FileNotFoundError("voice segment lease not found")
                generation = connection.execute(
                    "SELECT snapshot_json FROM voice_generations WHERE generation_id = ?",
                    (candidate["generation_id"],),
                ).fetchone()
                snapshot = json.loads(str(generation["snapshot_json"]))
                snapshot["spoken_text"] = str(snapshot["spoken_text"])[
                    int(candidate["spoken_start"]) : int(candidate["spoken_end"])
                ]
                snapshot["seed"] = int(candidate["seed"])
                return {
                    "lease_id": lease_id,
                    "kind": "offline_tts",
                    "worker_id": worker_id,
                    "generation_id": str(candidate["generation_id"]),
                    "segment_id": str(candidate["segment_id"]),
                    "segment_index": int(candidate["segment_index"]),
                    "candidate_id": str(candidate["candidate_id"]),
                    "expires_at": str(candidate["lease_expires_at"]),
                    "input": {"snapshot": snapshot},
                }
            generation = connection.execute(
                "SELECT snapshot_json FROM voice_generations WHERE generation_id = ?",
                (row["generation_id"],),
            ).fetchone()
        snapshot = json.loads(str(generation["snapshot_json"]))
        snapshot["spoken_text"] = str(snapshot["spoken_text"])[
            int(row["spoken_start"]) : int(row["spoken_end"])
        ]
        snapshot["seed"] = int(row["seed"])
        return {
            "lease_id": lease_id,
            "kind": "offline_tts",
            "worker_id": worker_id,
            "generation_id": str(row["generation_id"]),
            "segment_id": str(row["segment_id"]),
            "segment_index": int(row["segment_index"]),
            "expires_at": str(row["lease_expires_at"]),
            "input": {"snapshot": snapshot},
        }

    def complete(
        self, worker_id: str, lease_id: str, data: bytes
    ) -> tuple[str, str, bool]:
        now = datetime.now(UTC).isoformat()
        lease = self.lease(worker_id, lease_id)
        segment_id = str(lease["segment_id"])
        generation_id = str(lease["generation_id"])
        if "candidate_id" in lease:
            directory = self.segment_root / generation_id
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"candidate-{lease['candidate_id']}.wav"
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(data)
            os.replace(temporary, path)
            with wave.open(BytesIO(data), "rb") as audio:
                frames = audio.getnframes()
            digest = sha256(data).hexdigest()
            with self.connect() as connection:
                updated = connection.execute(
                    "UPDATE voice_generation_segment_candidates SET status = 'verified', sha256 = ?, frame_count = ?, temporary_path = ?, worker_id = NULL, lease_id = NULL, lease_expires_at = NULL, updated_at = ? WHERE candidate_id = ? AND worker_id = ? AND lease_id = ? AND status = 'processing'",
                    (
                        digest,
                        frames,
                        str(path.relative_to(self.workspace)),
                        now,
                        lease["candidate_id"],
                        worker_id,
                        lease_id,
                    ),
                )
                if updated.rowcount != 1:
                    path.unlink(missing_ok=True)
                    raise ValueError("voice segment candidate lease is not current")
                owner = connection.execute(
                    "SELECT owner_id FROM voice_generations WHERE generation_id = ?",
                    (generation_id,),
                ).fetchone()
            return str(owner["owner_id"]), generation_id, False
        directory = self.segment_root / generation_id
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{int(lease['segment_index']):05d}.wav"
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, path)
        digest = sha256(data).hexdigest()
        with wave.open(BytesIO(data), "rb") as audio:
            frames = audio.getnframes()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM voice_generation_segments
                WHERE segment_id = ? AND worker_id = ? AND lease_id = ? AND status = 'processing'
                """,
                (segment_id, worker_id, lease_id),
            ).fetchone()
            if row is None:
                path.unlink(missing_ok=True)
                raise ValueError("voice segment lease is not current")
            connection.execute(
                """
                UPDATE voice_generation_segments
                SET status = 'verified', sha256 = ?, frame_count = ?, temporary_path = ?,
                    worker_id = NULL, lease_id = NULL, leased_at = NULL,
                    lease_expires_at = NULL, updated_at = ? WHERE segment_id = ?
                """,
                (
                    digest,
                    frames,
                    str(path.relative_to(self.workspace)),
                    now,
                    segment_id,
                ),
            )
            connection.execute(
                """
                UPDATE voice_generation_segment_attempts
                SET status = 'verified', sha256 = ?, completed_at = ?
                WHERE segment_id = ? AND status = 'processing'
                """,
                (digest, now, segment_id),
            )
            remaining = int(
                connection.execute(
                    "SELECT COUNT(*) AS count FROM voice_generation_segments WHERE generation_id = ? AND status != 'verified'",
                    (generation_id,),
                ).fetchone()["count"]
            )
            connection.execute(
                "UPDATE voice_generations SET status = ?, updated_at = ? WHERE generation_id = ?",
                ("processing" if remaining == 0 else "queued", now, generation_id),
            )
            owner_id = str(
                connection.execute(
                    "SELECT owner_id FROM voice_generations WHERE generation_id = ?",
                    (generation_id,),
                ).fetchone()["owner_id"]
            )
        return owner_id, generation_id, remaining == 0

    def merge_verified(self, generation_id: str) -> tuple[bytes, list[tuple[int, int]]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM voice_generation_segments WHERE generation_id = ? ORDER BY segment_index",
                (generation_id,),
            ).fetchall()
            generation = connection.execute(
                "SELECT snapshot_json FROM voice_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
        snapshot = json.loads(str(generation["snapshot_json"]))
        spoken = str(snapshot["spoken_text"])
        original = str(snapshot["original_text"])
        spoken_cursor = 0
        original_cursor = 0
        for index, row in enumerate(rows):
            if (
                int(row["segment_index"]) != index
                or int(row["spoken_start"]) != spoken_cursor
                or int(row["original_start"]) != original_cursor
                or int(row["spoken_end"]) <= spoken_cursor
                or int(row["original_end"]) < original_cursor
            ):
                raise ValueError("voice segment order or text coverage is invalid")
            spoken_cursor = int(row["spoken_end"])
            original_cursor = int(row["original_end"])
        if not rows or spoken_cursor != len(spoken) or original_cursor != len(original):
            raise ValueError("voice segment text coverage is incomplete")
        pcm = bytearray()
        ranges = []
        for row in rows:
            path = self.workspace / str(row["temporary_path"])
            data = path.read_bytes()
            if sha256(data).hexdigest() != str(row["sha256"]):
                raise ValueError("verified voice segment checksum changed before merge")
            with wave.open(BytesIO(data), "rb") as audio:
                if (
                    audio.getframerate() != SAMPLE_RATE
                    or audio.getnchannels() != 1
                    or audio.getsampwidth() != 2
                    or audio.getcomptype() != "NONE"
                    or audio.getnframes() != int(row["frame_count"])
                ):
                    raise ValueError(
                        "verified voice segment format changed before merge"
                    )
                frames = audio.readframes(audio.getnframes())
                if len(frames) != int(row["frame_count"]) * 2:
                    raise ValueError(
                        "verified voice segment was truncated before merge"
                    )
            start = len(pcm) // 2
            pcm.extend(frames)
            end = len(pcm) // 2
            ranges.append((start, end))
            pause_frames = punctuation_pause_frames(
                spoken[int(row["spoken_start"]) : int(row["spoken_end"])]
            )
            pcm.extend(b"\0\0" * pause_frames)
        if rows:
            last_pause = punctuation_pause_frames(
                spoken[int(rows[-1]["spoken_start"]) : int(rows[-1]["spoken_end"])]
            )
            if last_pause:
                del pcm[-last_pause * 2 :]
        output = BytesIO()
        with wave.open(output, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(SAMPLE_RATE)
            audio.writeframes(bytes(pcm))
        with wave.open(BytesIO(output.getvalue()), "rb") as audio:
            if audio.getnframes() != len(pcm) // 2:
                raise ValueError(
                    "long-form master frame count does not match merge plan"
                )
        return output.getvalue(), ranges

    def finalize(
        self,
        generation_id: str,
        master_path: Path,
        data: bytes,
        ranges: list[tuple[int, int]],
    ) -> None:
        temporary = master_path.with_name(f".{master_path.name}.{uuid4().hex}.tmp")
        temporary.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(data)
        validate_wav(temporary)
        os.replace(temporary, master_path)
        now = datetime.now(UTC).isoformat()
        digest = sha256(data).hexdigest()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for index, (start, end) in enumerate(ranges):
                connection.execute(
                    """
                    UPDATE voice_generation_segments
                    SET audio_start_frame = ?, audio_end_frame = ?, updated_at = ?
                    WHERE generation_id = ? AND segment_index = ?
                    """,
                    (start, end, now, generation_id, index),
                )
            connection.execute(
                """
                UPDATE voice_generations
                SET status = 'completed', master_path = ?, master_sha256 = ?,
                    sample_rate = ?, channels = 1, sample_width = 2,
                    worker_id = NULL, lease_id = NULL, leased_at = NULL,
                    lease_expires_at = NULL, error_code = NULL, error_message = NULL,
                    updated_at = ? WHERE generation_id = ?
                """,
                (
                    str(master_path.relative_to(self.workspace)),
                    digest,
                    SAMPLE_RATE,
                    now,
                    generation_id,
                ),
            )
        self._after_finalize_commit()
        self.cleanup_completed_segments()

    def _after_finalize_commit(self) -> None:
        """Crash-test seam between final metadata commit and segment cleanup."""

    def fail(
        self, worker_id: str, lease_id: str, message: str, retryable: bool
    ) -> tuple[str, str]:
        now = datetime.now(UTC).isoformat()
        lease = self.lease(worker_id, lease_id)
        if "candidate_id" in lease:
            with self.connect() as connection:
                connection.execute(
                    """
                    UPDATE voice_generation_segment_candidates
                    SET status = ?, worker_id = NULL, lease_id = NULL,
                        lease_expires_at = NULL, updated_at = ?
                    WHERE candidate_id = ?
                    """,
                    ("queued" if retryable else "failed", now, lease["candidate_id"]),
                )
                owner = connection.execute(
                    "SELECT owner_id FROM voice_generations WHERE generation_id = ?",
                    (lease["generation_id"],),
                ).fetchone()
            return str(owner["owner_id"]), str(lease["generation_id"])
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            status = "queued" if retryable else "failed"
            connection.execute(
                """
                UPDATE voice_generation_segments SET status = ?, worker_id = NULL,
                    lease_id = NULL, leased_at = NULL, lease_expires_at = NULL,
                    updated_at = ? WHERE segment_id = ?
                """,
                (status, now, lease["segment_id"]),
            )
            connection.execute(
                """
                UPDATE voice_generation_segment_attempts SET status = ?,
                    completed_at = ?, error_message = ?
                WHERE segment_id = ? AND status = 'processing'
                """,
                (status, now, message, lease["segment_id"]),
            )
            connection.execute(
                """
                UPDATE voice_generations SET status = ?, error_code = ?,
                    error_message = ?, updated_at = ? WHERE generation_id = ?
                """,
                (
                    "queued" if retryable else "failed",
                    None if retryable else "voice_generation_failed",
                    None if retryable else message,
                    now,
                    lease["generation_id"],
                ),
            )
            owner = connection.execute(
                "SELECT owner_id FROM voice_generations WHERE generation_id = ?",
                (lease["generation_id"],),
            ).fetchone()
        return str(owner["owner_id"]), str(lease["generation_id"])

    def _requeue_expired(self, connection: sqlite3.Connection, now: str) -> None:
        connection.execute(
            """
            UPDATE voice_generation_segment_candidates
            SET status = 'queued', worker_id = NULL, lease_id = NULL,
                lease_expires_at = NULL, updated_at = ?
            WHERE status = 'processing' AND lease_expires_at <= ?
            """,
            (now, now),
        )
        expired = connection.execute(
            """
            SELECT segment_id, generation_id FROM voice_generation_segments
            WHERE status = 'processing' AND lease_expires_at <= ?
            """,
            (now,),
        ).fetchall()
        for row in expired:
            connection.execute(
                """
                UPDATE voice_generation_segments SET status = 'queued', worker_id = NULL,
                    lease_id = NULL, leased_at = NULL, lease_expires_at = NULL,
                    updated_at = ? WHERE segment_id = ?
                """,
                (now, row["segment_id"]),
            )
            connection.execute(
                """
                UPDATE voice_generation_segment_attempts SET status = 'interrupted',
                    completed_at = ?, error_message = 'lease expired at safe segment boundary'
                WHERE segment_id = ? AND status = 'processing'
                """,
                (now, row["segment_id"]),
            )
            connection.execute(
                "UPDATE voice_generations SET status = 'queued', updated_at = ? WHERE generation_id = ?",
                (now, row["generation_id"]),
            )


def semantic_ranges(text: str) -> list[tuple[int, int]]:
    boundaries = [
        match.end() for match in re.finditer(r"(?:\n{2,}|[。！？!?；;])", text)
    ]
    if not boundaries or boundaries[-1] != len(text):
        boundaries.append(len(text))
    units = []
    unit_start = 0
    for boundary in boundaries:
        while boundary - unit_start > MAX_SEGMENT_CHARS:
            units.append((unit_start, unit_start + MAX_SEGMENT_CHARS))
            unit_start += MAX_SEGMENT_CHARS
        if boundary > unit_start:
            units.append((unit_start, boundary))
        unit_start = boundary
    ranges = []
    start = 0
    cursor = 0
    for unit_start, end in units:
        if end - start > MAX_SEGMENT_CHARS and unit_start > start:
            ranges.append((start, unit_start))
            start = unit_start
        if end - start >= TARGET_SEGMENT_CHARS:
            ranges.append((start, end))
            start = end
        cursor = end
    if start < cursor:
        if ranges and cursor - ranges[-1][0] <= MAX_SEGMENT_CHARS:
            previous_start, _ = ranges[-1]
            ranges[-1] = (previous_start, cursor)
        else:
            ranges.append((start, cursor))
    return ranges


def aligned_original_range(
    original: str, spoken: str, spoken_start: int, spoken_end: int
) -> tuple[int, int]:
    matcher = SequenceMatcher(a=original, b=spoken, autojunk=False)

    def original_offset(spoken_offset: int) -> int:
        if spoken_offset >= len(spoken):
            return len(original)
        for (
            tag,
            original_start,
            original_end,
            spoken_left,
            spoken_right,
        ) in matcher.get_opcodes():
            if spoken_left <= spoken_offset <= spoken_right:
                if tag == "equal":
                    return original_start + min(
                        spoken_offset - spoken_left, original_end - original_start
                    )
                if spoken_right == spoken_left:
                    return original_end
                ratio = (spoken_offset - spoken_left) / (spoken_right - spoken_left)
                return round(original_start + ratio * (original_end - original_start))
        return len(original)

    return original_offset(spoken_start), original_offset(spoken_end)


def punctuation_pause_frames(text: str) -> int:
    if text.endswith("\n\n"):
        return round(SAMPLE_RATE * 0.6)
    stripped = text.rstrip()
    if stripped.endswith(("。", "！", "？", ".", "!", "?", "；", ";")):
        seconds = 0.3
    elif stripped.endswith(("，", ",", "：", ":")):
        seconds = 0.15
    else:
        seconds = 0.1
    return round(SAMPLE_RATE * seconds)


def validate_wav(path: Path) -> None:
    with wave.open(str(path), "rb") as audio:
        if (
            audio.getframerate() != SAMPLE_RATE
            or audio.getnchannels() != 1
            or audio.getsampwidth() != 2
            or audio.getcomptype() != "NONE"
            or audio.getnframes() < 1
        ):
            raise ValueError("long-form master WAV is invalid")
        frames = audio.readframes(audio.getnframes())
        if len(frames) != audio.getnframes() * 2:
            raise ValueError("long-form master WAV is truncated")


def wav_bytes(pcm: bytes) -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(SAMPLE_RATE)
        audio.writeframes(pcm)
    return output.getvalue()


def segment_payload(row: sqlite3.Row, attempts: list[sqlite3.Row]) -> dict[str, Any]:
    return {
        "segment_id": str(row["segment_id"]),
        "segment_index": int(row["segment_index"]),
        "original_range": [int(row["original_start"]), int(row["original_end"])],
        "spoken_range": [int(row["spoken_start"]), int(row["spoken_end"])],
        "audio_range": (
            [int(row["audio_start_frame"]), int(row["audio_end_frame"])]
            if row["audio_start_frame"] is not None
            else None
        ),
        "seed": int(row["seed"]),
        "status": str(row["status"]),
        "sha256": str(row["sha256"]),
        "frame_count": int(row["frame_count"]),
        "snapshot_sha256": str(row["snapshot_sha256"]),
        "attempts": [dict(item) for item in attempts],
    }
