from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gc
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
from threading import Event
import time
from typing import Any

import pytest

import sovoice.analysis_processing as analysis_processing
import sovoice.download.urls as urls_module
from sovoice.config import load_config
from sovoice.download.base import DownloadError as MediaDownloadError
import sovoice.media_workflow as media_workflow
import sovoice.platform_captions as platform_captions
import sovoice.sqlite_connection as sqlite_connection
import sovoice.watchlater as watchlater_module
import sovoice.web as web_module
import sovoice.worker_runtime as worker_runtime

from test_web_api import (
    get_json,
    make_base_dir,
    post_json as _post_json,
    post_raw,
    running_server,
)


_FakeYtDlpDownloadError = type(
    "DownloadError",
    (RuntimeError,),
    {"__module__": "yt_dlp.utils"},
)

TEST_ANALYSIS_PROVIDER = "test_api"
TEST_ANALYSIS_MODEL = "test-analysis-model"
TEST_ANALYSIS_SPEC = analysis_processing.AnalysisProviderSpec(
    provider=TEST_ANALYSIS_PROVIDER,
    kind="openai_compatible",
    endpoint="http://127.0.0.1:11434/v1/chat/completions",
    api_key_secret_ref="",
    api_key_env="",
    model=TEST_ANALYSIS_MODEL,
    text_egress=False,
)
TEST_ANALYSIS_CAPABILITY = TEST_ANALYSIS_SPEC.capability


def post_json(host: str, port: int, path: str, payload: dict[str, Any]):
    if path.endswith("/complete") and "media_duration_seconds" not in payload:
        payload = {**payload, "media_duration_seconds": 1.0}
    return _post_json(host, port, path, payload)


def get_text(host: str, port: int, path: str) -> tuple[int, str, str]:
    connection = HTTPConnection(host, port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        status = int(response.status)
        content_type = str(response.getheader("Content-Type") or "")
        body = response.read().decode("utf-8")
    finally:
        connection.close()
    return status, content_type, body


def post_json_without_origin(
    host: str,
    port: int,
    path: str,
    payload: dict[str, object],
) -> tuple[int, dict[str, object]]:
    connection = HTTPConnection(host, port, timeout=10)
    try:
        connection.request(
            "POST",
            path,
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        status = int(response.status)
        raw = response.read().decode("utf-8")
    finally:
        connection.close()
    return status, json.loads(raw) if raw else {}


def worker_descriptor(
    worker_id: str,
    *,
    capabilities: list[str] | None = None,
    transcribe_slots: int = 1,
) -> dict[str, object]:
    capabilities = capabilities or ["transcribe"]
    capabilities = [
        TEST_ANALYSIS_CAPABILITY if capability == "analysis" else capability
        for capability in capabilities
    ]
    slots = {capability: 1 for capability in capabilities}
    if "transcribe" in slots:
        slots["transcribe"] = transcribe_slots
    return {
        "worker_id": worker_id,
        "software_version": "test-worker-1.0",
        "protocol_version": media_workflow.WORKER_PROTOCOL_VERSION,
        "capabilities": capabilities,
        "model_revisions": {
            capability: (
                TEST_ANALYSIS_MODEL
                if capability == TEST_ANALYSIS_CAPABILITY
                else f"test-{capability}-revision"
            )
            for capability in capabilities
        },
        "slots": slots,
        "mode": "remote",
    }


def test_worker_registration_negotiates_protocol_version(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        missing = worker_descriptor("missing-protocol-worker")
        missing.pop("protocol_version")
        status, legacy = post_json(host, port, "/api/workers/register", missing)
        assert status == 200
        assert legacy["worker"]["protocol_version"] == 1

        incompatible = worker_descriptor("incompatible-protocol-worker")
        incompatible["protocol_version"] = 999
        status, _ = post_json(host, port, "/api/workers/register", incompatible)
        assert status == 400

        compatible = worker_descriptor("compatible-protocol-worker")
        status, registered = post_json(host, port, "/api/workers/register", compatible)
        assert status == 200

    assert registered["worker"]["protocol_version"] == 1


def test_media_claim_prioritizes_manual_work_over_older_subscription_work(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    store = media_workflow.MediaStore(workspace)
    store.register_worker(
        "worker",
        ["transcribe"],
        software_version="test",
        model_revisions={"transcribe": "test"},
        slots={"transcribe": 1},
    )
    store.get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=automatic-old",
        discovery={"kind": "subscription", "id": "feed-1", "label": "Feed"},
    )
    manual, _, _ = store.get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=manual-new",
        discovery={"kind": "manual", "id": "manual-1", "label": "Manual"},
    )

    claimed = store.claim_work("worker")

    assert claimed is not None
    assert claimed["media_id"] == manual["media_id"]


def test_worker_heartbeat_updates_only_reported_capability(tmp_path: Path) -> None:
    store = media_workflow.MediaStore(tmp_path / "workspace")
    store.register_worker(
        "combined-worker",
        ["transcribe", "voice_design"],
        software_version="test-worker-1.0",
        model_revisions={
            "transcribe": "test-transcribe-revision",
            "voice_design": "test-voice-design-revision",
        },
        slots={"transcribe": 1, "voice_design": 1},
    )

    heartbeat = store.heartbeat_worker(
        "combined-worker",
        [],
        slots={"transcribe": 0},
    )

    assert heartbeat["worker"]["slots"] == {
        "transcribe": 0,
        "voice_design": 1,
    }


def test_transcribe_completion_persists_download_metadata_and_metrics(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    store = media_workflow.MediaStore(workspace)
    store.get_or_create_transcribe_target(
        "https://www.bilibili.com/video/BV1PublicFixture0/"
    )
    store.register_worker(
        "metadata-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-revision"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("metadata-worker")
    assert lease is not None

    store.complete_transcribe(
        "metadata-worker",
        str(lease["lease_id"]),
        "matching text\n",
        "1\n00:00:00,000 --> 00:00:01,000\nmatching text\n",
        media_duration_seconds=1,
        title="公开示例视频标题",
        creator="公开示例创作者",
        published_at="2023-11-15T06:13:20+08:00",
        download_provider="ytdlp",
        transcript_metrics={
            "elapsed_sec": 12.5,
            "step_times": {
                "download": {
                    "started_at": "2023-11-14T22:13:20+00:00",
                    "finished_at": "2023-11-14T22:13:22+00:00",
                }
            },
        },
    )

    detail = media_workflow.MediaStore(workspace).media_detail(
        str(lease["media_id"])
    )
    media = detail["media"]
    assert media["title"] == "公开示例视频标题"
    assert media["creator"] == "公开示例创作者"
    assert media["published_at"] == "2023-11-15T06:13:20+08:00"
    assert media["duration_seconds"] == 1
    assert detail["client_projection"]["duration_seconds"] == 1
    assert media["download_provider"] == "ytdlp"
    assert media["transcript_metrics"]["elapsed_sec"] == 12.5


def test_database_rejects_two_current_transcripts_for_one_media(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    store = media_workflow.MediaStore(workspace)
    store.get_or_create_transcribe_target("https://youtu.be/one-current-transcript")
    store.register_worker(
        "current-worker",
        ["transcribe"],
        software_version="test",
        model_revisions={"transcribe": "test"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("current-worker")
    assert lease is not None
    detail = store.complete_transcribe(
        "current-worker",
        str(lease["lease_id"]),
        "current\n",
        "1\n00:00:00,000 --> 00:00:01,000\ncurrent\n",
        media_duration_seconds=1,
    )
    with sqlite3.connect(store.database_path) as connection, pytest.raises(
        sqlite3.IntegrityError
    ):
        connection.execute(
            """
            INSERT INTO media_transcript_versions (
                version_id, media_id, stage_id, version_number,
                subtitle_source, is_current, created_at
            ) VALUES ('duplicate-current', ?, ?, 2, 'local_asr', 1, ?)
            """,
            (
                detail["media"]["media_id"],
                detail["stages"][0]["stage_id"],
                datetime.now(UTC).isoformat(),
            ),
        )


def test_startup_repairs_legacy_duplicate_current_transcripts(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    store = media_workflow.MediaStore(workspace)
    store.get_or_create_transcribe_target("https://youtu.be/repair-current-transcript")
    store.register_worker(
        "repair-worker",
        ["transcribe"],
        software_version="test",
        model_revisions={"transcribe": "test"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("repair-worker")
    assert lease is not None
    detail = store.complete_transcribe(
        "repair-worker",
        str(lease["lease_id"]),
        "first\n",
        "1\n00:00:00,000 --> 00:00:01,000\nfirst\n",
        media_duration_seconds=1,
    )
    with sqlite3.connect(store.database_path) as connection:
        connection.execute("DROP INDEX media_transcript_one_current")
        connection.execute(
            """
            INSERT INTO media_transcript_versions (
                version_id, media_id, stage_id, version_number,
                subtitle_source, is_current, created_at
            ) VALUES ('legacy-current', ?, ?, 2, 'local_asr', 1, ?)
            """,
            (
                detail["media"]["media_id"],
                detail["stages"][0]["stage_id"],
                datetime.now(UTC).isoformat(),
            ),
        )

    media_workflow.MediaStore(workspace)

    with sqlite3.connect(store.database_path) as connection:
        current_versions = connection.execute(
            """
            SELECT version_number FROM media_transcript_versions
            WHERE media_id = ? AND is_current = 1
            """,
            (detail["media"]["media_id"],),
        ).fetchall()
    assert current_versions == [(2,)]


def create_claimed_media(
    host: str,
    port: int,
    *,
    url: str,
    worker_id: str,
) -> tuple[str, dict[str, Any]]:
    status, created = post_json(host, port, "/api/media", {"url": url})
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
    return str(created["media"]["media_id"]), claimed["lease"]


def complete_retelling_summary(
    host: str,
    port: int,
    media_id: str,
    *,
    worker_id: str,
) -> None:
    status, _ = post_json(
        host,
        port,
        "/api/workers/register",
        worker_descriptor(worker_id, capabilities=["analysis"]),
    )
    assert status == 200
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
        f"/api/workers/{worker_id}/leases/claim",
        {},
    )
    assert status == 200
    if claimed["lease"]["kind"] == "analysis_route":
        status, _ = post_json(
            host,
            port,
            f"/api/workers/{worker_id}/leases/{claimed['lease']['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            f"/api/workers/{worker_id}/leases/claim",
            {},
        )
        assert status == 200
    assert claimed["lease"]["kind"] == "analysis_generate"
    status, _ = post_json(
        host,
        port,
        f"/api/workers/{worker_id}/leases/{claimed['lease']['lease_id']}/complete",
        {
            "analysis_result": {"markdown": "媒体转述摘要【00:00】。"},
            "execution_ms": 1,
        },
    )
    assert status == 200


def test_media_chat_initializes_from_transcript_once_and_reuses_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    prompts: list[str] = []

    class FakeProvider:
        def execute(self, prompt: str, *, effort: str, secret_resolver=None) -> str:
            assert effort == "medium"
            prompts.append(prompt)
            return f"回答 {len(prompts)}"

    monkeypatch.setattr(
        web_module,
        "analysis_provider_for_selection",
        lambda analysis, provider, model: FakeProvider(),
    )

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/media-chat-context",
            worker_id="media-chat-worker",
        )
        status, _ = post_json_without_origin(
            host,
            port,
            f"/api/workers/media-chat-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "只在会话初始化时读取的正文。\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:01,000\n"
                    "只在会话初始化时读取的正文。\n"
                ),
                "media_duration_seconds": 1.0,
            },
        )
        assert status == 200

        original_read_artifact = media_workflow.MediaStore.read_artifact
        transcript_reads = 0

        def counting_read_artifact(store, requested_media_id, kind):
            nonlocal transcript_reads
            if kind == "main_transcript":
                transcript_reads += 1
            return original_read_artifact(store, requested_media_id, kind)

        monkeypatch.setattr(
            media_workflow.MediaStore,
            "read_artifact",
            counting_read_artifact,
        )

        status, first = post_json(
            host,
            port,
            f"/api/media/{media_id}/chat",
            {"message": "核心观点是什么？"},
        )
        assert status == 200
        assert first["reply"] == "回答 1"
        assert first["context_initialized"] is True
        session_id = str(first["session_id"])

        status, second = post_json(
            host,
            port,
            f"/api/media/{media_id}/chat",
            {"message": "再简短一点", "session_id": session_id},
        )
        assert status == 200
        assert second == {
            "session_id": session_id,
            "reply": "回答 2",
            "context_initialized": False,
        }

    assert transcript_reads == 1
    assert "只在会话初始化时读取的正文" in prompts[0]
    assert "核心观点是什么？" in prompts[0]
    assert "回答 1" in prompts[1]
    assert "再简短一点" in prompts[1]


def test_web_ui_serves_minimal_media_inbox_resources(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, content_type, html = get_text(host, port, "/")
        assert status == 200
        assert content_type.startswith("text/html")
        assert "资料库" in html
        assert 'id="media-inbox-list"' in html
        assert 'id="media-detail-panel"' in html
        assert 'id="left-rail-resizer"' in html
        assert 'id="media-bulk-select-all"' in html
        assert 'id="media-bulk-delete"' in html
        assert 'id="media-chat-form"' in html
        assert 'id="media-chat-input"' in html

        status, content_type, javascript = get_text(host, port, "/static/app.js")
        assert status == 200
        assert "javascript" in content_type
        assert javascript.strip()


def test_web_fonts_load_in_slices_that_browsers_keep(tmp_path: Path) -> None:
    def fetch(host: str, port: int, path: str) -> tuple[int, str, bytes]:
        connection = HTTPConnection(host, port, timeout=5)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return int(response.status), str(response.getheader("Cache-Control") or ""), response.read()
        finally:
            connection.close()

    keep = "public, max-age=31536000, immutable"
    fonts = Path(web_module.__file__).parent / "static" / "fonts"
    with running_server(make_base_dir(tmp_path), tmp_path / "workspace") as (host, port):
        for page in ("/", "/voice-studio"):
            status, _, html = fetch(host, port, page)
            stylesheet = re.search(r'href="(/static/fonts/fonts\.[0-9a-f]{10}\.css)"', html.decode("utf-8"))
            assert status == 200 and stylesheet
        status, cache, css = fetch(host, port, stylesheet.group(1))
        assert status == 200 and cache == keep
        files = re.findall(r'url\("\./([^"]+)"\)', css.decode("utf-8"))
        # Chinese text needs only the common-character slice; no single file is the whole face.
        assert any(name.startswith("SoVoiceHanSansCN-Regular.a.") for name in files)
        assert all((fonts / name).stat().st_size < 1_500_000 for name in files)
        status, cache, _ = fetch(host, port, f"/static/fonts/{files[0]}")
        assert status == 200 and cache == keep
        status, cache, _ = fetch(host, port, "/static/app.js")
        assert status == 200 and cache == "no-store"


def test_hub_rejects_unsupported_media_platform(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, rejected = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://example.com/video/abc123"},
        )
        assert status == 400
        assert rejected["error"] == "bad_request"

        status, inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert inbox == {"media": []}


def test_media_inbox_groups_discoveries_and_exposes_filter_metadata(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/media",
            {
                "url": "https://www.youtube.com/watch?v=inbox-metadata",
                "metadata": {
                    "title": "A useful media item",
                    "creator": "Creator One",
                    "published_at": "2026-07-10T08:00:00+00:00",
                },
                "discovery": {
                    "kind": "subscription",
                    "id": "youtube:creator-one",
                    "label": "Creator One subscription",
                },
            },
        )
        assert status == 202
        media_id = str(created["media"]["media_id"])

        status, reused = post_json(
            host,
            port,
            "/api/media",
            {
                "url": "https://youtu.be/inbox-metadata?feature=share",
                "discovery": {
                    "kind": "watchlater",
                    "id": "youtube:watchlater",
                    "label": "YouTube Watch Later",
                },
            },
        )
        assert status == 200
        assert reused["reused"] is True
        assert reused["media"]["media_id"] == media_id

        status, inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert len(inbox["media"]) == 1
        media = inbox["media"][0]
        assert media["media_id"] == media_id
        assert media["title"] == "A useful media item"
        assert media["creator"] == "Creator One"
        assert media["published_at"] == "2026-07-10T08:00:00+00:00"
        assert media["source_availability"] == "unknown"
        assert media["subtitle_source"] is None
        assert media["completed_at"] is None
        assert media["inbox_status"] == "unprocessed"
        assert media["target_statuses"] == {
            "transcribe": "queued",
            "classify": "not_requested",
            "summarize": "not_requested",
        }
        discoveries = media["discoveries"]
        assert [
            {key: item[key] for key in ("kind", "id", "label")}
            for item in discoveries
        ] == [
            {
                "kind": "subscription",
                "id": "youtube:creator-one",
                "label": "Creator One subscription",
            },
            {
                "kind": "watchlater",
                "id": "youtube:watchlater",
                "label": "YouTube Watch Later",
            },
        ]
        assert all(datetime.fromisoformat(item["discovered_at"]) for item in discoveries)

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["media"] == media


def test_media_without_summary_can_be_marked_completed_idempotently(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id, _ = create_claimed_media(
            host,
            port,
            url="https://youtu.be/completed-inbox-item",
            worker_id="completed-inbox-worker",
        )

        status, completed = _post_json(
            host,
            port,
            f"/api/media/{media_id}/complete",
            {},
        )
        assert status == 200
        assert completed["media"]["summary_available"] is False
        completed_at = str(completed["media"]["completed_at"])
        assert datetime.fromisoformat(completed_at)

        status, duplicate = _post_json(
            host,
            port,
            f"/api/media/{media_id}/complete",
            {},
        )
        assert status == 200
        assert duplicate["media"]["completed_at"] == completed_at

        status, inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert inbox["media"][0]["completed_at"] == completed_at


def test_attention_failure_has_reason_and_idempotent_safe_retry(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/attention-retry",
            worker_id="attention-worker",
        )
        status, failed = post_json_without_origin(
            host,
            port,
            f"/api/workers/attention-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "authorization_required",
                "message": "需要补充媒体授权后重试",
                "retryable": True,
            },
        )
        assert status == 200
        assert failed["media"]["status"] == "failed"
        assert failed["media"]["inbox_status"] == "needs_attention"
        assert failed["media"]["retry_available"] is True
        assert failed["media"]["retry_target"] == "transcribe"
        assert failed["media"]["attention"] == {
            "reason": "authorization_required",
            "message": "需要补充媒体授权后重试",
            "retryable": True,
        }
        assert failed["stages"][0]["status"] == "failed"
        assert failed["stages"][0]["error_code"] == "authorization_required"
        assert failed["stages"][0]["error_message"] == "需要补充媒体授权后重试"
        assert failed["stages"][0]["attention_reason"] == "authorization_required"
        assert failed["stages"][0]["retryable"] is True

        status, inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert inbox["media"][0]["inbox_status"] == "needs_attention"
        assert inbox["media"][0]["attention"] == failed["media"]["attention"]

        status, retried = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {},
        )
        assert status == 202
        assert retried["reused"] is False
        assert retried["media"]["status"] == "queued"
        assert retried["media"]["inbox_status"] == "unprocessed"
        assert retried["media"]["attention"] is None
        assert retried["media"]["retry_available"] is False
        assert retried["media"]["retry_target"] is None
        assert [event["status"] for event in retried["stage_history"]] == [
            "queued",
            "leased",
            "failed",
            "queued",
        ]
        assert retried["stage_history"][2]["error_code"] == "authorization_required"

        status, duplicate = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {},
        )
        assert status == 200
        assert duplicate["reused"] is True
        assert duplicate["media"]["status"] == "queued"

        status, conflict = post_json_without_origin(
            host,
            port,
            f"/api/workers/attention-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "stale result\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nstale result\n",
            },
        )
        assert status == 409
        assert conflict["error"] == "lease_conflict"


def test_no_speech_failure_is_attention_without_retry(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/no-speech",
            worker_id="no-speech-worker",
        )
        status, failed = post_json_without_origin(
            host,
            port,
            f"/api/workers/no-speech-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "no_speech_detected",
                "message": "Silero VAD detected no speech",
                "retryable": True,
            },
        )
        assert status == 200
        assert failed["media"]["inbox_status"] == "needs_attention"
        assert failed["media"]["attention"] == {
            "reason": "no_speech_detected",
            "message": "未检测到可转写语音",
            "retryable": False,
        }
        assert failed["media"]["retry_available"] is False

        status, rejected = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {},
        )
        assert status == 409
        assert rejected["error"] == "retry_conflict"


def test_worker_failure_details_are_not_persisted_or_returned(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    secret = "Bearer worker-secret /Users/example/private/audio.wav"

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/private-worker-error",
            worker_id="private-error-worker",
        )
        status, failed = post_json_without_origin(
            host,
            port,
            f"/api/workers/private-error-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": secret,
                "message": secret,
                "retryable": True,
            },
        )
        assert status == 200
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200

    encoded = json.dumps({"failed": failed, "detail": detail}, ensure_ascii=False)
    assert "worker-secret" not in encoded
    assert "/Users/example/private" not in encoded
    assert failed["stages"][0]["error_code"] == "worker_failed"
    assert failed["stages"][0]["error_message"] == "处理出错"

    with running_server(base_dir, workspace) as (host, port):
        _, relay_lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/expired-relay",
            worker_id="relay-worker",
        )
        status, relay_failed = post_json_without_origin(
            host,
            port,
            f"/api/workers/relay-worker/leases/{relay_lease['lease_id']}/fail",
            {
                "error_code": "relay_expired",
                "message": "relay file is unavailable",
                "retryable": False,
            },
        )

    assert status == 200
    assert relay_failed["stages"][0]["error_code"] == "relay_expired"


