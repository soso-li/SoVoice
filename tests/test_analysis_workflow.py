from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import socket
import stat
import subprocess
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

import sovoice.analysis_processing as analysis_processing
import sovoice.media_workflow as media_workflow
import sovoice.web as web_module
import sovoice.worker_runtime as worker_runtime
from sovoice.config import AppConfig

from test_media_workflow_api import (
    TEST_ANALYSIS_CAPABILITY,
    TEST_ANALYSIS_MODEL,
    TEST_ANALYSIS_PROVIDER,
    TEST_ANALYSIS_SPEC,
    get_text,
    post_json,
    worker_descriptor,
)
from test_web_api import get_json, make_base_dir, running_server


def analysis_base_dir(tmp_path: Path) -> Path:
    base_dir = make_base_dir(tmp_path)
    project_root = Path(__file__).resolve().parents[1]
    shutil.copy2(
        project_root / "templates" / "bibigpt.md",
        base_dir / "templates" / "bibigpt.md",
    )
    shutil.copy2(
        project_root / "templates" / "chapter.md",
        base_dir / "templates" / "chapter.md",
    )
    project_templates = project_root / "templates" / "archive" / "categories"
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
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return base_dir


@pytest.mark.parametrize("kinds", [
    ["retelling"], ["standard"], ["chapter"],
    ["retelling", "standard"], ["retelling", "chapter"], ["standard", "chapter"],
    ["retelling", "standard", "chapter"],
])
def test_automatic_summary_types_freeze_independent_requests(tmp_path: Path, kinds: list[str]) -> None:
    from sovoice.config import load_config
    from sovoice.hub_application import HubApplication

    base_dir = analysis_base_dir(tmp_path)
    cfg = load_config(base_dir)
    cfg.analysis.automation.retelling_enabled = True
    cfg.analysis.automation.summary_kinds = kinds
    store = media_workflow.MediaStore(tmp_path / "workspace")
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/automatic-summary-types"
    )
    media_id = str(media["media_id"])
    hub = HubApplication(base_dir=base_dir, config=cfg, media_store=store)

    assert hub.request_new_automatic_retelling(media_id)
    intents = store.list_auto_summary_intents()
    assert {item["summary_kind"] for item in intents} == set(kinds)
    cfg.analysis.automation.summary_kinds = ["retelling"]
    hub.request_new_automatic_retelling(media_id)
    assert store.list_auto_summary_intents() == intents
    detail = store.media_detail(media_id)
    assert detail["media"]["summary_target_statuses"] == {kind: "waiting_transcript" for kind in kinds}
    after = None
    seen = []
    while True:
        page = store.unresolved_auto_summary_intent_page(limit=1, after=after)
        seen.extend(item["summary_kind"] for item in page["items"])
        if not page["has_more"]:
            break
        after = page["next_after"]
    assert sorted(seen) == sorted(kinds)


def test_automatic_summary_failure_does_not_retry_or_block_other_types(tmp_path: Path) -> None:
    from sovoice.config import load_config
    from sovoice.hub_application import HubApplication

    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    cfg = load_config(base_dir)
    cfg.analysis.automation.retelling_enabled = True
    cfg.analysis.automation.summary_kinds = ["retelling", "standard", "chapter"]
    store = media_workflow.MediaStore(workspace)
    hub = HubApplication(base_dir=base_dir, config=cfg, media_store=store)
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        assert hub.request_new_automatic_retelling(media_id)
        _, claimed = post_json(host, port, "/api/workers/analysis-worker/leases/claim", {})
        lease = claimed["lease"]
        failed_kind = lease["summary_kind"]
        status, _ = post_json(host, port, f"/api/workers/analysis-worker/leases/{lease['lease_id']}/fail", {
            "error_code": "analysis_failed", "message": "Permanent test failure", "retryable": False,
        })
        assert status == 200
        hub.request_automatic_summary(media_id)
        assert store.media_detail(media_id)["media"]["summary_target_statuses"][failed_kind] == "failed"
        for _ in range(2):
            _, claimed = post_json(host, port, "/api/workers/analysis-worker/leases/claim", {})
            lease = claimed["lease"]
            assert lease["summary_kind"] != failed_kind
            status, _ = post_json(host, port, f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete", {
                "analysis_result": {"markdown": "摘要结果【00:00】。"}, "execution_ms": 1,
            })
            assert status == 200
        hub.retry_pending_automatic_summaries()
        hub.reconcile_auto_summaries()
        _, claimed = post_json(host, port, "/api/workers/analysis-worker/leases/claim", {})
        assert claimed["lease"] is None
        detail = store.media_detail(media_id)
        assert len(detail["summaries"]) == 2
        assert store.unresolved_auto_summary_intents()[0]["summary_kind"] == failed_kind


