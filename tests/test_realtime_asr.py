from __future__ import annotations

from email.message import Message
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import socket
import sqlite3
from threading import Thread
import time
import wave

import pytest

import sovoice.realtime_asr as realtime_module
from sovoice.media_workflow import MediaStore
from sovoice.realtime_asr import RealtimeError, RealtimeStore
from sovoice.web import _WebRequestHandler

from test_web_api import make_base_dir, post_json, running_server


def _wav_chunk(duration_ms: int = 1000) -> bytes:
    frames = b"\0\0" * (16_000 * duration_ms // 1000)
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(frames)
    return output.getvalue()


def _wav_frames(frame_rate: int, frame_count: int) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(frame_rate)
        audio.writeframes(b"\0\0" * frame_count)
    return output.getvalue()


def _wav_with_truncated_declared_frames(
    *, frame_rate: int, declared_frames: int, actual_frames: int
) -> bytes:
    data = bytearray(_wav_frames(frame_rate, actual_frames))
    declared_bytes = declared_frames * 2
    data[4:8] = (36 + declared_bytes).to_bytes(4, "little")
    data[40:44] = declared_bytes.to_bytes(4, "little")
    return bytes(data)


def _raw_request(
    host: str,
    port: int,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object], dict[str, str]]:
    connection = HTTPConnection(host, port, timeout=10)
    request_headers = {"Origin": f"http://{host}:{port}", **(headers or {})}
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        response_headers = {key.lower(): value for key, value in response.getheaders()}
        raw = response.read().decode("utf-8")
    finally:
        connection.close()
    return response.status, json.loads(raw) if raw else {}, response_headers


def _terminal_rows(
    workspace: Path, session_id: str
) -> tuple[tuple[object, ...], tuple[object, ...], list[tuple[object, ...]]]:
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        session = connection.execute(
            "SELECT status, terminal_reason, error_message FROM realtime_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        recording = connection.execute(
            "SELECT status FROM recording_entries WHERE realtime_session_id = ?",
            (session_id,),
        ).fetchone()
        events = connection.execute(
            "SELECT status, detail FROM realtime_session_events WHERE session_id = ? AND status NOT IN ('created', 'completed') ORDER BY created_at",
            (session_id,),
        ).fetchall()
    assert session is not None
    assert recording is not None
    return session, recording, events


def _register_worker(
    host: str,
    port: int,
    worker_id: str = "live-worker",
    *,
    fail_final: bool = False,
    operation_delay: float = 0.0,
) -> None:
    status, _ = post_json(
        host,
        port,
        "/api/workers/register",
        {
            "worker_id": worker_id,
            "software_version": "test-worker-1.0",
            "capabilities": ["transcribe", "align", "realtime_asr"],
            "model_revisions": {
                "transcribe": "fake-test",
                "align": "fake-align",
                "realtime_asr": "fake-realtime",
                "realtime_backend": "fake",
            },
            "slots": {"transcribe": 1, "realtime_asr": 1},
            "mode": "remote",
        },
    )
    assert status == 200

    def worker() -> None:
        while True:
            try:
                status, claimed, _ = _raw_request(
                    host,
                    port,
                    "POST",
                    f"/api/workers/{worker_id}/realtime/claim",
                    b"{}",
                    headers={"Content-Type": "application/json"},
                )
                operation = claimed.get("operation")
                if status != 200 or not isinstance(operation, dict):
                    time.sleep(0.01)
                    continue
                operation_id = str(operation["operation_id"])
                lease_id = str(operation["lease_id"])
                connection = HTTPConnection(host, port, timeout=10)
                try:
                    connection.request(
                        "GET",
                        f"/api/workers/{worker_id}/realtime/{operation_id}/audio/{lease_id}",
                    )
                    response = connection.getresponse()
                    assert response.status == 200
                    audio = response.read()
                finally:
                    connection.close()
                assert _wav_chunk(1)[:4] == audio[:4]
                if operation_delay:
                    time.sleep(operation_delay)
                if operation["kind"] == "final" and fail_final:
                    status, _, _ = _raw_request(
                        host,
                        port,
                        "POST",
                        f"/api/workers/{worker_id}/realtime/{operation_id}/fail",
                        json.dumps(
                            {"lease_id": lease_id, "message": "model unavailable"}
                        ).encode(),
                        headers={"Content-Type": "application/json"},
                    )
                    assert status == 200
                    continue
                if operation["kind"] == "partial":
                    result = {"text": "Fake live partial"}
                else:
                    result = {
                        "main_transcript": "Fake transcript generated by remote Worker.\n",
                        "srt": "1\n00:00:00,000 --> 00:00:03,000\nFake transcript generated by remote Worker.\n",
                        "provenance": {
                            "backend": "fake",
                            "model_revision": "fake-test",
                            "aligner_revision": "fake-align",
                        },
                    }
                status, _, _ = _raw_request(
                    host,
                    port,
                    "POST",
                    f"/api/workers/{worker_id}/realtime/{operation_id}/complete",
                    json.dumps({"lease_id": lease_id, "result": result}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                assert status == 200
            except OSError:
                return

    Thread(target=worker, daemon=True).start()


def _create_session(host: str, port: int, worker_id: str = "live-worker") -> tuple[int, dict[str, object], dict[str, str]]:
    return _raw_request(
        host,
        port,
        "POST",
        "/api/realtime/sessions",
        json.dumps({"worker_id": worker_id, "content_type": "audio/wav"}).encode(),
        headers={"Content-Type": "application/json"},
    )


def test_realtime_session_enforces_sequence_idempotency_and_worker_slot(tmp_path: Path) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port)
        status, created, _ = _create_session(host, port)
        assert status == 201
        session_id = str(created["session"]["session_id"])

        status, busy, headers = _create_session(host, port)
        assert status == 429
        assert busy["error"] == "worker_busy"
        assert headers["retry-after"] == "3"

        chunk = _wav_chunk()
        chunk_url = f"/api/realtime/sessions/{session_id}/chunks/0"
        status, accepted, _ = _raw_request(
            host,
            port,
            "POST",
            chunk_url,
            chunk,
            headers={"Content-Type": "audio/wav", "X-Audio-Duration-Ms": "1000"},
        )
        assert status == 200
        assert accepted["next_sequence"] == 1
        assert accepted["partial"] is None

        status, duplicate, _ = _raw_request(
            host,
            port,
            "POST",
            chunk_url,
            chunk,
            headers={"Content-Type": "audio/wav", "X-Audio-Duration-Ms": "1000"},
        )
        assert status == 200
        assert duplicate["duplicate"] is True

        status, conflict, _ = _raw_request(
            host,
            port,
            "POST",
            chunk_url,
            _wav_chunk(500),
            headers={"Content-Type": "audio/wav", "X-Audio-Duration-Ms": "500"},
        )
        assert status == 409
        assert conflict["error"] == "duplicate_chunk_conflict"

        status, out_of_order, _ = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/chunks/2",
            chunk,
            headers={"Content-Type": "audio/wav"},
        )
        assert status == 409
        assert out_of_order == {
            "error": "sequence_gap",
            "detail": "expected sequence 1",
            "expected_sequence": 1,
        }

        status, state, _ = _raw_request(
            host, port, "GET", f"/api/realtime/sessions/{session_id}"
        )
        assert status == 200
        assert state["session"]["next_sequence"] == 1
        assert state["session"]["status"] == "active"


