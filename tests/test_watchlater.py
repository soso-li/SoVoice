from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import sovoice.rss as rss_module
from sovoice import watchlater
from sovoice.cli import main as cli_main
from sovoice.config import load_config
from sovoice.hub_application import HubApplication
from sovoice.media_workflow import MediaStore
from sovoice.web import _ServerConfig, load_analysis_templates
from test_rss import RSSHUB_SAMPLE
from test_analysis_workflow import analysis_base_dir, valid_summary
from test_media_workflow_api import (
    TEST_ANALYSIS_CAPABILITY,
    TEST_ANALYSIS_MODEL,
    TEST_ANALYSIS_SPEC,
    worker_descriptor,
)
from test_web_api import (
    get_json,
    make_base_dir,
    post_json,
    running_server,
)


def _write_watchlater_config(base_dir: Path, workspace: Path, extra: str = "") -> None:
    analysis_defaults: list[str] = []
    if "[analysis.classification]" not in extra:
        analysis_defaults.extend(
            [
                "",
                "[analysis.classification]",
                'platform = "local_api"',
                'provider = "test_api"',
                'model = "test-analysis-model"',
            ]
        )
    if "[analysis.summary]" not in extra:
        analysis_defaults.extend(
            [
                "",
                "[analysis.summary]",
                'platform = "local_api"',
                'provider = "test_api"',
                'model = "test-analysis-model"',
            ]
        )
    (base_dir / "config.toml").write_text(
        "\n".join(
            [
                f'workspace_dir = "{workspace}"',
                "",
                "[watchlater]",
                "enabled = true",
                "ttl_minutes = 15",
                "max_new_items_per_refresh = 20",
                "",
                "[watchlater.youtube]",
                "enabled = true",
                'playlist_url = "https://www.youtube.com/playlist?list=WL"',
                "",
                "[watchlater.bilibili]",
                "enabled = true",
                'feed_url = "http://127.0.0.1:1200/bilibili/watchlater/123456"',
                *analysis_defaults,
                "",
                "[analysis.providers.test_api]",
                'kind = "openai_compatible"',
                'endpoint = "http://127.0.0.1:11434/v1/chat/completions"',
                'models = ["test-analysis-model", "frozen-classification-model", "new-classification-model"]',
                "text_egress = false",
                extra,
            ]
        ),
        encoding="utf-8",
    )


def _install_retelling_template(base_dir: Path) -> None:
    templates = base_dir / "templates"
    templates.mkdir(exist_ok=True)
    source = Path(__file__).resolve().parents[1] / "templates" / "retelling.md"
    (templates / "retelling.md").write_text(
        source.read_text(encoding="utf-8"),
        encoding="utf-8",
    )


def _lease_transcribe(store: MediaStore) -> str:
    worker_id = "watchlater-test-worker"
    store.register_worker(
        worker_id,
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-transcribe-revision"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work(worker_id)
    assert lease is not None
    return str(lease["lease_id"])


def test_youtube_watchlater_uses_ytdlp_playlist_and_state_dedupe(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        "\n[download.providers.ytdlp]\ncookies_from_browser = \"chrome\"\n",
    )
    cfg = load_config(base_dir)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "entries": [
                        {"id": "abc123", "title": "First", "url": "abc123"},
                        {
                            "id": "def456",
                            "title": "Second",
                            "webpage_url": "https://www.youtube.com/watch?v=def456&list=WL",
                        },
                    ]
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(watchlater.subprocess, "run", fake_run)
    created: list[str] = []

    def ingest(url: str, entry: dict, platform: str) -> tuple[str, str, bool]:
        created.append(url)
        return f"media-{len(created)}", "queued", False

    first = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        limit=2,
        ingest_media=ingest,
    )
    second = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        limit=2,
        ingest_media=ingest,
    )

    assert first["accepted_count"] == 2
    assert second["accepted_count"] == 0
    assert second["skipped_count"] == 0
    assert created == [
        "https://www.youtube.com/watch?v=abc123",
        "https://www.youtube.com/watch?v=def456",
    ]
    assert "--flat-playlist" in calls[0]
    assert "--dump-single-json" in calls[0]
    assert "youtubetab:approximate_date" in calls[0]
    assert "--cookies-from-browser" in calls[0]
    assert "chrome" in calls[0]


def test_bilibili_watchlater_consumes_rsshub_feed(tmp_path: Path, monkeypatch) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    cfg = load_config(base_dir)
    monkeypatch.setattr(rss_module, "fetch_feed_xml", lambda _url: RSSHUB_SAMPLE.encode("utf-8"))
    accepted: list[tuple[str, dict]] = []

    def ingest(url: str, entry: dict, platform: str) -> tuple[str, str, bool]:
        accepted.append((url, entry))
        return f"media-{len(accepted)}", "queued", False

    result = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="bilibili",
        limit=2,
        ingest_media=ingest,
    )

    assert result["accepted_count"] == 2
    assert [url for url, _entry in accepted] == [
        "https://www.bilibili.com/video/BV1PublicFixtureA/",
        "https://www.bilibili.com/video/BV1PublicFixtureB/",
    ]
    assert accepted[0][1]["thumbnail_url"] == (
        "https://i0.hdslb.com/bfs/archive/watchlater-cover.jpg"
    )


def test_watchlater_media_ingest_creates_discovery_and_durable_summary_intent(
    tmp_path: Path,
) -> None:
    store = MediaStore(tmp_path / "workspace")
    entry = {
        "id": "youtube:shared-entry",
        "title": "Shared entry",
        "published_at": "2026-07-01T00:00:00+00:00",
        "thumbnail_url": "https://i0.hdslb.com/bfs/archive/watchlater-cover.jpg",
    }

    first = watchlater.ingest_media_entry(
        media_store=store,
        url="https://www.youtube.com/watch?v=shared-entry",
        entry=entry,
        platform="youtube",
        automatic_summary_enabled=True,
    )
    second = watchlater.ingest_media_entry(
        media_store=store,
        url="https://www.youtube.com/watch?v=shared-entry&list=WL",
        entry=entry,
        platform="youtube",
        automatic_summary_enabled=True,
    )

    assert first[0] == second[0]
    assert first[1] == second[1] == "queued"
    assert first[2] is False
    assert second[2] is True
    detail = store.media_detail(first[0])
    assert detail["media"]["title"] == "Shared entry"
    assert detail["media"]["published_at"] == "2026-07-01T00:00:00+00:00"
    assert detail["media"]["thumbnail_url"] == (
        "https://i0.hdslb.com/bfs/archive/watchlater-cover.jpg"
    )
    assert [
        (item["kind"], item["id"], item["label"])
        for item in detail["media"]["discoveries"]
    ] == [("watchlater", "youtube:youtube:shared-entry", "youtube 稍后再看")]
    assert [item["media_id"] for item in store.list_auto_summary_intents()] == [
        first[0]
    ]


def test_bilibili_watchlater_refresh_backfills_thumbnail_for_seen_anchor(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    cfg = load_config(base_dir)
    entry = {
        "id": "bilibili:seen-cover",
        "title": "Seen cover",
        "link": "https://www.bilibili.com/video/BV1PublicFixtureA",
        "published_at": "2026-07-01T00:00:00+00:00",
    }
    monkeypatch.setattr(
        watchlater,
        "collect_bilibili_entries",
        lambda _cfg, start=0, limit=None: [entry][start : start + limit if limit else None],
    )
    media_store = MediaStore(workspace)

    def ingest(url: str, item: dict, platform: str) -> tuple[str, str, bool]:
        return watchlater.ingest_media_entry(
            media_store=media_store,
            url=url,
            entry=item,
            platform=platform,
        )

    first = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="bilibili",
        ingest_media=ingest,
        backfill_thumbnail=media_store.backfill_thumbnail_url,
    )
    media_id = first["platforms"]["bilibili"]["media_ids"][0]
    assert media_store.media_detail(media_id)["media"]["thumbnail_url"] is None

    entry["thumbnail_url"] = (
        "https://i0.hdslb.com/bfs/archive/watchlater-cover.jpg"
    )
    second = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="bilibili",
        ingest_media=ingest,
        backfill_thumbnail=media_store.backfill_thumbnail_url,
    )

    assert second["accepted_count"] == 0
    assert media_store.media_detail(media_id)["media"]["thumbnail_url"] == (
        "https://i0.hdslb.com/bfs/archive/watchlater-cover.jpg"
    )


