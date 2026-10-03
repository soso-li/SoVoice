from __future__ import annotations

import base64
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sqlite3
import struct
from threading import Event, Thread
import time
from types import SimpleNamespace
from typing import Iterator

import pytest

from sovoice import realtime_tts as realtime_tts_module
from sovoice import web as web_module
from sovoice.access_control import LOCAL_USER_ID
from sovoice.config import AppConfig
from sovoice.cosyvoice3_realtime import COSYVOICE3_REALTIME_REVISION
from sovoice.media_workflow import MediaStore
from sovoice.pipeline import Pipeline
from sovoice.realtime_tts import RealtimeTTSStore
from sovoice.worker_runtime import (
    HubWorkerClient,
    LocalWorkerClient,
    build_worker_descriptor,
    run_worker_loop,
)
from sovoice.voice_studio import fake_voice_generation_result
from sovoice.voice_studio_catalog import SPEEDS
from sovoice.web import _ServerConfig, _WebRequestHandler
from test_access_control_api import local_headers, request_json
from test_voice_studio import _ready_profile
from test_web_api import make_base_dir, running_server


REALTIME_TTS_CAPABILITY = "realtime_tts"
REALTIME_TTS_REVISION = "fake-realtime-tts-v1"


@contextmanager
def _running_server_with_state(
    base_dir: Path, workspace: Path
) -> Iterator[tuple[str, int, _ServerConfig]]:
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), _WebRequestHandler)
    setattr(server, "web_state", state)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield str(host), int(port), state
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _register_realtime_tts_worker(
    host: str, port: int, worker_id: str = "tts-worker"
) -> None:
    status, payload, _ = request_json(
        host,
        port,
        "POST",
        "/api/workers/register",
        {
            "worker_id": worker_id,
            "software_version": "test-worker-1.0",
            "capabilities": [REALTIME_TTS_CAPABILITY],
            "model_revisions": {REALTIME_TTS_CAPABILITY: REALTIME_TTS_REVISION},
            "slots": {REALTIME_TTS_CAPABILITY: 1},
            "mode": "remote",
        },
    )
    assert status == 200, payload


def _realtime_request(profile_id: str, **overrides: object) -> dict[str, object]:
    return {
        "worker_id": "tts-worker",
        "profile_id": profile_id,
        "text": "API costs $12.50",
        "language_mode": "en",
        "dictionary_revision": "0",
        "style": "storytelling",
        "speed": "slow",
        "seed": 23,
        "allow_unverified_language": False,
        **overrides,
    }


def _worker_json(
    host: str,
    port: int,
    path: str,
    payload: dict[str, object],
) -> tuple[int, dict[str, object], dict[str, str]]:
    return request_json(host, port, "POST", path, payload)


def _start_success_worker(
    host: str,
    port: int,
    *,
    expected_spoken_text: str,
    chunks: list[bytes],
    observed: dict[str, object] | None = None,
) -> Thread:
    def worker() -> None:
        operation: dict[str, object] | None = None
        deadline = time.monotonic() + 5
        while operation is None and time.monotonic() < deadline:
            status, claimed, _ = _worker_json(
                host,
                port,
                "/api/workers/tts-worker/realtime-tts/claim",
                {},
            )
            assert status == 200, claimed
            candidate = claimed.get("operation")
            operation = candidate if isinstance(candidate, dict) else None
            if operation is None:
                time.sleep(0.01)
        assert operation is not None
        if observed is not None:
            observed.update(operation)
        snapshot = operation["snapshot"]
        assert isinstance(snapshot, dict)
        assert snapshot["spoken_text"] == expected_spoken_text
        generation_id = str(operation["generation_id"])
        lease_id = str(operation["lease_id"])
        for chunk in chunks:
            status, response, _ = _worker_json(
                host,
                port,
                f"/api/workers/tts-worker/realtime-tts/{generation_id}/chunks",
                {
                    "lease_id": lease_id,
                    "audio_base64": base64.b64encode(chunk).decode("ascii"),
                },
            )
            assert status == 200, response
        status, response, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation_id}/complete",
            {"lease_id": lease_id},
        )
        assert status == 200, response

    thread = Thread(target=worker, daemon=True)
    thread.start()
    return thread