def test_realtime_partials_replace_ranges_and_finalize_is_authoritative(tmp_path: Path) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port)
        status, created, _ = _create_session(host, port)
        assert status == 201
        session_id = str(created["session"]["session_id"])

        partial = None
        for sequence in range(3):
            status, accepted, _ = _raw_request(
                host,
                port,
                "POST",
                f"/api/realtime/sessions/{session_id}/chunks/{sequence}",
                _wav_chunk(),
                headers={"Content-Type": "audio/wav", "X-Audio-Duration-Ms": "1000"},
            )
            assert status == 200, accepted
            partial = accepted["partial"] or partial
        assert partial is not None
        assert partial["revision"] == 1
        assert partial["authoritative"] is False
        assert partial["range"] == {"start_ms": 0, "end_ms": 3000}
        assert partial["operation"] == "replace"

        status, finalized, _ = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/finalize",
            b"{}",
            headers={"Content-Type": "application/json"},
        )
        assert status == 200
        assert finalized["session"]["status"] == "completed"
        assert finalized["result"]["authoritative"] is True
        assert "Fake transcript" in finalized["result"]["main_transcript"]
        assert "Fake transcript" in finalized["result"]["srt"]
        assert "partial" not in finalized["result"]

        status, recovered, _ = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/finalize",
            b"{}",
            headers={"Content-Type": "application/json"},
        )
        assert status == 200
        assert recovered["result"] == finalized["result"]

        status, state, _ = _raw_request(
            host, port, "GET", f"/api/realtime/sessions/{session_id}"
        )
        assert status == 200
        assert state["session"]["result"] == finalized["result"]

        database = workspace / "media.sqlite3"
        with sqlite3.connect(database) as connection:
            assert connection.execute("SELECT COUNT(*) FROM media_entries").fetchone()[0] == 0
            row = connection.execute(
                "SELECT status, terminal_reason FROM realtime_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            recording = connection.execute(
                "SELECT status, current_version FROM recording_entries WHERE realtime_session_id = ?",
                (session_id,),
            ).fetchone()
            versions = connection.execute(
                "SELECT kind FROM recording_artifact_versions ORDER BY kind"
            ).fetchall()
            unsettled_operations = connection.execute(
                "SELECT COUNT(*) FROM realtime_operations WHERE session_id = ? AND status IN ('pending', 'leased')",
                (session_id,),
            ).fetchone()[0]
        assert row == ("completed", "finalized")
        assert recording == ("completed", 1)
        assert versions == [("main_transcript",), ("srt",)]
        assert unsettled_operations == 0


def test_realtime_uses_measured_wav_duration_and_rejects_false_declarations(
    tmp_path: Path,
) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port)
        status, created, _ = _create_session(host, port)
        assert status == 201
        session_id = str(created["session"]["session_id"])

        for declared in (1, 10_000_000):
            status, rejected, _ = _raw_request(
                host,
                port,
                "POST",
                f"/api/realtime/sessions/{session_id}/chunks/0",
                _wav_chunk(1000),
                headers={
                    "Content-Type": "audio/wav",
                    "X-Audio-Duration-Ms": str(declared),
                },
            )
            assert status == 400
            assert rejected["error"] == "bad_request"
            assert "measured WAV duration" in str(rejected["detail"])

        partial = None
        for sequence in range(3):
            status, accepted, _ = _raw_request(
                host,
                port,
                "POST",
                f"/api/realtime/sessions/{session_id}/chunks/{sequence}",
                _wav_chunk(1000),
                headers={"Content-Type": "audio/wav"},
            )
            assert status == 200, accepted
            partial = accepted["partial"] or partial

        assert partial is not None
        assert partial["range"] == {"start_ms": 0, "end_ms": 3000}
        status, state, _ = _raw_request(
            host, port, "GET", f"/api/realtime/sessions/{session_id}"
        )
        assert status == 200
        assert state["session"]["duration_ms"] == 3000


