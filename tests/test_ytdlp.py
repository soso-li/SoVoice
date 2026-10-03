from __future__ import annotations

import json
from pathlib import Path
import sys

from sovoice.config import load_config
from sovoice.download.providers.ytdlp import YtDlpProvider


def test_default_extractor_args_is_empty(tmp_path: Path) -> None:
    cfg = load_config(base_dir=tmp_path, profile="default")
    assert cfg.download.providers.ytdlp.extractor_args == ""


def test_default_format_prefers_original_audio_language(tmp_path: Path) -> None:
    expected = "worstaudio[language_preference>0]/worstaudio/bestaudio"
    cfg = load_config(base_dir=tmp_path, profile="default")
    assert cfg.download.providers.ytdlp.format == expected
    assert YtDlpProvider().format_selector == expected


def test_ytdlp_keeps_source_metadata_from_info_json(
    monkeypatch: object, tmp_path: Path
) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    media = output_dir / "sample.m4a"
    media.write_bytes(b"\x00\x01")
    (output_dir / "sample.info.json").write_text(
        json.dumps(
            {
                "title": "公开示例视频标题",
                "uploader": "公开示例创作者",
                "timestamp": 1700000000,
                "duration": 1096.405,
                "language": "en-US",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        YtDlpProvider,
        "_run",
        staticmethod(lambda _cmd: (0, str(media), "")),
    )

    result = YtDlpProvider().download(
        "https://www.bilibili.com/video/BV1PublicFixture0/", output_dir
    )

    assert result.title == "公开示例视频标题"
    assert result.metadata["creator"] == "公开示例创作者"
    assert result.metadata["published_at"] == "2023-11-14T22:13:20+00:00"
    assert result.metadata["duration"] == 1096.405
    assert result.metadata["language"] == "en-US"


def test_default_remote_components_off(tmp_path: Path) -> None:
    cfg = load_config(base_dir=tmp_path, profile="default")
    assert cfg.download.providers.ytdlp.remote_components == ""


def test_load_config_reads_ytdlp_access_material_options(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        "\n".join(
            [
                "[download.providers.ytdlp]",
                'proxy = ""',
                'cookies_from_browser = "chrome"',
                'impersonate = "Chrome-133:Macos-15"',
                'po_token_env = "TEST_YTDLP_PO_TOKEN"',
            ]
        ),
        encoding="utf-8",
    )

    cfg = load_config(base_dir=tmp_path, profile="default")

    assert cfg.download.providers.ytdlp.proxy == ""
    assert cfg.download.providers.ytdlp.cookies_from_browser == "chrome"
    assert cfg.download.providers.ytdlp.impersonate == "Chrome-133:Macos-15"
    assert cfg.download.providers.ytdlp.po_token_env == "TEST_YTDLP_PO_TOKEN"


def test_ytdlp_first_attempt_uses_extractor_args(monkeypatch: object, tmp_path: Path) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    media = output_dir / "sample.m4a"
    media.write_bytes(b"\x00\x01")

    commands: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        commands.append(cmd)
        return 0, str(media), ""

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(fake_run))
    provider = YtDlpProvider(extractor_args="youtube:player_client=web,web_safari")
    result = provider.download("https://www.youtube.com/watch?v=abc123", output_dir)

    assert result.source_file == media
    assert commands
    first = commands[0]
    assert first[:3] == [sys.executable, "-m", "yt_dlp"]
    assert "--extractor-args" in first
    assert "youtube:player_client=web,web_safari" in first


def test_ytdlp_fallback_omits_extractor_args(monkeypatch: object, tmp_path: Path) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    media = output_dir / "sample.mp3"

    commands: list[list[str]] = []
    call_state = {"count": 0}

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        commands.append(cmd)
        if call_state["count"] == 0:
            call_state["count"] += 1
            return 1, "", "requested format is not available"

        media.write_bytes(b"\x00\x01")
        return 0, str(media), ""

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(fake_run))
    provider = YtDlpProvider(extractor_args="youtube:player_client=web,web_safari")
    result = provider.download("https://www.youtube.com/watch?v=abc123", output_dir)

    assert len(commands) == 2
    assert "--extractor-args" in commands[0]
    assert "--extractor-args" not in commands[1]
    assert result.source_file == media


def test_ytdlp_includes_remote_components_when_configured(monkeypatch: object, tmp_path: Path) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    media = output_dir / "sample.m4a"
    media.write_bytes(b"\x00\x01")

    commands: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        commands.append(cmd)
        return 0, str(media), ""

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(fake_run))
    provider = YtDlpProvider(
        extractor_args="youtube:player_client=web,web_safari",
        remote_components="ejs:npm",
    )
    provider.download("https://www.youtube.com/watch?v=abc123", output_dir)

    first = commands[0]
    assert "--remote-components" in first
    assert "ejs:npm" in first


def test_ytdlp_includes_browser_cookies_and_impersonation_when_configured(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    media = output_dir / "sample.m4a"
    media.write_bytes(b"\x00\x01")

    commands: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        commands.append(cmd)
        return 0, str(media), ""

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(fake_run))
    provider = YtDlpProvider(
        cookies_from_browser="chrome",
        impersonate="Chrome-133:Macos-15",
    )
    provider.download("https://www.bilibili.com/video/BV1234567890", output_dir)

    first = commands[0]
    assert "--cookies-from-browser" in first
    assert "chrome" in first
    assert "--impersonate" in first
    assert "Chrome-133:Macos-15" in first


