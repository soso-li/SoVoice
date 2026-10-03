from __future__ import annotations

from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from threading import Thread
import time
from typing import Any, Iterator
from urllib.parse import parse_qs, quote, urlparse
import urllib.request as urllib_request

import pytest
import sovoice.bilibili_creator as bilibili_creator_module
import sovoice.creator as creator_module
import sovoice.hub_application as hub_application_module
import sovoice.media_workflow as media_workflow_module
import sovoice.rss as rss_module
import sovoice.youtube_creator as youtube_creator_module
import sovoice.web as web_module
from test_analysis_workflow import complete_media, complete_summary
from test_rss import RSSHUB_SAMPLE
from test_media_workflow_api import worker_descriptor
from test_web_api import (
    get_json,
    make_base_dir,
    post_json,
    running_server,
)


YOUTUBE_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Reliable Creator</title>
  <entry>
    <id>yt:video:video123</id>
    <title>Reliable systems</title>
    <link href="https://www.youtube.com/watch?v=video123" />
    <published>2026-07-12T08:00:00Z</published>
  </entry>
</feed>
"""


BILIBILI_CREATOR_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Public Fixture Creator</title><ttl>5</ttl>
  <item>
    <title>Reliable systems</title>
    <description>&lt;img src=&quot;https://i0.hdslb.com/bfs/archive/reliable.jpg&quot; referrerpolicy=&quot;no-referrer&quot;&gt;</description>
    <link>https://www.bilibili.com/video/BV1PublicFixtureA</link>
    <guid>rsshub:bilibili:BV1PublicFixtureA</guid>
    <pubDate>Sun, 12 Jul 2026 08:00:00 GMT</pubDate>
  </item>
</channel></rss>
"""

BILIBILI_POISON_FIRST_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Public Fixture Creator</title><ttl>5</ttl>
  <item>
    <title>Poisoned entry</title>
    <link>https://www.bilibili.com/video/BV1poisonFailure</link>
    <guid>rsshub:bilibili:BV1poisonFailure</guid>
    <pubDate>Mon, 13 Jul 2026 09:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Later reliable entry</title>
    <link>https://www.bilibili.com/video/BV1laterReliable</link>
    <guid>rsshub:bilibili:BV1laterReliable</guid>
    <pubDate>Mon, 13 Jul 2026 08:00:00 GMT</pubDate>
  </item>
