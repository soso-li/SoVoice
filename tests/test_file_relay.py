from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import base64
import os
import shutil
import sqlite3
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import pytest

from sovoice.config import load_config
from sovoice.file_relay import FileRelayStore, RelayConflictError, RelayForbiddenError
from sovoice.hub_application import HubApplication
from sovoice.media_workflow import (
    LeaseConflictError,
    MediaStore,
    WORKER_PROTOCOL_VERSION,
)
from sovoice.web import _ServerConfig
from test_access_control_api import local_headers, proxy_headers, request_json
from test_analysis_workflow import analysis_base_dir
from test_web_api import make_base_dir, running_server


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def test_resumable_upload_validates_order_chunks_and_final_digest(tmp_path: Path) -> None:
    store = FileRelayStore(tmp_path, max_upload_bytes=12)
    body = b"hello world"
    session = store.create_upload("owner", "voice.wav", len(body), _digest(body), chunk_size=6)

    first = store.append_chunk(session["session_id"], "owner", 0, b"hello ", _digest(b"hello "))
    assert first["next_chunk"] == 1
    assert store.append_chunk(session["session_id"], "owner", 0, b"hello ", _digest(b"hello "))["duplicate"]
    with pytest.raises(RelayConflictError, match="out of order"):
        store.append_chunk(session["session_id"], "owner", 2, b"world", _digest(b"world"))
    with pytest.raises(ValueError, match="checksum"):
        store.append_chunk(session["session_id"], "owner", 1, b"world", "0" * 64)

    store.append_chunk(session["session_id"], "owner", 1, b"world", _digest(b"world"))
    completed = store.finalize_upload(session["session_id"], "owner")
    assert completed["status"] == "ready"
    assert store.relay_path(session["session_id"]).read_bytes() == body


def test_upload_rejects_limits_missing_chunks_cancel_expiry_and_recovers_after_restart(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    clock = lambda: now
    store = FileRelayStore(tmp_path, max_upload_bytes=4, clock=clock, upload_ttl_seconds=10)
    with pytest.raises(ValueError, match="maximum"):
        store.create_upload("owner", "large.wav", 5, _digest(b"12345"), chunk_size=4)

    session = store.create_upload("owner", "a.wav", 4, _digest(b"abcd"), chunk_size=2)
    store.append_chunk(session["session_id"], "owner", 0, b"ab", _digest(b"ab"))
    restarted = FileRelayStore(tmp_path, max_upload_bytes=4, clock=clock, upload_ttl_seconds=10)
    assert restarted.get_upload(session["session_id"])["next_chunk"] == 1
    with pytest.raises(RelayConflictError, match="incomplete"):
        restarted.finalize_upload(session["session_id"], "owner")
    restarted.cancel_upload(session["session_id"], "owner")
    assert restarted.get_upload(session["session_id"])["status"] == "cancelled"
    assert not restarted.relay_path(session["session_id"]).exists()

    expiring = restarted.create_upload("owner", "b.wav", 2, _digest(b"xy"), chunk_size=2)
    now += timedelta(seconds=11)
    restarted.expire()
    assert restarted.get_upload(expiring["session_id"])["status"] == "expired"


def test_restart_preserves_unrecognized_relay_files(tmp_path: Path) -> None:
    root = tmp_path / "relay"
    files = root / "files"
    files.mkdir(parents=True)
    orphan = files / "unknown-session.relay"
    orphan.write_bytes(b"untracked media")

    FileRelayStore(root)

    assert orphan.read_bytes() == b"untracked media"
    audit_path = root / "relay-storage-audit.jsonl"
    assert "orphan_file_preserved" in audit_path.read_text()
    assert audit_path.stat().st_mode & 0o777 == 0o600


def test_upload_reservations_cannot_exceed_global_inflight_limit(tmp_path: Path) -> None:
    store = FileRelayStore(
        tmp_path,
        max_upload_bytes=8,
        max_inflight_bytes=10,
    )
    store.create_upload("owner", "first.wav", 6, _digest(b"first!"), chunk_size=1)

    with pytest.raises(RelayConflictError, match="capacity"):
        store.create_upload("owner", "second.wav", 5, _digest(b"next!"), chunk_size=1)


def test_global_inflight_limit_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_inflight_bytes"):
        FileRelayStore(tmp_path, max_inflight_bytes=0)


def test_upload_reservations_cannot_exceed_free_disk_space(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileRelayStore(tmp_path, max_upload_bytes=8, max_inflight_bytes=16)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=4))

    with pytest.raises(RelayConflictError, match="capacity"):
        store.create_upload("owner", "too-large.wav", 5, _digest(b"large"), chunk_size=1)