def test_realtime_chunk_duration_accepts_ten_seconds_and_rejects_longer_without_progress(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 999_999)
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test+test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session = store.create("worker", content_type="audio/wav", owner_id="owner")
    session_id = str(session["session_id"])

    accepted = store.append(
        session_id,
        0,
        _wav_chunk(10_000),
        duration_ms=None,
        silence_boundary=False,
        owner_id="owner",
    )
    assert accepted["next_sequence"] == 1

    with pytest.raises(RealtimeError) as raised:
        store.append(
            session_id,
            1,
            _wav_chunk(10_001),
            duration_ms=None,
            silence_boundary=False,
            owner_id="owner",
        )
    assert raised.value.code == "chunk_duration_too_long"
    assert raised.value.status == 413
    state = store.get(session_id, owner_id="owner")
    assert state["next_sequence"] == 1
    assert state["duration_ms"] == 10_000


def test_realtime_chunk_rejects_ten_seconds_plus_one_frame_before_progress(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 999_999)
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test+test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session = store.create("worker", content_type="audio/wav", owner_id="owner")
    session_id = str(session["session_id"])

    with pytest.raises(RealtimeError) as raised:
        store.append(
            session_id,
            0,
            _wav_frames(48_000, 480_001),
            duration_ms=None,
            silence_boundary=False,
            owner_id="owner",
        )

    assert raised.value.code == "chunk_duration_too_long"
    assert raised.value.status == 413
    state = store.get(session_id, owner_id="owner")
    assert state["next_sequence"] == 0
    assert state["bytes_received"] == 0
    assert state["duration_ms"] == 0


def test_realtime_http_rejects_oversized_content_length_without_reading() -> None:
    class FailOnRead:
        def read(self, _length: int) -> bytes:
            raise AssertionError("oversized request body must not be read")

    handler = object.__new__(_WebRequestHandler)
    headers = Message()
    headers["Content-Type"] = "audio/wav"
    headers["Content-Length"] = str(realtime_module.MAX_CHUNK_BYTES + 1)
    handler.headers = headers
    handler.rfile = FailOnRead()

    with pytest.raises(RealtimeError) as raised:
        handler._read_audio_body()

    assert raised.value.code == "chunk_too_large"
    assert raised.value.status == 413


def test_realtime_http_short_body_is_retryable_without_session_progress(
    tmp_path: Path,
) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port)
        status, created, _ = _create_session(host, port)
        assert status == 201
        session_id = str(created["session"]["session_id"])
        chunk = _wav_chunk()
        request = (
            f"POST /api/realtime/sessions/{session_id}/chunks/0 HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Origin: http://{host}:{port}\r\n"
            "Content-Type: audio/wav\r\n"
            f"Content-Length: {len(chunk)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode() + chunk[: len(chunk) // 2]
        with socket.create_connection((host, port), timeout=10) as connection:
            connection.sendall(request)
            connection.shutdown(socket.SHUT_WR)
            response = b""
            while part := connection.recv(64 * 1024):
                response += part

        head, raw_body = response.split(b"\r\n\r\n", 1)
        assert b" 400 " in head.split(b"\r\n", 1)[0]
        rejected = json.loads(raw_body)
        assert rejected == {
            "error": "incomplete_audio_chunk",
            "detail": "audio upload ended before Content-Length bytes were received",
            "retryable": True,
        }

        status, state, _ = _raw_request(
            host, port, "GET", f"/api/realtime/sessions/{session_id}"
        )
        assert status == 200
        assert state["session"]["next_sequence"] == 0
        assert state["session"]["bytes_received"] == 0
        assert state["session"]["duration_ms"] == 0
        assert state["session"]["partial"] is None

        status, accepted, _ = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/chunks/0",
            chunk,
            headers={"Content-Type": "audio/wav"},
        )
        assert status == 200
        assert accepted["next_sequence"] == 1