def test_realtime_tts_streams_pcm_independent_of_http_reads_and_records_audit(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    chunks = [b"\x01\x02", b"\x03\x04\x05\x06", b"\x07\x08"]
    observed: dict[str, object] = {}

    with running_server(base_dir, workspace) as (host, port):
        _register_realtime_tts_worker(host, port)
        worker = _start_success_worker(
            host,
            port,
            expected_spoken_text=("A P I costs twelve dollars and fifty cents"),
            chunks=chunks,
            observed=observed,
        )
        connection = HTTPConnection(host, port, timeout=10)
        body = json.dumps(_realtime_request(str(profile["profile_id"]))).encode()
        connection.request(
            "POST",
            "/api/voice/realtime-generations",
            body=body,
            headers={
                "Content-Type": "application/json",
                **local_headers(host, port),
            },
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type") == (
            "audio/pcm;rate=24000;channels=1;format=s16le"
        )
        assert response.getheader("X-Audio-Sample-Rate") == "24000"
        assert response.getheader("X-Audio-Channels") == "1"
        assert response.getheader("X-Audio-Sample-Format") == "pcm_s16le"
        assert response.getheader("X-Accel-Buffering") == "no"
        generation_id = response.getheader("X-SoVoice-Generation-ID")
        assert generation_id
        reads = []
        while data := response.read(3):
            reads.append(data)
        connection.close()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert b"".join(reads) == b"".join(chunks)
        assert [len(item) for item in reads] != [len(item) for item in chunks]

        status, audit, _ = request_json(
            host,
            port,
            "GET",
            f"/api/voice/realtime-generations/{generation_id}",
            headers=local_headers(host, port),
        )
        assert status == 200, audit

    generation = audit["generation"]
    assert generation["status"] == "completed"
    assert generation["audio_persisted"] is False
    assert generation["bytes_streamed"] == sum(map(len, chunks))
    assert generation["snapshot"]["original_text"] == "API costs $12.50"
    assert generation["snapshot"]["spoken_text"] == (
        "A P I costs twelve dollars and fifty cents"
    )
    assert generation["snapshot"]["language_mode"] == "en"
    assert generation["snapshot"]["dictionary_revision"] == "0"
    assert generation["snapshot"]["style"]["preset"] == "storytelling"
    assert generation["snapshot"]["speed"]["preset"] == "slow"
    assert generation["snapshot"]["speed"]["multiplier"] == SPEEDS["slow"][1]
    assert generation["snapshot"]["seed"] == 23
    assert generation["snapshot"]["backend"] == "fake-realtime-tts"
    assert generation["snapshot"]["backend_version"] == REALTIME_TTS_REVISION
    assert "audio" not in generation
    assert observed["generation_id"] == generation_id

    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        row = connection.execute(
            """
            SELECT created_at, inference_started_at, completed_at
            FROM realtime_tts_generations WHERE generation_id = ?
            """,
            (generation_id,),
        ).fetchone()
        offline_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'voice_generations'"
        ).fetchone()
        offline_count = (
            connection.execute("SELECT COUNT(*) FROM voice_generations").fetchone()[0]
            if offline_table is not None
            else 0
        )
    assert row is not None
    assert row[0] <= row[1] <= row[2]
    assert offline_count == 0


def test_cosyvoice_worker_fetches_reference_by_active_lease(
    tmp_path: Path, monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    profile_id = str(profile["profile_id"])
    monkeypatch.setattr(
        realtime_tts_module,
        "cosyvoice3_realtime_contract_supported",
        lambda: True,
    )

    with _running_server_with_state(base_dir, workspace) as (host, port, state):
        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            {
                "worker_id": "tts-worker",
                "software_version": "test-worker-1.0",
                "capabilities": [REALTIME_TTS_CAPABILITY],
                "model_revisions": {
                    REALTIME_TTS_CAPABILITY: COSYVOICE3_REALTIME_REVISION
                },
                "slots": {REALTIME_TTS_CAPABILITY: 1},
                "mode": "remote",
            },
        )
        assert status == 200, registered
        request = _realtime_request(profile_id, speed="normal")
        request["style_instruction"] = None
        generation = state.realtime_tts_store().create(
            owner_id=LOCAL_USER_ID, **request
        )
        status, claimed, _ = _worker_json(
            host,
            port,
            "/api/workers/tts-worker/realtime-tts/claim",
            {},
        )
        assert status == 200, claimed
        operation = claimed["operation"]
        assert isinstance(operation, dict)

        connection = HTTPConnection(host, port, timeout=5)
        connection.request(
            "GET",
            f"/api/workers/tts-worker/realtime-tts/{operation['generation_id']}"
            f"/reference/{operation['lease_id']}",
        )
        response = connection.getresponse()
        reference = response.read()
        connection.close()

        assert response.status == 200
        assert reference == (
            workspace
            / "voice-studio"
            / "profiles"
            / profile_id
            / "reference.wav"
        ).read_bytes()
        failed = state.realtime_tts_store().fail(
            "tts-worker",
            str(generation["generation_id"]),
            str(operation["lease_id"]),
            "Bearer secret /private/model",
        )
        assert failed["error_message"] == "处理出错"


@pytest.mark.parametrize("speed", list(SPEEDS))
def test_cosyvoice_speed_presets_are_never_admitted_until_all_are_supported(
    tmp_path: Path, speed: str
) -> None:
    _, profile = _ready_profile(tmp_path, LOCAL_USER_ID)
    MediaStore(tmp_path).register_worker(
        "tts-worker",
        [REALTIME_TTS_CAPABILITY],
        software_version="test-worker-1.0",
        model_revisions={
            REALTIME_TTS_CAPABILITY: COSYVOICE3_REALTIME_REVISION
        },
        slots={REALTIME_TTS_CAPABILITY: 1},
        mode="remote",
    )
    store = RealtimeTTSStore(tmp_path)
    request = _realtime_request(str(profile["profile_id"]), speed=speed)
    request["style_instruction"] = None

    with pytest.raises(realtime_tts_module.RealtimeTTSBusyError):
        store.create(owner_id=LOCAL_USER_ID, **request)


def test_npm_realtime_tts_fixture_disables_proxy_buffering() -> None:
    fixture = Path("deploy/nginx-proxy-manager/realtime-tts.conf").read_text(
        encoding="utf-8"
    )
    assert "proxy_buffering off;" in fixture
    assert "proxy_cache off;" in fixture
    assert "proxy_read_timeout 3600s;" in fixture
    assert "X-Accel-Buffering" in fixture


