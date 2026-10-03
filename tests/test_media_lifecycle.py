import gc
from pathlib import Path
import sqlite3

import pytest

import sovoice.media_workflow as media_workflow
from sovoice.media_workflow import LeaseConflictError, MediaStore


def test_media_listing_closes_database_connections_without_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MediaStore(tmp_path / "workspace")
    connections: list[sqlite3.Connection] = []
    connect = store._connect

    def tracked_connect() -> sqlite3.Connection:
        connection = connect()
        connections.append(connection)
        return connection

    monkeypatch.setattr(store, "_connect", tracked_connect)
    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for _ in range(20):
            store.list_media()
        assert len(connections) >= 20
        for connection in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")
    finally:
        for connection in connections:
            connection.close()
        if gc_was_enabled:
            gc.enable()
        gc.collect()


def test_completed_stage_cannot_complete_again(tmp_path: Path) -> None:
    store = MediaStore(tmp_path / "workspace")
    store.register_worker(
        "transcribe-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-asr"},
        slots={"transcribe": 1},
    )
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/lifecycle-transition"
    )
    lease = store.claim_work("transcribe-worker")
    assert lease is not None
    completion = (
        "第一条事实。",
        "1\n00:00:00,000 --> 00:00:01,000\n第一条事实。\n",
    )
    store.complete_transcribe(
        "transcribe-worker",
        str(lease["lease_id"]),
        *completion,
        media_duration_seconds=1,
    )

    with store._connect() as connection:
        stage = connection.execute(
            """
            SELECT s.stage_id
            FROM processing_stages AS s
            JOIN processing_targets AS t ON t.target_id = s.target_id
            WHERE t.media_id = ? AND s.kind = 'transcribe'
            """,
            (media["media_id"],),
        ).fetchone()
        assert stage is not None
        with pytest.raises(LeaseConflictError, match="completed -> leased"):
            media_workflow._transition_stage(
                connection,
                stage_id=str(stage["stage_id"]),
                status="leased",
                target_status="processing",
                media_status="processing",
                updated_at=media_workflow._utc_now_iso(),
            )

    with pytest.raises(LeaseConflictError, match="lease is not current"):
        store.complete_transcribe(
            "transcribe-worker",
            str(lease["lease_id"]),
            *completion,
            media_duration_seconds=1,
        )