def test_realtime_rejects_truncated_wav_payload_without_session_progress(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test+test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session_id = store.create(
        "worker", content_type="audio/wav", owner_id="owner"
    )["session_id"]

    with pytest.raises(ValueError, match="WAV audio payload is truncated"):
        store.append(
            session_id,
            0,
            _wav_with_truncated_declared_frames(
                frame_rate=16_000,
                declared_frames=160_000,
                actual_frames=80_000,
            ),
            duration_ms=None,
            silence_boundary=False,
            owner_id="owner",
        )

    compressed = bytearray(_wav_chunk())
    compressed[20:22] = (3).to_bytes(2, "little")
    with pytest.raises(ValueError, match="uncompressed PCM WAV"):
        store.append(
            session_id,
            0,
            bytes(compressed),
            duration_ms=None,
            silence_boundary=False,
            owner_id="owner",
        )

    state = store.get(session_id, owner_id="owner")
    assert state["next_sequence"] == 0
    assert state["bytes_received"] == 0
    assert state["duration_ms"] == 0


@pytest.mark.parametrize(
    "invalid_srt",
    [
        "not an srt\n",
        "1\n",
        "1\n00:00:00,000 --> 00:00:03,000\n",
        "1\n00:00:00,000 --> 00:00:00,000\nhello world\n",
        (
            "1\n00:00:00,000 --> 00:00:01,000\nhello\n\n"
            "2\n00:00:01,500 --> 00:00:01,500\ninvalid\n\n"
            "3\n00:00:02,000 --> 00:00:03,000\nworld\n"
        ),
        (
            "1\n00:00:00,000 --> 00:00:01,000\nhello\n\n"
            "2\n00:00:01,700 --> 00:00:01,500\ninvalid\n\n"
            "3\n00:00:02,000 --> 00:00:03,000\nworld\n"
        ),
        (
            "1\n00:00:01,000 --> 00:00:02,000\nhello\n\n"
            "2\n00:00:00,500 --> 00:00:01,500\nworld\n"
        ),
        (
            "1\n00:00:00,000 --> 00:00:02,000\nhello\n\n"
            "2\n00:00:01,500 --> 00:00:03,000\nworld\n"
        ),
        "1\n00:00:00,000 --> 00:00:08,000\nhello world\n",
    ],
    ids=[
        "malformed",
        "single-line-cue",
        "empty-cue",
        "zero-length",
        "middle-zero-length",
        "middle-reversed",
        "out-of-order",
        "overlap",
        "past-audio",
    ],
)
def test_realtime_rejects_invalid_final_srt_before_authoritative_switch(
    tmp_path: Path, invalid_srt: str, monkeypatch
) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 999_999)
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session = store.create("worker", content_type="audio/wav", owner_id="owner")
    session_id = str(session["session_id"])
    store.append(
        session_id,
        0,
        _wav_chunk(3000),
        duration_ms=None,
        silence_boundary=False,
        owner_id="owner",
    )
    with store._connect() as connection:
        connection.execute(
            "UPDATE realtime_sessions SET status = 'finalizing' WHERE session_id = ?",
            (session_id,),
        )
    operation_id = store._enqueue_operation(session_id, "final", 0)
    operation = store.claim_operation("worker")
    assert operation is not None
    store.operation_audio("worker", operation_id, str(operation["lease_id"]))

    transcript = (
        "hello invalid world\n" if "\ninvalid\n" in invalid_srt else "hello world\n"
    )

    with pytest.raises(RealtimeError, match="SRT") as raised:
        store.complete_operation(
            "worker",
            operation_id,
            str(operation["lease_id"]),
            {
                "main_transcript": transcript,
                "srt": invalid_srt,
                "provenance": {
                    "backend": "fake",
                    "model_revision": "test",
                    "aligner_revision": "test",
                },
            },
        )
    assert raised.value.code == "invalid_worker_result"

    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        session_row = connection.execute(
            "SELECT status FROM realtime_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        recording = connection.execute(
            "SELECT status, current_version FROM recording_entries WHERE realtime_session_id = ?",
            (session_id,),
        ).fetchone()
        operation_row = connection.execute(
            "SELECT status FROM realtime_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        artifact_count = connection.execute(
            "SELECT COUNT(*) FROM recording_artifact_versions"
        ).fetchone()
    assert session_row == ("finalizing",)
    assert recording == ("recording", None)
    assert operation_row == ("leased",)
    assert artifact_count == (0,)


def test_final_srt_allows_leading_and_trailing_silence() -> None:
    realtime_module._validate_final_srt(
        "hello world\n",
        "1\n00:00:02,000 --> 00:00:04,000\nhello world\n",
        6000,
    )