def test_realtime_tts_rejects_partial_pcm_sample_without_buffering(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)

    with _running_server_with_state(base_dir, workspace) as (host, port, state):
        _register_realtime_tts_worker(host, port)
        result: dict[str, object] = {}

        def client() -> None:
            connection = HTTPConnection(host, port, timeout=10)
            connection.request(
                "POST",
                "/api/voice/realtime-generations",
                body=json.dumps(_realtime_request(str(profile["profile_id"]))).encode(),
                headers={
                    "Content-Type": "application/json",
                    **local_headers(host, port),
                },
            )
            response = connection.getresponse()
            result["status"] = response.status
            result["audio"] = response.read()
            connection.close()

        request = Thread(target=client, daemon=True)
        request.start()
        operation = None
        while operation is None:
            status, payload, _ = _worker_json(
                host, port, "/api/workers/tts-worker/realtime-tts/claim", {}
            )
            assert status == 200, payload
            operation = payload.get("operation")
            if operation is None:
                time.sleep(0.01)
        assert isinstance(operation, dict)
        generation_id = str(operation["generation_id"])
        lease_id = str(operation["lease_id"])

        status, rejected, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation_id}/chunks",
            {"lease_id": lease_id, "audio_base64": base64.b64encode(b"\0").decode()},
        )
        assert status == 400, rejected
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            streamed = connection.execute(
                "SELECT bytes_streamed FROM realtime_tts_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()[0]
        assert streamed == 0
        assert state.realtime_tts_store().buffered_bytes(generation_id) == 0

        status, accepted, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation_id}/chunks",
            {"lease_id": lease_id, "audio_base64": base64.b64encode(b"\0\0").decode()},
        )
        assert status == 200, accepted
        status, completed, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation_id}/complete",
            {"lease_id": lease_id},
        )
        assert status == 200, completed
        request.join(timeout=5)
        assert result == {"status": 200, "audio": b"\0\0"}


def test_realtime_tts_restart_cancels_interrupted_generation(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    original = RealtimeTTSStore(workspace)
    now = "2026-07-13T00:00:00+00:00"
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        connection.execute(
            """
            INSERT INTO realtime_tts_generations(
                generation_id, owner_id, worker_id, lease_id,
                profile_audit_identity, status, snapshot_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'processing', '{}', ?, ?)
            """,
            ("interrupted", LOCAL_USER_ID, "tts-worker", "lease", "voice", now, now),
        )

    restarted = RealtimeTTSStore(workspace)
    generation = restarted.get(LOCAL_USER_ID, "interrupted")
    assert generation["status"] == "canceled"
    assert generation["error_message"] == (
        "Hub restarted before realtime TTS completed"
    )
    assert generation["completed_at"]
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        active = connection.execute(
            """
            SELECT COUNT(*) FROM realtime_tts_generations
            WHERE worker_id = 'tts-worker' AND status IN ('reserved', 'processing')
            """
        ).fetchone()[0]
    assert active == 0
    assert original.buffered_bytes("interrupted") == 0


def test_realtime_tts_record_delete_is_owner_scoped_and_rejects_active(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)

    with _running_server_with_state(base_dir, workspace) as (host, port, state):
        _register_realtime_tts_worker(host, port)
        store = state.realtime_tts_store()

        def create_generation(*, complete: bool) -> dict[str, object]:
            generation = store.create(
                owner_id=LOCAL_USER_ID,
                worker_id="tts-worker",
                profile_id=str(profile["profile_id"]),
                text="delete this complete input",
                language_mode="en",
                dictionary_revision="0",
                style="neutral",
                style_instruction=None,
                speed="normal",
                seed=4,
                allow_unverified_language=False,
            )
            if complete:
                operation = store.claim("tts-worker")
                assert operation is not None
                store.push_chunk(
                    "tts-worker",
                    generation["generation_id"],
                    operation["lease_id"],
                    b"\0\0",
                )
                store.complete(
                    "tts-worker",
                    generation["generation_id"],
                    operation["lease_id"],
                )
            return generation

        completed = create_generation(complete=True)
        completed_id = str(completed["generation_id"])
        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/realtime-generations/{completed_id}",
            headers=local_headers(host, port),
        )
        assert status == 200, deleted
        assert deleted["deletion"]["generation_id"] == completed_id
        assert store.buffered_bytes(completed_id) == 0
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            assert (
                connection.execute(
                    "SELECT 1 FROM realtime_tts_generations WHERE generation_id = ?",
                    (completed_id,),
                ).fetchone()
                is None
            )
        assert not list(workspace.rglob("*realtime*tts*"))

        status, missing, _ = request_json(
            host,
            port,
            "DELETE",
            "/api/voice/realtime-generations/missing",
            headers=local_headers(host, port),
        )
        assert status == 404, missing

        active = create_generation(complete=False)
        active_id = str(active["generation_id"])
        status, conflict, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/realtime-generations/{active_id}",
            headers=local_headers(host, port),
        )
        assert status == 409, conflict
        assert conflict["error"] == "realtime_tts_generation_active"
        store.fail_generation(active_id, "test cleanup")

        protected = create_generation(complete=True)
        protected_id = str(protected["generation_id"])
        _, credential = state.access_store().create_identity("Other owner", "user")
        status, hidden, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/realtime-generations/{protected_id}",
            headers={
                "Authorization": f"Bearer {credential}",
                **local_headers(host, port),
            },
        )
        assert status == 404, hidden
        assert store.get(LOCAL_USER_ID, protected_id)["status"] == "completed"