def test_cli_and_web_watchlater_ingest_share_media_contract(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    entry = {
        "id": "youtube:shared-contract",
        "title": "Shared contract",
        "link": "https://www.youtube.com/watch?v=shared-contract&list=WL",
        "published_at": "2026-07-01T00:00:00+00:00",
    }
    monkeypatch.setattr(
        watchlater,
        "collect_youtube_entries",
        lambda _cfg, start=0, limit=None: [entry],
    )
    cli_base = tmp_path / "cli-base"
    cli_base.mkdir()
    cli_workspace = tmp_path / "cli-workspace"
    _write_watchlater_config(cli_base, cli_workspace)
    monkeypatch.chdir(cli_base)

    assert cli_main(["watchlater-refresh", "--platform", "youtube"]) == 0
    cli_result = json.loads(capsys.readouterr().out)

    web_base = tmp_path / "web-base"
    web_base.mkdir()
    web_workspace = tmp_path / "web-workspace"
    _write_watchlater_config(web_base, web_workspace)
    application = HubApplication(
        base_dir=web_base,
        config=load_config(web_base),
        media_store=MediaStore(web_workspace),
    )
    web_result = application.refresh_watchlater(platform="youtube")

    def contract(workspace: Path, result: dict) -> dict:
        media_result = result["platforms"]["youtube"]["media"][0]
        store = MediaStore(workspace)
        detail = store.media_detail(media_result["media_id"])
        return {
            "result": {
                "status": media_result["status"],
                "reused": media_result["reused"],
                "url": media_result["url"],
                "title": media_result["title"],
            },
            "media": {
                "platform": detail["media"]["platform"],
                "content_id": detail["media"]["content_id"],
                "title": detail["media"]["title"],
                "published_at": detail["media"]["published_at"],
            },
            "discoveries": [
                (item["kind"], item["id"], item["label"])
                for item in detail["media"]["discoveries"]
            ],
            "intent_media_ids": [
                item["media_id"] for item in store.list_auto_summary_intents()
            ],
            "media_id": media_result["media_id"],
        }

    cli_contract = contract(cli_workspace, cli_result)
    web_contract = contract(web_workspace, web_result)
    assert cli_contract["result"] == web_contract["result"]
    assert cli_contract["media"] == web_contract["media"]
    assert cli_contract["discoveries"] == web_contract["discoveries"]
    assert cli_contract["intent_media_ids"] == []
    assert web_contract["intent_media_ids"] == []


def test_web_watchlater_refresh_reuses_one_media_store_for_multiple_entries(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    monkeypatch.setattr(
        watchlater,
        "collect_youtube_entries",
        lambda _cfg, start=0, limit=None: [
            {
                "id": f"youtube:shared-store-{index}",
                "title": f"Shared store {index}",
                "link": f"https://www.youtube.com/watch?v=shared-store-{index}",
                "published_at": "2026-07-01T00:00:00+00:00",
            }
            for index in range(3)
        ],
    )
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    original_media_store = state.media_store
    media_store_calls = 0

    def counted_media_store() -> MediaStore:
        nonlocal media_store_calls
        media_store_calls += 1
        return original_media_store()

    monkeypatch.setattr(state, "media_store", counted_media_store)

    result = state.refresh_watchlater(platform="youtube")

    assert result["accepted_count"] == 3
    assert media_store_calls == 1


@pytest.mark.parametrize("platform", ["youtube", "bilibili"])
def test_watchlater_takeover_filters_only_initial_snapshot_and_survives_restart(
    tmp_path: Path, monkeypatch, platform: str
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        f'\n[watchlater.{platform}.filters]\nsince = "2026-07-01"\n',
    )
    cfg = load_config(base_dir)
    feed: list[dict[str, object]] = [
        {
            "id": f"{platform}:old-at-takeover",
            "title": "Old at takeover",
            "link": "https://www.youtube.com/watch?v=abc123",
            "published_at": "2026-06-30T23:59:59+00:00",
        },
        {
            "id": f"{platform}:new-at-takeover",
            "title": "New at takeover",
            "link": "https://www.youtube.com/watch?v=def456",
            "published_at": "2026-07-01T00:00:00+00:00",
        },
    ]
    collector_name = f"collect_{platform}_entries"
    monkeypatch.setattr(
        watchlater,
        collector_name,
        lambda _cfg, start=0, limit=None: list(feed)[start : start + limit if limit else None],
    )
    created: list[str] = []

    def ingest(url: str, entry: dict, platform: str) -> tuple[str, str, bool]:
        created.append(url)
        return "media-1", "queued", False

    first = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform=platform,
        limit=20,
        ingest_media=ingest,
    )
    initial_state = watchlater.WatchLaterStateStore(workspace).load()["platforms"][platform]

    assert first["accepted_count"] == 1
    assert first["platforms"][platform]["initial_sync"] is True
    assert first["platforms"][platform]["time_filter"] == {
        "since": "2026-07-01",
        "basis": "published_at",
        "before_since_count": 1,
    }
    assert initial_state["takeover_date"] == "2026-07-01"
    assert initial_state["initialized_at"]
    assert initial_state["cursor"]["observed_count"] == 2
    assert set(
        watchlater.WatchLaterStateStore(workspace).entry_projection(platform)[
            "seen_ids"
        ]
    ) == {
        f"{platform}:old-at-takeover",
        f"{platform}:new-at-takeover",
    }

    feed.insert(
        0,
        {
            "id": f"{platform}:old-added-later",
            "title": "Old media added after takeover",
            "link": "https://www.youtube.com/watch?v=ghi789",
            "published_at": "2015-01-01T00:00:00+00:00",
        },
    )
    second = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform=platform,
        limit=20,
        ingest_media=ingest,
    )
    restarted = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform=platform,
        limit=20,
        ingest_media=ingest,
    )

    assert second["accepted_count"] == 1
    assert second["platforms"][platform]["initial_sync"] is False
    assert restarted["accepted_count"] == 0
    assert created == [
        "https://www.youtube.com/watch?v=def456",
        "https://www.youtube.com/watch?v=ghi789",
    ]


def test_takeover_cursor_pages_collection_without_reprocessing(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        '\n[watchlater.youtube.filters]\nsince = "2026-07-01"\n',
    )
    cfg = load_config(base_dir)
    feed = [
        {
            "id": f"youtube:paged-{index}",
            "title": f"Paged {index}",
            "link": f"https://www.youtube.com/watch?v=paged-{index}",
            "published_at": "2026-07-01T00:00:00+00:00",
        }
        for index in range(5)
    ]
    calls: list[tuple[int, int | None]] = []

    def collect(_cfg, *, start: int = 0, limit: int | None = None):
        calls.append((start, limit))
        end = None if limit is None else start + limit
        return feed[start:end]

    monkeypatch.setattr(watchlater, "collect_youtube_entries", collect)
    accepted: list[str] = []

    def ingest(url: str, *_args) -> tuple[str, str, bool]:
        accepted.append(url)
        return f"media-{len(accepted)}", "queued", False

    results = [
        watchlater.refresh(
            workspace_dir=workspace,
            config=cfg,
            platform="youtube",
            limit=2,
            ingest_media=ingest,
        )
        for _ in range(4)
    ]

    assert calls == [(0, 2), (0, 4), (2, 4), (0, 2)]
    assert [item["accepted_count"] for item in results] == [2, 2, 1, 0]
    assert len(accepted) == 5
    platform_state = watchlater.WatchLaterStateStore(workspace).load()["platforms"][
        "youtube"
    ]
    assert platform_state["initialized_at"]
    assert platform_state["cursor"]["last_entry_id"] == "youtube:paged-0"


def test_takeover_cursor_rescans_without_loss_when_list_changes_between_pages(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        '\n[watchlater.youtube.filters]\nsince = "2026-07-01"\n',
    )
    cfg = load_config(base_dir)

    def entry(entry_id: str) -> dict[str, str]:
        return {
            "id": f"youtube:{entry_id}",
            "title": entry_id,
            "link": f"https://www.youtube.com/watch?v={entry_id}",
            "published_at": "2026-07-01T00:00:00+00:00",
        }

    feed = [entry(f"mutable-{index}") for index in range(5)]
    calls: list[tuple[int, int | None]] = []

    def collect(_cfg, *, start: int = 0, limit: int | None = None):
        calls.append((start, limit))
        end = None if limit is None else start + limit
        return list(feed[start:end])

    monkeypatch.setattr(watchlater, "collect_youtube_entries", collect)
    accepted: list[str] = []

    def ingest(url: str, *_args) -> tuple[str, str, bool]:
        accepted.append(url.rsplit("=", 1)[-1])
        return f"media-{len(accepted)}", "queued", False

    first = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        limit=2,
        ingest_media=ingest,
    )
    assert first["accepted_count"] == 2

    feed.insert(0, entry("new-head"))
    feed[:] = [item for item in feed if item["id"] != "youtube:mutable-1"]
    results = [
        watchlater.refresh(
            workspace_dir=workspace,
            config=cfg,
            platform="youtube",
            limit=2,
            ingest_media=ingest,
        )
        for _ in range(4)
    ]

    assert all(limit is not None and limit <= 4 for _, limit in calls)
    assert [item["accepted_count"] for item in results] == [1, 2, 1, 0]
    assert accepted == [
        "mutable-0",
        "mutable-1",
        "new-head",
        "mutable-2",
        "mutable-3",
        "mutable-4",
    ]


