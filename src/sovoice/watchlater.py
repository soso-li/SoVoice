from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from typing import Any, Callable
from uuid import uuid4

from . import rss as rss_module
from .config import AppConfig
from .download.urls import (
    extract_url_from_text,
    is_supported_remote_media_url,
    looks_like_http_url,
    normalize_media_url,
)
from .download.providers.ytdlp import ytdlp_command, ytdlp_po_token_config_args
from .media_workflow import MediaStore
from .sqlite_connection import connect_sqlite


PLATFORMS = ("youtube", "bilibili")
IngestMedia = Callable[[str, dict[str, Any], str], tuple[str, str, bool]]
BackfillThumbnail = Callable[[str, str], bool]


def utc_iso(value: datetime | None = None) -> str:
    dt = value or datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_since(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        raise ValueError("takeover date must use YYYY-MM-DD")
    try:
        dt = datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("takeover date must be a valid YYYY-MM-DD date") from exc
    return dt.replace(tzinfo=UTC)


def validate_takeover_date(value: Any) -> str:
    text = str(value or "").strip()
    parse_since(text)
    return text


def _json_object(value: object) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def platform_enabled(config: AppConfig, platform: str) -> bool:
    if not config.watchlater.enabled:
        return False
    if platform == "youtube":
        return bool(config.watchlater.youtube.enabled)
    if platform == "bilibili":
        return bool(config.watchlater.bilibili.enabled)
    return False


def due(state: dict[str, Any], config: AppConfig, platform: str, *, now: datetime | None = None) -> bool:
    checked_at = parse_iso(_platform_state(state, platform).get("last_checked_at"))
    if checked_at is None:
        return True
    ttl = max(1, int(config.watchlater.ttl_minutes or 15))
    return (now or datetime.now(UTC)) >= checked_at + timedelta(minutes=ttl)


class WatchLaterStateStore:
    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = workspace_dir
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.database_path = self.workspace_dir / "media.sqlite3"
        self._ensure_schema()

    def load(self) -> dict[str, Any]:
        state = _empty_state()
        with self._connect() as connection:
            platform_rows = connection.execute(
                "SELECT * FROM watchlater_platform_state"
            ).fetchall()
            count_rows = connection.execute(
                "SELECT platform, "
                "SUM(CASE WHEN status = 'seen' THEN 1 ELSE 0 END) AS seen_count, "
                "SUM(CASE WHEN status = 'ignored' THEN 1 ELSE 0 END) AS ignored_count, "
                "SUM(CASE WHEN status = 'pending_metadata' THEN 1 ELSE 0 END) "
                "AS pending_metadata_count, "
                "SUM(CASE WHEN status = 'source_unavailable' THEN 1 ELSE 0 END) "
                "AS source_unavailable_count "
                "FROM watchlater_entries GROUP BY platform"
            ).fetchall()
        for row in platform_rows:
            platform = str(row["platform"])
            if platform not in PLATFORMS:
                continue
            slot = _platform_state(state, platform)
            slot.update(
                {
                    "initialized_at": row["initialized_at"],
                    "takeover_date": row["takeover_date"],
                    "cursor": _json_object(row["cursor_json"]),
                    "_scan_cursor": _json_object(row["scan_cursor_json"]),
                    "last_checked_at": row["last_checked_at"],
                    "last_error": row["last_error"],
                    "last_result": _json_object(row["last_result_json"]),
                }
            )
        for row in count_rows:
            platform = str(row["platform"])
            if platform not in PLATFORMS:
                continue
            _platform_state(state, platform).update(
                {
                    "seen_count": int(row["seen_count"] or 0),
                    "ignored_count": int(row["ignored_count"] or 0),
                    "pending_metadata_count": int(
                        row["pending_metadata_count"] or 0
                    ),
                    "source_unavailable_count": int(
                        row["source_unavailable_count"] or 0
                    ),
                }
            )
        return state

    def ensure_entry(self, platform: str, entry_id: str) -> dict[str, Any]:
        return self.ensure_entries(platform, [entry_id])[entry_id]

    def ensure_entries(
        self, platform: str, entry_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        normalized_ids = list(
            dict.fromkeys(str(entry_id).strip() for entry_id in entry_ids)
        )
        normalized_ids = [entry_id for entry_id in normalized_ids if entry_id]
        if not normalized_ids:
            return {}
        now = utc_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                "INSERT OR IGNORE INTO watchlater_entries("
                "platform, entry_id, status, first_seen_at"
                ") VALUES (?, ?, 'pending', ?)",
                [(platform, entry_id, now) for entry_id in normalized_ids],
            )
            placeholders = ",".join("?" for _ in normalized_ids)
            rows = connection.execute(
                f"""
                SELECT entry_id, status, first_seen_at, ignored_at
                FROM watchlater_entries
                WHERE platform = ? AND entry_id IN ({placeholders})
                """,
                (platform, *normalized_ids),
            ).fetchall()
        return {str(row["entry_id"]): dict(row) for row in rows}

    def mark_seen(self, platform: str, entry_id: str) -> dict[str, Any]:
        now = utc_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT OR IGNORE INTO watchlater_entries(
                    platform, entry_id, status, first_seen_at
                ) VALUES (?, ?, 'pending', ?)
                """,
                (platform, entry_id, now),
            )
            connection.execute(
                "UPDATE watchlater_entries SET status = 'seen', ignored_at = NULL "
                "WHERE platform = ? AND entry_id = ? AND status != 'ignored'",
                (platform, entry_id),
            )
            row = connection.execute(
                "SELECT entry_id, status, first_seen_at, ignored_at "
                "FROM watchlater_entries WHERE platform = ? AND entry_id = ?",
                (platform, entry_id),
            ).fetchone()
        return dict(row)

    def mark_pending_metadata(self, platform: str, entry_id: str) -> None:
        self.update_entry_statuses(platform, {entry_id: "pending_metadata"})

    def mark_classified_pending(self, platform: str, entry_id: str) -> None:
        self.update_entry_statuses(platform, {entry_id: "pending"})

    def update_entry_statuses(
        self, platform: str, statuses: dict[str, str]
    ) -> None:
        if not statuses:
            return
        allowed = {"pending", "pending_metadata", "seen"}
        if any(status not in allowed for status in statuses.values()):
            raise ValueError("invalid Watch Later entry status")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for entry_id, status in statuses.items():
                if status == "seen":
                    connection.execute(
                        "UPDATE watchlater_entries "
                        "SET status = 'seen', ignored_at = NULL "
                        "WHERE platform = ? AND entry_id = ? AND status != 'ignored'",
                        (platform, entry_id),
                    )
                elif status == "pending_metadata":
                    connection.execute(
                        "UPDATE watchlater_entries SET status = 'pending_metadata' "
                        "WHERE platform = ? AND entry_id = ? "
                        "AND status IN ('pending', 'pending_metadata')",
                        (platform, entry_id),
                    )
                else:
                    connection.execute(
                        "UPDATE watchlater_entries SET status = 'pending' "
                        "WHERE platform = ? AND entry_id = ? "
                        "AND status IN ('pending', 'pending_metadata')",
                        (platform, entry_id),
                    )

    def has_pending_metadata(self, platform: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM watchlater_entries "
                "WHERE platform = ? AND status = 'pending_metadata' LIMIT 1",
                (platform,),
            ).fetchone()
        return row is not None

    def record_pending_metadata_seen(
        self, platform: str, entry_ids: list[str], scan_id: str
    ) -> None:
        if not entry_ids:
            return
        placeholders = ",".join("?" for _ in entry_ids)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE watchlater_entries SET metadata_last_seen_scan = ?, "
                f"metadata_absent_scans = 0 WHERE platform = ? "
                f"AND entry_id IN ({placeholders}) AND status = 'pending_metadata'",
                (scan_id, platform, *entry_ids),
            )

    def finish_metadata_scan(self, platform: str, scan_id: str) -> None:
        now = utc_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE watchlater_entries SET metadata_absent_scans = "
                "metadata_absent_scans + 1 WHERE platform = ? "
                "AND status = 'pending_metadata' "
                "AND COALESCE(metadata_last_seen_scan, '') != ?",
                (platform, scan_id),
            )
            connection.execute(
                "UPDATE watchlater_entries SET status = 'source_unavailable', "
                "resolved_at = ?, resolution_reason = 'source_unavailable' "
                "WHERE platform = ? AND status = 'pending_metadata' "
                "AND metadata_absent_scans >= 2",
                (now, platform),
            )

    def count_entries(self, platform: str, *, status: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM watchlater_entries "
                "WHERE platform = ? AND status = ?",
                (platform, status),
            ).fetchone()
        return int(row["count"] or 0)

    def establish_ignored_baseline(
        self,
        platform: str,
        entry_ids: list[str],
        slot: dict[str, Any],
        *,
        takeover_date: str,
    ) -> int:
        now = utc_iso()
        normalized_ids = list(
            dict.fromkeys(str(entry_id).strip() for entry_id in entry_ids)
        )
        normalized_ids = [entry_id for entry_id in normalized_ids if entry_id]
        updated_slot = dict(slot)
        newly_ignored = 0
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for entry_id in normalized_ids:
                existing = connection.execute(
                    "SELECT status FROM watchlater_entries "
                    "WHERE platform = ? AND entry_id = ?",
                    (platform, entry_id),
                ).fetchone()
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO watchlater_entries(
                            platform, entry_id, status, first_seen_at, ignored_at
                        ) VALUES (?, ?, 'ignored', ?, ?)
                        """,
                        (platform, entry_id, now, now),
                    )
                    newly_ignored += 1
                    continue
                if str(existing["status"]) != "ignored":
                    newly_ignored += 1
                connection.execute(
                    "UPDATE watchlater_entries "
                    "SET status = 'ignored', ignored_at = COALESCE(ignored_at, ?) "
                    "WHERE platform = ? AND entry_id = ?",
                    (now, platform, entry_id),
                )
            counts = connection.execute(
                "SELECT "
                "SUM(CASE WHEN status = 'seen' THEN 1 ELSE 0 END) AS seen_count, "
                "SUM(CASE WHEN status = 'ignored' THEN 1 ELSE 0 END) AS ignored_count "
                "FROM watchlater_entries WHERE platform = ?",
                (platform,),
            ).fetchone()
            updated_slot["initialized_at"] = slot.get("initialized_at") or now
            updated_slot["takeover_date"] = (
                slot.get("takeover_date")
                if slot.get("initialized_at")
                else takeover_date or None
            )
            updated_slot["cursor"] = {
                "last_entry_id": normalized_ids[0] if normalized_ids else None,
                "observed_count": len(normalized_ids),
                "seen_count": int(counts["seen_count"] or 0),
                "ignored_count": int(counts["ignored_count"] or 0),
                "updated_at": now,
            }
            updated_slot["_scan_cursor"] = None
            self._upsert_platform(connection, platform, updated_slot)
        slot.update(updated_slot)
        return newly_ignored

    def entry_projection(self, platform: str) -> dict[str, Any]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT entry_id, status, first_seen_at, ignored_at, "
                "resolved_at, resolution_reason "
                "FROM watchlater_entries WHERE platform = ? ORDER BY entry_id",
                (platform,),
            ).fetchall()
        projection = {
            "seen_ids": [],
            "ignored_ids": [],
            "source_unavailable_ids": [],
            "first_seen_at_by_id": {},
            "ignored_at_by_id": {},
            "resolved_at_by_id": {},
            "resolution_reason_by_id": {},
        }
        for row in rows:
            _apply_entry_to_projection(projection, row)
        return projection

    def save_platform(self, platform: str, slot: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._upsert_platform(connection, platform, slot)

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        return connection

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS watchlater_platform_state(
                    platform TEXT PRIMARY KEY,
                    initialized_at TEXT,
                    takeover_date TEXT,
                    cursor_json TEXT,
                    scan_cursor_json TEXT,
                    last_checked_at TEXT,
                    last_error TEXT,
                    last_result_json TEXT
                );
                CREATE TABLE IF NOT EXISTS watchlater_entries(
                    platform TEXT NOT NULL,
                    entry_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    ignored_at TEXT,
                    metadata_last_seen_scan TEXT,
                    metadata_absent_scans INTEGER NOT NULL DEFAULT 0,
                    resolved_at TEXT,
                    resolution_reason TEXT,
                    PRIMARY KEY(platform, entry_id)
                );
                CREATE INDEX IF NOT EXISTS watchlater_entries_platform_status_idx
                ON watchlater_entries(platform, status);
                """
            )

    @staticmethod
    def _upsert_platform(
        connection: sqlite3.Connection, platform: str, slot: dict[str, Any]
    ) -> None:
        connection.execute(
            """
            INSERT INTO watchlater_platform_state(
                platform, initialized_at, takeover_date, cursor_json, scan_cursor_json,
                last_checked_at, last_error, last_result_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform) DO UPDATE SET
                initialized_at=excluded.initialized_at,
                takeover_date=excluded.takeover_date,
                cursor_json=excluded.cursor_json,
                scan_cursor_json=excluded.scan_cursor_json,
                last_checked_at=excluded.last_checked_at,
                last_error=excluded.last_error,
                last_result_json=excluded.last_result_json
            """,
            (
                platform,
                slot.get("initialized_at"),
                slot.get("takeover_date"),
                (
                    json.dumps(slot.get("cursor"), ensure_ascii=False)
                    if slot.get("cursor")
                    else None
                ),
                (
                    json.dumps(slot.get("_scan_cursor"), ensure_ascii=False)
                    if slot.get("_scan_cursor")
                    else None
                ),
                slot.get("last_checked_at"),
                slot.get("last_error"),
                json.dumps(slot.get("last_result"), ensure_ascii=False)
                if slot.get("last_result")
                else None,
            ),
        )

    @staticmethod
    def _upsert_entry(
        connection: sqlite3.Connection,
        platform: str,
        entry_id: str,
        status: str,
        first_seen: dict[str, Any],
        ignored_at: dict[str, Any],
    ) -> None:
        connection.execute(
            """
            INSERT INTO watchlater_entries(platform, entry_id, status, first_seen_at, ignored_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(platform, entry_id) DO UPDATE SET status=excluded.status,
                ignored_at=excluded.ignored_at
            """,
            (
                platform,
                entry_id,
                status,
                str(first_seen.get(entry_id) or utc_iso()),
                ignored_at.get(entry_id),
            ),
        )


def status_payload(workspace_dir: Path, config: AppConfig) -> dict[str, Any]:
    state = WatchLaterStateStore(workspace_dir).load()
    return {
        "enabled": bool(config.watchlater.enabled),
        "ttl_minutes": int(config.watchlater.ttl_minutes or 15),
        "max_new_items_per_refresh": int(config.watchlater.max_new_items_per_refresh or 20),
        "platforms": {
            platform: {
                "enabled": platform_enabled(config, platform),
                "filters": {"since": _platform_since(config, platform)},
                **_public_platform_state(_platform_state(state, platform)),
            }
            for platform in PLATFORMS
        },
    }


def refresh(
    *,
    workspace_dir: Path,
    config: AppConfig,
    platform: str = "all",
    limit: int | None = None,
    ingest_media: IngestMedia,
    backfill_thumbnail: BackfillThumbnail | None = None,
) -> dict[str, Any]:
    selected = _selected_platforms(platform)
    store = WatchLaterStateStore(workspace_dir)
    state = store.load()
    payload = {
        "accepted_count": 0,
        "reused_count": 0,
        "skipped_count": 0,
        "platforms": {},
    }
    for item in selected:
        result = _refresh_platform(
            store=store,
            config=config,
            state=state,
            platform=item,
            limit=limit,
            ingest_media=ingest_media,
            backfill_thumbnail=backfill_thumbnail,
        )
        payload["platforms"][item] = result
        payload["accepted_count"] += int(result.get("accepted_count") or 0)
        payload["reused_count"] += int(result.get("reused_count") or 0)
        payload["skipped_count"] += int(result.get("skipped_count") or 0)
    return payload


def ingest_media_entry(
    *,
    media_store: MediaStore,
    url: str,
    entry: dict[str, Any],
    platform: str,
    automatic_summary_enabled: bool = False,
) -> tuple[str, str, bool]:
    media, target, reused = media_store.get_or_create_transcribe_target(
        url=url,
        metadata={
            "title": str(entry.get("title") or "").strip() or None,
            "published_at": entry.get("published_at"),
            "thumbnail_url": entry.get("thumbnail_url"),
        },
        discovery={
            "kind": "watchlater",
            "id": f"{platform}:{entry.get('id') or url}",
            "label": f"{platform} 稍后再看",
        },
    )
    media_id = str(media["media_id"])
    if automatic_summary_enabled:
        media_store.ensure_auto_summary_intent(media_id)
    return media_id, str(target["status"]), reused


def ignore_current(
    *,
    workspace_dir: Path,
    config: AppConfig,
    platform: str = "all",
) -> dict[str, Any]:
    selected = _selected_platforms(platform)
    store = WatchLaterStateStore(workspace_dir)
    state = store.load()
    payload = {
        "ignored_count": 0,
        "skipped_count": 0,
        "platforms": {},
    }
    for item in selected:
        result = _ignore_current_platform(
            store=store, config=config, state=state, platform=item
        )
        payload["platforms"][item] = result
        payload["ignored_count"] += int(result.get("ignored_count") or 0)
        payload["skipped_count"] += int(result.get("skipped_count") or 0)
    return payload


def collect_youtube_entries(
    config: AppConfig,
    *,
    start: int = 0,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    url = str(config.watchlater.youtube.playlist_url or "").strip()
    if not url:
        raise ValueError("watchlater.youtube.playlist_url is required")
    with ytdlp_po_token_config_args(
        config.download.providers.ytdlp.po_token_env
    ) as po_token_args:
        cmd = _ytdlp_playlist_command(
            config,
            url,
            start=start,
            limit=limit,
            po_token_args=po_token_args,
        )
        proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "yt-dlp failed").strip())
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid yt-dlp JSON: {exc}") from exc
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        video_id = str(entry.get("id") or "").strip()
        raw_url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
        if video_id and (not raw_url or not looks_like_http_url(raw_url)):
            raw_url = f"https://www.youtube.com/watch?v={video_id}"
        link = normalize_media_url(raw_url)
        entry_id = f"youtube:{video_id or link}"
        out.append(
            {
                "id": entry_id,
                "title": str(entry.get("title") or video_id or link),
                "link": link,
                "published_at": _youtube_published_at(entry),
                "source": "youtube_watchlater",
            }
        )
        if limit and len(out) >= limit:
            break
    return out


def collect_bilibili_entries(
    config: AppConfig,
    *,
    start: int = 0,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    feed_url = str(config.watchlater.bilibili.feed_url or "").strip()
    if not feed_url:
        raise ValueError("watchlater.bilibili.feed_url is required")
    feed = rss_module.parse_feed_xml(rss_module.fetch_feed_xml(feed_url))
    entries = [dict(item) for item in feed.get("entries") or [] if isinstance(item, dict)]
    for entry in entries:
        entry["source"] = "bilibili_watchlater"
    end = None if limit is None else start + limit
    return entries[start:end]


def _empty_state() -> dict[str, Any]:
    return {"platforms": {platform: _empty_platform_state() for platform in PLATFORMS}}


def _apply_entry_to_projection(
    projection: dict[str, Any],
    row: sqlite3.Row,
) -> None:
    entry_id = str(row["entry_id"])
    projection["first_seen_at_by_id"][entry_id] = str(row["first_seen_at"])
    if str(row["status"]) == "seen":
        projection["seen_ids"].append(entry_id)
    elif str(row["status"]) == "ignored":
        projection["ignored_ids"].append(entry_id)
        projection["ignored_at_by_id"][entry_id] = str(row["ignored_at"])
    elif str(row["status"]) == "source_unavailable":
        projection["source_unavailable_ids"].append(entry_id)
    if row["resolved_at"]:
        projection["resolved_at_by_id"][entry_id] = str(row["resolved_at"])
    if row["resolution_reason"]:
        projection["resolution_reason_by_id"][entry_id] = str(
            row["resolution_reason"]
        )


def _empty_platform_state() -> dict[str, Any]:
    return {
        "seen_count": 0,
        "ignored_count": 0,
        "pending_metadata_count": 0,
        "source_unavailable_count": 0,
        "initialized_at": None,
        "takeover_date": None,
        "cursor": None,
        "_scan_cursor": None,
        "last_checked_at": None,
        "last_error": None,
        "last_result": None,
    }


def _platform_state(state: dict[str, Any], platform: str) -> dict[str, Any]:
    platforms = state.setdefault("platforms", {})
    slot = platforms.setdefault(platform, _empty_platform_state())
    if not isinstance(slot, dict):
        slot = _empty_platform_state()
        platforms[platform] = slot
    slot.setdefault("seen_count", 0)
    slot.setdefault("ignored_count", 0)
    slot.setdefault("pending_metadata_count", 0)
    slot.setdefault("source_unavailable_count", 0)
    slot.setdefault("last_checked_at", None)
    slot.setdefault("initialized_at", None)
    slot.setdefault("takeover_date", None)
    slot.setdefault("cursor", None)
    slot.setdefault("_scan_cursor", None)
    slot.setdefault("last_error", None)
    slot.setdefault("last_result", None)
    return slot


def _public_platform_state(slot: dict[str, Any]) -> dict[str, Any]:
    return {
        "seen_count": int(slot.get("seen_count") or 0),
        "ignored_count": int(slot.get("ignored_count") or 0),
        "pending_metadata_count": int(slot.get("pending_metadata_count") or 0),
        "source_unavailable_count": int(
            slot.get("source_unavailable_count") or 0
        ),
        "initialized_at": slot.get("initialized_at"),
        "takeover_date": slot.get("takeover_date"),
        "cursor": slot.get("cursor"),
        "last_checked_at": slot.get("last_checked_at"),
        "last_error": slot.get("last_error"),
        "last_result": slot.get("last_result"),
    }


def _selected_platforms(platform: str) -> tuple[str, ...]:
    value = str(platform or "all").strip().lower()
    if value == "all":
        return PLATFORMS
    if value in PLATFORMS:
        return (value,)
    raise ValueError("platform must be all, youtube, or bilibili")


def _refresh_platform(
    *,
    store: WatchLaterStateStore,
    config: AppConfig,
    state: dict[str, Any],
    platform: str,
    limit: int | None,
    ingest_media: IngestMedia,
    backfill_thumbnail: BackfillThumbnail | None,
) -> dict[str, Any]:
    slot = _platform_state(state, platform)
    result = _empty_result(platform)
    try:
        if not platform_enabled(config, platform):
            result["skipped_count"] = 1
            result["skipped_items"].append({"reason": "disabled", "platform": platform})
            return result
        initial_sync = not bool(str(slot.get("initialized_at") or "").strip())
        page_limit = max(1, int(limit or config.watchlater.max_new_items_per_refresh or 20))
        scan_cursor = slot.get("_scan_cursor")
        if not isinstance(scan_cursor, dict):
            scan_cursor = {}
        scan_offset = max(0, int(scan_cursor.get("offset") or 0))
        scan_id = str(scan_cursor.get("scan_id") or uuid4())

        def collect_page(start: int, page_size: int) -> list[dict[str, Any]]:
            return (
                collect_youtube_entries(config, start=start, limit=page_size)
                if platform == "youtube"
                else collect_bilibili_entries(config, start=start, limit=page_size)
            )

        resume_after_id = str(scan_cursor.get("resume_after_id") or "")
        if resume_after_id:
            window_start = max(0, scan_offset - page_limit)
            window_limit = page_limit * 2
            window = collect_page(window_start, window_limit)
            resume_index = next(
                (
                    index
                    for index, entry in enumerate(window)
                    if str(entry.get("id") or entry.get("link") or "")
                    == resume_after_id
                ),
                None,
            )
            if resume_index is None:
                window_start = 0
                window_limit = page_limit
                window = (
                    window[:page_limit]
                    if scan_offset <= page_limit
                    else collect_page(0, page_limit)
                )
                entries = window
                scan_offset = 0
            else:
                entries = window[resume_index + 1 : resume_index + 1 + page_limit]
                scan_offset = window_start + resume_index + 1
        else:
            window_start = scan_offset
            window_limit = page_limit
            window = collect_page(window_start, window_limit)
            entries = window
        if backfill_thumbnail is not None:
            for entry in entries:
                thumbnail_url = str(entry.get("thumbnail_url") or "").strip()
                url = normalize_media_url(
                    extract_url_from_text(
                        str(entry.get("link") or entry.get("id") or "")
                    )
                )
                if (
                    thumbnail_url
                    and looks_like_http_url(url)
                    and is_supported_remote_media_url(url)
                ):
                    backfill_thumbnail(url, thumbnail_url)
        prior_cursor = slot.get("cursor")
        if not isinstance(prior_cursor, dict):
            prior_cursor = {}
        anchor_entry_id = str(
            scan_cursor.get("anchor_entry_id")
            or prior_cursor.get("last_entry_id")
            or ""
        )
        head_entry_id = str(scan_cursor.get("head_entry_id") or "")
        if not head_entry_id and entries:
            head_entry_id = str(entries[0].get("id") or entries[0].get("link") or "")
        anchor_index = next(
            (
                index
                for index, entry in enumerate(entries)
                if str(entry.get("id") or entry.get("link") or "") == anchor_entry_id
            ),
            None,
        )
        scan_complete = anchor_index is not None or (
            len(entries) < page_limit and len(window) < window_limit
        )
        page_entries = entries[:anchor_index] if anchor_index is not None else entries
        _enqueue_entries(
            config,
            store,
            slot,
            platform,
            page_entries,
            result,
            ingest_media,
            limit=page_limit,
            initial_sync=initial_sync,
            scan_id=scan_id,
        )
        if scan_complete:
            if initial_sync:
                store.finish_metadata_scan(platform, scan_id)
            unresolved_metadata = initial_sync and store.has_pending_metadata(platform)
            slot["_scan_cursor"] = None
            if not unresolved_metadata:
                now = utc_iso()
                if initial_sync:
                    slot["initialized_at"] = now
                    slot["takeover_date"] = _platform_since(config, platform) or None
                slot["cursor"] = {
                    "last_entry_id": head_entry_id or prior_cursor.get("last_entry_id"),
                    "observed_count": scan_offset + len(page_entries),
                    "seen_count": store.count_entries(platform, status="seen"),
                    "updated_at": now,
                }
        else:
            last_entry = entries[-1] if entries else {}
            slot["_scan_cursor"] = {
                "offset": scan_offset + len(entries),
                "anchor_entry_id": anchor_entry_id or None,
                "head_entry_id": head_entry_id or None,
                "resume_after_id": str(
                    last_entry.get("id") or last_entry.get("link") or ""
                )
                or None,
                "scan_id": scan_id,
            }
        slot["last_error"] = None
    except Exception as exc:  # noqa: BLE001
        slot["last_error"] = str(exc)
        result["error"] = str(exc)
    finally:
        slot["last_checked_at"] = utc_iso()
        slot["last_result"] = result
        store.save_platform(platform, slot)
    return result


def _ignore_current_platform(
    *,
    store: WatchLaterStateStore,
    config: AppConfig,
    state: dict[str, Any],
    platform: str,
) -> dict[str, Any]:
    slot = _platform_state(state, platform)
    result = _empty_result(platform)
    try:
        if not platform_enabled(config, platform):
            result["skipped_count"] = 1
            result["skipped_items"].append({"reason": "disabled", "platform": platform})
            return result
        entries = (
            collect_youtube_entries(config, limit=None)
            if platform == "youtube"
            else collect_bilibili_entries(config, limit=None)
        )
        entry_ids: list[str] = []
        for entry in entries:
            entry_id = str(entry.get("id") or entry.get("link") or "").strip()
            if not entry_id:
                _skip(result, entry, "missing_id")
                continue
            entry_ids.append(entry_id)
            _skip(result, entry, "ignored_by_user")
        takeover_date = validate_takeover_date(_platform_since(config, platform))
        result["ignored_count"] = store.establish_ignored_baseline(
            platform,
            entry_ids,
            slot,
            takeover_date=takeover_date,
        )
        result["time_filter"]["since"] = takeover_date
        slot["last_error"] = None
    except Exception as exc:  # noqa: BLE001
        slot["last_error"] = str(exc)
        result["error"] = str(exc)
    finally:
        slot["last_checked_at"] = utc_iso()
        slot["last_result"] = result
        store.save_platform(platform, slot)
    return result


def _empty_result(platform: str) -> dict[str, Any]:
    return {
        "platform": platform,
        "accepted_count": 0,
        "reused_count": 0,
        "ignored_count": 0,
        "skipped_count": 0,
        "media_ids": [],
        "media": [],
        "skipped_items": [],
        "initial_sync": False,
        "time_filter": {
            "since": "",
            "basis": "published_at",
            "before_since_count": 0,
        },
    }


def _enqueue_entries(
    config: AppConfig,
    store: WatchLaterStateStore,
    slot: dict[str, Any],
    platform: str,
    entries: list[dict[str, Any]],
    result: dict[str, Any],
    ingest_media: IngestMedia,
    *,
    limit: int | None,
    initial_sync: bool,
    scan_id: str,
) -> None:
    since_text = _platform_since(config, platform) if initial_sync else ""
    since = parse_since(since_text)
    result["initial_sync"] = initial_sync
    result["time_filter"] = {
        "since": since_text,
        "basis": "published_at",
        "before_since_count": 0,
    }
    entry_ids = [
        str(entry.get("id") or entry.get("link") or "").strip()
        for entry in entries
    ]
    current_entries = store.ensure_entries(
        platform, [entry_id for entry_id in entry_ids if entry_id]
    )
    status_updates: dict[str, str] = {}
    pending_metadata_seen: list[str] = []
    handled_ids: set[str] = set()
    for entry in entries:
        entry_id = str(entry.get("id") or entry.get("link") or "").strip()
        if not entry_id:
            _skip(result, entry, "missing_id")
            continue
        if entry_id in handled_ids:
            _skip(result, entry, "duplicate_seen")
            continue
        handled_ids.add(entry_id)
        current = current_entries[entry_id]
        if str(current["status"]) == "ignored":
            result["ignored_count"] += 1
            _skip(result, entry, "ignored_by_user")
            continue
        if str(current["status"]) == "seen":
            _skip(result, entry, "duplicate_seen")
            continue
        if initial_sync and since is not None:
            published_at = parse_iso(entry.get("published_at"))
            if published_at is None:
                status_updates[entry_id] = "pending_metadata"
                pending_metadata_seen.append(entry_id)
                _skip(result, entry, "missing_published_at")
                continue
            if published_at < since:
                status_updates[entry_id] = "seen"
                result["time_filter"]["before_since_count"] += 1
                _skip(result, entry, "before_since")
                continue
            status_updates[entry_id] = "pending"
        if limit is not None and result["accepted_count"] >= max(0, int(limit)):
            _skip(result, entry, "refresh_limit")
            continue
        url = normalize_media_url(extract_url_from_text(str(entry.get("link") or entry_id)))
        if not looks_like_http_url(url) or not is_supported_remote_media_url(url):
            status_updates[entry_id] = "seen"
            _skip(result, entry, "unsupported_url")
            continue
        media_id, status, reused = ingest_media(url, entry, platform)
        status_updates[entry_id] = "seen"
        result["accepted_count"] += 1
        if reused:
            result["reused_count"] += 1
        result["media_ids"].append(media_id)
        result["media"].append(
            {
                "media_id": media_id,
                "status": status,
                "reused": reused,
                "url": url,
                "title": str(entry.get("title") or ""),
            }
        )
    store.update_entry_statuses(platform, status_updates)
    store.record_pending_metadata_seen(platform, pending_metadata_seen, scan_id)


def _platform_since(config: AppConfig, platform: str) -> str:
    if platform == "youtube":
        return str(config.watchlater.youtube.filters.since or "").strip()
    if platform == "bilibili":
        return str(config.watchlater.bilibili.filters.since or "").strip()
    return ""


def _skip(result: dict[str, Any], entry: dict[str, Any], reason: str) -> None:
    result["skipped_count"] += 1
    result["skipped_items"].append(
        {
            "id": str(entry.get("id") or ""),
            "title": str(entry.get("title") or ""),
            "link": str(entry.get("link") or ""),
            "published_at": entry.get("published_at"),
            "reason": reason,
        }
    )


def _youtube_published_at(entry: dict[str, Any]) -> str | None:
    for key in ("release_timestamp", "timestamp"):
        raw = entry.get(key)
        if raw is None:
            continue
        try:
            return utc_iso(datetime.fromtimestamp(float(raw), UTC))
        except (TypeError, ValueError, OSError):
            continue
    for key in ("release_date", "upload_date"):
        raw_date = str(entry.get(key) or "").strip()
        if len(raw_date) == 8 and raw_date.isdigit():
            try:
                return utc_iso(datetime.strptime(raw_date, "%Y%m%d").replace(tzinfo=UTC))
            except ValueError:
                continue
        parsed = parse_iso(raw_date)
        if parsed is not None:
            return utc_iso(parsed)
    return None


def _ytdlp_playlist_command(
    config: AppConfig,
    url: str,
    *,
    start: int,
    limit: int | None,
    po_token_args: list[str] | None = None,
) -> list[str]:
    ytdlp = config.download.providers.ytdlp
    cmd = ytdlp_command() + [
        "--flat-playlist",
        "--dump-single-json",
        "--no-progress",
        "--no-update",
    ]
    if start > 0:
        cmd += ["--playlist-start", str(start + 1)]
    if limit and limit > 0:
        cmd += ["--playlist-end", str(start + limit)]
    if ytdlp.proxy is not None:
        cmd += ["--proxy", str(ytdlp.proxy)]
    if str(ytdlp.remote_components or "").strip():
        cmd += ["--remote-components", str(ytdlp.remote_components).strip()]
    if str(ytdlp.impersonate or "").strip():
        cmd += ["--impersonate", str(ytdlp.impersonate).strip()]
    cookies_file = os.getenv(ytdlp.cookies_env, "").strip()
    if cookies_file:
        cmd += ["--cookies", cookies_file]
    elif str(ytdlp.cookies_from_browser or "").strip():
        cmd += ["--cookies-from-browser", str(ytdlp.cookies_from_browser).strip()]

    extractor_args = [
        "youtubetab:approximate_date",
        str(ytdlp.extractor_args or "").strip(),
    ]
    for arg in extractor_args:
        if arg:
            cmd += ["--extractor-args", arg]
    cmd += po_token_args or []
    cmd.append(url)
    return cmd
