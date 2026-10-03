from pathlib import Path
import sqlite3

import pytest

from sovoice import worker_runtime
from sovoice.atomic_operations import AtomicOperationStore, AtomicLeaseConflict
from sovoice.config import load_config
from sovoice.media_workflow import MediaStore
from sovoice.worker_runtime import (
    HubWorkerClient,
    LocalWorkerClient,
    process_atomic_operation,
)
from test_web_api import make_base_dir, running_server


def test_atomic_operation_uses_capable_worker_and_durable_lease(tmp_path: Path) -> None:
    store = AtomicOperationStore(tmp_path)
    operation = store.create(
        "owner", "align", b"RIFF-audio", {"text": "hello", "language": "en"}
    )
    assert (
        store.claim(
            "wrong", {"capabilities": ["transcribe"], "slots": {"transcribe": 1}}
        )
        is None
    )

    lease = store.claim(
        "worker", {"capabilities": ["align"], "slots": {"transcribe": 1}}
    )
    assert lease is not None
    assert lease["operation_id"] == operation["operation_id"]
    assert store.input_audio("worker", lease["lease_id"]) == b"RIFF-audio"

    completed = store.complete(
        "worker", lease["lease_id"], {"task": "align", "segments": []}
    )
    assert completed["status"] == "completed"
    assert (
        store.wait(operation["operation_id"], owner_id="owner")["result"]["task"]
        == "align"
    )
    with pytest.raises(AtomicLeaseConflict):
        store.fail("worker", lease["lease_id"], "late")
    assert list((tmp_path / "atomic-operations").iterdir()) == []


def test_atomic_operation_failure_is_durable(tmp_path: Path) -> None:
    store = AtomicOperationStore(tmp_path)
    operation = store.create("owner", "transcribe", b"audio", {})
    lease = store.claim(
        "worker", {"capabilities": ["transcribe"], "slots": {"transcribe": 1}}
    )
    assert lease is not None
    failed = store.fail("worker", lease["lease_id"], "Bearer secret /private/model")
    assert failed["error"] == "处理出错"
    with pytest.raises(RuntimeError, match="处理出错"):
        store.wait(operation["operation_id"], owner_id="owner")


def test_atomic_operation_accepts_file_without_materializing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "large-media.mp4"
    source.write_bytes(b"large-media")
    original_read_bytes = Path.read_bytes

    def reject_source_read(path: Path) -> bytes:
        if path == source:
            raise AssertionError("source file was materialized")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", reject_source_read)
    store = AtomicOperationStore(tmp_path / "workspace")
    operation = store.create("owner", "transcribe", source, {})
    lease = store.claim(
        "worker", {"capabilities": ["transcribe"], "slots": {"transcribe": 1}}
    )

    assert lease is not None
    assert store.input_audio("worker", lease["lease_id"]) == b"large-media"
    assert operation["status"] == "queued"


def test_atomic_operation_rejects_empty_file(tmp_path: Path) -> None:
    source = tmp_path / "empty.mp4"
    source.touch()

    with pytest.raises(ValueError, match="owner and audio are required"):
        AtomicOperationStore(tmp_path / "workspace").create(
            "owner", "transcribe", source, {}
        )


def test_local_atomic_fetch_does_not_materialize_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    store = AtomicOperationStore(workspace)
    operation = store.create("owner", "transcribe", b"large-media", {})
    client = LocalWorkerClient(MediaStore(workspace), atomic_store=store)
    client.register(
        {
            "worker_id": "worker",
            "software_version": "test",
            "capabilities": ["transcribe"],
            "model_revisions": {"transcribe": "fake"},
            "slots": {"transcribe": 1},
            "mode": "all_in_one",
        }
    )
    lease = client.claim_atomic("worker")
    assert lease is not None
    monkeypatch.setattr(
        store,
        "input_audio",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("atomic input was materialized")
        ),
    )
    destination = tmp_path / "worker.input"

    client.fetch_atomic_audio("worker", operation | lease, destination)

    assert destination.read_bytes() == b"large-media"


def test_atomic_claim_respects_registered_transcribe_slots(tmp_path: Path) -> None:
    store = AtomicOperationStore(tmp_path)
    first = store.create("owner", "align", b"first", {"text": "one"})
    second = store.create("owner", "transcribe", b"second", {})
    worker = {
        "capabilities": ["align", "transcribe"],
        "slots": {"transcribe": 1},
    }

    first_lease = store.claim("worker", worker)
    assert first_lease is not None
    assert store.claim("worker", worker) is None
    assert (
        store.claim(
            "zero-slot",
            {"capabilities": ["transcribe"], "slots": {"transcribe": 0}},
        )
        is None
    )

    store.complete("worker", first_lease["lease_id"], {"task": "align"})
    second_lease = store.claim("worker", worker)
    assert second_lease is not None
    assert {first_lease["operation_id"], second_lease["operation_id"]} == {
        first["operation_id"],
        second["operation_id"],
    }