def test_ignore_current_establishes_takeover_before_restart_and_later_old_entry(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        '\n[watchlater.youtube.filters]\nsince = "2026-07-01"\n',
    )
    cfg = load_config(base_dir)
    entries: list[dict[str, object]] = [
        {
            "id": "youtube:baseline",
            "title": "Baseline",
            "link": "https://www.youtube.com/watch?v=baseline",
            "published_at": "2026-07-10T00:00:00+00:00",
        }
    ]
    monkeypatch.setattr(
        watchlater,
        "collect_youtube_entries",
        lambda _cfg, start=0, limit=None: list(entries)[start : start + limit if limit else None],
    )

    ignored = watchlater.ignore_current(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
    )
    established = watchlater.WatchLaterStateStore(workspace).load()["platforms"][
        "youtube"
    ]

    assert ignored["ignored_count"] == 1
    assert established["initialized_at"]
    assert established["takeover_date"] == "2026-07-01"
    assert established["cursor"]["observed_count"] == 1

    entries.insert(
        0,
        {
            "id": "youtube:old-added-later",
            "title": "Old media added later",
            "link": "https://www.youtube.com/watch?v=old-added-later",
            "published_at": "2015-01-01T00:00:00+00:00",
        },
    )
    restarted_cfg = load_config(base_dir)
    accepted: list[str] = []
    refreshed = watchlater.refresh(
        workspace_dir=workspace,
        config=restarted_cfg,
        platform="youtube",
        limit=20,
        ingest_media=lambda url, *_args: (
            accepted.append(url) or "media-old",
            "queued",
            False,
        ),
    )

    assert refreshed["accepted_count"] == 1
    assert refreshed["platforms"]["youtube"]["initial_sync"] is False
    assert accepted == ["https://www.youtube.com/watch?v=old-added-later"]


def test_initial_takeover_with_cutoff_leaves_missing_publish_date_pending(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        '\n[watchlater.youtube.filters]\nsince = "2026-07-01"\n',
    )
    cfg = load_config(base_dir)
    feed = [{
        "id": "youtube:missing-date",
        "title": "Unknown publication date",
        "link": "https://www.youtube.com/watch?v=missing-date",
        "published_at": None,
    }]
    monkeypatch.setattr(
        watchlater,
        "collect_youtube_entries",
        lambda _cfg, start=0, limit=None: feed[start : start + limit if limit else None],
    )

    result = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        limit=20,
        ingest_media=lambda *_args: pytest.fail("missing-date entry must not ingest"),
    )
    state = watchlater.WatchLaterStateStore(workspace).load()["platforms"]["youtube"]

    assert result["accepted_count"] == 0
    assert result["platforms"]["youtube"]["skipped_items"][0]["reason"] == "missing_published_at"
    assert watchlater.WatchLaterStateStore(workspace).entry_projection("youtube")[
        "seen_ids"
    ] == []
    assert state["initialized_at"] is None
    assert state["takeover_date"] is None
    assert state["cursor"] is None


@pytest.mark.parametrize("value", ["2026-7-01", "2026-02-30", "not-a-date"])
def test_takeover_date_rejects_invalid_values_without_initializing(
    tmp_path: Path, monkeypatch, value: str
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        f'\n[watchlater.youtube.filters]\nsince = "{value}"\n',
    )
    cfg = load_config(base_dir)
    monkeypatch.setattr(watchlater, "collect_youtube_entries", lambda *_args, **_kwargs: [])

    result = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        ingest_media=lambda *_args: pytest.fail("invalid date must not ingest"),
    )

    assert "valid YYYY-MM-DD" in result["platforms"]["youtube"]["error"] or "must use YYYY-MM-DD" in result["platforms"]["youtube"]["error"]
    assert watchlater.WatchLaterStateStore(workspace).load()["platforms"]["youtube"]["initialized_at"] is None


def test_watchlater_entry_transitions_are_atomic_and_projection_has_one_truth(
    tmp_path: Path,
) -> None:
    store = watchlater.WatchLaterStateStore(tmp_path / "workspace")
    entry_id = "youtube:concurrent"
    store.ensure_entry("youtube", entry_id)

    def mark_seen() -> dict[str, object]:
        return store.mark_seen("youtube", entry_id)

    def establish_ignored_baseline() -> int:
        slot = store.load()["platforms"]["youtube"]
        return store.establish_ignored_baseline(
            "youtube",
            [entry_id],
            slot,
            takeover_date="2026-07-01",
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [
            executor.submit(
                establish_ignored_baseline if index % 2 else mark_seen,
            )
            for index in range(40)
        ]
        for future in futures:
            future.result()

    projection = store.entry_projection("youtube")
    assert projection["seen_ids"] == []
    assert projection["ignored_ids"] == [entry_id]
    assert set(projection["first_seen_at_by_id"]) == {entry_id}
    assert set(projection["ignored_at_by_id"]) == {entry_id}
    assert projection["ignored_at_by_id"][entry_id] != "None"
    loaded = store.load()["platforms"]["youtube"]
    assert loaded["seen_count"] == 0
    assert loaded["ignored_count"] == 1


def test_watchlater_replays_pending_entry_idempotently_after_enqueue_crash(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    cfg = load_config(base_dir)
    entry = {
        "id": "youtube:crash-safe",
        "title": "Crash safe",
        "link": "https://www.youtube.com/watch?v=crash-safe",
        "published_at": "2026-07-01T00:00:00+00:00",
    }
    monkeypatch.setattr(watchlater, "collect_youtube_entries", lambda *_args, **_kwargs: [entry])
    attempts = 0

    def ingest(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("crash after idempotent media commit")
        return "same-media", "queued", True

    first = watchlater.refresh(
        workspace_dir=workspace, config=cfg, platform="youtube", ingest_media=ingest
    )
    second = watchlater.refresh(
        workspace_dir=workspace, config=cfg, platform="youtube", ingest_media=ingest
    )

    assert first["accepted_count"] == 0
    assert second["accepted_count"] == 1
    assert second["reused_count"] == 1
    assert attempts == 2


def test_youtube_adapter_preserves_controlled_publish_metadata(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    cfg = load_config(base_dir)

    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs) -> SimpleNamespace:
        commands.append(cmd)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"entries": [
                {"id": "by-date", "title": "Date", "upload_date": "20260701"},
                {"id": "by-time", "title": "Time", "timestamp": 1782864000},
            ]}),
            stderr="",
        )

    monkeypatch.setattr(watchlater.subprocess, "run", fake_run)

    entries = watchlater.collect_youtube_entries(cfg)

    assert entries[0]["published_at"] == "2026-07-01T00:00:00+00:00"
    assert entries[1]["published_at"] == "2026-07-01T00:00:00+00:00"
    assert commands[0][:3] == [sys.executable, "-m", "yt_dlp"]


def test_youtube_watchlater_keeps_po_token_out_of_process_arguments(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        '\n[download.providers.ytdlp]\npo_token_env = "TEST_YTDLP_PO_TOKEN"\n',
    )
    cfg = load_config(base_dir)
    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **_kwargs) -> SimpleNamespace:
        captured["cmd"] = cmd
        config_path = Path(cmd[cmd.index("--config-locations") + 1])
        captured["config_path"] = config_path
        captured["config"] = config_path.read_text(encoding="utf-8")
        captured["mode"] = config_path.stat().st_mode & 0o777
        return SimpleNamespace(returncode=0, stdout='{"entries": []}', stderr="")

    monkeypatch.setenv("TEST_YTDLP_PO_TOKEN", "web.gvs+watchlater-token")
    monkeypatch.setattr(watchlater.subprocess, "run", fake_run)

    assert watchlater.collect_youtube_entries(cfg) == []
    assert "web.gvs+watchlater-token" not in captured["cmd"]
    assert captured["config"] == (
        "--extractor-args youtube:po_token=web.gvs+watchlater-token\n"
    )
    assert captured["mode"] == 0o600
    assert not captured["config_path"].exists()