def test_realtime_tts_buffer_limit_fails_closed_and_releases_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    monkeypatch.setattr(realtime_tts_module, "REALTIME_TTS_MAX_BUFFERED_BYTES", 2)
    with _running_server_with_state(base_dir, workspace) as (host, port, state):
        _register_realtime_tts_worker(host, port)
        store = state.realtime_tts_store()
        generation = store.create(
            owner_id=LOCAL_USER_ID,
            worker_id="tts-worker",
            profile_id=str(profile["profile_id"]),
            text="bounded buffer",
            language_mode="en",
            dictionary_revision="0",
            style="neutral",
            style_instruction=None,
            speed="normal",
            seed=1,
            allow_unverified_language=False,
        )
        operation = store.claim("tts-worker")
        assert operation is not None
        status, accepted, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation['generation_id']}/chunks",
            {
                "lease_id": operation["lease_id"],
                "audio_base64": base64.b64encode(b"\0\0").decode(),
            },
        )
        assert status == 200, accepted
        status, rejected, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation['generation_id']}/chunks",
            {
                "lease_id": operation["lease_id"],
                "audio_base64": base64.b64encode(b"\1\0").decode(),
            },
        )
        assert status == 409, rejected
        assert rejected["error"] == "realtime_tts_failed"
        assert "buffer limit" in rejected["detail"]

        failed = store.get(LOCAL_USER_ID, generation["generation_id"])
        assert failed["status"] == "failed"
        assert failed["bytes_streamed"] == 2
        assert store.buffered_bytes(generation["generation_id"]) == 0
        replacement = store.create(
            owner_id=LOCAL_USER_ID,
            worker_id="tts-worker",
            profile_id=str(profile["profile_id"]),
            text="slot is reusable",
            language_mode="en",
            dictionary_revision="0",
            style="neutral",
            style_instruction=None,
            speed="normal",
            seed=2,
            allow_unverified_language=False,
        )
        assert replacement["status"] == "reserved"


def test_realtime_tts_reserves_during_offline_checkpoint_then_runs(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)

    with _running_server_with_state(base_dir, workspace) as (host, port, state):
        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            {
                "worker_id": "tts-worker",
                "software_version": "test-worker-1.0",
                "capabilities": ["offline_tts", REALTIME_TTS_CAPABILITY],
                "model_revisions": {
                    "offline_tts": "fake-tts-v1",
                    REALTIME_TTS_CAPABILITY: REALTIME_TTS_REVISION,
                },
                "slots": {"offline_tts": 1, REALTIME_TTS_CAPABILITY: 1},
                "mode": "all_in_one",
            },
        )
        assert status == 200, registered
        studio = state.voice_studio()
        state.realtime_tts_store()
        offline = studio.create_generation(
            owner_id=LOCAL_USER_ID,
            profile_id=str(profile["profile_id"]),
            text="Offline checkpoint",
        )
        worker = state.media_store().list_workers()[0]
        offline_lease = studio.claim_generation("tts-worker", worker)
        assert offline_lease is not None
        state.media_store().heartbeat_worker(
            "tts-worker",
            [],
            slots={"offline_tts": 0, REALTIME_TTS_CAPABILITY: 0},
        )

        response: dict[str, object] = {}

        def request_realtime() -> None:
            connection = HTTPConnection(host, port, timeout=10)
            connection.request(
                "POST",
                "/api/voice/realtime-generations",
                body=json.dumps(
                    _realtime_request(str(profile["profile_id"]))
                ).encode(),
                headers={
                    "Content-Type": "application/json",
                    **local_headers(host, port),
                },
            )
            result = connection.getresponse()
            response["status"] = result.status
            response["audio"] = result.read()
            connection.close()

        requester = Thread(target=request_realtime, daemon=True)
        requester.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with sqlite3.connect(workspace / "media.sqlite3") as connection:
                reserved = connection.execute(
                    "SELECT status FROM realtime_tts_generations"
                ).fetchone()
            if reserved == ("reserved",):
                break
            time.sleep(0.01)
        assert reserved == ("reserved",)

        status, busy, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/realtime-generations",
            _realtime_request(str(profile["profile_id"])),
            headers=local_headers(host, port),
        )
        assert status == 429, busy

        studio.complete_generation(
            "tts-worker",
            str(offline_lease["lease_id"]),
            fake_voice_generation_result(offline_lease),
        )
        client = LocalWorkerClient(
            store=state.media_store(),
            realtime_store=state.realtime_store(),
            voice_studio=studio,
            realtime_tts_store=state.realtime_tts_store(),
        )
        claim = client.claim_realtime_top_tier("tts-worker")
        assert claim is not None
        assert claim["kind"] == REALTIME_TTS_CAPABILITY
        client.push_realtime_tts_chunk("tts-worker", claim["operation"], b"\0\0")
        client.complete_realtime_tts("tts-worker", claim["operation"])
        requester.join(timeout=5)

        assert response == {"status": 200, "audio": b"\0\0"}
        assert studio.get_generation(
            LOCAL_USER_ID, str(offline["generation_id"])
        )["status"] == "completed"