def test_ytdlp_can_disable_inherited_proxy(monkeypatch: object, tmp_path: Path) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    media = output_dir / "sample.m4a"
    media.write_bytes(b"\x00\x01")

    commands: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        commands.append(cmd)
        return 0, str(media), ""

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(fake_run))
    provider = YtDlpProvider(proxy="")
    provider.download("https://www.youtube.com/watch?v=abc123", output_dir)

    first = commands[0]
    proxy_index = first.index("--proxy")
    assert first[proxy_index + 1] == ""


def test_ytdlp_keeps_po_token_out_of_process_arguments(
    monkeypatch: object, tmp_path: Path
) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    media = output_dir / "sample.m4a"
    media.write_bytes(b"\x00\x01")

    captured: dict[str, object] = {}

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        captured["cmd"] = cmd
        config_path = Path(cmd[cmd.index("--config-locations") + 1])
        captured["config_path"] = config_path
        captured["config"] = config_path.read_text(encoding="utf-8")
        captured["mode"] = config_path.stat().st_mode & 0o777
        return 0, str(media), ""

    monkeypatch.setenv("TEST_YTDLP_PO_TOKEN", "web.gvs+token")
    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(fake_run))
    provider = YtDlpProvider(po_token_env="TEST_YTDLP_PO_TOKEN")
    provider.download("https://www.youtube.com/watch?v=abc123", output_dir)

    assert "web.gvs+token" not in captured["cmd"]
    assert captured["config"] == "--extractor-args youtube:po_token=web.gvs+token\n"
    assert captured["mode"] == 0o600
    assert not captured["config_path"].exists()


def test_remote_components_can_work_without_extractor_args(monkeypatch: object, tmp_path: Path) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    media = output_dir / "sample.m4a"
    media.write_bytes(b"\x00\x01")

    commands: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        commands.append(cmd)
        return 0, str(media), ""

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(fake_run))
    provider = YtDlpProvider(remote_components="ejs:github")
    result = provider.download("https://www.youtube.com/watch?v=abc123", output_dir)

    assert result.source_file == media
    assert commands
    assert "--remote-components" in commands[0]
    assert "ejs:github" in commands[0]
    assert "--extractor-args" not in commands[0]


def test_public_youtube_download_does_not_read_configured_cookies(monkeypatch, tmp_path):
    commands = []
    media = tmp_path / "audio.m4a"

    def run(cmd):
        commands.append(cmd)
        media.write_bytes(b"audio")
        return 0, str(media), ""

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(run))
    monkeypatch.setenv("YTDLP_COOKIES", "/private/test-cookies.txt")
    YtDlpProvider(cookies_from_browser="chrome").download(
        "https://www.youtube.com/watch?v=public", tmp_path
    )
    assert len(commands) == 1
    assert "--cookies" not in commands[0]
    assert "--cookies-from-browser" not in commands[0]
    assert "--ignore-config" in commands[0]


def test_youtube_login_required_uses_configured_cookies_once(monkeypatch, tmp_path):
    commands = []
    media = tmp_path / "audio.m4a"

    def run(cmd):
        commands.append(cmd)
        if "--cookies-from-browser" not in cmd:
            return 1, "", "Sign in to confirm your age"
        media.write_bytes(b"audio")
        return 0, str(media), ""

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(run))
    monkeypatch.delenv("YTDLP_COOKIES", raising=False)
    result = YtDlpProvider(cookies_from_browser="chrome").download(
        "https://www.youtube.com/watch?v=restricted", tmp_path
    )
    assert result.source_file == media
    assert len(commands) == 2
    assert "--cookies-from-browser" not in commands[0]
    assert "--cookies-from-browser" in commands[1]


def test_youtube_format_failure_does_not_probe_account(monkeypatch, tmp_path):
    from sovoice.download.base import DownloadError
    import pytest
    commands = []

    def run(cmd):
        commands.append(cmd)
        return 1, "", "Requested format is not available"

    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(run))
    with pytest.raises(DownloadError):
        YtDlpProvider(cookies_from_browser="chrome").download(
            "https://www.youtube.com/watch?v=public", tmp_path
        )
    assert len(commands) == 1
    assert "--cookies-from-browser" not in commands[0]


def test_download_retries_include_fragments_and_backoff(monkeypatch, tmp_path):
    commands = []
    media = tmp_path / "audio.m4a"
    media.write_bytes(b"audio")
    monkeypatch.setattr(YtDlpProvider, "_run", staticmethod(
        lambda cmd: (commands.append(cmd) or 0, str(media), "")
    ))
    YtDlpProvider(retries=1, extractor_retries=1).download(
        "https://www.youtube.com/watch?v=public", tmp_path
    )
    cmd = commands[0]
    assert cmd[cmd.index("--fragment-retries") + 1] == "1"
    assert cmd.count("--retry-sleep") == 3