def test_watchlater_reuses_manual_transcript_without_backfilling_automatic_analysis(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    templates = base_dir / "templates"
    templates.mkdir()
    (templates / "questions.default.md").write_text("Summarize.", encoding="utf-8")
    for template_id in range(1, 12):
        (templates / f"{template_id:02d} test.md").write_text(
            f"Template {template_id:02d}",
            encoding="utf-8",
        )
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    url = "https://www.youtube.com/watch?v=shared-media"
    media, _, _ = state.media_store().get_or_create_transcribe_target(
        url,
        discovery={"kind": "manual", "id": "manual-url", "label": "Manual URL"},
    )
    lease_id = _lease_transcribe(state.media_store())
    state.media_store().complete_transcribe(
        "watchlater-test-worker",
        lease_id,
        "Shared transcript.",
        "1\n00:00:00,000 --> 00:00:01,000\nShared transcript.\n",
        media_duration_seconds=1,
    )
    monkeypatch.setattr(
        watchlater,
        "collect_youtube_entries",
        lambda _cfg, start=0, limit=None: [{
            "id": "youtube:shared-media",
            "title": "Shared media",
            "link": url,
            "published_at": "2026-07-01T00:00:00+00:00",
        }],
    )

    result = state.refresh_watchlater(platform="youtube")
    detail = state.media_store().media_detail(str(media["media_id"]))

    assert result["accepted_count"] == 1
    assert result["reused_count"] == 1
    assert len(state.media_store().list_media()) == 1
    assert len(detail["transcript_versions"]) == 1
    assert [item["kind"] for item in detail["targets"]] == ["transcribe"]
    assert detail["analysis_runs"] == []
    assert state.media_store().list_auto_summary_intents() == []
    assert state.watchlater_status()["summary_intents"] == []
    assert {item["kind"] for item in detail["media"]["discoveries"]} == {
        "manual",
        "watchlater",
    }


def test_auto_summary_intent_reconciles_after_configuration_and_restart(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    media, _, _ = state.media_store().get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=summary-retry",
    )
    lease_id = _lease_transcribe(state.media_store())
    state.media_store().complete_transcribe(
        "watchlater-test-worker",
        lease_id,
        "Retry summary.",
        "1\n00:00:00,000 --> 00:00:01,000\nRetry summary.\n",
        media_duration_seconds=1,
    )

    state.media_store().ensure_auto_summary_intent(str(media["media_id"]))
    state.reconcile_auto_summaries()
    failed = state.watchlater_status()["summary_intents"][0]
    assert failed["status"] == "failed"
    assert "分析模板" in failed["error_message"]
    assert failed["attention_reason"] == "configuration_required"
    assert failed["retryable"] is True
    assert failed["needs_attention"] is True
    assert set(state.media_store().list_auto_summary_intents()[0]) == {
        "media_id",
        "provider_json",
        "summary_kind",
        "created_at",
        "updated_at",
    }

    _install_retelling_template(base_dir)
    restarted = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    restarted.reconcile_auto_summaries()
    recovered = restarted.watchlater_status()["summary_intents"][0]
    assert recovered["status"] == "queued"
    assert recovered["error_message"] is None
    assert recovered["attention_reason"] is None
    detail = restarted.media_store().media_detail(str(media["media_id"]))
    assert detail["media"]["target_statuses"]["classify"] == "not_requested"
    assert detail["media"]["target_statuses"]["summarize"] == "queued"


def test_legacy_auto_classification_setting_no_longer_creates_requests(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        """
[analysis.automation]
classification_enabled = true
summary_enabled = false

[analysis.classification]
platform = "local_api"
provider = "test_api"
model = "frozen-classification-model"
""",
    )
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    media, _, _ = state.media_store().get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=classification-retry",
    )
    lease_id = _lease_transcribe(state.media_store())
    state.media_store().complete_transcribe(
        "watchlater-test-worker",
        lease_id,
        "Retry classification.",
        "1\n00:00:00,000 --> 00:00:01,000\nRetry classification.\n",
        media_duration_seconds=1,
    )

    assert state.request_new_automatic_retelling(str(media["media_id"])) is False
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM media_auto_classification_intents"
        ).fetchone()[0] == 0
    detail = state.media_store().media_detail(str(media["media_id"]))
    assert detail["media"]["target_statuses"]["classify"] == "not_requested"
    assert detail["media"]["target_statuses"]["summarize"] == "not_requested"


def test_watchlater_status_api_exposes_and_recovers_summary_configuration_failure(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    media, _, _ = state.media_store().get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=configuration-status",
    )
    media_id = str(media["media_id"])
    lease_id = _lease_transcribe(state.media_store())
    state.media_store().complete_transcribe(
        "watchlater-test-worker",
        lease_id,
        "Configuration status transcript.",
        "1\n00:00:00,000 --> 00:00:01,000\nConfiguration status transcript.\n",
        media_duration_seconds=1,
    )
    state.media_store().ensure_auto_summary_intent(media_id)
    state.reconcile_auto_summaries()

    with running_server(base_dir, workspace) as (host, port):
        status, payload = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        assert payload["summary_intents"] == [
            {
                "media_id": media_id,
                "created_at": payload["summary_intents"][0]["created_at"],
                "summary_kind": "retelling",
                "updated_at": payload["summary_intents"][0]["updated_at"],
                "status": "failed",
                "error_message": payload["summary_intents"][0]["error_message"],
                "attention_reason": "configuration_required",
                "retryable": True,
                "needs_attention": True,
            }
        ]
        assert "分析模板" in payload["summary_intents"][0]["error_message"]

        _install_retelling_template(base_dir)
        status, retried = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {},
        )
        assert status == 202
        assert retried["target"]["status"] == "queued"
        status, recovered = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        assert recovered["summary_intents"][0]["status"] == "queued"
        assert recovered["summary_intents"][0]["error_message"] is None
        assert recovered["summary_intents"][0]["attention_reason"] is None