def test_realtime_tts_reservation_is_capped_at_one_per_worker(tmp_path: Path) -> None:
    _, profile = _ready_profile(tmp_path, LOCAL_USER_ID)
    MediaStore(tmp_path).register_worker(
        "tts-worker",
        [REALTIME_TTS_CAPABILITY],
        software_version="test-worker-1.0",
        model_revisions={REALTIME_TTS_CAPABILITY: REALTIME_TTS_REVISION},
        slots={REALTIME_TTS_CAPABILITY: 2},
        mode="remote",
    )
    store = RealtimeTTSStore(tmp_path)
    request = _realtime_request(str(profile["profile_id"]))
    request["style_instruction"] = None
    first = store.create(owner_id=LOCAL_USER_ID, **request)

    assert first["status"] == "reserved"
    with pytest.raises(realtime_tts_module.RealtimeTTSBusyError):
        store.create(owner_id=LOCAL_USER_ID, **request)


def test_realtime_tts_reservation_requires_registered_capacity(tmp_path: Path) -> None:
    _, profile = _ready_profile(tmp_path, LOCAL_USER_ID)
    MediaStore(tmp_path).register_worker(
        "tts-worker",
        [REALTIME_TTS_CAPABILITY],
        software_version="test-worker-1.0",
        model_revisions={REALTIME_TTS_CAPABILITY: REALTIME_TTS_REVISION},
        slots={REALTIME_TTS_CAPABILITY: 0},
        mode="remote",
    )
    store = RealtimeTTSStore(tmp_path)
    request = _realtime_request(str(profile["profile_id"]))
    request["style_instruction"] = None

    with pytest.raises(realtime_tts_module.RealtimeTTSBusyError):
        store.create(owner_id=LOCAL_USER_ID, **request)


def test_realtime_tts_busy_is_429_before_record_and_never_falls_back_offline(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    claimed = Event()
    release = Event()

    def blocking_worker(host: str, port: int) -> None:
        operation: dict[str, object] | None = None
        while operation is None:
            status, payload, _ = _worker_json(
                host,
                port,
                "/api/workers/tts-worker/realtime-tts/claim",
                {},
            )
            assert status == 200, payload
            candidate = payload.get("operation")
            operation = candidate if isinstance(candidate, dict) else None
            if operation is None:
                time.sleep(0.01)
        generation_id = str(operation["generation_id"])
        lease_id = str(operation["lease_id"])
        status, payload, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation_id}/chunks",
            {
                "lease_id": lease_id,
                "audio_base64": base64.b64encode(b"\0\0").decode("ascii"),
            },
        )
        assert status == 200, payload
        claimed.set()
        assert release.wait(5)
        status, payload, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation_id}/complete",
            {"lease_id": lease_id},
        )
        assert status == 200, payload

    with running_server(base_dir, workspace) as (host, port):
        _register_realtime_tts_worker(host, port)
        worker = Thread(target=blocking_worker, args=(host, port), daemon=True)
        worker.start()
        first_result: dict[str, object] = {}

        def first_client() -> None:
            connection = HTTPConnection(host, port, timeout=10)
            connection.request(
                "POST",
                "/api/voice/realtime-generations",
                body=json.dumps(_realtime_request(str(profile["profile_id"]))).encode(),
                headers={
                    "Content-Type": "application/json",
                    **local_headers(host, port),
                },
            )
            response = connection.getresponse()
            first_result["status"] = response.status
            first_result["audio"] = response.read()
            connection.close()

        first = Thread(target=first_client, daemon=True)
        first.start()
        assert claimed.wait(5)

        status, busy, headers = request_json(
            host,
            port,
            "POST",
            "/api/voice/realtime-generations",
            _realtime_request(str(profile["profile_id"])),
            headers=local_headers(host, port),
        )
        assert status == 429, busy
        assert busy["error"] == "worker_busy"
        assert headers["retry-after"] == "3"
        auto_request = _realtime_request(str(profile["profile_id"]))
        del auto_request["worker_id"]
        status, auto_busy, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/realtime-generations",
            auto_request,
            headers=local_headers(host, port),
        )
        assert status == 429, auto_busy
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            realtime_count = connection.execute(
                "SELECT COUNT(*) FROM realtime_tts_generations"
            ).fetchone()[0]
            usage_count = connection.execute(
                "SELECT COUNT(*) FROM voice_profile_usage_audits"
            ).fetchone()[0]
            busy_access = connection.execute(
                """
                SELECT occurred_at, identity_id, capability, target_worker, outcome
                FROM client_access_log WHERE outcome = 'worker_busy'
                ORDER BY event_id
                """
            ).fetchall()
            offline_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'voice_generations'"
            ).fetchone()
        assert realtime_count == 1
        assert usage_count == 1
        assert [row[3] for row in busy_access] == ["tts-worker", "auto"]
        assert all(row[0] for row in busy_access)
        assert busy_access[0][1:] == (
            LOCAL_USER_ID,
            REALTIME_TTS_CAPABILITY,
            "tts-worker",
            "worker_busy",
        )
        assert offline_table is None

        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/realtime-generations",
            _realtime_request(str(profile["profile_id"]), persist_audio=True),
            headers=local_headers(host, port),
        )
        assert status == 400, rejected
        assert "unsupported realtime TTS fields" in rejected["detail"]
        release.set()
        first.join(timeout=5)
        worker.join(timeout=5)
        assert first_result == {"status": 200, "audio": b"\0\0"}