def test_relay_storage_uses_private_permissions_independent_of_umask(tmp_path: Path) -> None:
    root = tmp_path / "relay"
    previous_umask = os.umask(0o022)
    try:
        store = FileRelayStore(root)
        upload = store.create_upload(
            "owner", "private.wav", 1, _digest(b"x"), chunk_size=1
        )
    finally:
        os.umask(previous_umask)

    assert root.stat().st_mode & 0o777 == 0o700
    assert store.files_dir.stat().st_mode & 0o777 == 0o700
    assert store.database_path.stat().st_mode & 0o777 == 0o600
    assert store.relay_path(upload["session_id"]).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("reconcile_entrypoint", ["restart", "expire"])
def test_cleanup_entrypoints_finish_terminal_cleanup_after_unlink_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reconcile_entrypoint: str
) -> None:
    store = FileRelayStore(tmp_path)
    upload = store.create_upload("owner", "a.wav", 3, _digest(b"abc"), chunk_size=3)
    store.append_chunk(upload["session_id"], "owner", 0, b"abc", _digest(b"abc"))

    original_unlink = Path.unlink

    def fail_relay_unlink(path: Path, *args, **kwargs) -> None:
        if path == store.relay_path(upload["session_id"]):
            raise OSError("simulated crash")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_relay_unlink)
    with pytest.raises(OSError, match="simulated crash"):
        store.cancel_upload(upload["session_id"], "owner")
    assert store.get_upload(upload["session_id"])["status"] == "cleanup_pending"
    assert store.relay_path(upload["session_id"]).exists()

    monkeypatch.setattr(Path, "unlink", original_unlink)
    if reconcile_entrypoint == "restart":
        reconciled = FileRelayStore(tmp_path)
    else:
        store.expire()
        reconciled = store
    assert reconciled.get_upload(upload["session_id"])["status"] == "cancelled"
    assert not reconciled.relay_path(upload["session_id"]).exists()


def test_relay_lifecycle_events_are_append_only_and_cover_transitions(tmp_path: Path) -> None:
    store = FileRelayStore(tmp_path)
    upload = store.create_upload("owner", "a.wav", 3, _digest(b"abc"), chunk_size=3)
    store.append_chunk(upload["session_id"], "owner", 0, b"abc", _digest(b"abc"))
    store.finalize_upload(upload["session_id"], "owner")
    store.mark_bound(upload["session_id"], "media")
    store.issue_download_grant(upload["session_id"], "worker", "lease")
    store.mark_failed(upload["session_id"], "lease")
    store.issue_download_grant(upload["session_id"], "worker", "retry-lease")
    store.mark_succeeded(upload["session_id"], "lease")

    events = store.lifecycle_events(upload["session_id"])
    assert [event["event"] for event in events] == [
        "created", "chunk_accepted", "finalized", "bound",
        "download_grant_created", "recoverable", "retry", "completed",
        "cleanup_pending", "deleted",
    ]
    assert all(event["event_id"] > 0 and event["created_at"] for event in events)
    with sqlite3.connect(store.database_path) as connection, pytest.raises(
        sqlite3.IntegrityError, match="append-only"
    ):
        connection.execute(
            "DELETE FROM relay_lifecycle_events WHERE session_id = ?",
            (upload["session_id"],),
        )

    cancelled = store.create_upload("owner", "cancel.wav", 1, _digest(b"x"), chunk_size=1)
    store.cancel_upload(cancelled["session_id"], "owner")
    assert store.lifecycle_events(cancelled["session_id"])[-1]["event"] == "cancelled"

    now = datetime(2026, 1, 1, tzinfo=UTC)
    expiring_store = FileRelayStore(
        tmp_path / "expiring", clock=lambda: now, upload_ttl_seconds=1
    )
    expired = expiring_store.create_upload(
        "owner", "expired.wav", 1, _digest(b"x"), chunk_size=1
    )
    now += timedelta(seconds=2)
    expiring_store.expire()
    assert expiring_store.lifecycle_events(expired["session_id"])[-1]["event"] == "expired"