def test_realtime_finalize_rolls_back_status_when_operation_insert_fails(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 999_999)
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session_id = str(
        store.create("worker", content_type="audio/wav", owner_id="owner")[
            "session_id"
        ]
    )
    store.append(
        session_id,
        0,
        _wav_chunk(1000),
        duration_ms=None,
        silence_boundary=False,
        owner_id="owner",
    )

    def fail_insert(*_args, **_kwargs):
        raise RuntimeError("simulated crash before operation insert")

    monkeypatch.setattr(store, "_enqueue_operation_in_transaction", fail_insert)
    with pytest.raises(RuntimeError, match="simulated crash"):
        store.finalize(session_id, owner_id="owner")

    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        status = connection.execute(
            "SELECT status FROM realtime_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        operation_count = connection.execute(
            "SELECT COUNT(*) FROM realtime_operations WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    assert status == ("active",)
    assert operation_count == (0,)


def test_realtime_finalize_retry_repairs_missing_operation_idempotently(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 999_999)
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session_id = str(
        store.create("worker", content_type="audio/wav", owner_id="owner")[
            "session_id"
        ]
    )
    store.append(
        session_id,
        0,
        _wav_chunk(1000),
        duration_ms=None,
        silence_boundary=False,
        owner_id="owner",
    )
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        connection.execute(
            "UPDATE realtime_sessions SET status = 'finalizing' WHERE session_id = ?",
            (session_id,),
        )

    operation_ids: list[str] = []

    def record_wait(operation_id: str) -> dict[str, str]:
        operation_ids.append(operation_id)
        return {"status": "pending"}

    monkeypatch.setattr(store, "_wait_operation", record_wait)
    store.finalize(session_id, owner_id="owner")
    store.finalize(session_id, owner_id="owner")

    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        operations = connection.execute(
            "SELECT operation_id, status FROM realtime_operations WHERE session_id = ?",
            (session_id,),
        ).fetchall()
    assert len(operations) == 1
    assert operations[0][1] == "pending"
    assert operation_ids == [operations[0][0], operations[0][0]]


def test_realtime_rejects_final_provenance_that_does_not_match_worker_descriptor(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 999_999)
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "asr-r1",
            "align": "align-r1",
            "realtime_asr": "asr-r1+align-r1",
            "realtime_backend": "mlx_audio",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session = store.create("worker", content_type="audio/wav", owner_id="owner")
    session_id = str(session["session_id"])
    store.append(
        session_id,
        0,
        _wav_chunk(1000),
        duration_ms=None,
        silence_boundary=False,
        owner_id="owner",
    )
    with store._connect() as connection:
        connection.execute(
            "UPDATE realtime_sessions SET status = 'finalizing' WHERE session_id = ?",
            (session_id,),
        )
    operation_id = store._enqueue_operation(session_id, "final", 0)
    operation = store.claim_operation("worker")
    assert operation is not None
    store.operation_audio("worker", operation_id, str(operation["lease_id"]))

    with pytest.raises(RealtimeError) as raised:
        store.complete_operation(
            "worker",
            operation_id,
            str(operation["lease_id"]),
            {
                "main_transcript": "hello\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nhello\n",
                "provenance": {
                    "backend": "mlx_audio",
                    "model_revision": "asr-r1",
                    "aligner_revision": "wrong-aligner",
                },
            },
        )
    assert raised.value.code == "invalid_worker_result"
    with store._connect() as connection:
        assert connection.execute(
            "SELECT status FROM realtime_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()[0] == "leased"
        assert connection.execute(
            "SELECT current_version FROM recording_entries WHERE realtime_session_id = ?",
            (session_id,),
        ).fetchone()[0] is None


def test_realtime_cancel_releases_slot_and_records_terminal_state(tmp_path: Path) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port)
        status, created, _ = _create_session(host, port)
        session_id = str(created["session"]["session_id"])

        status, cancelled, _ = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/cancel",
            b"{}",
            headers={"Content-Type": "application/json"},
        )
        assert status == 200
        assert cancelled["session"]["status"] == "cancelled"
        assert cancelled["session"]["terminal_reason"] == "client_cancelled"
        assert _terminal_rows(workspace, session_id) == (
            ("cancelled", "client_cancelled", None),
            ("cancelled",),
            [("cancelled", None)],
        )

        status, _, _ = _create_session(host, port)
        assert status == 201


def test_realtime_finalize_failure_is_terminal_and_releases_slot(tmp_path: Path) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port, fail_final=True)
        status, created, _ = _create_session(host, port)
        session_id = str(created["session"]["session_id"])
        status, _, _ = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/chunks/0",
            _wav_chunk(),
            headers={"Content-Type": "audio/wav", "X-Audio-Duration-Ms": "1000"},
        )
        assert status == 200

        status, failed, _ = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/finalize",
            b"{}",
            headers={"Content-Type": "application/json"},
        )
        assert status == 500
        assert failed["error"] == "worker_failed"

        status, state, _ = _raw_request(
            host, port, "GET", f"/api/realtime/sessions/{session_id}"
        )
        assert status == 200
        assert state["session"]["status"] == "failed"
        assert state["session"]["terminal_reason"] == "worker_failed"
        assert state["session"]["error_message"] == "处理出错"
        assert _terminal_rows(workspace, session_id) == (
            ("failed", "worker_failed", "处理出错"),
            ("failed",),
            [("failed", "处理出错")],
        )

        status, _, _ = _create_session(host, port)
        assert status == 201


def test_realtime_size_limit_does_not_claim_retryability_and_expiry_releases_slot(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(realtime_module, "MAX_SESSION_BYTES", 100)
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port)
        status, created, _ = _create_session(host, port)
        session_id = str(created["session"]["session_id"])

        status, rejected, headers = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/chunks/0",
            _wav_chunk(10),
            headers={"Content-Type": "audio/wav", "X-Audio-Duration-Ms": "10"},
        )
        assert status == 413
        assert rejected["error"] == "session_too_large"
        assert "retry-after" not in headers

        status, state, _ = _raw_request(
            host, port, "GET", f"/api/realtime/sessions/{session_id}"
        )
        assert status == 200
        assert state["session"]["next_sequence"] == 0
        assert state["session"]["bytes_received"] == 0

        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                "UPDATE realtime_sessions SET expires_at = '2000-01-01T00:00:00+00:00' WHERE session_id = ?",
                (session_id,),
            )
        status, expired, _ = _raw_request(
            host, port, "GET", f"/api/realtime/sessions/{session_id}"
        )
        assert status == 200
        assert expired["session"]["status"] == "timed_out"
        assert expired["session"]["terminal_reason"] == "session_timeout"
        assert _terminal_rows(workspace, session_id) == (
            ("timed_out", "session_timeout", None),
            ("timed_out",),
            [("timed_out", None)],
        )

        status, _, _ = _create_session(host, port)
        assert status == 201


def test_realtime_worker_timeout_records_one_consistent_terminal_transition(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port, operation_delay=1.0)
        status, created, _ = _create_session(host, port)
        assert status == 201
        session_id = str(created["session"]["session_id"])
        store = RealtimeStore(workspace)
        operation_id = store._enqueue_operation(session_id, "partial", 0)
        monkeypatch.setattr(realtime_module, "OPERATION_WAIT_SECONDS", 0)

        try:
            store._wait_operation(operation_id)
        except RealtimeError as exc:
            assert exc.code == "worker_timeout"
        else:
            raise AssertionError("operation timeout was not reported")

        assert _terminal_rows(workspace, session_id) == (
            ("failed", "worker_timeout", "Worker response timed out"),
            ("failed",),
            [("failed", "Worker response timed out")],
        )