def test_conflict_failure_requires_explicit_resolution(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/conflict-resolution",
            worker_id="conflict-worker",
        )
        status, _ = post_json_without_origin(
            host,
            port,
            f"/api/workers/conflict-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "conflict",
                "message": "source identity conflict",
                "retryable": True,
            },
        )
        assert status == 200

        status, rejected = post_json(host, port, f"/api/media/{media_id}/retry", {})
        assert status == 409
        assert rejected["error"] == "retry_conflict"

        status, retried = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {"resolution": {"conflict_resolved": True}},
        )
        assert status == 202
        assert retried["media"]["status"] == "queued"


def test_rediscovery_does_not_bypass_attention_resolution(tmp_path: Path) -> None:
    store = media_workflow.MediaStore(tmp_path / "workspace")
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/preserve-attention"
    )
    store.register_worker(
        "attention-owner",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-transcribe-revision"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("attention-owner")
    assert lease is not None
    store.fail_transcribe(
        "attention-owner",
        str(lease["lease_id"]),
        error_code="selection_required",
        message="请选择目标条目",
        retryable=True,
    )

    store.get_or_create_transcribe_target(
        "https://youtu.be/preserve-attention",
        discovery={"kind": "subscription", "id": "new-feed", "label": "New feed"},
    )

    detail = store.media_detail(str(media["media_id"]))
    assert detail["media"]["inbox_status"] == "needs_attention"
    assert detail["media"]["attention"]["reason"] == "selection_required"


def test_retry_of_active_media_reuses_current_lease(tmp_path: Path) -> None:
    store = media_workflow.MediaStore(tmp_path / "workspace")
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/retry-active-media"
    )
    store.register_worker(
        "active-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-transcribe-revision"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("active-worker")
    assert lease is not None

    detail, reused = store.retry_media(str(media["media_id"]))

    assert reused is True
    assert detail["media"]["status"] == "processing"
    assert store.active_worker_leases("active-worker")[0]["lease_id"] == (
        lease["lease_id"]
    )


def test_completed_media_requires_transcript_and_srt(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    store = media_workflow.MediaStore(workspace)
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/incomplete-artifacts"
    )
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        connection.execute(
            "UPDATE media_entries SET status = 'completed' WHERE media_id = ?",
            (media["media_id"],),
        )
        connection.execute(
            "UPDATE processing_targets SET status = 'completed' WHERE media_id = ?",
            (media["media_id"],),
        )
        connection.execute(
            """
            UPDATE processing_stages SET status = 'completed'
            WHERE target_id IN (
                SELECT target_id FROM processing_targets WHERE media_id = ?
            )
            """,
            (media["media_id"],),
        )

    detail = store.media_detail(str(media["media_id"]))
    assert detail["media"]["inbox_status"] == "needs_attention"
    assert detail["media"]["attention"]["reason"] == "unrecoverable"


def test_expired_lease_cannot_report_failure(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/expired-failure",
            worker_id="expired-failure-worker",
        )
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                "UPDATE processing_stages SET lease_expires_at = ? WHERE lease_id = ?",
                ("2020-01-01T00:00:00+00:00", lease["lease_id"]),
            )
        status, rejected = post_json_without_origin(
            host,
            port,
            f"/api/workers/expired-failure-worker/leases/{lease['lease_id']}/fail",
            {"error_code": "asr_failed", "message": "late", "retryable": True},
        )
        assert status == 409
        assert rejected["error"] == "lease_conflict"


