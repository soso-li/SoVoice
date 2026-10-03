"""Web API integration helpers and contract tests."""

from __future__ import annotations

import json
import socket
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import time
from typing import Iterator

import pytest

import sovoice.web as web_module
from sovoice.config import load_config
from sovoice.media_workflow import MediaStore
from sovoice.web import (
    _apply_runtime_overrides,
    _parse_runtime_overrides,
    _runtime_overrides_with_single_asr_worker,
    _ServerConfig,
    _WebRequestHandler,
)
from sovoice.prompt_presets import load_prompt_presets
from sovoice.secret_store import secret_store_manager


@contextmanager
def running_server(
    base_dir: Path,
    workspace: Path,
    *,
    allow_insecure_lan: bool = False,
) -> Iterator[tuple[str, int]]:
    workspace.mkdir(parents=True, exist_ok=True)
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
        allow_insecure_lan=allow_insecure_lan,
    )
    server_type = getattr(web_module, "_WebHTTPServer", ThreadingHTTPServer)
    httpd = server_type(("127.0.0.1", 0), _WebRequestHandler)
    setattr(httpd, "web_state", state)
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address
    try:
        yield str(host), int(port)
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


def get_json(host: str, port: int, path: str) -> tuple[int, dict[str, object]]:
    conn = HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        status = int(resp.status)
        raw = resp.read().decode("utf-8")
    finally:
        conn.close()
    payload = json.loads(raw) if raw else {}
    return status, payload


def wait_for_readable_media(
    host: str,
    port: int,
    count: int,
) -> dict[str, object]:
    payload: dict[str, object] = {}
    for _ in range(100):
        status, payload = get_json(host, port, "/api/media")
        assert status == 200
        media = payload.get("media")
        if (
            isinstance(media, list)
            and len(media) == count
            and all(item.get("inbox_status") == "readable" for item in media)
        ):
            return payload
        time.sleep(0.1)
    raise AssertionError(f"expected {count} readable media: {payload}")


def post_json(
    host: str,
    port: int,
    path: str,
    payload: dict[str, object],
) -> tuple[int, dict[str, object]]:
    body = json.dumps(payload).encode("utf-8")
    conn = HTTPConnection(host, port, timeout=10)
    try:
        headers = {
            "Content-Type": "application/json",
            "Origin": f"http://{host}:{port}",
        }
        conn.request(
            "POST",
            path,
            body=body,
            headers=headers,
        )
        resp = conn.getresponse()
        status = int(resp.status)
        raw = resp.read().decode("utf-8")
    finally:
        conn.close()
    data = json.loads(raw) if raw else {}
    return status, data


def post_raw(
    host: str,
    port: int,
    path: str,
    body: bytes,
    headers: dict[str, str],
) -> tuple[int, dict[str, object]]:
    conn = HTTPConnection(host, port, timeout=10)
    try:
        merged_headers = {"Origin": f"http://{host}:{port}", **headers}
        conn.request("POST", path, body=body, headers=merged_headers)
        resp = conn.getresponse()
        status = int(resp.status)
        raw = resp.read().decode("utf-8")
    finally:
        conn.close()
    data = json.loads(raw) if raw else {}
    return status, data