</channel></rss>
"""


class _ControlledBilibiliHandler(BaseHTTPRequestHandler):
    requests: list[str] = []

    def do_GET(self) -> None:
        original = parse_qs(urlparse(self.path).query).get("url", [""])[0]
        type(self).requests.append(original)
        parsed = urlparse(original)
        if parsed.hostname == "b23.tv":
            self.send_response(200)
            self.send_header(
                "X-Resolved-Url",
                "https://www.bilibili.com/video/av12345",
            )
            self.end_headers()
            return
        if parsed.hostname == "api.bilibili.com":
            query = parse_qs(parsed.query)
            if query.get("aid") == ["12345"]:
                payload = {
                    "code": 0,
                    "data": {
                        "bvid": "BV1PublicFixtureA",
                        "owner": {"mid": 999999999999999999, "name": "Public Fixture Creator"},
                    },
                }
            elif query.get("bvid") == ["BV1PublicFixtureA"]:
                payload = {
                    "code": 0,
                    "data": {
                        "bvid": "BV1PublicFixtureA",
                        "owner": {"mid": 999999999999999999, "name": "Public Fixture Creator"},
                    },
                }
            else:
                self.send_error(400)
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/bilibili/user/video/999999999999999999":
            body = BILIBILI_CREATOR_FEED.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class _RoutedResponse:
    def __init__(self, response, original_url: str) -> None:
        self.response = response
        self.original_url = original_url

    def __enter__(self):
        return self

    def __exit__(self, *_args: object) -> None:
        self.response.close()

    def read(self, size: int = -1) -> bytes:
        return self.response.read(size)

    def geturl(self) -> str:
        return str(self.response.headers.get("X-Resolved-Url") or self.original_url)


@contextmanager
def controlled_bilibili_http() -> Iterator[tuple[str, int, list[str]]]:
    _ControlledBilibiliHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ControlledBilibiliHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield str(host), int(port), _ControlledBilibiliHandler.requests
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def route_urlopen(host: str, port: int):
    def routed(request, **kwargs):
        original_url = str(getattr(request, "full_url", request))
        proxy_url = f"http://{host}:{port}/proxy?url={quote(original_url, safe='')}"
        response = urllib_request.urlopen(
            proxy_url,
            timeout=kwargs.get("timeout", 10),
        )
        return _RoutedResponse(response, original_url)

    return routed


def _install_analysis_templates(base_dir: Path) -> None:
    project_templates = (
        Path(__file__).resolve().parents[1] / "templates" / "archive" / "categories"
    )
    for path in project_templates.glob("*.md"):
        if path.name[:2].isdigit():
            shutil.copy2(path, base_dir / "templates" / path.name)


def _analysis_base_dir(tmp_path: Path) -> Path:
    base_dir = make_base_dir(tmp_path)
    _install_analysis_templates(base_dir)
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


def _wait_for_target_status(
    host: str,
    port: int,
    media_id: str,
    kind: str,
    statuses: set[str],
) -> dict[str, object]:
    payload: dict[str, object] = {}
    for _ in range(100):
        status, payload = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        targets = payload.get("targets")
        if isinstance(targets, list) and any(
            target.get("kind") == kind and target.get("status") in statuses
            for target in targets
        ):
            return payload
        time.sleep(0.05)
    raise AssertionError(
        f"expected {kind} target status in {sorted(statuses)}: {payload}"
    )


def _wait_for_summary_target(host: str, port: int, media_id: str) -> dict[str, object]:
    return _wait_for_target_status(
        host,
        port,
        media_id,
        "summarize",
        {"queued", "processing", "completed"},
    )


def _wait_for_completed_transcript(host: str, port: int, media_id: str) -> dict[str, object]:
    return _wait_for_target_status(
        host,
        port,
        media_id,
        "transcribe",
        {"completed"},
    )


def test_automatic_summary_recovery_only_requests_true_pending_media_once(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = _analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        completed_id = complete_media(
            host,
            port,
            worker_id="completed-auto-worker",
            url="https://youtu.be/completed-auto-summary",
        )
        complete_summary(
            host,
            port,
            completed_id,
            worker_id="completed-auto-worker",
            summary_kind="retelling",
        )
        failed_id = complete_media(
            host,
            port,
            worker_id="failed-auto-worker",
            url="https://youtu.be/failed-auto-summary",
        )
        pending_id = complete_media(
            host,
            port,
            worker_id="pending-auto-worker",
            url="https://youtu.be/pending-auto-summary",
        )

    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    store = state.media_store()
    for media_id in (completed_id, failed_id, pending_id):
        store.enable_automatic_summary(media_id)
        store.ensure_auto_summary_intent(media_id)
    state.hub_application().request_summary(failed_id)
    with store._connect() as connection:  # noqa: SLF001
        connection.execute(
            """
            UPDATE processing_targets SET status = 'failed'
            WHERE media_id = ? AND kind = 'summarize:retelling'
            """,
            (failed_id,),
        )

    requested: list[str] = []

    def request_summary(media_id: str, _templates, **kwargs):
        assert kwargs["reuse_completed"] is True
        assert kwargs["summary_kind"] == "retelling"
        assert kwargs["provider_spec"].provider == "test_api"
        assert "classification_provider_spec" not in kwargs
        requested.append(media_id)
        return {}, {}, False

    monkeypatch.setattr(store, "request_summary", request_summary)

    state.retry_pending_automatic_summaries()

    assert requested == [pending_id]
    with store._connect() as connection:  # noqa: SLF001
        current = connection.execute(
            """
            SELECT version_id, stage_id, version_number, created_at
            FROM media_transcript_versions
            WHERE media_id = ? AND is_current = 1
            """,
            (completed_id,),
        ).fetchone()
        assert current is not None
        connection.execute(
            "UPDATE media_transcript_versions SET is_current = 0 WHERE media_id = ?",
            (completed_id,),
        )
        connection.execute(
            """
            INSERT INTO media_transcript_versions (
                version_id, media_id, stage_id, version_number,
                subtitle_source, is_current, created_at
            ) VALUES (?, ?, ?, ?, 'local_asr', 1, ?)
            """,
            (
                "new-current-transcript",
                completed_id,
                current["stage_id"],
                int(current["version_number"]) + 1,
                current["created_at"],
            ),
        )

    assert completed_id not in store.pending_automatic_summary_media_ids()


def test_automatic_summary_recovery_is_bounded_to_one_batch(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = _analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        media_ids = [
            complete_media(
                host,
                port,
                worker_id=f"bounded-auto-worker-{index}",
                url=f"https://youtu.be/bounded-auto-summary-{index}",
            )
            for index in range(3)
        ]

    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    store = state.media_store()
    for media_id in media_ids:
        store.enable_automatic_summary(media_id)
        store.ensure_auto_summary_intent(media_id)

    requested: list[str] = []

    def request_summary(media_id: str, _templates, **_kwargs):
        requested.append(media_id)
        return {}, {}, False

    monkeypatch.setattr(
        media_workflow_module,
        "AUTOMATIC_SUMMARY_RECOVERY_BATCH_SIZE",
        2,
    )
    monkeypatch.setattr(
        store,
        "request_summary",
        request_summary,
    )

    state.retry_pending_automatic_summaries()

    assert requested == media_ids[:2]


def test_due_refresh_recovers_once_per_cycle_and_manual_refresh_once(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    state = web_module._ServerConfig(  # noqa: SLF001
        base_dir=base_dir,
        profile="default",
        workspace_override=str(tmp_path / "workspace"),
    )
    subscriptions = [
        rss_module.new_subscription(
            feed_url=f"https://feeds.test/{index}.xml",
            title=f"Feed {index}",
            cutoff_at="2026-07-01T00:00:00+00:00",
            ttl_minutes=None,
        )
        for index in range(2)
    ]
    for subscription in subscriptions:
        state.media_store().upsert_subscription(subscription)

    recoveries = 0
    refreshed: list[str] = []

    def recover() -> None:
        nonlocal recoveries
        recoveries += 1

    def refresh(
        subscription: dict[str, object],
        *,
        feed=None,
        automatic_feed_probe: bool = False,
    ) -> dict[str, object]:
        assert automatic_feed_probe is False
        refreshed.append(str(subscription["id"]))
        return {}

    monkeypatch.setattr(state, "retry_pending_automatic_summaries", recover)
    monkeypatch.setattr(state, "_refresh_rss_subscription_locked", refresh)

    state.refresh_due_rss_subscriptions()

    assert recoveries == 1
    assert refreshed == [subscription["id"] for subscription in subscriptions]

    state.refresh_rss_subscription(str(subscriptions[0]["id"]))

    assert recoveries == 2
    assert refreshed[-1] == subscriptions[0]["id"]


def _fake_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "source_url": "http://192.0.2.2:1200/bilibili/user/video/999999999999999999",
        "start_mode": "date",
        "start_date": "2026-06-23",
    }
    payload.update(overrides)
    return payload


def _register_bilibili_summary_worker(
    host: str,
    port: int,
    worker_id: str,
) -> None:
    status, _ = post_json(
        host,
        port,
        "/api/workers/register",
        worker_descriptor(worker_id, capabilities=["transcribe", "analysis"]),
    )
    assert status == 200


def _claim_bilibili_lease(
    host: str,
    port: int,
    worker_id: str,
    expected_kind: str,
) -> dict[str, Any]:
    status, claimed = post_json(
        host,
        port,
        f"/api/workers/{worker_id}/leases/claim",
        {},
    )
    assert status == 200
    lease = claimed["lease"]
    assert lease["kind"] == expected_kind
    return lease


def _enable_automatic_retelling(host: str, port: int) -> None:
    status, _ = post_json(
        host,
        port,
        "/api/settings",
        {
            "analysis": {
                "automation": {
                    "retelling_enabled": True,
                },
                "classification": {
                    "platform": "local_api",
                            "provider": "test_api",
                            "model": "test-analysis-model",
                },
                "summary": {
                    "platform": "local_api",
                            "provider": "test_api",
                            "model": "test-analysis-model",
                },
                "providers": {
                    "test_api": {
                        "kind": "openai_compatible",
                        "endpoint": "http://127.0.0.1:11434/v1/chat/completions",
                        "models": ["test-analysis-model"],
                        "text_egress": False,
                    }
                },
            }
        },
    )
    assert status == 200


def _complete_bilibili_transcript(
    host: str,
    port: int,
    worker_id: str,
    lease: dict[str, Any],
    transcript: str,
) -> dict[str, Any]:
    status, completed = post_json(
        host,
        port,
        f"/api/workers/{worker_id}/leases/{lease['lease_id']}/complete",
        {
            "main_transcript": transcript,
            "srt": f"1\n00:00:00,000 --> 00:00:02,000\n{transcript}\n",
            "media_duration_seconds": 2.0,
        },
    )
    assert status == 200
    return completed


def test_new_subscription_media_stays_manual_when_llm_automation_is_disabled(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: BILIBILI_CREATOR_FEED.encode("utf-8"),
    )
    base_dir = _analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                "source_url": "https://space.bilibili.com/999999999999999999",
                "start_mode": "date",
                "start_date": "2026-07-01",
            },
        )
        assert status == 202
        media_id = str(created["result"]["media_ids"][0])
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["media"]["target_statuses"] == {
            "transcribe": "queued",
            "classify": "not_requested",
            "summarize": "not_requested",
        }

        status, classified = post_json(
            host,
            port,
            f"/api/media/{media_id}/classify",
            {},
        )
        assert status == 202
        assert classified["target"]["status"] == "waiting_transcript"
        status, summarized = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {},
        )
        assert status == 202
        assert summarized["target"]["status"] == "waiting_transcript"


def _complete_bilibili_retelling(
    host: str,
    port: int,
    worker_id: str,
    summary_text: str,
) -> dict[str, Any]:
    generation = _claim_bilibili_lease(host, port, worker_id, "analysis_generate")
    status, completed = post_json(
        host,
        port,
        f"/api/workers/{worker_id}/leases/{generation['lease_id']}/complete",
        {
            "analysis_result": {"markdown": summary_text},
            "execution_ms": 1,
        },
    )
    assert status == 200
    return completed


def test_bilibili_creator_subscription_only_requests_retelling_summary(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: BILIBILI_CREATOR_FEED.encode("utf-8"),
    )
    base_dir = _analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    request = {
        "source_url": "https://space.bilibili.com/999999999999999999",
        "start_mode": "date",
        "start_date": "2026-07-01",
    }
    worker_id = "bilibili-summary-worker"

    with running_server(base_dir, workspace) as (host, port):
        status, _ = post_json(
            host,
            port,
            "/api/settings",
            {
                "analysis": {
                    "automation": {
                        "retelling_enabled": True,
                    },
                    "classification": {
                        "platform": "local_api",
                            "provider": "test_api",
                            "model": "test-analysis-model",
                    },
                    "summary": {
                        "platform": "local_api",
                            "provider": "test_api",
                            "model": "test-analysis-model",
                    },
                }
            },
        )
        assert status == 200
        status, created = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        subscription = created["subscription"]
        assert subscription["platform"] == "bilibili"
        assert subscription["creator_id"] == "999999999999999999"
        assert subscription["creator_name"] == "Public Fixture Creator"
        assert subscription["feed_kind"] == "rsshub_bilibili_user_video"
        assert subscription["feed_url"] == (
            "http://127.0.0.1:1200/bilibili/user/video/999999999999999999"
        )
        assert subscription["feed_health"] == "healthy"

        status, media_payload = get_json(host, port, "/api/media")
        assert status == 200
        assert len(media_payload["media"]) == 1
        media = media_payload["media"][0]
        media_id = str(media["media_id"])
        assert created["result"]["media_ids"] == [media_id]
        assert media["platform"] == "bilibili"
        assert media["content_id"] == "BV1PublicFixtureA"
        assert media["thumbnail_url"] == (
            "https://i0.hdslb.com/bfs/archive/reliable.jpg"
        )
        assert media["target_statuses"] == {
            "transcribe": "queued",
            "classify": "not_requested",
            "summarize": "waiting_transcript",
        }
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert any(
            discovery["kind"] == "subscription"
            and discovery["id"] == subscription["id"]
            for discovery in detail["media"]["discoveries"]
        )

        _register_bilibili_summary_worker(host, port, worker_id)
        transcribe = _claim_bilibili_lease(
            host, port, worker_id, "transcribe"
        )
        assert transcribe["input"]["url"] == (
            "https://www.bilibili.com/video/BV1PublicFixtureA/"
        )
        completed = _complete_bilibili_transcript(
            host,
            port,
            worker_id,
            transcribe,
            "媒体介绍了一个可靠系统。",
        )
        assert completed["media"]["target_statuses"] == {
            "transcribe": "completed",
            "classify": "not_requested",
            "summarize": "queued",
        }

        completed = _complete_bilibili_retelling(
            host,
            port,
            worker_id,
            "媒体介绍了一个可靠系统。",
        )
        assert completed["analysis_runs"][0]["status"] == "completed"
        assert completed["analysis_runs"][0]["summary_kind"] == "retelling"
        assert completed["classifications"] == []


def test_bilibili_refresh_backfills_thumbnail_for_seen_media(
    tmp_path: Path,
    monkeypatch,
) -> None:
    feed = {
        "value": BILIBILI_CREATOR_FEED.replace(
            '    <description>&lt;img src=&quot;https://i0.hdslb.com/bfs/archive/reliable.jpg&quot; referrerpolicy=&quot;no-referrer&quot;&gt;</description>\n',
            "",
        )
    }
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: feed["value"].encode("utf-8"),
    )

    with running_server(make_base_dir(tmp_path), tmp_path / "workspace") as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                "source_url": "https://space.bilibili.com/999999999999999999",
                "start_mode": "date",
                "start_date": "2026-07-01",
            },
        )
        assert status == 202
        media_id = str(created["result"]["media_ids"][0])
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["media"].get("thumbnail_url") is None

        feed["value"] = BILIBILI_CREATOR_FEED
        status, _ = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{created['subscription']['id']}/refresh",
            {},
        )
        assert status == 200
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert detail["media"]["thumbnail_url"] == (
            "https://i0.hdslb.com/bfs/archive/reliable.jpg"
        )


@pytest.mark.parametrize("retryable", [False, True], ids=["permanent", "retryable"])
def test_bilibili_automatic_summary_recovers_only_retryable_failures(
    tmp_path: Path,
    monkeypatch,
    retryable: bool,
) -> None:
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: BILIBILI_CREATOR_FEED.encode("utf-8"),
    )
    base_dir = _analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    worker_id = f"bilibili-{'retryable' if retryable else 'permanent'}-worker"

    with running_server(base_dir, workspace) as (host, port):
        _enable_automatic_retelling(host, port)
        status, created = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                "source_url": "https://space.bilibili.com/999999999999999999",
                "start_mode": "date",
                "start_date": "2026-07-01",
            },
        )
        assert status == 202
        subscription_id = str(created["subscription"]["id"])
        media_id = str(created["result"]["media_ids"][0])
        _register_bilibili_summary_worker(host, port, worker_id)
        transcribe = _claim_bilibili_lease(host, port, worker_id, "transcribe")
        _complete_bilibili_transcript(
            host,
            port,
            worker_id,
            transcribe,
            "媒体介绍了一个可靠系统。",
        )
        generation = _claim_bilibili_lease(
            host, port, worker_id, "analysis_generate"
        )
        status, failed = post_json(
            host,
            port,
            f"/api/workers/{worker_id}/leases/{generation['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "automatic summary failed",
                "retryable": retryable,
            },
        )
        assert status == 200
        assert failed["media"]["target_statuses"]["classify"] == "not_requested"
        assert failed["media"]["target_statuses"]["summarize"] == "failed"
        assert len(failed["analysis_runs"]) == 1

        status, _ = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription_id}/refresh",
            {},
        )
        assert status == 200
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        summarize = next(
            target for target in detail["targets"] if target["kind"] == "summarize"
        )
        assert summarize["status"] == ("queued" if retryable else "failed")
        assert len(detail["analysis_runs"]) == (2 if retryable else 1)

        if not retryable:
            status, manual = post_json(
                host,
                port,
                f"/api/media/{media_id}/summarize",
                {},
            )
            assert status == 202
            assert manual["reused"] is False
            assert manual["target"]["kind"] == "summarize"
            assert manual["target"]["status"] == "queued"
            status, retried_detail = get_json(host, port, f"/api/media/{media_id}")
            assert status == 200
            assert len(retried_detail["analysis_runs"]) == 2


def test_bilibili_refresh_dedupes_without_regenerating_a_stale_summary(
    tmp_path: Path,
    monkeypatch,
) -> None:
    current_feed = {"xml": BILIBILI_CREATOR_FEED}
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: current_feed["xml"].encode("utf-8"),
    )
    base_dir = _analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    request = {
        "source_url": "https://space.bilibili.com/999999999999999999",
        "start_mode": "date",
        "start_date": "2026-07-01",
    }
    worker_id = "bilibili-reanalysis-worker"

    with running_server(base_dir, workspace) as (host, port):
        _enable_automatic_retelling(host, port)
        status, created = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        subscription = created["subscription"]
        media_id = str(created["result"]["media_ids"][0])

        _register_bilibili_summary_worker(host, port, worker_id)
        transcribe = _claim_bilibili_lease(
            host, port, worker_id, "transcribe"
        )
        _complete_bilibili_transcript(
            host,
            port,
            worker_id,
            transcribe,
            "媒体介绍了一个可靠系统。",
        )
        completed = _complete_bilibili_retelling(
            host,
            port,
            worker_id,
            "媒体介绍了一个可靠系统。",
        )
        assert completed["analysis_runs"][0]["status"] == "completed"

        status, reanalysis = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {},
        )
        assert status == 202
        assert reanalysis["reused"] is False
        failed_generation = _claim_bilibili_lease(
            host, port, worker_id, "analysis_generate"
        )
        status, failed = post_json(
            host,
            port,
            f"/api/workers/{worker_id}/leases/{failed_generation['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "explicit reanalysis failed",
                "retryable": True,
            },
        )
        assert status == 200
        assert failed["media"]["target_statuses"]["summarize"] == "failed"
        assert len(failed["analysis_runs"]) == 2
        assert len(failed["summaries"]) == 1

        current_feed["xml"] = BILIBILI_CREATOR_FEED.replace(
            "rsshub:bilibili:BV1PublicFixtureA",
            "alternate-guid-for-BV1PublicFixtureA",
        )
        status, duplicate = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert duplicate["result"]["accepted_count"] == 1
        assert duplicate["result"]["reused_count"] == 1
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert len(detail["analysis_runs"]) == 2
        assert len(detail["summaries"]) == 1

        status, retried = post_json(
            host,
            port,
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
        )
        assert status == 202
        assert retried["reused"] is False
        retranscribe = _claim_bilibili_lease(
            host, port, worker_id, "transcribe"
        )
        retranscribed = _complete_bilibili_transcript(
            host,
            port,
            worker_id,
            retranscribe,
            "媒体补充了新的可靠系统结论。",
        )
        assert retranscribed["media"]["target_statuses"]["classify"] == (
            "not_requested"
        )
        assert retranscribed["media"]["target_statuses"]["summarize"] == "failed"
        assert retranscribed["media"]["summary_needs_refresh"] is True
        assert len(retranscribed["analysis_runs"]) == 2

    with running_server(base_dir, workspace) as (host, port):
        status, refreshed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert refreshed["result"]["accepted_count"] == 0
        status, media_payload = get_json(host, port, "/api/media")
        assert status == 200
        assert len(media_payload["media"]) == 1
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert [target["kind"] for target in detail["targets"]] == [
            "transcribe",
            "summarize",
        ]
        assert detail["media"]["summary_needs_refresh"] is True
        assert len(detail["analysis_runs"]) == 2
        assert len(detail["summaries"]) == 1


def test_bilibili_feed_replacement_preserves_identity_and_restart_state(
    tmp_path: Path,
    monkeypatch,
) -> None:
    requested_feeds: list[str] = []
    automatic_feed_url = (
        "http://127.0.0.1:1200/bilibili/user/video/999999999999999999"
    )
    automatic_feed_failed = False

    def fetch_feed(url: str) -> bytes:
        requested_feeds.append(url)
        if automatic_feed_failed and url == automatic_feed_url:
            raise OSError("automatic Feed unavailable")
        return BILIBILI_CREATOR_FEED.encode("utf-8")

    monkeypatch.setattr(rss_module, "fetch_feed_xml", fetch_feed)
    base_dir = _analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    request = {
        "source_url": "https://space.bilibili.com/999999999999999999",
        "start_mode": "date",
        "start_date": "2026-07-01",
    }
    replacement_feed_url = (
        "http://rsshub-new.test/bilibili/user/video/999999999999999999"
    )

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        subscription = created["subscription"]
        media_id = str(created["result"]["media_ids"][0])
        seen_before_replacement = subscription["seen_ids"]

        automatic_feed_failed = True
        status, failed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert failed["subscription"]["feed_health"] == "error"
        assert failed["subscription"]["automatic_feed_resolution_failed"] is True

        status, replaced = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {**request, "feed_url": replacement_feed_url},
        )
        assert status == 202
        assert replaced["subscription_reused"] is True
        assert replaced["subscription"]["id"] == subscription["id"]
        assert replaced["subscription"]["feed_url"] == replacement_feed_url
        assert replaced["subscription"]["seen_ids"] == seen_before_replacement
        assert requested_feeds[-1] == replacement_feed_url

        status, repeated = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            request,
        )
        assert status == 202
        assert repeated["subscription_reused"] is True
        assert repeated["subscription"]["feed_url"] == replacement_feed_url
        assert requested_feeds[-1] == replacement_feed_url

    with running_server(base_dir, workspace) as (host, port):
        status, listed = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        assert listed["subscriptions"][0]["id"] == subscription["id"]
        assert listed["subscriptions"][0]["feed_url"] == replacement_feed_url
        status, refreshed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert refreshed["result"]["accepted_count"] == 0
        status, media_payload = get_json(host, port, "/api/media")
        assert status == 200
        assert [item["media_id"] for item in media_payload["media"]] == [media_id]


def test_initial_bilibili_subscription_rejects_feed_override(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                "source_url": "https://space.bilibili.com/999999999999999999",
                "feed_url": "http://rsshub-new.test/bilibili/user/video/999999999999999999",
                "start_mode": "now",
            },
        )
        assert status == 400
        assert payload["error"] == "bad_request"
        assert "existing subscription" in str(payload["detail"])
        status, listed = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        assert listed["subscriptions"] == []


def test_healthy_bilibili_subscription_replaces_feed_without_changing_identity_history_or_media(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: BILIBILI_CREATOR_FEED.encode("utf-8"),
    )
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    request = {
        "source_url": "https://space.bilibili.com/999999999999999999",
        "start_mode": "date",
        "start_date": "2026-07-01",
    }

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        subscription = created["subscription"]
        media_id = str(created["result"]["media_ids"][0])
        assert subscription["feed_health"] == "healthy"
        identity_and_history = {
            "id": subscription["id"],
            "seen_ids": subscription["seen_ids"],
        }
        status, media_before = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200

        replacement_feed_url = (
            "http://rsshub-new.test/bilibili/user/video/999999999999999999"
        )
        status, replaced = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                **request,
                "feed_url": replacement_feed_url,
            },
        )
        assert status == 202
        assert replaced["subscription_reused"] is True
        assert replaced["subscription"]["feed_url"] == replacement_feed_url
        assert {
            "id": replaced["subscription"]["id"],
            "seen_ids": replaced["subscription"]["seen_ids"],
        } == identity_and_history

        status, listed = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        assert listed["subscriptions"][0]["feed_url"] == replacement_feed_url
        status, media_after = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert (
            media_after["media"]["discoveries"]
            == media_before["media"]["discoveries"]
        )


def test_bilibili_creator_journey_uses_real_adapters_with_controlled_http(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with controlled_bilibili_http() as (adapter_host, adapter_port, requests):
        transport = route_urlopen(adapter_host, adapter_port)
        monkeypatch.setattr(bilibili_creator_module, "urlopen", transport)
        monkeypatch.setattr(rss_module, "urlopen", transport)
        base_dir = make_base_dir(tmp_path)
        (base_dir / "config.toml").write_text(
            "[subscriptions]\n"
            f'rsshub_base_url = "http://{adapter_host}:{adapter_port}"\n',
            encoding="utf-8",
        )
        workspace = tmp_path / "workspace"

        with running_server(base_dir, workspace) as (host, port):
            status, created = post_json(
                host,
                port,
                "/api/rss/subscriptions",
                {
                    "source_url": "https://b23.tv/reliable",
                    "start_mode": "date",
                    "start_date": "2026-07-01",
                },
            )
            assert status == 202
            subscription = created["subscription"]
            assert subscription["creator_id"] == "999999999999999999"
            assert subscription["creator_name"] == "Public Fixture Creator"
            assert subscription["feed_url"] == (
                f"http://{adapter_host}:{adapter_port}"
                "/bilibili/user/video/999999999999999999"
            )
            status, media_payload = get_json(host, port, "/api/media")
            assert status == 200
            assert len(media_payload["media"]) == 1
            assert media_payload["media"][0]["content_id"] == "BV1PublicFixtureA"
            assert media_payload["media"][0]["target_statuses"]["transcribe"] == (
                "queued"
            )

    assert requests == [
        "https://b23.tv/reliable",
        "https://api.bilibili.com/x/web-interface/view?aid=12345",
        (
            f"http://{adapter_host}:{adapter_port}"
            "/bilibili/user/video/999999999999999999"
        ),
    ]


def test_bilibili_poisoned_entry_does_not_starve_later_media_across_restart(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: BILIBILI_POISON_FIRST_FEED.encode("utf-8"),
    )
    resolve_remote_media_url = media_workflow_module.resolve_remote_media_url

    def fail_poisoned_entry(url: str) -> str:
        if "BV1poisonFailure" in url:
            raise OSError("forced poisoned entry failure")
        return resolve_remote_media_url(url)

    monkeypatch.setattr(
        media_workflow_module,
        "resolve_remote_media_url",
        fail_poisoned_entry,
    )
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    request = {
        "source_url": "https://space.bilibili.com/999999999999999999",
        "start_mode": "date",
        "start_date": "2026-07-01",
    }

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        subscription = created["subscription"]
        media_id = str(created["result"]["media_ids"][0])
        assert created["result"]["accepted_count"] == 1
        assert created["result"]["skipped_items"][0] == {
            "id": "rsshub:bilibili:BV1poisonFailure",
            "title": "Poisoned entry",
            "link": "https://www.bilibili.com/video/BV1poisonFailure",
            "published_at": "2026-07-13T09:00:00+00:00",
            "reason": "ingestion_failed",
            "error": "forced poisoned entry failure",
        }
        assert subscription["seen_ids"] == ["rsshub:bilibili:BV1laterReliable"]
        assert subscription["feed_health"] == "healthy"
        assert subscription["automatic_feed_resolution_failed"] is False
        assert "forced poisoned entry failure" in subscription["last_error"]

        status, replaced = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {**request, "feed_url": "http://rsshub-new.test/bilibili/user/video/999999999999999999"},
        )
        assert status == 202
        assert replaced["subscription_reused"] is True
        assert replaced["subscription"]["id"] == subscription["id"]
        assert replaced["subscription"]["seen_ids"] == subscription["seen_ids"]

        status, repeated = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert repeated["result"]["accepted_count"] == 0
        assert [
            item["reason"] for item in repeated["result"]["skipped_items"]
        ] == ["ingestion_failed", "duplicate_seen"]
        status, media_payload = get_json(host, port, "/api/media")
        assert status == 200
        assert [item["media_id"] for item in media_payload["media"]] == [media_id]

    with running_server(base_dir, workspace) as (host, port):
        status, restarted = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert restarted["result"]["accepted_count"] == 0
        assert [
            item["reason"] for item in restarted["result"]["skipped_items"]
        ] == ["ingestion_failed", "duplicate_seen"]
        status, media_payload = get_json(host, port, "/api/media")
        assert status == 200
        assert [item["media_id"] for item in media_payload["media"]] == [media_id]


def test_browser_creator_subscription_journey_drives_real_hub(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        rss_module,
        "utcnow",
        lambda: rss_module.parse_datetime("2026-07-13T07:00:00+00:00"),
    )
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: BILIBILI_CREATOR_FEED.encode("utf-8"),
    )
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    source_url = "https://space.bilibili.com/999999999999999999"
    replacement_feed_url = (
        "http://rsshub-new.test/bilibili/user/video/999999999999999999"
    )

    with running_server(base_dir, workspace) as (host, port):
        browser_result = subprocess.run(
            [
                "node",
                "tests/media_inbox_browser.mjs",
                json.dumps(
                    {
                        "scenario": "creator-subscription",
                        "baseUrl": f"http://{host}:{port}",
                        "creatorSourceUrl": source_url,
                        "replacementFeedUrl": replacement_feed_url,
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

        status, listed = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        assert len(listed["subscriptions"]) == 1
        subscription = listed["subscriptions"][0]
        assert subscription["creator_id"] == "999999999999999999"
        assert subscription["feed_url"] == replacement_feed_url
        assert subscription["feed_health"] == "healthy"
        assert subscription["feed_overridden"] is True


def test_bilibili_automatic_retelling_survives_restart_and_seen_refresh(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: BILIBILI_CREATOR_FEED.encode("utf-8"),
    )
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    request = {
        "source_url": "https://space.bilibili.com/999999999999999999",
        "start_mode": "date",
        "start_date": "2026-07-01",
    }

    with running_server(base_dir, workspace) as (host, port):
        _enable_automatic_retelling(host, port)
        status, created = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        subscription = created["subscription"]
        status, media_payload = get_json(host, port, "/api/media")
        assert status == 200
        media_id = str(media_payload["media"][0]["media_id"])
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("bilibili-transcribe-worker"),
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/bilibili-transcribe-worker/leases/claim",
            {},
        )
        assert status == 200
        lease = claimed["lease"]
        assert lease["kind"] == "transcribe"
        status, _ = post_json(
            host,
            port,
            (
                "/api/workers/bilibili-transcribe-worker/leases/"
                f"{lease['lease_id']}/complete"
            ),
            {
                "main_transcript": "媒体介绍了一个可靠系统。",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:02,000\n"
                    "媒体介绍了一个可靠系统。\n"
                ),
                "media_duration_seconds": 2.0,
            },
        )
        assert status == 200
        detail = _wait_for_completed_transcript(host, port, media_id)
        summary_target = next(
            target for target in detail["targets"] if target["kind"] == "summarize"
        )
        assert summary_target["status"] == "queued"
        assert detail["classifications"] == []
        assert len(detail["analysis_runs"]) == 1
        assert detail["analysis_runs"][0]["summary_kind"] == "retelling"

    with running_server(base_dir, workspace) as (host, port):
        status, refreshed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert refreshed["result"]["accepted_count"] == 0
        detail = _wait_for_target_status(
            host,
            port,
            media_id,
            "summarize",
            {"queued", "processing", "completed"},
        )
        assert len(detail["analysis_runs"]) == 1
        assert detail["analysis_runs"][0]["run_kind"] == "summary"
        assert detail["classifications"] == []


def test_bilibili_feed_failure_retains_subscription_and_manual_refresh_recovers(
    tmp_path: Path,
    monkeypatch,
) -> None:
    feed_state = {"healthy": False}

    def fetch_feed(_url: str) -> bytes:
        if not feed_state["healthy"]:
            raise OSError("temporarily unavailable")
        return BILIBILI_CREATOR_FEED.encode("utf-8")

    monkeypatch.setattr(rss_module, "fetch_feed_xml", fetch_feed)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                "source_url": "https://space.bilibili.com/999999999999999999",
                "start_mode": "now",
            },
        )
        assert status == 202
        subscription = created["subscription"]
        assert subscription["feed_health"] == "error"
        assert "temporarily unavailable" in subscription["last_error"]
        assert subscription["backlog_count"] == 0
        assert subscription["consecutive_failure_count"] == 1
        first_retry_at = subscription["next_retry_at"]
        assert first_retry_at > subscription["last_checked_at"]

    with running_server(base_dir, workspace) as (host, port):
        status, listed = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        persisted = listed["subscriptions"][0]
        assert persisted["id"] == subscription["id"]
        assert persisted["feed_health"] == "error"
        assert persisted["consecutive_failure_count"] == 1
        assert persisted["next_retry_at"] == first_retry_at

        status, failed_again = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        failed_subscription = failed_again["subscription"]
        assert failed_subscription["consecutive_failure_count"] == 2
        assert failed_subscription["next_retry_at"] > first_retry_at

        feed_state["healthy"] = True
        status, recovered = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        recovered_subscription = recovered["subscription"]
        assert recovered_subscription["feed_health"] == "healthy"
        assert recovered_subscription["last_error"] is None
        assert recovered_subscription["consecutive_failure_count"] == 0
        assert recovered_subscription["next_retry_at"] is None


def _creator_feed(platform: str, item_count: int) -> bytes:
    if platform == "youtube":
        entries = "".join(
            (
                f"<entry><id>yt:video:pause{i}</id><title>Pause {i}</title>"
                f'<link href="https://www.youtube.com/watch?v=pause{i}" />'
                f"<published>2026-07-{10 + i:02d}T08:00:00Z</published></entry>"
            )
            for i in range(1, item_count + 1)
        )
        return (
            '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
            f"<title>Pause Creator</title>{entries}</feed>"
        ).encode()
    entries = "".join(
        (
            f"<item><title>Pause {i}</title>"
            f"<link>https://www.bilibili.com/video/BV1pause{i:03d}</link>"
            f"<guid>pause:{i}</guid>"
            f"<pubDate>{10 + i} Jul 2026 08:00:00 GMT</pubDate></item>"
        )
        for i in range(1, item_count + 1)
    )
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        f"<title>Pause Creator</title>{entries}</channel></rss>"
    ).encode()


@pytest.mark.parametrize("platform", ["youtube", "bilibili"])
def test_creator_subscription_pause_discovers_without_processing_and_resume_is_bounded(
    platform: str,
    tmp_path: Path,
    monkeypatch,
) -> None:
    feed = {"count": 1}
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: _creator_feed(platform, feed["count"]),
    )
    if platform == "youtube":
        source_url = "https://www.youtube.com/channel/UCpausecreator0000000000"
        creator = creator_module.CreatorIdentity(
            platform="youtube",
            creator_id="UCpausecreator0000000000",
            creator_name="Pause Creator",
            creator_url=source_url,
            source_url=source_url,
            feed_url="https://feeds.test/youtube-pause.xml",
            feed_kind="youtube_atom",
            parser_version="test",
        )
        monkeypatch.setattr(
            youtube_creator_module,
            "resolve_youtube_creator",
            lambda _url: creator,
        )
    else:
        source_url = "https://space.bilibili.com/999999999999999999"
        creator = creator_module.CreatorIdentity(
            platform="bilibili",
            creator_id="999999999999999999",
            creator_name="Pause Creator",
            creator_url=source_url,
            source_url=source_url,
            feed_url="http://feeds.test/bilibili-pause.xml",
            feed_kind="rsshub_bilibili_user_video",
            parser_version="test",
        )
        monkeypatch.setattr(
            bilibili_creator_module,
            "resolve_bilibili_creator",
            lambda _url, **_kwargs: creator,
        )

    base_dir = make_base_dir(tmp_path)
    (base_dir / "config.toml").write_text(
        "[subscriptions]\nmax_queued_items_per_subscription = 3\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                "source_url": source_url,
                "start_mode": "date",
                "start_date": "2026-07-01",
            },
        )
        assert status == 202
        subscription_id = str(created["subscription"]["id"])
        already_started_id = str(created["result"]["media_ids"][0])

        status, paused = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription_id}/pause",
            {},
        )
        assert status == 200
        assert paused["subscription"]["status"] == "paused"

        feed["count"] = 4
        status, refreshed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription_id}/refresh",
            {},
        )
        assert status == 200
        assert refreshed["result"]["accepted_count"] == 3
        paused_ids = list(refreshed["result"]["media_ids"])
        for media_id in paused_ids:
            status, detail = get_json(host, port, f"/api/media/{media_id}")
            assert status == 200
            assert detail["targets"] == []

        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("pause-worker"),
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/pause-worker/leases/claim",
            {},
        )
        assert status == 200
        assert claimed["lease"]["media_id"] == already_started_id

        status, resumed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription_id}/resume",
            {},
        )
        assert status == 200
        assert resumed["subscription"]["status"] == "active"
        assert resumed["activated_count"] == 2
        assert resumed["activated_media_ids"] == paused_ids[:2]
        for media_id in paused_ids[:2]:
            status, detail = get_json(host, port, f"/api/media/{media_id}")
            assert status == 200
            assert detail["targets"][0]["status"] == "queued"
        status, detail = get_json(host, port, f"/api/media/{paused_ids[2]}")
        assert status == 200
        assert detail["targets"] == []

    (base_dir / "config.toml").write_text(
        "[subscriptions]\nmax_queued_items_per_subscription = 4\n",
        encoding="utf-8",
    )
    feed["count"] = 5
    with running_server(base_dir, workspace) as (host, port):
        status, refreshed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription_id}/refresh",
            {},
        )
        assert status == 200
        assert refreshed["result"]["accepted_count"] == 1
        newer_media_id = str(refreshed["result"]["media_ids"][0])
        status, older_detail = get_json(host, port, f"/api/media/{paused_ids[2]}")
        assert status == 200
        assert older_detail["targets"][0]["status"] == "queued"
        status, newer_detail = get_json(host, port, f"/api/media/{newer_media_id}")
        assert status == 200
        assert newer_detail["targets"] == []


@pytest.mark.parametrize("platform", ["youtube", "bilibili"])
def test_advanced_creator_feed_override_requires_failed_automatic_resolution(
    platform: str,
    tmp_path: Path,
    monkeypatch,
) -> None:
    feed_healthy = {"value": True}

    def fetch_feed(_url: str) -> bytes:
        if not feed_healthy["value"]:
            raise OSError("automatic Feed unavailable")
        return _creator_feed(platform, 1)

    monkeypatch.setattr(rss_module, "fetch_feed_xml", fetch_feed)
    if platform == "youtube":
        source_url = "https://www.youtube.com/channel/UCoverridecreator00000000"
        creator = creator_module.CreatorIdentity(
            platform="youtube",
            creator_id="UCoverridecreator00000000",
            creator_name="Override Creator",
            creator_url=source_url,
            source_url=source_url,
            feed_url="https://feeds.test/youtube-auto.xml",
            feed_kind="youtube_atom",
            parser_version="test",
        )
        monkeypatch.setattr(
            youtube_creator_module,
            "resolve_youtube_creator",
            lambda _url: creator,
        )
    else:
        source_url = "https://space.bilibili.com/999999999999999999"
        creator = creator_module.CreatorIdentity(
            platform="bilibili",
            creator_id="999999999999999999",
            creator_name="Override Creator",
            creator_url=source_url,
            source_url=source_url,
            feed_url="http://feeds.test/bilibili-auto.xml",
            feed_kind="rsshub_bilibili_user_video",
            parser_version="test",
        )
        monkeypatch.setattr(
            bilibili_creator_module,
            "resolve_bilibili_creator",
            lambda _url, **_kwargs: creator,
        )
    replacement = f"http://feeds.test/{platform}-advanced.xml"
    request = {
        "source_url": source_url,
        "start_mode": "date",
        "start_date": "2026-07-01",
    }
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        original = created["subscription"]

        status, rejected = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                **request,
                "feed_url": replacement,
                "advanced_feed_override": True,
            },
        )
        assert status == 400
        assert "automatic Feed resolution has failed" in rejected["detail"]

        feed_healthy["value"] = False
        status, failed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{original['id']}/refresh",
            {},
        )
        assert status == 200
        failed_subscription = failed["subscription"]
        assert failed_subscription["id"] == original["id"]
        assert failed_subscription["automatic_feed_resolution_failed"] is True
        assert failed_subscription["feed_health"] == "error"
        assert "automatic Feed unavailable" in failed_subscription["last_error"]
        assert failed_subscription["last_checked_at"]
        assert failed_subscription["next_retry_at"] > failed_subscription["last_checked_at"]

        feed_healthy["value"] = True
        status, replaced = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                **request,
                "feed_url": replacement,
                "advanced_feed_override": True,
            },
        )
        assert status == 202
        assert replaced["subscription"]["id"] == original["id"]
        assert replaced["subscription"]["feed_url"] == replacement
        assert replaced["subscription"]["seen_ids"] == original["seen_ids"]


def _wait_for_media_count(host: str, port: int, count: int) -> dict[str, object]:
    payload: dict[str, object] = {}
    for _ in range(30):
        status, payload = get_json(host, port, "/api/media")
        assert status == 200
        media = payload.get("media")
        if isinstance(media, list) and len(media) == count:
            return payload
        time.sleep(0.05)
    raise AssertionError(f"expected {count} media entries: {payload}")


def test_youtube_creator_subscription_is_stable_and_auto_summarizes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    current_feed = {"xml": YOUTUBE_FEED}
    creator_page = b"""<html><body><script>
      {"videoDetails":{"videoId":"video123","channelId":"UCabcdefghijklmnopqrstuv",
      "author":"Reliable Creator"}}
      </script></body></html>"""
    monkeypatch.setattr(
        youtube_creator_module,
        "fetch_youtube_creator_page",
        lambda _url: creator_page,
        raising=False,
    )
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda url: (
            current_feed["xml"].encode("utf-8")
            if "youtube.com/feeds/videos.xml" in url
            else (_ for _ in ()).throw(AssertionError(f"unexpected feed URL: {url}"))
        ),
    )
    base_dir = _analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    request = {
        "source_url": "https://www.youtube.com/watch?v=video123",
        "start_mode": "date",
        "start_date": "2026-07-01",
    }

    with running_server(base_dir, workspace) as (host, port):
        _enable_automatic_retelling(host, port)
        status, created = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        subscription = created["subscription"]
        assert subscription["platform"] == "youtube"
        assert subscription["creator_id"] == "UCabcdefghijklmnopqrstuv"
        assert subscription["creator_name"] == "Reliable Creator"
        assert subscription["feed_kind"] == "youtube_atom"
        assert subscription["feed_health"] == "healthy"
        assert subscription["last_checked_at"]
        assert subscription["backlog_count"] == 1
        assert "settings" not in subscription
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            persisted = json.loads(
                connection.execute(
                    "SELECT payload_json FROM media_subscriptions WHERE subscription_id = ?",
                    (subscription["id"],),
                ).fetchone()[0]
            )
        assert "settings" not in persisted

        media_payload = _wait_for_media_count(host, port, 1)
        media = media_payload["media"][0]
        media_id = str(media["media_id"])
        assert media["target_statuses"] == {
            "transcribe": "queued",
            "classify": "not_requested",
            "summarize": "waiting_transcript",
        }
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert any(
            discovery["kind"] == "subscription"
            and discovery["id"] == subscription["id"]
            for discovery in detail["media"]["discoveries"]
        )

    with running_server(base_dir, workspace) as (host, port):
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("creator-transcribe-worker"),
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/creator-transcribe-worker/leases/claim",
            {},
        )
        assert status == 200
        transcribe = claimed["lease"]
        assert transcribe["kind"] == "transcribe"
        assert transcribe["media_id"] == media_id
        status, completed_transcript = post_json(
            host,
            port,
            (
                "/api/workers/creator-transcribe-worker/leases/"
                f"{transcribe['lease_id']}/complete"
            ),
            {
                "main_transcript": "Reliable systems are resumable.\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:02,000\n"
                    "Reliable systems are resumable.\n"
                ),
                "media_duration_seconds": 2.0,
            },
        )
        assert status == 200, completed_transcript

        detail = _wait_for_target_status(
            host,
            port,
            media_id,
            "summarize",
            {"queued"},
        )
        assert detail["media"]["target_statuses"]["classify"] == "not_requested"
        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor("creator-summary-worker", capabilities=["analysis"]),
        )
        assert status == 200
        status, claimed = post_json(
            host,
            port,
            "/api/workers/creator-summary-worker/leases/claim",
            {},
        )
        assert status == 200
        generation = claimed["lease"]
        assert generation["kind"] == "analysis_generate"
        status, completed = post_json(
            host,
            port,
            (
                "/api/workers/creator-summary-worker/leases/"
                f"{generation['lease_id']}/complete"
            ),
            {
                "analysis_result": {"markdown": "媒体介绍了一个可靠系统。"},
                "execution_ms": 1,
            },
        )
        assert status == 200
        assert completed["analysis_runs"][0]["status"] == "completed"

        current_feed["xml"] = YOUTUBE_FEED.replace(
            "yt:video:video123",
            "alternate-guid-for-video123",
        )
        status, duplicate = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert duplicate["result"]["accepted_count"] == 1
        assert duplicate["result"]["reused_count"] == 1
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert len(detail["analysis_runs"]) == 1

        status, repeated = post_json(host, port, "/api/rss/subscriptions", request)
        assert status == 202
        assert repeated["subscription"]["id"] == subscription["id"]
        assert repeated["subscription_reused"] is True
        status, listed = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        assert len(listed["subscriptions"]) == 1
        assert listed["subscriptions"][0]["backlog_count"] == 0

    with running_server(base_dir, workspace) as (host, port):
        status, refreshed = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        assert refreshed["result"]["accepted_count"] == 0
        status, media_payload = get_json(host, port, "/api/media")
        assert status == 200
        assert len(media_payload["media"]) == 1
        status, detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert [target["kind"] for target in detail["targets"]] == [
            "transcribe",
            "summarize",
        ]
        assert len(detail["analysis_runs"]) == 1


def test_youtube_creator_subscription_persists_initial_feed_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    feed_state = {"healthy": False}

    def fetch_feed(_url: str) -> bytes:
        if not feed_state["healthy"]:
            raise OSError("temporarily unavailable")
        return YOUTUBE_FEED.encode("utf-8")

    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        fetch_feed,
    )
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                "source_url": (
                    "https://www.youtube.com/channel/"
                    "UCabcdefghijklmnopqrstuv"
                ),
                "start_mode": "now",
            },
        )
        assert status == 202
        subscription = created["subscription"]
        assert subscription["feed_health"] == "error"
        assert "temporarily unavailable" in subscription["last_error"]
        assert subscription["backlog_count"] == 0
        assert subscription["consecutive_failure_count"] == 1
        first_retry_at = subscription["next_retry_at"]
        assert first_retry_at > subscription["last_checked_at"]

        status, listed = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        assert [item["id"] for item in listed["subscriptions"]] == [
            subscription["id"]
        ]

    with running_server(base_dir, workspace) as (host, port):
        status, listed = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        persisted = listed["subscriptions"][0]
        assert persisted["consecutive_failure_count"] == 1
        assert persisted["next_retry_at"] == first_retry_at

        status, failed_again = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        failed_subscription = failed_again["subscription"]
        assert failed_subscription["consecutive_failure_count"] == 2
        assert failed_subscription["next_retry_at"] > first_retry_at

        feed_state["healthy"] = True
        status, recovered = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{subscription['id']}/refresh",
            {},
        )
        assert status == 200
        recovered_subscription = recovered["subscription"]
        assert recovered_subscription["feed_health"] == "healthy"
        assert recovered_subscription["consecutive_failure_count"] == 0
        assert recovered_subscription["next_retry_at"] is None


def test_rss_subscription_creates_media_targets_after_cutoff(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(rss_module, "fetch_feed_xml", lambda url: RSSHUB_SAMPLE.encode("utf-8"))
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            _fake_payload(),
        )
        assert status == 202
        result = payload["result"]
        assert isinstance(result, dict)
        assert result["accepted_count"] == 2
        assert result["reused_count"] == 0
        assert result["skipped_count"] == 1
        assert len(result["media_ids"]) == 2
        assert len(result["media"]) == 2
        sub = payload["subscription"]
        assert isinstance(sub, dict)
        sub_id = str(sub["id"])

        media_payload = _wait_for_media_count(host, port, 2)
        assert len(media_payload["media"]) == 2
        assert all(
            media["target_statuses"]["transcribe"] == "queued"
            for media in media_payload["media"]
        )
        assert all(
            any(
                discovery["kind"] == "subscription"
                and discovery["id"] == sub_id
                for discovery in media["discoveries"]
            )
            for media in media_payload["media"]
        )
        assert {media["creator"] for media in media_payload["media"]} == {
            "公开示例创作者 的 bilibili 空间"
        }

        status, refresh = post_json(
            host,
            port,
            f"/api/rss/subscriptions/{sub_id}/refresh",
            {},
        )
        assert status == 200
        refresh_result = refresh["result"]
        assert isinstance(refresh_result, dict)
        assert refresh_result["accepted_count"] == 0
        assert refresh_result["skipped_count"] == 3

        assert refresh_result["media_ids"] == []


def test_plain_feed_inputs_share_the_media_subscription_contract(
    tmp_path: Path,
    monkeypatch,
) -> None:
    feed_url = "http://127.0.0.1:1200/bilibili/user/video/999999999999999999"
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: RSSHUB_SAMPLE.encode("utf-8"),
    )
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        _enable_automatic_retelling(host, port)
        status, payload = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            {
                "source_url": feed_url,
                "start_mode": "date",
                "start_date": "2026-06-23",
            },
        )
        details = [
            get_json(host, port, f"/api/media/{media_id}")[1]
            for media_id in payload["result"]["media_ids"]
        ]

    assert status == 202
    assert payload["subscription"]["feed_url"] == feed_url
    assert payload["subscription"]["cutoff_at"] == "2026-06-23T00:00:00+00:00"
    assert len(payload["result"]["media_ids"]) == 2
    assert all(
        detail["media"]["target_statuses"]["summarize"] == "not_requested"
        for detail in details
    )


def test_rss_subscription_start_now_does_not_backfill_old_items(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(rss_module, "fetch_feed_xml", lambda url: RSSHUB_SAMPLE.encode("utf-8"))
    monkeypatch.setattr(
        rss_module,
        "utcnow",
        lambda: rss_module.parse_datetime("2026-07-06T00:00:00+00:00"),
    )
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            _fake_payload(start_mode="now"),
        )
        assert status == 202
        result = payload["result"]
        assert isinstance(result, dict)
        assert result["accepted_count"] == 0
        assert result["skipped_count"] == 3


def test_rss_subscription_reports_bad_feed_and_unsupported_items(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            _fake_payload(source_url="not a url"),
        )
        assert status == 400
        assert payload["error"] == "bad_request"

        monkeypatch.setattr(rss_module, "fetch_feed_xml", lambda url: b"<rss")
        status, payload = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            _fake_payload(),
        )
        assert status == 400
        assert "invalid RSS XML" in str(payload["detail"])

        monkeypatch.setattr(
            rss_module,
            "fetch_feed_xml",
            lambda url: b"""<rss version="2.0"><channel><title>No video</title><item>
              <title>Article</title>
              <link>https://example.com/article</link>
              <guid>article-1</guid>
              <pubDate>Fri, 26 Jun 2026 16:16:59 GMT</pubDate>
            </item></channel></rss>""",
        )
        status, payload = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            _fake_payload(),
        )
        assert status == 202
        result = payload["result"]
        assert isinstance(result, dict)
        assert result["accepted_count"] == 0
        assert result["skipped_items"][0]["reason"] == "unsupported_url"


def test_rss_subscription_delete(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rss_module, "fetch_feed_xml", lambda url: RSSHUB_SAMPLE.encode("utf-8"))
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(
            host,
            port,
            "/api/rss/subscriptions",
            _fake_payload(),
        )
        assert status == 202
        sub_id = str(payload["subscription"]["id"])

        conn = HTTPConnection(host, port, timeout=10)
        try:
            conn.request(
                "DELETE",
                f"/api/rss/subscriptions/{sub_id}",
                headers={"Origin": f"http://{host}:{port}"},
            )
            resp = conn.getresponse()
            status = int(resp.status)
        finally:
            conn.close()
        assert status == 200

        status, payload = get_json(host, port, "/api/rss/subscriptions")
        assert status == 200
        assert payload["subscriptions"] == []