def test_unrecoverable_failure_is_attention_without_retry(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/unrecoverable-failure",
            worker_id="unrecoverable-worker",
        )
        status, failed = post_json_without_origin(
            host,
            port,
            f"/api/workers/unrecoverable-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "unrecoverable",
                "message": "媒体内容无法编码",
                "attention_reason": "misleading-worker-value",
                "retryable": True,
            },
        )
        assert status == 200
        assert failed["media"]["inbox_status"] == "needs_attention"
        assert failed["media"]["attention"] == {
            "reason": "unrecoverable",
            "message": "处理出错，无法自动重试",
            "retryable": False,
        }
        assert failed["media"]["retry_available"] is False
        assert failed["stages"][0]["attention_reason"] == "unrecoverable"
        assert failed["stages"][0]["retryable"] is False

        status, rejected = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {},
        )
        assert status == 409
        assert rejected["error"] == "retry_conflict"


def test_browser_media_inbox_journey_drives_real_hub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    project_templates = (
        Path(__file__).resolve().parents[1] / "templates" / "archive" / "categories"
    )
    for path in project_templates.glob("*.md"):
        if path.name[:2].isdigit():
            shutil.copy2(path, base_dir / "templates" / path.name)
    workspace = tmp_path / "workspace"
    credential_file = tmp_path / "secrets.toml"
    (base_dir / "config.toml").write_text(
        "\n".join(
            [
                f'workspace_dir = "{workspace}"',
                "",
                "[secrets]",
                'backend = "file"',
                f'file = "{credential_file}"',
                "",
                "[watchlater]",
                "enabled = true",
                "",
                    "[watchlater.youtube]",
                    "enabled = true",
                    'playlist_url = "https://www.youtube.com/playlist?list=WL"',
                    "",
                    "[analysis.automation]",
                    "classification_enabled = true",
                    "summary_enabled = true",
                    "",
                    "[analysis.classification]",
                    'platform = "local_api"',
                    'provider = "test_api"',
                    'model = "test-analysis-model"',
                    "",
                    "[analysis.summary]",
                    'platform = "local_api"',
                    'provider = "test_api"',
                    'model = "test-analysis-model"',
                    "",
                    "[analysis.providers.test_api]",
                    'kind = "openai_compatible"',
                    'endpoint = "http://127.0.0.1:11434/v1/chat/completions"',
                    'models = ["test-analysis-model"]',
                    "text_egress = false",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        watchlater_module,
        "collect_youtube_entries",
        lambda _cfg, start=0, limit=None: [
            {
                "id": "youtube:browser-summary-retry",
                "title": "Browser summary retry",
                "link": "https://youtu.be/browser-summary-retry",
                "published_at": None,
            }
        ],
    )

    with running_server(base_dir, workspace) as (host, port):
        completed_media_id, completed_lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/browser-completed-media",
            worker_id="browser-completed-worker",
        )
        status, _ = post_json_without_origin(
            host,
            port,
            f"/api/workers/browser-completed-worker/leases/{completed_lease['lease_id']}/complete",
                {
                    "main_transcript": "Browser transcript\n",
                    "srt": "1\n00:00:00,000 --> 00:00:01,000\nBrowser transcript\n",
                    "media_duration_seconds": 1.0,
                },
        )
        assert status == 200

        complete_retelling_summary(
            host,
            port,
            completed_media_id,
            worker_id="browser-completed-summary-worker",
        )

        status, created = post_json(
            host,
            port,
            "/api/media",
            {
                "url": "https://www.bilibili.com/video/BV1browserInbox/",
                "metadata": {
                    "title": "Browser-driven media",
                    "creator": "Browser Creator",
                    "published_at": "2026-07-11T06:00:00+00:00",
                },
                "discovery": {
                    "kind": "subscription",
                    "id": "browser-subscription",
                    "label": "Browser subscription",
                },
            },
        )
        assert status == 202
        failed_media_id = str(created["media"]["media_id"])
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("browser-failed-worker"),
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/browser-failed-worker/leases/claim",
            {},
        )
        assert status == 200
        status, _ = post_json_without_origin(
            host,
            port,
            f"/api/workers/browser-failed-worker/leases/{claimed['lease']['lease_id']}/fail",
            {
                "error_code": "selection_required",
                "message": "请选择目标条目",
                "retryable": False,
            },
        )
        assert status == 200

        status, missing_selection = post_json(
            host,
            port,
            f"/api/media/{failed_media_id}/retry",
            {},
        )
        assert status == 409
        assert missing_selection["error"] == "retry_conflict"

        status, summary_created = post_json(
            host,
            port,
            "/api/watchlater/refresh",
            {"platform": "youtube", "limit": 20},
        )
        assert status == 202
        summary_media_id = str(
            summary_created["platforms"]["youtube"]["media_ids"][0]
        )
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor(
                "browser-summary-worker",
                capabilities=["transcribe", "analysis"],
            ),
        )
        assert status == 200
        status, summary_transcribe_claim = post_json(
            host,
            port,
            "/api/workers/browser-summary-worker/leases/claim",
            {},
        )
        assert status == 200
        assert summary_transcribe_claim["lease"]["media_id"] == summary_media_id
        status, _ = post_json_without_origin(
            host,
            port,
            (
                "/api/workers/browser-summary-worker/leases/"
                f"{summary_transcribe_claim['lease']['lease_id']}/complete"
            ),
            {
                "main_transcript": "Summary retry transcript\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:01,000\n"
                    "Summary retry transcript\n"
                ),
                "media_duration_seconds": 1.0,
            },
        )
        assert status == 200
        status, summary_generation_claim = post_json(
            host,
            port,
            "/api/workers/browser-summary-worker/leases/claim",
            {},
        )
        assert status == 200
        assert summary_generation_claim["lease"]["kind"] == "analysis_generate"
        status, summary_failed = post_json_without_origin(
            host,
            port,
            (
                "/api/workers/browser-summary-worker/leases/"
                f"{summary_generation_claim['lease']['lease_id']}/fail"
            ),
            {
                "error_code": "analysis_failed",
                "message": "summary retry required",
                "retryable": False,
            },
        )
        assert status == 200
        assert summary_failed["media"]["retry_target"] is None

        browser_result = subprocess.run(
            [
                "node",
                "tests/media_inbox_browser.mjs",
                json.dumps(
                    {
                        "scenario": "media-inbox",
                        "baseUrl": f"http://{host}:{port}",
                        "completedMediaId": completed_media_id,
                        "failedMediaId": failed_media_id,
                        "summaryFailedMediaId": summary_media_id,
                    }
                ),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert browser_result.returncode == 0, (
            browser_result.stderr or browser_result.stdout
        )

        status, claimed_after_resolution = post_json(
            host,
            port,
            "/api/workers/browser-failed-worker/leases/claim",
            {},
        )
        assert status == 200
        assert claimed_after_resolution["lease"]["input"]["resolution"] == {
            "selection_id": "selected-entry"
        }

        status, summary_retried = get_json(
            host,
            port,
            f"/api/media/{summary_media_id}",
        )
        assert status == 200
        summary_target = next(
            target
            for target in summary_retried["targets"]
            if target["kind"] == "summarize"
            and target["summary_kind"] == "retelling"
        )
        assert summary_target["status"] == "queued"
        assert summary_retried["media"]["retry_target"] is None
        current_generation = next(
            stage
            for stage in summary_retried["stages"]
            if stage["kind"] == "analysis_generate"
        )
        assert current_generation["error_message"] is None

    assert "browser_openai" not in load_config(base_dir).analysis.providers
    assert "sk-browser-secret" not in (base_dir / "config.toml").read_text()
    assert "sk-browser-secret" not in credential_file.read_text(encoding="utf-8")


def test_worker_http_flow_does_not_require_browser_origin(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://youtu.be/non-browser-worker"},
        )
        assert status == 202
        media_id = str(created["media"]["media_id"])

        status, rejected = post_raw(
            host,
            port,
            "/api/workers/register",
            json.dumps(
                {"worker_id": "browser-worker", "capabilities": ["transcribe"]}
            ).encode("utf-8"),
            {
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
            },
        )
        assert status == 403
        assert rejected["error"] == "forbidden"

        status, registered = post_json_without_origin(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("http-worker"),
        )
        assert status == 200
        assert registered["worker"]["worker_id"] == "http-worker"

        status, claimed = post_json_without_origin(
            host,
            port,
            "/api/workers/http-worker/leases/claim",
            {},
        )
        assert status == 200
        lease_id = str(claimed["lease"]["lease_id"])

        status, completed = post_json_without_origin(
            host,
            port,
            f"/api/workers/http-worker/leases/{lease_id}/complete",
                {
                    "main_transcript": "non-browser worker\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:01,000\n"
                        "non-browser worker\n"
                    ),
                    "media_duration_seconds": 1.0,
                },
        )
        assert status == 200
        assert completed["media"]["media_id"] == media_id
        assert completed["media"]["status"] == "completed"


def test_hub_reuses_media_store_for_same_workspace(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    original_media_store = web_module.MediaStore
    initialized_workspaces: list[Path] = []

    def tracking_media_store(workspace_dir: Path):
        initialized_workspaces.append(workspace_dir)
        time.sleep(0.05)
        return original_media_store(workspace_dir)

    monkeypatch.setattr(web_module, "MediaStore", tracking_media_store)
    with running_server(base_dir, workspace) as (host, port):
        with ThreadPoolExecutor(max_workers=3) as executor:
            responses = list(
                executor.map(
                    lambda _index: get_json(host, port, "/api/media"),
                    range(3),
                )
            )
        for status, inbox in responses:
            assert status == 200
            assert inbox == {"media": []}

    assert initialized_workspaces == [workspace]


def test_media_store_cache_tracks_workspace_changes(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    first_workspace = tmp_path / "first-workspace"
    second_workspace = tmp_path / "second-workspace"
    state = web_module._ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(first_workspace),
    )

    first_store = state.media_store()
    state.workspace_override = str(second_workspace)
    second_store = state.media_store()

    assert first_store is not second_store
    assert first_store.workspace_dir == first_workspace
    assert second_store.workspace_dir == second_workspace


def test_same_platform_content_reuses_media_and_transcribe_target(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, first = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://youtu.be/abc123?t=42"},
        )

        assert status == 202
        assert first["reused"] is False
        first_media = first["media"]
        assert first_media["platform"] == "youtube"
        assert first_media["content_id"] == "abc123"
        assert first_media["normalized_url"] == "https://www.youtube.com/watch?v=abc123"
        assert first_media["status"] == "queued"
        assert first_media["inbox_status"] == "unprocessed"
        assert first_media["title"] is None
        assert first_media["creator"] is None
        assert first_media["published_at"] is None
        assert first_media["source_availability"] == "unknown"
        assert first_media["subtitle_source"] is None
        assert first_media["target_statuses"] == {
            "transcribe": "queued",
            "classify": "not_requested",
            "summarize": "not_requested",
        }
        assert [
            {key: item[key] for key in ("kind", "id", "label")}
            for item in first_media["discoveries"]
        ] == [{"kind": "manual", "id": "manual", "label": "手动添加"}]
        assert datetime.fromisoformat(first_media["created_at"])
        assert datetime.fromisoformat(first_media["updated_at"])
        assert datetime.fromisoformat(first_media["discoveries"][0]["discovered_at"])
        assert first["target"]["kind"] == "transcribe"
        assert first["target"]["status"] == "queued"

        status, second = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://www.youtube.com/watch?v=abc123&list=WL&index=7"},
        )

        assert status == 200
        assert second["reused"] is True
        assert second["media"]["media_id"] == first["media"]["media_id"]
        assert second["target"]["target_id"] == first["target"]["target_id"]

        for alias in (
            "https://www.youtube.com/live/abc123?feature=share",
            "https://www.youtube.com/embed/abc123",
        ):
            status, reused = post_json(
                host,
                port,
                "/api/media",
                {"url": alias},
            )
            assert status == 200
            assert reused["reused"] is True
            assert reused["media"]["media_id"] == first["media"]["media_id"]
            assert reused["target"]["target_id"] == first["target"]["target_id"]

        status, inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert inbox["media"] == [second["media"]]

        status, detail = get_json(
            host,
            port,
            f"/api/media/{first['media']['media_id']}",
        )
        assert status == 200
        assert detail["media"] == second["media"]
        assert detail["targets"] == [second["target"]]
        assert detail["artifacts"] == []



def test_bilibili_av_bv_and_short_urls_reuse_one_media(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeResponse:
        def __init__(self, final_url: str, body: bytes = b"") -> None:
            self.final_url = final_url
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def geturl(self) -> str:
            return self.final_url

        def read(self, size: int = -1) -> bytes:
            return self.body if size < 0 else self.body[:size]

    def fake_urlopen(request, **_kwargs):
        requested_url = str(request.full_url)
        if requested_url == "https://b23.tv/known-video":
            return FakeResponse(
                "https://www.bilibili.com/video/BV1PubFixtAA/?p=2"
            )
        if requested_url.startswith(
            "https://api.bilibili.com/x/web-interface/view?aid=999999999999999998"
        ):
            return FakeResponse(
                requested_url,
                b'{"code":0,"data":{"aid":999999999999999998,"bvid":"BV1PubFixtAA"}}',
            )
        raise AssertionError(f"unexpected external request: {requested_url}")

    monkeypatch.setattr(urls_module, "urlopen", fake_urlopen, raising=False)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, first = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://www.bilibili.com/video/av999999999999999998/?p=2"},
        )
        assert status == 202
        assert first["media"]["content_id"] == "BV1PubFixtAA:p2"
        assert first["media"]["normalized_url"] == (
            "https://www.bilibili.com/video/BV1PubFixtAA/?p=2"
        )

        status, second = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://www.bilibili.com/video/BV1PubFixtAA/?p=2&spm_id_from=1"},
        )
        assert status == 200
        assert second["reused"] is True
        assert second["media"]["media_id"] == first["media"]["media_id"]
        assert second["target"]["target_id"] == first["target"]["target_id"]

        status, short = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://b23.tv/known-video"},
        )
        assert status == 200
        assert short["reused"] is True
        assert short["media"]["media_id"] == first["media"]["media_id"]

        status, inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert len(inbox["media"]) == 1