def test_realtime_timeout_boundary_returns_completed_result_without_terminal_regression(
    tmp_path: Path, monkeypatch
) -> None:
    workspace = tmp_path / "workspace"
    store = RealtimeStore(workspace)
    now = realtime_module._now()
    session_id = "race-session"
    operation_id = "race-operation"
    expected = {"authoritative": True, "version": 1}
    with store._connect() as connection:
        connection.execute(
            "INSERT INTO realtime_sessions VALUES (?, ?, ?, 'audio/wav', 'finalizing', 1, 1, 1, 0, 0, NULL, NULL, NULL, ?, ?, ?)",
            (session_id, "worker", "owner", now, now, now),
        )
        connection.execute(
            "INSERT INTO recording_entries VALUES (?, ?, ?, 'recording', NULL, ?, ?)",
            ("recording", session_id, "owner", now, now),
        )
        connection.execute(
            "INSERT INTO realtime_operations (operation_id, session_id, worker_id, kind, audio_sequence, status, created_at, updated_at) VALUES (?, ?, ?, 'final', 0, 'pending', ?, ?)",
            (operation_id, session_id, "worker", now, now),
        )

    original_timeout = store._timeout_operation

    def finish_at_timeout_boundary(target: str) -> dict[str, object] | None:
        with store._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE realtime_operations SET status = 'completed', result_json = ? WHERE operation_id = ? AND status = 'pending'",
                (json.dumps(expected), target),
            )
            connection.execute(
                "UPDATE realtime_sessions SET status = 'completed', terminal_reason = 'finalized' WHERE session_id = ?",
                (session_id,),
            )
        return original_timeout(target)

    monkeypatch.setattr(store, "_timeout_operation", finish_at_timeout_boundary)
    monkeypatch.setattr(realtime_module, "OPERATION_WAIT_SECONDS", 0)

    assert store._wait_operation(operation_id) == expected
    with store._connect() as connection:
        session_row = connection.execute(
            "SELECT status, terminal_reason FROM realtime_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        operation_row = connection.execute(
            "SELECT status FROM realtime_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
    assert tuple(session_row) == ("completed", "finalized")
    assert tuple(operation_row) == ("completed",)


def test_realtime_terminal_transition_is_idempotent(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    store = RealtimeStore(workspace)
    now = realtime_module._now()
    session_id = "terminal-session"
    with store._connect() as connection:
        connection.execute(
            "INSERT INTO realtime_sessions VALUES (?, ?, ?, 'audio/wav', 'active', 0, 0, 0, 0, 0, NULL, NULL, NULL, ?, ?, ?)",
            (session_id, "worker", "owner", now, now, now),
        )
        connection.execute(
            "INSERT INTO recording_entries VALUES (?, ?, ?, 'recording', NULL, ?, ?)",
            ("recording", session_id, "owner", now, now),
        )

    store._terminal(session_id, "cancelled", "client_cancelled", None)
    store._terminal(session_id, "cancelled", "client_cancelled", None)

    assert _terminal_rows(workspace, session_id) == (
        ("cancelled", "client_cancelled", None),
        ("cancelled",),
        [("cancelled", None)],
    )


@pytest.mark.parametrize("terminal", ["cancel", "timeout"])
def test_realtime_terminal_session_settles_expired_lease_before_slot_reuse(
    tmp_path: Path, terminal: str
) -> None:
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test+test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session = store.create("worker", content_type="audio/wav", owner_id="owner")
    session_id = str(session["session_id"])
    operation_id = store._enqueue_operation(session_id, "partial", 0)
    leased = store.claim_operation("worker")
    assert leased is not None
    assert leased["operation_id"] == operation_id
    with store._connect() as connection:
        connection.execute(
            "UPDATE realtime_operations SET lease_expires_at = ? WHERE operation_id = ?",
            ("2000-01-01T00:00:00+00:00", operation_id),
        )
        if terminal == "timeout":
            connection.execute(
                "UPDATE realtime_sessions SET expires_at = ? WHERE session_id = ?",
                ("2000-01-01T00:00:00+00:00", session_id),
            )

    if terminal == "cancel":
        ended = store.cancel(session_id, owner_id="owner")
        assert ended["status"] == "cancelled"
    else:
        ended = store.get(session_id, owner_id="owner")
        assert ended["status"] == "timed_out"

    assert store.claim_operation("worker") is None
    with store._connect() as connection:
        operation = connection.execute(
            "SELECT status, lease_id, lease_expires_at FROM realtime_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
    assert operation is not None
    assert operation[0] == "cancelled"
    assert operation[1] is None
    assert operation[2] is None

    replacement = store.create(
        "worker", content_type="audio/wav", owner_id="owner"
    )
    assert replacement["status"] == "active"


def test_realtime_requires_alignment_and_preempts_offline_asr_at_stage_boundary(tmp_path: Path) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            {
                "worker_id": "no-align",
                "software_version": "test",
                "capabilities": ["transcribe"],
                "model_revisions": {"transcribe": "fake"},
                "slots": {"transcribe": 1},
                "mode": "remote",
            },
        )
        assert status == 200
        status, rejected, _ = _create_session(host, port, "no-align")
        assert status == 409
        assert rejected["error"] == "worker_not_capable"

        _register_worker(host, port)
        status, media = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://www.youtube.com/watch?v=offlineBusy"},
        )
        assert status == 202
        status, claimed = post_json(
            host, port, "/api/workers/live-worker/leases/claim", {}
        )
        assert status == 200
        assert claimed["lease"] is not None

        status, created, _ = _create_session(host, port)
        assert status == 201
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            assert connection.execute("SELECT COUNT(*) FROM recording_entries").fetchone()[0] == 1

        lease_id = str(claimed["lease"]["lease_id"])
        status, _ = post_json(
            host,
            port,
            f"/api/workers/live-worker/leases/{lease_id}/fail",
            {"error_code": "asr_failed", "message": "release", "retryable": True},
        )
        assert status == 200
        status, second = post_json(
            host, port, "/api/workers/live-worker/leases/claim", {}
        )
        assert status == 200
        assert second["lease"] is None

        session_id = str(created["session"]["session_id"])
        status, _ = post_json(
            host, port, f"/api/realtime/sessions/{session_id}/cancel", {}
        )
        assert status == 200
        status, _ = post_json(
            host, port, f"/api/media/{media['media']['media_id']}/retry", {}
        )
        assert status == 202
        status, resumed = post_json(
            host, port, "/api/workers/live-worker/leases/claim", {}
        )
        assert status == 200
        assert resumed["lease"] is not None


def test_realtime_owner_isolation_and_true_backpressure(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 1)
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port, operation_delay=0.2)
        status, created, _ = _create_session(host, port)
        session_id = str(created["session"]["session_id"])
        store = RealtimeStore(workspace)
        try:
            store.get(session_id, owner_id="someone-else")
        except RealtimeError as exc:
            assert exc.code == "session_not_found"
        else:
            raise AssertionError("another owner read the realtime session")

        first: dict[str, object] = {}

        def send_first() -> None:
            status_value, payload, _ = _raw_request(
                host,
                port,
                "POST",
                f"/api/realtime/sessions/{session_id}/chunks/0",
                _wav_chunk(),
                headers={"Content-Type": "audio/wav"},
            )
            first.update(status=status_value, payload=payload)

        sender = Thread(target=send_first)
        sender.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with sqlite3.connect(workspace / "media.sqlite3") as connection:
                pending = connection.execute(
                    "SELECT COUNT(*) FROM realtime_operations WHERE session_id = ? AND status IN ('pending', 'leased')",
                    (session_id,),
                ).fetchone()[0]
            if pending:
                break
            time.sleep(0.01)
        status, blocked, headers = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/chunks/1",
            _wav_chunk(),
            headers={"Content-Type": "audio/wav"},
        )
        assert status == 429
        assert blocked["error"] == "backpressure"
        assert headers["retry-after"] == "3"
        sender.join(timeout=3)
        assert first["status"] == 200