def test_json_requests_have_a_default_body_limit(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    body = json.dumps(
        {
            "url": "https://youtu.be/bounded-json",
            "padding": "x" * (64 * 1024),
        }
    ).encode("utf-8")

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_raw(
            host,
            port,
            "/api/media",
            body,
            {"Content-Type": "application/json"},
        )

    assert status == 400
    assert "size limit" in str(payload.get("detail"))


def test_transcript_segmentation_uses_its_explicit_large_body_limit(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    body = json.dumps({"text": "sentence. " * 8_000}).encode("utf-8")
    assert len(body) > 64 * 1024

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_raw(
            host,
            port,
            "/api/asr/segment",
            body,
            {"Content-Type": "application/json"},
        )

    assert status == 200
    assert payload["segments"]


def test_incomplete_http_requests_time_out(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        web_module,
        "_REQUEST_READ_TIMEOUT_SECONDS",
        0.05,
        raising=False,
    )
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        connection = socket.create_connection((host, port), timeout=1)
        try:
            connection.sendall(b"POST /api/media HTTP/1.1\r\nHost: localhost\r\n")
            connection.settimeout(0.5)
            assert connection.recv(1) == b""
        finally:
            connection.close()


def test_http_server_bounds_active_request_threads(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(web_module, "_MAX_CONCURRENT_REQUESTS", 2, raising=False)
    monkeypatch.setattr(web_module, "_REQUEST_READ_TIMEOUT_SECONDS", 2)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        first = socket.create_connection((host, port), timeout=1)
        second = socket.create_connection((host, port), timeout=1)
        third = socket.create_connection((host, port), timeout=1)
        try:
            partial = b"GET / HTTP/1.1\r\nHost: localhost\r\n"
            first.sendall(partial)
            second.sendall(partial)
            time.sleep(0.05)
            third.sendall(b"GET /api/health HTTP/1.1\r\nHost: localhost\r\n\r\n")
            third.settimeout(0.15)
            try:
                third.recv(1)
            except TimeoutError:
                pass
            else:
                raise AssertionError("third request was processed above the concurrency limit")

            first.close()
            third.settimeout(1)
            assert third.recv(16).startswith(b"HTTP/")
        finally:
            first.close()
            second.close()
            third.close()


def make_base_dir(path: Path) -> Path:
    base_dir = path / "base"
    templates = base_dir / "templates"
    templates.mkdir(parents=True)
    (templates / "questions.default.md").write_text("## Questions\n- Summarize.\n", encoding="utf-8")
    retelling = Path(__file__).resolve().parents[1] / "templates" / "retelling.md"
    (templates / "retelling.md").write_text(
        retelling.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return base_dir


def test_capabilities_list_canonical_media_artifacts(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = get_json(host, port, "/api/capabilities")

    assert status == 200
    artifacts = payload.get("artifacts")
    assert isinstance(artifacts, list)
    assert artifacts == ["main_transcript", "srt"]
    profiles = payload.get("profiles")
    assert isinstance(profiles, list)
    assert "mlx_audio_8bit_bf16" in profiles
    assert "mlx_audio_4bit_bf16" in profiles
    model_modes = payload.get("model_modes")
    assert isinstance(model_modes, dict)
    assert model_modes["mlx_audio_8bit_bf16"]["model"] == "mlx-community/Qwen3-ASR-1.7B-8bit"
    assert model_modes["mlx_audio_8bit_bf16"]["forced_aligner"] == "mlx-community/Qwen3-ForcedAligner-0.6B-bf16"
    assert model_modes["mlx_audio_4bit_bf16"]["model"] == "mlx-community/Qwen3-ASR-1.7B-4bit"
    assert model_modes["mlx_audio_4bit_bf16"]["forced_aligner"] == "mlx-community/Qwen3-ForcedAligner-0.6B-bf16"


def test_settings_api_saves_global_defaults_and_validates_ranges(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = get_json(host, port, "/api/settings")
        assert status == 200
        assert payload["asr"]["model_profile"] == "mlx_audio_4bit_bf16"
        assert payload["asr"]["strategy"]["mode"] == "silero_vad"
        assert payload["asr"]["strategy"]["max_chunk_sec"] == 60
        assert payload["asr"]["strategy"]["parallel_chunks"] == 1
        assert set(payload["asr"]["strategy"]) == {
            "mode",
            "max_chunk_sec",
            "parallel_chunks",
        }

        valid = {
            "asr": {
                "model_profile": "mlx_audio_8bit_bf16",
                "language": "Chinese",
                "strategy": {
                    "mode": "fixed_chunks",
                    "max_chunk_sec": 30,
                },
            },
            "segmentation": {
                "enabled": False,
                "length_limits_enabled": True,
                "min_chars": 10,
                "max_chars": 80,
                "padding_enabled": False,
                "pad_start_sec": 0,
                "pad_end_sec": 0,
            },
            "gateway": {
                "api_token_env": "SOVOICE_API_TOKEN",
                "trusted_proxies": ["127.0.0.1/32", "192.168.1.10/32"],
                "realtime_proxy_buffering_disabled": True,
            },
            "download": {
                "providers": {
                    "ytdlp": {
                        "cookies_from_browser": "chrome",
                    },
                },
            },
            "watchlater": {
                "enabled": True,
                "ttl_minutes": 5,
                "max_new_items_per_refresh": 7,
                "youtube": {
                    "enabled": True,
                    "playlist_url": "https://www.youtube.com/playlist?list=WL",
                    "filters": {
                        "since": "2026-07-09",
                    },
                },
                "bilibili": {
                    "enabled": True,
                    "feed_url": "http://127.0.0.1:1200/bilibili/watchlater/123456",
                    "filters": {
                        "since": "2026-07-08",
                    },
                },
            },
        }
        status, payload = post_json(host, port, "/api/settings", valid)
        assert status == 200
        assert payload["asr"]["model_profile"] == "mlx_audio_8bit_bf16"
        assert payload["segmentation"]["enabled"] is False
        assert payload["download"]["providers"]["ytdlp"]["cookies_from_browser"] == "chrome"
        assert payload["watchlater"]["enabled"] is True
        assert payload["watchlater"]["ttl_minutes"] == 5
        assert payload["watchlater"]["youtube"]["enabled"] is True
        assert payload["watchlater"]["youtube"]["filters"]["since"] == "2026-07-09"
        assert payload["watchlater"]["bilibili"]["feed_url"].endswith("/123456")
        assert payload["watchlater"]["bilibili"]["filters"]["since"] == "2026-07-08"
        assert "api_token" not in payload["gateway"]
        assert payload["gateway"]["env_token_set"] is False
        assert payload["gateway"]["trusted_proxies"] == ["127.0.0.1/32", "192.168.1.10/32"]
        assert payload["gateway"]["realtime_proxy_buffering_disabled"] is True
        cfg = load_config(base_dir)
        assert cfg.download.providers.ytdlp.cookies_from_browser == "chrome"
        assert cfg.watchlater.max_new_items_per_refresh == 7
        assert cfg.watchlater.youtube.filters.since == "2026-07-09"
        assert cfg.watchlater.bilibili.filters.since == "2026-07-08"
        assert cfg.gateway.trusted_proxies == ["127.0.0.1/32", "192.168.1.10/32"]
        assert cfg.gateway.realtime_proxy_buffering_disabled is True

        status, caps = get_json(host, port, "/api/capabilities")
        assert status == 200
        assert caps["asr"]["model"] == "mlx-community/Qwen3-ASR-1.7B-8bit"
        assert caps["asr"]["strategy_config"]["mode"] == "fixed_chunks"
        assert caps["asr"]["strategy_config"]["max_chunk_sec"] == 30
        assert caps["asr"]["strategy_config"]["parallel_chunks"] == 1
        assert caps["asr"]["available_strategies"] == ["silero_vad", "fixed_chunks"]
        assert caps["gateway"]["env_token_set"] is False

        invalid = dict(valid)
        invalid["asr"] = {
            "model_profile": "mlx_audio_4bit_bf16",
            "strategy": {"mode": "bad_vad"},
        }
        status, payload = post_json(host, port, "/api/settings", invalid)
        assert status == 400
        assert payload.get("error") == "bad_request"


def test_settings_api_exposes_disabled_retelling_automation_default(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = get_json(host, port, "/api/settings")

    assert status == 200
    assert payload["analysis"] == {
        "automation": {
            "retelling_enabled": False,
            "summary_kinds": ["retelling"],
        },
        "classification": {
            "platform": "local_api",
            "provider": "",
            "model": "",
        },
        "summary": {
            "platform": "local_api",
            "provider": "",
            "model": "",
        },
        "providers": {},
    }


def test_settings_api_migrates_only_legacy_automatic_summary_state(
    tmp_path: Path,
) -> None:
    for legacy_summary_enabled, expected in ((True, True), (False, False)):
        root = tmp_path / str(legacy_summary_enabled)
        base_dir = make_base_dir(root)
        workspace = root / "workspace"
        (base_dir / "config.toml").write_text(
            "\n".join(
                (
                    "[analysis.automation]",
                    "classification_enabled = true",
                    f"summary_enabled = {str(legacy_summary_enabled).lower()}",
                )
            ),
            encoding="utf-8",
        )

        with running_server(base_dir, workspace) as (host, port):
            status, payload = get_json(host, port, "/api/settings")

        assert status == 200
        assert payload["analysis"]["automation"] == {
            "retelling_enabled": expected,
            "summary_kinds": ["retelling"],
        }


@pytest.mark.parametrize("kinds", [[], ["custom"], ["retelling", "retelling"], "retelling", [1]])
def test_settings_api_rejects_invalid_automatic_summary_selection(tmp_path: Path, kinds) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, _ = post_json(host, port, "/api/settings", {
            "analysis": {"automation": {"retelling_enabled": True, "summary_kinds": kinds}}
        })
        assert status == 400
        _, settings = get_json(host, port, "/api/settings")
        assert settings["analysis"]["automation"]["summary_kinds"] == ["retelling"]


@pytest.mark.parametrize("model", ["gpt-summary", "gpt-6-astra(low)"])
def test_settings_api_saves_llm_selections_and_provider_definitions(
    tmp_path: Path,
    monkeypatch,
    model: str,
) -> None:
    monkeypatch.setenv("CLOUD_LLM_KEY", "secret")
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    requested = {
        "analysis": {
            "automation": {
                "retelling_enabled": True,
                "summary_kinds": ["standard", "chapter"],
            },
            "classification": {
                "platform": "local_api",
                "provider": "local_qwen",
                "model": "qwen-local",
            },
            "summary": {
                "platform": "cloud_api",
                "provider": "cloud_openai",
                "model": model,
            },
            "providers": {
                "local_qwen": {
                    "kind": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1/chat/completions",
                    "api_key_env": "",
                    "models": ["qwen-local"],
                    "text_egress": False,
                },
                "cloud_openai": {
                    "kind": "openai_compatible",
                    "endpoint": "https://llm.example/v1/chat/completions",
                    "api_key_env": "CLOUD_LLM_KEY",
                    "models": [model],
                    "text_egress": True,
                },
            },
        }
    }

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(host, port, "/api/settings", requested)

    assert status == 200
    assert payload["analysis"]["automation"] == requested["analysis"]["automation"]
    assert payload["analysis"]["classification"] == requested["analysis"]["classification"]
    assert payload["analysis"]["summary"] == requested["analysis"]["summary"]
    for provider_id, expected in requested["analysis"]["providers"].items():
        actual = payload["analysis"]["providers"][provider_id]
        assert actual["api_key_available"] is (provider_id == "cloud_openai")
        assert {key: actual[key] for key in expected} == expected
    loaded = load_config(base_dir).analysis
    assert loaded.automation.retelling_enabled is True
    assert loaded.classification.provider == "local_qwen"
    assert loaded.summary.model == model
    assert loaded.providers["cloud_openai"]["api_key_env"] == "CLOUD_LLM_KEY"


def test_settings_api_stores_keeps_and_clears_provider_api_key(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    credential_file = tmp_path / "secrets.toml"
    secret = "sk-backend-secret-value"
    (base_dir / "config.toml").write_text(
        f'[secrets]\nbackend = "file"\nfile = "{credential_file}"\n',
        encoding="utf-8",
    )
    requested = {
        "analysis": {
            "providers": {
                "cloud_openai": {
                    "kind": "openai_compatible",
                    "endpoint": "https://llm.example/v1/chat/completions",
                    "api_key": secret,
                    "api_key_env": "",
                    "models": ["gpt-summary"],
                    "text_egress": True,
                }
            }
        }
    }

    with running_server(base_dir, workspace) as (host, port):
        status, saved = post_json(host, port, "/api/settings", requested)
        assert status == 200
        provider = saved["analysis"]["providers"]["cloud_openai"]
        assert provider["api_key_configured"] is True
        assert "api_key" not in provider
        assert "api_key_secret_ref" not in provider

        configured = load_config(base_dir).analysis.providers["cloud_openai"]
        reference = configured["api_key_secret_ref"]
        assert reference.startswith("file:")
        assert secret not in (base_dir / "config.toml").read_text(encoding="utf-8")
        assert credential_file.stat().st_mode & 0o777 == 0o600
        assert secret_store_manager(base_dir, load_config(base_dir)).get(reference) == secret

        keep_payload = {"analysis": saved["analysis"]}
        keep_status, kept = post_json(host, port, "/api/settings", keep_payload)
        assert keep_status == 200
        assert kept["analysis"]["providers"]["cloud_openai"][
            "api_key_configured"
        ] is True
        assert (
            load_config(base_dir).analysis.providers["cloud_openai"][
                "api_key_secret_ref"
            ]
            == reference
        )

        clear_payload = {"analysis": kept["analysis"]}
        clear_payload["analysis"]["providers"]["cloud_openai"][
            "clear_api_key"
        ] = True
        clear_status, cleared = post_json(
            host,
            port,
            "/api/settings",
            clear_payload,
        )
        assert clear_status == 200
        assert cleared["analysis"]["providers"]["cloud_openai"][
            "api_key_configured"
        ] is False

    configured = load_config(base_dir).analysis.providers["cloud_openai"]
    assert "api_key_secret_ref" not in configured
    assert secret_store_manager(base_dir, load_config(base_dir)).get(reference) is None


def test_runtime_overrides_support_asr_quality() -> None:
    overrides = _parse_runtime_overrides(
        {
            "asr": {
                "quality": {
                    "enabled": True,
                    "strict": False,
                    "retry_attempts": 0,
                    "max_same_char_run": 18,
                    "max_repeated_unit_repeats": 9,
                    "max_chars_per_sec": 10.5,
                    "save_debug_artifacts": False,
                }
            }
        }
    )
    cfg = load_config(Path.cwd(), profile="default")

    assert overrides == {
        "asr": {
            "quality": {
                "enabled": True,
                "strict": False,
                "retry_attempts": 0,
                "max_same_char_run": 18,
                "max_repeated_unit_repeats": 9,
                "max_chars_per_sec": 10.5,
                "save_debug_artifacts": False,
            }
        }
    }

    _apply_runtime_overrides(cfg, overrides or {})

    assert cfg.asr.quality.enabled is True
    assert cfg.asr.quality.strict is False
    assert cfg.asr.quality.retry_attempts == 0
    assert cfg.asr.quality.max_same_char_run == 18
    assert cfg.asr.quality.max_repeated_unit_repeats == 9
    assert cfg.asr.quality.max_chars_per_sec == 10.5
    assert cfg.asr.quality.save_debug_artifacts is False


def test_runtime_overrides_support_ytdlp_remote_components() -> None:
    overrides = _parse_runtime_overrides(
        {
            "download": {
                "providers": {
                    "ytdlp": {
                        "proxy": "",
                        "remote_components": "ejs:npm",
                        "cookies_from_browser": "chrome",
                        "impersonate": "Chrome-133:Macos-15",
                        "po_token_env": "TEST_YTDLP_PO_TOKEN",
                        "extractor_retries": 4,
                    }
                }
            }
        }
    )
    cfg = load_config(Path.cwd(), profile="default")

    assert overrides == {
        "download": {
            "providers": {
                    "ytdlp": {
                        "proxy": "",
                        "remote_components": "ejs:npm",
                        "cookies_from_browser": "chrome",
                        "impersonate": "Chrome-133:Macos-15",
                        "po_token_env": "TEST_YTDLP_PO_TOKEN",
                        "extractor_retries": 4,
                    }
                }
        }
    }

    _apply_runtime_overrides(cfg, overrides or {})
    assert cfg.download.providers.ytdlp.proxy == ""
    assert cfg.download.providers.ytdlp.remote_components == "ejs:npm"
    assert cfg.download.providers.ytdlp.cookies_from_browser == "chrome"
    assert cfg.download.providers.ytdlp.impersonate == "Chrome-133:Macos-15"
    assert cfg.download.providers.ytdlp.po_token_env == "TEST_YTDLP_PO_TOKEN"
    assert cfg.download.providers.ytdlp.extractor_retries == 4


def test_single_asr_worker_override_preserves_other_runtime_overrides() -> None:
    runtime_overrides = {
        "asr": {"backend": "mlx_audio", "strategy": {"max_chunk_sec": 45, "parallel_chunks": 2}},
        "download": {"providers": {"ytdlp": {"format": "worstaudio/bestaudio"}}},
    }

    result = _runtime_overrides_with_single_asr_worker(runtime_overrides)

    assert result["asr"]["strategy"]["parallel_chunks"] == 1
    assert result["asr"]["strategy"]["max_chunk_sec"] == 45
    assert result["download"] == runtime_overrides["download"]
    assert runtime_overrides["asr"]["strategy"]["parallel_chunks"] == 2


def test_cross_origin_api_write_is_rejected(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_raw(
            host,
            port,
            "/api/media",
            json.dumps({"url": "https://www.youtube.com/watch?v=fake123"}).encode("utf-8"),
            {
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
            },
        )

    assert status == 403
    assert payload.get("error") == "forbidden"


def test_missing_origin_api_write_is_rejected(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        conn = HTTPConnection(host, port, timeout=10)
        try:
            conn.request(
                "POST",
                "/api/media",
                body=json.dumps({"url": "https://www.youtube.com/watch?v=fake123"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            status = int(resp.status)
            payload = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    assert status == 403
    assert payload.get("error") == "forbidden"


def test_json_api_requires_json_content_type(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_raw(
            host,
            port,
            "/api/media",
            json.dumps({"url": "https://www.youtube.com/watch?v=fake123"}).encode("utf-8"),
            {"Content-Type": "text/plain"},
        )

    assert status == 400
    assert payload.get("error") == "bad_request"


def test_media_entry_rejects_unsupported_url(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(host, port, "/api/media", {"url": "not a url"})
        assert status == 400
        assert payload.get("error") == "bad_request"

        status, payload = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://example.com/not-a-video"},
        )
        assert status == 400
        assert payload.get("error") == "bad_request"


def test_prompt_presets_are_markdown_file_managed_api(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    (base_dir / "templates" / "bibigpt.md").write_text(
        "---\nname: Bibigpt 总结\norder: 1\n---\n# Bibigpt\n\nSummarize with chapters.",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = get_json(host, port, "/api/prompt-presets")
        assert status == 200
        assert payload.get("selectedPromptId") == "bibigpt"
        assert len(payload.get("promptPresets", [])) >= 2
        first = payload.get("promptPresets", [])[0]
        assert first["id"] == "bibigpt"
        assert first["name"] == "Bibigpt 总结"
        assert first["content"] == "# Bibigpt\n\nSummarize with chapters."
        assert first["source"] == "templates/bibigpt.md"

        status, payload = get_json(host, port, "/api/prompt-presets")
        assert status == 200
        assert "promptPreset" not in payload


def test_prompt_presets_scan_markdown_front_matter(tmp_path: Path) -> None:
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "later.md").write_text("# Later\n\nSecond.", encoding="utf-8")
    (templates / "first.md").write_text(
        "---\nname: First Prompt\norder: 5\n---\n# First\n\nFrom markdown.",
        encoding="utf-8",
    )

    payload = load_prompt_presets(tmp_path)

    assert payload["selectedPromptId"] == "first"
    assert "promptPreset" not in payload
    assert payload["promptPresets"][0] == {
        "id": "first",
        "name": "First Prompt",
        "content": "# First\n\nFrom markdown.",
        "source": "templates/first.md",
    }