def test_realtime_tts_unverified_language_requires_explicit_permission(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)

    with running_server(base_dir, workspace) as (host, port):
        _register_realtime_tts_worker(host, port)
        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/realtime-generations",
            _realtime_request(
                str(profile["profile_id"]),
                text="こんにちは",
                language_mode="auto",
            ),
            headers=local_headers(host, port),
        )
        assert status == 400, rejected
        assert rejected["error"] == "unverified_language"
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM realtime_tts_generations"
                ).fetchone()[0]
                == 0
            )

        observed: dict[str, object] = {}
        worker = _start_success_worker(
            host,
            port,
            expected_spoken_text="こんにちは",
            chunks=[b"\0\0"],
            observed=observed,
        )
        connection = HTTPConnection(host, port, timeout=10)
        connection.request(
            "POST",
            "/api/voice/realtime-generations",
            body=json.dumps(
                _realtime_request(
                    str(profile["profile_id"]),
                    text="こんにちは",
                    language_mode="auto",
                    allow_unverified_language=True,
                )
            ).encode(),
            headers={
                "Content-Type": "application/json",
                **local_headers(host, port),
            },
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b"\0\0"
        connection.close()
        worker.join(timeout=5)

    snapshot = observed["snapshot"]
    assert isinstance(snapshot, dict)
    assert snapshot["detected_language"] == "unverified"
    assert snapshot["language_verified"] is False
    assert snapshot["allow_unverified_language"] is True
    assert snapshot["spoken_text"] == "こんにちは"


def test_realtime_tts_failure_is_audited_without_audio(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    generation_id: list[str] = []

    def failing_worker(host: str, port: int) -> None:
        operation = None
        while operation is None:
            status, payload, _ = _worker_json(
                host,
                port,
                "/api/workers/tts-worker/realtime-tts/claim",
                {},
            )
            assert status == 200, payload
            operation = payload.get("operation")
            if operation is None:
                time.sleep(0.01)
        assert isinstance(operation, dict)
        generation_id.append(str(operation["generation_id"]))
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            row = connection.execute(
                "SELECT status, inference_started_at FROM realtime_tts_generations WHERE generation_id = ?",
                (generation_id[0],),
            ).fetchone()
        assert row is not None and row[0] == "processing" and row[1]
        status, payload, _ = _worker_json(
            host,
            port,
            f"/api/workers/tts-worker/realtime-tts/{generation_id[0]}/fail",
            {
                "lease_id": operation["lease_id"],
                "message": "model unavailable",
            },
        )
        assert status == 200, payload

    with running_server(base_dir, workspace) as (host, port):
        _register_realtime_tts_worker(host, port)
        worker = Thread(target=failing_worker, args=(host, port), daemon=True)
        worker.start()
        status, failed, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/realtime-generations",
            _realtime_request(str(profile["profile_id"])),
            headers=local_headers(host, port),
        )
        assert status == 502, failed
        assert failed["error"] == "realtime_tts_failed"
        worker.join(timeout=5)
        status, audit, _ = request_json(
            host,
            port,
            "GET",
            f"/api/voice/realtime-generations/{generation_id[0]}",
            headers=local_headers(host, port),
        )
        assert status == 200
    assert audit["generation"]["status"] == "failed"
    assert audit["generation"]["bytes_streamed"] == 0
    assert audit["generation"]["audio_persisted"] is False


def test_realtime_tts_first_chunk_timeout_is_failed_and_releases_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_module, "REALTIME_TTS_FIRST_CHUNK_TIMEOUT_SECONDS", 0.2)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)

    with running_server(base_dir, workspace) as (host, port):
        _register_realtime_tts_worker(host, port)
        status, timed_out, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/realtime-generations",
            _realtime_request(str(profile["profile_id"])),
            headers=local_headers(host, port),
        )
        assert status == 504, timed_out
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            generation = connection.execute(
                """
                SELECT generation_id, status, error_message
                FROM realtime_tts_generations ORDER BY created_at DESC LIMIT 1
                """
            ).fetchone()
            active = connection.execute(
                """
                SELECT COUNT(*) FROM realtime_tts_generations
                WHERE status IN ('reserved', 'processing')
                """
            ).fetchone()[0]
        assert generation is not None
        assert generation[1] == "failed"
        assert "did not produce audio in time" in generation[2]
        assert active == 0
        assert not list(workspace.rglob("*realtime*tts*"))

        replacement = _start_success_worker(
            host,
            port,
            expected_spoken_text="A P I costs twelve dollars and fifty cents",
            chunks=[b"\0\0"],
        )
        connection = HTTPConnection(host, port, timeout=5)
        connection.request(
            "POST",
            "/api/voice/realtime-generations",
            body=json.dumps(_realtime_request(str(profile["profile_id"]))).encode(),
            headers={"Content-Type": "application/json", **local_headers(host, port)},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b"\0\0"
        connection.close()
        replacement.join(timeout=5)


def test_realtime_tts_inter_chunk_timeout_is_failed_not_canceled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_module, "REALTIME_TTS_FIRST_CHUNK_TIMEOUT_SECONDS", 0.2)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)

    with running_server(base_dir, workspace) as (host, port):
        _register_realtime_tts_worker(host, port)

        def stalled_worker() -> None:
            operation = None
            while operation is None:
                _, payload, _ = _worker_json(
                    host,
                    port,
                    "/api/workers/tts-worker/realtime-tts/claim",
                    {},
                )
                operation = payload.get("operation")
                if operation is None:
                    time.sleep(0.01)
            assert isinstance(operation, dict)
            status, pushed, _ = _worker_json(
                host,
                port,
                f"/api/workers/tts-worker/realtime-tts/{operation['generation_id']}/chunks",
                {
                    "lease_id": operation["lease_id"],
                    "audio_base64": base64.b64encode(b"\1\0").decode(),
                },
            )
            assert status == 200, pushed

        worker = Thread(target=stalled_worker, daemon=True)
        worker.start()
        connection = HTTPConnection(host, port, timeout=5)
        connection.request(
            "POST",
            "/api/voice/realtime-generations",
            body=json.dumps(_realtime_request(str(profile["profile_id"]))).encode(),
            headers={"Content-Type": "application/json", **local_headers(host, port)},
        )
        response = connection.getresponse()
        generation_id = response.getheader("X-SoVoice-Generation-ID")
        assert response.status == 200
        assert response.read() == b"\1\0"
        connection.close()
        worker.join(timeout=5)
        assert generation_id
        status, audit, _ = request_json(
            host,
            port,
            "GET",
            f"/api/voice/realtime-generations/{generation_id}",
            headers=local_headers(host, port),
        )
        assert status == 200, audit
    assert audit["generation"]["status"] == "failed"
    assert "did not produce audio in time" in audit["generation"]["error_message"]
    assert audit["generation"]["audio_persisted"] is False