def test_automatic_summary_intent_upgrade_preserves_existing_request(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    store = media_workflow.MediaStore(workspace)
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/automatic-summary-upgrade"
    )
    media_id = str(media["media_id"])
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        connection.execute("DROP TABLE media_auto_summary_intents")
        connection.execute("""
            CREATE TABLE media_auto_summary_intents (
                media_id TEXT PRIMARY KEY REFERENCES media_entries(media_id) ON DELETE CASCADE,
                provider_json TEXT,
                summary_kind TEXT NOT NULL DEFAULT 'legacy',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        connection.execute(
            "INSERT INTO media_auto_summary_intents VALUES (?, NULL, 'retelling', ?, ?)",
            (media_id, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
    upgraded = media_workflow.MediaStore(workspace)
    original = upgraded.list_auto_summary_intents()[0]
    assert original["summary_kind"] == "retelling"
    assert original["created_at"] == "2026-01-01T00:00:00+00:00"
    upgraded.ensure_auto_summary_intent(media_id, summary_kind="standard")
    assert {item["summary_kind"] for item in upgraded.list_auto_summary_intents()} == {
        "retelling", "standard"
    }
    assert media_workflow.MediaStore(workspace).list_auto_summary_intents() == upgraded.list_auto_summary_intents()


def analysis_config() -> AppConfig:
    config = AppConfig()
    config.analysis.classification.platform = "local_api"
    config.analysis.classification.provider = TEST_ANALYSIS_PROVIDER
    config.analysis.classification.model = TEST_ANALYSIS_MODEL
    config.analysis.summary.platform = "local_api"
    config.analysis.summary.provider = TEST_ANALYSIS_PROVIDER
    config.analysis.summary.model = TEST_ANALYSIS_MODEL
    config.analysis.providers = {
        TEST_ANALYSIS_PROVIDER: {
            "kind": "openai_compatible",
            "endpoint": "http://127.0.0.1:11434/v1/chat/completions",
            "models": [TEST_ANALYSIS_MODEL],
            "text_egress": False,
        }
    }
    return config


def test_generation_uses_only_frozen_template_and_appended_input() -> None:
    timeline = [
        {"segment_id": "segment-1", "start_ms": 0, "end_ms": 5000, "text": "第一段。"},
        {"segment_id": "segment-2", "start_ms": 5280, "end_ms": 12000, "text": "第二段。"},
        {
            "segment_id": "segment-3",
            "start_ms": 3_661_999,
            "end_ms": 3_664_000,
            "text": "第三段。",
        },
    ]
    template = analysis_processing.AnalysisTemplate(
        template_id="02",
        content_type="viewpoint_review",
        version="v1-test",
        name="观点审查",
        content="请总结：\n{{字幕}}",
    )

    routing = analysis_processing.build_routing_prompt(
        title="测试标题",
        main_transcript="纯文本正文",
        timeline=timeline,
        templates=[template],
    )
    generation = analysis_processing.build_generation_prompt(
        timeline=timeline,
        template=template,
    )
    normalized = analysis_processing.validate_generation_result(
        analysis_processing.parse_generation_output(
            "## 结论\n作者提出了一个观点【00:00】。"
        ),
    )

    assert "你是 SoVoice 的内容类型分类器" in routing
    assert "# 正文\n\n纯文本正文" in routing
    assert '"main_transcript"' not in routing
    assert generation == (
        "请总结：\n{{字幕}}\n\n"
        "【00:00】第一段。\n"
        "【00:05】第二段。\n"
        "【01:01:01】第三段。"
    )
    assert "测试标题" not in generation
    assert "main_transcript" not in generation
    assert "timeline" not in generation
    assert "你是 SoVoice 的中文媒体分析器" not in generation
    assert "只输出完成后的 Markdown 正文" not in generation
    assert normalized["summary"].startswith("## 结论")
    assert "claims" not in normalized
    assert "citations" not in normalized


def post_declared_json_without_body(
    host: str,
    port: int,
    path: str,
    *,
    content_length: int,
) -> int:
    request = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Content-Type: application/json\r\n"
        f"Origin: http://{host}:{port}\r\n"
        f"Content-Length: {content_length}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    with socket.create_connection((host, port), timeout=2) as connection:
        connection.settimeout(1)
        connection.sendall(request)
        status_line = connection.recv(4096).split(b"\r\n", 1)[0]
    return int(status_line.split()[1])


def complete_media(
    host: str,
    port: int,
    *,
    worker_id: str = "analysis-worker",
    url: str = "https://youtu.be/analysis-summary",
) -> str:
    status, created = post_json(
        host,
        port,
        "/api/media",
        {
            "url": url,
            "metadata": {"title": "关于可靠系统的访谈"},
        },
    )
    assert status == 202
    status, _ = post_json(
        host,
        port,
        "/api/workers/register",
        worker_descriptor(worker_id, capabilities=["transcribe", "analysis"]),
    )
    assert status == 200
    status, claimed = post_json(
        host, port, f"/api/workers/{worker_id}/leases/claim", {}
    )
    assert status == 200
    lease = claimed["lease"]
    assert lease["kind"] == "transcribe"
    status, completed = post_json(
        host,
        port,
        f"/api/workers/{worker_id}/leases/{lease['lease_id']}/complete",
        {
            "main_transcript": "第一条事实。\n这是最后结论。\n",
            "srt": (
                "1\n00:00:00,000 --> 00:00:02,000\n第一条事实。\n\n"
                "2\n00:00:02,000 --> 00:00:04,000\n这是最后结论。\n"
            ),
            "media_duration_seconds": 4.0,
        },
    )
    assert status == 200
    return str(completed["media"]["media_id"])


def test_analysis_worker_registration_requires_explicit_slot(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    descriptor = worker_descriptor(
        "missing-analysis-slot-worker",
        capabilities=["transcribe", "analysis"],
    )
    descriptor["slots"].pop(TEST_ANALYSIS_CAPABILITY)

    with running_server(base_dir, workspace) as (host, port):
        status, rejected = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )

    assert status == 400
    assert rejected == {
        "error": "bad_request",
        "detail": f"slots must report {TEST_ANALYSIS_CAPABILITY} availability",
    }


def test_analysis_worker_with_zero_slot_cannot_claim(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202

        descriptor = worker_descriptor(
            "offline-analysis-worker",
            capabilities=["analysis"],
        )
        descriptor["slots"][TEST_ANALYSIS_CAPABILITY] = 0
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200

        status, claimed = post_json(
            host,
            port,
            "/api/workers/offline-analysis-worker/leases/claim",
            {},
        )

    assert status == 200
    assert claimed == {"lease": None}


def test_summary_rejects_declared_oversized_body_without_reading(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status = post_declared_json_without_body(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            content_length=64 * 1024 + 1,
        )
    assert status in {400, 413}


def test_worker_claim_rejects_declared_oversized_body_without_reading(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        complete_media(host, port)
        status = post_declared_json_without_body(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            content_length=64 * 1024 + 1,
        )
    assert status in {400, 413}


def test_invalid_worker_lease_is_rejected_without_reading_large_body(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        complete_media(host, port)
        status = post_declared_json_without_body(
            host,
            port,
            "/api/workers/analysis-worker/leases/not-current/complete",
            content_length=1024 * 1024,
        )
    assert status == 409


def test_worker_failure_invalid_lease_preflights_before_reading_body(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status = post_declared_json_without_body(
            host,
            port,
            "/api/workers/invalid-failure-worker/leases/not-a-lease/fail",
            content_length=1024 * 1024,
        )

    assert status == 409


def test_current_worker_failure_rejects_oversized_body_then_accepts_normal_failure(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        failure_path = (
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/fail"
        )

        status = post_declared_json_without_body(
            host,
            port,
            failure_path,
            content_length=web_module.MAX_WORKER_FAILURE_BODY_BYTES + 1,
        )
        assert status == 400
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        route_stage = next(
            item for item in detail["stages"] if item["kind"] == "analysis_route"
        )
        assert route_stage["status"] == "leased"
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200
        assert workers["workers"][0]["slots"][TEST_ANALYSIS_CAPABILITY] == 0

        status, failed = post_json(
            host,
            port,
            failure_path,
            {
                "error_code": "analysis_failed",
                "message": "Bearer analysis-secret /Users/example/private/report.md",
                "retryable": True,
                "execution_ms": 1,
            },
        )

    assert status == 200
    assert failed["analysis_runs"][0]["status"] == "failed"
    encoded = json.dumps(failed, ensure_ascii=False)
    assert "analysis-secret" not in encoded
    assert "/Users/example/private" not in encoded
    assert failed["analysis_runs"][0]["error_message"] == "摘要服务出错"


@pytest.mark.parametrize(
    "lease_kind",
    ["transcribe", "analysis_route", "analysis_generate"],
)
@pytest.mark.parametrize("action", ["complete", "fail"])
def test_expired_worker_lease_requeues_before_reading_oversized_body(
    tmp_path: Path,
    lease_kind: str,
    action: str,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        if lease_kind == "transcribe":
            status, _ = post_json(
                host,
                port,
                f"/api/media/{media_id}/retry",
                {"resolution": {"force_local_asr": True}},
            )
            assert status == 202
        else:
            status, _ = post_json(
                host,
                port,
                f"/api/media/{media_id}/summarize",
                {"summary_kind": "legacy"},
            )
            assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        lease = claimed["lease"]
        if lease_kind == "analysis_generate":
            assert lease["kind"] == "analysis_route"
            status, _ = post_json(
                host,
                port,
                f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
                {"route_output": "04", "execution_ms": 1},
            )
            assert status == 200
            _, claimed = post_json(
                host, port, "/api/workers/analysis-worker/leases/claim", {}
            )
            lease = claimed["lease"]
        assert lease["kind"] == lease_kind
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                """
                UPDATE processing_stages
                SET lease_expires_at = '2000-01-01T00:00:00+00:00'
                WHERE lease_id = ?
                """,
                (lease["lease_id"],),
            )

        status = post_declared_json_without_body(
            host,
            port,
            (
                "/api/workers/analysis-worker/leases/"
                f"{lease['lease_id']}/{action}"
            ),
            content_length=(
                web_module.MAX_WORKER_COMPLETION_BODY_BYTES + 1
                if action == "complete"
                else web_module.MAX_WORKER_FAILURE_BODY_BYTES + 1
            ),
        )
        assert status == 409
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        stage = next(item for item in detail["stages"] if item["kind"] == lease_kind)
        assert stage["status"] == "queued"
        assert stage["worker_id"] is None
        target_kind = {
            "transcribe": "transcribe",
            "analysis_route": "classify",
            "analysis_generate": "summarize",
        }[lease_kind]
        target = next(
            item for item in detail["targets"] if item["kind"] == target_kind
        )
        assert target["status"] == "queued"
        if lease_kind == "analysis_route":
            assert detail["analysis_runs"][0]["status"] == "queued"
            assert detail["analysis_runs"][0]["model"] == lease["model"]
            assert detail["analysis_runs"][0]["route_model"] == lease["model"]
            assert detail["analysis_runs"][0]["route_worker_id"] is None
        elif lease_kind == "analysis_generate":
            generation_run = detail["analysis_runs"][-1]
            assert generation_run["status"] == "generation_queued"
            assert generation_run["model"] == lease["model"]
            assert generation_run["route_model"] == lease["model"]
            assert generation_run["generation_worker_id"] is None
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200
        capability = "transcribe" if lease_kind == "transcribe" else TEST_ANALYSIS_CAPABILITY
        assert workers["workers"][0]["slots"][capability] == 1
        if lease_kind in {"analysis_route", "analysis_generate"}:
            different_worker = worker_descriptor(
                "different-model-worker",
                capabilities=["analysis"],
            )
            different_worker["model_revisions"][TEST_ANALYSIS_CAPABILITY] = "different-analysis-model"
            status, _ = post_json(
                host,
                port,
                "/api/workers/register",
                different_worker,
            )
            assert status == 200
            status, rejected = post_json(
                host,
                port,
                "/api/workers/different-model-worker/leases/claim",
                {},
            )
            assert status == 200
            assert rejected["lease"] is None
            status, reclaimed = post_json(
                host,
                port,
                "/api/workers/analysis-worker/leases/claim",
                {},
            )
            assert status == 200
            assert reclaimed["lease"]["kind"] == lease_kind
            assert reclaimed["lease"]["model"] == lease["model"]


@pytest.mark.parametrize(
    ("trigger", "lease_kind"),
    [
        ("list_media", "analysis_route"),
        ("media_detail", "analysis_generate"),
        ("list_workers", "analysis_route"),
        ("active_worker_leases", "analysis_generate"),
        ("claim", "analysis_route"),
    ],
)
def test_shared_expired_analysis_recovery_preserves_frozen_model(
    tmp_path: Path,
    trigger: str,
    lease_kind: str,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        lease = claimed["lease"]
        if lease_kind == "analysis_generate":
            status, _ = post_json(
                host,
                port,
                f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
                {"route_output": "04", "execution_ms": 1},
            )
            assert status == 200
            _, claimed = post_json(
                host, port, "/api/workers/analysis-worker/leases/claim", {}
            )
            lease = claimed["lease"]
        assert lease["kind"] == lease_kind
        different_worker = worker_descriptor(
            "different-model-worker",
            capabilities=["analysis"],
        )
        different_worker["model_revisions"][TEST_ANALYSIS_CAPABILITY] = "different-analysis-model"
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            different_worker,
        )
        assert status == 200
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                """
                UPDATE processing_stages
                SET lease_expires_at = '2000-01-01T00:00:00+00:00'
                WHERE lease_id = ?
                """,
                (lease["lease_id"],),
            )

        rejected = None
        if trigger == "list_media":
            status, _ = get_json(host, port, "/api/media")
        elif trigger == "media_detail":
            status, _ = get_json(host, port, f"/api/media/{media_id}")
        elif trigger == "list_workers":
            status, _ = get_json(host, port, "/api/workers")
        elif trigger == "active_worker_leases":
            restored = media_workflow.MediaStore(workspace).active_worker_leases(
                "analysis-worker"
            )
            assert restored == []
            status = 200
        else:
            status, rejected = post_json(
                host,
                port,
                "/api/workers/different-model-worker/leases/claim",
                {},
            )
        assert status == 200

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        run = (
            detail["analysis_runs"][0]
            if lease_kind == "analysis_route"
            else detail["analysis_runs"][-1]
        )
        expected_status = (
            "queued" if lease_kind == "analysis_route" else "generation_queued"
        )
        assert run["status"] == expected_status
        assert run["model"] == lease["model"]
        assert run["route_model"] == lease["model"]
        if lease_kind == "analysis_route":
            assert run["route_worker_id"] is None
        else:
            assert run["generation_worker_id"] is None
            assert run["generation_model"] is None
        workers_by_id = {
            item["worker_id"]: item
            for item in get_json(host, port, "/api/workers")[1]["workers"]
        }
        assert workers_by_id["analysis-worker"]["slots"][TEST_ANALYSIS_CAPABILITY] == 1

        if rejected is None:
            status, rejected = post_json(
                host,
                port,
                "/api/workers/different-model-worker/leases/claim",
                {},
            )
            assert status == 200
        assert rejected["lease"] is None
        status, reclaimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        assert reclaimed["lease"]["kind"] == lease_kind
        assert reclaimed["lease"]["model"] == lease["model"]


def test_same_model_claim_reclaims_its_expired_route_lease(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        expired_lease = claimed["lease"]
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                """
                UPDATE processing_stages
                SET lease_expires_at = '2000-01-01T00:00:00+00:00'
                WHERE lease_id = ?
                """,
                (expired_lease["lease_id"],),
            )

        status, reclaimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        assert reclaimed["lease"]["lease_id"] != expired_lease["lease_id"]
        assert reclaimed["lease"]["kind"] == "analysis_route"
        assert reclaimed["lease"]["model"] == expired_lease["model"]


def test_analysis_completion_accepts_route_and_generation_body_boundaries(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        route_lease = claimed["lease"]
        route_payload = {
            "route_output": "04",
            "execution_ms": 1,
            "media_duration_seconds": 1.0,
        }
        monkeypatch.setattr(
            web_module,
            "_MAX_SMALL_JSON_BODY_BYTES",
            len(json.dumps(route_payload).encode("utf-8")),
        )
        status, _ = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route_lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200

        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        generation_lease = claimed["lease"]
        generation_payload = {
            "analysis_result": valid_summary(),
            "execution_ms": 1,
            "media_duration_seconds": 1.0,
        }
        monkeypatch.setattr(
            web_module,
            "MAX_ANALYSIS_GENERATION_BODY_BYTES",
            len(json.dumps(generation_payload).encode("utf-8")),
        )
        status, completed = post_json(
            host,
            port,
            (
                "/api/workers/analysis-worker/leases/"
                f"{generation_lease['lease_id']}/complete"
            ),
            {"analysis_result": valid_summary(), "execution_ms": 1},
        )
        assert status == 200, completed
        assert completed["analysis_runs"][0]["status"] == "completed"


def valid_summary() -> dict[str, object]:
    return {"markdown": "## 总结\n媒体提出事实并给出结论。"}


def legacy_claims_summary() -> dict[str, object]:
    return {
        "language": "zh-CN",
        "claims": [
            {
                "kind": "fact",
                "text": "媒体提出了第一条事实。",
                "verification_status": "pending_verification",
                "citations": [{"start_ms": 0, "end_ms": 2000}],
            },
            {
                "kind": "conclusion",
                "text": "媒体最后给出了一项结论。",
                "verification_status": "media_expression_only",
                "citations": [{"start_ms": 2000, "end_ms": 4000}],
            },
        ],
    }


def chapter_summary(*chapters: str) -> dict[str, object]:
    return {"markdown": "\n\n".join(chapters)}


def complete_summary(
    host: str,
    port: int,
    media_id: str,
    *,
    worker_id: str = "analysis-worker",
    analysis_result: dict[str, object] | None = None,
    summary_kind: str | None = "legacy",
) -> dict[str, object]:
    payload = {"summary_kind": summary_kind} if summary_kind is not None else {}
    status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", payload)
    assert status == 202
    status, claimed = post_json(
        host, port, f"/api/workers/{worker_id}/leases/claim", {}
    )
    assert status == 200
    generate_lease = claimed["lease"]
    if generate_lease["kind"] == "analysis_route":
        status, _ = post_json(
            host,
            port,
            f"/api/workers/{worker_id}/leases/{generate_lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200
        status, claimed = post_json(
            host, port, f"/api/workers/{worker_id}/leases/claim", {}
        )
        assert status == 200
        generate_lease = claimed["lease"]
    assert generate_lease["kind"] == "analysis_generate"
    default_results = {
        "legacy": {"markdown": "## 总结\n媒体给出结论。"},
        "retelling": {"markdown": "媒体转述摘要【00:02】。"},
        "standard": {"markdown": "## 摘要\n普通摘要。"},
        "chapter": {"markdown": "## 【00:00】章节摘要\n章节正文。"},
    }
    status, completed = post_json(
        host,
        port,
        f"/api/workers/{worker_id}/leases/{generate_lease['lease_id']}/complete",
        {
            "analysis_result": analysis_result
            or default_results[summary_kind or "retelling"],
            "execution_ms": 1,
        },
    )
    assert status == 200
    return completed


def assert_summary_browser(
    host: str,
    port: int,
    media_id: str,
    **options: object,
) -> None:
    browser = subprocess.run(
        [
            "node",
            "tests/retelling_summary_browser.mjs",
            json.dumps(
                {
                    "baseUrl": f"http://{host}:{port}",
                    "mediaId": media_id,
                    **options,
                }
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert browser.returncode == 0, browser.stderr or browser.stdout


def test_default_summary_uses_retelling_without_classification(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/media",
            {
                "url": "https://youtu.be/default-retelling",
                "metadata": {"title": "关于可靠系统的访谈"},
            },
        )
        assert status == 202
        media_id = str(created["media"]["media_id"])
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor(
                "analysis-worker",
                capabilities=["transcribe", "analysis"],
            ),
        )
        assert status == 200

        status, requested = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {},
        )
        assert status == 202
        assert requested["target"]["summary_kind"] == "retelling"
        assert requested["target"]["status"] == "waiting_transcript"
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["classifications"] == []

        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        transcribe_lease = claimed["lease"]
        assert transcribe_lease["kind"] == "transcribe"
        status, rejected = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{transcribe_lease['lease_id']}/complete",
            {
                "main_transcript": "第一条事实。\n这是最后结论。\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:02,000\n第一条事实。\n\n"
                    "2\n00:00:02,000 --> 00:00:06,000\n这是最后结论。\n"
                ),
                "media_duration_seconds": 4.0,
            },
        )
        assert status == 400
        assert "media duration" in str(rejected["detail"])
        status, requested = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{transcribe_lease['lease_id']}/complete",
            {
                "main_transcript": "第一条事实。\n这是最后结论。\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:02,000\n第一条事实。\n\n"
                    "2\n00:00:02,000 --> 00:00:04,000\n这是最后结论。\n"
                ),
                "media_duration_seconds": 4.0,
            },
        )
        assert status == 200

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["media"]["target_statuses"]["summarize"] == "queued"
        assert detail["classifications"] == []
        assert detail["current_classification"] is None
        assert len(detail["analysis_runs"]) == 1
        run = detail["analysis_runs"][0]
        assert run["run_kind"] == "summary"
        assert run["summary_kind"] == "retelling"
        assert run["classification_version_id"] is None
        assert run["template_id"] == "retelling"

        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        assert lease["kind"] == "analysis_generate"
        retelling_template = (
            base_dir / "templates" / "retelling.md"
        ).read_text(encoding="utf-8").split("---", 2)[-1].strip()
        prompt = lease["input"]["prompt"]
        assert prompt.startswith(f"{retelling_template}\n\n【00:00】第一条事实。")
        assert "只输出 JSON" not in prompt
        assert '"claims"' not in prompt
        assert set(lease["input"]) == {"prompt"}
        assert prompt.endswith("【00:00】第一条事实。\n【00:02】这是最后结论。")
        assert '"precision": "exact"' not in prompt

        result = {
            "markdown": (
                "\n【视频 · 05:28 → 本文约80字】\n"
                "一句话：媒体提出事实并给出结论约 00:02，裸定位 00:02。\n\n"
                "摘要段：第一条事实之后，媒体给出了最后结论【00:02】。"
                "原片时长约 05:28。\n"
            )
        }
        status, completed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
            {"analysis_result": result, "execution_ms": 1},
        )
        assert status == 200
        current = next(
            item for item in completed["summaries"] if item["is_current"]
        )
        assert current["summary_kind"] == "retelling"
        assert current["summary"] == result["markdown"]
        assert "claims" not in current
        assert completed["classifications"] == []

        status, _, rendered = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/chatgpt_summary",
        )
        assert status == 200
        assert rendered == result["markdown"]

        assert_summary_browser(host, port, media_id, plainApproximate=True)


@pytest.mark.parametrize(
    "invalid_result",
    [
        pytest.param(legacy_claims_summary(), id="legacy-claims"),
        pytest.param({"markdown": {"not": "text"}}, id="non-string-markdown"),
    ],
)
def test_summary_completion_requires_markdown_text(
    tmp_path: Path,
    invalid_result: dict[str, object],
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"summary_kind": "retelling"},
        )
        assert status == 202
        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]

        status, rejected = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
            {"analysis_result": invalid_result, "execution_ms": 1},
        )

        assert status == 400
        assert rejected["error"] == "bad_request"
        assert "Markdown" in str(rejected["detail"])


def test_generation_lease_uses_only_srt_start_times_for_approximate_subtitles(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(
            host,
            port,
            url="https://youtu.be/approximate-caption-history",
        )
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                """
                UPDATE media_transcript_versions
                SET subtitle_source = 'platform_auto',
                    selection_basis = 'auto_original_fallback'
                WHERE media_id = ? AND is_current = 1
                """,
                (media_id,),
            )

        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"summary_kind": "retelling"},
        )
        assert status == 202
        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        assert lease["kind"] == "analysis_generate"
        assert set(lease["input"]) == {"prompt"}
        assert lease["input"]["prompt"].endswith(
            "【00:00】第一条事实。\n【00:02】这是最后结论。"
        )
        assert '"precision"' not in lease["input"]["prompt"]

        result = {
            "markdown": (
                "媒体提出了第一条事实【约 00:00】，最后给出结论【约 00:02】。"
            )
        }
        status, _ = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
            {"analysis_result": result, "execution_ms": 1},
        )
        assert status == 200
        assert_summary_browser(host, port, media_id, approximate=True)


def test_detail_opens_the_first_result_that_has_content(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port, url="https://youtu.be/standard-only")
        complete_summary(
            host,
            port,
            media_id,
            summary_kind="standard",
            analysis_result={"markdown": "## 摘要\n普通摘要。"},
        )

        browser = subprocess.run(
            [
                "node",
                "tests/detail_default_view_browser.mjs",
                json.dumps({"baseUrl": f"http://{host}:{port}", "mediaId": media_id}),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert browser.returncode == 0, browser.stderr or browser.stdout


def test_standard_summary_uses_bibigpt_without_classification_or_timestamps(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(
            host,
            port,
            url="https://youtu.be/standard-summary",
        )
        retelling = complete_summary(
            host,
            port,
            media_id,
            summary_kind="retelling",
        )
        retelling_id = next(
            item["summary_id"]
            for item in retelling["summaries"]
            if item["summary_kind"] == "retelling" and item["is_current"]
        )

        status, requested = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"summary_kind": "standard"},
        )
        assert status == 202
        assert requested["target"]["summary_kind"] == "standard"
        assert requested["target"]["status"] == "queued"

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["classifications"] == []
        run = detail["analysis_runs"][-1]
        assert run["summary_kind"] == "standard"
        assert run["classification_version_id"] is None
        assert run["template_id"] == "bibigpt"
        assert detail["client_projection"]["summaries"]["standard"] == {
            "summary_kind": "standard",
            "status": "queued",
            "available": False,
            "current_stage": "analysis_generate",
            "failure": None,
            "retry_available": False,
            "stages": {"analysis_generate": "queued"},
        }

        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        assert lease["kind"] == "analysis_generate"
        assert "AI 一键总结卡片生成器" in lease["input"]["prompt"]
        assert "普通摘要不输出时间戳" in lease["input"]["prompt"]

        result = {
            "markdown": (
                "## 摘要\n可靠系统需要明确边界。\n\n"
                "### 亮点\n- 先确认失败范围。\n\n"
                "### 思考\n- 如何缩小故障影响？\n\n"
                "### 术语解释\n- 边界：限制故障传播的范围。"
            )
        }
        status, completed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
            {"analysis_result": result, "execution_ms": 1},
        )
        assert status == 200
        current = {
            item["summary_kind"]: item
            for item in completed["summaries"]
            if item["is_current"]
        }
        assert current["retelling"]["summary_id"] == retelling_id
        assert "### 亮点" in current["standard"]["summary"]
        assert "### 思考" in current["standard"]["summary"]
        assert "### 术语解释" in current["standard"]["summary"]
        assert "【" not in current["standard"]["summary"]

        accepted_standard = analysis_processing.validate_generation_result(
            {"markdown": "模型可以不遵守模板中的时间戳约束【00:00】。"},
        )
        assert accepted_standard["summary"].endswith("【00:00】。")

        assert_summary_browser(host, port, media_id, standard=True)

        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        assert lease["kind"] == "analysis_generate"
        assert_summary_browser(host, port, media_id, standardRunning=True)
        status, failed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "普通摘要生成失败",
                "retryable": True,
            },
        )
        assert status == 200
        assert failed["media"]["summary_target_statuses"]["standard"] == "failed"
        assert failed["media"]["summary_target_statuses"]["retelling"] == "completed"
        failed_projection = failed["client_projection"]["summaries"]["standard"]
        assert failed_projection["status"] == "failed"
        assert failed_projection["failure"]["message"] == "摘要服务出错"
        assert failed_projection["retry_available"] is True

        status, retried = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"summary_kind": "standard"},
        )
        assert status == 202
        assert retried["target"]["status"] == "queued"
        assert retried["media"]["summary_target_statuses"]["standard"] == "queued"
        assert retried["media"]["summary_target_statuses"]["retelling"] == "completed"
        status, retried_detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert (
            retried_detail["client_projection"]["summaries"]["standard"]["status"]
            == "queued"
        )


def test_chapter_summary_is_independent_and_uses_chapter_prompt(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(
            host,
            port,
            url="https://youtu.be/chapter-summary",
        )
        retelling = complete_summary(
            host,
            port,
            media_id,
            summary_kind="retelling",
        )
        retelling_id = next(
            item["summary_id"]
            for item in retelling["summaries"]
            if item["summary_kind"] == "retelling" and item["is_current"]
        )

        status, requested = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"summary_kind": "chapter"},
        )
        assert status == 202
        assert requested["target"]["summary_kind"] == "chapter"
        assert requested["target"]["status"] == "queued"
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["classifications"] == []
        run = detail["analysis_runs"][-1]
        assert run["summary_kind"] == "chapter"
        assert run["classification_version_id"] is None
        assert run["template_id"] == "chapter"

        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        assert lease["kind"] == "analysis_generate"
        assert "视频章节摘要生成器" in lease["input"]["prompt"]
        assert "低价值内容" in lease["input"]["prompt"]
        assert "claim" not in lease["input"]["prompt"]

        result = chapter_summary(
            "## 【00:00】可靠系统的边界\n先确认失败范围与约束。",
            "## 【00:02】略：重复与寒暄\n略。",
        )
        status, completed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
            {"analysis_result": result, "execution_ms": 1},
        )
        assert status == 200
        current = {
            item["summary_kind"]: item
            for item in completed["summaries"]
            if item["is_current"]
        }
        assert current["retelling"]["summary_id"] == retelling_id
        assert "略：重复与寒暄" in current["chapter"]["summary"]
        assert "standard" not in current

        standard = complete_summary(
            host,
            port,
            media_id,
            summary_kind="standard",
        )
        standard_id = next(
            item["summary_id"]
            for item in standard["summaries"]
            if item["summary_kind"] == "standard" and item["is_current"]
        )
        assert_summary_browser(host, port, media_id, chapter=True)

        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        status, failed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "章节摘要生成失败",
                "retryable": True,
            },
        )
        assert status == 200
        chapter_projection = failed["client_projection"]["summaries"]["chapter"]
        assert chapter_projection["status"] == "failed"
        assert chapter_projection["failure"]["message"] == "摘要服务出错"
        current = {
            item["summary_kind"]: item
            for item in failed["summaries"]
            if item["is_current"]
        }
        assert current["retelling"]["summary_id"] == retelling_id
        assert current["standard"]["summary_id"] == standard_id

        status, retried = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"summary_kind": "chapter"},
        )
        assert status == 202
        assert retried["target"]["status"] == "queued"
        assert retried["media"]["summary_target_statuses"]["chapter"] == "queued"


def test_chapter_summary_allows_ordered_chapters_and_explicit_omissions() -> None:
    normalized = analysis_processing.validate_generation_result(
        chapter_summary(
            "## 【00:00】核心内容\n完整保留论点、条件和结论。",
            "## 【00:02】略：寒暄\n略。\n\n### 字幕不足提示\n画面信息未出现在字幕中。",
        ),
    )
    assert "略：寒暄" in normalized["summary"]

    approximate = chapter_summary("## 【约 00:00】段落章节\n正文按原顺序覆盖。")
    normalized = analysis_processing.validate_generation_result(approximate)
    assert "【约 00:00】" in normalized["summary"]

    unanchored = chapter_summary("## 【00:01】段内时间\n正文按原顺序覆盖。")
    normalized = analysis_processing.validate_generation_result(unanchored)
    assert "【00:01】" in normalized["summary"]

    untimed = chapter_summary("## 无时间章节\n正文按原顺序完整覆盖。")
    normalized = analysis_processing.validate_generation_result(untimed)
    assert "## 无时间章节" in normalized["summary"]


def test_chapter_summary_structure_is_a_prompt_constraint() -> None:
    normalized = analysis_processing.validate_generation_result(
        {"markdown": "模型没有输出章节标题，但时间点有效【00:01】。"},
    )
    assert normalized["summary"] == "模型没有输出章节标题，但时间点有效【00:01】。"


def test_summary_timestamp_text_is_not_a_completion_gate() -> None:
    for markdown in (
        "事实【00:00】。\n结论【约 00:02】。",
        "精度不一致【约 00:00】和【00:02】。",
        "时间轴外【00:05】和约 00:05。",
        "格式变体【00:60】、【约00:02】、【0:2】和裸时间 00:02。",
    ):
        normalized = analysis_processing.validate_generation_result(
            {"markdown": markdown},
        )
        assert normalized["summary"] == markdown
        assert normalized["validator_version"] == "summary-markdown-v2"


def test_summary_without_time_metadata_preserves_model_markdown() -> None:
    result = {"markdown": "没有时间元数据的转述摘要。"}
    prompt = analysis_processing.build_generation_prompt(
        timeline=[],
        template=analysis_processing.AnalysisTemplate(
            template_id="retelling",
            content_type="retelling",
            version="test",
            name="转述摘要",
            content="只基于正文转述。",
        ),
    )

    normalized = analysis_processing.validate_generation_result(result)

    assert prompt == "只基于正文转述。\n\n"
    assert "claims" not in prompt
    assert normalized["summary"] == result["markdown"]

    result["markdown"] = "没有来源却带时间【00:00】。"
    normalized = analysis_processing.validate_generation_result(result)
    assert normalized["summary"] == result["markdown"]


def test_summary_kinds_keep_independent_current_versions_and_survive_retranscription(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, invalid = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {"summary_kind": "future"},
        )
        assert status == 400
        assert invalid["error"] == "bad_request"

        completed: dict[str, object] = {}
        current_ids: dict[str, str] = {}
        for summary_kind in ("retelling", "standard", "chapter"):
            result = {
                "retelling": {
                    "markdown": "retelling 当前摘要【00:00】，最终结论【00:02】。"
                },
                "standard": {"markdown": "standard 当前摘要。"},
                "chapter": chapter_summary(
                    "## 【00:00】章节当前摘要\n章节正文。",
                    "## 【00:02】略：寒暄\n略。",
                ),
            }[summary_kind]
            completed = complete_summary(
                host,
                port,
                media_id,
                analysis_result=result,
                summary_kind=summary_kind,
            )
            current_ids[summary_kind] = next(
                item["summary_id"]
                for item in completed["summaries"]
                if item["summary_kind"] == summary_kind and item["is_current"]
            )

        assert {
            item["summary_kind"]
            for item in completed["summaries"]
            if item["is_current"]
        } == {"retelling", "standard", "chapter"}
        assert {
            item["summary_kind"]
            for item in completed["targets"]
            if item["kind"] == "summarize"
        } == {"retelling", "standard", "chapter"}
        assert {
            item["summary_kind"]
            for item in completed["analysis_runs"]
            if item["run_kind"] == "summary"
        } == {"retelling", "standard", "chapter"}

        regenerated = {"markdown": "standard 重新生成摘要。"}
        completed = complete_summary(
            host,
            port,
            media_id,
            analysis_result=regenerated,
            summary_kind="standard",
        )
        current = {
            item["summary_kind"]: item
            for item in completed["summaries"]
            if item["is_current"]
        }
        assert current["retelling"]["summary_id"] == current_ids["retelling"]
        assert current["chapter"]["summary_id"] == current_ids["chapter"]
        assert current["standard"]["summary_id"] != current_ids["standard"]
        old_standard = next(
            item
            for item in completed["summaries"]
            if item["summary_id"] == current_ids["standard"]
        )
        assert old_standard["is_current"] is False
        run_count = len(completed["analysis_runs"])
        store = media_workflow.MediaStore(workspace)
        store.enable_automatic_summary(media_id)
        store.ensure_auto_summary_intent(media_id)

        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
        )
        assert status == 202
        status, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 200
        lease = claimed["lease"]
        assert lease["kind"] == "transcribe"
        status, retranscribed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "更新后的事实。\n更新后的结论。\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:02,000\n更新后的事实。\n\n"
                    "2\n00:00:02,000 --> 00:00:04,000\n更新后的结论。\n"
                ),
                "media_duration_seconds": 4.0,
            },
        )
        assert status == 200
        assert_summary_browser(host, port, media_id, stale=True)

    assert len(retranscribed["analysis_runs"]) == run_count
    assert all(
        item["needs_refresh"]
        for item in retranscribed["summaries"]
        if item["is_current"]
    )
    assert {
        item["summary_id"]
        for item in retranscribed["summaries"]
        if item["is_current"]
    } == {item["summary_id"] for item in current.values()}

def test_startup_removes_claim_based_summaries_and_schema(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        completed = complete_summary(
            host,
            port,
            media_id,
            analysis_result={"markdown": "旧转述摘要【00:00】。"},
            summary_kind="retelling",
        )
        summary = next(item for item in completed["summaries"] if item["is_current"])
        run_id = str(summary["run_id"])

    database = workspace / "media.sqlite3"
    with sqlite3.connect(database) as connection:
        summary_row = connection.execute(
            """
            SELECT relative_path FROM media_summary_versions
            WHERE summary_id = ?
            """,
            (summary["summary_id"],),
        ).fetchone()
        current_artifact_path = workspace / str(summary_row[0])
        old_artifact_path = current_artifact_path.with_suffix(".json")
        old_artifact_bytes = json.dumps(
            {
                "analysis_run_id": run_id,
                "language": "zh-CN",
                "claims": [
                    {
                        "kind": "fact",
                        "text": "旧转述摘要【00:00】。",
                        "verification_status": "pending_verification",
                        "citations": [{"start_ms": 0, "end_ms": 2000}],
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode("utf-8")
        old_artifact_path.write_bytes(old_artifact_bytes)
        current_artifact_path.unlink()
        connection.execute(
            """
            UPDATE media_summary_versions
            SET relative_path = ?, sha256 = ?, size_bytes = ?
            WHERE summary_id = ?
            """,
            (
                str(old_artifact_path.relative_to(workspace)),
                sha256(old_artifact_bytes).hexdigest(),
                len(old_artifact_bytes),
                summary["summary_id"],
            ),
        )
        connection.executescript(
            """
            CREATE TABLE media_summary_claims (
                claim_id TEXT PRIMARY KEY,
                summary_id TEXT NOT NULL REFERENCES media_summary_versions(summary_id)
                    ON DELETE CASCADE,
                ordinal INTEGER NOT NULL,
                kind TEXT NOT NULL,
                text TEXT NOT NULL,
                verification_status TEXT NOT NULL,
                verification_label TEXT NOT NULL,
                UNIQUE (summary_id, ordinal)
            );
            CREATE TABLE media_summary_citations (
                citation_id TEXT PRIMARY KEY,
                claim_id TEXT NOT NULL REFERENCES media_summary_claims(claim_id)
                    ON DELETE CASCADE,
                ordinal INTEGER NOT NULL,
                start_ms INTEGER NOT NULL,
                end_ms INTEGER NOT NULL,
                segment_ids_json TEXT NOT NULL,
                transcript_fragment TEXT NOT NULL,
                UNIQUE (claim_id, ordinal)
            );
            """
        )
        connection.execute(
            """
            INSERT INTO media_summary_claims (
                claim_id, summary_id, ordinal, kind, text,
                verification_status, verification_label
            ) VALUES ('old-claim', ?, 1, 'fact', '旧转述摘要【00:00】。',
                      'pending_verification', '待核查')
            """,
            (summary["summary_id"],),
        )
        connection.execute(
            """
            INSERT INTO media_summary_citations (
                citation_id, claim_id, ordinal, start_ms, end_ms,
                segment_ids_json, transcript_fragment
            ) VALUES ('old-citation', 'old-claim', 1, 0, 2000,
                      '["segment-1"]', '#transcript-segment-1')
            """
        )
        target_id = str(
            connection.execute(
                "SELECT target_id FROM media_analysis_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0]
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM processing_stages WHERE target_id = ?",
            (target_id,),
        ).fetchone()[0] > 0
        assert connection.execute(
            "SELECT COUNT(*) FROM media_analysis_run_templates WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0] > 0
        now = datetime.now(UTC).isoformat()
        connection.execute(
            """
            INSERT INTO media_auto_summary_intents (
                media_id, provider_json, summary_kind, created_at, updated_at
            ) VALUES (?, NULL, 'retelling', ?, ?)
            """,
            (media_id, now, now),
        )
        connection.execute(
            "DELETE FROM media_schema_migrations WHERE name = ?",
            ("summary-markdown-only-v1",),
        )

    assert old_artifact_path.exists()
    store = media_workflow.MediaStore(workspace)
    migrated = store.media_detail(media_id)
    assert migrated["summaries"] == []
    assert all(item["run_id"] != run_id for item in migrated["analysis_runs"])
    assert migrated["client_projection"]["summary"]["status"] == "not_requested"
    assert migrated["transcript_versions"][0]["is_current"] is True
    _, transcript = store.read_artifact(media_id, "main_transcript")
    assert transcript.decode("utf-8") == "第一条事实。\n这是最后结论。\n"

    assert not old_artifact_path.exists()
    with sqlite3.connect(database) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "media_summary_claims" not in tables
        assert "media_summary_citations" not in tables
        assert connection.execute(
            "SELECT 1 FROM processing_targets WHERE target_id = ?",
            (target_id,),
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM processing_stages WHERE target_id = ?",
            (target_id,),
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM media_analysis_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM media_analysis_run_templates WHERE run_id = ?",
            (run_id,),
        ).fetchone() is None
        assert connection.execute(
            "SELECT summary_kind FROM media_auto_summary_intents WHERE media_id = ?",
            (media_id,),
        ).fetchone() == ("retelling",)
        assert connection.execute(
            "SELECT 1 FROM media_schema_migrations WHERE name = ?",
            ("summary-markdown-only-v1",),
        ).fetchone() == (1,)



def test_single_analysis_slot_is_shared_by_route_and_generation(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202

        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        route_lease = claimed["lease"]
        assert route_lease["kind"] == "analysis_route"
        status, busy = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        assert busy == {"lease": None}

        status, _ = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route_lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        generate_lease = claimed["lease"]
        assert generate_lease["kind"] == "analysis_generate"
        status, busy = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        assert busy == {"lease": None}

        status, _ = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{generate_lease['lease_id']}/complete",
            {"analysis_result": valid_summary(), "execution_ms": 1},
        )
        assert status == 200
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    assert workers["workers"][0]["slots"][TEST_ANALYSIS_CAPABILITY] == 1


def test_single_analysis_slot_serializes_concurrent_claims_and_recovers_after_failure(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_ids = [
            complete_media(host, port, url=f"https://youtu.be/analysis-slot-{suffix}")
            for suffix in ("first", "second")
        ]
        for media_id in media_ids:
            status, _ = post_json(
                host,
                port,
                f"/api/media/{media_id}/summarize",
                {"summary_kind": "legacy"},
            )
            assert status == 202

        with ThreadPoolExecutor(max_workers=2) as executor:
            claims = list(
                executor.map(
                    lambda _: post_json(
                        host,
                        port,
                        "/api/workers/analysis-worker/leases/claim",
                        {},
                    ),
                    range(2),
                )
            )

        assert [status for status, _ in claims] == [200, 200]
        leases = [payload["lease"] for _, payload in claims]
        assert sum(lease is not None for lease in leases) == 1
        route_lease = next(lease for lease in leases if lease is not None)
        assert route_lease["kind"] == "analysis_route"

        status, _ = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route_lease['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "test failure",
                "retryable": True,
            },
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )

    assert status == 200
    assert claimed["lease"]["kind"] == "analysis_route"
    assert claimed["lease"]["media_id"] != route_lease["media_id"]


@pytest.mark.parametrize("release_mode", ["complete", "fail", "expire"])
def test_analysis_slot_release_respects_downscaled_capacity(
    tmp_path: Path,
    release_mode: str,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_ids = [
            complete_media(host, port, url=f"https://youtu.be/analysis-downscale-{suffix}")
            for suffix in ("first", "second")
        ]
        for media_id in media_ids:
            status, _ = post_json(
                host,
                port,
                f"/api/media/{media_id}/summarize",
                {"summary_kind": "legacy"},
            )
            assert status == 202

        descriptor = worker_descriptor(
            "downscaled-analysis-worker",
            capabilities=["analysis"],
        )
        descriptor["slots"][TEST_ANALYSIS_CAPABILITY] = 2
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200
        leases = []
        for _ in range(2):
            status, claimed = post_json(
                host,
                port,
                "/api/workers/downscaled-analysis-worker/leases/claim",
                {},
            )
            assert status == 200
            assert claimed["lease"]["kind"] == "analysis_route"
            leases.append(claimed["lease"])

        descriptor["slots"][TEST_ANALYSIS_CAPABILITY] = 1
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200
        def release(lease: dict[str, object]) -> None:
            if release_mode == "complete":
                status, _ = post_json(
                    host,
                    port,
                    f"/api/workers/downscaled-analysis-worker/leases/{lease['lease_id']}/complete",
                    {"route_output": "04", "execution_ms": 1},
                )
                assert status == 200
            elif release_mode == "fail":
                status, _ = post_json(
                    host,
                    port,
                    f"/api/workers/downscaled-analysis-worker/leases/{lease['lease_id']}/fail",
                    {
                        "error_code": "analysis_failed",
                        "message": "test failure",
                        "retryable": True,
                    },
                )
                assert status == 200
            else:
                with sqlite3.connect(workspace / "media.sqlite3") as connection:
                    connection.execute(
                        """
                        UPDATE processing_stages
                        SET lease_expires_at = '2000-01-01T00:00:00+00:00'
                        WHERE lease_id = ?
                        """,
                        (lease["lease_id"],),
                    )
                status, _ = get_json(host, port, "/api/workers")
                assert status == 200

        release(leases[0])

        status, workers = get_json(host, port, "/api/workers")
        assert status == 200
        worker = next(
            item
            for item in workers["workers"]
            if item["worker_id"] == "downscaled-analysis-worker"
        )
        assert worker["slots"][TEST_ANALYSIS_CAPABILITY] == 0
        status, busy = post_json(
            host,
            port,
            "/api/workers/downscaled-analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        assert busy == {"lease": None}

        release(leases[1])
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    worker = next(
        item
        for item in workers["workers"]
        if item["worker_id"] == "downscaled-analysis-worker"
    )
    assert worker["slots"][TEST_ANALYSIS_CAPABILITY] == 1


def test_analysis_slot_upscale_and_duplicate_completion_do_not_overallocate(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        descriptor = worker_descriptor(
            "upscaled-analysis-worker",
            capabilities=["analysis"],
        )
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/upscaled-analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]

        descriptor["slots"][TEST_ANALYSIS_CAPABILITY] = 2
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200
        worker = next(
            item
            for item in workers["workers"]
            if item["worker_id"] == "upscaled-analysis-worker"
        )
        assert worker["slots"][TEST_ANALYSIS_CAPABILITY] == 1

        completion_path = (
            "/api/workers/upscaled-analysis-worker/leases/"
            f"{lease['lease_id']}/complete"
        )
        status, _ = post_json(
            host,
            port,
            completion_path,
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200
        status, duplicate = post_json(
            host,
            port,
            completion_path,
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 409
        assert duplicate["error"] == "lease_conflict"
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    worker = next(
        item
        for item in workers["workers"]
        if item["worker_id"] == "upscaled-analysis-worker"
    )
    assert worker["slots"][TEST_ANALYSIS_CAPABILITY] == 2


def test_analysis_slot_release_preserves_heartbeat_backpressure(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        descriptor = worker_descriptor(
            "backpressure-analysis-worker",
            capabilities=["analysis"],
        )
        descriptor["slots"][TEST_ANALYSIS_CAPABILITY] = 2
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/backpressure-analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]

        status, heartbeat = post_json(
            host,
            port,
            "/api/workers/backpressure-analysis-worker/heartbeat",
            {
                "lease_ids": [lease["lease_id"]],
                "slots": {TEST_ANALYSIS_CAPABILITY: 0},
            },
        )
        assert status == 200
        assert heartbeat["worker"]["slots"][TEST_ANALYSIS_CAPABILITY] == 0
        status, _ = post_json(
            host,
            port,
            "/api/workers/backpressure-analysis-worker/leases/"
            f"{lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    worker = next(
        item
        for item in workers["workers"]
        if item["worker_id"] == "backpressure-analysis-worker"
    )
    assert worker["slots"][TEST_ANALYSIS_CAPABILITY] == 1


def test_concurrent_analysis_releases_do_not_exceed_downscaled_capacity(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_ids = [
            complete_media(host, port, url=f"https://youtu.be/analysis-release-{suffix}")
            for suffix in ("first", "second")
        ]
        for media_id in media_ids:
            status, _ = post_json(
                host,
                port,
                f"/api/media/{media_id}/summarize",
                {"summary_kind": "legacy"},
            )
            assert status == 202
        descriptor = worker_descriptor(
            "concurrent-release-worker",
            capabilities=["analysis"],
        )
        descriptor["slots"][TEST_ANALYSIS_CAPABILITY] = 2
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200
        leases = []
        for _ in range(2):
            status, claimed = post_json(
                host,
                port,
                "/api/workers/concurrent-release-worker/leases/claim",
                {},
            )
            assert status == 200
            leases.append(claimed["lease"])
        descriptor["slots"][TEST_ANALYSIS_CAPABILITY] = 1
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    lambda lease: post_json(
                        host,
                        port,
                        "/api/workers/concurrent-release-worker/leases/"
                        f"{lease['lease_id']}/complete",
                        {"route_output": "04", "execution_ms": 1},
                    ),
                    leases,
                )
            )
        assert [status for status, _ in results] == [200, 200]
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    worker = next(
        item
        for item in workers["workers"]
        if item["worker_id"] == "concurrent-release-worker"
    )
    assert worker["slots"][TEST_ANALYSIS_CAPABILITY] == 1


def test_analysis_summary_routes_then_uses_hub_bound_versioned_template(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)

        status, requested = post_json(
            host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"}
        )
        assert status == 202
        assert requested["target"]["kind"] == "summarize"
        assert requested["target"]["status"] == "waiting_classification"

        status, route_claim = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 200
        route_lease = route_claim["lease"]
        assert route_lease["kind"] == "analysis_route"
        assert route_lease["allowed_template_ids"] == [
            "01",
            "02",
            "03",
            "04",
            "05",
            "06",
            "07",
            "08",
            "10",
        ]
        assert set(route_lease["input"]) == {"prompt"}
        serialized_input = json.dumps(route_lease["input"], ensure_ascii=False)
        assert "https://" not in serialized_input
        assert str(workspace) not in serialized_input
        assert "media_artifacts" not in serialized_input
        assert "01" in route_lease["input"]["prompt"]
        assert "10｜创作拆解型" in route_lease["input"]["prompt"]
        assert "09｜" not in route_lease["input"]["prompt"]
        assert "11｜" not in route_lease["input"]["prompt"]

        status, routed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route_lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 125},
        )
        assert status == 200
        assert routed["analysis_runs"][0]["content_type"] == "study_notes"
        assert routed["analysis_runs"][0]["template_id"] == "04"
        assert routed["current_classification"]["prompt_title"].startswith("04")
        assert routed["current_classification"]["prompt_summary"] == (
            "这条视频能学到什么？知识结构是什么？哪些概念、例子和易错点需要记住？"
        )
        template_version = routed["analysis_runs"][0]["template_version"]
        assert template_version.startswith("v1-")

        status, generate_claim = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 200
        generate_lease = generate_claim["lease"]
        assert generate_lease["kind"] == "analysis_generate"
        assert set(generate_lease["input"]) == {"prompt"}
        prompt = generate_lease["input"]["prompt"]
        assert "生成一份“视频学习笔记”" in prompt
        assert "你是 SoVoice 的中文媒体分析器" not in prompt
        assert "只输出完成后的 Markdown 正文" not in prompt
        assert "不要输出 JSON" not in prompt
        assert "待分析文本：" not in prompt
        assert "【00:00】第一条事实。" in prompt
        assert "【00:02】这是最后结论。" in prompt
        assert '"main_transcript"' not in prompt
        assert '"timeline"' not in prompt
        assert "{{字幕}}" in prompt

        analysis_result = {
            "markdown": "## 学习笔记\n媒体提出了第一条事实。\n\n媒体最后给出了一项结论。"
        }
        synced_modes: list[int] = []
        real_fsync = os.fsync

        def record_fsync(file_descriptor: int) -> None:
            synced_modes.append(os.fstat(file_descriptor).st_mode)
            real_fsync(file_descriptor)

        monkeypatch.setattr(os, "fsync", record_fsync)

        status, completed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{generate_lease['lease_id']}/complete",
            {
                "analysis_result": analysis_result,
                "execution_ms": 875,
            },
        )
        assert status == 200
        assert any(stat.S_ISREG(mode) for mode in synced_modes)
        assert any(stat.S_ISDIR(mode) for mode in synced_modes)
        assert completed["media"]["target_statuses"]["summarize"] == "completed"
        classification_run = completed["analysis_runs"][0]
        run = completed["analysis_runs"][1]
        assert classification_run["run_kind"] == "classification"
        assert classification_run["execution_ms"] == 125
        assert run["run_kind"] == "summary"
        assert run["provider"] == TEST_ANALYSIS_PROVIDER
        assert run["text_egress"] is False
        assert run["media_egress"] is False


        assert run["model"] == "test-analysis-model"
        assert run["content_type"] == "study_notes"
        assert run["template_id"] == "04"
        assert run["template_version"] == template_version
        assert run["execution_ms"] == 875
        assert run["status"] == "completed"
        assert run["validator_version"] == "summary-markdown-v2"
        summary = completed["summaries"][0]
        assert summary["language"] == "zh-CN"
        assert summary["title"] == "中文总结"
        assert summary["summary"] == analysis_result["markdown"]
        assert "claims" not in summary
        summary_artifact = workspace / "media_artifacts" / media_id / "summaries" / "0001.md"
        persisted = summary_artifact.read_text(encoding="utf-8")
        assert persisted == analysis_result["markdown"]

        status, transcript = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert transcript["transcript_versions"][0]["is_current"] is True


def test_classification_completes_independently_and_summary_reuses_it(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)

        status, requested = post_json(
            host, port, f"/api/media/{media_id}/classify", {}
        )
        assert status == 202
        assert requested["target"]["kind"] == "classify"

        status, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        route = claimed["lease"]
        assert route["kind"] == "analysis_route"
        status, classified = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 10},
        )
        assert status == 200
        assert classified["media"]["target_statuses"]["classify"] == "completed"
        assert classified["media"]["target_statuses"]["summarize"] == "not_requested"
        assert classified["current_classification"]["content_type"] == "study_notes"
        assert classified["summaries"] == []

        status, requested_summary = post_json(
            host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"}
        )
        assert status == 202
        assert requested_summary["target"]["kind"] == "summarize"
        status, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        generation = claimed["lease"]
        assert generation["kind"] == "analysis_generate"
        assert "生成一份“视频学习笔记”" in generation["input"]["prompt"]
        assert "【00:00】第一条事实。" in generation["input"]["prompt"]
        assert "【00:02】这是最后结论。" in generation["input"]["prompt"]
        assert '"timeline"' not in generation["input"]["prompt"]

        status, completed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{generation['lease_id']}/complete",
            {"analysis_result": valid_summary(), "execution_ms": 20},
        )
        assert completed["media"]["summary_preview"] == completed["summaries"][-1][
            "summary"
        ][:240]
        original_classification_id = completed["current_classification"][
            "classification_version_id"
        ]
        status, reclassification = post_json(
            host, port, f"/api/media/{media_id}/classify", {}
        )
        assert status == 202
        assert reclassification["reused"] is False
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        route = claimed["lease"]
        assert route["kind"] == "analysis_route"
        status, reclassified = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route['lease_id']}/complete",
            {"route_output": "05", "execution_ms": 10},
        )
        assert status == 200
        assert len(reclassified["classifications"]) == 2
        assert reclassified["media"]["summary_needs_refresh"] is True
        assert len(reclassified["summaries"]) == 1
        assert reclassified["summaries"][0]["classification_version_id"] == (
            original_classification_id
        )

    assert status == 200
    assert completed["media"]["target_statuses"]["summarize"] == "completed"
    assert completed["summaries"][-1]["classification_version_id"] == (
        completed["current_classification"]["classification_version_id"]
    )


def test_restart_activates_summary_left_waiting_after_classification_commit(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(
        media_workflow.MediaStore,
        "activate_waiting_summary",
        lambda self, media_id, summary_kind="legacy": None,
    )
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, requested = post_json(
            host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"}
        )
        assert status == 202
        assert requested["target"]["status"] == "waiting_classification"
        _, waiting_detail = get_json(host, port, f"/api/media/{media_id}")
        summary_target = next(
            target
            for target in waiting_detail["targets"]
            if target["kind"] == "summarize"
        )
        summary_stages = [
            stage
            for stage in waiting_detail["stages"]
            if stage["target_id"] == summary_target["target_id"]
        ]
        assert [stage["kind"] for stage in summary_stages] == [
            "analysis_generate"
        ]
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        route = claimed["lease"]
        status, completed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 10},
        )
        assert status == 200
        assert completed["media"]["target_statuses"]["summarize"] == (
            "waiting_classification"
        )

    monkeypatch.undo()
    recovered = media_workflow.MediaStore(workspace).media_detail(media_id)
    assert recovered["media"]["target_statuses"]["summarize"] == "queued"
    assert recovered["analysis_runs"][-1]["run_kind"] == "summary"
    assert recovered["analysis_runs"][-1]["classification_version_id"] == (
        recovered["current_classification"]["classification_version_id"]
    )


def test_manual_analysis_request_freezes_sole_available_worker_model(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, requested = post_json(
            host, port, f"/api/media/{media_id}/classify", {}
        )
        detail_status, detail = get_json(host, port, f"/api/media/{media_id}")
        override_status, override = post_json(
            host,
            port,
            f"/api/media/{media_id}/classify",
            {"provider": TEST_ANALYSIS_PROVIDER, "model": "another-model"},
        )

    assert status == 202
    assert requested["target"]["status"] == "queued"
    assert detail_status == 200
    assert detail["analysis_runs"][-1]["model"] == TEST_ANALYSIS_MODEL
    assert override_status == 400
    assert override["error"] == "bad_request"


def test_media_detail_displays_the_transcript_version_bound_to_current_summary(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        summarized = complete_summary(host, port, media_id)
        summary = summarized["summaries"][0]
        bound_version_id = summary["transcript_version_id"]

        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
        )
        assert status == 202
        status, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 200
        retranscribe_lease = claimed["lease"]
        assert retranscribe_lease["kind"] == "transcribe"
        status, retranscribed = post_json(
            host,
            port,
            (
                "/api/workers/analysis-worker/leases/"
                f"{retranscribe_lease['lease_id']}/complete"
            ),
            {
                "main_transcript": "第二版事实。\n第二版结论。\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:02,000\n第二版事实。\n\n"
                    "2\n00:00:02,000 --> 00:00:04,000\n第二版结论。\n"
                ),
                "media_duration_seconds": 4.0,
            },
        )
        assert status == 200
        assert [item["is_current"] for item in retranscribed["transcript_versions"]] == [
            False,
            True,
        ]
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            bound_artifact = connection.execute(
                """
                SELECT a.relative_path
                FROM media_transcript_version_artifacts AS a
                WHERE a.version_id = ? AND a.kind = 'main_transcript'
                """,
                (bound_version_id,),
            ).fetchone()
        bound_artifact_path = workspace / bound_artifact[0]
        bound_artifact_path.write_bytes(bound_artifact_path.read_bytes() + b"corrupt")
        status, _, current_transcript = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert status == 200
        assert "第二版事实。" in current_transcript

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert [item["version_id"] for item in detail["transcript_versions"]] == [
            bound_version_id,
            detail["transcript_versions"][1]["version_id"],
        ]
        assert detail["displayed_transcript_version"] == {
            "version_id": bound_version_id,
            "version": 1,
            "is_current": False,
            "bound_summary_id": summary["summary_id"],
        }
        assert detail["transcript_segments"] == []
        assert detail["displayed_transcript_error"]["code"] == (
            "artifact_integrity_unavailable"
        )
        assert "integrity" in detail["displayed_transcript_error"]["detail"]
        assert detail["summaries"][0]["transcript_version_id"] == bound_version_id


def test_completed_summary_can_be_reanalyzed_with_a_new_auditable_run(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        first_completion = complete_summary(host, port, media_id)
        first_run_id = first_completion["analysis_runs"][-1]["run_id"]
        first_summary_id = first_completion["summaries"][0]["summary_id"]

        status, requested = post_json(
            host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"}
        )
        assert status == 202
        assert requested["reused"] is False
        assert requested["target"]["status"] == "queued"
        status, requested_detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert len(requested_detail["analysis_runs"]) == 3
        assert requested_detail["analysis_runs"][1]["run_id"] == first_run_id
        assert requested_detail["analysis_runs"][1]["status"] == "completed"
        assert requested_detail["analysis_runs"][2]["status"] == "generation_queued"
        assert requested_detail["summaries"] == first_completion["summaries"]

        status, reused = post_json(
            host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"}
        )
        assert status == 200
        assert reused["reused"] is True
        status, reused_detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert len(reused_detail["analysis_runs"]) == 3

        status, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 200
        generate_lease = claimed["lease"]
        assert generate_lease["kind"] == "analysis_generate"
        second_result = {
            "markdown": (
                "重新分析确认了第一条媒体事实。\n"
                "重新分析保留了媒体最终结论。"
            )
        }
        status, completed = post_json(
            host,
            port,
            (
                "/api/workers/analysis-worker/leases/"
                f"{generate_lease['lease_id']}/complete"
            ),
            {"analysis_result": second_result, "execution_ms": 3},
        )
        assert status == 200
        assert [item["status"] for item in completed["analysis_runs"]] == [
            "completed",
            "completed",
            "completed",
        ]
        assert [item["is_current"] for item in completed["summaries"]] == [
            False,
            True,
        ]
        assert completed["summaries"][0]["summary_id"] == first_summary_id
        assert completed["summaries"][1]["summary"] == second_result["markdown"]


@pytest.mark.parametrize(
    ("client_kind", "disallowed_id"),
    [("hub", "09"), ("hub", "11"), ("local", "09"), ("local", "11")],
)
def test_worker_fails_frozen_disallowed_route_without_replacing_old_summary(
    tmp_path: Path,
    monkeypatch,
    client_kind: str,
    disallowed_id: str,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        first_completion = complete_summary(host, port, media_id)
        old_summary_id = first_completion["summaries"][0]["summary_id"]
        status, _ = post_json(host, port, f"/api/media/{media_id}/classify", {})
        assert status == 202
        client = (
            worker_runtime.HubWorkerClient(
                f"http://{host}:{port}",
                relay_temp_root=tmp_path / "relay",
            )
            if client_kind == "hub"
            else worker_runtime.LocalWorkerClient(
                media_workflow.MediaStore(workspace)
            )
        )
        route_lease = client.claim("analysis-worker")
        assert route_lease is not None
        assert route_lease["kind"] == "analysis_route"
        assert disallowed_id not in route_lease["allowed_template_ids"]
        provider_calls: list[str] = []
        failure_attempts = 0

        if client_kind == "hub":
            original_fail_analysis = client.fail_analysis

            def fail_analysis_once(*args, **kwargs):
                nonlocal failure_attempts
                failure_attempts += 1
                if failure_attempts == 1:
                    raise worker_runtime.TransientWorkerRequestError(
                        "temporary Hub transport failure"
                    )
                return original_fail_analysis(*args, **kwargs)

            monkeypatch.setattr(client, "fail_analysis", fail_analysis_once)
        else:
            original_fail_work = client.store.fail_work

            def fail_work_once(*args, **kwargs):
                nonlocal failure_attempts
                failure_attempts += 1
                if failure_attempts == 1:
                    error = sqlite3.OperationalError("database is locked")
                    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                    raise error
                return original_fail_work(*args, **kwargs)

            monkeypatch.setattr(client.store, "fail_work", fail_work_once)

        def route_once(*_args, **_kwargs) -> str:
            provider_calls.append(disallowed_id)
            return disallowed_id

        monkeypatch.setattr(analysis_processing, "run_openai_compatible", route_once)
        worker_runtime._process_analysis_lease(  # noqa: SLF001
            client,
            "analysis-worker",
            route_lease,
            config=analysis_config(),
        )

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200
        assert client.claim("analysis-worker") is None

    assert provider_calls == [disallowed_id]
    assert failure_attempts == 2
    assert [run["status"] for run in detail["analysis_runs"]] == [
        "completed",
        "completed",
        "failed",
    ]
    assert detail["analysis_runs"][2]["error_message"] == "摘要服务出错"
    assert len(detail["summaries"]) == 1
    assert detail["summaries"][0]["summary_id"] == old_summary_id
    assert detail["summaries"][0]["is_current"] is True
    assert workers["workers"][0]["slots"][TEST_ANALYSIS_CAPABILITY] == 1


@pytest.mark.parametrize("kind", ["analysis_route", "analysis_generate"])
def test_local_analysis_completion_retries_sqlite_busy_and_releases_slot(
    tmp_path: Path,
    monkeypatch,
    kind: str,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        store = media_workflow.MediaStore(workspace)
        client = worker_runtime.LocalWorkerClient(store)
        lease = client.claim("analysis-worker")
        assert lease is not None
        if kind == "analysis_generate":
            client.complete_analysis_route(
                "analysis-worker",
                str(lease["lease_id"]),
                "04",
                1,
            )
            lease = client.claim("analysis-worker")
            assert lease is not None
        assert lease["kind"] == kind

        method_name = (
            "complete_analysis_route"
            if kind == "analysis_route"
            else "complete_analysis_generation"
        )
        original_completion = getattr(store, method_name)
        completion_attempts = 0

        def complete_after_busy(*args, **kwargs):
            nonlocal completion_attempts
            completion_attempts += 1
            if completion_attempts == 1:
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            return original_completion(*args, **kwargs)

        monkeypatch.setattr(store, method_name, complete_after_busy)
        provider_calls = 0
        parse_calls = 0
        original_parse_route = analysis_processing.parse_route_output

        def run_openai_compatible(*_args, **_kwargs) -> str:
            nonlocal provider_calls
            provider_calls += 1
            return "04" if kind == "analysis_route" else "valid-json"

        def parse_route(value: str, allowed: set[str]) -> str:
            nonlocal parse_calls
            parse_calls += 1
            return original_parse_route(value, allowed)

        def parse_generation(_value: str) -> dict[str, object]:
            nonlocal parse_calls
            parse_calls += 1
            return valid_summary()

        monkeypatch.setattr(analysis_processing, "run_openai_compatible", run_openai_compatible)
        monkeypatch.setattr(analysis_processing, "parse_route_output", parse_route)
        monkeypatch.setattr(
            analysis_processing,
            "parse_generation_output",
            parse_generation,
        )
        worker_runtime._process_analysis_lease(  # noqa: SLF001
            client,
            "analysis-worker",
            lease,
            config=analysis_config(),
        )
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    assert provider_calls == 1
    assert parse_calls == 1
    assert completion_attempts == 2
    assert detail["analysis_runs"][0]["status"] == "completed"
    assert detail["analysis_runs"][-1]["status"] == (
        "generation_queued" if kind == "analysis_route" else "completed"
    )
    assert workers["workers"][0]["slots"][TEST_ANALYSIS_CAPABILITY] == 1


@pytest.mark.parametrize(
    ("artifact_name", "before", "after"),
    [
        ("main_transcript.txt", "第一条事实", "第三条事实"),
        ("transcript.srt", "第一条事实", "第三条事实"),
    ],
)
def test_summary_claim_reverifies_pinned_transcript_artifacts_before_leasing(
    tmp_path: Path,
    artifact_name: str,
    before: str,
    after: str,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        artifact = next(
            (workspace / "media_artifacts" / media_id / "versions").rglob(
                artifact_name
            )
        )
        original = artifact.read_bytes()
        tampered = original.decode("utf-8").replace(before, after, 1).encode("utf-8")
        assert len(tampered) == len(original)
        artifact.write_bytes(tampered)

        status, rejected = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 500
        assert rejected["error"] == "artifact_integrity_failed"
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        route_stage = next(
            item for item in detail["stages"] if item["kind"] == "analysis_route"
        )
        assert route_stage["status"] == "queued"
        assert route_stage["worker_id"] is None
        assert detail["analysis_runs"][0]["model"] == "test-analysis-model"
        assert detail["analysis_runs"][0]["route_model"] == "test-analysis-model"


def test_analysis_claim_does_not_hold_write_lock_while_reading_transcript(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    entered = Event()
    release = Event()
    original = media_workflow._transcript_version_content

    def blocking_transcript(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        monkeypatch.setattr(
            media_workflow,
            "_transcript_version_content",
            blocking_transcript,
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            claimed = executor.submit(
                post_json,
                host,
                port,
                "/api/workers/analysis-worker/leases/claim",
                {},
            )
            assert entered.wait(timeout=5)
            try:
                with sqlite3.connect(workspace / "media.sqlite3", timeout=0.2) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute(
                        "UPDATE media_entries SET source_availability = source_availability "
                        "WHERE media_id = ?",
                        (media_id,),
                    )
            finally:
                release.set()
            status, response = claimed.result(timeout=5)
        assert status == 200
        assert response["lease"]["kind"] == "analysis_route"


def test_media_detail_does_not_hold_write_lock_while_reading_transcript(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    entered = Event()
    release = Event()
    original_open = Path.open

    def blocking_open(path: Path, *args, **kwargs):
        if (
            workspace in path.parents
            and "versions" in path.parts
            and path.suffix in {".txt", ".srt"}
        ):
            entered.set()
            assert release.wait(timeout=5)
        return original_open(path, *args, **kwargs)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        monkeypatch.setattr(Path, "open", blocking_open)
        with ThreadPoolExecutor(max_workers=1) as executor:
            detail_request = executor.submit(
                get_json,
                host,
                port,
                f"/api/media/{media_id}",
            )
            assert entered.wait(timeout=5)
            try:
                with sqlite3.connect(
                    workspace / "media.sqlite3",
                    timeout=0.2,
                ) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute(
                        """
                        UPDATE media_transcript_version_artifacts
                        SET sha256 = ?
                        WHERE kind = 'main_transcript' AND version_id IN (
                            SELECT version_id FROM media_transcript_versions
                            WHERE media_id = ?
                        )
                        """,
                        ("0" * 64, media_id),
                    )
            finally:
                release.set()
            status, detail = detail_request.result(timeout=5)

    assert status == 200
    assert detail["displayed_transcript_error"] is None
    assert [item["text"] for item in detail["transcript_segments"]] == [
        "第一条事实。",
        "这是最后结论。",
    ]


def test_analysis_claim_rejects_snapshot_drift_and_requeues_current_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    entered = Event()
    release = Event()
    original = media_workflow.build_routing_prompt

    def blocking_prompt(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        monkeypatch.setattr(media_workflow, "build_routing_prompt", blocking_prompt)
        with ThreadPoolExecutor(max_workers=1) as executor:
            claimed = executor.submit(
                post_json,
                host,
                port,
                "/api/workers/analysis-worker/leases/claim",
                {},
            )
            assert entered.wait(timeout=5)
            try:
                with sqlite3.connect(workspace / "media.sqlite3") as writer:
                    artifact = writer.execute(
                        """
                        SELECT a.version_id, a.kind, a.size_bytes
                        FROM media_transcript_version_artifacts AS a
                        JOIN media_transcript_versions AS v
                          ON v.version_id = a.version_id
                        WHERE v.media_id = ? AND a.kind = 'main_transcript'
                        """,
                        (media_id,),
                    ).fetchone()
                    writer.execute(
                        """
                        UPDATE media_transcript_version_artifacts
                        SET size_bytes = ? WHERE version_id = ? AND kind = ?
                        """,
                        (artifact[2] + 1, artifact[0], artifact[1]),
                    )
            finally:
                release.set()
            status, rejected = claimed.result(timeout=5)
        assert status == 409
        assert rejected["error"] == "lease_conflict"
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        route_stage = next(
            item for item in detail["stages"] if item["kind"] == "analysis_route"
        )
        assert route_stage["status"] == "queued"
        assert route_stage["worker_id"] is None


def test_active_analysis_lease_crossing_expiry_is_requeued_without_payload(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    clock = [datetime(2026, 1, 1, tzinfo=UTC)]
    entered = Event()
    release = Event()
    original = media_workflow.build_routing_prompt
    monkeypatch.setattr(media_workflow, "_utc_now", lambda: clock[0])

    def blocking_prompt(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        lease = claimed["lease"]
        monkeypatch.setattr(media_workflow, "build_routing_prompt", blocking_prompt)
        with ThreadPoolExecutor(max_workers=1) as executor:
            registered = executor.submit(
                post_json,
                host,
                port,
                "/api/workers/register",
                worker_descriptor(
                    "analysis-worker", capabilities=["transcribe", "analysis"]
                ),
            )
            assert entered.wait(timeout=5)
            clock[0] += timedelta(seconds=61)
            release.set()
            status, restored = registered.result(timeout=5)
        assert status == 200
        assert restored["leases"] == []
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        route_stage = next(
            item for item in detail["stages"] if item["kind"] == "analysis_route"
        )
        assert route_stage["status"] == "queued"
        assert route_stage["worker_id"] is None
        assert detail["analysis_runs"][0]["model"] == lease["model"]
        assert detail["analysis_runs"][0]["route_model"] == lease["model"]
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200
        assert workers["workers"][0]["slots"][TEST_ANALYSIS_CAPABILITY] == 1


def test_active_analysis_lease_accepts_heartbeat_expiry_extension(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    clock = [datetime(2026, 1, 1, tzinfo=UTC)]
    entered = Event()
    release = Event()
    original = media_workflow.build_routing_prompt
    monkeypatch.setattr(media_workflow, "_utc_now", lambda: clock[0])

    def blocking_prompt(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        lease = claimed["lease"]
        monkeypatch.setattr(media_workflow, "build_routing_prompt", blocking_prompt)
        with ThreadPoolExecutor(max_workers=1) as executor:
            registered = executor.submit(
                post_json,
                host,
                port,
                "/api/workers/register",
                worker_descriptor(
                    "analysis-worker", capabilities=["transcribe", "analysis"]
                ),
            )
            assert entered.wait(timeout=5)
            clock[0] += timedelta(seconds=30)
            status, heartbeat = post_json(
                host,
                port,
                "/api/workers/analysis-worker/heartbeat",
                {"lease_ids": [lease["lease_id"]]},
            )
            assert status == 200
            renewed_expiry = heartbeat["leases"][0]["expires_at"]
            release.set()
            status, restored = registered.result(timeout=5)
        assert status == 200
        assert len(restored["leases"]) == 1
        assert restored["leases"][0]["lease_id"] == lease["lease_id"]
        assert restored["leases"][0]["expires_at"] == renewed_expiry
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        route_stage = next(
            item for item in detail["stages"] if item["kind"] == "analysis_route"
        )
        assert route_stage["status"] == "leased"
        assert route_stage["worker_id"] == "analysis-worker"


def test_active_analysis_lease_does_not_compensate_replacement_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    entered = Event()
    release = Event()
    original = media_workflow.build_routing_prompt

    def blocking_prompt(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        original_lease = claimed["lease"]
        store = media_workflow.MediaStore(workspace)
        monkeypatch.setattr(media_workflow, "build_routing_prompt", blocking_prompt)
        with ThreadPoolExecutor(max_workers=1) as executor:
            restored = executor.submit(
                store.active_worker_leases,
                "analysis-worker",
            )
            assert entered.wait(timeout=5)
            try:
                with sqlite3.connect(workspace / "media.sqlite3") as writer:
                    writer.execute(
                        """
                        UPDATE processing_stages SET lease_id = 'replacement-lease'
                        WHERE lease_id = ?
                        """,
                        (original_lease["lease_id"],),
                    )
            finally:
                release.set()
            with pytest.raises(media_workflow.LeaseConflictError):
                restored.result(timeout=5)

        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            replacement = connection.execute(
                """
                SELECT lease_id, worker_id, status FROM processing_stages
                WHERE stage_id = ?
                """,
                (original_lease["stage_id"],),
            ).fetchone()
        assert replacement == ("replacement-lease", "analysis-worker", "leased")


def test_analysis_completion_does_not_hold_write_lock_while_validating(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    entered = Event()
    release = Event()
    original = media_workflow.validate_generation_result

    def blocking_validator(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        route_lease = claimed["lease"]
        assert route_lease["kind"] == "analysis_route"
        status, _ = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route_lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        generation_lease = claimed["lease"]
        assert generation_lease["kind"] == "analysis_generate"
        monkeypatch.setattr(
            media_workflow,
            "validate_generation_result",
            blocking_validator,
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            completed = executor.submit(
                post_json,
                host,
                port,
                (
                    "/api/workers/analysis-worker/leases/"
                    f"{generation_lease['lease_id']}/complete"
                ),
                {"analysis_result": valid_summary(), "execution_ms": 1},
            )
            assert entered.wait(timeout=5)
            try:
                with sqlite3.connect(workspace / "media.sqlite3", timeout=0.2) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute(
                        "UPDATE media_entries SET source_availability = source_availability "
                        "WHERE media_id = ?",
                        (media_id,),
                    )
            finally:
                release.set()
            status, response = completed.result(timeout=5)
        assert status == 200
        assert response["summaries"][0]["is_current"] is True


def test_analysis_completion_rejects_drift_cleans_temp_and_is_idempotent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    entered = Event()
    release = Event()
    original = media_workflow.validate_generation_result

    def blocking_validator(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        route_lease = claimed["lease"]
        status, _ = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route_lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        generation_lease = claimed["lease"]
        completion_path = (
            "/api/workers/analysis-worker/leases/"
            f"{generation_lease['lease_id']}/complete"
        )
        completion_payload = {
            "analysis_result": valid_summary(),
            "execution_ms": 1,
        }
        monkeypatch.setattr(
            media_workflow,
            "validate_generation_result",
            blocking_validator,
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            completed = executor.submit(
                post_json,
                host,
                port,
                completion_path,
                completion_payload,
            )
            assert entered.wait(timeout=5)
            try:
                with sqlite3.connect(workspace / "media.sqlite3") as writer:
                    artifact = writer.execute(
                        """
                        SELECT a.version_id, a.kind, a.size_bytes
                        FROM media_transcript_version_artifacts AS a
                        JOIN media_transcript_versions AS v
                          ON v.version_id = a.version_id
                        WHERE v.media_id = ? AND a.kind = 'main_transcript'
                        """,
                        (media_id,),
                    ).fetchone()
                    writer.execute(
                        """
                        UPDATE media_transcript_version_artifacts
                        SET size_bytes = ? WHERE version_id = ? AND kind = ?
                        """,
                        (artifact[2] + 1, artifact[0], artifact[1]),
                    )
            finally:
                release.set()
            status, rejected = completed.result(timeout=5)
        assert status == 409
        assert rejected["error"] == "lease_conflict"
        summary_dir = workspace / "media_artifacts" / media_id / "summaries"
        assert not summary_dir.exists() or list(summary_dir.iterdir()) == []

        with sqlite3.connect(workspace / "media.sqlite3") as writer:
            writer.execute(
                """
                UPDATE media_transcript_version_artifacts
                SET size_bytes = ? WHERE version_id = ? AND kind = ?
                """,
                (artifact[2], artifact[0], artifact[1]),
            )
        status, completed = post_json(
            host,
            port,
            completion_path,
            completion_payload,
        )
        assert status == 200
        assert len(completed["summaries"]) == 1
        assert [path.name for path in summary_dir.iterdir()] == ["0001.md"]

        status, duplicate = post_json(
            host,
            port,
            completion_path,
            completion_payload,
        )
        assert status == 409
        assert duplicate["error"] == "lease_conflict"
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert len(detail["summaries"]) == 1
        assert [path.name for path in summary_dir.iterdir()] == ["0001.md"]


def test_analysis_summary_publish_recovers_orphan_after_process_crash(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class SimulatedProcessCrash(BaseException):
        pass

    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        first_completion = complete_summary(host, port, media_id)
        summary_dir = workspace / "media_artifacts" / media_id / "summaries"
        referenced_summary = summary_dir / "0001.md"
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                """
                UPDATE media_summary_versions SET version_number = 9999
                WHERE summary_id = ?
                """,
                (first_completion["summaries"][0]["summary_id"],),
            )
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        generation_lease = claimed["lease"]
        assert generation_lease["kind"] == "analysis_generate"
        store = media_workflow.MediaStore(workspace)
        original = media_workflow._set_analysis_stage_status

        def crash_after_rename(*args, **kwargs):
            if kwargs.get("status") == "completed":
                raise SimulatedProcessCrash
            return original(*args, **kwargs)

        monkeypatch.setattr(
            media_workflow,
            "_set_analysis_stage_status",
            crash_after_rename,
        )
        with pytest.raises(SimulatedProcessCrash):
            store.complete_analysis_generation(
                "analysis-worker",
                generation_lease["lease_id"],
                valid_summary(),
                execution_ms=1,
            )

        orphan = summary_dir / "10000.md"
        assert orphan.exists()
        assert referenced_summary.exists()
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM media_summary_versions WHERE media_id = ?",
                (media_id,),
            ).fetchone()[0] == 1
        stale_temp = summary_dir / ".stale-run.0123456789abcdef0123456789abcdef.tmp"
        stale_temp.write_text("stale", encoding="utf-8")

        monkeypatch.setattr(media_workflow, "_set_analysis_stage_status", original)
        recovered_store = media_workflow.MediaStore(workspace)
        assert not orphan.exists()
        assert not stale_temp.exists()
        assert referenced_summary.exists()
        completed = recovered_store.complete_analysis_generation(
            "analysis-worker",
            generation_lease["lease_id"],
            valid_summary(),
            execution_ms=1,
        )
        assert len(completed["summaries"]) == 2
        assert completed["summaries"][-1]["version"] == 10000
        assert sorted(path.name for path in summary_dir.iterdir()) == [
            "0001.md",
            "10000.md",
        ]

        media_workflow.MediaStore(workspace)
        assert orphan.exists()
        assert referenced_summary.exists()
        with pytest.raises(media_workflow.LeaseConflictError):
            recovered_store.complete_analysis_generation(
                "analysis-worker",
                generation_lease["lease_id"],
                valid_summary(),
                execution_ms=1,
            )


def test_summary_startup_recovery_does_not_hold_database_lock_while_deleting(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace = tmp_path / "workspace"
    media_workflow.MediaStore(workspace)
    summary_dir = workspace / "media_artifacts" / "media-a" / "summaries"
    summary_dir.mkdir(parents=True)
    orphan = summary_dir / "0001.json"
    large_orphan = summary_dir / "10000.json"
    invalid_names = [
        summary_dir / "abcde.json",
        summary_dir / "10000.json.bak",
        summary_dir / "summary.json",
    ]
    for path in [orphan, large_orphan, *invalid_names]:
        path.write_text("orphan", encoding="utf-8")

    entered = Event()
    release = Event()
    original_unlink = Path.unlink

    def blocking_unlink(path: Path, *args, **kwargs):
        if path.parent == summary_dir:
            entered.set()
            assert release.wait(timeout=5)
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", blocking_unlink)
    with ThreadPoolExecutor(max_workers=1) as executor:
        recovery = executor.submit(media_workflow.MediaStore, workspace)
        assert entered.wait(timeout=5)
        try:
            with sqlite3.connect(
                workspace / "media.sqlite3",
                timeout=0.2,
            ) as writer:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("CREATE TABLE recovery_lock_probe(value TEXT)")
        finally:
            release.set()
        recovery.result(timeout=5)

    assert not orphan.exists()
    assert not large_orphan.exists()
    assert all(path.exists() for path in invalid_names)
    assert not any("quarantine" in path.name for path in summary_dir.iterdir())


def test_summary_startup_recovery_resumes_quarantine_cleanup(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace = tmp_path / "workspace"
    media_workflow.MediaStore(workspace)
    summary_dir = workspace / "media_artifacts" / "media-a" / "summaries"
    summary_dir.mkdir(parents=True)
    orphan = summary_dir / "10000.json"
    orphan.write_text("orphan", encoding="utf-8")
    original_unlink = Path.unlink

    def interrupted_unlink(path: Path, *args, **kwargs):
        if path.parent == summary_dir:
            raise OSError("simulated process interruption")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", interrupted_unlink)
    with pytest.raises(OSError, match="simulated process interruption"):
        media_workflow.MediaStore(workspace)

    assert not orphan.exists()
    quarantine = [
        path for path in summary_dir.iterdir() if "quarantine" in path.name
    ]
    assert len(quarantine) == 1

    monkeypatch.setattr(Path, "unlink", original_unlink)
    media_workflow.MediaStore(workspace)
    assert list(summary_dir.iterdir()) == []


def test_summary_completion_succeeds_when_post_commit_quarantine_cleanup_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        route_lease = claimed["lease"]
        status, _ = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{route_lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200
        _, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        generation_lease = claimed["lease"]
        completion_path = (
            "/api/workers/analysis-worker/leases/"
            f"{generation_lease['lease_id']}/complete"
        )
        completion_payload = {
            "analysis_result": valid_summary(),
            "execution_ms": 2,
        }
        summary_dir = workspace / "media_artifacts" / media_id / "summaries"
        summary_dir.mkdir(parents=True)
        final_path = summary_dir / "0001.md"
        final_path.write_text("orphan", encoding="utf-8")
        original_unlink = Path.unlink

        def fail_quarantine_unlink(path: Path, *args, **kwargs):
            if path.name.endswith(".summary-quarantine"):
                raise OSError("simulated quarantine cleanup failure")
            return original_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail_quarantine_unlink)
        status, completed = post_json(
            host,
            port,
            completion_path,
            completion_payload,
        )

        assert status == 200
        assert len(completed["summaries"]) == 1
        assert "claims" not in completed["summaries"][0]
        assert len(completed["analysis_runs"]) == 2
        summary_run = next(
            run for run in completed["analysis_runs"] if run["run_kind"] == "summary"
        )
        assert summary_run["status"] == "completed"
        generation_stage = next(
            item for item in completed["stages"] if item["kind"] == "analysis_generate"
        )
        assert generation_stage["status"] == "completed"
        assert final_path.read_text(encoding="utf-8") == valid_summary()["markdown"]
        final_bytes = final_path.read_bytes()
        quarantine_paths = [
            path for path in summary_dir.iterdir() if "quarantine" in path.name
        ]
        assert len(quarantine_paths) == 1
        assert [path.name for path in summary_dir.glob("*.md")] == ["0001.md"]

        status, duplicate = post_json(
            host,
            port,
            completion_path,
            completion_payload,
        )
        assert status == 409
        assert duplicate["error"] == "lease_conflict"

        monkeypatch.setattr(Path, "unlink", original_unlink)
        media_workflow.MediaStore(workspace)
        assert not quarantine_paths[0].exists()
        assert final_path.read_bytes() == final_bytes
        status, recovered = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert recovered["summaries"] == completed["summaries"]
        assert recovered["analysis_runs"] == completed["analysis_runs"]


def test_invalid_analysis_route_fails_analysis_without_default_or_transcript_damage(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        status, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        lease = claimed["lease"]

        status, busy = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 200
        assert busy == {"lease": None}

        status, rejected = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
            {"route_output": "I choose 04", "execution_ms": 12},
        )
        assert status == 400
        assert rejected["error"] == "bad_request"

        status, failed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "Analysis routing did not return exactly one template id",
                "retryable": True,
            },
        )
        assert status == 200
        assert failed["media"]["inbox_status"] == "readable"
        assert failed["media"]["target_statuses"]["transcribe"] == "completed"
        assert failed["media"]["target_statuses"]["classify"] == "failed"
        assert (
            failed["media"]["target_statuses"]["summarize"]
            == "waiting_classification"
        )
        assert failed["analysis_runs"][0]["status"] == "failed"
        assert failed["analysis_runs"][0]["model"] == "test-analysis-model"
        assert failed["analysis_runs"][0]["template_id"] is None
        assert any(item["kind"] == "main_transcript" for item in failed["artifacts"])
        assert failed["transcript_versions"][0]["is_current"] is True
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200
        assert workers["workers"][0]["slots"][TEST_ANALYSIS_CAPABILITY] == 1

        status, retried = post_json(
            host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"}
        )
        assert status == 202
        assert retried["reused"] is False
        status, claimed_again = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 200
        assert claimed_again["lease"]["kind"] == "analysis_route"
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert len(detail["analysis_runs"]) == 2


def test_automatic_summary_reuses_current_completed_version_after_later_failure(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        complete_summary(host, port, media_id)

        status, requested = post_json(
            host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"}
        )
        assert status == 202
        assert requested["reused"] is False
        status, claimed = post_json(
            host, port, "/api/workers/analysis-worker/leases/claim", {}
        )
        assert status == 200
        status, failed = post_json(
            host,
            port,
            f"/api/workers/analysis-worker/leases/{claimed['lease']['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "later explicit analysis failed",
                "retryable": True,
            },
        )
        assert status == 200
        assert failed["media"]["target_statuses"]["summarize"] == "failed"

    store = media_workflow.MediaStore(workspace)
    templates = analysis_processing.load_analysis_templates(base_dir)
    _, target, reused = store.request_summary(
        media_id,
        templates,
        provider_spec=TEST_ANALYSIS_SPEC,
        classification_provider_spec=TEST_ANALYSIS_SPEC,
        reuse_completed=True,
    )
    assert reused is True
    assert target["status"] == "failed"
    assert len(store.media_detail(media_id)["analysis_runs"]) == 3

    _, _, explicit_reused = store.request_summary(
        media_id,
        templates,
        provider_spec=TEST_ANALYSIS_SPEC,
        classification_provider_spec=TEST_ANALYSIS_SPEC,
    )
    assert explicit_reused is False
    assert len(store.media_detail(media_id)["analysis_runs"]) == 4


def test_summary_markdown_must_not_be_empty() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        analysis_processing.validate_generation_result({"markdown": ""})


def test_summary_markdown_has_a_two_megabyte_limit() -> None:
    result = {"markdown": "系统" * (1024 * 1024 + 1)}

    with pytest.raises(ValueError, match="exceeds size limit"):
        analysis_processing.validate_generation_result(result)


def test_worker_analysis_seam_uses_only_hub_prompt_and_reports_invalid_route(
    tmp_path: Path,
    monkeypatch,
) -> None:
    prompts: list[str] = []

    def fake_provider(prompt: str, **_kwargs) -> str:
        prompts.append(prompt)
        assert _kwargs["model"] == "test-analysis-model"
        return "not-a-template"

    class Client:
        completed = False
        failure: tuple[str, str] | None = None

        def heartbeat(self, *_args):
            return None

        def complete_analysis_route(self, *_args, **_kwargs):
            self.completed = True

        def fail_analysis(self, _worker_id, _lease_id, message, _execution_ms):
            self.failure = ("analysis_failed", message)
            return {}

    client = Client()
    monkeypatch.setattr(analysis_processing, "run_openai_compatible", fake_provider)
    worker_runtime._process_worker_lease(  # noqa: SLF001
        client,  # type: ignore[arg-type]
        SimpleNamespace(config=analysis_config(), base_dir=tmp_path),
        "worker",
        {
            "lease_id": "lease",
            "kind": "analysis_route",
            "allowed_template_ids": ["04"],
            "provider": TEST_ANALYSIS_PROVIDER,
            "provider_config_fingerprint": TEST_ANALYSIS_SPEC.config_fingerprint,
            "model": TEST_ANALYSIS_MODEL,
            "input": {"prompt": "SAFE TEXT ONLY"},
        },
    )

    assert prompts == ["SAFE TEXT ONLY"]
    assert client.completed is False
    assert client.failure is not None
    assert client.failure[0] == "analysis_failed"


@pytest.mark.parametrize("kind", ["analysis_route", "analysis_generate"])
@pytest.mark.parametrize(
    "retry_result",
    [
        "success",
        "terminal-conflict",
    ],
)
def test_analysis_completion_retries_frozen_payload_without_recomputing(
    monkeypatch,
    kind: str,
    retry_result: str,
) -> None:
    class Client:
        heartbeat_calls = 0
        completion_calls = 0
        failure_calls = 0
        completion_times: list[float] = []
        completion_heartbeats: list[int] = []
        completion_payloads: list[object] = []

        def heartbeat(self, *_args):
            self.heartbeat_calls += 1

        def _complete(self, payload: object) -> None:
            self.completion_calls += 1
            self.completion_times.append(monotonic())
            self.completion_heartbeats.append(self.heartbeat_calls)
            self.completion_payloads.append(payload)
            if self.completion_calls == 1:
                raise worker_runtime.TransientWorkerRequestError(
                    "temporary completion transport failure"
                )
            if retry_result == "terminal-conflict":
                raise worker_runtime.TerminalWorkerRequestError(
                    "Hub rejected worker request (409): lease conflict"
                )

        def complete_analysis_route(
            self, _worker_id, _lease_id, payload, _execution_ms
        ):
            self._complete(payload)

        def complete_analysis_generation(
            self, _worker_id, _lease_id, payload, _execution_ms
        ):
            self._complete(payload)

        def fail_analysis(self, *_args):
            self.failure_calls += 1
            raise AssertionError("successful analysis must not be reported as failed")

    client = Client()
    provider_calls = 0
    parse_calls = 0

    def run_openai_compatible(*_args, **_kwargs) -> str:
        nonlocal provider_calls
        provider_calls += 1
        return "ok"

    def parse_route(*_args, **_kwargs) -> str:
        nonlocal parse_calls
        parse_calls += 1
        return "04"

    def parse_generation(*_args, **_kwargs) -> dict[str, object]:
        nonlocal parse_calls
        parse_calls += 1
        return {"markdown": "raw Markdown"}

    monkeypatch.setattr(analysis_processing, "run_openai_compatible", run_openai_compatible)
    monkeypatch.setattr(analysis_processing, "parse_route_output", parse_route)
    monkeypatch.setattr(analysis_processing, "parse_generation_output", parse_generation)
    monkeypatch.setattr(
        analysis_processing,
        "validate_generation_result",
        lambda _result, **_kwargs: {"summary": "normalized"},
    )
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.002)
    lease = {
        "lease_id": "completion-retry-lease",
        "kind": kind,
        "provider": TEST_ANALYSIS_PROVIDER,
        "provider_config_fingerprint": TEST_ANALYSIS_SPEC.config_fingerprint,
        "model": TEST_ANALYSIS_MODEL,
        "input": {"prompt": "安全提示"},
    }
    if kind == "analysis_route":
        lease["allowed_template_ids"] = ["04"]
    else:
        lease["summary_kind"] = "retelling"

    if retry_result == "terminal-conflict":
        with pytest.raises(worker_runtime.TerminalWorkerRequestError):
            worker_runtime._process_analysis_lease(  # noqa: SLF001
                client,  # type: ignore[arg-type]
                "worker",
                lease,
                config=analysis_config(),
            )
    else:
        worker_runtime._process_analysis_lease(  # noqa: SLF001
            client,  # type: ignore[arg-type]
            "worker",
            lease,
            config=analysis_config(),
        )

    assert provider_calls == 1
    assert parse_calls == 1
    assert client.completion_calls == 2
    assert client.failure_calls == 0
    assert client.completion_times[1] - client.completion_times[0] >= 0.015
    assert client.completion_heartbeats[1] > client.completion_heartbeats[0]
    assert client.completion_payloads[0] is client.completion_payloads[1]
    if kind == "analysis_generate":
        assert client.completion_payloads[0] == {"markdown": "raw Markdown"}


@pytest.mark.parametrize(
    ("kind", "route_output"),
    [
        ("analysis_route", "09"),
        ("analysis_route", "11"),
        ("analysis_generate", "not-json"),
    ],
)
@pytest.mark.parametrize("retry_result", ["success", "terminal-conflict"])
def test_analysis_failure_retries_frozen_report_without_recomputing(
    monkeypatch,
    kind: str,
    route_output: str,
    retry_result: str,
) -> None:
    class Client:
        heartbeat_calls = 0
        failure_calls: list[tuple[str, str, str, int]] = []
        failure_heartbeats: list[int] = []

        def heartbeat(self, *_args):
            self.heartbeat_calls += 1

        def complete_analysis_route(self, *_args):
            raise AssertionError("failed analysis must not complete")

        def complete_analysis_generation(self, *_args):
            raise AssertionError("failed analysis must not complete")

        def fail_analysis(self, worker_id, lease_id, message, execution_ms):
            self.failure_calls.append(
                (worker_id, lease_id, message, execution_ms)
            )
            self.failure_heartbeats.append(self.heartbeat_calls)
            if len(self.failure_calls) == 1:
                raise worker_runtime.TransientWorkerRequestError(
                    "temporary failure-report transport error"
                )
            if retry_result == "terminal-conflict":
                raise worker_runtime.TerminalWorkerRequestError(
                    "Hub rejected worker request (409): lease conflict"
                )

    provider_calls = 0
    parse_calls = 0
    original_parse_route = analysis_processing.parse_route_output

    def run_openai_compatible(*_args, **_kwargs) -> str:
        nonlocal provider_calls
        provider_calls += 1
        return route_output

    def parse_route(value: str, allowed: set[str]) -> str:
        nonlocal parse_calls
        parse_calls += 1
        return original_parse_route(value, allowed)

    def parse_generation(_value: str) -> dict[str, object]:
        nonlocal parse_calls
        parse_calls += 1
        raise ValueError("generation parse failed")

    monkeypatch.setattr(analysis_processing, "run_openai_compatible", run_openai_compatible)
    monkeypatch.setattr(analysis_processing, "parse_route_output", parse_route)
    monkeypatch.setattr(
        analysis_processing,
        "parse_generation_output",
        parse_generation,
    )
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.002)
    lease = {
        "lease_id": "failure-report-retry-lease",
        "kind": kind,
        "provider": TEST_ANALYSIS_PROVIDER,
        "provider_config_fingerprint": TEST_ANALYSIS_SPEC.config_fingerprint,
        "model": TEST_ANALYSIS_MODEL,
        "input": {"prompt": "安全提示"},
    }
    if kind == "analysis_route":
        lease["allowed_template_ids"] = ["04"]
    client = Client()

    if retry_result == "terminal-conflict":
        with pytest.raises(worker_runtime.TerminalWorkerRequestError):
            worker_runtime._process_analysis_lease(  # noqa: SLF001
                client,  # type: ignore[arg-type]
                "worker",
                lease,
                config=analysis_config(),
            )
    else:
        worker_runtime._process_analysis_lease(  # noqa: SLF001
            client,  # type: ignore[arg-type]
            "worker",
            lease,
            config=analysis_config(),
        )

    assert provider_calls == 1
    assert parse_calls == 1
    assert len(client.failure_calls) == 2
    assert client.failure_calls[0] == client.failure_calls[1]
    assert client.failure_heartbeats[1] > client.failure_heartbeats[0]


@pytest.mark.parametrize(
    "allowed_template_ids",
    [
        pytest.param(None, id="missing"),
        pytest.param([], id="empty"),
        pytest.param("04", id="not-a-list"),
        pytest.param(["04", 5], id="non-string-item"),
    ],
)
def test_analysis_route_rejects_missing_or_malformed_frozen_allowlist(
    monkeypatch,
    allowed_template_ids: object,
) -> None:
    class Client:
        failure_message = ""

        def heartbeat(self, *_args):
            return None

        def complete_analysis_route(self, *_args):
            raise AssertionError("invalid route lease must not complete")

        def fail_analysis(self, _worker_id, _lease_id, message, _execution_ms):
            self.failure_message = message

    def provider_must_not_run(*_args, **_kwargs):
        raise AssertionError("Analysis must not run without a valid route allowlist")

    monkeypatch.setattr(analysis_processing, "run_openai_compatible", provider_must_not_run)
    lease = {
        "lease_id": "invalid-route-allowlist",
        "kind": "analysis_route",
        "provider": TEST_ANALYSIS_PROVIDER,
        "provider_config_fingerprint": TEST_ANALYSIS_SPEC.config_fingerprint,
        "model": TEST_ANALYSIS_MODEL,
        "input": {"prompt": "安全提示"},
    }
    if allowed_template_ids is not None:
        lease["allowed_template_ids"] = allowed_template_ids
    client = Client()

    worker_runtime._process_analysis_lease(  # noqa: SLF001
        client,  # type: ignore[arg-type]
        "worker",
        lease,
        config=analysis_config(),
    )

    assert "allowed_template_ids" in client.failure_message


@pytest.mark.parametrize(
    ("diagnostic", "expected_start", "truncated"),
    [
        ("analysis stderr: " + ("x" * 70_000), "analysis stderr: ", True),
        ("多字节错误🙂\n" * 20_000, "多字节错误🙂", True),
        ("short diagnostic", "short diagnostic", False),
        ("短诊断🙂引号\"\n换行", "短诊断🙂引号\"\n换行", False),
        ("short-\udcff-diagnostic", "short-\\udcff-diagnostic", False),
        (("混合🙂\udcff\"\\\n" * 20_000), "混合🙂\\udcff", True),
    ],
    ids=[
        "ascii",
        "multibyte",
        "short",
        "short-unicode",
        "short-surrogate",
        "mixed-surrogate",
    ],
)
@pytest.mark.parametrize("client_mode", ["hub", "local"])
def test_worker_bounds_analysis_failure(
    tmp_path: Path,
    monkeypatch,
    diagnostic: str,
    expected_start: str,
    truncated: bool,
    client_mode: str,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port)
        first_completion = complete_summary(host, port, media_id)
        old_summary_id = first_completion["summaries"][0]["summary_id"]
        status, _ = post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        assert status == 202
        status, claimed = post_json(
            host,
            port,
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        monkeypatch.setattr(
            analysis_processing,
            "run_openai_compatible",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError(diagnostic)
            ),
        )
        client = (
            worker_runtime.HubWorkerClient(
                f"http://{host}:{port}",
                relay_temp_root=tmp_path / "relay",
            )
            if client_mode == "hub"
            else worker_runtime.LocalWorkerClient(
                media_workflow.MediaStore(workspace)
            )
        )

        worker_runtime._process_analysis_lease(  # noqa: SLF001
            client,
            "analysis-worker",
            lease,
            config=analysis_config(),
        )

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    assert detail["analysis_runs"][-1]["status"] == "failed"
    generation_stage = next(
        item for item in detail["stages"] if item["kind"] == "analysis_generate"
    )
    assert generation_stage["status"] == "failed"
    assert generation_stage["error_code"] == "analysis_failed"
    assert generation_stage["error_message"] == "摘要服务出错"
    assert expected_start not in generation_stage["error_message"]
    assert detail["summaries"][0]["summary_id"] == old_summary_id
    assert detail["transcript_versions"][0]["is_current"] is True
    worker = next(
        item for item in workers["workers"] if item["worker_id"] == "analysis-worker"
    )
    assert worker["slots"][TEST_ANALYSIS_CAPABILITY] == 1


def test_local_worker_bounds_transcribe_failure_and_releases_slot(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    worker_id = "local-surrogate-worker"
    with running_server(base_dir, workspace) as (host, port):
        status, _ = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://youtu.be/local-surrogate-failure"},
        )
        assert status == 202
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor(worker_id),
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            f"/api/workers/{worker_id}/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        client = worker_runtime.LocalWorkerClient(
            media_workflow.MediaStore(workspace)
        )

        failed = client.fail(
            worker_id,
            str(lease["lease_id"]),
            "本地转写🙂\udcff\"\\\n" * 20_000,
            error_code="asr_failed",
            retryable=True,
        )
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    assert failed["media"]["target_statuses"]["transcribe"] == "failed"
    stage = next(item for item in failed["stages"] if item["kind"] == "transcribe")
    assert stage["status"] == "failed"
    assert stage["error_code"] == "asr_failed"
    assert stage["error_message"] == "处理出错"
    worker = next(item for item in workers["workers"] if item["worker_id"] == worker_id)
    assert worker["slots"]["transcribe"] == 1


def test_generation_completion_rejects_worker_model_change(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(host, port, worker_id="changing-worker")
        post_json(host, port, f"/api/media/{media_id}/summarize", {"summary_kind": "legacy"})
        _, claimed = post_json(
            host, port, "/api/workers/changing-worker/leases/claim", {}
        )
        post_json(
            host,
            port,
            f"/api/workers/changing-worker/leases/{claimed['lease']['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        _, claimed = post_json(
            host, port, "/api/workers/changing-worker/leases/claim", {}
        )
        generation_lease = claimed["lease"]
        changed = worker_descriptor(
            "changing-worker", capabilities=["transcribe", "analysis"]
        )
        changed["model_revisions"][TEST_ANALYSIS_CAPABILITY] = "changed-after-claim"
        status, _ = post_json(host, port, "/api/workers/register", changed)
        assert status == 200
        status, rejected = post_json(
            host,
            port,
            f"/api/workers/changing-worker/leases/{generation_lease['lease_id']}/complete",
            {"analysis_result": valid_summary(), "execution_ms": 2},
        )
        assert status == 409, rejected
        assert rejected["error"] == "lease_conflict"
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        summary_run = next(
            run for run in detail["analysis_runs"] if run["run_kind"] == "summary"
        )
        assert summary_run["generation_model"] == "test-analysis-model"


def test_waiting_legacy_summary_activation_keeps_frozen_classification_provider(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    store = media_workflow.MediaStore(tmp_path / "workspace")
    store.register_worker(
        "transcribe-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-asr"},
        slots={"transcribe": 1},
    )
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/waiting-frozen-classification"
    )
    media_id = str(media["media_id"])
    frozen_classification = analysis_processing.AnalysisProviderSpec(
        provider="frozen_api",
        kind="openai_compatible",
        endpoint="http://127.0.0.1:11500/v1/chat/completions",
        api_key_secret_ref="",
        api_key_env="",
        model="frozen-analysis-model",
        text_egress=False,
    )
    _, target, _ = store.request_summary(
        media_id,
        analysis_processing.load_analysis_templates(base_dir),
        provider_spec=TEST_ANALYSIS_SPEC,
        classification_provider_spec=frozen_classification,
    )
    assert target["status"] == "waiting_transcript"

    lease = store.claim_work("transcribe-worker")
    assert lease is not None
    store.complete_transcribe(
        "transcribe-worker",
        str(lease["lease_id"]),
        "第一条事实。",
        "1\n00:00:00,000 --> 00:00:01,000\n第一条事实。\n",
        media_duration_seconds=1,
    )

    detail = store.media_detail(media_id)
    assert detail["media"]["target_statuses"]["summarize"] == "waiting_classification"
    assert detail["media"]["target_statuses"]["classify"] == "queued"
    assert detail["analysis_runs"]
    assert detail["analysis_runs"][-1]["provider"] == "frozen_api"


def test_startup_survives_waiting_summary_with_invalid_resolution(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    store = media_workflow.MediaStore(workspace)
    store.register_worker(
        "transcribe-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-asr"},
        slots={"transcribe": 1},
    )
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/boot-guard-waiting-summary"
    )
    media_id = str(media["media_id"])
    store.request_summary(
        media_id,
        analysis_processing.load_analysis_templates(base_dir),
        provider_spec=TEST_ANALYSIS_SPEC,
        classification_provider_spec=TEST_ANALYSIS_SPEC,
    )
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        connection.execute(
            """
            UPDATE processing_stages SET resolution_json = ?
            WHERE status = 'waiting_transcript' AND kind = 'analysis_generate'
            """,
            (json.dumps({"templates": [], "provider": {"bogus": True}}),),
        )
    lease = store.claim_work("transcribe-worker")
    assert lease is not None
    store.complete_transcribe(
        "transcribe-worker",
        str(lease["lease_id"]),
        "第一条事实。",
        "1\n00:00:00,000 --> 00:00:01,000\n第一条事实。\n",
        media_duration_seconds=1,
    )

    recovered = media_workflow.MediaStore(workspace)
    detail = recovered.media_detail(media_id)
    assert detail["media"]["target_statuses"]["summarize"] == "waiting_transcript"