def test_bilibili_pages_create_distinct_media_and_transcribe_targets(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, first_submission = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://www.bilibili.com/video/BV1PubFixtAA/?p=2"},
        )
        assert status == 202
        assert first_submission["media"]["content_id"] == "BV1PubFixtAA:p2"
        assert first_submission["media"]["normalized_url"] == (
            "https://www.bilibili.com/video/BV1PubFixtAA/?p=2"
        )
        status, second_submission = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://www.bilibili.com/video/BV1PubFixtAA/"},
        )
        assert status == 202
        assert second_submission["reused"] is False
        assert second_submission["media"]["content_id"] == "BV1PubFixtAA"
        assert second_submission["media"]["media_id"] != first_submission["media"]["media_id"]
        assert second_submission["target"]["target_id"] != first_submission["target"]["target_id"]

        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("page-worker", transcribe_slots=2),
        )
        assert status == 200
        status, first_claim = post_json(
            host,
            port,
            "/api/workers/page-worker/leases/claim",
            {},
        )
        assert status == 200
        status, second_claim = post_json(
            host,
            port,
            "/api/workers/page-worker/leases/claim",
            {},
        )
        assert status == 200
        claimed_urls = {
            first_claim["lease"]["input"]["url"],
            second_claim["lease"]["input"]["url"],
        }
        assert claimed_urls == {
            "https://www.bilibili.com/video/BV1PubFixtAA/",
            "https://www.bilibili.com/video/BV1PubFixtAA/?p=2",
        }

        status, third_claim = post_json(
            host,
            port,
            "/api/workers/page-worker/leases/claim",
            {},
        )
        assert status == 200
        assert third_claim == {"lease": None}


def test_fake_worker_completes_transcript_and_result_survives_restart(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    transcript = "Fake transcript\n"
    srt = "1\n00:00:00,000 --> 00:00:02,000\nFake transcript\n"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://www.bilibili.com/video/bv1PubFixtBB/?p=2"},
        )
        assert status == 202
        media_id = str(created["media"]["media_id"])

        status, registered = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("fake-worker"),
        )
        assert status == 200
        assert registered["worker"]["worker_id"] == "fake-worker"
        assert registered["worker"]["capabilities"] == ["transcribe"]
        status, _ = post_json(
            host,
            port,
            "/api/workers/other-worker/leases/claim",
            {},
        )
        assert status == 404
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("other-worker"),
        )
        assert status == 200

        status, claimed = post_json(
            host,
            port,
            "/api/workers/fake-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        assert lease["kind"] == "transcribe"
        assert lease["media_id"] == media_id
        assert lease["input"] == {
            "platform": "bilibili",
            "content_id": "BV1PubFixtBB:p2",
            "url": "https://www.bilibili.com/video/BV1PubFixtBB/?p=2",
        }
        assert lease["expires_at"] > lease["leased_at"]

        status, active = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert active["media"]["status"] == "processing"
        assert active["targets"][0]["status"] == "processing"
        assert active["stages"][0]["status"] == "leased"

        status, conflict = post_json(
            host,
            port,
            f"/api/workers/other-worker/leases/{lease['lease_id']}/complete",
            {"main_transcript": "tampered\n", "srt": "tampered\n"},
        )
        assert status == 409
        assert conflict["error"] == "lease_conflict"

        status, completed = post_json(
            host,
            port,
            f"/api/workers/fake-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": transcript,
                "srt": srt,
                "media_duration_seconds": 2.0,
            },
        )
        assert status == 200
        assert completed["media"]["status"] == "completed"
        assert completed["targets"][0]["status"] == "completed"
        assert completed["stages"][0]["status"] == "completed"
        assert [artifact["kind"] for artifact in completed["artifacts"]] == [
            "main_transcript",
            "srt",
        ]
        assert completed["artifacts"][0]["sha256"] == sha256(
            transcript.encode("utf-8")
        ).hexdigest()
        assert completed["artifacts"][1]["sha256"] == sha256(
            srt.encode("utf-8")
        ).hexdigest()

        status, conflict = post_json(
            host,
            port,
            f"/api/workers/fake-worker/leases/{lease['lease_id']}/complete",
            {"main_transcript": "tampered\n", "srt": "tampered\n"},
        )
        assert status == 409
        assert conflict["error"] == "lease_conflict"

        status, content_type, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert status == 200
        assert content_type.startswith("text/plain")
        assert body == transcript

        status, content_type, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/srt",
        )
        assert status == 200
        assert content_type.startswith("application/x-subrip")
        assert body == srt

    with running_server(base_dir, workspace) as (host, port):
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["media"]["status"] == "completed"
        assert detail["targets"][0]["status"] == "completed"
        assert detail["stages"][0]["status"] == "completed"
        assert len(detail["artifacts"]) == 2

        status, _, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert status == 200
        assert body == transcript



def test_worker_completion_records_platform_caption_and_raw_source(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    transcript = "平台人工字幕\n"
    srt = "1\n00:00:00,000 --> 00:00:02,000\n平台人工字幕\n"
    raw_vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n平台人工字幕\n"
    fetches: list[dict[str, object]] = []

    def fetch_caption(**kwargs: object) -> platform_captions.PlatformCaption:
        fetches.append(kwargs)
        return platform_captions.PlatformCaption(
            main_transcript=transcript,
            srt=srt,
            subtitle_source="platform_human",
            language="zh-Hans",
            raw_subtitle=raw_vtt,
            raw_format="vtt",
            media_duration_seconds=2,
            original_language="zh-Hans",
            track_language="zh-Hans",
            platform="youtube",
            track_id="human-zh",
            fetched_at="2026-07-12T00:00:00+00:00",
            selection_basis="human_original_priority",
        )

    monkeypatch.setattr(web_module, "fetch_platform_caption", fetch_caption)
    transcript_limit = len(transcript.encode("utf-8"))
    srt_limit = len(srt.encode("utf-8"))
    source_limit = len(raw_vtt.encode("utf-8"))
    monkeypatch.setattr(media_workflow, "MAX_TRANSCRIPT_BYTES", transcript_limit)
    monkeypatch.setattr(media_workflow, "MAX_SRT_BYTES", srt_limit)
    monkeypatch.setattr(media_workflow, "MAX_SOURCE_SUBTITLE_BYTES", source_limit)
    monkeypatch.setattr(web_module, "MAX_SOURCE_SUBTITLE_BYTES", source_limit)
    monkeypatch.setattr(
        web_module,
        "MAX_WORKER_COMPLETION_BODY_BYTES",
        2 * (transcript_limit + srt_limit + source_limit) + 1024,
    )

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/human-caption",
            worker_id="caption-worker",
        )
        status, completed = post_json(
            host,
            port,
            f"/api/workers/caption-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": transcript,
                "srt": srt,
                "subtitle_source": "platform_human",
                "subtitle_language": "zh-Hans",
                "source_subtitle": raw_vtt,
                "source_subtitle_format": "vtt",
            },
        )

        assert status == 200
        assert fetches == [
            {
                "url": "https://www.youtube.com/watch?v=human-caption",
                "platform": "youtube",
                "allow_automatic": False,
            }
        ]
        assert completed["media"]["subtitle_source"] == "platform_human"
        assert completed["media"]["subtitle_language"] == "zh-Hans"
        assert completed["media"]["source_availability"] == "available"
        assert [item["kind"] for item in completed["artifacts"]] == [
            "main_transcript",
            "source_subtitle",
            "srt",
        ]
        assert completed["transcript_versions"] == [
            {
                "version_id": completed["transcript_versions"][0]["version_id"],
                "version": 1,
                "subtitle_source": "platform_human",
                "subtitle_language": "zh-Hans",
                "selection_basis": "human_original_priority",
                "is_current": True,
                "created_at": completed["transcript_versions"][0]["created_at"],
            }
        ]
        assert completed["subtitle_candidates"] == [
            {
                "platform": "youtube",
                "language": "zh-Hans",
                "candidate_type": "platform_human",
                "fetched_at": "2026-07-12T00:00:00+00:00",
                "raw_identifier": "human-zh",
                "selection_basis": "human_original_priority",
            }
        ]

        status, content_type, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/source_subtitle",
        )
        assert status == 200
        assert content_type.startswith("text/vtt")
        assert body == raw_vtt


