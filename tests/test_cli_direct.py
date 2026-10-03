from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import wave

import pytest

import sovoice.cli as cli_module
from sovoice.access_control import AccessStore
from sovoice.cli import main
from test_web_api import make_base_dir, running_server


def test_atomic_cli_commands_use_authenticated_hub(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    base_dir = make_base_dir(tmp_path)
    (base_dir / "config.toml").write_text(
        '[asr.strategy]\nmode = "fixed_chunks"\n', encoding="utf-8"
    )
    workspace = tmp_path / "workspace"
    monkeypatch.chdir(base_dir)
    audio = base_dir / "sample.wav"
    _write_test_wav(audio)
    identity, credential = AccessStore(
        workspace / "media.sqlite3"
    ).create_identity("CLI user", "user")
    monkeypatch.setenv("SOVOICE_USER_CREDENTIAL", credential)

    with running_server(base_dir, workspace) as (host, port):
        hub_args = ["--hub", f"http://{host}:{port}"]
        assert main(["models", *hub_args]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["task"] == "models"
        assert any(item["profile"] == "mlx_audio_8bit_bf16" for item in payload["profiles"])
        assert any(item["profile"] == "mlx_audio_4bit_bf16" for item in payload["profiles"])

        assert main(["segment", "--text", "第一段讲目标。第二段讲实现路线。", *hub_args]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["task"] == "segment"
        assert payload["segments_count"] >= 1

        assert main(["align", str(audio), "--text", "hello world", "--asr", "fake", *hub_args]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["task"] == "align"
        assert payload["fake"] is True
        assert payload["words_count"] == 2

        assert main(["transcribe", str(audio), "--asr", "fake", *hub_args]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["task"] == "transcribe"
        assert payload["segments"][0]["text"].startswith("Fake transcript")

        assert main(["transcribe", str(audio), "--asr", "fake", "--dictionary", "Fake=Corrected", *hub_args]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["task"] == "transcribe"
        assert payload["segments"][0]["text"].startswith("Corrected transcript")
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        owners = {
            str(row[0])
            for row in connection.execute(
                "SELECT DISTINCT owner_id FROM atomic_operations"
            ).fetchall()
        }
    assert owners == {identity["identity_id"]}
    assert list(base_dir.rglob("job.json")) == []


def test_cli_rejects_credentials_in_process_arguments() -> None:
    with pytest.raises(SystemExit):
        cli_module._build_parser().parse_args(
            ["models", "--credential", "must-not-enter-process-arguments"]
        )


def test_media_cli_uses_hub_contract(tmp_path: Path, capsys) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        hub = f"http://{host}:{port}"
        assert main(["media-submit", "https://youtu.be/cli-media", "--hub", hub]) == 0
        submitted = json.loads(capsys.readouterr().out)
        media_id = str(submitted["media"]["media_id"])

        assert main(["media-list", "--hub", hub]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert [item["media_id"] for item in listed["media"]] == [media_id]

        assert main(["media-get", media_id, "--hub", hub]) == 0
        detail = json.loads(capsys.readouterr().out)
        assert detail["media"]["media_id"] == media_id

        assert main(["media-retry", media_id, "--hub", hub]) == 0
        retried = json.loads(capsys.readouterr().out)
        assert retried["media"]["media_id"] == media_id

    assert list(workspace.rglob("job.json")) == []


def test_local_transcribe_cli_does_not_materialize_upload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_dir = make_base_dir(tmp_path)
    (base_dir / "config.toml").write_text(
        '[asr.strategy]\nmode = "fixed_chunks"\n', encoding="utf-8"
    )
    workspace = tmp_path / "workspace"
    audio = base_dir / "large.wav"
    _write_test_wav(audio)
    original_read_bytes = Path.read_bytes

    def reject_source_read(path: Path) -> bytes:
        if path == audio:
            raise AssertionError("CLI materialized the upload")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", reject_source_read)
    with running_server(base_dir, workspace) as (host, port):
        assert main(
            [
                "transcribe",
                str(audio),
                "--asr",
                "fake",
                "--hub",
                f"http://{host}:{port}",
            ]
        ) == 0

    assert json.loads(capsys.readouterr().out)["task"] == "transcribe"


def test_atomic_cli_request_has_no_fixed_response_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audio = tmp_path / "large.wav"
    _write_test_wav(audio)
    captured: dict[str, object] = {}

    def fake_request(*_args, **kwargs) -> bytes:
        captured.update(kwargs)
        return b"{}"

    monkeypatch.setattr(cli_module, "_hub_request", fake_request)
    cli_module._hub_multipart_json(
        "http://127.0.0.1:8765",
        "",
        "/api/asr/transcribe",
        fields={},
        file_field="media",
        file_path=audio,
    )

    assert captured["timeout"] is None


def test_hub_request_response_body_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[int] = []
    body = b'{"ok": true}'

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size: int = -1) -> bytes:
            reads.append(size)
            return body if size < 0 else body[:size]

    monkeypatch.setattr(cli_module, "MAX_HUB_RESPONSE_BYTES", 8)
    monkeypatch.setattr(cli_module, "urlopen", lambda *_args, **_kwargs: Response())

    with pytest.raises(RuntimeError, match="exceeds size limit"):
        cli_module._hub_request("https://hub.test", "", "GET", "/api/media")

    assert reads == [9]


def test_remote_atomic_cli_streams_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audio = tmp_path / "large.wav"
    _write_test_wav(audio)
    captured: dict[str, object] = {}

    def fake_request(*_args, **kwargs) -> bytes:
        body = kwargs["body"]
        assert not isinstance(body, bytes)
        wire_body = b"".join(body)
        captured["wire_body"] = wire_body
        captured["content_length"] = kwargs["content_length"]
        return b"{}"

    monkeypatch.setattr(cli_module, "_hub_request", fake_request)
    cli_module._hub_multipart_json(
        "https://hub.example",
        "credential",
        "/api/asr/transcribe",
        fields={},
        file_field="media",
        file_path=audio,
    )

    assert audio.read_bytes() in captured["wire_body"]
    assert captured["content_length"] == len(captured["wire_body"])


def test_voice_cli_preserves_invalid_hub_response_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_module, "_hub_request", lambda *args, **kwargs: b"not-json")

    assert main(["voice-list"]) == 1
    assert capsys.readouterr().err == "error: Hub voice response is invalid\n"

    assert main(["media-list"]) == 1
    assert capsys.readouterr().err == "error: Hub JSON response is invalid\n"


def _write_test_wav(path: Path) -> None:
    sample_rate = 16_000
    frames = sample_rate
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        for idx in range(frames):
            value = int(8000 * math.sin(2 * math.pi * 440.0 * (idx / sample_rate)))
            wav.writeframesraw(value.to_bytes(2, byteorder="little", signed=True))
