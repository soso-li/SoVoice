from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

import sovoice.analysis_processing as analysis_processing
import sovoice.media_workflow as media_workflow
import sovoice.worker_runtime as worker_runtime
from sovoice.config import AppConfig

from test_analysis_workflow import complete_media, valid_summary
from test_media_workflow_api import get_text, post_json
from test_web_api import get_json, make_base_dir, running_server


def external_analysis_base_dir(tmp_path: Path) -> Path:
    base_dir = make_base_dir(tmp_path)
    project_templates = (
        Path(__file__).resolve().parents[1] / "templates" / "archive" / "categories"
    )
    for path in project_templates.glob("*.md"):
        if path.name[:2].isdigit():
            shutil.copy2(path, base_dir / "templates" / path.name)
    (base_dir / "config.toml").write_text(
        """
[analysis.classification]
platform = "local_api"
provider = "test_api"
model = "test-analysis-model"

[analysis.summary]
platform = "local_api"
provider = "test_api"
model = "test-analysis-model"

[analysis.providers.test_api]
kind = "openai_compatible"
endpoint = "http://127.0.0.1:11434/v1/chat/completions"
models = ["test-analysis-model"]
text_egress = false

[analysis.providers.external_test]
kind = "openai_compatible"
endpoint = "https://llm.example/v1/chat/completions"
api_key_env = "EXTERNAL_TEST_API_KEY"
models = ["test-model-a", "test-model-b"]
text_egress = true

[analysis.providers.local_test]
kind = "openai_compatible"
endpoint = "http://127.0.0.1:11434/v1/chat/completions"
models = ["local-model"]
text_egress = false
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return base_dir


def provider_worker_descriptor(*models: tuple[str, str]) -> dict[str, object]:
    config = AppConfig()
    config.asr.backend = "fake"
    configured: dict[str, dict[str, object]] = {}
    for provider, model in models:
        item = configured.setdefault(
            provider,
            {
                "kind": "openai_compatible",
                "endpoint": (
                    "http://127.0.0.1:11434/v1/chat/completions"
                    if provider == "local_test"
                    else "https://llm.example/v1/chat/completions"
                ),
                "api_key_env": (
                    "" if provider == "local_test" else "EXTERNAL_TEST_API_KEY"
                ),
                "models": [],
                "text_egress": provider != "local_test",
            },
        )
        item["models"].append(model)  # type: ignore[union-attr]
    config.analysis.providers = configured
    descriptor = worker_runtime.build_hub_analysis_descriptor(config)
    descriptor["worker_id"] = "provider-worker"
    return descriptor


def test_analysis_worker_capability_format_and_parse_share_canonical_validation() -> None:
    fingerprint = "ab" * 32
    capability = analysis_processing.analysis_worker_capability(
        "External.Test_Provider-1",
        fingerprint.upper(),
    )

    assert capability == f"analysis.external.test_provider-1.{fingerprint}"
    assert analysis_processing.parse_analysis_worker_capability(capability) == (
        "external.test_provider-1",
        fingerprint,
    )


@pytest.mark.parametrize(
    "capability",
    [
        "analysis.1invalid." + "a" * 64,
        "analysis.External." + "a" * 64,
        "analysis.external.short",
        "analysis.external." + "g" * 64,
        "analysis.external." + "a" * 64 + ".trailing",
    ],
)
def test_worker_registration_rejects_every_noncanonical_analysis_capability(
    tmp_path: Path,
    capability: str,
) -> None:
    store = media_workflow.MediaStore(tmp_path / "workspace")

    with pytest.raises(ValueError, match="analysis capability is invalid"):
        store.register_worker(
            "provider-worker",
            [capability],
            software_version="test-worker-1.0",
            model_revisions={capability: "test-model"},
            slots={capability: 1},
        )


def complete_selected_summary(
    host: str,
    port: int,
    media_id: str,
    *,
    provider: str,
    model: str,
) -> dict[str, object]:
    status, requested = post_json(
        host,
        port,
        f"/api/media/{media_id}/summarize",
        {"provider": provider, "model": model},
    )
    assert status == 202, requested
    status, claimed = post_json(
        host, port, "/api/workers/provider-worker/leases/claim", {}
    )
    assert status == 200, claimed
    generation = claimed["lease"]
    if generation["kind"] == "analysis_route":
        assert generation["provider"] == "test_api"
        assert set(generation["input"]) == {"prompt"}
        serialized = json.dumps(generation["input"], ensure_ascii=False)
        assert "media_artifacts" not in serialized
        assert "https://youtu" not in serialized
        status, routed = post_json(
            host,
            port,
            f"/api/workers/provider-worker/leases/{generation['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 10},
        )
        assert status == 200, routed
        status, claimed = post_json(
            host, port, "/api/workers/provider-worker/leases/claim", {}
        )
        assert status == 200, claimed
        generation = claimed["lease"]
    assert generation["kind"] == "analysis_generate"
    assert generation["provider"] == provider
    assert generation["model"] == model
    assert generation["provider_config_fingerprint"]
    status, completed = post_json(
        host,
        port,
        f"/api/workers/provider-worker/leases/{generation['lease_id']}/complete",
        {"analysis_result": valid_summary(), "execution_ms": 20},
    )
    assert status == 200, completed
    return completed


def complete_default_classification(
    host: str,
    port: int,
    media_id: str,
) -> None:
    status, requested = post_json(
        host,
        port,
        f"/api/media/{media_id}/classify",
        {},
    )
    assert status == 202, requested
    status, claimed = post_json(
        host, port, "/api/workers/provider-worker/leases/claim", {}
    )
    assert status == 200, claimed
    route = claimed["lease"]
    assert route["kind"] == "analysis_route"
    status, completed = post_json(
        host,
        port,
        f"/api/workers/provider-worker/leases/{route['lease_id']}/complete",
        {"route_output": "04", "execution_ms": 1},
    )
    assert status == 200, completed


def test_explicit_external_provider_is_audited_and_reanalysis_keeps_history(
    tmp_path: Path,
) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port, worker_id="provider-worker")
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            provider_worker_descriptor(
                ("external_test", "test-model-a"),
                ("external_test", "test-model-b"),
                ("local_test", "local-model"),
            ),
        )
        assert status == 200

        first = complete_selected_summary(
            host,
            port,
            media_id,
            provider="external_test",
            model="test-model-a",
        )
        first_summary_run = next(
            run for run in first["analysis_runs"] if run["run_kind"] == "summary"
        )
        assert first_summary_run["text_egress"] is True
        assert first_summary_run["media_egress"] is False
        assert first_summary_run["provider_config_fingerprint"]

        complete_selected_summary(
            host,
            port,
            media_id,
            provider="external_test",
            model="test-model-b",
        )
        third = complete_selected_summary(
            host,
            port,
            media_id,
            provider="local_test",
            model="local-model",
        )

        runs = [
            run for run in third["analysis_runs"] if run["run_kind"] == "summary"
        ]
        assert [(run["provider"], run["model"]) for run in runs] == [
            ("external_test", "test-model-a"),
            ("external_test", "test-model-b"),
            ("local_test", "local-model"),
        ]
        assert all(run["template_id"] == "retelling" for run in runs)
        assert runs[2]["text_egress"] is False
        assert len(third["summaries"]) == 3
        assert [item["is_current"] for item in third["summaries"]] == [
            False,
            False,
            True,
        ]


def test_provider_failure_does_not_fallback_or_damage_transcript(tmp_path: Path) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port, worker_id="provider-worker")
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            provider_worker_descriptor(("external_test", "test-model-a")),
        )
        assert status == 200
        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"provider": "external_test", "model": "test-model-a"},
        )
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/provider-worker/leases/claim", {}
        )
        lease = claimed["lease"]
        assert lease["kind"] == "analysis_generate"
        status, failed = post_json(
            host,
            port,
            f"/api/workers/provider-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "external provider unavailable",
                "retryable": True,
                "execution_ms": 5,
            },
        )
        assert status == 200, failed
        summary_run = next(
            run for run in failed["analysis_runs"] if run["run_kind"] == "summary"
        )
        assert summary_run["provider"] == "external_test"
        assert summary_run["status"] == "failed"
        status, claimed_again = post_json(
            host, port, "/api/workers/provider-worker/leases/claim", {}
        )
        assert status == 200
        assert claimed_again["lease"] is None
        status, _, transcript = get_text(
            host, port, f"/api/media/{media_id}/artifacts/main_transcript"
        )
        assert status == 200
        assert "第一条事实" in transcript


def test_configured_provider_catalog_discloses_egress_without_secrets(
    tmp_path: Path,
) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, payload = get_json(host, port, "/api/analysis/providers")
    assert status == 200
    assert payload == {
        "providers": [
            {
                "provider": "external_test",
                "models": ["test-model-a", "test-model-b"],
                "text_egress": True,
                "media_egress": False,
            },
                {
                    "provider": "local_test",
                    "models": ["local-model"],
                    "text_egress": False,
                    "media_egress": False,
                },
                {
                    "provider": "test_api",
                    "models": ["test-analysis-model"],
                    "text_egress": False,
                    "media_egress": False,
                },
            ]
    }
    serialized = json.dumps(payload)
    assert "EXTERNAL_TEST_API_KEY" not in serialized
    assert "llm.example" not in serialized


def test_active_analysis_provider_definition_cannot_be_deleted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXTERNAL_TEST_API_KEY", "secret")
    monkeypatch.setenv("CHANGED_API_KEY", "secret")
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port, worker_id="provider-worker")
        status, requested = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"provider": "external_test", "model": "test-model-a"},
        )
        assert status == 202, requested
        assert requested["target"]["status"] == "queued"

        status, settings = get_json(host, port, "/api/settings")
        assert status == 200
        changed_analysis = dict(settings["analysis"])
        changed_providers = {
            provider_id: {
                key: value
                for key, value in provider.items()
                if key != "api_key_available"
            }
            for provider_id, provider in settings["analysis"]["providers"].items()
        }
        changed_providers["external_test"]["api_key_env"] = "CHANGED_API_KEY"
        changed_analysis["providers"] = changed_providers
        changed_status, changed_conflict = post_json(
            host,
            port,
            "/api/settings",
            {"analysis": changed_analysis},
        )

        status, conflict = post_json(
            host,
            port,
            "/api/settings",
            {
                "analysis": {
                    "automation": {
                        "retelling_enabled": False,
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
            },
        )
        reset_status, reset_conflict = post_json(
            host,
            port,
            "/api/settings/reset",
            {},
        )

    assert changed_status == 200, changed_conflict
    assert status == 409
    assert conflict["error"] == "settings_conflict"
    assert "external_test" in str(conflict["detail"])
    assert media_id in str(conflict["detail"])
    assert "summarize" in str(conflict["detail"])
    assert reset_status == 409
    assert reset_conflict["error"] == "settings_conflict"


def test_manual_classification_replaces_queued_work_after_provider_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXTERNAL_TEST_API_KEY", "secret")
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, settings = get_json(host, port, "/api/settings")
        assert status == 200
        analysis = settings["analysis"]
        analysis["classification"] = {
            "platform": "cloud_api",
            "provider": "external_test",
            "model": "test-model-a",
        }
        status, configured = post_json(
            host,
            port,
            "/api/settings",
            {"analysis": analysis},
        )
        assert status == 200, configured
        status, first = post_json(
            host,
            port,
            f"/api/media/{media_id}/classify",
            {},
        )
        assert status == 202, first

        analysis["classification"]["model"] = "test-model-b"
        analysis["providers"]["external_test"]["endpoint"] = (
            "https://llm2.example/v1/chat/completions"
        )
        status, edited = post_json(
            host,
            port,
            "/api/settings",
            {"analysis": analysis},
        )
        assert status == 200, edited
        status, replaced = post_json(
            host,
            port,
            f"/api/media/{media_id}/classify",
            {},
        )
        assert status == 202, replaced
        assert replaced["reused"] is False
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200

    runs = [
        run for run in detail["analysis_runs"] if run["run_kind"] == "classification"
    ]
    assert [(run["model"], run["status"]) for run in runs] == [
        ("test-model-a", "failed"),
        ("test-model-b", "queued"),
    ]
    assert "superseded" in runs[0]["error_message"]


def test_manual_summary_replaces_queued_work(tmp_path: Path) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, requested = post_json(
            host,
            port,
            f"/api/media/{media_id}/classify",
            {},
        )
        assert status == 202, requested
        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200, claimed
        route = claimed["lease"]
        status, completed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200, completed

        status, first = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"provider": "external_test", "model": "test-model-a"},
        )
        assert status == 202, first
        status, replaced = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"provider": "external_test", "model": "test-model-b"},
        )
        assert status == 202, replaced
        assert replaced["reused"] is False
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200

    runs = [run for run in detail["analysis_runs"] if run["run_kind"] == "summary"]
    assert [(run["model"], run["status"]) for run in runs] == [
        ("test-model-a", "failed"),
        ("test-model-b", "generation_queued"),
    ]
    assert "superseded" in runs[0]["error_message"]


def test_configured_providers_are_frozen_typed_values(tmp_path: Path) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    from sovoice.config import load_config

    providers = analysis_processing.configured_analysis_providers(
        load_config(base_dir).analysis
    )
    provider = providers["external_test"]

    assert isinstance(provider, analysis_processing.AnalysisProviderConfig)
    assert provider.models == ("test-model-a", "test-model-b")
    assert provider.model("test-model-a").provider == "external_test"
    with pytest.raises(FrozenInstanceError):
        provider.endpoint = "https://changed.example"  # type: ignore[misc]


def test_all_providers_use_the_same_generation_validator(tmp_path: Path) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port, worker_id="provider-worker")
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            provider_worker_descriptor(("local_test", "local-model")),
        )
        assert status == 200
        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"provider": "local_test", "model": "local-model"},
        )
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/provider-worker/leases/claim", {}
        )
        generation = claimed["lease"]
        assert generation["kind"] == "analysis_generate"
        invalid = {"summary": "旧结构化协议不再接受。"}
        status, rejected = post_json(
            host,
            port,
            f"/api/workers/provider-worker/leases/{generation['lease_id']}/complete",
            {"analysis_result": invalid, "execution_ms": 1},
        )
        assert status == 400
        assert rejected["error"] == "bad_request"


def test_unknown_or_incomplete_provider_selection_is_rejected(tmp_path: Path) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        for selection in (
            {"provider": "external_test"},
            {"model": "test-model-a"},
            {"provider": "missing", "model": "test-model-a"},
            {"provider": "external_test", "model": "missing"},
        ):
            status, payload = post_json(
                host,
                port,
                f"/api/media/{media_id}/summarize",
                selection,
            )
            assert status == 400, payload


@pytest.mark.parametrize("model", ["test-model-a", "gpt-6-astra(low)"])
def test_openai_compatible_runner_sends_only_prompt_and_model(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    captured: dict[str, object] = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _limit: int) -> bytes:
            return json.dumps(
                {"choices": [{"message": {"content": "04"}}]}
            ).encode()

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(request.data.decode())
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(analysis_processing, "provider_urlopen", fake_urlopen)
    output = analysis_processing.run_openai_compatible(
        "SAFE TEXT ONLY",
        model=model,
        endpoint="https://llm.example/v1/chat/completions",
        api_key="secret",
    )
    assert output == "04"
    assert captured["payload"] == {
        "model": model,
        "messages": [{"role": "user", "content": "SAFE TEXT ONLY"}],
    }
    assert captured["headers"]["Authorization"] == "Bearer secret"
    assert captured["timeout"] == 300


@pytest.mark.parametrize(
    "model",
    [
        "gpt-6-astra(low)",
        "test-model(8192)",
        "org/test-model:latest(high)",
        "a" * 195 + "(low)",
    ],
)
def test_analysis_model_id_preserves_thinking_suffix(model: str) -> None:
    assert analysis_processing.validate_analysis_model_id(model) == model


@pytest.mark.parametrize(
    "model",
    [
        "gpt-6-astra(low",
        "gpt-6-astra()",
        "gpt-6-astra((low))",
        "gpt-6-astra(low)(high)",
        "gpt-6-astra(low)extra",
        "gpt-6-astra(low high)",
        "auto(low)",
        "default(low)",
        "unknown(low)",
        "a" * 196 + "(low)",
    ],
)
def test_analysis_model_id_rejects_malformed_thinking_suffix(model: str) -> None:
    with pytest.raises(ValueError, match="concrete analysis model ID"):
        analysis_processing.validate_analysis_model_id(model)


def test_worker_executes_only_the_explicit_provider(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = AppConfig()
    config.analysis.providers = {
        "external_test": {
            "kind": "openai_compatible",
            "endpoint": "https://llm.example/v1/chat/completions",
            "api_key_env": "EXTERNAL_TEST_API_KEY",
            "models": ["test-model-a"],
            "text_egress": True,
        }
    }
    monkeypatch.setenv("EXTERNAL_TEST_API_KEY", "secret")
    calls: list[tuple[str, str, str, str]] = []

    def run_provider(prompt: str, *, model: str, endpoint: str, api_key: str) -> str:
        calls.append((prompt, model, endpoint, api_key))
        return "04"

    monkeypatch.setattr(analysis_processing, "run_openai_compatible", run_provider)
    class Client:
        route = ""
        failure = ""

        def heartbeat(self, *_args):
            return None

        def complete_analysis_route(
            self, _worker_id, _lease_id, route_output, _execution_ms
        ):
            self.route = route_output

        def fail_analysis(self, _worker_id, _lease_id, message, _execution_ms):
            self.failure = message
            return {}

    client = Client()
    provider_spec = analysis_processing.configured_analysis_providers(
        config.analysis
    )["external_test"].model("test-model-a")
    lease = {
        "lease_id": "lease",
        "kind": "analysis_route",
        "provider": "external_test",
        "model": "test-model-a",
        "provider_config_fingerprint": provider_spec.config_fingerprint,
        "allowed_template_ids": ["04"],
        "input": {"prompt": "SAFE TEXT ONLY"},
    }
    worker_runtime._process_worker_lease(  # noqa: SLF001
        client,  # type: ignore[arg-type]
        SimpleNamespace(config=config),  # type: ignore[arg-type]
        "worker",
        lease,
    )
    assert client.route == "04"
    assert client.failure == ""
    assert calls == [
        (
            "SAFE TEXT ONLY",
            "test-model-a",
            "https://llm.example/v1/chat/completions",
            "secret",
        )
    ]

    def fail_provider(*_args, **_kwargs) -> str:
        raise TimeoutError("analysis provider timed out")

    monkeypatch.setattr(analysis_processing, "run_openai_compatible", fail_provider)
    worker_runtime._process_worker_lease(  # noqa: SLF001
        client,  # type: ignore[arg-type]
        SimpleNamespace(config=config),  # type: ignore[arg-type]
        "worker",
        lease,
    )
    assert client.failure == "analysis provider timed out"
    stderr = capsys.readouterr().err
    assert "analysis worker failed" in stderr
    assert "analysis provider timed out" in stderr
    assert "SAFE TEXT ONLY" not in stderr
    assert "secret" not in stderr


def test_openai_compatible_provider_resolves_environment_before_secret_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = AppConfig()
    config.analysis.providers = {
        "external_test": {
            "kind": "openai_compatible",
            "endpoint": "https://llm.example/v1/chat/completions",
            "api_key_secret_ref": "file:" + "a" * 32,
            "api_key_env": "EXTERNAL_TEST_API_KEY",
            "models": ["test-model-a"],
            "text_egress": True,
        }
    }
    monkeypatch.setenv("EXTERNAL_TEST_API_KEY", "environment-secret")
    captured = {}

    def run_provider(prompt: str, *, model: str, endpoint: str, api_key: str) -> str:
        captured["api_key"] = api_key
        return "04"

    monkeypatch.setattr(analysis_processing, "run_openai_compatible", run_provider)
    provider = analysis_processing.configured_analysis_providers(
        config.analysis
    )["external_test"].model("test-model-a")

    assert provider.execute(
        "SAFE TEXT ONLY",
        effort="medium",
        secret_resolver=lambda _reference: pytest.fail(
            "credential file must not be read when the environment is set"
        ),
    ) == "04"
    assert captured["api_key"] == "environment-secret"


def test_provider_validation_preserves_credential_file_error(tmp_path: Path) -> None:
    config = AppConfig()
    config.secrets.file = str(tmp_path / "missing-secrets.toml")
    config.analysis.providers = {
        "external_test": {
            "kind": "openai_compatible",
            "endpoint": "https://llm.example/v1/chat/completions",
            "api_key_secret_ref": "file:" + "a" * 32,
            "models": ["test-model-a"],
            "text_egress": True,
        }
    }

    with pytest.raises(FileNotFoundError, match="missing-secrets.toml"):
        analysis_processing.validate_analysis_provider_credentials(
            config.analysis,
            worker_runtime.secret_store_manager(tmp_path, config).get,
        )


def test_only_hub_descriptor_advertises_configured_provider_models() -> None:
    config = AppConfig()
    config.asr.backend = "fake"
    config.analysis.providers = {
        "external_test": {
            "kind": "openai_compatible",
            "endpoint": "https://llm.example/v1/chat/completions",
            "api_key_env": "EXTERNAL_TEST_API_KEY",
            "models": ["test-model-a", "test-model-b"],
            "text_egress": True,
        }
    }
    worker_descriptor = worker_runtime.build_worker_descriptor(
        config,
        worker_id="worker",
        mode="remote",
    )
    descriptor = worker_runtime.build_hub_analysis_descriptor(config)
    for model in ("test-model-a", "test-model-b"):
        capability = analysis_processing.configured_analysis_providers(
            config.analysis
        )["external_test"].model(model).capability
        assert capability in descriptor["capabilities"]
        assert descriptor["model_revisions"][capability] == model
        assert descriptor["slots"][capability] == 1
        assert capability not in worker_descriptor["capabilities"]


def test_non_egress_provider_must_use_worker_loopback() -> None:
    config = AppConfig()
    config.analysis.providers = {
        "mislabelled_local": {
            "kind": "openai_compatible",
            "endpoint": "https://llm.example/v1/chat/completions",
            "models": ["test-model"],
            "text_egress": False,
        }
    }
    with pytest.raises(ValueError, match="must use a loopback endpoint"):
        analysis_processing.configured_analysis_providers(config.analysis)


def test_worker_with_different_egress_contract_cannot_claim(tmp_path: Path) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port, worker_id="provider-worker")
        complete_default_classification(host, port, media_id)
        worker_config = AppConfig()
        worker_config.asr.backend = "fake"
        worker_config.analysis.providers = {
            "local_test": {
                "kind": "openai_compatible",
                "endpoint": "http://127.0.0.1:11434/v1/chat/completions",
                "models": ["local-model"],
                "text_egress": True,
            }
        }
        descriptor = worker_runtime.build_worker_descriptor(
            worker_config,
            worker_id="provider-worker",
            mode="remote",
        )
        status, _ = post_json(host, port, "/api/workers/register", descriptor)
        assert status == 200
        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"provider": "local_test", "model": "local-model"},
        )
        assert status == 202
        status, claimed = post_json(
            host, port, "/api/workers/provider-worker/leases/claim", {}
        )
        assert status == 409
        assert claimed["error"] == "worker_not_capable"


def test_worker_with_different_endpoint_fingerprint_cannot_claim(tmp_path: Path) -> None:
    base_dir = external_analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    worker_config = AppConfig()
    worker_config.asr.backend = "fake"
    worker_config.analysis.providers = {
        "external_test": {
            "kind": "openai_compatible",
            "endpoint": "https://different.example/v1/chat/completions",
            "api_key_env": "WORKER_ONLY_KEY",
            "models": ["test-model-a"],
            "text_egress": True,
        }
    }
    descriptor = worker_runtime.build_worker_descriptor(
        worker_config,
        worker_id="provider-worker",
        mode="remote",
    )
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port, worker_id="provider-worker")
        complete_default_classification(host, port, media_id)
        status, registered = post_json(
            host, port, "/api/workers/register", descriptor
        )
        assert status == 200, registered
        status, requested = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"provider": "external_test", "model": "test-model-a"},
        )
        assert status == 202, requested
        status, claimed = post_json(
            host, port, "/api/workers/provider-worker/leases/claim", {}
        )
        assert status == 409
        assert claimed["error"] == "worker_not_capable"


@pytest.mark.parametrize("status, retry_after, attempts, waits", [
    (429, "3", 2, [3]),
    (503, None, 2, [2]),
    (429, "60", 1, []),
    (429, "Thu, 01 Jan 2099 00:00:00 GMT", 1, []),
    (401, None, 1, []),
    (403, None, 1, []),
    (500, None, 1, []),
])
def test_analysis_http_rejection_retry_is_bounded(
    monkeypatch, status, retry_after, attempts, waits
):
    import time
    from email.message import Message
    from urllib.error import HTTPError

    calls = []
    delays = []
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after

    def request(*args, **kwargs):
        calls.append(args)
        raise HTTPError("https://llm.example/api", status, "rejected", headers, None)

    monkeypatch.setattr(analysis_processing, "provider_urlopen", request)
    monkeypatch.setattr(time, "sleep", delays.append)
    with pytest.raises(HTTPError):
        analysis_processing.run_openai_compatible(
            "text", model="test-model", endpoint="https://llm.example/api"
        )
    assert len(calls) == attempts
    assert delays == waits


def test_analysis_rejection_recovers_without_changing_request(monkeypatch, caplog):
    import io
    import time
    from urllib.error import HTTPError
    calls = []
    delays = []

    def request(req, **kwargs):
        calls.append(req)
        if len(calls) == 1:
            raise HTTPError(req.full_url, 503, "private upstream details", None, None)
        return io.BytesIO(b'{"choices":[{"message":{"content":"result"}}]}')

    monkeypatch.setattr(analysis_processing, "provider_urlopen", request)
    monkeypatch.setattr(time, "sleep", delays.append)
    assert analysis_processing.run_openai_compatible(
        "text", model="test-model", endpoint="https://llm.example/api"
    ) == "result"
    assert calls[0] is calls[1]
    assert delays == [2]
    assert "503" in caplog.text
    assert "private upstream" not in caplog.text


def test_analysis_ambiguous_timeout_is_not_automatically_replayed(monkeypatch):
    calls = []

    def request(*args, **kwargs):
        calls.append(args)
        raise TimeoutError("upstream response timed out")

    monkeypatch.setattr(analysis_processing, "provider_urlopen", request)
    with pytest.raises(TimeoutError):
        analysis_processing.run_openai_compatible(
            "text", model="test-model", endpoint="https://llm.example/api"
        )
    assert len(calls) == 1