def test_realtime_tts_socket_write_timeout_is_canceled(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    with _running_server_with_state(base_dir, workspace) as (host, port, state):
        _register_realtime_tts_worker(host, port)
        store = state.realtime_tts_store()
        generation = store.create(
            owner_id=LOCAL_USER_ID,
            worker_id="tts-worker",
            profile_id=str(profile["profile_id"]),
            text="socket timeout",
            language_mode="en",
            dictionary_revision="0",
            style="neutral",
            style_instruction=None,
            speed="normal",
            seed=3,
            allow_unverified_language=False,
        )
        operation = store.claim("tts-worker")
        assert operation is not None
        store.push_chunk(
            "tts-worker",
            generation["generation_id"],
            operation["lease_id"],
            b"\0\0",
        )

        class TimedOutWriter:
            def write(self, _data: bytes) -> None:
                raise TimeoutError("client socket write timed out")

            def flush(self) -> None:
                raise AssertionError("flush must not run after a failed write")

        handler = object.__new__(_WebRequestHandler)
        handler.server = SimpleNamespace(web_state=state)
        handler.wfile = TimedOutWriter()
        handler.send_response = lambda *_args, **_kwargs: None
        handler.send_header = lambda *_args, **_kwargs: None
        handler.end_headers = lambda: None
        handler._stream_realtime_tts(generation)

        audit = store.get(LOCAL_USER_ID, generation["generation_id"])
        assert audit["status"] == "canceled"
        assert audit["error_message"] == "client_disconnected"
        assert store.buffered_bytes(generation["generation_id"]) == 0


def test_realtime_tts_disconnect_before_first_chunk_cancels_promptly(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)

    with _running_server_with_state(base_dir, workspace) as (host, port, state):
        _register_realtime_tts_worker(host, port)
        body = json.dumps(_realtime_request(str(profile["profile_id"]))).encode()
        request = (
            f"POST /api/voice/realtime-generations HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Origin: http://{host}:{port}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode() + body
        client = socket.create_connection((host, port), timeout=5)
        client.sendall(request)
        generation_id = ""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                with sqlite3.connect(workspace / "media.sqlite3") as connection:
                    row = connection.execute(
                        """
                        SELECT generation_id FROM realtime_tts_generations
                        WHERE status = 'reserved' ORDER BY created_at DESC LIMIT 1
                        """
                    ).fetchone()
            except sqlite3.OperationalError:
                row = None
            if row is not None:
                generation_id = str(row[0])
                break
            time.sleep(0.01)
        assert generation_id
        client.setsockopt(
            socket.SOL_SOCKET,
            socket.SO_LINGER,
            struct.pack("ii", 1, 0),
        )
        disconnected_at = time.monotonic()
        client.close()

        status_value = ""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with sqlite3.connect(workspace / "media.sqlite3") as connection:
                row = connection.execute(
                    """
                    SELECT status, error_message FROM realtime_tts_generations
                    WHERE generation_id = ?
                    """,
                    (generation_id,),
                ).fetchone()
            status_value = str(row[0]) if row is not None else ""
            if status_value == "canceled":
                assert row[1] == "client_disconnected"
                break
            time.sleep(0.01)
        assert status_value == "canceled"
        assert time.monotonic() - disconnected_at < 2
        assert state.realtime_tts_store().buffered_bytes(generation_id) == 0

        replacement = _start_success_worker(
            host,
            port,
            expected_spoken_text="A P I costs twelve dollars and fifty cents",
            chunks=[b"\0\0"],
        )
        connection = HTTPConnection(host, port, timeout=5)
        connection.request(
            "POST",
            "/api/voice/realtime-generations",
            body=body,
            headers={"Content-Type": "application/json", **local_headers(host, port)},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b"\0\0"
        connection.close()
        replacement.join(timeout=5)


def test_realtime_tts_disconnect_cancels_worker_clears_buffer_and_reuses_slot(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    canceled = Event()
    first_generation_id: list[str] = []

    def cancelable_worker(host: str, port: int) -> None:
        operation = None
        while operation is None:
            status, payload, _ = _worker_json(
                host,
                port,
                "/api/workers/tts-worker/realtime-tts/claim",
                {},
            )
            assert status == 200, payload
            operation = payload.get("operation")
            if operation is None:
                time.sleep(0.01)
        assert isinstance(operation, dict)
        generation_id = str(operation["generation_id"])
        first_generation_id.append(generation_id)
        lease_id = str(operation["lease_id"])
        for _ in range(100):
            status, _, _ = _worker_json(
                host,
                port,
                f"/api/workers/tts-worker/realtime-tts/{generation_id}/chunks",
                {
                    "lease_id": lease_id,
                    "audio_base64": base64.b64encode(b"\0\0" * 256).decode("ascii"),
                },
            )
            if status == 409:
                canceled.set()
                return
            assert status == 200
            time.sleep(0.02)
        raise AssertionError("Worker was not canceled after client disconnect")

    with _running_server_with_state(base_dir, workspace) as (host, port, state):
        _register_realtime_tts_worker(host, port)
        worker = Thread(target=cancelable_worker, args=(host, port), daemon=True)
        worker.start()
        body = json.dumps(_realtime_request(str(profile["profile_id"]))).encode()
        request = (
            f"POST /api/voice/realtime-generations HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Origin: http://{host}:{port}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode() + body
        client = socket.create_connection((host, port), timeout=5)
        client.sendall(request)
        received = b""
        while b"\r\n\r\n" not in received or len(received.split(b"\r\n\r\n", 1)[1]) < 2:
            received += client.recv(4096)
        assert b" 200 " in received.split(b"\r\n", 1)[0]
        client.setsockopt(
            socket.SOL_SOCKET,
            socket.SO_LINGER,
            struct.pack("ii", 1, 0),
        )
        client.close()
        assert canceled.wait(5)
        worker.join(timeout=5)
        deadline = time.monotonic() + 5
        status_value = ""
        while time.monotonic() < deadline:
            with sqlite3.connect(workspace / "media.sqlite3") as connection:
                row = connection.execute(
                    "SELECT status FROM realtime_tts_generations WHERE generation_id = ?",
                    (first_generation_id[0],),
                ).fetchone()
            status_value = str(row[0]) if row is not None else ""
            if status_value == "canceled":
                break
            time.sleep(0.02)
        assert status_value == "canceled"
        assert state.realtime_tts_store().buffered_bytes(first_generation_id[0]) == 0
        assert not list(workspace.rglob("*realtime*tts*"))

        replacement = _start_success_worker(
            host,
            port,
            expected_spoken_text="A P I costs twelve dollars and fifty cents",
            chunks=[b"\1\0"],
        )
        connection = HTTPConnection(host, port, timeout=10)
        connection.request(
            "POST",
            "/api/voice/realtime-generations",
            body=json.dumps(_realtime_request(str(profile["profile_id"]))).encode(),
            headers={
                "Content-Type": "application/json",
                **local_headers(host, port),
            },
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b"\1\0"
        connection.close()
        replacement.join(timeout=5)


def test_fake_worker_runtime_reports_and_serves_realtime_tts(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    config = AppConfig()
    config.workspace_dir = str(workspace)
    config.asr.backend = "fake"
    descriptor = build_worker_descriptor(
        config, worker_id="runtime-worker", mode="remote"
    )
    assert REALTIME_TTS_CAPABILITY in descriptor["capabilities"]
    assert descriptor["slots"][REALTIME_TTS_CAPABILITY] == 1

    with running_server(base_dir, workspace) as (host, port):
        stop = Event()
        runtime = Thread(
            target=run_worker_loop,
            kwargs={
                "client": HubWorkerClient(f"http://{host}:{port}"),
                "pipeline": Pipeline(base_dir, config),
                "descriptor": descriptor,
                "stop": stop,
            },
            daemon=True,
        )
        runtime.start()
        deadline = time.monotonic() + 5
        registered = None
        while time.monotonic() < deadline:
            try:
                with sqlite3.connect(workspace / "media.sqlite3") as connection:
                    registered = connection.execute(
                        "SELECT 1 FROM media_workers WHERE worker_id = 'runtime-worker'"
                    ).fetchone()
            except sqlite3.OperationalError:
                registered = None
            if registered is not None:
                break
            time.sleep(0.02)
        assert registered is not None

        connection = HTTPConnection(host, port, timeout=10)
        connection.request(
            "POST",
            "/api/voice/realtime-generations",
            body=json.dumps(
                _realtime_request(
                    str(profile["profile_id"]), worker_id="runtime-worker"
                )
            ).encode(),
            headers={
                "Content-Type": "application/json",
                **local_headers(host, port),
            },
        )
        response = connection.getresponse()
        assert response.status == 200
        generation_id = response.getheader("X-SoVoice-Generation-ID")
        audio = response.read()
        connection.close()
        assert generation_id
        assert audio and len(audio) % 2 == 0
        stop.set()
        runtime.join(timeout=5)
        assert not runtime.is_alive()
        status, audit, _ = request_json(
            host,
            port,
            "GET",
            f"/api/voice/realtime-generations/{generation_id}",
            headers=local_headers(host, port),
        )
        assert status == 200
        assert audit["generation"]["status"] == "completed"