def test_atomic_create_removes_input_when_database_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AtomicOperationStore(tmp_path)

    def fail_connect() -> sqlite3.Connection:
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(store, "_connect", fail_connect)
    with pytest.raises(sqlite3.OperationalError, match="database unavailable"):
        store.create("owner", "transcribe", b"audio", {})
    assert list(store.root.iterdir()) == []


def test_atomic_create_removes_partially_written_input_when_file_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AtomicOperationStore(tmp_path)

    def partially_write_then_fail(path: Path, data: bytes) -> int:
        with path.open("wb") as output:
            output.write(data[:1])
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", partially_write_then_fail)
    with pytest.raises(OSError, match="disk full"):
        store.create("owner", "transcribe", b"audio", {})
    assert list(store.root.iterdir()) == []


def test_atomic_terminal_input_cleanup_retries_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AtomicOperationStore(tmp_path)
    operation = store.create("owner", "transcribe", b"audio", {})
    lease = store.claim(
        "worker", {"capabilities": ["transcribe"], "slots": {"transcribe": 1}}
    )
    assert lease is not None
    original_unlink = Path.unlink
    failed_once = False

    def fail_once(path: Path, missing_ok: bool = False) -> None:
        nonlocal failed_once
        if path.parent == store.root and not failed_once:
            failed_once = True
            raise OSError("temporary cleanup failure")
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_once)
    completed = store.complete("worker", lease["lease_id"], {"task": "transcribe"})
    assert completed["cleanup_pending"] is True

    recovered = AtomicOperationStore(tmp_path)
    assert (
        recovered.get(operation["operation_id"], owner_id="owner")["cleanup_pending"]
        is False
    )


def test_local_fake_worker_executes_atomic_alignment(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    config = load_config(base_dir)
    config.workspace_dir = str(workspace)
    config.asr.backend = "fake"
    store = AtomicOperationStore(workspace)
    client = LocalWorkerClient(MediaStore(workspace), atomic_store=store)
    descriptor = {
        "worker_id": "fake-worker",
        "software_version": "test",
        "capabilities": ["transcribe", "align"],
        "model_revisions": {"transcribe": "fake", "align": "fake"},
        "slots": {"transcribe": 1},
        "mode": "all_in_one",
    }
    client.register(descriptor)
    operation = store.create("owner", "align", b"audio", {"text": "hello world"})
    lease = client.claim_atomic("fake-worker")
    assert lease is not None

    process_atomic_operation(client, config, base_dir, "fake-worker", lease)

    result = store.wait(operation["operation_id"], owner_id="owner")["result"]
    assert result["task"] == "align"
    assert result["fake"] is True


def test_remote_worker_atomic_protocol_recovers_active_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        client = HubWorkerClient(f"http://{host}:{port}")
        descriptor = {
            "worker_id": "local-worker",
            "software_version": "test",
            "capabilities": ["transcribe", "align"],
            "model_revisions": {"transcribe": "fake", "align": "fake"},
            "slots": {"transcribe": 1},
            "mode": "remote",
        }
        client.register(descriptor)
        store = AtomicOperationStore(workspace)
        operation = store.create("owner", "align", b"remote-audio", {"text": "hello"})
        lease = client.claim_atomic("local-worker")
        assert lease is not None
        monkeypatch.setattr(
            AtomicOperationStore,
            "input_audio",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("atomic input was materialized")
            ),
        )
        destination = tmp_path / "relayed.audio"
        client.fetch_atomic_audio("local-worker", lease, destination)
        assert destination.read_bytes() == b"remote-audio"

        registration = client.register(descriptor)
        assert [item["lease_id"] for item in registration["atomic_leases"]] == [
            lease["lease_id"]
        ]
        client.heartbeat_recovered(
            "local-worker",
            {
                "atomic": [lease["lease_id"]],
                "media": [],
                "voice_profile": [],
                "voice_generation": [],
            },
        )
        client.complete_atomic("local-worker", lease, {"task": "align", "segments": []})
        assert (
            store.wait(operation["operation_id"], owner_id="owner")["status"]
            == "completed"
        )


def test_remote_atomic_fetch_streams_response_to_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[int] = []

    class FakeResponse:
        headers = {"Content-Length": "6"}

        def __init__(self) -> None:
            self.chunks = [b"abc", b"def", b""]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size: int = -1) -> bytes:
            reads.append(size)
            return self.chunks.pop(0)

    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_args, **_kwargs: FakeResponse())
    destination = tmp_path / "atomic.input"

    HubWorkerClient("http://hub.test").fetch_atomic_audio(
        "worker",
        {"operation_id": "operation", "lease_id": "lease"},
        destination,
    )

    assert destination.read_bytes() == b"abcdef"
    assert reads == [1024 * 1024, 1024 * 1024, 1024 * 1024]