def test_hub_rejects_platform_auto_without_downloading_or_saving(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    transcript = "Automatic caption\n"
    srt = "1\n00:00:00,000 --> 00:00:01,000\nAutomatic caption\n"
    fetched: list[dict[str, str]] = []

    def fetch_caption(**kwargs: str) -> None:
        fetched.append(kwargs)

    monkeypatch.setattr(web_module, "fetch_platform_caption", fetch_caption)

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/automatic-caption-rejected",
            worker_id="automatic-caption-worker",
        )
        status, rejected = post_json(
            host,
            port,
            f"/api/workers/automatic-caption-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": transcript,
                "srt": srt,
                "subtitle_source": "platform_auto",
                "source_subtitle": srt,
                "source_subtitle_format": "srt",
            },
        )

        assert status == 400
        assert rejected["error"] == "bad_request"
        assert fetched == []
        _, detail = get_json(host, port, f"/api/media/{media_id}")
        assert detail["stages"][0]["status"] == "leased"
        assert detail["artifacts"] == []


def test_hub_rejects_unverified_or_mismatched_platform_caption(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    completion = {
        "main_transcript": "Original caption\n",
        "srt": "1\n00:00:00,000 --> 00:00:01,000\nOriginal caption\n",
        "subtitle_source": "platform_human",
        "subtitle_language": "en",
        "source_subtitle": (
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nOriginal caption\n"
        ),
        "source_subtitle_format": "vtt",
    }
    monkeypatch.setattr(
        web_module,
        "fetch_platform_caption",
        lambda **_kwargs: platform_captions.PlatformCaption(
            main_transcript=str(completion["main_transcript"]),
            srt=str(completion["srt"]),
            subtitle_source="platform_human",
            language="en",
            raw_subtitle=str(completion["source_subtitle"]),
            raw_format="vtt",
            media_duration_seconds=1,
            original_language="en",
            track_language="en",
            platform="youtube",
            track_id="human-en",
            fetched_at="2026-07-12T00:00:00+00:00",
            selection_basis="human_original_priority",
        ),
    )

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/provenance-rejection",
            worker_id="provenance-worker",
        )
        path = f"/api/workers/provenance-worker/leases/{lease['lease_id']}/complete"
        invalid_payloads = [
            {**completion, "subtitle_source": "platform_auto"},
            {
                **completion,
                "source_subtitle": (
                    "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nUnrelated text\n"
                ),
            },
            {
                **completion,
                "main_transcript": "Fabricated transcript\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:01,000\nFabricated transcript\n"
                ),
            },
        ]
        for payload in invalid_payloads:
            status, rejected = post_json(host, port, path, payload)
            assert status == 400
            assert rejected["error"] == "bad_request"
            _, detail = get_json(host, port, f"/api/media/{media_id}")
            assert detail["stages"][0]["status"] == "leased"
            assert detail["artifacts"] == []


def test_hub_platform_verification_errors_have_stable_lease_semantics(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    payload = {
        "main_transcript": "Caption\n",
        "srt": "1\n00:00:00,000 --> 00:00:01,000\nCaption\n",
        "subtitle_source": "platform_human",
        "source_subtitle": "1\n00:00:00,000 --> 00:00:01,000\nCaption\n",
        "source_subtitle_format": "srt",
    }

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/verification-errors",
            worker_id="verification-worker",
        )
        path = f"/api/workers/verification-worker/leases/{lease['lease_id']}/complete"
        monkeypatch.setattr(
            web_module,
            "fetch_platform_caption",
            lambda **_kwargs: (_ for _ in ()).throw(
                platform_captions.PlatformCaptionProbeError("temporary probe failure")
            ),
        )
        status, rejected = post_json(host, port, path, payload)
        assert status == 503
        assert rejected["error"] == "platform_verification_failed"
        _, detail = get_json(host, port, f"/api/media/{media_id}")
        assert detail["stages"][0]["status"] == "leased"

        monkeypatch.setattr(
            web_module,
            "fetch_platform_caption",
            lambda **_kwargs: (_ for _ in ()).throw(
                platform_captions.PlatformSourceUnavailableError("video removed")
            ),
        )
        status, rejected = post_json(host, port, path, payload)
        assert status == 409
        assert rejected["error"] == "source_unavailable"
        _, detail = get_json(host, port, f"/api/media/{media_id}")
        assert detail["media"]["source_availability"] == "unavailable"
        assert detail["stages"][0]["error_code"] == "source_unavailable"


def test_force_local_retranscription_preserves_old_version_until_success(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    old_transcript = "Platform version\n"
    old_srt = "1\n00:00:00,000 --> 00:00:01,000\nPlatform version\n"
    monkeypatch.setattr(
        web_module,
        "fetch_platform_caption",
        lambda **_kwargs: platform_captions.PlatformCaption(
            main_transcript=old_transcript,
            srt=old_srt,
            subtitle_source="platform_human",
            language="en",
            raw_subtitle=old_srt,
            raw_format="srt",
            media_duration_seconds=1,
            original_language="en",
            track_language="en",
            platform="youtube",
            track_id="human-en",
            fetched_at="2026-07-12T00:00:00+00:00",
            selection_basis="human_original_priority",
        ),
    )

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/force-retranscribe",
            worker_id="retranscribe-worker",
        )
        status, _ = post_json(
            host,
            port,
            f"/api/workers/retranscribe-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": old_transcript,
                "srt": old_srt,
                "subtitle_source": "platform_human",
                "subtitle_language": "en",
                "source_subtitle": old_srt,
                "source_subtitle_format": "srt",
            },
        )
        assert status == 200

        status, retry = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
        )
        assert status == 202
        assert retry["reused"] is False
        assert retry["media"]["status"] == "queued"

        status, _, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert status == 200
        assert body == old_transcript

        status, claimed = post_json(
            host,
            port,
            "/api/workers/retranscribe-worker/leases/claim",
            {},
        )
        assert status == 200
        forced_lease = claimed["lease"]
        assert forced_lease["input"]["resolution"] == {"force_local_asr": True}

        status, _ = post_json(
            host,
            port,
            f"/api/workers/retranscribe-worker/leases/{forced_lease['lease_id']}/fail",
            {"error_code": "asr_failed", "message": "temporary", "retryable": True},
        )
        assert status == 200
        status, _, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert status == 200
        assert body == old_transcript
        _, failed_detail = get_json(host, port, f"/api/media/{media_id}")
        failed_event = failed_detail["stage_history"][-1]
        assert json.loads(failed_event["resolution_json"]) == {
            "force_local_asr": True
        }

        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
        )
        assert status == 202
        status, claimed = post_json(
            host,
            port,
            "/api/workers/retranscribe-worker/leases/claim",
            {},
        )
        assert status == 200
        forced_lease = claimed["lease"]
        new_transcript = "Local ASR version\n"
        new_srt = "1\n00:00:00,000 --> 00:00:01,000\nLocal ASR version\n"
        status, completed = post_json(
            host,
            port,
            f"/api/workers/retranscribe-worker/leases/{forced_lease['lease_id']}/complete",
            {"main_transcript": new_transcript, "srt": new_srt},
        )

        assert status == 200
        assert completed["media"]["subtitle_source"] == "local_asr"
        assert [item["subtitle_source"] for item in completed["transcript_versions"]] == [
            "platform_human",
            "local_asr",
        ]
        assert [item["is_current"] for item in completed["transcript_versions"]] == [
            False,
            True,
        ]
        status, _, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert status == 200
        assert body == new_transcript

        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
        )
        assert status == 202
        _, claimed = post_json(
            host,
            port,
            "/api/workers/retranscribe-worker/leases/claim",
            {},
        )
        removed_lease = claimed["lease"]
        status, preserved = post_json(
            host,
            port,
            f"/api/workers/retranscribe-worker/leases/{removed_lease['lease_id']}/fail",
            {
                "error_code": "source_unavailable",
                "message": "video removed",
                "retryable": True,
            },
        )
        assert status == 200
        assert preserved["media"]["status"] == "completed"
        assert preserved["media"]["source_availability"] == "unavailable"
        assert preserved["targets"][0]["status"] == "completed"
        assert preserved["stages"][0]["status"] == "completed"
        assert preserved["stage_history"][-2]["status"] == "failed"
        assert preserved["stage_history"][-1]["status"] == "completed"
        _, _, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert body == new_transcript


def test_source_unavailable_retains_identity_and_completed_results(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    url = "https://youtu.be/source-lifecycle"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/media",
            {
                "url": url,
                "metadata": {"title": "RSS title", "source_availability": "available"},
                "discovery": {
                    "kind": "subscription",
                    "id": "feed-1",
                    "label": "Creator feed",
                },
            },
        )
        assert status == 202
        media_id = str(created["media"]["media_id"])
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("source-worker"),
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/source-worker/leases/claim",
            {},
        )
        lease = claimed["lease"]
        status, failed = post_json(
            host,
            port,
            f"/api/workers/source-worker/leases/{lease['lease_id']}/fail",
            {
                "error_code": "source_unavailable",
                "message": "platform returned 404",
                "retryable": True,
            },
        )
        assert status == 200
        assert failed["media"]["source_availability"] == "unavailable"
        assert failed["media"]["title"] == "RSS title"
        assert failed["media"]["discoveries"][0]["id"] == "feed-1"
        assert failed["artifacts"] == []

        status, _ = post_json(
            host,
            port,
            "/api/media",
            {"url": url, "metadata": {"source_availability": "available"}},
        )
        assert status == 200
        status, _ = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {},
        )
        assert status == 202
        status, claimed = post_json(
            host,
            port,
            "/api/workers/source-worker/leases/claim",
            {},
        )
        lease = claimed["lease"]
        status, completed = post_json(
            host,
            port,
            f"/api/workers/source-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "Recovered\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nRecovered\n",
            },
        )
        assert status == 200
        assert completed["media"]["status"] == "completed"

        status, rediscovered = post_json(
            host,
            port,
            "/api/media",
            {"url": url, "metadata": {"source_availability": "unavailable"}},
        )
        assert status == 200
        assert rediscovered["media"]["status"] == "completed"
        assert rediscovered["media"]["source_availability"] == "unavailable"
        status, _, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert status == 200
        assert body == "Recovered\n"


def test_expired_lease_is_reclaimed_after_hub_restart(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    clock = [datetime(2026, 1, 1, tzinfo=UTC)]
    monkeypatch.setattr(
        media_workflow,
        "_utc_now",
        lambda: clock[0],
        raising=False,
    )

    with running_server(base_dir, workspace) as (host, port):
        media_id, stale_lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/lease-recovery",
            worker_id="stopped-worker",
        )
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("replacement-worker"),
        )
        assert status == 200

    clock[0] += timedelta(seconds=61)

    with running_server(base_dir, workspace) as (host, port):
        status, inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert inbox["media"][0]["media_id"] == media_id
        assert inbox["media"][0]["status"] == "queued"

        status, recovered = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert recovered["media"]["status"] == "queued"
        assert recovered["targets"][0]["status"] == "queued"
        assert recovered["stages"][0]["status"] == "queued"
        assert recovered["stages"][0]["worker_id"] is None
        assert recovered["stages"][0]["leased_at"] is None
        assert recovered["stages"][0]["expires_at"] is None

        status, claimed = post_json(
            host,
            port,
            "/api/workers/replacement-worker/leases/claim",
            {},
        )
        assert status == 200
        current_lease = claimed["lease"]
        assert current_lease["media_id"] == media_id
        assert current_lease["lease_id"] != stale_lease["lease_id"]

        status, conflict = post_json(
            host,
            port,
            f"/api/workers/stopped-worker/leases/{stale_lease['lease_id']}/complete",
            {"main_transcript": "stale\n", "srt": "stale\n"},
        )
        assert status == 409
        assert conflict["error"] == "lease_conflict"

        status, completed = post_json(
            host,
            port,
            f"/api/workers/replacement-worker/leases/{current_lease['lease_id']}/complete",
            {
                "main_transcript": "current\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\ncurrent\n",
            },
        )
        assert status == 200
        assert completed["media"]["status"] == "completed"