def test_cross_device_realtime_session_requires_user_identity_and_hides_other_owner(
    tmp_path: Path,
) -> None:
    base_dir = _make_base_dir(tmp_path)
    (base_dir / "config.toml").write_text(
        '[asr]\nbackend = "fake"\n[gateway]\ntrusted_proxies = ["127.0.0.1/32"]\n',
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port)
        credentials = []
        for name in ("Recorder", "Other user"):
            status, created, _ = _raw_request(
                host,
                port,
                "POST",
                "/api/identities",
                json.dumps({"name": name, "role": "user"}).encode(),
                headers={"Content-Type": "application/json"},
            )
            assert status == 201
            credentials.append(str(created["credential"]))

        def remote_headers(token: str) -> dict[str, str]:
            return {
                "Host": "sovoice.home.arpa",
                "Origin": "https://sovoice.home.arpa",
                "X-Forwarded-For": "192.0.2.80",
                "X-Forwarded-Proto": "https",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }

        status, denied, _ = _raw_request(
            host,
            port,
            "POST",
            "/api/realtime/sessions",
            json.dumps({"worker_id": "live-worker"}).encode(),
            headers={
                "Host": "sovoice.home.arpa",
                "Origin": "https://sovoice.home.arpa",
                "X-Forwarded-For": "192.0.2.80",
                "X-Forwarded-Proto": "https",
                "Content-Type": "application/json",
            },
        )
        assert status == 401
        assert denied["error"] == "unauthorized"

        status, created, _ = _raw_request(
            host,
            port,
            "POST",
            "/api/realtime/sessions",
            json.dumps({"worker_id": "live-worker"}).encode(),
            headers=remote_headers(credentials[0]),
        )
        assert status == 201
        session_id = str(created["session"]["session_id"])

        status, hidden, _ = _raw_request(
            host,
            port,
            "GET",
            f"/api/realtime/sessions/{session_id}",
            headers=remote_headers(credentials[1]),
        )
        assert status == 404
        assert hidden["error"] == "session_not_found"


def test_realtime_restart_reconciles_missing_and_orphan_files(tmp_path: Path) -> None:
    base_dir = _make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _register_worker(host, port)
        status, created, _ = _create_session(host, port)
        session_id = str(created["session"]["session_id"])
        status, _, _ = _raw_request(
            host,
            port,
            "POST",
            f"/api/realtime/sessions/{session_id}/chunks/0",
            _wav_chunk(),
            headers={"Content-Type": "audio/wav"},
        )
        assert status == 200

    session_dir = workspace / "realtime" / session_id
    (session_dir / "00000000.wav").unlink()
    orphan = session_dir / "orphan.wav"
    orphan.write_bytes(_wav_chunk())
    restarted = RealtimeStore(workspace)

    session = restarted.get(session_id)
    assert session["status"] == "failed"
    assert session["terminal_reason"] == "artifact_missing"
    assert _terminal_rows(workspace, session_id) == (
        ("failed", "artifact_missing", "missing realtime artifact: 00000000.wav"),
        ("failed",),
        [("failed", "missing realtime artifact: 00000000.wav")],
    )
    assert not orphan.exists()