def test_relay_store_rejects_grants_for_missing_uploads(tmp_path: Path) -> None:
    store = FileRelayStore(tmp_path)

    with store._connect() as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO relay_grants (
                token, session_id, worker_id, lease_id, expires_at, created_at
            ) VALUES ('token', 'missing', 'worker', 'lease', ?, ?)
            """,
            (datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat()),
        )


def test_download_grant_is_bound_to_worker_and_lease_then_success_cleans_up(
    tmp_path: Path,
) -> None:
    store = FileRelayStore(tmp_path)
    session = store.create_upload("owner", "a.wav", 3, _digest(b"abc"), chunk_size=3)
    store.append_chunk(session["session_id"], "owner", 0, b"abc", _digest(b"abc"))
    store.finalize_upload(session["session_id"], "owner")
    store.mark_bound(session["session_id"], "media")
    grant = store.issue_download_grant(session["session_id"], "worker-a", "lease-a")

    authorized = store.authorize_relay(grant["token"], "worker-a", "lease-a")
    with store.relay_path(str(authorized["session_id"])).open("rb") as handle:
        assert handle.read() == b"abc"
    with pytest.raises(RelayForbiddenError):
        store.authorize_relay(grant["token"], "worker-b", "lease-a")
    with pytest.raises(RelayForbiddenError):
        store.authorize_relay(grant["token"], "worker-a", "lease-b")

    store.mark_succeeded(session["session_id"], "lease-a")
    assert store.get_upload(session["session_id"])["status"] == "deleted"
    assert not store.relay_path(session["session_id"]).exists()


def test_failure_retains_until_recovery_deadline_and_local_source_is_never_deleted(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    clock = lambda: now
    store = FileRelayStore(tmp_path / "relay", clock=clock, recovery_ttl_seconds=30)
    session = store.create_upload("owner", "a.wav", 3, _digest(b"abc"), chunk_size=3)
    store.append_chunk(session["session_id"], "owner", 0, b"abc", _digest(b"abc"))
    store.finalize_upload(session["session_id"], "owner")
    store.mark_bound(session["session_id"], "media")
    grant = store.issue_download_grant(session["session_id"], "worker-a", "lease-a")
    assert grant["recovery_expires_at"] == (now + timedelta(seconds=30)).isoformat()
    now += timedelta(seconds=5)
    failed = store.mark_failed(session["session_id"], "lease-a")
    assert failed["recovery_expires_at"] == grant["recovery_expires_at"]
    authorized = store.authorize_relay(grant["token"], "worker-a", "lease-a")
    with store.relay_path(str(authorized["session_id"])).open("rb") as handle:
        assert handle.read() == b"abc"
    assert store.get_upload(session["session_id"])["status"] == "recoverable"
    now += timedelta(seconds=26)
    store.expire()
    assert not store.relay_path(session["session_id"]).exists()

    original = tmp_path / "original.wav"
    original.write_bytes(b"do not touch")
    with original.open("rb") as handle:
        assert handle.read() == b"do not touch"
    assert original.read_bytes() == b"do not touch"


def test_first_grant_near_upload_expiry_uses_earliest_deletion_deadline(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    store = FileRelayStore(
        tmp_path / "relay",
        clock=lambda: now[0],
        upload_ttl_seconds=10,
        recovery_ttl_seconds=30,
    )
    session = store.create_upload(
        "owner", "near-expiry.wav", 3, _digest(b"abc"), chunk_size=3
    )
    store.append_chunk(session["session_id"], "owner", 0, b"abc", _digest(b"abc"))
    store.finalize_upload(session["session_id"], "owner")
    store.mark_bound(session["session_id"], "media")

    now[0] += timedelta(seconds=9)
    first = store.issue_download_grant(
        session["session_id"], "worker", "lease-a"
    )
    assert first["recovery_expires_at"] == session["expires_at"]

    now[0] += timedelta(milliseconds=500)
    resigned = store.issue_download_grant(
        session["session_id"], "worker", "lease-b"
    )
    assert resigned["recovery_expires_at"] == session["expires_at"]

    now[0] += timedelta(seconds=1.5)
    assert store.expire() == [session["session_id"]]
    assert store.get_upload(session["session_id"])["status"] == "expired"
    assert not store.relay_path(session["session_id"]).exists()


@pytest.mark.parametrize("deadline", ["upload", "recovery"])
def test_expired_relay_deadline_blocks_grants_and_downloads_before_cleanup(
    tmp_path: Path, deadline: str
) -> None:
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    store = FileRelayStore(
        tmp_path / "relay",
        clock=lambda: now[0],
        upload_ttl_seconds=60 if deadline == "recovery" else 10,
        grant_ttl_seconds=60,
        recovery_ttl_seconds=10,
    )
    body = b"abc"
    session = store.create_upload(
        "owner", "expired.wav", len(body), _digest(body), chunk_size=len(body)
    )
    store.append_chunk(session["session_id"], "owner", 0, body, _digest(body))
    store.finalize_upload(session["session_id"], "owner")
    store.mark_bound(session["session_id"], "media")
    grant = store.issue_download_grant(
        session["session_id"], "worker", "lease-a"
    )
    if deadline == "recovery":
        store.mark_failed(session["session_id"], "lease-a")

    now[0] += timedelta(seconds=11)

    with pytest.raises(RelayConflictError, match="expired"):
        store.issue_download_grant(session["session_id"], "worker", "lease-b")
    with pytest.raises(RelayForbiddenError, match="expired"):
        store.authorize_relay(grant["token"], "worker", "lease-a")

    assert store.expire() == [session["session_id"]]
    assert store.get_upload(session["session_id"])["status"] == "expired"
    assert not store.relay_path(session["session_id"]).exists()


@pytest.mark.parametrize("boundary", ["past", "equal", "crossed_before_insert"])
def test_download_grant_rejects_a_nonfuture_lease_deadline_before_insert(
    tmp_path: Path, boundary: str
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store = FileRelayStore(tmp_path, clock=lambda: now)
    body = b"lease deadline"
    upload = store.create_upload(
        "owner", "source.wav", len(body), _digest(body), chunk_size=len(body)
    )
    store.append_chunk(upload["session_id"], "owner", 0, body, _digest(body))
    store.finalize_upload(upload["session_id"], "owner")
    store.mark_bound(upload["session_id"], "media")
    if boundary == "past":
        lease_expires_at = now - timedelta(microseconds=1)
    elif boundary == "equal":
        lease_expires_at = now
    else:
        lease_expires_at = now + timedelta(seconds=1)
        clock_calls = [0]

        def crossing_clock() -> datetime:
            clock_calls[0] += 1
            return now if clock_calls[0] == 1 else now + timedelta(seconds=2)

        store.clock = crossing_clock

    with pytest.raises(RelayConflictError, match="lease.*expired"):
        store.issue_download_grant(
            str(upload["session_id"]),
            "worker",
            "lease",
            lease_expires_at=lease_expires_at.isoformat(),
        )

    with sqlite3.connect(store.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM relay_grants").fetchone()[0] == 0


def test_callback_and_restart_share_recoverable_terminal_transitions(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store = FileRelayStore(tmp_path, clock=lambda: now, recovery_ttl_seconds=30)

    callback = store.create_upload("owner", "callback.wav", 3, _digest(b"abc"), chunk_size=3)
    store.append_chunk(callback["session_id"], "owner", 0, b"abc", _digest(b"abc"))
    store.finalize_upload(callback["session_id"], "owner")
    store.mark_bound(callback["session_id"], "media-callback")
    store.issue_download_grant(callback["session_id"], "worker", "lease")
    failed = store.mark_failed(callback["session_id"], "lease")
    assert failed["status"] == "recoverable"
    recovery_expires_at = failed["recovery_expires_at"]

    now += timedelta(seconds=5)
    assert store.mark_failed(callback["session_id"], "lease")["recovery_expires_at"] == recovery_expires_at
    assert store.mark_succeeded(callback["session_id"], "lease")["status"] == "deleted"

    restarted = store.create_upload("owner", "restart.wav", 3, _digest(b"xyz"), chunk_size=3)
    store.append_chunk(restarted["session_id"], "owner", 0, b"xyz", _digest(b"xyz"))
    store.finalize_upload(restarted["session_id"], "owner")
    store.mark_bound(restarted["session_id"], "media-restart")
    store.issue_download_grant(restarted["session_id"], "worker", "restart-lease")
    store.mark_failed(restarted["session_id"], "restart-lease")

    assert [upload["session_id"] for upload in store.processing_uploads()] == [
        restarted["session_id"]
    ]
    assert store.reconcile_terminal(restarted["session_id"], "completed")["status"] == "deleted"


def test_owner_isolation_idempotent_finalize_and_bound_cancel_guard(tmp_path: Path) -> None:
    store = FileRelayStore(tmp_path)
    body = b"abc"
    upload = store.create_upload("owner-a", "a.wav", 3, _digest(body), chunk_size=3)
    with pytest.raises(FileNotFoundError):
        store.append_chunk(upload["session_id"], "owner-b", 0, body, _digest(body))
    store.append_chunk(upload["session_id"], "owner-a", 0, body, _digest(body))
    first = store.finalize_upload(upload["session_id"], "owner-a")
    second = store.finalize_upload(upload["session_id"], "owner-a")
    assert first["status"] == second["status"] == "ready"
    store.mark_bound(upload["session_id"], "media-a")
    with pytest.raises(RelayConflictError, match="cannot be cancelled"):
        store.cancel_upload(upload["session_id"], "owner-a")
    assert store.relay_path(upload["session_id"]).read_bytes() == body


def test_restart_reconciles_ready_handoff_and_expired_recovery_blocks_claim(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    store = FileRelayStore(workspace / "file-relay")
    body = b"restart"
    upload = store.create_upload("owner", "a.wav", len(body), _digest(body), chunk_size=len(body))
    store.append_chunk(upload["session_id"], "owner", 0, body, _digest(body))
    store.finalize_upload(upload["session_id"], "owner")

    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    state.reconcile_relays()
    assert state.relay_store().get_upload(upload["session_id"])["status"] == "bound"
    assert state.media_store().list_media()[0]["platform"] == "local"

    state.media_store().expire_relay_session(upload["session_id"])
    assert state.media_store().media_detail(
        state.media_store().list_media()[0]["media_id"]
    )["media"]["status"] == "failed"


def test_restart_syncs_relay_expired_before_media_store_crash_window(
    tmp_path: Path,
) -> None:
    def lifecycle_snapshot(detail: dict[str, object]) -> dict[str, object]:
        media = detail["media"]
        assert isinstance(media, dict)
        return {
            "media_status": media["status"],
            "media_updated_at": media["updated_at"],
            "targets": detail["targets"],
            "stages": detail["stages"],
            "stage_history": detail["stage_history"],
        }

    now = datetime(2026, 1, 1, tzinfo=UTC)
    workspace = tmp_path / "workspace"
    relay = FileRelayStore(
        workspace / "file-relay", clock=lambda: now, upload_ttl_seconds=1
    )
    body = b"crash-window"
    upload = relay.create_upload(
        "owner", "crash.wav", len(body), _digest(body), chunk_size=len(body)
    )
    relay.append_chunk(upload["session_id"], "owner", 0, body, _digest(body))
    relay.finalize_upload(upload["session_id"], "owner")

    state = _ServerConfig(
        base_dir=make_base_dir(tmp_path),
        profile="default",
        workspace_override=str(workspace),
    )
    state._relay_store_instance = relay
    state._relay_store_workspace = workspace
    state.reconcile_relays()
    media_id = state.media_store().list_media()[0]["media_id"]

    now += timedelta(seconds=2)
    assert relay.expire() == [upload["session_id"]]
    assert relay.get_upload(upload["session_id"])["status"] == "expired"
    assert state.media_store().media_detail(media_id)["media"]["status"] == "queued"

    # Simulate a crash after the MediaStore transaction commits but before the
    # relay database records media_expiry_synced_at.
    state.media_store().expire_relay_session(upload["session_id"])
    expired_detail = state.media_store().media_detail(media_id)
    before_replay = lifecycle_snapshot(expired_detail)
    assert expired_detail["media"]["status"] == "failed"
    assert expired_detail["stages"][0]["error_code"] == "relay_expired"
    assert relay.pending_expired_media_syncs() == [upload["session_id"]]

    restarted = _ServerConfig(
        base_dir=state.base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    restarted._relay_store_instance = FileRelayStore(
        workspace / "file-relay", clock=lambda: now, upload_ttl_seconds=1
    )
    restarted._relay_store_workspace = workspace
    restarted.reconcile_relays()

    after_replay = lifecycle_snapshot(restarted.media_store().media_detail(media_id))
    assert after_replay == before_replay
    assert restarted.relay_store().pending_expired_media_syncs() == []
    assert [
        event["event"]
        for event in restarted.relay_store().lifecycle_events(upload["session_id"])
    ].count("media_expiry_synced") == 1
    restarted.reconcile_relays()
    assert lifecycle_snapshot(restarted.media_store().media_detail(media_id)) == before_replay
    assert [
        event["event"]
        for event in restarted.relay_store().lifecycle_events(upload["session_id"])
    ].count("media_expiry_synced") == 1


def test_download_requires_a_current_media_lease_even_during_recovery(tmp_path: Path) -> None:
    relay = FileRelayStore(tmp_path / "relay")
    media = MediaStore(tmp_path / "media")
    body = b"lease"
    upload = relay.create_upload("owner", "a.wav", len(body), _digest(body), chunk_size=len(body))
    relay.append_chunk(upload["session_id"], "owner", 0, body, _digest(body))
    relay.finalize_upload(upload["session_id"], "owner")
    media_item, _, _ = media.create_relay_transcribe_target(
        upload["session_id"], "a.wav", _digest(body)
    )
    relay.mark_bound(upload["session_id"], media_item["media_id"])
    media.register_worker(
        "worker", ["transcribe"], software_version="test",
        model_revisions={"transcribe": "test"}, slots={"transcribe": 1},
    )
    lease = media.claim_work("worker")
    assert lease is not None
    grant = relay.issue_download_grant(
        upload["session_id"], "worker", lease["lease_id"],
        lease_expires_at=lease["expires_at"],
    )
    authorized = relay.authorize_relay(grant["token"], "worker", lease["lease_id"])
    media.validate_relay_lease("worker", lease["lease_id"], authorized["session_id"])
    media.fail_transcribe(
        "worker", lease["lease_id"], error_code="asr_failed", message="failed", retryable=True
    )
    relay.mark_failed(upload["session_id"], lease["lease_id"])
    relay.authorize_relay(grant["token"], "worker", lease["lease_id"])
    with pytest.raises(LeaseConflictError):
        media.validate_relay_lease("worker", lease["lease_id"], upload["session_id"])

    replacement = relay.create_upload(
        "owner", "replacement.wav", len(body), _digest(body), chunk_size=len(body)
    )
    relay.append_chunk(
        replacement["session_id"], "owner", 0, body, _digest(body)
    )
    relay.finalize_upload(replacement["session_id"], "owner")
    rebound, _, reused = media.create_relay_transcribe_target(
        replacement["session_id"], "replacement.wav", _digest(body)
    )
    assert reused is True
    assert rebound["relay_session_id"] == replacement["session_id"]
    relay.mark_bound(replacement["session_id"], rebound["media_id"])
    relay.supersede_for_media(rebound["media_id"], replacement["session_id"])
    assert relay.get_upload(upload["session_id"])["status"] == "deleted"


@pytest.mark.parametrize("send_digest", [True, False])
def test_hub_upload_api_is_resumable_and_finalizes(tmp_path: Path, send_digest: bool) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    body = b"abcdef"
    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/relay/uploads",
            {
                "filename": "voice.wav",
                "total_size": len(body),
                **({"sha256": _digest(body)} if send_digest else {}),
                "chunk_size": 3,
            },
            headers=local_headers(host, port),
        )
        assert status == 201
        session_id = created["upload"]["session_id"]
        for number, chunk in enumerate((b"abc", b"def")):
            status, response, _ = request_json(
                host,
                port,
                "POST",
                f"/api/relay/uploads/{session_id}/chunks",
                {
                    "chunk_number": number,
                    "sha256": _digest(chunk),
                    "data_base64": base64.b64encode(chunk).decode("ascii"),
                },
                headers=local_headers(host, port),
            )
            assert status == 200
            assert response["upload"]["next_chunk"] == number + 1
        status, finalized, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{session_id}/finalize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 202
        assert finalized["upload"]["status"] == "bound"
        assert finalized["upload"]["final_sha256"] == _digest(body)
        assert finalized["media"]["platform"] == "local"
        assert finalized["target"]["status"] == "queued"

        status, identity, _ = request_json(
            host, port, "POST", "/api/identities",
            {"name": "Relay worker", "role": "worker"},
            headers=local_headers(host, port),
        )
        worker_id = identity["identity"]["identity_id"]
        token = identity["credential"]
        worker_headers = proxy_headers(token=token)
        del worker_headers["Origin"]
        status, _, _ = request_json(
            host, port, "POST", "/api/workers/register",
            {
                "worker_id": worker_id,
                "software_version": "test",
                "protocol_version": WORKER_PROTOCOL_VERSION,
                "capabilities": ["transcribe"],
                "model_revisions": {"transcribe": "test"},
                "slots": {"transcribe": 1},
                "mode": "remote",
            },
            headers=worker_headers,
        )
        assert status == 200
        status, claimed, _ = request_json(
            host, port, "POST", f"/api/workers/{worker_id}/leases/claim", {},
            headers=worker_headers,
        )
        assert status == 200
        lease = claimed["lease"]
        relay_token = lease["input"]["relay_token"]
        connection = HTTPConnection(host, port, timeout=10)
        try:
            download_headers = dict(worker_headers)
            download_headers["X-SoVoice-Lease"] = lease["lease_id"]
            download_headers["X-SoVoice-Relay-Grant"] = relay_token
            connection.request("GET", "/api/relay/download", headers=download_headers)
            response = connection.getresponse()
            assert response.status == 200
            assert response.read() == body
        finally:
            connection.close()
        status, _, _ = request_json(
            host, port, "POST",
            f"/api/workers/{worker_id}/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "done\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\ndone\n",
                "media_duration_seconds": 1.0,
            },
            headers=worker_headers,
        )
        assert status == 200
        assert not (workspace / "file-relay" / "files" / f"{session_id}.relay").exists()

        original = tmp_path / "worker-original.wav"
        original.write_bytes(b"worker-owned-original")
        before = original.stat()
        status, local_created, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/{worker_id}/local-files",
            {
                "file_path": str(original),
                "filename": original.name,
                "sha256": _digest(original.read_bytes()),
            },
            headers=worker_headers,
        )
        assert status == 202
        assert local_created["media"]["platform"] == "worker_local"
        status, claimed, _ = request_json(
            host, port, "POST", f"/api/workers/{worker_id}/leases/claim", {},
            headers=worker_headers,
        )
        assert status == 200
        local_lease = claimed["lease"]
        assert local_lease["input"]["url"] == original.as_uri()
        status, _, _ = request_json(
            host, port, "POST",
            f"/api/workers/{worker_id}/leases/{local_lease['lease_id']}/complete",
            {
                "main_transcript": "local done\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nlocal done\n",
                "media_duration_seconds": 1.0,
            },
            headers=worker_headers,
        )
        assert status == 200
        after = original.stat()
        assert original.read_bytes() == b"worker-owned-original"
        assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_hub_upload_capacity_conflict_is_reported_as_409(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_upload(*_args, **_kwargs):
        raise RelayConflictError("relay upload capacity is exhausted")

    monkeypatch.setattr(FileRelayStore, "create_upload", reject_upload)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, response, _ = request_json(
            host,
            port,
            "POST",
            "/api/relay/uploads",
            {
                "filename": "full.wav",
                "total_size": 1,
                "sha256": _digest(b"x"),
                "chunk_size": 1,
            },
            headers=local_headers(host, port),
        )

    assert status == 409
    assert response["error"] == "relay_capacity_exhausted"


def test_expire_relay_session_after_transcription_keeps_summary_work(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    media_store = MediaStore(workspace)
    relay = FileRelayStore(workspace / "file-relay")
    body = b"finished-upload"
    upload = relay.create_upload(
        "owner", "a.wav", len(body), _digest(body), chunk_size=len(body)
    )
    relay.append_chunk(upload["session_id"], "owner", 0, body, _digest(body))
    relay.finalize_upload(upload["session_id"], "owner")
    media, _, _ = media_store.create_relay_transcribe_target(
        upload["session_id"], "a.wav", _digest(body)
    )
    media_id = str(media["media_id"])
    relay.mark_bound(upload["session_id"], media_id)

    media_store.register_worker(
        "transcribe-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-asr"},
        slots={"transcribe": 1},
    )
    lease = media_store.claim_work("transcribe-worker")
    assert lease is not None
    media_store.complete_transcribe(
        "transcribe-worker",
        str(lease["lease_id"]),
        "第一条事实。",
        "1\n00:00:00,000 --> 00:00:01,000\n第一条事实。\n",
        media_duration_seconds=1,
    )
    application = HubApplication(
        base_dir=base_dir,
        config=load_config(base_dir),
        media_store=media_store,
    )
    application.request_summary(media_id)

    media_store.expire_relay_session(upload["session_id"])

    detail = media_store.media_detail(media_id)
    assert detail["media"]["status"] == "completed"
    stages = {str(stage["kind"]): stage for stage in detail["stages"]}
    assert str(stages["transcribe"]["status"]) == "completed"
    assert str(stages["analysis_generate"]["status"]) == "queued"
    assert not stages["analysis_generate"].get("error_code")