def test_worker_claim_starts_lease_after_database_lock_wait(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, _ = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://youtu.be/claim-lock-wait"},
        )
        assert status == 202
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("claim-lock-worker"),
        )
        assert status == 200

        before_lock = datetime(2026, 1, 1, tzinfo=UTC)
        after_lock = before_lock + timedelta(seconds=120)
        lock_released = Event()
        clock_read_before_release = Event()

        def lease_clock() -> datetime:
            if lock_released.is_set():
                return after_lock
            clock_read_before_release.set()
            return before_lock

        monkeypatch.setattr(media_workflow, "_utc_now", lease_clock)
        lock_connection = sqlite3.connect(workspace / "media.sqlite3", timeout=5)
        try:
            lock_connection.execute("BEGIN IMMEDIATE")
            with ThreadPoolExecutor(max_workers=1) as executor:
                claim = executor.submit(
                    post_json,
                    host,
                    port,
                    "/api/workers/claim-lock-worker/leases/claim",
                    {},
                )
                clock_read_before_release.wait(timeout=1)
                lock_released.set()
                lock_connection.commit()
                status, claimed = claim.result(timeout=5)
        finally:
            lock_connection.close()

        assert status == 200
        assert claimed["lease"]["leased_at"] == after_lock.isoformat()
        assert claimed["lease"]["expires_at"] == (
            after_lock + timedelta(seconds=60)
        ).isoformat()


def test_worker_completion_checks_expiry_after_database_lock_wait(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        _, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/lease-lock-wait",
            worker_id="lock-wait-worker",
        )
        expires_at = datetime.fromisoformat(str(lease["expires_at"]))
        lock_released = Event()
        clock_read_before_release = Event()

        def lease_clock() -> datetime:
            if lock_released.is_set():
                return expires_at + timedelta(seconds=1)
            clock_read_before_release.set()
            return expires_at - timedelta(seconds=1)

        monkeypatch.setattr(media_workflow, "_utc_now", lease_clock)
        lock_connection = sqlite3.connect(workspace / "media.sqlite3", timeout=5)
        try:
            lock_connection.execute("BEGIN IMMEDIATE")
            with ThreadPoolExecutor(max_workers=1) as executor:
                completion = executor.submit(
                    post_json,
                    host,
                    port,
                    f"/api/workers/lock-wait-worker/leases/{lease['lease_id']}/complete",
                    {
                        "main_transcript": "expired\n",
                        "srt": "1\n00:00:00,000 --> 00:00:01,000\nexpired\n",
                    },
                )
                clock_read_before_release.wait(timeout=1)
                lock_released.set()
                lock_connection.commit()
                status, rejected = completion.result(timeout=5)
        finally:
            lock_connection.close()

        assert status == 409
        assert rejected["error"] == "lease_conflict"


def test_transcript_timing_allows_small_duration_rounding_error() -> None:
    media_workflow._validate_transcript_and_srt(  # noqa: SLF001
        "matching text\n",
        "1\n00:00:00,000 --> 00:00:01,133\nmatching text\n",
        media_duration_seconds=1,
    )

    with pytest.raises(ValueError, match="timeline exceeds media duration"):
        media_workflow._validate_transcript_and_srt(  # noqa: SLF001
            "matching text\n",
            "1\n00:00:00,000 --> 00:00:01,251\nmatching text\n",
            media_duration_seconds=1,
        )


def test_worker_cannot_complete_with_malformed_or_mismatched_srt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/srt-validation",
            worker_id="srt-worker",
        )
        completion_path = (
            f"/api/workers/srt-worker/leases/{lease['lease_id']}/complete"
        )
        for transcript, invalid_srt in (
            ("matching text\n", "not an srt\n"),
            (
                "matching text\n",
                "1\n00:00:01,000 --> 00:00:00,000\nmatching text\n",
            ),
            (
                "matching text\n",
                "1\n00:00:00,000 --> 00:00:01,000\ndifferent text\n",
            ),
            (
                "alpha beta gamma\n",
                "1\n00:00:00,000 --> 00:00:01,000\nbeta\n",
            ),
            (
                "alpha beta\n",
                "1\n00:00:00,000 --> 00:00:01,000\nbeta\n\n"
                "2\n00:00:01,000 --> 00:00:02,000\nalpha\n",
            ),
            (
                "matching text\n",
                "7\n00:00:00,000 --> 00:00:01,000\nmatching text\n",
            ),
        ):
            status, rejected = post_json(
                host,
                port,
                completion_path,
                {"main_transcript": transcript, "srt": invalid_srt},
            )
            assert status == 400
            assert rejected["error"] == "bad_request"

            status, detail = get_json(host, port, f"/api/media/{media_id}")
            assert status == 200
            assert detail["media"]["status"] == "processing"
            assert detail["targets"][0]["status"] == "processing"
            assert detail["stages"][0]["status"] == "leased"
            assert detail["artifacts"] == []

        status, rejected = post_json(
            host,
            port,
            completion_path,
            {
                "main_transcript": "matching text\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nmatching text\n",
                "media_duration_seconds": 3600,
            },
        )
        assert status == 400
        assert rejected["error"] == "bad_request"

        for incomplete_srt in (
            "1\n00:50:00,000 --> 01:00:00,000\nmatching text\n",
            (
                "1\n00:00:00,000 --> 00:00:05,000\nmatching\n\n"
                "2\n00:50:00,000 --> 01:00:00,000\ntext\n"
            ),
        ):
            status, rejected = post_json(
                host,
                port,
                completion_path,
                {
                    "main_transcript": "matching text\n",
                    "srt": incomplete_srt,
                    "media_duration_seconds": 3600,
                },
            )
            assert status == 400
            assert rejected["error"] == "bad_request"

        for invalid_duration in (True, float("nan"), float("inf")):
            status, rejected = post_json(
                host,
                port,
                completion_path,
                {
                    "main_transcript": "matching text\n",
                    "srt": "1\n00:00:00,000 --> 00:00:01,000\nmatching text\n",
                    "media_duration_seconds": invalid_duration,
                },
            )
            assert status == 400
            assert rejected["error"] == "bad_request"

        status, rejected = _post_json(
            host,
            port,
            completion_path,
            {
                "main_transcript": "matching text\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nmatching text\n",
            },
        )
        assert status == 400
        assert rejected["error"] == "bad_request"

        status, rejected = post_json(
            host,
            port,
            completion_path,
            {
                "main_transcript": "matching text\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nmatching text\n",
                "media_duration_seconds": 29,
            },
        )
        assert status == 400
        assert rejected["error"] == "bad_request"

        monkeypatch.setattr(media_workflow, "MAX_SOURCE_SUBTITLE_BYTES", 16)
        monkeypatch.setattr(web_module, "MAX_SOURCE_SUBTITLE_BYTES", 16)
        status, rejected = post_json(
            host,
            port,
            completion_path,
            {
                "main_transcript": "matching text\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nmatching text\n",
                "subtitle_source": "platform_human",
                "source_subtitle": "x" * 17,
                "source_subtitle_format": "srt",
            },
        )
        assert status == 400
        assert rejected["error"] == "bad_request"
        _, unchanged = get_json(host, port, f"/api/media/{media_id}")
        assert unchanged["stages"][0]["status"] == "leased"

        with monkeypatch.context() as limited_body:
            limited_body.setattr(web_module, "MAX_WORKER_COMPLETION_BODY_BYTES", 16)
            status, rejected = post_json(
                host,
                port,
                completion_path,
                {
                    "main_transcript": "matching text\n",
                    "srt": (
                        "1\n00:00:00,000 --> 00:00:01,000\nmatching text\n"
                    ),
                },
            )
        assert status == 400
        assert rejected["error"] == "bad_request"
        _, unchanged = get_json(host, port, f"/api/media/{media_id}")
        assert unchanged["stages"][0]["status"] == "leased"

        status, completed = post_json(
            host,
            port,
            completion_path,
            {
                "main_transcript": "你好世界\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:01,000\n你好\n\n"
                    "2\n00:00:01,000 --> 00:00:02,000\n世界\n"
                ),
                "media_duration_seconds": 2.0,
            },
        )
        assert status == 200
        assert completed["media"]["status"] == "completed"


def test_media_store_rejects_non_finite_or_boolean_duration(tmp_path: Path) -> None:
    store = media_workflow.MediaStore(tmp_path / "media-store")
    store.get_or_create_transcribe_target("https://youtu.be/direct-duration")
    store.register_worker(
        "direct-worker",
        ["transcribe"],
        software_version="test",
        model_revisions={"transcribe": "fake"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("direct-worker")
    assert lease is not None

    for invalid_duration in (True, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="finite number"):
            store.complete_transcribe(
                "direct-worker",
                str(lease["lease_id"]),
                "matching text\n",
                "1\n00:00:00,000 --> 00:00:01,000\nmatching text\n",
                media_duration_seconds=invalid_duration,
            )


def test_worker_completion_rejects_non_string_transcript_fields(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/typed-transcript",
            worker_id="typed-worker",
        )
        completion_path = (
            f"/api/workers/typed-worker/leases/{lease['lease_id']}/complete"
        )
        status, rejected = post_json(
            host,
            port,
            completion_path,
            {
                "main_transcript": {"text": "hello"},
                "srt": (
                    "1\n00:00:00,000 --> 00:00:01,000\n"
                    "{'text': 'hello'}\n"
                ),
            },
        )
        assert status == 400
        assert rejected["error"] == "bad_request"

        status, completed = post_json(
            host,
            port,
            completion_path,
            {
                "main_transcript": "hello\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nhello\n",
            },
        )
        assert status == 200
        assert completed["media"]["media_id"] == media_id
        assert completed["media"]["status"] == "completed"


def test_corrupted_artifact_is_not_served_as_verified(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/integrity-check",
            worker_id="integrity-worker",
        )
        status, _ = post_json(
            host,
            port,
            f"/api/workers/integrity-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "verified\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nverified\n",
            },
        )
        assert status == 200

        transcript_path = next(
            (workspace / "media_artifacts").rglob("main_transcript.txt")
        )
        transcript_path.write_text("tampered\n", encoding="utf-8")

        status, content_type, body = get_text(
            host,
            port,
            f"/api/media/{media_id}/artifacts/main_transcript",
        )
        assert status == 409
        assert content_type.startswith("application/json")
        assert "artifact_integrity_failed" in body


def test_transcript_publication_syncs_files_and_parent_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = media_workflow.MediaStore(tmp_path / "workspace")
    store.get_or_create_transcribe_target("https://youtu.be/durable-artifacts")
    store.register_worker(
        "durable-worker",
        ["transcribe"],
        software_version="test",
        model_revisions={"transcribe": "test"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("durable-worker")
    assert lease is not None
    synced_modes: list[int] = []
    real_fsync = os.fsync

    def record_fsync(file_descriptor: int) -> None:
        synced_modes.append(os.fstat(file_descriptor).st_mode)
        real_fsync(file_descriptor)

    monkeypatch.setattr(os, "fsync", record_fsync)

    store.complete_transcribe(
        "durable-worker",
        str(lease["lease_id"]),
        "durable\n",
        "1\n00:00:00,000 --> 00:00:01,000\ndurable\n",
        media_duration_seconds=1,
    )

    assert sum(stat.S_ISREG(mode) for mode in synced_modes) >= 2
    assert sum(stat.S_ISDIR(mode) for mode in synced_modes) >= 2


def test_unverified_committed_file_does_not_complete_media(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    original_replace = Path.replace

    def corrupt_after_replace(path: Path, target: Path):
        result = original_replace(path, target)
        committed_path = Path(target)
        if committed_path.name == "main_transcript.txt":
            committed_path.write_text("corrupted after commit\n", encoding="utf-8")
        return result

    monkeypatch.setattr(Path, "replace", corrupt_after_replace)

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/commit-integrity",
            worker_id="commit-worker",
        )

        status, failed = post_json(
            host,
            port,
            f"/api/workers/commit-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "verified\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nverified\n",
            },
        )
        assert status == 500
        assert failed["error"] == "artifact_integrity_failed"

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["media"]["status"] == "processing"
        assert detail["targets"][0]["status"] == "processing"
        assert detail["stages"][0]["status"] == "leased"
        assert detail["artifacts"] == []
        assert not list((workspace / "media_artifacts").rglob("main_transcript.txt"))


def test_artifact_write_error_returns_http_failure_and_preserves_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    original_open = Path.open

    def fail_transcript_open(path: Path, *args, **kwargs):
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if path.name.startswith(".main_transcript.txt.") and "w" in mode:
            raise OSError("disk full")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_transcript_open)

    with running_server(base_dir, workspace) as (host, port):
        media_id, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/artifact-write-error",
            worker_id="write-error-worker",
        )
        completion_path = (
            f"/api/workers/write-error-worker/leases/{lease['lease_id']}/complete"
        )
        payload = {
            "main_transcript": "retryable\n",
            "srt": "1\n00:00:00,000 --> 00:00:01,000\nretryable\n",
        }

        status, failed = post_json(host, port, completion_path, payload)
        assert status == 500
        assert failed["error"] == "artifact_write_failed"

        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["media"]["status"] == "processing"
        assert detail["stages"][0]["status"] == "leased"
        assert detail["artifacts"] == []

        monkeypatch.setattr(Path, "open", original_open)
        status, completed = post_json(host, port, completion_path, payload)
        assert status == 200
        assert completed["media"]["status"] == "completed"