@pytest.mark.parametrize("corruption", ["truncate", "same-size"], ids=["truncated", "digest"])
def test_realtime_operation_audio_rejects_corrupted_stored_chunk(
    tmp_path: Path, monkeypatch, corruption: str
) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 999_999)
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session_id = str(
        store.create("worker", content_type="audio/wav", owner_id="owner")[
            "session_id"
        ]
    )
    store.append(
        session_id,
        0,
        _wav_chunk(1000),
        duration_ms=None,
        silence_boundary=False,
        owner_id="owner",
    )
    with store._connect() as connection:
        connection.execute(
            "UPDATE realtime_sessions SET status = 'finalizing' WHERE session_id = ?",
            (session_id,),
        )
    operation_id = store._enqueue_operation(session_id, "final", 0)
    operation = store.claim_operation("worker")
    assert operation is not None

    chunk_path = workspace / "realtime" / session_id / "00000000.wav"
    data = chunk_path.read_bytes()
    if corruption == "truncate":
        chunk_path.write_bytes(data[:-2])
    else:
        changed = bytearray(data)
        changed[-1] ^= 0xFF
        chunk_path.write_bytes(changed)

    with pytest.raises(RealtimeError) as raised:
        store.operation_audio(
            "worker", operation_id, str(operation["lease_id"])
        )
    assert raised.value.code == "stored_audio_invalid"
    assert not (
        workspace / "realtime" / session_id / f"operation-{operation_id}.wav"
    ).exists()
    session = store.get(session_id, owner_id="owner")
    assert session["status"] == "failed"
    assert session["terminal_reason"] == "chunk_integrity_failed"
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        operation_status = connection.execute(
            "SELECT status FROM realtime_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        events = connection.execute(
            "SELECT status, detail FROM realtime_session_events WHERE session_id = ? ORDER BY created_at",
            (session_id,),
        ).fetchall()
    assert operation_status == ("failed",)
    assert events[-1][0] == "failed"
    assert "failed integrity validation" in str(events[-1][1])


@pytest.mark.parametrize("kind", ["main_transcript", "srt"])
@pytest.mark.parametrize("verification", ["runtime", "restart"])
def test_realtime_rejects_same_size_completed_artifact_tampering(
    tmp_path: Path, monkeypatch, kind: str, verification: str
) -> None:
    monkeypatch.setattr(realtime_module, "PARTIAL_INTERVAL_MS", 999_999)
    workspace = tmp_path / "workspace"
    media = MediaStore(workspace)
    media.register_worker(
        "worker",
        ["transcribe", "align", "realtime_asr"],
        software_version="test",
        model_revisions={
            "transcribe": "test",
            "align": "test",
            "realtime_asr": "test",
            "realtime_backend": "fake",
        },
        slots={"transcribe": 1, "realtime_asr": 1},
    )
    store = RealtimeStore(workspace)
    session_id = str(
        store.create("worker", content_type="audio/wav", owner_id="owner")[
            "session_id"
        ]
    )
    store.append(
        session_id,
        0,
        _wav_chunk(1000),
        duration_ms=None,
        silence_boundary=False,
        owner_id="owner",
    )
    with store._connect() as connection:
        connection.execute(
            "UPDATE realtime_sessions SET status = 'finalizing' WHERE session_id = ?",
            (session_id,),
        )
    operation_id = store._enqueue_operation(session_id, "final", 0)
    operation = store.claim_operation("worker")
    assert operation is not None
    store.operation_audio("worker", operation_id, str(operation["lease_id"]))
    result = store.complete_operation(
        "worker",
        operation_id,
        str(operation["lease_id"]),
        {
            "main_transcript": "hello\n",
            "srt": "1\n00:00:00,000 --> 00:00:01,000\nhello\n",
            "provenance": {
                "backend": "fake",
                "model_revision": "test",
                "aligner_revision": "test",
            },
        },
    )
    artifact_path = workspace / str(result["artifacts"][kind])
    data = artifact_path.read_bytes()
    changed = bytearray(data)
    changed[-2 if data.endswith(b"\n") else -1] ^= 1
    artifact_path.write_bytes(changed)
    assert artifact_path.stat().st_size == len(data)

    if verification == "runtime":
        with pytest.raises(RealtimeError) as raised:
            store.get(session_id, owner_id="owner")
        assert raised.value.code == "artifact_integrity_failed"
    else:
        store = RealtimeStore(workspace)

    session = store.get(session_id, owner_id="owner")
    assert session["status"] == "failed"
    assert session["terminal_reason"] == "artifact_integrity_failed"
    assert "result" not in session
    assert "failed integrity validation" in str(session["error_message"])
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        recording_status = connection.execute(
            "SELECT status FROM recording_entries WHERE realtime_session_id = ?",
            (session_id,),
        ).fetchone()
        events = connection.execute(
            "SELECT status, detail FROM realtime_session_events WHERE session_id = ? ORDER BY created_at",
            (session_id,),
        ).fetchall()
    assert recording_status == ("failed",)
    assert events[-1][0] == "failed"
    assert "failed integrity validation" in str(events[-1][1])


def _make_base_dir(path: Path) -> Path:
    base_dir = make_base_dir(path)
    (base_dir / "config.toml").write_text('[asr]\nbackend = "fake"\n', encoding="utf-8")
    return base_dir
