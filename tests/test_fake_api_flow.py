from __future__ import annotations

import json
import math
from http.client import HTTPConnection
import sqlite3
from pathlib import Path
import uuid
import wave

from test_web_api import get_json, make_base_dir, post_json, running_server


def test_direct_asr_api_transcribe_align_and_segment(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    (base_dir / "config.toml").write_text(
        '[asr.strategy]\nmode = "fixed_chunks"\n', encoding="utf-8"
    )
    workspace = tmp_path / "workspace"
    media = tmp_path / "direct.wav"
    _write_test_wav(media)

    with running_server(base_dir, workspace) as (host, port):
        status, payload = get_json(host, port, "/api/asr/models")
        assert status == 200
        assert payload.get("task") == "models"
        assert any(item.get("profile") == "mlx_audio_8bit_bf16" for item in payload.get("profiles") or [])
        assert any(item.get("profile") == "mlx_audio_4bit_bf16" for item in payload.get("profiles") or [])

        status, payload = _post_multipart(
            host,
            port,
            "/api/asr/transcribe",
            fields={
                "profile": "default",
                "asr": "fake",
                "dictionary": json.dumps({"Fake": "Corrected"}),
                "runtime_overrides": json.dumps({"asr": {"backend": "fake"}}),
            },
            file_field="media",
            file_name=media.name,
            file_bytes=media.read_bytes(),
            content_type="audio/wav",
        )
        assert status == 200
        assert payload.get("task") == "transcribe"
        assert payload.get("language") == "auto"
        assert isinstance(payload.get("segments"), list)
        assert payload["segments"][0]["text"].startswith("Corrected transcript")
        assert payload["segments"][0]["speaker"] == ""
        assert payload["segments"][0]["words"] == []

        status, payload = _post_multipart(
            host,
            port,
            "/api/asr/align",
            fields={
                "profile": "default",
                "asr": "fake",
                "text": "hello world",
                "runtime_overrides": json.dumps({"asr": {"backend": "fake"}}),
            },
            file_field="audio",
            file_name=media.name,
            file_bytes=media.read_bytes(),
            content_type="audio/wav",
        )
        assert status == 200
        assert payload.get("task") == "align"
        assert payload.get("fake") is True
        assert payload.get("words_count") == 2
        assert payload["segments"][0]["words"][0]["word"] == "hello"

        status, payload = post_json(
            host,
            port,
            "/api/asr/segment",
            {"text": "第一段讲项目目标。第二段讲实现路线。"},
        )
        assert status == 200
        assert payload.get("task") == "segment"
        assert payload.get("segments_count", 0) >= 1
        assert payload["segments"][0]["text"]

    assert list(workspace.rglob("job.json")) == []


def test_v1_gateway_auth_transcribe_align_segment_and_mcp(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = make_base_dir(tmp_path)
    (base_dir / "config.toml").write_text(
        '[gateway]\napi_token_env = "SOVOICE_TEST_TOKEN"\n\n[asr]\nbackend = "fake"\n\n'
        '[asr.strategy]\nmode = "fixed_chunks"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SOVOICE_TEST_TOKEN", "test-token")
    workspace = tmp_path / "workspace"
    media = tmp_path / "direct.wav"
    _write_test_wav(media)
    auth = {"Authorization": "Bearer test-token"}

    with running_server(base_dir, workspace) as (host, port):
        status, payload = get_json(host, port, "/v1/models")
        assert status == 401
        assert payload.get("error") == "unauthorized"

        status, payload = _get_json_headers(host, port, "/v1/models", auth)
        assert status == 200
        assert payload.get("object") == "list"
        assert [item.get("id") for item in payload.get("data") or []] == [
            "default",
            "mlx_audio_4bit_bf16",
            "mlx_audio_8bit_bf16",
        ]

        status, payload = _post_multipart(
            host,
            port,
            "/v1/audio/transcriptions",
            fields={
                "model": "default",
                "runtime_overrides": json.dumps({"asr": {"backend": "fake"}}),
            },
            file_field="file",
            file_name=media.name,
            file_bytes=media.read_bytes(),
            content_type="audio/wav",
            headers=auth,
        )
        assert status == 200
        assert payload.get("object") == "audio.transcription"
        assert payload.get("task") == "transcribe"
        assert isinstance(payload.get("segments"), list)

        status, payload = _post_multipart(
            host,
            port,
            "/v1/audio/transcriptions",
            fields={
                "file_path": str(media.resolve()),
                "runtime_overrides": json.dumps({"asr": {"backend": "fake"}}),
            },
            file_field=None,
            file_name=None,
            file_bytes=None,
            content_type=None,
            headers=auth,
        )
        assert status == 200
        assert payload.get("task") == "transcribe"

        status, payload = _post_multipart(
            host,
            port,
            "/v1/audio/alignments",
            fields={
                "file_path": str(media.resolve()),
                "text": "hello world",
                "runtime_overrides": json.dumps({"asr": {"backend": "fake"}}),
            },
            file_field=None,
            file_name=None,
            file_bytes=None,
            content_type=None,
            headers=auth,
        )
        assert status == 200
        assert payload.get("object") == "audio.alignment"
        assert payload.get("words_count") == 2
        assert payload["segments"][0]["words"][0]["word"] == "hello"

        status, payload = _post_json_headers(
            host,
            port,
            "/v1/text/segmentations",
            {"text": "第一段讲项目目标。第二段讲实现路线。"},
            auth,
        )
        assert status == 200
        assert payload.get("segments_count", 0) >= 1
        assert "start" not in payload["segments"][0]

        status, created = _post_json_headers(
            host,
            port,
            "/api/identities",
            {"name": "MCP user", "role": "user"},
            {"Origin": f"http://{host}:{port}"},
        )
        assert status == 201
        mcp_auth = {
            "Authorization": f"Bearer {created['credential']}"
        }
        status, payload = _post_json_headers(
            host,
            port,
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            mcp_auth,
        )
        assert status == 200
        assert payload.get("jsonrpc") == "2.0"
        tools = payload.get("result", {}).get("tools")
        assert isinstance(tools, list)
        assert {tool.get("name") for tool in tools} >= {
            "transcribe_audio",
            "align_audio",
            "segment_text",
            "list_models",
            "submit_media",
            "list_media",
            "get_media",
            "retry_media",
            "get_media_artifact",
        }

        def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            tool_status, tool_payload = _post_json_headers(
                host,
                port,
                "/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": name,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
                mcp_auth,
            )
            assert tool_status == 200
            assert "error" not in tool_payload
            return json.loads(tool_payload["result"]["content"][0]["text"])

        transcribed = call_tool("transcribe_audio", {"file_path": str(media.resolve())})
        assert transcribed["task"] == "transcribe"
        aligned = call_tool(
            "align_audio", {"file_path": str(media.resolve()), "text": "hello world"}
        )
        assert aligned["task"] == "align"
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            owners = {
                str(row[0])
                for row in connection.execute(
                    "SELECT DISTINCT owner_id FROM atomic_operations"
                ).fetchall()
            }
        assert owners == {"gateway-api-user", created["identity"]["identity_id"]}

        submitted = call_tool(
            "submit_media",
            {"url": "https://youtu.be/mcp-media-contract"},
        )
        media_id = str(submitted["media"]["media_id"])
        assert submitted["media"]["normalized_url"].endswith("mcp-media-contract")
        listed = call_tool("list_media", {})
        assert [item["media_id"] for item in listed["media"]] == [media_id]
        detail = call_tool("get_media", {"media_id": media_id})
        assert detail["media"]["media_id"] == media_id
        retried = call_tool("retry_media", {"media_id": media_id})
        assert retried["media"]["media_id"] == media_id
        assert list(workspace.rglob("job.json")) == []


def _get_json_headers(
    host: str,
    port: int,
    path: str,
    headers: dict[str, str],
) -> tuple[int, dict[str, object]]:
    conn = HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        status = int(resp.status)
        raw = resp.read().decode("utf-8")
    finally:
        conn.close()
    return status, json.loads(raw) if raw else {}


def _post_json_headers(
    host: str,
    port: int,
    path: str,
    payload: dict[str, object],
    headers: dict[str, str],
) -> tuple[int, dict[str, object]]:
    body = json.dumps(payload).encode("utf-8")
    conn = HTTPConnection(host, port, timeout=10)
    try:
        conn.request(
            "POST",
            path,
            body=body,
            headers={"Content-Type": "application/json", **headers},
        )
        resp = conn.getresponse()
        status = int(resp.status)
        raw = resp.read().decode("utf-8")
    finally:
        conn.close()
    return status, json.loads(raw) if raw else {}


def _post_multipart(
    host: str,
    port: int,
    path: str,
    *,
    fields: dict[str, str],
    file_field: str | None,
    file_name: str | None,
    file_bytes: bytes | None,
    content_type: str | None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object]]:
    boundary = f"----sovoice-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                str(value).encode(),
                b"\r\n",
            ]
        )
    if file_field is not None and file_name is not None and file_bytes is not None:
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                (
                    f'Content-Disposition: form-data; name="{file_field}"; filename="{file_name}"\r\n'
                    f"Content-Type: {content_type or 'application/octet-stream'}\r\n\r\n"
                ).encode(),
                file_bytes,
                b"\r\n",
            ]
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    conn = HTTPConnection(host, port, timeout=10)
    try:
        conn.request(
            "POST",
            path,
            body=b"".join(chunks),
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Origin": f"http://{host}:{port}",
                **(headers or {}),
            },
        )
        resp = conn.getresponse()
        status = int(resp.status)
        raw = resp.read().decode("utf-8")
    finally:
        conn.close()
    return status, json.loads(raw) if raw else {}


def _write_test_wav(path: Path) -> None:
    sample_rate = 16_000
    frames = sample_rate
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        for idx in range(frames):
            value = int(8000 * math.sin(2 * math.pi * 440 * (idx / sample_rate)))
            wav.writeframesraw(value.to_bytes(2, byteorder="little", signed=True))