def test_worker_descriptor_and_heartbeat_survive_hub_and_worker_restart(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    clock = [datetime(2026, 1, 1, tzinfo=UTC)]
    monkeypatch.setattr(media_workflow, "_utc_now", lambda: clock[0])
    descriptor = {
        "worker_id": "durable-worker",
        "software_version": "1.2.3",
        "protocol_version": media_workflow.WORKER_PROTOCOL_VERSION,
        "capabilities": ["transcribe", "align", TEST_ANALYSIS_CAPABILITY, "tts"],
        "model_revisions": {
            "transcribe": "qwen-asr-rev-a",
            "align": "qwen-align-rev-a",
            TEST_ANALYSIS_CAPABILITY: TEST_ANALYSIS_MODEL,
            "tts": "cosyvoice-rev-a",
        },
        "slots": {
            "transcribe": 1,
            TEST_ANALYSIS_CAPABILITY: 1,
            "realtime_asr": 1,
            "realtime_tts": 1,
        },
        "mode": "remote",
    }

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/media",
            {"url": "https://youtu.be/worker-heartbeat"},
        )
        assert status == 202
        media_id = str(created["media"]["media_id"])

        status, registered = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200
        first_registration = registered["worker"]
        assert first_registration["software_version"] == "1.2.3"
        assert first_registration["model_revisions"] == descriptor["model_revisions"]
        assert first_registration["slots"] == descriptor["slots"]
        assert first_registration["mode"] == "remote"
        assert first_registration["health"] == "online"

        status, claimed = post_json(
            host,
            port,
            "/api/workers/durable-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]

    clock[0] += timedelta(seconds=30)
    with running_server(base_dir, workspace) as (host, port):
        restarted_descriptor = {**descriptor, "software_version": "1.2.4"}
        status, registered = post_json(
            host,
            port,
            "/api/workers/register",
            restarted_descriptor,
        )
        assert status == 200
        assert registered["worker"]["registered_at"] == first_registration["registered_at"]
        assert registered["worker"]["software_version"] == "1.2.4"
        assert [item["lease_id"] for item in registered["leases"]] == [
            lease["lease_id"]
        ]

        clock[0] += timedelta(seconds=10)
        status, heartbeat = post_json(
            host,
            port,
            "/api/workers/durable-worker/heartbeat",
            {
                "lease_ids": [lease["lease_id"]],
                "slots": {"transcribe": 0, "realtime_asr": 1, "realtime_tts": 1},
            },
        )
        assert status == 200
        assert heartbeat["worker"]["last_seen_at"] == clock[0].isoformat()
        assert heartbeat["worker"]["slots"]["transcribe"] == 0
        assert heartbeat["leases"] == [
            {
                "lease_id": lease["lease_id"],
                "expires_at": (clock[0] + timedelta(seconds=60)).isoformat(),
            }
        ]

        status, workers = get_json(host, port, "/api/workers")
        assert status == 200
        assert workers["workers"][0]["worker_id"] == "durable-worker"
        assert workers["workers"][0]["health"] == "online"
        assert workers["workers"][0]["active_lease_count"] == 1

        clock[0] += timedelta(seconds=50)
        status, completed = post_json(
            host,
            port,
            f"/api/workers/durable-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "renewed lease\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nrenewed lease\n",
            },
        )
        assert status == 200
        assert completed["media"]["media_id"] == media_id
        assert completed["media"]["status"] == "completed"


def test_expired_worker_heartbeat_is_rejected_before_reclaim(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    clock = [datetime(2026, 1, 1, tzinfo=UTC)]
    monkeypatch.setattr(media_workflow, "_utc_now", lambda: clock[0])

    with running_server(base_dir, workspace) as (host, port):
        media_id, stale_lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/stale-heartbeat",
            worker_id="stale-worker",
        )
        clock[0] += timedelta(seconds=61)

        status, rejected = post_json(
            host,
            port,
            "/api/workers/stale-worker/heartbeat",
            {"lease_ids": [stale_lease["lease_id"]]},
        )
        assert status == 409
        assert rejected["error"] == "lease_conflict"

        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("replacement-worker"),
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/replacement-worker/leases/claim",
            {},
        )
        assert status == 200
        assert claimed["lease"]["media_id"] == media_id
        assert claimed["lease"]["lease_id"] != stale_lease["lease_id"]

        status, rejected = post_json(
            host,
            port,
            f"/api/workers/stale-worker/leases/{stale_lease['lease_id']}/complete",
            {"main_transcript": "stale\n", "srt": "stale\n"},
        )
        assert status == 409
        assert rejected["error"] == "lease_conflict"


def test_hub_assigns_only_with_matching_capability_and_available_slot(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        for suffix in ("first", "second"):
            status, _ = post_json(
                host,
                port,
                "/api/media",
                {"url": f"https://youtu.be/slot-{suffix}"},
            )
            assert status == 202

        status, incomplete = post_json(
            host,
            port,
            "/api/workers/register",
            {"worker_id": "incomplete-worker", "capabilities": ["transcribe"]},
        )
        assert status == 400
        assert incomplete["error"] == "bad_request"

        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("analysis-only-worker", capabilities=["analysis"]),
        )
        assert status == 200
        status, incapable = post_json(
            host,
            port,
            "/api/workers/analysis-only-worker/leases/claim",
            {},
        )
        assert status == 409
        assert incapable["error"] == "worker_not_capable"

        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("one-slot-worker"),
        )
        assert status == 200
        status, first = post_json(
            host,
            port,
            "/api/workers/one-slot-worker/leases/claim",
            {},
        )
        assert status == 200
        assert first["lease"] is not None

        status, busy = post_json(
            host,
            port,
            "/api/workers/one-slot-worker/leases/claim",
            {},
        )
        assert status == 200
        assert busy == {"lease": None}


