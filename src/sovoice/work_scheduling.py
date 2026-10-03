from __future__ import annotations

from datetime import UTC, datetime
import sqlite3


REALTIME_ASR = "realtime_asr"
REALTIME_TTS = "realtime_tts"


def realtime_claim_order(
    connection: sqlite3.Connection, worker_id: str
) -> tuple[str, str]:
    """Order the two realtime queues by their oldest durable enqueue time."""
    now = datetime.now(UTC).isoformat()
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    pending: list[tuple[str, str, str]] = []
    if {"realtime_operations", "realtime_sessions"}.issubset(tables):
        row = connection.execute(
            """
            SELECT operation.created_at, operation.operation_id
            FROM realtime_operations AS operation
            JOIN realtime_sessions AS session
              ON session.session_id = operation.session_id
            WHERE operation.worker_id = ?
              AND (
                operation.status = 'pending'
                OR (
                  operation.status = 'leased'
                  AND operation.lease_expires_at <= ?
                )
              )
              AND session.status IN ('active', 'finalizing')
            ORDER BY operation.created_at, operation.operation_id
            LIMIT 1
            """,
            (worker_id, now),
        ).fetchone()
        if row is not None:
            pending.append((str(row[0]), str(row[1]), REALTIME_ASR))
    if "realtime_tts_generations" in tables:
        row = connection.execute(
            """
            SELECT created_at, generation_id
            FROM realtime_tts_generations
            WHERE worker_id = ? AND status = 'reserved'
            ORDER BY created_at, generation_id
            LIMIT 1
            """,
            (worker_id,),
        ).fetchone()
        if row is not None:
            pending.append((str(row[0]), str(row[1]), REALTIME_TTS))
    pending.sort()
    ordered = [item[2] for item in pending]
    ordered.extend(
        kind for kind in (REALTIME_ASR, REALTIME_TTS) if kind not in ordered
    )
    return ordered[0], ordered[1]


def realtime_work_pending(
    connection: sqlite3.Connection, worker_id: str
) -> bool:
    """Return whether durable realtime work owns this Worker's next checkpoint."""
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if "realtime_sessions" in tables:
        active_asr = connection.execute(
            """
            SELECT 1 FROM realtime_sessions
            WHERE worker_id = ? AND status IN ('active', 'finalizing')
            LIMIT 1
            """,
            (worker_id,),
        ).fetchone()
        if active_asr is not None:
            return True
    if "realtime_tts_generations" in tables:
        active_tts = connection.execute(
            """
            SELECT 1 FROM realtime_tts_generations
            WHERE worker_id = ? AND status IN ('reserved', 'processing')
            LIMIT 1
            """,
            (worker_id,),
        ).fetchone()
        if active_tts is not None:
            return True
    return False