def test_auto_summary_reconcile_uses_one_bounded_query_without_media_detail(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    store = state.media_store()
    actionable_ids: list[str] = []
    for index in range(101):
        media, _, _ = store.get_or_create_transcribe_target(
            f"https://www.youtube.com/watch?v=actionable-{index}",
        )
        lease_id = _lease_transcribe(store)
        store.complete_transcribe(
            "watchlater-test-worker",
            lease_id,
            f"Actionable transcript {index}.",
            (
                "1\n00:00:00,000 --> 00:00:01,000\n"
                f"Actionable transcript {index}.\n"
            ),
            media_duration_seconds=1,
        )
        media_id = str(media["media_id"])
        store.ensure_auto_summary_intent(media_id)
        actionable_ids.append(media_id)

    for index in range(40):
        media, _, _ = store.get_or_create_transcribe_target(
            f"https://www.youtube.com/watch?v=pending-{index}"
        )
        store.ensure_auto_summary_intent(str(media["media_id"]))

    connections = 0
    connect = store._connect

    def counted_connect():
        nonlocal connections
        connections += 1
        return connect()

    requested: list[str] = []
    monkeypatch.setattr(store, "_connect", counted_connect)
    monkeypatch.setattr(
        store,
        "media_detail",
        lambda *_args: pytest.fail("reconciliation must not load full media detail"),
    )
    monkeypatch.setattr(
        store,
        "request_summary",
        lambda media_id, _templates, **_kwargs: requested.append(media_id),
    )

    state.reconcile_auto_summaries()

    assert requested == actionable_ids[:100]
    assert connections == 1


def test_auto_summary_configuration_failure_pages_without_starving_newer_intents(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    store = state.media_store()

    media_ids: list[str] = []
    for index in range(201):
        media, _, _ = store.get_or_create_transcribe_target(
            f"https://www.youtube.com/watch?v=missing-template-{index}",
        )
        lease_id = _lease_transcribe(store)
        store.complete_transcribe(
            "watchlater-test-worker",
            lease_id,
            f"Missing-template transcript {index}.",
            (
                "1\n00:00:00,000 --> 00:00:01,000\n"
                f"Missing-template transcript {index}.\n"
            ),
            media_duration_seconds=1,
        )
        media_id = str(media["media_id"])
        store.ensure_auto_summary_intent(media_id)
        media_ids.append(media_id)

    for expected_failed in (100, 200, 201):
        state.reconcile_auto_summaries()
        intents = store.unresolved_auto_summary_intents()
        failed = [
            item
            for item in intents
            if item["attention_reason"] == "configuration_required"
        ]
        assert len(failed) == expected_failed
        assert all(item["status"] == "failed" for item in failed)
        assert all(item["needs_attention"] is True for item in failed)

    _install_retelling_template(base_dir)

    for expected_queued in (100, 200, 201):
        state.reconcile_auto_summaries()
        intents = store.unresolved_auto_summary_intents()
        assert (
            len([item for item in intents if item["status"] == "queued"])
            == expected_queued
        )
        assert len(
            [
                item
                for item in intents
                if item["attention_reason"] == "configuration_required"
            ]
        ) == 201 - expected_queued

    assert {item["media_id"] for item in intents} == set(media_ids)


def test_auto_summary_status_is_lightweight_and_excludes_completed_history(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    store = state.media_store()
    application = state.hub_application(store=store)
    store.register_worker(
        "status-worker",
        [TEST_ANALYSIS_CAPABILITY],
        software_version="test-worker-1.0",
        model_revisions={TEST_ANALYSIS_CAPABILITY: TEST_ANALYSIS_MODEL},
        slots={TEST_ANALYSIS_CAPABILITY: 1},
    )

    def completed_transcript(video_id: str) -> str:
        media, _, _ = store.get_or_create_transcribe_target(
            f"https://www.youtube.com/watch?v={video_id}",
        )
        lease_id = _lease_transcribe(store)
        store.complete_transcribe(
            "watchlater-test-worker",
            lease_id,
            f"{video_id} transcript.",
            f"1\n00:00:00,000 --> 00:00:01,000\n{video_id} transcript.\n",
            media_duration_seconds=1,
        )
        media_id = str(media["media_id"])
        store.ensure_auto_summary_intent(media_id)
        return media_id

    retryable_id = completed_transcript("retryable-summary")
    permanent_id = completed_transcript("permanent-summary")
    attention_id = completed_transcript("attention-summary")
    completed_id = completed_transcript("completed-summary")
    application.request_summary(retryable_id)
    application.request_summary(permanent_id)
    application.request_summary(attention_id)
    application.request_summary(completed_id)
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        connection.execute(
            "UPDATE processing_targets SET status = 'failed' "
            "WHERE media_id = ? AND kind = 'summarize:retelling'",
            (retryable_id,),
        )
        connection.execute(
            "UPDATE processing_stages SET status = 'failed', "
            "error_message = 'retry me', attention_reason = NULL, "
            "retryable = 1 "
            "WHERE target_id = (SELECT target_id FROM processing_targets "
            "WHERE media_id = ? AND kind = 'summarize:retelling')",
            (retryable_id,),
        )
        connection.execute(
            "UPDATE processing_targets SET status = 'failed' "
            "WHERE media_id = ? AND kind = 'summarize:retelling'",
            (permanent_id,),
        )
        connection.execute(
            "UPDATE processing_targets SET status = 'failed' "
            "WHERE media_id = ? AND kind = 'summarize:retelling'",
            (attention_id,),
        )
        connection.execute(
            "UPDATE processing_stages SET status = 'failed', "
            "error_message = 'select an item', attention_reason = 'selection_required', "
            "retryable = 1 "
            "WHERE target_id = (SELECT target_id FROM processing_targets "
            "WHERE media_id = ? AND kind = 'summarize:retelling')",
            (attention_id,),
        )
        connection.execute(
            "UPDATE processing_stages SET status = 'failed', "
            "error_message = 'inspect me', attention_reason = 'unrecoverable', "
            "retryable = 0 "
            "WHERE target_id = (SELECT target_id FROM processing_targets "
            "WHERE media_id = ? AND kind = 'summarize:retelling')",
            (permanent_id,),
        )

    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        run = connection.execute(
            "SELECT run_id, transcript_version_id FROM media_analysis_runs "
            "WHERE media_id = ? ORDER BY created_at DESC LIMIT 1",
            (completed_id,),
        ).fetchone()
        assert run is not None
        connection.execute(
            """
            INSERT INTO media_summary_versions(
                summary_id, run_id, media_id, transcript_version_id,
                summary_kind, version_number, language, title, summary, relative_path,
                sha256, size_bytes, is_current, created_at
            ) VALUES (?, ?, ?, ?, 'retelling', 1, 'zh-CN', 'Done', 'Done',
                      'done.json', ?, 2, 1, ?)
            """,
            (
                "completed-summary-version",
                run[0],
                completed_id,
                run[1],
                "0" * 64,
                "2026-07-01T00:00:00+00:00",
            ),
        )

    assert store.actionable_auto_summary_media_ids(100) == [
        retryable_id,
        attention_id,
    ]

    limited = state.watchlater_status(summary_limit=1)
    assert [item["media_id"] for item in limited["summary_intents"]] == [retryable_id]
    assert limited["summary_intents_counts"] == {
        "total": 3,
        "pending": 0,
        "queued": 0,
        "processing": 0,
        "failed": 3,
        "retryable_failed": 1,
        "configuration_required": 0,
        "attention_required": 2,
    }

    connections = 0
    connect = store._connect

    def counted_connect():
        nonlocal connections
        connections += 1
        return connect()

    monkeypatch.setattr(store, "_connect", counted_connect)
    monkeypatch.setattr(
        store,
        "media_detail",
        lambda *_args: pytest.fail("status must not load transcript artifacts"),
    )

    payload = state.watchlater_status()

    assert payload["summary_intents"] == [
        {
            "media_id": retryable_id,
            "summary_kind": "retelling",
            "created_at": payload["summary_intents"][0]["created_at"],
            "updated_at": payload["summary_intents"][0]["updated_at"],
            "status": "failed",
            "error_message": "retry me",
            "attention_reason": None,
            "retryable": True,
            "needs_attention": False,
        },
        {
            "media_id": permanent_id,
            "summary_kind": "retelling",
            "created_at": payload["summary_intents"][1]["created_at"],
            "updated_at": payload["summary_intents"][1]["updated_at"],
            "status": "failed",
            "error_message": "inspect me",
            "attention_reason": "unrecoverable",
            "retryable": False,
            "needs_attention": True,
        },
        {
            "media_id": attention_id,
            "summary_kind": "retelling",
            "created_at": payload["summary_intents"][2]["created_at"],
            "updated_at": payload["summary_intents"][2]["updated_at"],
            "status": "failed",
            "error_message": "select an item",
            "attention_reason": "selection_required",
            "retryable": True,
            "needs_attention": True,
        },
    ]
    assert completed_id not in {
        item["media_id"] for item in payload["summary_intents"]
    }
    assert connections == 1


def test_watchlater_status_uses_aggregate_entry_counts_without_loading_ids(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    cfg = load_config(base_dir)
    store = watchlater.WatchLaterStateStore(workspace)
    for index in range(3):
        store.mark_seen("youtube", f"youtube:seen-{index}")
    store.establish_ignored_baseline(
        "youtube",
        ["youtube:ignored"],
        store.load()["platforms"]["youtube"],
        takeover_date="2026-07-01",
    )
    statements: list[str] = []
    connect = watchlater.WatchLaterStateStore._connect

    def traced_connect(self):
        connection = connect(self)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(watchlater.WatchLaterStateStore, "_connect", traced_connect)

    payload = watchlater.status_payload(workspace, cfg)

    assert payload["platforms"]["youtube"]["seen_count"] == 3
    assert payload["platforms"]["youtube"]["ignored_count"] == 1
    assert not any(
        "SELECT * FROM watchlater_entries" in statement
        for statement in statements
    )


def test_watchlater_status_pages_summary_intents_with_stable_cursor(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    store = MediaStore(workspace)
    media_ids: list[str] = []
    for index in range(4):
        media, _, _ = store.get_or_create_transcribe_target(
            f"https://www.youtube.com/watch?v=status-page-{index}"
        )
        media_id = str(media["media_id"])
        store.ensure_auto_summary_intent(media_id)
        media_ids.append(media_id)

    with running_server(base_dir, workspace) as (host, port):
        status, first = get_json(
            host,
            port,
            "/api/watchlater/status?summary_limit=2",
        )
        assert status == 200
        assert first["summary_intents_total"] == 4
        assert first["summary_intents_page"] == {
            "limit": 2,
            "count": 2,
            "has_more": True,
            "next_cursor": first["summary_intents_page"]["next_cursor"],
        }
        assert [item["media_id"] for item in first["summary_intents"]] == media_ids[:2]
        cursor = first["summary_intents_page"]["next_cursor"]
        assert cursor
        assert media_ids[1] not in cursor

        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                "DELETE FROM media_auto_summary_intents WHERE media_id = ?",
                (media_ids[0],),
            )

        status, second = get_json(
            host,
            port,
            f"/api/watchlater/status?summary_limit=2&summary_cursor={cursor}",
        )
        assert status == 200
        assert second["summary_intents_total"] == 3
        assert second["summary_intents_page"] == {
            "limit": 2,
            "count": 2,
            "has_more": False,
            "next_cursor": None,
        }
        assert [item["media_id"] for item in second["summary_intents"]] == media_ids[2:]

        status, invalid = get_json(
            host,
            port,
            "/api/watchlater/status?summary_cursor=not-a-cursor",
        )
        assert status == 400
        assert invalid["error"] == "bad_request"


def test_auto_summary_retries_only_retryable_failures_and_manual_retry_still_works(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    store = state.media_store()
    application = state.hub_application(store=store)

    def failed_summary(video_id: str, *, retryable: bool) -> str:
        media, _, _ = store.get_or_create_transcribe_target(
            f"https://www.youtube.com/watch?v={video_id}",
        )
        lease_id = _lease_transcribe(store)
        store.complete_transcribe(
            "watchlater-test-worker",
            lease_id,
            f"{video_id} transcript.",
            f"1\n00:00:00,000 --> 00:00:01,000\n{video_id} transcript.\n",
            media_duration_seconds=1,
        )
        media_id = str(media["media_id"])
        store.ensure_auto_summary_intent(media_id)
        application.request_summary(media_id)
        lease = store.claim_work("summary-failure-worker")
        assert lease is not None
        assert lease["media_id"] == media_id
        assert lease["kind"] == "analysis_generate"
        store.fail_work(
            "summary-failure-worker",
            str(lease["lease_id"]),
            error_code="analysis_failed",
            message=f"{video_id} failed",
            retryable=retryable,
        )
        return media_id

    store.register_worker(
        "summary-failure-worker",
        [TEST_ANALYSIS_CAPABILITY],
        software_version="test-worker-1.0",
        model_revisions={TEST_ANALYSIS_CAPABILITY: TEST_ANALYSIS_MODEL},
        slots={TEST_ANALYSIS_CAPABILITY: 1},
    )
    permanent_id = failed_summary("permanent-summary", retryable=False)
    retryable_id = failed_summary("retryable-summary", retryable=True)

    assert store.actionable_auto_summary_media_ids(100) == [retryable_id]
    retryable_failure = store.media_detail(retryable_id)
    assert retryable_failure["media"]["retry_available"] is True
    assert retryable_failure["media"]["retry_target"] is None
    state.reconcile_auto_summaries()

    permanent = store.media_detail(permanent_id)
    retryable = store.media_detail(retryable_id)
    assert next(
        target["status"]
        for target in permanent["targets"]
        if target["kind"] == "summarize"
    ) == "failed"
    assert permanent["media"]["inbox_status"] == "needs_attention"
    assert permanent["media"]["retry_available"] is False
    assert permanent["media"]["retry_target"] is None
    assert next(
        target["status"]
        for target in retryable["targets"]
        if target["kind"] == "summarize"
    ) == "queued"
    assert retryable["media"]["retry_available"] is False
    assert retryable["media"]["retry_target"] is None

    manually_retried = application.request_summary(permanent_id)
    assert manually_retried.target["status"] == "queued"
    assert manually_retried.reused is False
    permanent = store.media_detail(permanent_id)
    assert next(
        target["status"]
        for target in permanent["targets"]
        if target["kind"] == "summarize"
    ) == "queued"


def test_summary_attention_survives_later_transcribe_requeue_and_completion(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    store = MediaStore(tmp_path / "workspace")
    worker_id = "cross-target-worker"
    store.register_worker(
        worker_id,
        ["transcribe", TEST_ANALYSIS_CAPABILITY],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-asr", TEST_ANALYSIS_CAPABILITY: TEST_ANALYSIS_MODEL},
        slots={"transcribe": 1, TEST_ANALYSIS_CAPABILITY: 1},
    )
    media, _, _ = store.get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=cross-target-attention"
    )
    media_id = str(media["media_id"])
    transcribe = store.claim_work(worker_id)
    assert transcribe is not None
    store.complete_transcribe(
        worker_id,
        str(transcribe["lease_id"]),
        "Initial transcript.",
        "1\n00:00:00,000 --> 00:00:01,000\nInitial transcript.\n",
        media_duration_seconds=1,
    )
    store.request_summary(
        media_id,
        load_analysis_templates(base_dir),
        provider_spec=TEST_ANALYSIS_SPEC,
        classification_provider_spec=TEST_ANALYSIS_SPEC,
    )
    summary = store.claim_work(worker_id)
    assert summary is not None
    assert summary["kind"] == "analysis_route"
    store.complete_analysis_route(
        worker_id,
        str(summary["lease_id"]),
        "04",
        execution_ms=1,
    )
    summary = store.claim_work(worker_id)
    assert summary is not None
    assert summary["kind"] == "analysis_generate"
    failed = store.fail_work(
        worker_id,
        str(summary["lease_id"]),
        error_code="analysis_failed",
        message="permanent summary failure",
        retryable=False,
    )
    assert failed["media"]["retry_target"] == "summarize"

    requeued, reused = store.retry_media(
        media_id,
        resolution={"force_local_asr": True},
    )

    assert reused is False
    assert requeued["media"]["target_statuses"] == {
        "transcribe": "queued",
        "classify": "completed",
        "summarize": "failed",
    }
    assert requeued["media"]["inbox_status"] == "needs_attention"
    assert (
        requeued["media"]["attention"]["message"]
        == "摘要服务出错"
    )
    assert requeued["media"]["retry_target"] == "summarize"
    assert requeued["media"]["retry_available"] is False

    retranscribe = store.claim_work(worker_id)
    assert retranscribe is not None
    assert retranscribe["kind"] == "transcribe"
    completed = store.complete_transcribe(
        worker_id,
        str(retranscribe["lease_id"]),
        "Replacement transcript.",
        "1\n00:00:00,000 --> 00:00:01,000\nReplacement transcript.\n",
        media_duration_seconds=1,
    )

    assert completed["media"]["target_statuses"] == {
        "transcribe": "completed",
        "classify": "completed",
        "summarize": "failed",
    }
    assert completed["media"]["inbox_status"] == "needs_attention"
    assert (
        completed["media"]["attention"]["message"]
        == "摘要服务出错"
    )
    assert completed["media"]["retry_target"] == "summarize"


def test_transcribe_attention_survives_later_summary_completion(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    store = MediaStore(tmp_path / "workspace")
    worker_id = "reverse-cross-target-worker"
    store.register_worker(
        worker_id,
        ["transcribe", TEST_ANALYSIS_CAPABILITY],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-asr", TEST_ANALYSIS_CAPABILITY: TEST_ANALYSIS_MODEL},
        slots={"transcribe": 1, TEST_ANALYSIS_CAPABILITY: 1},
    )
    media, _, _ = store.get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=reverse-cross-target-attention"
    )
    media_id = str(media["media_id"])
    transcribe = store.claim_work(worker_id)
    assert transcribe is not None
    store.complete_transcribe(
        worker_id,
        str(transcribe["lease_id"]),
        "Initial transcript for summary.",
        "1\n00:00:00,000 --> 00:00:04,000\nInitial transcript for summary.\n",
        media_duration_seconds=4,
    )
    store.request_summary(
        media_id,
        load_analysis_templates(base_dir),
        provider_spec=TEST_ANALYSIS_SPEC,
        classification_provider_spec=TEST_ANALYSIS_SPEC,
    )
    store.retry_media(media_id, resolution={"force_local_asr": True})

    retranscribe = store.claim_work(worker_id)
    assert retranscribe is not None
    assert retranscribe["kind"] == "transcribe"
    failed = store.fail_work(
        worker_id,
        str(retranscribe["lease_id"]),
        error_code="unrecoverable",
        message="permanent transcribe failure",
        retryable=False,
    )
    assert failed["media"]["retry_target"] == "transcribe"

    route = store.claim_work(worker_id)
    assert route is not None
    assert route["kind"] == "analysis_route"
    store.complete_analysis_route(
        worker_id,
        str(route["lease_id"]),
        "04",
        execution_ms=1,
    )
    generation = store.claim_work(worker_id)
    assert generation is not None
    assert generation["kind"] == "analysis_generate"
    completed = store.complete_analysis_generation(
        worker_id,
        str(generation["lease_id"]),
        valid_summary(),
        execution_ms=1,
    )

    assert completed["media"]["target_statuses"] == {
        "transcribe": "failed",
        "classify": "completed",
        "summarize": "completed",
    }
    assert completed["media"]["inbox_status"] == "needs_attention"
    assert (
        completed["media"]["attention"]["message"]
        == "处理出错，无法自动重试"
    )
    assert completed["media"]["retry_target"] == "transcribe"
    assert completed["media"]["retry_available"] is False


def test_generation_failure_is_not_current_after_summary_retry(
    tmp_path: Path,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    store = MediaStore(tmp_path / "workspace")
    worker_id = "generation-retry-worker"
    store.register_worker(
        worker_id,
        ["transcribe", TEST_ANALYSIS_CAPABILITY],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-asr", TEST_ANALYSIS_CAPABILITY: TEST_ANALYSIS_MODEL},
        slots={"transcribe": 1, TEST_ANALYSIS_CAPABILITY: 1},
    )
    media, _, _ = store.get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=generation-retry-current-run"
    )
    media_id = str(media["media_id"])
    transcribe = store.claim_work(worker_id)
    assert transcribe is not None
    store.complete_transcribe(
        worker_id,
        str(transcribe["lease_id"]),
        "Generation retry transcript.",
        "1\n00:00:00,000 --> 00:00:01,000\nGeneration retry transcript.\n",
        media_duration_seconds=1,
    )
    store.ensure_auto_summary_intent(media_id)
    application = HubApplication(base_dir, load_config(base_dir), store)
    application.request_summary(media_id)
    generation = store.claim_work(worker_id)
    assert generation is not None
    assert generation["kind"] == "analysis_generate"
    failed = store.fail_work(
        worker_id,
        str(generation["lease_id"]),
        error_code="analysis_failed",
        message="old generation failure",
        retryable=False,
    )
    assert failed["media"]["retry_target"] is None

    result = application.request_summary(media_id)
    retried = store.media_detail(media_id)

    assert result.reused is False
    assert result.target["status"] == "queued"
    assert retried["media"]["attention"] is None
    assert retried["media"]["retry_target"] is None
    assert not any(
        stage["status"] == "failed" and stage["kind"] == "analysis_generate"
        for stage in retried["stages"]
    )
    assert any(
        event["status"] == "failed"
        and event["kind"] == "analysis_generate"
        and event["error_message"] == "摘要服务出错"
        for event in retried["stage_history"]
    )
    assert store.unresolved_auto_summary_intents()[0]["status"] == "queued"


def test_watchlater_api_uses_media_worker_pipeline(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(rss_module, "fetch_feed_xml", lambda _url: RSSHUB_SAMPLE.encode("utf-8"))
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        """
[analysis.automation]
classification_enabled = true
summary_enabled = true

[analysis.classification]
platform = "local_api"
provider = "test_api"
model = "test-analysis-model"

[analysis.summary]
platform = "local_api"
provider = "test_api"
model = "test-analysis-model"
""",
    )

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(
            host,
            port,
            "/api/watchlater/refresh",
            {
                "platform": "bilibili",
                "limit": 1,
            },
        )
        assert status == 202
        assert payload["accepted_count"] == 1
        platform_result = payload["platforms"]["bilibili"]
        assert len(platform_result["media_ids"]) == 1
        assert len(platform_result["media"]) == 1
        media_id = str(platform_result["media_ids"][0])

        status, media_detail = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert media_detail["media"]["target_statuses"] == {
            "transcribe": "queued",
            "classify": "not_requested",
            "summarize": "waiting_transcript",
        }
        assert any(
            discovery["kind"] == "watchlater"
            for discovery in media_detail["media"]["discoveries"]
        )

        status, _ = post_json(
            host,
            port,
            "/api/workers/register",
            worker_descriptor(
                "watchlater-worker",
                capabilities=["transcribe", "analysis"],
            ),
        )
        assert status == 200

        status, claimed = post_json(
            host, port, "/api/workers/watchlater-worker/leases/claim", {}
        )
        assert status == 200
        transcribe = claimed["lease"]
        assert transcribe["kind"] == "transcribe"
        assert transcribe["media_id"] == media_id
        status, completed_transcript = post_json(
            host,
            port,
            f"/api/workers/watchlater-worker/leases/{transcribe['lease_id']}/complete",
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
        assert (
            completed_transcript["media"]["target_statuses"]["summarize"]
            == "queued"
        )

        status, claimed = post_json(
            host, port, "/api/workers/watchlater-worker/leases/claim", {}
        )
        assert status == 200
        generation = claimed["lease"]
        assert generation["kind"] == "analysis_generate"
        status, _ = post_json(
            host,
            port,
            f"/api/workers/watchlater-worker/leases/{generation['lease_id']}/fail",
            {
                "error_code": "analysis_failed",
                "message": "permanent summary failure",
                "retryable": False,
            },
        )
        assert status == 200

        status, summary_status = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        assert len(summary_status["summary_intents"]) == 1
        failed_intent = summary_status["summary_intents"][0]
        assert failed_intent["media_id"] == media_id
        assert failed_intent["status"] == "failed"
        assert failed_intent["retryable"] is False
        assert failed_intent["needs_attention"] is True

        status, manually_retried = post_json(
            host,
            port,
            f"/api/media/{media_id}/summarize",
            {},
        )
        assert status == 202
        assert manually_retried["target"]["status"] == "queued"

        status, retried_status = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        assert retried_status["summary_intents"] == [
            {
                "media_id": media_id,
                "summary_kind": "retelling",
                "created_at": retried_status["summary_intents"][0]["created_at"],
                "updated_at": retried_status["summary_intents"][0]["updated_at"],
                "status": "queued",
                "error_message": None,
                "attention_reason": None,
                "retryable": None,
                "needs_attention": False,
            }
        ]

        status, claimed = post_json(
            host, port, "/api/workers/watchlater-worker/leases/claim", {}
        )
        assert status == 200
        generation = claimed["lease"]
        assert generation["kind"] == "analysis_generate"
        analysis_result = {"markdown": "自动转述摘要【00:00】。"}
        status, completed = post_json(
            host,
            port,
            f"/api/workers/watchlater-worker/leases/{generation['lease_id']}/complete",
            {"analysis_result": analysis_result, "execution_ms": 1},
        )
        assert status == 200
        assert completed["summaries"][-1]["summary_kind"] == "retelling"
        assert completed["classifications"] == []
        assert completed["summaries"][-1]["summary"] == analysis_result["markdown"]
        assert "claims" not in completed["summaries"][-1]

        status, final_status = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        assert final_status["summary_intents"] == []
        assert [
            item["media_id"]
            for item in MediaStore(workspace).list_auto_summary_intents()
        ] == [media_id]


def test_settings_api_rejects_invalid_takeover_date(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(
            host,
            port,
            "/api/settings",
            {"watchlater": {"youtube": {"filters": {"since": "2026-02-30"}}}},
        )
    assert status == 400
    assert "valid YYYY-MM-DD" in str(payload["detail"])


def test_public_hub_bilibili_rsshub_refresh_is_idempotent_across_restart(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = analysis_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    monkeypatch.setattr(
        rss_module,
        "fetch_feed_xml",
        lambda _url: RSSHUB_SAMPLE.encode("utf-8"),
    )
    request = {"platform": "bilibili", "limit": 20}

    with running_server(base_dir, workspace) as (host, port):
        status, first = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert first["accepted_count"] == 3
        first_media_ids = set(first["platforms"]["bilibili"]["media_ids"])
        assert len(first_media_ids) == 3

        status, repeated = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert repeated["accepted_count"] == 0
        status, first_inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert {item["media_id"] for item in first_inbox["media"]} == first_media_ids
        first_discovery_ids = {}
        for media_id in first_media_ids:
            status, detail = get_json(host, port, f"/api/media/{media_id}")
            assert status == 200
            watchlater_discoveries = [
                discovery
                for discovery in detail["media"]["discoveries"]
                if discovery["kind"] == "watchlater"
            ]
            assert len(watchlater_discoveries) == 1
            first_discovery_ids[media_id] = watchlater_discoveries[0]["id"]
            assert [target["kind"] for target in detail["targets"]] == [
                "transcribe"
            ]

    with running_server(base_dir, workspace) as (host, port):
        status, restarted = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert restarted["accepted_count"] == 0
        status, restarted_inbox = get_json(host, port, "/api/media")
        assert status == 200
        assert {
            item["media_id"] for item in restarted_inbox["media"]
        } == first_media_ids
        for media_id in first_media_ids:
            status, detail = get_json(host, port, f"/api/media/{media_id}")
            assert status == 200
            watchlater_discoveries = [
                discovery
                for discovery in detail["media"]["discoveries"]
                if discovery["kind"] == "watchlater"
            ]
            assert len(watchlater_discoveries) == 1
            assert watchlater_discoveries[0]["id"] == first_discovery_ids[media_id]
            assert [target["kind"] for target in detail["targets"]] == [
                "transcribe"
            ]
        status, persisted_status = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        assert persisted_status["platforms"]["bilibili"]["seen_count"] == 3
        assert persisted_status["summary_intents"] == []

    store = MediaStore(workspace)
    assert store.list_auto_summary_intents() == []
    state = watchlater.WatchLaterStateStore(workspace).load()["platforms"][
        "bilibili"
    ]
    assert state["seen_count"] == 3
    assert state["cursor"]["seen_count"] == 3


@pytest.mark.parametrize(
    ("resolved_upload_date", "resolved_accepted", "resolved_before_since"),
    [
        ("20260629", 0, 1),
        ("20260702", 1, 0),
    ],
)
def test_public_hub_youtube_takeover_waits_for_missing_date_across_restart(
    tmp_path: Path,
    monkeypatch,
    resolved_upload_date: str,
    resolved_accepted: int,
    resolved_before_since: int,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        '\n[watchlater.youtube.filters]\nsince = "2026-07-01"\n',
    )
    entries = [
        {"id": "initial-old", "title": "Initial old", "upload_date": "20260630"},
        {"id": "initial-new", "title": "Initial new", "upload_date": "20260701"},
        {"id": "initial-unknown", "title": "Initial unknown"},
    ]

    def controlled_ytdlp(*_args, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"entries": list(entries)}),
            stderr="",
        )

    monkeypatch.setattr(watchlater.subprocess, "run", controlled_ytdlp)
    request = {"platform": "youtube", "limit": 20}
    with running_server(base_dir, workspace) as (host, port):
        status, first = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert first["accepted_count"] == 1
        assert first["platforms"]["youtube"]["time_filter"]["before_since_count"] == 1
        status, waiting = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        waiting_platform = waiting["platforms"]["youtube"]
        assert waiting_platform["initialized_at"] is None
        assert waiting_platform["takeover_date"] is None
        assert waiting_platform["cursor"] is None
        assert waiting_platform["seen_count"] == 2

    unresolved = entries.pop(2)
    with running_server(base_dir, workspace) as (host, port):
        status, missing = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert missing["accepted_count"] == 0
        status, still_waiting = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        still_waiting_platform = still_waiting["platforms"]["youtube"]
        assert still_waiting_platform["initialized_at"] is None
        assert still_waiting_platform["takeover_date"] is None
        assert still_waiting_platform["cursor"] is None

    unresolved["upload_date"] = resolved_upload_date
    entries.append(unresolved)
    with running_server(base_dir, workspace) as (host, port):
        status, resolved = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert resolved["accepted_count"] == resolved_accepted
        assert resolved["platforms"]["youtube"]["initial_sync"] is True
        assert (
            resolved["platforms"]["youtube"]["time_filter"]["before_since_count"]
            == resolved_before_since
        )
        status, established = get_json(host, port, "/api/watchlater/status")
        assert status == 200
        established_platform = established["platforms"]["youtube"]
        assert established_platform["initialized_at"]
        assert established_platform["takeover_date"] == "2026-07-01"
        assert established_platform["cursor"]["seen_count"] == 3

    entries.insert(
        0,
        {"id": "old-added-later", "title": "Old added later", "upload_date": "20150101"},
    )
    with running_server(base_dir, workspace) as (host, port):
        status, after_restart = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert after_restart["accepted_count"] == 1
        status, duplicate = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert duplicate["accepted_count"] == 0

    state = watchlater.WatchLaterStateStore(workspace).load()["platforms"]["youtube"]
    assert state["takeover_date"] == "2026-07-01"
    assert set(
        watchlater.WatchLaterStateStore(workspace).entry_projection("youtube")[
            "seen_ids"
        ]
    ) == {
        "youtube:initial-old",
        "youtube:initial-new",
        "youtube:initial-unknown",
        "youtube:old-added-later",
    }


def test_takeover_archives_metadata_pending_only_after_two_complete_absent_scans(
    tmp_path: Path, monkeypatch
) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    workspace = tmp_path / "workspace"
    _write_watchlater_config(
        base_dir,
        workspace,
        '\n[watchlater.youtube.filters]\nsince = "2026-07-01"\n',
    )
    cfg = load_config(base_dir)
    missing = {
        "id": "youtube:removed-before-metadata",
        "title": "Removed before metadata",
        "link": "https://www.youtube.com/watch?v=removed-before-metadata",
        "published_at": None,
    }
    feed = [missing]
    monkeypatch.setattr(
        watchlater,
        "collect_youtube_entries",
        lambda _cfg, start=0, limit=None: list(feed)[
            start : start + limit if limit else None
        ],
    )
    accepted: list[str] = []

    def ingest(url: str, *_args) -> tuple[str, str, bool]:
        accepted.append(url)
        return f"media-{len(accepted)}", "queued", False

    first = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        limit=20,
        ingest_media=ingest,
    )
    assert first["accepted_count"] == 0
    feed.clear()

    temporarily_missing = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        limit=20,
        ingest_media=ingest,
    )
    waiting = watchlater.status_payload(workspace, cfg)["platforms"]["youtube"]
    assert temporarily_missing["accepted_count"] == 0
    assert waiting["initialized_at"] is None
    assert waiting["pending_metadata_count"] == 1

    watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        limit=20,
        ingest_media=ingest,
    )
    established = watchlater.status_payload(workspace, cfg)["platforms"]["youtube"]
    assert established["initialized_at"]
    assert established["pending_metadata_count"] == 0
    assert established["source_unavailable_count"] == 1
    audit = watchlater.WatchLaterStateStore(workspace).entry_projection("youtube")
    assert audit["source_unavailable_ids"] == ["youtube:removed-before-metadata"]
    assert audit["resolution_reason_by_id"] == {
        "youtube:removed-before-metadata": "source_unavailable"
    }
    assert audit["resolved_at_by_id"]["youtube:removed-before-metadata"]

    missing["published_at"] = "2026-06-01T00:00:00+00:00"
    feed.append(missing)
    after_takeover = watchlater.refresh(
        workspace_dir=workspace,
        config=cfg,
        platform="youtube",
        limit=20,
        ingest_media=ingest,
    )
    assert after_takeover["accepted_count"] == 1
    assert accepted == [missing["link"]]


def test_watchlater_ignore_current_marks_baseline_without_media(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)
    feed = [
        {
            "id": "youtube:baseline",
            "title": "Baseline Video",
            "link": "https://www.youtube.com/watch?v=baseline",
        }
    ]
    monkeypatch.setattr(
        watchlater,
        "collect_youtube_entries",
        lambda _cfg, start=0, limit=None: feed[start : start + limit if limit else None],
    )

    request = {"platform": "youtube", "limit": 1}
    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(host, port, "/api/watchlater/ignore-current", {"platform": "youtube"})
        assert status == 202
        assert payload["ignored_count"] == 1

        status, payload = post_json(host, port, "/api/watchlater/refresh", request)
        assert status == 202
        assert payload["accepted_count"] == 0
        assert payload["platforms"]["youtube"]["skipped_items"] == []

    watchlater.WatchLaterStateStore(workspace).load()
    projection = watchlater.WatchLaterStateStore(workspace).entry_projection("youtube")
    assert "youtube:baseline" in projection["ignored_ids"]
    assert projection["first_seen_at_by_id"]["youtube:baseline"]


def test_watchlater_refresh_rejects_per_request_processing_overrides(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _write_watchlater_config(base_dir, workspace)

    with running_server(base_dir, workspace) as (host, port):
        status, payload = post_json(
            host,
            port,
            "/api/watchlater/refresh",
            {"platform": "youtube", "asr": "fake"},
        )

    assert status == 400
    assert payload["error"] == "bad_request"
    assert "unsupported Watch Later fields: asr" in payload["detail"]