@pytest.mark.parametrize("release_mode", ["complete", "fail", "expire"])
def test_transcribe_slot_release_respects_downscaled_capacity(
    tmp_path: Path,
    release_mode: str,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        for suffix in ("first", "second"):
            status, _ = post_json(
                host,
                port,
                "/api/media",
                {"url": f"https://youtu.be/transcribe-downscale-{suffix}"},
            )
            assert status == 202

        descriptor = worker_descriptor(
            "downscaled-transcribe-worker",
            transcribe_slots=2,
        )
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
                "/api/workers/downscaled-transcribe-worker/leases/claim",
                {},
            )
            assert status == 200
            assert claimed["lease"]["kind"] == "transcribe"
            leases.append(claimed["lease"])

        descriptor["slots"]["transcribe"] = 1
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
                    f"/api/workers/downscaled-transcribe-worker/leases/{lease['lease_id']}/complete",
                    {
                        "main_transcript": "测试文稿。\n",
                        "srt": (
                            "1\n00:00:00,000 --> 00:00:01,000\n测试文稿。\n"
                        ),
                        "media_duration_seconds": 1.0,
                    },
                )
                assert status == 200
            elif release_mode == "fail":
                status, _ = post_json(
                    host,
                    port,
                    f"/api/workers/downscaled-transcribe-worker/leases/{lease['lease_id']}/fail",
                    {
                        "error_code": "download_failed",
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
            if item["worker_id"] == "downscaled-transcribe-worker"
        )
        assert worker["slots"]["transcribe"] == 0
        status, busy = post_json(
            host,
            port,
            "/api/workers/downscaled-transcribe-worker/leases/claim",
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
        if item["worker_id"] == "downscaled-transcribe-worker"
    )
    assert worker["slots"]["transcribe"] == 1


def test_transcribe_slot_release_preserves_heartbeat_backpressure(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, lease = create_claimed_media(
            host,
            port,
            url="https://youtu.be/transcribe-backpressure",
            worker_id="backpressure-transcribe-worker",
        )
        descriptor = worker_descriptor(
            "backpressure-transcribe-worker",
            transcribe_slots=2,
        )
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            descriptor,
        )
        assert status == 200
        status, heartbeat = post_json(
            host,
            port,
            "/api/workers/backpressure-transcribe-worker/heartbeat",
            {
                "lease_ids": [lease["lease_id"]],
                "slots": {"transcribe": 0},
            },
        )
        assert status == 200
        assert heartbeat["worker"]["slots"]["transcribe"] == 0
        status, _ = post_json(
            host,
            port,
            "/api/workers/backpressure-transcribe-worker/leases/"
            f"{lease['lease_id']}/complete",
            {
                "main_transcript": "测试文稿。\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\n测试文稿。\n",
                "media_duration_seconds": 1.0,
            },
        )
        assert status == 200
        status, workers = get_json(host, port, "/api/workers")
        assert status == 200

    worker = next(
        item
        for item in workers["workers"]
        if item["worker_id"] == "backpressure-transcribe-worker"
    )
    assert worker["slots"]["transcribe"] == 1


def test_all_in_one_worker_uses_durable_worker_protocol(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    monkeypatch.setattr(
        worker_runtime,
        "process_pipeline_lease",
        lambda _pipeline, _lease: worker_runtime.LocalAsrResult(
            main_transcript="all-in-one transcript\n",
            srt="1\n00:00:00,000 --> 00:00:01,000\nall-in-one transcript\n",
            job_id="stubbed-all-in-one-job",
            media_duration_seconds=1.0,
        ),
    )
    monkeypatch.setattr(
        worker_runtime.Pipeline,
        "cleanup_transient",
        lambda _pipeline, _job_id: None,
    )
    media, _, _ = state.media_store().get_or_create_transcribe_target(
        "https://youtu.be/all-in-one-worker"
    )

    state.ensure_local_worker()
    try:
        detail: dict[str, Any] = {}
        for _ in range(100):
            detail = state.media_store().media_detail(str(media["media_id"]))
            if detail["media"]["status"] == "completed":
                break
            time.sleep(0.05)
        assert detail["media"]["status"] == "completed"
        assert detail["stages"][0]["worker_id"] == "local-worker"
        assert [item["kind"] for item in detail["artifacts"]] == [
            "main_transcript",
            "srt",
        ]
        worker = state.media_store().list_workers()[0]
        assert worker["worker_id"] == "local-worker"
        assert worker["mode"] == "all_in_one"
        assert worker["health"] == "online"
    finally:
        state.stop_local_worker()

    restarted = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    persisted = restarted.media_store().media_detail(str(media["media_id"]))
    assert persisted["media"]["status"] == "completed"
    restarted.media_store().register_worker(
        "replacement-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-transcribe-revision"},
        slots={"transcribe": 1},
    )
    assert restarted.media_store().claim_work("replacement-worker") is None


def test_idle_all_in_one_worker_closes_database_connections_without_gc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    state.media_store()
    connections = []

    class TrackedConnection(sqlite_connection._ClosingConnection):
        def __init__(self, database, *args, **kwargs):
            super().__init__(database, *args, **kwargs)
            self.explicitly_closed = False
            if Path(database).is_relative_to(workspace):
                connections.append(self)

        def close(self):
            super().close()
            self.explicitly_closed = True

    monkeypatch.setattr(sqlite_connection, "_ClosingConnection", TrackedConnection)
    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        state.ensure_local_worker()
        for _ in range(100):
            if state.media_store().list_workers():
                break
            time.sleep(0.02)
        else:
            raise AssertionError("local worker did not register")
        time.sleep(2.2)
    finally:
        state.stop_local_worker()
        if gc_was_enabled:
            gc.enable()
        gc.collect()

    assert len(connections) >= 3
    assert all(connection.explicitly_closed for connection in connections)


@pytest.mark.parametrize(
    ("platform", "url"),
    [
        ("youtube", "https://youtu.be/all-in-one-caption"),
        ("bilibili", "https://www.bilibili.com/video/BV1caption"),
    ],
)
def test_all_in_one_worker_prefers_platform_caption_without_running_pipeline(
    tmp_path: Path,
    monkeypatch,
    platform: str,
    url: str,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    monkeypatch.setattr(
        platform_captions,
        "_extract_info_with_ytdlp",
        lambda _url: {
            "language": "en",
            "duration": 2,
            "subtitles": {
                "en": [
                        {
                            "ext": "vtt",
                            **(
                                {"bilibili_ai_type": 0}
                                if platform == "bilibili"
                                else {}
                            ),
                            "data": (
                            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n"
                            "Preferred platform caption\n"
                        ),
                    }
                ]
            },
        },
    )
    monkeypatch.setattr(
        worker_runtime.Pipeline,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("platform caption must bypass download and local ASR")
        ),
    )
    media, _, _ = state.media_store().get_or_create_transcribe_target(url)
    assert media["platform"] == platform

    state.ensure_local_worker()
    try:
        detail: dict[str, Any] = {}
        for _ in range(100):
            detail = state.media_store().media_detail(str(media["media_id"]))
            if detail["media"]["status"] == "completed":
                break
            time.sleep(0.05)
        assert detail["media"]["status"] == "completed"
        assert detail["media"]["subtitle_source"] == "platform_human"
        assert detail["media"]["subtitle_language"] == "en"
        assert [item["kind"] for item in detail["artifacts"]] == [
            "main_transcript",
            "source_subtitle",
            "srt",
        ]
    finally:
        state.stop_local_worker()


@pytest.mark.parametrize(
    ("url", "caption_metadata"),
    [
        (
            "https://youtu.be/all-in-one-caption-fallback",
            {
                "language": "zh",
                "duration": 60,
                "subtitles": {"zh": [{"ext": "vtt", "data": "malformed"}]},
            },
        ),
        (
            "https://www.bilibili.com/video/BV1fallback",
            {
                "language": "zh",
                "duration": 60,
                "subtitles": {"zh": [{"ext": "vtt", "data": "malformed"}]},
            },
        ),
        (
            "https://youtu.be/automatic-caption",
            {
                "language": "en",
                "duration": 2,
                "subtitles": {},
                "automatic_captions": {
                    "en": [{"ext": "vtt", "url": "https://caption.test/youtube-auto"}]
                },
            },
        ),
        (
            "https://www.bilibili.com/video/BV1automatic",
            {
                "language": "zh",
                "duration": 2,
                "subtitles": {
                    "zh": [{
                        "ext": "vtt",
                        "url": "https://caption.test/bilibili-auto",
                        "bilibili_ai_type": 1,
                    }]
                },
            },
        ),
        (
            "https://youtu.be/no-caption",
            {"language": "en", "duration": 2, "subtitles": {}},
        ),
        (
            "https://youtu.be/incomplete-caption",
            {
                "language": "en",
                "duration": 600,
                "subtitles": {
                    "en": [{
                        "ext": "vtt",
                        "data": (
                            "WEBVTT\n\n00:00:00.000 --> 00:00:10.000\n"
                            "Only the opening\n"
                        ),
                    }]
                },
            },
        ),
        (
            "https://www.bilibili.com/video/BV1wronglanguage",
            {
                "language": "zh",
                "duration": 2,
                "subtitles": {
                    "en": [{
                        "ext": "vtt",
                        "data": (
                            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n"
                            "Wrong language\n"
                        ),
                        "bilibili_ai_type": 0,
                    }]
                },
            },
        ),
    ],
)
def test_all_in_one_worker_falls_back_without_usable_human_caption(
    tmp_path: Path,
    monkeypatch,
    url: str,
    caption_metadata: dict[str, Any],
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    artifact_dir = tmp_path / "fake-pipeline"
    artifact_dir.mkdir()
    (artifact_dir / "transcript.txt").write_text("Local fallback\n", encoding="utf-8")
    (artifact_dir / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nLocal fallback\n",
        encoding="utf-8",
    )

    class Store:
        @staticmethod
        def job_dir(_job):
            return artifact_dir

    class FakePipeline:
        def __init__(self, *_args, **_kwargs):
            self.store = Store()
            self.cleaned: list[str] = []

        def run(self, _url, *, retain_transient=False):
            assert retain_transient is True
            return {
                "job_id": "fallback-job",
                "status": "completed",
                "duration_sec": 1.0,
                "artifacts": {
                    "transcript": "transcript.txt",
                    "srt": "transcript.srt",
                },
            }

        def cleanup_transient(self, job_id):
            self.cleaned.append(job_id)

        def cleanup_expired_transients(self):
            return []

    fetched_captions: list[str] = []

    def fetch_caption(url: str) -> str:
        fetched_captions.append(url)
        return "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nAutomatic caption\n"

    monkeypatch.setattr(
        platform_captions,
        "_extract_info_with_ytdlp",
        lambda _url: caption_metadata,
    )
    monkeypatch.setattr(platform_captions, "_fetch_caption_text", fetch_caption)
    monkeypatch.setattr(web_module, "Pipeline", FakePipeline)
    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    media, _, _ = state.media_store().get_or_create_transcribe_target(url)

    state.ensure_local_worker()
    try:
        detail: dict[str, Any] = {}
        for _ in range(100):
            detail = state.media_store().media_detail(str(media["media_id"]))
            if detail["media"]["status"] == "completed":
                break
            time.sleep(0.05)
        assert detail["media"]["status"] == "completed"
        assert detail["media"]["subtitle_source"] == "local_asr"
        assert [item["kind"] for item in detail["artifacts"]] == [
            "main_transcript",
            "srt",
        ]
        assert fetched_captions == []
    finally:
        state.stop_local_worker()


@pytest.mark.parametrize(
    "url",
    [
        "https://youtu.be/all-in-one-removed",
        "https://www.bilibili.com/video/BV1removed",
    ],
)
def test_all_in_one_worker_reports_platform_removal_to_hub(
    tmp_path: Path,
    monkeypatch,
    url: str,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(
        platform_captions,
        "_extract_info_with_ytdlp",
        lambda _url: (_ for _ in ()).throw(
            MediaDownloadError("HTTP Error 404: unavailable")
        ),
    )
    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    media, _, _ = state.media_store().get_or_create_transcribe_target(url)

    state.ensure_local_worker()
    try:
        detail: dict[str, Any] = {}
        for _ in range(100):
            detail = state.media_store().media_detail(str(media["media_id"]))
            if detail["stages"][0]["error_code"] == "source_unavailable":
                break
            time.sleep(0.05)
        assert detail["media"]["source_availability"] == "unavailable"
        assert detail["stages"][0]["error_code"] == "source_unavailable"
        assert detail["artifacts"] == []
    finally:
        state.stop_local_worker()


@pytest.mark.parametrize(
    "url",
    [
        "https://youtu.be/removed-during-download",
        "https://www.bilibili.com/video/BV1downloadremoved",
    ],
)
def test_all_in_one_worker_reports_download_time_removal_to_hub(
    tmp_path: Path,
    monkeypatch,
    url: str,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(
        platform_captions,
        "_extract_info_with_ytdlp",
        lambda _url: {"language": "en", "subtitles": {}, "automatic_captions": {}},
    )

    class RemovedPipeline:
        def __init__(self, *_args, **_kwargs):
            pass

        def cleanup_expired_transients(self):
            return []

        def run(self, _url, *, retain_transient=False):
            assert retain_transient is True
            if "youtu" in _url:
                raise _FakeYtDlpDownloadError("Video unavailable")
            raise MediaDownloadError("HTTP Error 404: video unavailable during download")

    monkeypatch.setattr(web_module, "Pipeline", RemovedPipeline)
    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    media, _, _ = state.media_store().get_or_create_transcribe_target(url)

    state.ensure_local_worker()
    try:
        detail: dict[str, Any] = {}
        for _ in range(100):
            detail = state.media_store().media_detail(str(media["media_id"]))
            if detail["stages"][0]["error_code"] == "source_unavailable":
                break
            time.sleep(0.05)
        assert detail["media"]["source_availability"] == "unavailable"
        assert detail["stages"][0]["error_code"] == "source_unavailable"
        assert detail["artifacts"] == []
    finally:
        state.stop_local_worker()


@pytest.mark.parametrize(
    "url",
    [
        "https://youtu.be/all-in-one-active-lease",
        "https://www.bilibili.com/video/BV1activelease",
    ],
)
def test_all_in_one_restart_resumes_its_active_lease(
    tmp_path: Path,
    monkeypatch,
    url: str,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    stopped = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    media, _, _ = stopped.media_store().get_or_create_transcribe_target(
        url
    )
    descriptor = stopped._local_worker_descriptor()  # noqa: SLF001
    stopped.media_store().register_worker(
        str(descriptor["worker_id"]),
        descriptor["capabilities"],
        software_version=str(descriptor["software_version"]),
        model_revisions=descriptor["model_revisions"],
        slots=descriptor["slots"],
        mode="all_in_one",
    )
    original_lease = stopped.media_store().claim_work("local-worker")
    assert original_lease is not None

    artifact_dir = tmp_path / "recovered-pipeline"
    artifact_dir.mkdir()
    (artifact_dir / "transcript.txt").write_text(
        "resumed transcript\n",
        encoding="utf-8",
    )
    (artifact_dir / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nresumed transcript\n",
        encoding="utf-8",
    )
    processed_urls: list[str] = []

    class Store:
        @staticmethod
        def job_dir(_job):
            return artifact_dir

    class RecoveredPipeline:
        def __init__(self, *_args, **_kwargs):
            self.store = Store()

        def cleanup_expired_transients(self):
            return []

        def cleanup_transient(self, _job_id):
            return None

        def run(self, recovered_url, *, retain_transient=False):
            assert retain_transient is True
            processed_urls.append(recovered_url)
            return {
                "job_id": "recovered-job",
                "status": "completed",
                "duration_sec": 1.0,
                "artifacts": {
                    "transcript": "transcript.txt",
                    "srt": "transcript.srt",
                },
            }

    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)
    monkeypatch.setattr(web_module, "Pipeline", RecoveredPipeline)
    restarted = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    restarted.ensure_local_worker()
    try:
        detail: dict[str, Any] = {}
        for _ in range(100):
            detail = restarted.media_store().media_detail(str(media["media_id"]))
            if detail["media"]["status"] == "completed":
                break
            time.sleep(0.05)
        assert detail["media"]["status"] == "completed"
        assert processed_urls == [media["normalized_url"]]
        assert detail["stages"][0]["worker_id"] == "local-worker"
    finally:
        restarted.stop_local_worker()
