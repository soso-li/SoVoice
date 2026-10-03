from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from .analysis_processing import (
    AnalysisProviderSpec,
    AnalysisTemplate,
    analysis_worker_capability,
    build_generation_prompt,
    build_routing_prompt,
    parse_route_output,
    parse_analysis_worker_capability,
    parse_srt_segments,
    validate_analysis_model_id,
    validate_generation_result,
)
from .work_scheduling import realtime_work_pending
from .download.urls import (
    parse_remote_media,
    resolve_remote_media_url,
)
from .subtitle_timeline import parse_srt_timeline, timeline_is_obviously_incomplete
from .platform_captions import PlatformCaption, validate_platform_caption_submission
from .prompt_presets import DIRECT_SUMMARY_TEMPLATE_IDS
from .request_context import (
    current_correlation_id,
    current_request_id,
    ensure_request_correlation_schema,
    record_resource_correlation,
)
from .sqlite_connection import connect_sqlite
from .strict_http_url import validate_strict_http_url
from .worker_failures import (
    GENERIC_WORKER_FAILURE_MESSAGE,
    public_worker_error_code,
)


_ATTENTION_FAILURE_POLICIES = {
    "authorization_required": ("authorization_required", True),
    "selection_required": ("selection_required", True),
    "conflict": ("conflict", True),
    "source_unavailable": ("source_unavailable", True),
    "no_speech_detected": ("no_speech_detected", False),
    "unrecoverable": ("unrecoverable", False),
}
_PUBLIC_WORKER_FAILURE_MESSAGES = {
    "analysis_failed": "摘要服务出错",
    "authorization_required": "需要补充媒体授权后重试",
    "conflict": "处理发生冲突，需要确认后重试",
    "no_speech_detected": "未检测到可转写语音",
    "selection_required": "需要选择处理方式后重试",
    "source_unavailable": "源媒体暂时不可用",
    "unrecoverable": "处理出错，无法自动重试",
}
_LEASE_DURATION_SECONDS = 60
_WORKER_HEARTBEAT_TIMEOUT_SECONDS = 60
WORKER_PROTOCOL_VERSION = 1
MAX_SOURCE_SUBTITLE_BYTES = 32 * 1024 * 1024
MAX_TRANSCRIPT_BYTES = 32 * 1024 * 1024
MAX_SRT_BYTES = 32 * 1024 * 1024
MAX_ANALYSIS_RESULT_BYTES = 8 * 1024 * 1024
MAX_TRANSCRIPT_METRICS_BYTES = 256 * 1024
AUTOMATIC_SUMMARY_RECOVERY_BATCH_SIZE = 100
SUMMARY_RESULT_IDENTITIES_MIGRATION = "summary-result-identities-v1"
SUMMARY_MARKDOWN_ONLY_MIGRATION = "summary-markdown-only-v1"
_SUMMARY_VERSION_FILE_RE = re.compile(r"^\d{4,}\.(?:json|md)$")
_SUMMARY_TEMP_FILE_RE = re.compile(r"^\..+\.[0-9a-f]{32}\.tmp$")
_SUMMARY_QUARANTINE_FILE_RE = re.compile(
    r"^\..+\.[0-9a-f]{32}\.summary-quarantine$"
)
_SUMMARY_KINDS = frozenset({"legacy", "retelling", "standard", "chapter"})
_STAGE_STATUS_TRANSITIONS = {
    "waiting_transcript": frozenset(
        {
            "waiting_transcript",
            "waiting_classification",
            "queued",
            "failed",
        }
    ),
    "waiting_classification": frozenset(
        {
            "waiting_transcript",
            "waiting_classification",
            "queued",
            "failed",
        }
    ),
    "queued": frozenset(
        {
            "queued",
            "processing",
            "leased",
            "failed",
        }
    ),
    "processing": frozenset(
        {
            "queued",
            "processing",
            "leased",
            "completed",
            "failed",
        }
    ),
    "leased": frozenset(
        {
            "processing",
            "queued",
            "leased",
            "completed",
            "failed",
        }
    ),
    "failed": frozenset(
        {
            "waiting_transcript",
            "waiting_classification",
            "queued",
            "failed",
            "completed",
        }
    ),
    "completed": frozenset({"queued", "completed"}),
}


class LeaseConflictError(RuntimeError):
    pass


class ArtifactIntegrityError(RuntimeError):
    pass


class WorkerCapabilityError(RuntimeError):
    pass


@dataclass(frozen=True)
class _AnalysisLeaseSnapshot:
    stage_id: str
    target_id: str
    media_id: str
    kind: str
    run_id: str
    lease_id: str
    worker_id: str
    leased_at: str
    expires_at: str
    input_fingerprint: tuple[Any, ...]

    @property
    def lease_identity(self) -> tuple[str, ...]:
        return (
            self.stage_id,
            self.target_id,
            self.media_id,
            self.kind,
            self.run_id,
            self.lease_id,
            self.worker_id,
            self.leased_at,
        )


@dataclass(frozen=True)
class _GenerationCompletionContext:
    snapshot: _AnalysisLeaseSnapshot
    provider: str
    capability: str
    transcript_version_id: str
    content_type: str
    template_id: str
    template_version: str
    route_model: str
    route_worker_id: str
    generation_model: str
    classification_version_id: str | None
    summary_kind: str


class MediaStore:
    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = workspace_dir
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.database_path = workspace_dir / "media.sqlite3"
        self._ensure_schema()
        self._recover_media_deletions()
        self._recover_summary_publish_files()
        self._activate_ready_waiting_summaries()

    def get_or_create_transcribe_target(
        self,
        url: str,
        *,
        metadata: dict[str, Any] | None = None,
        discovery: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        identity = parse_remote_media(resolve_remote_media_url(url))
        if identity is None:
            raise ValueError("only YouTube and Bilibili media URLs are supported")
        normalized_metadata = normalize_media_metadata(metadata)
        normalized_discovery = _normalize_discovery(discovery)
        initial_status = "queued"
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT media_id
                FROM media_entries
                WHERE platform = ? AND content_id = ?
                """,
                (identity.platform, identity.content_id),
            ).fetchone()
            if existing is not None:
                media_id = str(existing["media_id"])
                record_resource_correlation(connection, "media", media_id, now)
                metadata_updated = _merge_media_metadata(
                    connection,
                    media_id=media_id,
                    metadata=normalized_metadata,
                    updated_at=now,
                )
                discovery_updated = _upsert_discovery(
                    connection,
                    media_id=media_id,
                    discovery=normalized_discovery,
                    discovered_at=now,
                )
                if discovery_updated and not metadata_updated:
                    connection.execute(
                        "UPDATE media_entries SET updated_at = ? WHERE media_id = ?",
                        (now, media_id),
                    )
                try:
                    target = self._load_transcribe_target(connection, media_id)
                except FileNotFoundError:
                    target_id = uuid4().hex
                    stage_id = uuid4().hex
                    connection.execute(
                        """
                        INSERT INTO processing_targets (
                            target_id, media_id, kind, status, created_at, updated_at
                        ) VALUES (?, ?, 'transcribe', ?, ?, ?)
                        """,
                        (target_id, media_id, initial_status, now, now),
                    )
                    connection.execute(
                        """
                        INSERT INTO processing_stages (
                            stage_id, target_id, kind, status, created_at, updated_at
                        ) VALUES (?, ?, 'transcribe', ?, ?, ?)
                        """,
                        (
                            stage_id,
                            target_id,
                            initial_status,
                            now,
                            now,
                        ),
                    )
                    connection.execute(
                        "UPDATE media_entries SET status = ?, updated_at = ? WHERE media_id = ?",
                        (initial_status, now, media_id),
                    )
                    _record_stage_event(connection, stage_id=stage_id, created_at=now)
                    target = self._load_transcribe_target(connection, media_id)
                media = self._media_payload(connection, media_id)
                return media, target, True

            media_id = uuid4().hex
            target_id = uuid4().hex
            stage_id = uuid4().hex
            connection.execute(
                """
                INSERT INTO media_entries (
                    media_id, platform, content_id, normalized_url,
                    title, creator, published_at, thumbnail_url, source_availability,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    media_id,
                    identity.platform,
                    identity.content_id,
                    identity.canonical_url,
                    normalized_metadata["title"],
                    normalized_metadata["creator"],
                    normalized_metadata["published_at"],
                    normalized_metadata["thumbnail_url"],
                    normalized_metadata["source_availability"] or "unknown",
                    initial_status,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO processing_targets (
                    target_id, media_id, kind, status, created_at, updated_at
                ) VALUES (?, ?, 'transcribe', ?, ?, ?)
                """,
                (target_id, media_id, initial_status, now, now),
            )
            connection.execute(
                """
                INSERT INTO processing_stages (
                    stage_id, target_id, kind, status, created_at, updated_at
                ) VALUES (?, ?, 'transcribe', ?, ?, ?)
                """,
                (
                    stage_id,
                    target_id,
                    initial_status,
                    now,
                    now,
                ),
            )
            _record_stage_event(connection, stage_id=stage_id, created_at=now)
            _upsert_discovery(
                connection,
                media_id=media_id,
                discovery=normalized_discovery,
                discovered_at=now,
            )
            media = self._media_payload(connection, media_id)
            target = self._load_transcribe_target(connection, media_id)
            return media, target, False

    def get_or_create_discovered_media(
        self,
        url: str,
        *,
        metadata: dict[str, Any] | None = None,
        discovery: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        identity = parse_remote_media(resolve_remote_media_url(url))
        if identity is None:
            raise ValueError("only YouTube and Bilibili media URLs are supported")
        normalized_metadata = normalize_media_metadata(metadata)
        normalized_discovery = _normalize_discovery(discovery)
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT media_id FROM media_entries WHERE platform = ? AND content_id = ?",
                (identity.platform, identity.content_id),
            ).fetchone()
            if existing is not None:
                media_id = str(existing["media_id"])
                record_resource_correlation(connection, "media", media_id, now)
                metadata_updated = _merge_media_metadata(
                    connection,
                    media_id=media_id,
                    metadata=normalized_metadata,
                    updated_at=now,
                )
                discovery_updated = _upsert_discovery(
                    connection,
                    media_id=media_id,
                    discovery=normalized_discovery,
                    discovered_at=now,
                )
                if discovery_updated and not metadata_updated:
                    connection.execute(
                        "UPDATE media_entries SET updated_at = ? WHERE media_id = ?",
                        (now, media_id),
                    )
                return self._media_payload(connection, media_id), True

            media_id = uuid4().hex
            connection.execute(
                """
                INSERT INTO media_entries (
                    media_id, platform, content_id, normalized_url,
                    title, creator, published_at, thumbnail_url, source_availability,
                    request_id, correlation_id, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    media_id,
                    identity.platform,
                    identity.content_id,
                    identity.canonical_url,
                    normalized_metadata["title"],
                    normalized_metadata["creator"],
                    normalized_metadata["published_at"],
                    normalized_metadata["thumbnail_url"],
                    normalized_metadata["source_availability"] or "unknown",
                    current_request_id(),
                    current_correlation_id(),
                    now,
                    now,
                ),
            )
            record_resource_correlation(connection, "media", media_id, now)
            _upsert_discovery(
                connection,
                media_id=media_id,
                discovery=normalized_discovery,
                discovered_at=now,
            )
            return self._media_payload(connection, media_id), False

    def enable_automatic_summary(self, media_id: str) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                """
                UPDATE media_entries
                SET automatic_summary = 1, updated_at = ?
                WHERE media_id = ?
                """,
                (_utc_now_iso(), media_id),
            )
            if updated.rowcount == 0:
                raise FileNotFoundError(f"media not found: {media_id}")

    def automatic_summary_media_ids(self) -> list[str]:
        with self._connect() as connection:
            return [
                str(row["media_id"])
                for row in connection.execute(
                    """
                    SELECT media_id FROM media_entries
                    WHERE automatic_summary = 1
                    ORDER BY created_at, media_id
                    """
                ).fetchall()
            ]

    def active_analysis_provider_references(self) -> list[dict[str, str]]:
        references: dict[tuple[str, str, str, str, str], dict[str, str]] = {}
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT t.media_id, t.kind, r.provider, r.model,
                       r.provider_config_fingerprint
                FROM media_analysis_runs AS r
                JOIN processing_stages AS s ON s.analysis_run_id = r.run_id
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE s.status IN ('queued', 'leased')
                   OR r.status IN ('queued', 'routing', 'generation_queued', 'generating')
                """
            ).fetchall()
            waiting_rows = connection.execute(
                """
                SELECT t.media_id, t.kind, s.resolution_json
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE s.status IN ('waiting_transcript', 'waiting_classification')
                  AND s.resolution_json IS NOT NULL
                """
            ).fetchall()
            intent_rows = connection.execute(
                """
                SELECT intent.media_id, 'summarize' AS kind, intent.provider_json
                FROM media_auto_summary_intents AS intent
                WHERE intent.summary_kind != 'legacy'
                  AND intent.provider_json IS NOT NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM media_summary_versions AS summary
                    WHERE summary.media_id = intent.media_id
                      AND summary.summary_kind = intent.summary_kind
                      AND summary.is_current = 1
                  )
                """
            ).fetchall()
        for row in rows:
            provider = str(row["provider"] or "")
            model = str(row["model"] or "")
            fingerprint = str(row["provider_config_fingerprint"] or "")
            media_id = str(row["media_id"] or "")
            kind = str(row["kind"] or "")
            references[(provider, model, fingerprint, media_id, kind)] = {
                "provider": provider,
                "model": model,
                "provider_config_fingerprint": fingerprint,
                "media_id": media_id,
                "kind": kind,
            }
        for row in waiting_rows:
            try:
                resolution = json.loads(str(row["resolution_json"] or "{}"))
                spec = _analysis_provider_from_payload(resolution.get("provider"))
            except (TypeError, ValueError):
                continue
            media_id = str(row["media_id"] or "")
            kind = str(row["kind"] or "")
            references[(spec.provider, str(spec.model or ""), spec.config_fingerprint, media_id, kind)] = {
                "provider": spec.provider,
                "model": str(spec.model or ""),
                "provider_config_fingerprint": spec.config_fingerprint,
                "media_id": media_id,
                "kind": kind,
            }
        for row in intent_rows:
            spec = _analysis_provider_from_payload(
                json.loads(str(row["provider_json"] or "{}"))
            )
            media_id = str(row["media_id"] or "")
            kind = str(row["kind"] or "")
            references[(spec.provider, str(spec.model or ""), spec.config_fingerprint, media_id, kind)] = {
                "provider": spec.provider,
                "model": str(spec.model or ""),
                "provider_config_fingerprint": spec.config_fingerprint,
                "media_id": media_id,
                "kind": kind,
            }
        return list(references.values())

    def list_subscriptions(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT payload_json
                FROM media_subscriptions
                ORDER BY rowid
                """
            ).fetchall()
        return [dict(json.loads(str(row["payload_json"]))) for row in rows]

    def get_subscription(self, subscription_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT payload_json
                FROM media_subscriptions
                WHERE subscription_id = ?
                """,
                (subscription_id,),
            ).fetchone()
        if row is None:
            raise FileNotFoundError(
                f"RSS subscription not found: {subscription_id}"
            )
        return dict(json.loads(str(row["payload_json"])))

    def find_creator_subscription(
        self,
        platform: str,
        creator_id: str,
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT payload_json
                FROM media_subscriptions
                WHERE platform = ? AND creator_id = ?
                ORDER BY rowid
                LIMIT 1
                """,
                (platform, creator_id),
            ).fetchone()
        return None if row is None else dict(json.loads(str(row["payload_json"])))

    def upsert_subscription(self, subscription: dict[str, Any]) -> None:
        subscription_id = str(subscription.get("id") or "").strip()
        if not subscription_id:
            raise ValueError("subscription id is required")
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._upsert_subscription_row(
                connection,
                subscription,
                created_at=now,
                updated_at=now,
            )

    def delete_subscription(self, subscription_id: str) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            deleted = connection.execute(
                """
                DELETE FROM media_subscriptions
                WHERE subscription_id = ?
                """,
                (subscription_id,),
            )
            if deleted.rowcount == 0:
                raise FileNotFoundError(
                    f"RSS subscription not found: {subscription_id}"
                )

    def automatic_retelling_needed(self, media_id: str, summary_kind: str = "retelling") -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT m.automatic_summary,
                       NOT EXISTS (
                           SELECT 1 FROM media_summary_versions AS summary
                           WHERE summary.media_id = m.media_id
                             AND summary.summary_kind = ?
                             AND summary.is_current = 1
                       ) AND NOT EXISTS (
                           SELECT 1 FROM processing_targets AS target
                           WHERE target.media_id = m.media_id
                             AND target.summary_kind = ? AND target.status = 'failed'
                             AND COALESCE((
                                 SELECT stage.retryable FROM processing_stages AS stage
                                 WHERE stage.target_id = target.target_id AND stage.status = 'failed'
                                 ORDER BY stage.updated_at DESC, stage.stage_id DESC LIMIT 1
                             ), 0) != 1
                       ) AS needs_retelling
                FROM media_entries AS m
                WHERE m.media_id = ?
                """,
                (summary_kind, summary_kind, media_id),
            ).fetchone()
        if row is None:
            raise FileNotFoundError(f"media not found: {media_id}")
        return bool(row["automatic_summary"] and row["needs_retelling"])

    def automatic_classification_retry_allowed(self, media_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT t.status, s.retryable
                FROM processing_targets AS t
                LEFT JOIN processing_stages AS s
                  ON s.target_id = t.target_id AND s.kind = 'analysis_route'
                WHERE t.media_id = ? AND t.kind = 'classify'
                """,
                (media_id,),
            ).fetchone()
        if row is None or str(row["status"]) != "failed":
            return True
        return bool(row["retryable"])

    def pending_automatic_summary_media_ids(self) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT m.media_id
                FROM media_entries AS m
                JOIN media_auto_summary_intents AS intent
                  ON intent.media_id = m.media_id
                 AND intent.summary_kind != 'legacy'
                JOIN media_transcript_versions AS transcript
                  ON transcript.media_id = m.media_id AND transcript.is_current = 1
                LEFT JOIN processing_targets AS target
                  ON target.media_id = m.media_id
                 AND target.summary_kind = intent.summary_kind
                WHERE m.automatic_summary = 1
                  AND COALESCE(target.status, '') NOT IN ('queued', 'processing')
                  AND (
                      COALESCE(target.status, '') != 'failed'
                      OR (
                          SELECT failed_stage.retryable
                          FROM processing_stages AS failed_stage
                          WHERE failed_stage.target_id = target.target_id
                            AND failed_stage.status = 'failed'
                          ORDER BY failed_stage.updated_at DESC,
                                   failed_stage.stage_id DESC
                          LIMIT 1
                      ) = 1
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM media_summary_versions AS summary
                      WHERE summary.media_id = m.media_id
                        AND summary.summary_kind = intent.summary_kind
                        AND summary.is_current = 1
                  )
                ORDER BY m.created_at, m.media_id
                LIMIT ?
                """,
                (AUTOMATIC_SUMMARY_RECOVERY_BATCH_SIZE,),
            ).fetchall()
        return [str(row["media_id"]) for row in rows]

    def find_media_id(self, url: str) -> str | None:
        identity = parse_remote_media(resolve_remote_media_url(url))
        if identity is None:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT media_id FROM media_entries WHERE platform = ? AND content_id = ?",
                (identity.platform, identity.content_id),
            ).fetchone()
        return None if row is None else str(row["media_id"])

    def backfill_thumbnail_url(self, url: str, thumbnail_url: str) -> bool:
        identity = parse_remote_media(resolve_remote_media_url(url))
        if identity is None:
            raise ValueError("only YouTube and Bilibili media URLs are supported")
        normalized = normalize_media_metadata(
            {"thumbnail_url": thumbnail_url}
        )["thumbnail_url"]
        if normalized is None:
            return False
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE media_entries
                SET thumbnail_url = ?, updated_at = ?
                WHERE platform = ? AND content_id = ? AND thumbnail_url IS NULL
                """,
                (
                    normalized,
                    _utc_now_iso(),
                    identity.platform,
                    identity.content_id,
                ),
            )
        return updated.rowcount > 0

    def request_summary(
        self,
        media_id: str,
        templates: list[AnalysisTemplate],
        *,
        summary_kind: str = "legacy",
        provider_spec: AnalysisProviderSpec | None = None,
        classification_provider_spec: AnalysisProviderSpec | None = None,
        selected_template: AnalysisTemplate | None = None,
        reuse_completed: bool = False,
        replace_pending: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        summary_kind = _normalize_summary_kind(summary_kind)
        target_kind = _summary_target_kind(summary_kind)
        if not templates:
            raise ValueError("at least one analysis template is required")
        template_ids = [item.template_id for item in templates]
        if len(set(template_ids)) != len(template_ids):
            raise ValueError("analysis template IDs must be unique")
        direct_template_id = DIRECT_SUMMARY_TEMPLATE_IDS.get(summary_kind)
        direct_template = next(
            (
                item
                for item in templates
                if item.template_id == direct_template_id
            ),
            None,
        )
        if direct_template_id is not None and direct_template is None:
            raise ValueError(f"{summary_kind} summary template is required")
        if provider_spec is None:
            raise ValueError("analysis provider and model must be configured")
        provider = provider_spec.provider
        model = provider_spec.model
        provider_config_fingerprint = provider_spec.config_fingerprint
        if direct_template is None and selected_template is None:
            with self._connect() as connection:
                current_classification = connection.execute(
                    """
                    SELECT 1
                    FROM media_transcript_versions AS transcript
                    JOIN media_classification_versions AS classification
                      ON classification.media_id = transcript.media_id
                     AND classification.transcript_version_id = transcript.version_id
                     AND classification.is_current = 1
                    WHERE transcript.media_id = ? AND transcript.is_current = 1
                    """,
                    (media_id,),
                ).fetchone()
            if current_classification is None:
                self.request_classification(
                    media_id,
                    templates,
                    provider_spec=classification_provider_spec,
                    replace_pending=replace_pending,
                )
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._load_media(connection, media_id)
            transcript = connection.execute(
                """
                SELECT version_id
                FROM media_transcript_versions
                WHERE media_id = ? AND is_current = 1
                """,
                (media_id,),
            ).fetchone()
            if selected_template is not None and transcript is None:
                raise LeaseConflictError("manual summary requires a completed transcript")
            existing = connection.execute(
                """
                SELECT target_id, media_id, kind, summary_kind,
                       status, created_at, updated_at
                FROM processing_targets
                WHERE media_id = ? AND kind = ?
                """,
                (media_id, target_kind),
            ).fetchone()
            existing_status = str(existing["status"]) if existing is not None else ""
            active_run = None
            active_provider_changed = False
            completed_current_summary = False
            if existing is not None and reuse_completed and transcript is not None:
                completed_current_summary = (
                    connection.execute(
                        """
                        SELECT 1
                        FROM media_summary_versions AS s
                        JOIN media_analysis_runs AS r ON r.run_id = s.run_id
                        WHERE s.media_id = ? AND s.is_current = 1
                          AND r.target_id = ? AND r.status = 'completed'
                          AND r.transcript_version_id = ?
                        """,
                        (media_id, existing["target_id"], transcript["version_id"]),
                    ).fetchone()
                    is not None
                )
            if existing is not None and existing_status in {
                "queued",
                "processing",
            }:
                active_run = connection.execute(
                    """
                    SELECT provider, model, provider_config_fingerprint
                    FROM media_analysis_runs
                    WHERE target_id = ? AND status NOT IN ('completed', 'failed')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (existing["target_id"],),
                ).fetchone()
                active_provider_changed = active_run is None or (
                    str(active_run["provider"]) != provider
                    or (model is not None and str(active_run["model"] or "") != model)
                    or str(active_run["provider_config_fingerprint"] or "")
                    != provider_config_fingerprint
                )
                if active_provider_changed and not replace_pending:
                    raise LeaseConflictError(
                        "another explicitly selected analysis is already in progress"
                    )
            waiting_classification_ready = False
            if (
                existing_status == "waiting_classification"
                and transcript is not None
            ):
                waiting_classification_ready = (
                    connection.execute(
                        """
                        SELECT 1 FROM media_classification_versions
                        WHERE media_id = ? AND transcript_version_id = ?
                          AND is_current = 1
                        """,
                        (media_id, transcript["version_id"]),
                    ).fetchone()
                    is not None
                )
            if existing is not None and (
                existing_status == "processing"
                or (
                    existing_status == "queued"
                    and not (replace_pending and active_provider_changed)
                )
                or (
                    existing_status == "waiting_transcript"
                    and transcript is None
                    and not replace_pending
                )
                or (
                    existing_status == "waiting_classification"
                    and not waiting_classification_ready
                    and not replace_pending
                )
                or completed_current_summary
            ):
                return self._media_payload(connection, media_id), _target_payload(existing), True
            target_id = (
                str(existing["target_id"]) if existing is not None else uuid4().hex
            )
            summary_stage = (
                connection.execute(
                    """
                    SELECT stage_id FROM processing_stages
                    WHERE target_id = ? AND kind = 'analysis_generate'
                    """,
                    (target_id,),
                ).fetchone()
                if existing is not None
                else None
            )
            stage_id = (
                str(summary_stage["stage_id"])
                if summary_stage is not None
                else uuid4().hex
            )
            if existing is not None and existing_status == "queued":
                _supersede_pending_analysis_runs(connection, target_id, now)
            if transcript is None:
                pending_templates = json.dumps(
                    {
                        "templates": [
                            _analysis_template_payload(item) for item in templates
                        ],
                        "provider": _analysis_provider_payload(provider_spec),
                        # The whole frozen decision must survive the wait: a
                        # legacy summary re-requested at activation also needs
                        # its classification provider (ADR-0010/0011).
                        "classification_provider": (
                            _analysis_provider_payload(classification_provider_spec)
                            if classification_provider_spec is not None
                            else None
                        ),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO processing_targets (
                            target_id, media_id, kind, summary_kind,
                            status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'waiting_transcript', ?, ?)
                        """,
                        (target_id, media_id, target_kind, summary_kind, now, now),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE processing_targets
                        SET status = 'waiting_transcript', updated_at = ?
                        WHERE target_id = ?
                        """,
                        (now, target_id),
                    )
                if summary_stage is None:
                    connection.execute(
                        """
                        INSERT INTO processing_stages (
                            stage_id, target_id, kind, status, resolution_json,
                            created_at, updated_at
                        ) VALUES (?, ?, 'analysis_generate', 'waiting_transcript', ?, ?, ?)
                        """,
                        (stage_id, target_id, pending_templates, now, now),
                    )
                else:
                    _assert_stage_transition(
                        connection,
                        stage_id=stage_id,
                        status="waiting_transcript",
                    )
                    connection.execute(
                        """
                        UPDATE processing_stages
                        SET status = 'waiting_transcript', resolution_json = ?,
                            analysis_run_id = NULL, lease_id = NULL, worker_id = NULL,
                            leased_at = NULL, lease_expires_at = NULL, updated_at = ?
                        WHERE stage_id = ?
                        """,
                        (pending_templates, now, stage_id),
                    )
                _record_stage_event(connection, stage_id=stage_id, created_at=now)
                target = connection.execute(
                    """
                    SELECT target_id, media_id, kind, summary_kind,
                           status, created_at, updated_at
                    FROM processing_targets WHERE target_id = ?
                    """,
                    (target_id,),
                ).fetchone()
                return self._media_payload(connection, media_id), _target_payload(target), False

            summary_basis = (
                {
                    "classification_version_id": None,
                    "content_type": selected_template.content_type,
                    "template_id": selected_template.template_id,
                    "model": None,
                    "worker_id": None,
                }
                if selected_template is not None
                else {
                    "classification_version_id": None,
                    "content_type": direct_template.content_type,
                    "template_id": direct_template.template_id,
                    "model": None,
                    "worker_id": None,
                }
                if direct_template is not None
                else connection.execute(
                    """
                    SELECT classification_version_id, content_type, template_id,
                           provider, model, worker_id
                    FROM media_classification_versions
                    WHERE media_id = ? AND transcript_version_id = ?
                      AND is_current = 1
                    """,
                    (media_id, transcript["version_id"]),
                ).fetchone()
            )
            if summary_basis is None:
                resolution = json.dumps(
                    {
                        "templates": [
                            _analysis_template_payload(item) for item in templates
                        ],
                        "provider": _analysis_provider_payload(provider_spec),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO processing_targets(
                            target_id, media_id, kind, summary_kind, status,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'waiting_classification', ?, ?)
                        """,
                        (target_id, media_id, target_kind, summary_kind, now, now),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE processing_targets
                        SET status = 'waiting_classification', updated_at = ?
                        WHERE target_id = ?
                        """,
                        (now, target_id),
                    )
                if summary_stage is None:
                    connection.execute(
                        """
                        INSERT INTO processing_stages(
                            stage_id, target_id, kind, status, resolution_json,
                            created_at, updated_at
                        ) VALUES (?, ?, 'analysis_generate',
                                  'waiting_classification', ?, ?, ?)
                        """,
                        (stage_id, target_id, resolution, now, now),
                    )
                else:
                    _assert_stage_transition(
                        connection,
                        stage_id=stage_id,
                        status="waiting_classification",
                    )
                    connection.execute(
                        """
                        UPDATE processing_stages
                        SET status = 'waiting_classification',
                            resolution_json = ?, updated_at = ?
                        WHERE stage_id = ?
                        """,
                        (resolution, now, stage_id),
                    )
                _record_stage_event(connection, stage_id=stage_id, created_at=now)
                target = connection.execute(
                    """
                    SELECT target_id, media_id, kind, summary_kind, status,
                           created_at, updated_at
                    FROM processing_targets WHERE target_id = ?
                    """,
                    (target_id,),
                ).fetchone()
                return self._media_payload(connection, media_id), _target_payload(target), False
            if summary_basis is not None:
                selected_template = selected_template or next(
                    (
                        item
                        for item in templates
                        if item.template_id == str(summary_basis["template_id"])
                    ),
                    None,
                )
                if selected_template is None:
                    raise ValueError(
                        "current classification template is no longer configured"
                    )
                run_id = uuid4().hex
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO processing_targets (
                            target_id, media_id, kind, summary_kind,
                            status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'queued', ?, ?)
                        """,
                        (target_id, media_id, target_kind, summary_kind, now, now),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE processing_targets SET status = 'queued', updated_at = ?
                        WHERE target_id = ?
                        """,
                        (now, target_id),
                    )
                generation_stage = summary_stage
                generation_stage_id = (
                    str(generation_stage["stage_id"])
                    if generation_stage is not None
                    else uuid4().hex
                )
                if generation_stage is None:
                    connection.execute(
                        """
                        INSERT INTO processing_stages (
                            stage_id, target_id, kind, status, analysis_run_id,
                            created_at, updated_at
                        ) VALUES (?, ?, 'analysis_generate', 'queued', ?, ?, ?)
                        """,
                        (generation_stage_id, target_id, run_id, now, now),
                    )
                else:
                    _assert_stage_transition(
                        connection,
                        stage_id=generation_stage_id,
                        status="queued",
                    )
                    connection.execute(
                        """
                        UPDATE processing_stages
                        SET status = 'queued', analysis_run_id = ?, lease_id = NULL,
                            worker_id = NULL, leased_at = NULL,
                            lease_expires_at = NULL, error_code = NULL,
                            error_message = NULL, attention_reason = NULL,
                            retryable = NULL, resolution_json = NULL,
                            request_id = COALESCE(?, request_id),
                            correlation_id = COALESCE(?, correlation_id), updated_at = ?
                        WHERE stage_id = ?
                        """,
                        (
                            run_id,
                            current_request_id(),
                            current_correlation_id(),
                            now,
                            generation_stage_id,
                        ),
                    )
                connection.execute(
                    """
                    INSERT INTO media_analysis_runs (
                        run_id, target_id, media_id, transcript_version_id,
                        provider, model, provider_config_fingerprint,
                        text_egress, media_egress, run_kind, summary_kind,
                        classification_version_id, content_type, template_id,
                        template_version, route_model, route_worker_id,
                        status, started_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'summary', ?, ?, ?, ?, ?,
                              ?, ?, 'generation_queued', ?, ?, ?)
                    """,
                    (
                        run_id,
                        target_id,
                        media_id,
                        transcript["version_id"],
                        provider,
                        model,
                        provider_config_fingerprint,
                        1 if provider_spec.text_egress else 0,
                        1 if provider_spec.media_egress else 0,
                        summary_kind,
                        summary_basis["classification_version_id"],
                        summary_basis["content_type"],
                        selected_template.template_id,
                        selected_template.version,
                        summary_basis["model"],
                        summary_basis["worker_id"],
                        now,
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO media_analysis_run_templates (
                        run_id, template_id, content_type, template_version,
                        template_name, template_content
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        selected_template.template_id,
                        selected_template.content_type,
                        selected_template.version,
                        selected_template.name,
                        selected_template.content,
                    ),
                )
                _record_stage_event(
                    connection, stage_id=generation_stage_id, created_at=now
                )
                target = connection.execute(
                    """
                    SELECT target_id, media_id, kind, summary_kind,
                           status, created_at, updated_at
                    FROM processing_targets WHERE target_id = ?
                    """,
                    (target_id,),
                ).fetchone()
                return self._media_payload(connection, media_id), _target_payload(target), False

    def request_classification(
        self,
        media_id: str,
        templates: list[AnalysisTemplate],
        *,
        provider_spec: AnalysisProviderSpec | None = None,
        replace_pending: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        if not templates:
            raise ValueError("at least one analysis template is required")
        template_ids = [item.template_id for item in templates]
        if len(set(template_ids)) != len(template_ids):
            raise ValueError("analysis template IDs must be unique")
        if provider_spec is None:
            raise ValueError("analysis provider and model must be configured")
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._load_media(connection, media_id)
            transcript = connection.execute(
                """
                SELECT version_id FROM media_transcript_versions
                WHERE media_id = ? AND is_current = 1
                """,
                (media_id,),
            ).fetchone()
            existing = connection.execute(
                """
                SELECT target_id, media_id, kind, status, created_at, updated_at
                FROM processing_targets
                WHERE media_id = ? AND kind = 'classify'
                """,
                (media_id,),
            ).fetchone()
            existing_status = str(existing["status"]) if existing is not None else ""
            active_provider_changed = False
            if existing is not None and existing_status == "queued":
                active_run = connection.execute(
                    """
                    SELECT provider, model, provider_config_fingerprint
                    FROM media_analysis_runs
                    WHERE target_id = ? AND status NOT IN ('completed', 'failed')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (existing["target_id"],),
                ).fetchone()
                active_provider_changed = active_run is None or (
                    str(active_run["provider"]) != provider_spec.provider
                    or (
                        provider_spec.model is not None
                        and str(active_run["model"] or "") != provider_spec.model
                    )
                    or str(active_run["provider_config_fingerprint"] or "")
                    != provider_spec.config_fingerprint
                )
            if existing is not None and (
                existing_status == "processing"
                or (
                    existing_status == "queued"
                    and not (replace_pending and active_provider_changed)
                )
                or (
                    existing_status == "waiting_transcript"
                    and transcript is None
                    and not replace_pending
                )
            ):
                return self._media_payload(connection, media_id), dict(existing), True
            target_id = (
                str(existing["target_id"]) if existing is not None else uuid4().hex
            )
            route_stage = (
                connection.execute(
                    """
                    SELECT stage_id FROM processing_stages
                    WHERE target_id = ? AND kind = 'analysis_route'
                    """,
                    (target_id,),
                ).fetchone()
                if existing is not None
                else None
            )
            stage_id = (
                str(route_stage["stage_id"]) if route_stage is not None else uuid4().hex
            )
            if existing is not None and existing_status == "queued":
                _supersede_pending_analysis_runs(connection, target_id, now)
            if transcript is None:
                resolution = json.dumps(
                    {
                        "templates": [
                            _analysis_template_payload(item) for item in templates
                        ],
                        "provider": _analysis_provider_payload(provider_spec),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO processing_targets(
                            target_id, media_id, kind, status, created_at, updated_at
                        ) VALUES (?, ?, 'classify', 'waiting_transcript', ?, ?)
                        """,
                        (target_id, media_id, now, now),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE processing_targets
                        SET status = 'waiting_transcript', updated_at = ?
                        WHERE target_id = ?
                        """,
                        (now, target_id),
                    )
                if route_stage is None:
                    connection.execute(
                        """
                        INSERT INTO processing_stages(
                            stage_id, target_id, kind, status, resolution_json,
                            created_at, updated_at
                        ) VALUES (?, ?, 'analysis_route', 'waiting_transcript', ?, ?, ?)
                        """,
                        (stage_id, target_id, resolution, now, now),
                    )
                else:
                    _assert_stage_transition(
                        connection,
                        stage_id=stage_id,
                        status="waiting_transcript",
                    )
                    connection.execute(
                        """
                        UPDATE processing_stages
                        SET status = 'waiting_transcript', resolution_json = ?,
                            analysis_run_id = NULL, lease_id = NULL,
                            worker_id = NULL, leased_at = NULL,
                            lease_expires_at = NULL, updated_at = ?
                        WHERE stage_id = ?
                        """,
                        (resolution, now, stage_id),
                    )
                _record_stage_event(connection, stage_id=stage_id, created_at=now)
                target = connection.execute(
                    """
                    SELECT target_id, media_id, kind, status, created_at, updated_at
                    FROM processing_targets WHERE target_id = ?
                    """,
                    (target_id,),
                ).fetchone()
                return self._media_payload(connection, media_id), dict(target), False
            run_id = uuid4().hex
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO processing_targets(
                        target_id, media_id, kind, status, created_at, updated_at
                    ) VALUES (?, ?, 'classify', 'queued', ?, ?)
                    """,
                    (target_id, media_id, now, now),
                )
            else:
                connection.execute(
                    """
                    UPDATE processing_targets SET status = 'queued', updated_at = ?
                    WHERE target_id = ?
                    """,
                    (now, target_id),
                )
            if route_stage is None:
                connection.execute(
                    """
                    INSERT INTO processing_stages(
                        stage_id, target_id, kind, status, analysis_run_id,
                        created_at, updated_at
                    ) VALUES (?, ?, 'analysis_route', 'queued', ?, ?, ?)
                    """,
                    (stage_id, target_id, run_id, now, now),
                )
            else:
                _assert_stage_transition(
                    connection,
                    stage_id=stage_id,
                    status="queued",
                )
                connection.execute(
                    """
                    UPDATE processing_stages
                    SET status = 'queued', analysis_run_id = ?, lease_id = NULL,
                        worker_id = NULL, leased_at = NULL, lease_expires_at = NULL,
                        error_code = NULL, error_message = NULL,
                        attention_reason = NULL, retryable = NULL,
                        resolution_json = NULL, updated_at = ?
                    WHERE stage_id = ?
                    """,
                    (run_id, now, stage_id),
                )
            connection.execute(
                """
                INSERT INTO media_analysis_runs(
                    run_id, target_id, media_id, transcript_version_id,
                    provider, model, provider_config_fingerprint,
                    text_egress, media_egress, run_kind,
                    status, started_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'classification',
                          'queued', ?, ?, ?)
                """,
                (
                    run_id,
                    target_id,
                    media_id,
                    transcript["version_id"],
                    provider_spec.provider,
                    provider_spec.model,
                    provider_spec.config_fingerprint,
                    1 if provider_spec.text_egress else 0,
                    1 if provider_spec.media_egress else 0,
                    now,
                    now,
                    now,
                ),
            )
            for template in templates:
                connection.execute(
                    """
                    INSERT INTO media_analysis_run_templates(
                        run_id, template_id, content_type, template_version,
                        template_name, template_content
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        template.template_id,
                        template.content_type,
                        template.version,
                        template.name,
                        template.content,
                    ),
                )
            _record_stage_event(connection, stage_id=stage_id, created_at=now)
            target = connection.execute(
                """
                SELECT target_id, media_id, kind, status, created_at, updated_at
                FROM processing_targets WHERE target_id = ?
                """,
                (target_id,),
            ).fetchone()
            return self._media_payload(connection, media_id), dict(target), False

    def ensure_auto_summary_selection(
        self, media_id: str, provider_spec: AnalysisProviderSpec, summary_kinds: list[str]
    ) -> None:
        kinds = list(dict.fromkeys(_normalize_summary_kind(kind) for kind in summary_kinds))
        provider_json = json.dumps(_analysis_provider_payload(provider_spec), ensure_ascii=False, sort_keys=True)
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._load_media(connection, media_id)
            if connection.execute(
                "SELECT 1 FROM media_auto_summary_intents WHERE media_id = ? AND summary_kind != 'legacy'", (media_id,)
            ).fetchone():
                return
            connection.executemany(
                "INSERT INTO media_auto_summary_intents "
                "(media_id, provider_json, summary_kind, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                [(media_id, provider_json, kind, now, now) for kind in kinds],
            )
            connection.execute(
                "UPDATE media_entries SET automatic_summary = 1, updated_at = ? WHERE media_id = ?",
                (now, media_id),
            )

    def ensure_auto_summary_intent(
        self,
        media_id: str,
        provider_spec: AnalysisProviderSpec | None = None,
        *,
        summary_kind: str = "retelling",
    ) -> dict[str, Any]:
        summary_kind = _normalize_summary_kind(summary_kind)
        now = _utc_now_iso()
        provider_json = (
            json.dumps(
                _analysis_provider_payload(provider_spec),
                ensure_ascii=False,
                sort_keys=True,
            )
            if provider_spec is not None
            else None
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._load_media(connection, media_id)
            connection.execute(
                """
                INSERT INTO media_auto_summary_intents(
                    media_id, provider_json, summary_kind, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(media_id, summary_kind) DO NOTHING
                """,
                (media_id, provider_json, summary_kind, now, now),
            )
            row = connection.execute(
                "SELECT * FROM media_auto_summary_intents WHERE media_id = ? AND summary_kind = ?",
                (media_id, summary_kind),
            ).fetchone()
        return dict(row)

    def automatic_summary_provider(
        self,
        media_id: str,
        summary_kind: str = "retelling",
    ) -> AnalysisProviderSpec | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT provider_json FROM media_auto_summary_intents
                WHERE media_id = ? AND summary_kind = ?
                """,
                (media_id, summary_kind),
            ).fetchone()
        if row is None or row["provider_json"] is None:
            return None
        return _analysis_provider_from_payload(
            json.loads(str(row["provider_json"]))
        )

    def list_auto_summary_intents(self, media_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM media_auto_summary_intents "
                "WHERE (? IS NULL OR media_id = ?) ORDER BY created_at, media_id, summary_kind",
                (media_id, media_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_auto_summary_configuration_failure(
        self,
        media_ids: list[str],
        message: str,
        *,
        summary_kind: str = "retelling",
    ) -> int:
        summary_kind = _normalize_summary_kind(summary_kind)
        target_kind = _summary_target_kind(summary_kind)
        normalized_ids = list(
            dict.fromkeys(str(media_id or "").strip() for media_id in media_ids)
        )
        normalized_ids = [media_id for media_id in normalized_ids if media_id]
        message = str(message or "").strip()
        if not message:
            raise ValueError("configuration failure message must not be empty")
        now = _utc_now_iso()
        recorded = 0
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for media_id in normalized_ids:
                self._load_media(connection, media_id)
                intent = connection.execute(
                    """
                    SELECT provider_json FROM media_auto_summary_intents
                    WHERE media_id = ? AND summary_kind = ?
                    """,
                    (media_id, summary_kind),
                ).fetchone()
                if intent is None:
                    continue
                provider_spec = (
                    _analysis_provider_from_payload(
                        json.loads(str(intent["provider_json"]))
                    )
                    if intent["provider_json"] is not None
                    else None
                )
                transcript = connection.execute(
                    """
                    SELECT version_id FROM media_transcript_versions
                    WHERE media_id = ? AND is_current = 1
                    """,
                    (media_id,),
                ).fetchone()
                if transcript is None:
                    continue
                target = connection.execute(
                    """
                    SELECT target_id, status FROM processing_targets
                    WHERE media_id = ? AND kind = ?
                    """,
                    (media_id, target_kind),
                ).fetchone()
                if target is not None and str(target["status"]) in {
                    "queued",
                    "processing",
                    "completed",
                }:
                    continue
                target_id = str(target["target_id"]) if target is not None else uuid4().hex
                generation_stage = (
                    connection.execute(
                        """
                        SELECT stage_id, analysis_run_id, error_code, error_message
                        FROM processing_stages
                        WHERE target_id = ? AND kind = 'analysis_generate'
                        """,
                        (target_id,),
                    ).fetchone()
                    if target is not None
                    else None
                )
                latest_run = (
                    connection.execute(
                        """
                        SELECT run_id FROM media_analysis_runs
                        WHERE target_id = ? ORDER BY rowid DESC LIMIT 1
                        """,
                        (target_id,),
                    ).fetchone()
                    if target is not None
                    else None
                )
                if (
                    generation_stage is not None
                    and latest_run is not None
                    and str(generation_stage["analysis_run_id"] or "")
                    == str(latest_run["run_id"])
                    and str(generation_stage["error_code"] or "")
                    == "analysis_configuration_failed"
                    and str(generation_stage["error_message"] or "") == message
                ):
                    continue
                run_id = uuid4().hex
                stage_id = (
                    str(generation_stage["stage_id"])
                    if generation_stage is not None
                    else uuid4().hex
                )
                if target is None:
                    connection.execute(
                        """
                        INSERT INTO processing_targets(
                            target_id, media_id, kind, summary_kind,
                            status, created_at, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, 'failed', ?, ?
                        )
                        """,
                        (target_id, media_id, target_kind, summary_kind, now, now),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE processing_targets
                        SET status = 'failed', updated_at = ? WHERE target_id = ?
                        """,
                        (now, target_id),
                    )
                connection.execute(
                    """
                    INSERT INTO media_analysis_runs(
                        run_id, target_id, media_id, transcript_version_id,
                        provider, model, provider_config_fingerprint,
                        text_egress, media_egress, run_kind, summary_kind,
                        status, error_message, started_at,
                        completed_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'summary', ?,
                              'failed', ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        target_id,
                        media_id,
                        transcript["version_id"],
                        provider_spec.provider if provider_spec else "unconfigured",
                        provider_spec.model if provider_spec else None,
                        provider_spec.config_fingerprint if provider_spec else "",
                        1 if provider_spec and provider_spec.text_egress else 0,
                        1 if provider_spec and provider_spec.media_egress else 0,
                        summary_kind,
                        message,
                        now,
                        now,
                        now,
                        now,
                    ),
                )
                if generation_stage is None:
                    connection.execute(
                        """
                        INSERT INTO processing_stages(
                            stage_id, target_id, kind, status, error_code,
                            error_message, attention_reason, retryable,
                            analysis_run_id, created_at, updated_at
                        ) VALUES (
                            ?, ?, 'analysis_generate', 'failed',
                            'analysis_configuration_failed', ?,
                            'configuration_required', 1, ?, ?, ?
                        )
                        """,
                        (stage_id, target_id, message, run_id, now, now),
                    )
                else:
                    _assert_stage_transition(
                        connection,
                        stage_id=stage_id,
                        status="failed",
                    )
                    connection.execute(
                        """
                        UPDATE processing_stages
                        SET status = 'failed', lease_id = NULL, worker_id = NULL,
                            leased_at = NULL, lease_expires_at = NULL,
                            error_code = 'analysis_configuration_failed',
                            error_message = ?, attention_reason = 'configuration_required',
                            retryable = 1, resolution_json = NULL,
                            analysis_run_id = ?, updated_at = ?
                        WHERE stage_id = ?
                        """,
                        (message, run_id, now, stage_id),
                    )
                _record_stage_event(connection, stage_id=stage_id, created_at=now)
                recorded += 1
        return recorded

    def actionable_auto_summary_media_ids(
        self,
        limit: int,
        *,
        skip_configuration_failure_message: str | None = None,
        include_provider_specs: bool = False,
        include_requests: bool = False,
        summary_kind: str | None = None,
    ) -> list[Any]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT intent.media_id, intent.summary_kind,
                       intent.provider_json AS summary_provider_json
                FROM media_auto_summary_intents AS intent
                WHERE intent.summary_kind != 'legacy'
                  AND (? IS NULL OR intent.summary_kind = ?)
                  AND EXISTS (
                    SELECT 1 FROM media_transcript_versions AS transcript
                    WHERE transcript.media_id = intent.media_id
                      AND transcript.is_current = 1
                )
                  AND NOT EXISTS (
                    SELECT 1 FROM media_summary_versions AS summary
                    WHERE summary.media_id = intent.media_id
                      AND summary.summary_kind = intent.summary_kind
                      AND summary.is_current = 1
                )
                  AND (
                    NOT EXISTS (
                        SELECT 1 FROM processing_targets AS target
                        WHERE target.media_id = intent.media_id
                          AND target.summary_kind = intent.summary_kind
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM processing_targets AS target
                        JOIN processing_stages AS stage
                          ON stage.target_id = target.target_id
                        WHERE target.media_id = intent.media_id
                          AND target.summary_kind = intent.summary_kind
                          AND target.status = 'failed'
                          AND stage.status = 'failed'
                          AND stage.retryable = 1
                          AND stage.analysis_run_id = (
                              SELECT run.run_id
                              FROM media_analysis_runs AS run
                              WHERE run.target_id = target.target_id
                              ORDER BY run.rowid DESC
                              LIMIT 1
                          )
                      )
                  )
                  AND (
                    ? IS NULL
                    OR NOT EXISTS (
                        SELECT 1
                        FROM processing_targets AS target
                        JOIN processing_stages AS stage
                          ON stage.target_id = target.target_id
                        WHERE target.media_id = intent.media_id
                          AND target.summary_kind = intent.summary_kind
                          AND target.status = 'failed'
                          AND stage.status = 'failed'
                          AND stage.error_code = 'analysis_configuration_failed'
                          AND stage.error_message = ?
                          AND stage.analysis_run_id = (
                              SELECT run.run_id
                              FROM media_analysis_runs AS run
                              WHERE run.target_id = target.target_id
                              ORDER BY run.rowid DESC
                              LIMIT 1
                          )
                    )
                  )
                ORDER BY intent.created_at, intent.media_id, intent.summary_kind
                LIMIT ?
                """,
                (
                    summary_kind,
                    summary_kind,
                    skip_configuration_failure_message,
                    skip_configuration_failure_message,
                    limit,
                ),
            ).fetchall()
        if include_requests:
            return [
                {
                    "media_id": str(row["media_id"]),
                    "summary_kind": str(row["summary_kind"]),
                    "provider_spec": _analysis_provider_from_payload(json.loads(row["summary_provider_json"]))
                    if row["summary_provider_json"] is not None else None,
                }
                for row in rows
            ]
        if include_provider_specs:
            return [
                (
                    str(row["media_id"]),
                    (
                        _analysis_provider_from_payload(
                            json.loads(str(row["summary_provider_json"]))
                        )
                        if row["summary_provider_json"] is not None
                        else None
                    ),
                )
                for row in rows
            ]
        return [str(row["media_id"]) for row in rows]

    def unresolved_auto_summary_intents(self) -> list[dict[str, Any]]:
        return self.unresolved_auto_summary_intent_page(limit=None, after=None)["items"]

    def unresolved_auto_summary_intent_page(
        self,
        *,
        limit: int | None,
        after: tuple[str, ...] | None,
    ) -> dict[str, Any]:
        if limit is not None and limit < 1:
            raise ValueError("summary intent page limit must be positive")
        common_table_expression = """
            WITH unresolved_intents AS (
                SELECT intent.media_id, intent.summary_kind, intent.created_at, intent.updated_at
                FROM media_auto_summary_intents AS intent
                WHERE intent.summary_kind != 'legacy'
                  AND NOT EXISTS (
                    SELECT 1 FROM media_summary_versions AS summary
                    WHERE summary.media_id = intent.media_id
                      AND summary.summary_kind = intent.summary_kind
                      AND summary.is_current = 1
                )
            ),
            failed_stages AS (
                SELECT
                    target.media_id, target.summary_kind,
                    stage.error_message,
                    stage.attention_reason,
                    stage.retryable,
                    ROW_NUMBER() OVER (
                        PARTITION BY target.media_id, target.summary_kind
                        ORDER BY stage.updated_at DESC, stage.stage_id DESC
                    ) AS rank
                FROM processing_stages AS stage
                JOIN processing_targets AS target
                  ON target.target_id = stage.target_id
                JOIN unresolved_intents AS intent
                  ON intent.media_id = target.media_id
                WHERE target.summary_kind = intent.summary_kind
                  AND target.status = 'failed'
                  AND stage.status = 'failed'
                  AND stage.analysis_run_id = (
                      SELECT run.run_id
                      FROM media_analysis_runs AS run
                      WHERE run.target_id = target.target_id
                      ORDER BY run.rowid DESC
                      LIMIT 1
                  )
            ),
            enriched_intents AS (
              SELECT
                intent.media_id, intent.summary_kind,
                intent.created_at,
                intent.updated_at,
                CASE
                    WHEN target.status IN ('queued', 'processing', 'failed')
                        THEN target.status
                    WHEN failed.media_id IS NOT NULL THEN 'failed'
                    ELSE 'pending'
                END AS status,
                failed.error_message,
                failed.attention_reason,
                failed.retryable
              FROM unresolved_intents AS intent
              LEFT JOIN processing_targets AS target
                ON target.media_id = intent.media_id
               AND target.summary_kind = intent.summary_kind
              LEFT JOIN failed_stages AS failed
                ON failed.media_id = intent.media_id AND failed.summary_kind = intent.summary_kind AND failed.rank = 1
            )
        """
        query = common_table_expression + " SELECT * FROM enriched_intents AS intent"
        parameters: tuple[Any, ...] = ()
        if after is not None:
            query += (
                " WHERE (intent.created_at, intent.media_id, intent.summary_kind) > (?, ?, ?)"
            )
            parameters = (after[0], after[1], after[2] if len(after) == 3 else "\uffff")
        query += " ORDER BY intent.created_at, intent.media_id, intent.summary_kind"
        if limit is not None:
            query += " LIMIT ?"
            parameters += (limit + 1,)
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
            counts_row = connection.execute(
                common_table_expression
                + """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END) AS queued,
                    SUM(CASE WHEN status = 'processing' THEN 1 ELSE 0 END) AS processing,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN status = 'failed' AND retryable = 1
                        AND COALESCE(attention_reason, '') = ''
                        THEN 1 ELSE 0 END) AS retryable_failed,
                    SUM(CASE WHEN status = 'failed'
                        AND attention_reason = 'configuration_required'
                        THEN 1 ELSE 0 END) AS configuration_required,
                    SUM(CASE WHEN status = 'failed'
                        AND COALESCE(attention_reason, '') != 'configuration_required'
                        AND (COALESCE(attention_reason, '') != ''
                            OR COALESCE(retryable, 0) != 1)
                        THEN 1 ELSE 0 END) AS attention_required
                FROM enriched_intents
                """
            ).fetchone()
        counts = {
            key: int(counts_row[key] or 0)
            for key in (
                "total",
                "pending",
                "queued",
                "processing",
                "failed",
                "retryable_failed",
                "configuration_required",
                "attention_required",
            )
        }
        has_more = limit is not None and len(rows) > limit
        visible_rows = rows[:limit] if limit is not None else rows
        payloads = []
        for row in visible_rows:
            payload = dict(row)
            payload["retryable"] = (
                bool(row["retryable"])
                if row["retryable"] is not None
                else None
            )
            payload["needs_attention"] = (
                str(payload["status"]) == "failed"
                and _failure_needs_attention(
                    payload["attention_reason"], payload["retryable"]
                )
            )
            payloads.append(payload)
        next_after = None
        if has_more and visible_rows:
            next_after = (
                str(visible_rows[-1]["created_at"]),
                str(visible_rows[-1]["media_id"]),
                str(visible_rows[-1]["summary_kind"]),
            )
        return {
            "items": payloads,
            "total": counts["total"],
            "counts": counts,
            "has_more": has_more,
            "next_after": next_after,
        }

    def activate_waiting_summary(
        self, media_id: str, summary_kind: str = "legacy"
    ) -> tuple[dict[str, Any], dict[str, Any], bool] | None:
        summary_kind = _normalize_summary_kind(summary_kind)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.resolution_json
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE t.media_id = ? AND t.kind = ?
                  AND t.status IN ('waiting_transcript', 'waiting_classification')
                  AND s.kind = 'analysis_generate'
                  AND s.status IN ('waiting_transcript', 'waiting_classification')
                """,
                (media_id, _summary_target_kind(summary_kind)),
            ).fetchone()
        if row is None:
            return None
        resolution = json.loads(str(row["resolution_json"] or "[]"))
        provider_spec = None
        classification_provider_spec = None
        if isinstance(resolution, dict):
            raw_templates = resolution.get("templates")
            provider_spec = _analysis_provider_from_payload(resolution.get("provider"))
            raw_classification = resolution.get("classification_provider")
            if raw_classification is not None:
                classification_provider_spec = _analysis_provider_from_payload(
                    raw_classification
                )
        else:
            raw_templates = resolution
        if not isinstance(raw_templates, list):
            raise ValueError("waiting summary templates are invalid")
        templates = [_analysis_template_from_payload(item) for item in raw_templates]
        return self.request_summary(
            media_id,
            templates,
            summary_kind=summary_kind,
            provider_spec=provider_spec,
            classification_provider_spec=classification_provider_spec,
        )

    def activate_waiting_classification(
        self, media_id: str
    ) -> tuple[dict[str, Any], dict[str, Any], bool] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.resolution_json
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE t.media_id = ? AND t.kind = 'classify'
                  AND t.status = 'waiting_transcript'
                  AND s.kind = 'analysis_route'
                  AND s.status = 'waiting_transcript'
                """,
                (media_id,),
            ).fetchone()
        if row is None:
            return None
        resolution = json.loads(str(row["resolution_json"] or "{}"))
        if not isinstance(resolution, dict):
            raise ValueError("waiting classification configuration is invalid")
        raw_templates = resolution.get("templates")
        if not isinstance(raw_templates, list):
            raise ValueError("waiting classification templates are invalid")
        templates = [_analysis_template_from_payload(item) for item in raw_templates]
        provider_spec = _analysis_provider_from_payload(resolution.get("provider"))
        return self.request_classification(
            media_id,
            templates,
            provider_spec=provider_spec,
        )

    def _activate_ready_waiting_summaries(self, media_id: str | None = None) -> None:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT t.media_id, t.kind, t.summary_kind
                FROM processing_targets AS t
                WHERE ((
                    (t.kind = 'classify' OR t.summary_kind IS NOT NULL)
                    AND t.status = 'waiting_transcript'
                    AND EXISTS (
                        SELECT 1 FROM media_transcript_versions AS v
                        WHERE v.media_id = t.media_id AND v.is_current = 1
                    )
                  ) OR (
                    t.summary_kind IS NOT NULL
                    AND t.status = 'waiting_classification'
                    AND EXISTS (
                        SELECT 1
                        FROM media_transcript_versions AS transcript
                        JOIN media_classification_versions AS classification
                          ON classification.media_id = transcript.media_id
                         AND classification.transcript_version_id = transcript.version_id
                         AND classification.is_current = 1
                        WHERE transcript.media_id = t.media_id
                          AND transcript.is_current = 1
                    )
                  )
                ) AND (? IS NULL OR t.media_id = ?)
                """,
                (media_id, media_id),
            ).fetchall()
        for row in rows:
            # ADR-0011: one broken waiting row must not block recovery of the
            # rest (this loop also runs during store construction).
            try:
                if str(row["kind"]) == "classify":
                    self.activate_waiting_classification(str(row["media_id"]))
                else:
                    self.activate_waiting_summary(
                        str(row["media_id"]), str(row["summary_kind"])
                    )
            except (sqlite3.Error, LeaseConflictError, OSError, ValueError) as exc:
                print(
                    "waiting analysis activation deferred:",
                    str(row["media_id"]),
                    str(row["kind"]),
                    exc,
                )
                continue

    def create_relay_transcribe_target(
        self, session_id: str, filename: str, content_sha256: str
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        session_id = str(session_id or "").strip()
        filename = Path(str(filename or "")).name
        if not session_id or not filename or len(content_sha256) != 64:
            raise ValueError("relay session, filename and SHA-256 are required")
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT m.media_id, m.status, s.stage_id, s.status AS stage_status
                FROM media_entries AS m
                JOIN processing_targets AS t ON t.media_id = m.media_id
                JOIN processing_stages AS s ON s.target_id = t.target_id
                WHERE m.platform = 'local' AND m.content_id = ?
                  AND t.kind = 'transcribe' AND s.kind = 'transcribe'
                """,
                (content_sha256,),
            ).fetchone()
            if existing is not None:
                media_id = str(existing["media_id"])
                if (
                    str(existing["status"]) != "completed"
                    and str(existing["stage_status"]) != "leased"
                ):
                    connection.execute(
                        """
                        UPDATE media_entries
                        SET relay_session_id = ?, relay_filename = ?, normalized_url = ?,
                            source_availability = 'available', updated_at = ?
                        WHERE media_id = ?
                        """,
                        (session_id, filename, f"relay:{session_id}", now, media_id),
                    )
                    if str(existing["stage_status"]) == "failed":
                        _requeue_stage(
                            connection,
                            stage_id=str(existing["stage_id"]),
                            updated_at=now,
                            resolution=None,
                        )
                return (
                    self._media_payload(connection, media_id),
                    self._load_transcribe_target(connection, media_id),
                    True,
                )
            media_id, target_id, stage_id = uuid4().hex, uuid4().hex, uuid4().hex
            connection.execute(
                """
                INSERT INTO media_entries (
                    media_id, platform, content_id, normalized_url, title,
                    source_availability, status, relay_session_id, relay_filename,
                    created_at, updated_at
                ) VALUES (?, 'local', ?, ?, ?, 'available', 'queued', ?, ?, ?, ?)
                """,
                (
                    media_id,
                    content_sha256,
                    f"relay:{session_id}",
                    Path(filename).stem,
                    session_id,
                    filename,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO processing_targets (
                    target_id, media_id, kind, status, created_at, updated_at
                ) VALUES (?, ?, 'transcribe', 'queued', ?, ?)
                """,
                (target_id, media_id, now, now),
            )
            connection.execute(
                """
                INSERT INTO processing_stages (
                    stage_id, target_id, kind, status, created_at, updated_at
                ) VALUES (?, ?, 'transcribe', 'queued', ?, ?)
                """,
                (stage_id, target_id, now, now),
            )
            _record_stage_event(connection, stage_id=stage_id, created_at=now)
            return (
                self._media_payload(connection, media_id),
                self._load_transcribe_target(connection, media_id),
                False,
            )

    def create_worker_local_transcribe_target(
        self,
        worker_id: str,
        file_path: str,
        filename: str,
        content_sha256: str,
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        worker_id = _normalize_worker_id(worker_id)
        path = Path(str(file_path or ""))
        filename = Path(str(filename or path.name)).name
        if not path.is_absolute() or not filename or len(content_sha256) != 64:
            raise ValueError("absolute file path, filename and SHA-256 are required")
        now = _utc_now_iso()
        identity = f"{worker_id}:{content_sha256}"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT media_id FROM media_entries WHERE platform = 'worker_local' AND content_id = ?",
                (identity,),
            ).fetchone()
            if existing is not None:
                media_id = str(existing["media_id"])
                return (
                    self._media_payload(connection, media_id),
                    self._load_transcribe_target(connection, media_id),
                    True,
                )
            media_id, target_id, stage_id = uuid4().hex, uuid4().hex, uuid4().hex
            connection.execute(
                """
                INSERT INTO media_entries (
                    media_id, platform, content_id, normalized_url, title,
                    source_availability, status, local_file_path,
                    local_file_sha256, bound_worker_id, created_at, updated_at
                ) VALUES (?, 'worker_local', ?, ?, ?, 'available', 'queued', ?, ?, ?, ?, ?)
                """,
                (
                    media_id,
                    identity,
                    path.as_uri(),
                    Path(filename).stem,
                    str(path),
                    content_sha256,
                    worker_id,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO processing_targets (
                    target_id, media_id, kind, status, created_at, updated_at
                ) VALUES (?, ?, 'transcribe', 'queued', ?, ?)
                """,
                (target_id, media_id, now, now),
            )
            connection.execute(
                """
                INSERT INTO processing_stages (
                    stage_id, target_id, kind, status, created_at, updated_at
                ) VALUES (?, ?, 'transcribe', 'queued', ?, ?)
                """,
                (stage_id, target_id, now, now),
            )
            _record_stage_event(connection, stage_id=stage_id, created_at=now)
            return (
                self._media_payload(connection, media_id),
                self._load_transcribe_target(connection, media_id),
                False,
            )

    def validate_relay_lease(
        self, worker_id: str, lease_id: str, session_id: str
    ) -> dict[str, str]:
        now = _utc_now()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.lease_expires_at, m.content_id, m.relay_filename
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                JOIN media_entries AS m ON m.media_id = t.media_id
                WHERE s.lease_id = ? AND s.worker_id = ? AND s.status = 'leased'
                  AND t.kind = 'transcribe' AND s.kind = 'transcribe'
                  AND m.relay_session_id = ?
                """,
                (lease_id, worker_id, session_id),
            ).fetchone()
        if row is None or datetime.fromisoformat(str(row["lease_expires_at"])) <= now:
            raise LeaseConflictError("lease is not current")
        return {
            "expires_at": str(row["lease_expires_at"]),
            "sha256": str(row["content_id"]),
            "filename": str(row["relay_filename"]),
        }

    def expire_relay_session(self, session_id: str) -> None:
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT s.stage_id, s.status, s.worker_id, s.error_code
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                JOIN media_entries AS m ON m.media_id = t.media_id
                WHERE m.relay_session_id = ? AND t.kind = 'transcribe'
                  AND s.kind = 'transcribe' AND s.status != 'completed'
                """,
                (session_id,),
            ).fetchone()
            if row is not None:
                if (
                    str(row["status"]) == "failed"
                    and str(row["error_code"] or "") == "relay_expired"
                ):
                    return
                if str(row["status"]) == "leased" and row["worker_id"]:
                    _release_worker_slot(
                        connection,
                        str(row["worker_id"]),
                        "transcribe",
                        now,
                        exclude_stage_id=str(row["stage_id"]),
                    )
                connection.execute(
                    """
                    UPDATE processing_stages SET error_code = 'relay_expired',
                        error_message = 'relay recovery period expired', retryable = 0,
                        attention_reason = 'unrecoverable', lease_id = NULL,
                        worker_id = NULL, leased_at = NULL, lease_expires_at = NULL
                    WHERE stage_id = ?
                    """,
                    (row["stage_id"],),
                )
                _set_processing_status(
                    connection, stage_id=str(row["stage_id"]), status="failed", updated_at=now
                )

    def relay_processing_status(self, session_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.status FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                JOIN media_entries AS m ON m.media_id = t.media_id
                WHERE m.relay_session_id = ? AND t.kind = 'transcribe'
                  AND s.kind = 'transcribe'
                """,
                (session_id,),
            ).fetchone()
        return None if row is None else str(row["status"])

    def delete_media(self, media_id: str) -> dict[str, Any]:
        operation_id = uuid4().hex
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            media = self._load_media(connection, media_id)
            reader_table = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'reader_associations'
                """
            ).fetchone()
            reader_association = (
                connection.execute(
                    "SELECT 1 FROM reader_associations WHERE media_id = ? LIMIT 1",
                    (media_id,),
                ).fetchone()
                if reader_table is not None
                else None
            )
            if reader_association is not None:
                raise LeaseConflictError(
                    "media with Reader associations cannot be deleted"
                )
            leased = connection.execute(
                """
                SELECT 1 FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE t.media_id = ? AND s.status = 'leased'
                """,
                (media_id,),
            ).fetchone()
            if leased is not None:
                raise LeaseConflictError("leased media cannot be deleted")
            rows = connection.execute(
                """
                SELECT relative_path FROM media_artifacts WHERE media_id = ?
                UNION ALL
                SELECT relative_path FROM media_summary_versions WHERE media_id = ?
                UNION ALL
                SELECT a.relative_path
                FROM media_transcript_version_artifacts AS a
                JOIN media_transcript_versions AS v ON v.version_id = a.version_id
                WHERE v.media_id = ?
                """,
                (media_id, media_id, media_id),
            ).fetchall()
            relative_paths = sorted({str(row["relative_path"]) for row in rows})
            artifact_root = Path("media_artifacts") / media_id
            if (self.workspace_dir / artifact_root).exists():
                relative_paths.insert(0, str(artifact_root))
            connection.execute(
                """
                INSERT INTO media_deletion_operations (
                    operation_id, media_id, media_json, paths_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'prepared', ?, ?)
                """,
                (
                    operation_id,
                    media_id,
                    json.dumps(media, ensure_ascii=False, sort_keys=True),
                    json.dumps(relative_paths),
                    now,
                    now,
                ),
            )
        self._finish_media_deletion(operation_id)
        with self._connect() as connection:
            status = connection.execute(
                "SELECT status FROM media_deletion_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        media["deletion_status"] = str(status["status"] if status else "deleted")
        return media

    def _finish_media_deletion(self, operation_id: str) -> None:
        with self._connect() as connection:
            operation = connection.execute(
                "SELECT * FROM media_deletion_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        if operation is None or str(operation["status"]) == "deleted":
            return
        staging_root = self.workspace_dir / ".media-deletions" / operation_id
        root = self.workspace_dir.resolve()
        staging_failed = False
        for relative_path in json.loads(str(operation["paths_json"])):
            source = (self.workspace_dir / str(relative_path)).resolve()
            if source != root and root not in source.parents:
                raise ArtifactIntegrityError("media deletion path escapes workspace")
            staged = staging_root / str(relative_path)
            if staged.exists() or not source.exists():
                continue
            staged.parent.mkdir(parents=True, exist_ok=True)
            try:
                source.replace(staged)
            except OSError:
                staging_failed = True
                break
            parent = source.parent
            while parent != root:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM media_entries WHERE media_id = ?",
                (operation["media_id"],),
            )
            connection.execute(
                """
                UPDATE media_deletion_operations
                SET status = 'cleanup_pending', updated_at = ? WHERE operation_id = ?
                """,
                (now, operation_id),
            )
        if staging_failed:
            return
        try:
            shutil.rmtree(staging_root, ignore_errors=False)
        except FileNotFoundError:
            pass
        except OSError:
            return
        with self._connect() as connection:
            connection.execute(
                "UPDATE media_deletion_operations SET status = 'deleted', updated_at = ? WHERE operation_id = ?",
                (_utc_now_iso(), operation_id),
            )

    def _recover_media_deletions(self) -> None:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT operation_id FROM media_deletion_operations WHERE status != 'deleted'"
            ).fetchall()
        for row in rows:
            self._finish_media_deletion(str(row["operation_id"]))

    def list_media(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _requeue_expired_leases(connection, _utc_now_iso())
            rows = connection.execute(
                """
                SELECT media_id
                FROM media_entries
                ORDER BY created_at DESC, media_id DESC
                """
            ).fetchall()
            media_items = [
                self._media_payload(connection, str(row["media_id"]))
                for row in rows
            ]
        return media_items

    def mark_media_completed(self, media_id: str) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._media_payload(connection, media_id)
            connection.execute(
                """
                UPDATE media_entries
                SET completed_at = COALESCE(completed_at, ?), updated_at = ?
                WHERE media_id = ?
                """,
                (now, now, media_id),
            )
            return self._media_payload(connection, media_id)

    def mark_media_uncompleted(self, media_id: str) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._media_payload(connection, media_id)
            connection.execute(
                """
                UPDATE media_entries
                SET completed_at = NULL, updated_at = ?
                WHERE media_id = ? AND completed_at IS NOT NULL
                """,
                (now, media_id),
            )
            return self._media_payload(connection, media_id)

    def media_matches_url(self, media_id: str, url: str) -> bool:
        identity = parse_remote_media(resolve_remote_media_url(url))
        if identity is None:
            raise ValueError("only YouTube and Bilibili media URLs are supported")
        with self._connect() as connection:
            media = self._load_media(connection, media_id)
        return (
            str(media["platform"]) == identity.platform
            and str(media["content_id"]) == identity.content_id
        )

    def ensure_reader_summary(
        self,
        media_id: str,
        template_loader: Callable[[], list[AnalysisTemplate]],
        *,
        provider_spec: AnalysisProviderSpec | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], bool] | None:
        detail = self.media_detail(media_id)
        if not _reader_summary_needs_request(detail):
            return None
        return self.request_summary(
            media_id,
            template_loader(),
            summary_kind="retelling",
            provider_spec=provider_spec,
        )

    def reader_summary_requires_templates(self, url: str) -> bool:
        identity = parse_remote_media(resolve_remote_media_url(url))
        if identity is None:
            raise ValueError("only YouTube and Bilibili media URLs are supported")
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT
                    m.media_id,
                    EXISTS (
                        SELECT 1 FROM media_summary_versions AS v
                        WHERE v.media_id = m.media_id
                          AND v.summary_kind = 'retelling'
                          AND v.is_current = 1
                    ) AS has_current_retelling,
                    (
                        SELECT t.status FROM processing_targets AS t
                        WHERE t.media_id = m.media_id
                          AND t.kind = 'summarize:retelling'
                    ) AS retelling_status
                FROM media_entries AS m
                WHERE m.platform = ? AND m.content_id = ?
                """,
                (identity.platform, identity.content_id),
            ).fetchone()
        if row is None:
            return True
        return not bool(row["has_current_retelling"]) and str(
            row["retelling_status"] or ""
        ) not in {"waiting_transcript", "queued", "processing", "completed"}

    def reader_result_snapshot(self, media_id: str, action: str) -> dict[str, Any]:
        if action == "summarize":
            self.activate_waiting_summary(media_id, "retelling")
        detail = self.media_detail(media_id)
        target_kind = "summarize:retelling" if action == "summarize" else action
        target = next(
            (
                item
                for item in detail["targets"]
                if (
                    action == "summarize"
                    and str(item["kind"]) == "summarize"
                    and item.get("summary_kind") == "retelling"
                )
                or (action != "summarize" and str(item["kind"]) == target_kind)
            ),
            {
                "kind": action,
                "status": "not_requested",
                "updated_at": detail["media"]["updated_at"],
            },
        )
        if action == "summarize":
            target = {**target, "kind": "summarize"}
        current_summary = _current_summary(detail) if action == "summarize" else None
        current_transcript = _select_result_transcript_version(
            current_summary,
            detail["transcript_versions"],
        )
        outputs: dict[str, Any] = {}
        if current_transcript is not None:
            with self._connect() as connection:
                main_transcript, srt, _ = _transcript_version_content(
                    self.workspace_dir,
                    connection,
                    str(current_transcript["version_id"]),
                )
            outputs["main_transcript"] = main_transcript
            outputs["srt"] = srt
        if current_summary is not None:
            outputs["summary"] = current_summary
        updated_candidates = [
            str(target.get("updated_at") or ""),
            str((current_transcript or {}).get("created_at") or ""),
            str((current_summary or {}).get("created_at") or ""),
        ]
        return {
            "media": _reader_media_payload(detail["media"]),
            "result": {
                "media_id": media_id,
                "target": target,
                "source_status": detail["media"]["source_availability"],
                "versions": {
                    "transcript": current_transcript,
                    "summary": current_summary,
                },
                "version_updated_at": max(
                    value for value in updated_candidates if value
                ),
                "outputs": outputs,
            },
        }

    def media_detail(self, media_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _requeue_expired_leases(connection, _utc_now_iso())
        with self._connect() as connection:
            connection.execute("BEGIN")
            media = self._media_payload(connection, media_id)
            targets = connection.execute(
                """
                SELECT target_id, media_id, kind, summary_kind,
                       status, created_at, updated_at
                FROM processing_targets
                WHERE media_id = ?
                ORDER BY created_at, target_id
                """,
                (media_id,),
            ).fetchall()
            stages = connection.execute(
                """
                SELECT
                    s.stage_id, s.target_id, s.kind, s.status, s.worker_id,
                    s.leased_at, s.lease_expires_at,
                    s.error_code, s.error_message, s.attention_reason, s.retryable,
                    s.created_at, s.updated_at
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE t.media_id = ?
                  AND (
                    s.kind NOT IN ('analysis_route', 'analysis_generate')
                    OR s.analysis_run_id IS NULL
                    OR s.analysis_run_id = (
                        SELECT run.run_id FROM media_analysis_runs AS run
                        WHERE run.target_id = s.target_id
                        ORDER BY run.rowid DESC LIMIT 1
                    )
                  )
                ORDER BY s.created_at, s.stage_id
                """,
                (media_id,),
            ).fetchall()
            stage_history = connection.execute(
                """
                SELECT
                    e.event_id, e.stage_id, s.kind, e.status, e.worker_id,
                    e.error_code, e.error_message, e.attention_reason, e.retryable,
                    e.resolution_json,
                    e.created_at AS updated_at
                FROM processing_stage_events AS e
                JOIN processing_stages AS s ON s.stage_id = e.stage_id
                WHERE e.media_id = ?
                ORDER BY e.created_at, e.rowid
                """,
                (media_id,),
            ).fetchall()
            artifacts = connection.execute(
                """
                SELECT artifact_id, media_id, stage_id, kind, sha256, size_bytes, created_at
                FROM media_artifacts
                WHERE media_id = ?
                ORDER BY CASE kind WHEN 'main_transcript' THEN 0 ELSE 1 END, kind
                """,
                (media_id,),
            ).fetchall()
            versions = connection.execute(
                """
                SELECT
                    version_id, version_number AS version, subtitle_source,
                    subtitle_language, selection_basis, is_current, created_at
                FROM media_transcript_versions
                WHERE media_id = ?
                ORDER BY version_number
                """,
                (media_id,),
            ).fetchall()
            subtitle_candidates = connection.execute(
                """
                SELECT c.platform, c.language, c.candidate_type, c.fetched_at,
                       c.raw_identifier, c.selection_basis
                FROM media_subtitle_candidates AS c
                JOIN media_transcript_versions AS v ON v.version_id = c.version_id
                WHERE v.media_id = ?
                ORDER BY v.version_number, c.candidate_id
                """,
                (media_id,),
            ).fetchall()
            analysis_runs = connection.execute(
                """
                SELECT run_id, transcript_version_id, provider, model,
                       provider_config_fingerprint,
                       text_egress, media_egress,
                       run_kind, summary_kind, classification_version_id,
                       route_worker_id, route_model,
                       generation_worker_id, generation_model, content_type,
                       template_id, template_version, status,
                       route_execution_ms + generation_execution_ms AS execution_ms,
                       validator_version, error_message, started_at, completed_at,
                       created_at, updated_at
                FROM media_analysis_runs
                WHERE media_id = ?
                ORDER BY created_at, run_id
                """,
                (media_id,),
            ).fetchall()
            classification_rows = connection.execute(
                """
                SELECT classification.classification_version_id,
                       classification.run_id,
                       classification.transcript_version_id,
                       classification.version_number AS version,
                       classification.content_type,
                       classification.template_id,
                       classification.template_version,
                       classification.provider, classification.model,
                       classification.worker_id, classification.execution_ms,
                       classification.is_current, classification.created_at,
                       template.template_name, template.template_content
                FROM media_classification_versions AS classification
                LEFT JOIN media_analysis_run_templates AS template
                  ON template.run_id = classification.run_id
                 AND template.template_id = classification.template_id
                WHERE classification.media_id = ?
                ORDER BY classification.version_number
                """,
                (media_id,),
            ).fetchall()
            classifications = []
            for row in classification_rows:
                classification = dict(row)
                template_name = classification.pop("template_name", None)
                template_content = classification.pop("template_content", None)
                classification["is_current"] = bool(row["is_current"])
                classification["prompt_title"] = _optional_text(template_name)
                classification["prompt_summary"] = _analysis_template_brief(
                    template_content
                )
                classifications.append(classification)
            current_classification = next(
                (item for item in reversed(classifications) if item["is_current"]),
                None,
            )
            summary_rows = connection.execute(
                """
                SELECT summary.summary_id, summary.run_id,
                       summary.transcript_version_id,
                       summary.version_number AS version, summary.summary_kind,
                       summary.language,
                       summary.title, summary.summary,
                       summary.classification_version_id, summary.is_current,
                       summary.created_at, template.template_name AS prompt_title
                FROM media_summary_versions AS summary
                LEFT JOIN media_analysis_runs AS run ON run.run_id = summary.run_id
                LEFT JOIN media_analysis_run_templates AS template
                  ON template.run_id = run.run_id
                 AND template.template_id = run.template_id
                WHERE summary.media_id = ?
                ORDER BY summary.version_number
                """,
                (media_id,),
            ).fetchall()
            summaries: list[dict[str, Any]] = []
            current_transcript_id = next(
                (
                    str(row["version_id"])
                    for row in reversed(versions)
                    if bool(row["is_current"])
                ),
                None,
            )
            for summary_row in summary_rows:
                summary_payload = dict(summary_row)
                summary_payload["is_current"] = bool(summary_row["is_current"])
                summary_payload["needs_refresh"] = (
                    current_transcript_id is not None
                    and str(summary_row["transcript_version_id"])
                    != current_transcript_id
                )
                summaries.append(summary_payload)
            current_summary = next(
                (
                    row
                    for row in reversed(summary_rows)
                    if bool(row["is_current"])
                    and str(row["summary_kind"]) == "retelling"
                ),
                None,
            ) or next(
                (row for row in reversed(summary_rows) if bool(row["is_current"])),
                None,
            )
            selected_transcript = _select_result_transcript_version(
                current_summary,
                versions,
            )
            displayed_version_id = (
                selected_transcript["version_id"]
                if selected_transcript is not None
                else None
            )
            displayed_transcript = (
                connection.execute(
                    """
                    SELECT version_id, version_number AS version, is_current
                    FROM media_transcript_versions
                    WHERE media_id = ? AND version_id = ?
                    """,
                    (media_id, displayed_version_id),
                ).fetchone()
                if displayed_version_id is not None
                else None
            )
            displayed_artifact_snapshot = (
                _transcript_version_artifact_snapshot(
                    connection,
                    str(displayed_transcript["version_id"]),
                )
                if displayed_transcript is not None
                else []
            )
            displayed_transcript_version = (
                {
                    "version_id": str(displayed_transcript["version_id"]),
                    "version": int(displayed_transcript["version"]),
                    "is_current": bool(displayed_transcript["is_current"]),
                    "bound_summary_id": (
                        str(current_summary["summary_id"])
                        if current_summary is not None
                        else None
                    ),
                }
                if displayed_transcript is not None
                else None
            )
        transcript_segments: list[dict[str, Any]] = []
        displayed_transcript_error: dict[str, str] | None = None
        if displayed_transcript is not None:
            try:
                _, _, transcript_segments = _transcript_artifact_snapshot_content(
                    self.workspace_dir,
                    displayed_artifact_snapshot,
                )
            except ArtifactIntegrityError as exc:
                displayed_transcript_error = {
                    "code": "artifact_integrity_unavailable",
                    "detail": (
                        "displayed transcript integrity is unavailable: "
                        f"{exc}"
                    ),
                }
                media["inbox_status"] = "needs_attention"
                media["attention"] = {
                    "reason": "unrecoverable",
                    "message": str(exc),
                    "retryable": False,
                }
                media["retry_available"] = False
        return {
            "media": media,
            "client_projection": media["client_projection"],
            "targets": [_target_payload(row) for row in targets],
            "stages": [_stage_payload(row) for row in stages],
            "stage_history": [_row_payload(row) for row in stage_history],
            "artifacts": [dict(row) for row in artifacts],
            "transcript_versions": [
                {
                    **dict(row),
                    "is_current": bool(row["is_current"]),
                }
                for row in versions
            ],
            "subtitle_candidates": [dict(row) for row in subtitle_candidates],
            "analysis_runs": [_analysis_run_payload(row) for row in analysis_runs],
            "classifications": classifications,
            "current_classification": current_classification,
            "summaries": summaries,
            "displayed_transcript_version": displayed_transcript_version,
            "displayed_transcript_error": displayed_transcript_error,
            "transcript_segments": transcript_segments,
        }

    def register_worker(
        self,
        worker_id: str,
        capabilities: list[str],
        *,
        software_version: str,
        protocol_version: int = WORKER_PROTOCOL_VERSION,
        model_revisions: dict[str, str],
        slots: dict[str, int],
        mode: str = "remote",
    ) -> dict[str, Any]:
        worker_id = _normalize_worker_id(worker_id)
        normalized = _normalize_worker_capabilities(capabilities)
        software_version = _optional_text(software_version)
        if software_version is None:
            raise ValueError("software_version must not be empty")
        if (
            isinstance(protocol_version, bool)
            or protocol_version != WORKER_PROTOCOL_VERSION
        ):
            raise ValueError(
                f"worker protocol version must be {WORKER_PROTOCOL_VERSION}"
            )
        revisions = _normalize_worker_revisions(model_revisions)
        for capability in normalized:
            if not capability.startswith("analysis."):
                continue
            validate_analysis_model_id(revisions.get(capability))
            parse_analysis_worker_capability(capability)
        normalized_slots = _normalize_worker_slots(slots)
        missing_revisions = set(normalized) - set(revisions)
        if missing_revisions:
            raise ValueError(
                "model_revisions missing capabilities: "
                + ", ".join(sorted(missing_revisions))
            )
        for capability in normalized:
            if (
                capability == "transcribe"
                or capability.startswith("analysis.")
            ) and capability not in normalized_slots:
                raise ValueError(f"slots must report {capability} availability")
        mode = str(mode or "remote").strip().lower()
        if mode not in {"remote", "all_in_one"}:
            raise ValueError("mode must be remote or all_in_one")
        now_dt = _utc_now()
        now = now_dt.isoformat()
        heartbeat_expires_at = (
            now_dt + timedelta(seconds=_WORKER_HEARTBEAT_TIMEOUT_SECONDS)
        ).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            available_slots = dict(normalized_slots)
            for capability in normalized_slots:
                available_slots[capability] = max(
                    0,
                    available_slots[capability]
                    - _active_worker_slot_count(
                        connection, worker_id, capability, now
                    ),
                )
            connection.execute(
                """
                INSERT INTO media_workers (
                    worker_id, capabilities_json, software_version, protocol_version,
                    model_revisions_json, slots_json, slot_capacity_json, mode,
                    registered_at, last_seen_at, heartbeat_expires_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    capabilities_json = excluded.capabilities_json,
                    software_version = excluded.software_version,
                    protocol_version = excluded.protocol_version,
                    model_revisions_json = excluded.model_revisions_json,
                    slots_json = excluded.slots_json,
                    slot_capacity_json = excluded.slot_capacity_json,
                    mode = excluded.mode,
                    last_seen_at = excluded.last_seen_at,
                    heartbeat_expires_at = excluded.heartbeat_expires_at,
                    updated_at = excluded.updated_at
                """,
                (
                    worker_id,
                    json.dumps(normalized, ensure_ascii=False),
                    software_version,
                    protocol_version,
                    json.dumps(revisions, ensure_ascii=False, sort_keys=True),
                    json.dumps(available_slots, ensure_ascii=False, sort_keys=True),
                    json.dumps(normalized_slots, ensure_ascii=False, sort_keys=True),
                    mode,
                    now,
                    now,
                    heartbeat_expires_at,
                    now,
                ),
            )
            return _worker_payload(connection, worker_id, now_dt)

    def active_worker_leases(self, worker_id: str) -> list[dict[str, Any]]:
        worker_id = _normalize_worker_id(worker_id)
        now_dt = _utc_now()
        pending_payloads: list[dict[str, Any] | _AnalysisLeaseSnapshot] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            worker = connection.execute(
                "SELECT worker_id FROM media_workers WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
            if worker is None:
                raise FileNotFoundError(f"worker not found: {worker_id}")
            _requeue_expired_leases(connection, now_dt.isoformat())
            rows = connection.execute(
                """
                SELECT
                    s.lease_id, s.stage_id, s.target_id, s.kind,
                    s.analysis_run_id,
                    s.worker_id, s.leased_at, s.lease_expires_at,
                    s.resolution_json,
                    t.media_id, m.platform, m.content_id, m.normalized_url,
                    m.relay_session_id, m.relay_filename,
                    m.local_file_path, m.local_file_sha256, m.bound_worker_id
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                JOIN media_entries AS m ON m.media_id = t.media_id
                WHERE s.worker_id = ? AND s.status = 'leased'
                ORDER BY s.leased_at, s.stage_id
                """,
                (worker_id,),
            ).fetchall()
            for row in rows:
                if str(row["kind"]) in {"analysis_route", "analysis_generate"}:
                    pending_payloads.append(
                        _capture_analysis_lease_snapshot(
                            connection,
                            stage_id=str(row["stage_id"]),
                        )
                    )
                else:
                    pending_payloads.append(_worker_lease_payload(row))
        payloads: list[dict[str, Any]] = []
        for pending in pending_payloads:
            if isinstance(pending, dict):
                payloads.append(pending)
                continue
            try:
                with self._connect() as connection:
                    payload = _analysis_lease_payload(
                        self.workspace_dir,
                        connection,
                        pending,
                    )
                    current = _capture_analysis_lease_snapshot(
                        connection,
                        stage_id=pending.stage_id,
                    )
                fresh_now = _utc_now()
                if current.lease_identity != pending.lease_identity:
                    raise LeaseConflictError(
                        "analysis lease snapshot changed while restoring payload"
                    )
                if current.input_fingerprint != pending.input_fingerprint:
                    self._compensate_analysis_claim(current)
                    raise LeaseConflictError(
                        "analysis lease input changed while restoring payload"
                    )
                if datetime.fromisoformat(current.expires_at) <= fresh_now:
                    self._compensate_analysis_claim(
                        current,
                        expired_at=fresh_now,
                    )
                    continue
            except Exception:
                self._compensate_analysis_claim(pending)
                raise
            payload["expires_at"] = current.expires_at
            payloads.append(payload)
        return payloads

    def list_workers(self) -> list[dict[str, Any]]:
        now_dt = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _requeue_expired_leases(connection, now_dt.isoformat())
            rows = connection.execute(
                "SELECT worker_id FROM media_workers ORDER BY registered_at, worker_id"
            ).fetchall()
            return [
                _worker_payload(connection, str(row["worker_id"]), now_dt)
                for row in rows
            ]

    def heartbeat_worker(
        self,
        worker_id: str,
        lease_ids: list[str],
        *,
        slots: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        worker_id = _normalize_worker_id(worker_id)
        normalized_lease_ids = list(
            dict.fromkeys(str(item or "").strip() for item in lease_ids)
        )
        if any(not lease_id for lease_id in normalized_lease_ids):
            raise ValueError("lease_ids must contain non-empty strings")
        normalized_slots = _normalize_worker_slots(slots) if slots is not None else None
        renewed: list[dict[str, str]] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            worker = connection.execute(
                "SELECT worker_id FROM media_workers WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
            if worker is None:
                raise FileNotFoundError(f"worker not found: {worker_id}")
            now_dt = _utc_now()
            now = now_dt.isoformat()
            expires_at = (
                now_dt + timedelta(seconds=_LEASE_DURATION_SECONDS)
            ).isoformat()
            for lease_id in normalized_lease_ids:
                row = connection.execute(
                    """
                    SELECT lease_expires_at
                    FROM processing_stages
                    WHERE lease_id = ? AND worker_id = ? AND status = 'leased'
                    """,
                    (lease_id, worker_id),
                ).fetchone()
                if row is None:
                    raise LeaseConflictError("lease is not current")
                if datetime.fromisoformat(str(row["lease_expires_at"])) <= now_dt:
                    raise LeaseConflictError("lease has expired")
                connection.execute(
                    """
                    UPDATE processing_stages
                    SET lease_expires_at = ?, updated_at = ?
                    WHERE lease_id = ? AND worker_id = ? AND status = 'leased'
                    """,
                    (expires_at, now, lease_id, worker_id),
                )
                renewed.append({"lease_id": lease_id, "expires_at": expires_at})
            _touch_worker(
                connection,
                worker_id,
                now_dt,
                slots=normalized_slots,
            )
            return {
                "worker": _worker_payload(connection, worker_id, now_dt),
                "leases": renewed,
            }

    def claim_work(self, worker_id: str) -> dict[str, Any] | None:
        worker_id = _normalize_worker_id(worker_id)
        analysis_snapshot: _AnalysisLeaseSnapshot | None = None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now_dt = _utc_now()
            now = now_dt.isoformat()
            _requeue_expired_leases(connection, now)
            worker = connection.execute(
                """
                SELECT capabilities_json, slots_json, model_revisions_json
                FROM media_workers WHERE worker_id = ?
                """,
                (worker_id,),
            ).fetchone()
            if worker is None:
                raise FileNotFoundError(f"worker not found: {worker_id}")
            voice_schema = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'voice_profile_jobs'
                """
            ).fetchone()
            if voice_schema is not None:
                voice_active = connection.execute(
                    """
                    SELECT 1 FROM voice_profile_jobs
                    WHERE worker_id = ? AND status = 'leased'
                      AND lease_expires_at > ?
                    """,
                    (worker_id, now),
                ).fetchone()
                if voice_active is not None:
                    return None
            capabilities = set(json.loads(str(worker["capabilities_json"])))
            slots = json.loads(str(worker["slots_json"] or "{}"))
            can_transcribe = (
                "transcribe" in capabilities
                and int(slots.get("transcribe", 0)) > 0
            )
            analysis_capabilities = {
                capability
                for capability in capabilities
                if capability.startswith("analysis.")
            }
            if not can_transcribe and not analysis_capabilities:
                return None
            revisions = json.loads(str(worker["model_revisions_json"] or "{}"))
            if realtime_work_pending(connection, worker_id):
                return None
            expires_at = (
                now_dt + timedelta(seconds=_LEASE_DURATION_SECONDS)
            ).isoformat()
            _touch_worker(connection, worker_id, now_dt)
            candidate_rows = connection.execute(
                """
                SELECT
                    s.stage_id, s.target_id, s.kind, s.analysis_run_id,
                    s.resolution_json,
                    t.media_id, m.platform, m.content_id, m.normalized_url,
                    m.relay_session_id, m.relay_filename,
                    m.local_file_path, m.local_file_sha256, m.bound_worker_id,
                    r.provider AS analysis_provider,
                    r.model AS analysis_model,
                    r.provider_config_fingerprint AS analysis_provider_config_fingerprint
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                JOIN media_entries AS m ON m.media_id = t.media_id
                LEFT JOIN media_analysis_runs AS r ON r.run_id = s.analysis_run_id
                WHERE s.status = 'queued'
                  AND (
                    s.kind != 'transcribe'
                    OR m.bound_worker_id IS NULL OR m.bound_worker_id = ?
                  )
                ORDER BY
                    CASE
                        WHEN EXISTS (
                            SELECT 1 FROM media_discoveries AS automatic
                            WHERE automatic.media_id = m.media_id
                              AND automatic.source_kind = 'subscription'
                        ) AND NOT EXISTS (
                            SELECT 1 FROM media_discoveries AS requested
                            WHERE requested.media_id = m.media_id
                              AND requested.source_kind != 'subscription'
                        ) THEN 1
                        ELSE 0
                    END,
                    s.created_at, s.stage_id
                """,
                (worker_id,),
            ).fetchall()
            row = None
            capability = ""
            selected_model = ""
            for candidate in candidate_rows:
                kind = str(candidate["kind"])
                if kind == "transcribe":
                    if can_transcribe:
                        row = candidate
                        capability = "transcribe"
                        break
                    continue
                if kind not in {"analysis_route", "analysis_generate"}:
                    continue
                provider = str(candidate["analysis_provider"] or "")
                requested_model = str(candidate["analysis_model"] or "")
                candidate_capability = analysis_worker_capability(
                    provider,
                    candidate["analysis_provider_config_fingerprint"],
                )
                if not requested_model:
                    continue
                if (
                    candidate_capability in capabilities
                    and int(slots.get(candidate_capability, 0)) > 0
                    and _worker_supports_analysis_model(
                        revisions,
                        candidate_capability,
                        requested_model,
                    )
                ):
                    row = candidate
                    capability = candidate_capability
                    selected_model = requested_model
                    break
            if row is None:
                queued_kinds = {
                    str(item["kind"])
                    for item in connection.execute(
                        "SELECT kind FROM processing_stages WHERE status = 'queued'"
                    ).fetchall()
                }
                has_queued_capability = (
                    "transcribe" in queued_kinds and "transcribe" in capabilities
                ) or (
                    bool(queued_kinds & {"analysis_route", "analysis_generate"})
                    and bool(analysis_capabilities)
                )
                if queued_kinds and not has_queued_capability:
                    raise WorkerCapabilityError(
                        "worker does not provide a capability required by queued work"
                    )
                return None
            lease_id = uuid4().hex
            connection.execute(
                """
                UPDATE processing_stages
                SET lease_id = ?, worker_id = ?, leased_at = ?, lease_expires_at = ?
                WHERE stage_id = ?
                """,
                (lease_id, worker_id, now, expires_at, row["stage_id"]),
            )
            slots[capability] = max(0, int(slots[capability]) - 1)
            connection.execute(
                """
                UPDATE media_workers SET slots_json = ?, updated_at = ?
                WHERE worker_id = ?
                """,
                (
                    json.dumps(slots, ensure_ascii=False, sort_keys=True),
                    now,
                    worker_id,
                ),
            )
            if capability == "transcribe":
                _set_processing_status(
                    connection,
                    stage_id=str(row["stage_id"]),
                    status="leased",
                    updated_at=now,
                )
                payload = _worker_lease_payload(
                    row,
                    lease_id=lease_id,
                    worker_id=worker_id,
                    leased_at=now,
                    expires_at=expires_at,
                )
            else:
                if str(row["kind"]) == "analysis_route":
                    connection.execute(
                        """
                        UPDATE media_analysis_runs
                        SET model = COALESCE(model, ?),
                            route_model = COALESCE(route_model, ?),
                            route_worker_id = ?,
                            status = 'routing', updated_at = ?
                        WHERE run_id = ?
                        """,
                        (
                            selected_model,
                            selected_model,
                            worker_id,
                            now,
                            row["analysis_run_id"],
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE media_analysis_runs
                        SET model = COALESCE(model, ?),
                            generation_model = ?, generation_worker_id = ?,
                            status = 'generating', updated_at = ?
                        WHERE run_id = ?
                        """,
                        (
                            selected_model,
                            selected_model,
                            worker_id,
                            now,
                            row["analysis_run_id"],
                        ),
                    )
                _set_analysis_stage_status(
                    connection,
                    stage_id=str(row["stage_id"]),
                    status="leased",
                    target_status="processing",
                    updated_at=now,
                )
                analysis_snapshot = _capture_analysis_lease_snapshot(
                    connection,
                    stage_id=str(row["stage_id"]),
                )
        if analysis_snapshot is not None:
            try:
                with self._connect() as connection:
                    payload = _analysis_lease_payload(
                        self.workspace_dir,
                        connection,
                        analysis_snapshot,
                    )
                    current_snapshot = _capture_analysis_lease_snapshot(
                        connection,
                        stage_id=analysis_snapshot.stage_id,
                    )
                fresh_now = _utc_now()
                if current_snapshot.lease_identity != analysis_snapshot.lease_identity:
                    raise LeaseConflictError(
                        "analysis lease snapshot changed while building payload"
                    )
                if (
                    current_snapshot.input_fingerprint
                    != analysis_snapshot.input_fingerprint
                ):
                    self._compensate_analysis_claim(current_snapshot)
                    raise LeaseConflictError(
                        "analysis lease input changed while building payload"
                    )
                if datetime.fromisoformat(current_snapshot.expires_at) <= fresh_now:
                    self._compensate_analysis_claim(
                        current_snapshot,
                        expired_at=fresh_now,
                    )
                    return None
                payload["expires_at"] = current_snapshot.expires_at
            except Exception:
                self._compensate_analysis_claim(analysis_snapshot)
                raise
        return payload

    def _compensate_analysis_claim(
        self,
        snapshot: _AnalysisLeaseSnapshot,
        *,
        expired_at: datetime | None = None,
    ) -> bool:
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                current = _capture_analysis_lease_snapshot(
                    connection,
                    stage_id=snapshot.stage_id,
                )
            except LeaseConflictError:
                return False
            if current != snapshot:
                return False
            if (
                expired_at is not None
                and datetime.fromisoformat(current.expires_at) > expired_at
            ):
                return False
            if expired_at is not None:
                expired_row = connection.execute(
                    """
                    SELECT s.stage_id, s.kind, s.worker_id, s.analysis_run_id,
                           s.target_id, r.provider,
                           r.provider_config_fingerprint
                    FROM processing_stages AS s
                    LEFT JOIN media_analysis_runs AS r
                      ON r.run_id = s.analysis_run_id
                    WHERE s.stage_id = ?
                    """,
                    (snapshot.stage_id,),
                ).fetchone()
                if expired_row is None:
                    return False
                _restore_expired_stage(connection, expired_row, now)
                return True
            run = connection.execute(
                """
                SELECT provider, provider_config_fingerprint
                FROM media_analysis_runs WHERE run_id = ?
                """,
                (snapshot.run_id,),
            ).fetchone()
            if run is None:
                return False
            _release_worker_slot(
                connection,
                snapshot.worker_id,
                analysis_worker_capability(
                    run["provider"],
                    run["provider_config_fingerprint"],
                ),
                now,
                exclude_stage_id=snapshot.stage_id,
            )
            _clear_stage_lease(connection, snapshot.stage_id)
            _set_analysis_stage_status(
                connection,
                stage_id=snapshot.stage_id,
                status="queued",
                target_status="queued",
                updated_at=now,
            )
            if snapshot.kind == "analysis_route":
                connection.execute(
                    """
                    UPDATE media_analysis_runs
                    SET route_worker_id = NULL, status = 'queued', updated_at = ?
                    WHERE run_id = ?
                    """,
                    (now, snapshot.run_id),
                )
            else:
                connection.execute(
                    """
                    UPDATE media_analysis_runs
                    SET generation_model = NULL, generation_worker_id = NULL,
                        status = 'generation_queued', updated_at = ?
                    WHERE run_id = ?
                    """,
                    (now, snapshot.run_id),
                )
            return True

    def complete_transcribe(
        self,
        worker_id: str,
        lease_id: str,
        main_transcript: str,
        srt: str,
        *,
        subtitle_source: str = "local_asr",
        subtitle_language: str | None = None,
        source_subtitle: str | None = None,
        source_subtitle_format: str | None = None,
        media_duration_seconds: float | None = None,
        title: str | None = None,
        creator: str | None = None,
        published_at: str | None = None,
        download_provider: str | None = None,
        transcript_metrics: dict[str, Any] | None = None,
        verified_platform_caption: PlatformCaption | None = None,
    ) -> dict[str, Any]:
        if not str(main_transcript or "").strip():
            raise ValueError("main_transcript must not be empty")
        if not str(srt or "").strip():
            raise ValueError("srt must not be empty")
        if len(main_transcript.encode("utf-8")) > MAX_TRANSCRIPT_BYTES:
            raise ValueError("main_transcript exceeds size limit")
        if len(srt.encode("utf-8")) > MAX_SRT_BYTES:
            raise ValueError("srt exceeds size limit")
        subtitle_source = str(subtitle_source or "").strip()
        if subtitle_source not in {"platform_human", "platform_auto", "local_asr"}:
            raise ValueError(
                "subtitle_source must be platform_human, platform_auto or local_asr"
            )
        subtitle_language = _optional_text(subtitle_language)
        if subtitle_language is not None and len(subtitle_language) > 64:
            raise ValueError("subtitle_language is too long")
        if source_subtitle is not None:
            if not isinstance(source_subtitle, str) or not source_subtitle.strip():
                raise ValueError("source_subtitle must not be empty")
            if len(source_subtitle.encode("utf-8")) > MAX_SOURCE_SUBTITLE_BYTES:
                raise ValueError("source_subtitle exceeds size limit")
        source_subtitle_format = _optional_text(source_subtitle_format)
        media_metadata = normalize_media_metadata(
            {
                "title": title,
                "creator": creator,
                "published_at": published_at,
            }
        )
        download_provider = _optional_text(download_provider)
        transcript_metrics_json = None
        if transcript_metrics is not None:
            if not isinstance(transcript_metrics, dict):
                raise ValueError("transcript_metrics must be an object")
            transcript_metrics_json = json.dumps(
                transcript_metrics, ensure_ascii=False, sort_keys=True
            )
            if len(transcript_metrics_json.encode("utf-8")) > MAX_TRANSCRIPT_METRICS_BYTES:
                raise ValueError("transcript_metrics exceeds size limit")
        if subtitle_source.startswith("platform_"):
            if source_subtitle is None or source_subtitle_format not in {
                "srt",
                "vtt",
                "json3",
            }:
                raise ValueError(
                    "platform subtitles require source_subtitle and a supported format"
                )
            if verified_platform_caption is None:
                raise ValueError("platform subtitles require Hub-verified provenance")
            if verified_platform_caption.subtitle_source != subtitle_source:
                raise ValueError("platform subtitle source does not match Hub verification")
            if verified_platform_caption.raw_subtitle != source_subtitle:
                raise ValueError("platform source subtitle does not match Hub verification")
            if verified_platform_caption.raw_format != source_subtitle_format:
                raise ValueError("platform subtitle format does not match Hub verification")
            if verified_platform_caption.main_transcript != main_transcript:
                raise ValueError("main_transcript does not match Hub verification")
            if verified_platform_caption.srt != srt:
                raise ValueError("srt does not match Hub verification")
            if not all(
                (
                    verified_platform_caption.platform,
                    verified_platform_caption.track_id,
                    verified_platform_caption.fetched_at,
                    verified_platform_caption.selection_basis,
                )
            ):
                raise ValueError("Hub-verified platform audit evidence is incomplete")
            validate_platform_caption_submission(
                raw_subtitle=source_subtitle,
                raw_format=source_subtitle_format,
                main_transcript=main_transcript,
                srt=srt,
                original_language=verified_platform_caption.original_language,
                track_language=verified_platform_caption.track_language,
                is_translated=False,
            )
            subtitle_language = verified_platform_caption.language
            media_duration_seconds = verified_platform_caption.media_duration_seconds
            if media_duration_seconds is None:
                raise ValueError("Hub-verified platform duration is required")
        elif source_subtitle is not None or source_subtitle_format is not None:
            raise ValueError("local ASR must not include a platform source subtitle")

        written_paths: list[Path] = []
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """
                    SELECT s.stage_id, s.target_id, s.lease_expires_at,
                           s.resolution_json, t.media_id, m.platform
                    FROM processing_stages AS s
                    JOIN processing_targets AS t ON t.target_id = s.target_id
                    JOIN media_entries AS m ON m.media_id = t.media_id
                    WHERE
                        s.lease_id = ? AND s.worker_id = ? AND s.status = 'leased'
                    """,
                    (lease_id, worker_id),
                ).fetchone()
                if row is None:
                    raise LeaseConflictError("lease is not current")
                now_dt = _utc_now()
                now = now_dt.isoformat()
                expires_at = datetime.fromisoformat(str(row["lease_expires_at"]))
                if expires_at <= now_dt:
                    raise LeaseConflictError("lease has expired")
                if (
                    verified_platform_caption is not None
                    and verified_platform_caption.platform != str(row["platform"])
                ):
                    raise ValueError("platform caption evidence is for a different platform")
                _touch_worker(connection, worker_id, now_dt)
                _release_worker_slot(
                    connection,
                    worker_id,
                    "transcribe",
                    now,
                    exclude_stage_id=str(row["stage_id"]),
                )
                _validate_transcript_and_srt(
                    main_transcript,
                    srt,
                    media_duration_seconds=media_duration_seconds,
                )

                media_id = str(row["media_id"])
                stage_id = str(row["stage_id"])
                resolution = (
                    json.loads(str(row["resolution_json"]))
                    if row["resolution_json"]
                    else {}
                )
                selection_basis = (
                    verified_platform_caption.selection_basis
                    if verified_platform_caption is not None
                    else "forced_local_asr"
                    if resolution.get("force_local_asr") is True
                    else "local_asr_fallback"
                )
                _publish_transcript_version(
                    self.workspace_dir,
                    connection,
                    media_id=media_id,
                    stage_id=stage_id,
                    main_transcript=main_transcript,
                    srt=srt,
                    subtitle_source=subtitle_source,
                    subtitle_language=subtitle_language,
                    selection_basis=selection_basis,
                    created_at=now,
                    source_subtitle=source_subtitle,
                    source_subtitle_format=source_subtitle_format,
                    verified_platform_caption=verified_platform_caption,
                    platform=str(row["platform"]),
                    cleanup_paths=written_paths,
                )

                _set_processing_status(
                    connection,
                    stage_id=stage_id,
                    status="completed",
                    updated_at=now,
                )
                connection.execute(
                    """
                    UPDATE media_entries
                    SET title = COALESCE(?, title),
                        creator = COALESCE(?, creator),
                        published_at = COALESCE(?, published_at),
                        duration_seconds = ?,
                        download_provider = COALESCE(?, download_provider),
                        transcript_metrics_json = COALESCE(?, transcript_metrics_json),
                        subtitle_source = ?, subtitle_language = ?,
                        source_availability = 'available', updated_at = ?
                    WHERE media_id = ?
                    """,
                    (
                        media_metadata["title"],
                        media_metadata["creator"],
                        media_metadata["published_at"],
                        float(media_duration_seconds),
                        download_provider,
                        transcript_metrics_json,
                        subtitle_source,
                        subtitle_language,
                        now,
                        media_id,
                    ),
                )
        except Exception:
            for path in written_paths:
                path.unlink(missing_ok=True)
            raise
        try:
            self._activate_ready_waiting_summaries(media_id)
        except (sqlite3.Error, ValueError) as exc:
            print(
                "transcript accepted; waiting analysis activation will retry:",
                exc,
            )
        return self.media_detail(media_id)

    def leased_stage_kind(self, worker_id: str, lease_id: str) -> str:
        expired = False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now_dt = _utc_now()
            now = now_dt.isoformat()
            row = connection.execute(
                """
                SELECT s.stage_id, s.kind, s.worker_id, s.analysis_run_id,
                       s.target_id, s.lease_expires_at,
                       r.provider, r.provider_config_fingerprint
                FROM processing_stages AS s
                LEFT JOIN media_analysis_runs AS r ON r.run_id = s.analysis_run_id
                WHERE s.worker_id = ? AND s.lease_id = ? AND s.status = 'leased'
                """,
                (worker_id, lease_id),
            ).fetchone()
            if row is None:
                raise LeaseConflictError("lease is not current")
            kind = str(row["kind"])
            if datetime.fromisoformat(str(row["lease_expires_at"])) <= now_dt:
                expired = True
                _restore_expired_stage(connection, row, now)
        if expired:
            raise LeaseConflictError("lease has expired")
        return kind

    def complete_analysis_route(
        self,
        worker_id: str,
        lease_id: str,
        route_output: str,
        *,
        execution_ms: int,
    ) -> dict[str, Any]:
        execution_ms = _analysis_execution_ms(execution_ms)
        now_dt = _utc_now()
        now = now_dt.isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT s.stage_id, s.target_id, s.analysis_run_id,
                       s.lease_expires_at, t.media_id, t.kind AS target_kind,
                       r.provider, r.route_model,
                       r.run_kind, r.transcript_version_id,
                       r.provider_config_fingerprint,
                       w.model_revisions_json
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                JOIN media_analysis_runs AS r ON r.run_id = s.analysis_run_id
                JOIN media_workers AS w ON w.worker_id = s.worker_id
                WHERE s.worker_id = ? AND s.lease_id = ?
                  AND s.status = 'leased' AND s.kind = 'analysis_route'
                """,
                (worker_id, lease_id),
            ).fetchone()
            if row is None:
                raise LeaseConflictError("lease is not a current analysis route")
            if datetime.fromisoformat(str(row["lease_expires_at"])) <= now_dt:
                raise LeaseConflictError("lease has expired")
            template_rows = connection.execute(
                """
                SELECT template_id, content_type, template_version
                FROM media_analysis_run_templates WHERE run_id = ?
                """,
                (row["analysis_run_id"],),
            ).fetchall()
            selected_id = parse_route_output(
                route_output,
                {str(item["template_id"]) for item in template_rows},
            )
            selected = next(
                item
                for item in template_rows
                if str(item["template_id"]) == selected_id
            )
            revisions = json.loads(str(row["model_revisions_json"] or "{}"))
            capability = analysis_worker_capability(
                row["provider"],
                row["provider_config_fingerprint"],
            )
            model = str(row["route_model"] or "").strip()
            if not model or not _worker_supports_analysis_model(
                revisions,
                capability,
                model,
            ):
                raise LeaseConflictError(
                    "worker no longer reports the selected analysis model"
                )
            _touch_worker(connection, worker_id, now_dt)
            _release_worker_slot(
                connection,
                worker_id,
                capability,
                now,
                exclude_stage_id=str(row["stage_id"]),
            )
            _clear_stage_lease(connection, str(row["stage_id"]))
            classification_version_id = uuid4().hex
            version_row = connection.execute(
                """
                SELECT COALESCE(MAX(version_number), 0) + 1 AS next_version
                FROM media_classification_versions WHERE media_id = ?
                """,
                (row["media_id"],),
            ).fetchone()
            connection.execute(
                """
                UPDATE media_classification_versions
                SET is_current = 0 WHERE media_id = ?
                """,
                (row["media_id"],),
            )
            connection.execute(
                """
                INSERT INTO media_classification_versions(
                    classification_version_id, run_id, media_id,
                    transcript_version_id, version_number, content_type,
                    template_id, template_version, provider, model,
                    worker_id, execution_ms, is_current, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    classification_version_id,
                    row["analysis_run_id"],
                    row["media_id"],
                    row["transcript_version_id"],
                    int(version_row["next_version"]),
                    selected["content_type"],
                    selected_id,
                    selected["template_version"],
                    row["provider"],
                    model,
                    worker_id,
                    execution_ms,
                    now,
                ),
            )
            classification_only = str(row["target_kind"]) == "classify"
            if not classification_only:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO processing_targets(
                        target_id, media_id, kind, status, created_at, updated_at
                    ) VALUES (?, ?, 'classify', 'completed', ?, ?)
                    """,
                    (uuid4().hex, row["media_id"], now, now),
                )
            _set_analysis_stage_status(
                connection,
                stage_id=str(row["stage_id"]),
                status="completed",
                target_status="completed" if classification_only else "processing",
                updated_at=now,
            )
            connection.execute(
                """
                UPDATE media_analysis_runs
                SET model = ?, route_model = ?, route_worker_id = ?,
                    content_type = ?, template_id = ?,
                    template_version = ?, classification_version_id = ?,
                    status = ?,
                    route_execution_ms = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (
                    model,
                    model,
                    worker_id,
                    selected["content_type"],
                    selected_id,
                    selected["template_version"],
                    classification_version_id,
                    "completed" if classification_only else "generation_queued",
                    execution_ms,
                    now,
                    row["analysis_run_id"],
                ),
            )
            media_id = str(row["media_id"])
            if not classification_only:
                generation_stage_id = uuid4().hex
                existing_generation = connection.execute(
                    """
                    SELECT stage_id FROM processing_stages
                    WHERE target_id = ? AND kind = 'analysis_generate'
                    """,
                    (row["target_id"],),
                ).fetchone()
                if existing_generation is None:
                    connection.execute(
                        """
                        INSERT INTO processing_stages (
                            stage_id, target_id, kind, status, analysis_run_id,
                            created_at, updated_at
                        ) VALUES (?, ?, 'analysis_generate', 'queued', ?, ?, ?)
                        """,
                        (
                            generation_stage_id,
                            row["target_id"],
                            row["analysis_run_id"],
                            now,
                            now,
                        ),
                    )
                else:
                    generation_stage_id = str(existing_generation["stage_id"])
                    _assert_stage_transition(
                        connection,
                        stage_id=generation_stage_id,
                        status="queued",
                    )
                    connection.execute(
                        """
                        UPDATE processing_stages
                        SET status = 'queued', analysis_run_id = ?, lease_id = NULL,
                            worker_id = NULL, leased_at = NULL, lease_expires_at = NULL,
                            error_code = NULL, error_message = NULL,
                            attention_reason = NULL, retryable = NULL,
                            resolution_json = NULL, updated_at = ?
                        WHERE stage_id = ?
                        """,
                        (row["analysis_run_id"], now, generation_stage_id),
                    )
                _record_stage_event(
                    connection, stage_id=generation_stage_id, created_at=now
                )
        if classification_only:
            self._activate_ready_waiting_summaries(media_id)
        return self.media_detail(media_id)

    def complete_analysis_generation(
        self,
        worker_id: str,
        lease_id: str,
        analysis_result: dict[str, Any],
        *,
        execution_ms: int,
    ) -> dict[str, Any]:
        if not isinstance(analysis_result, dict):
            raise ValueError("analysis_result must be an object")
        encoded_result = json.dumps(
            analysis_result, ensure_ascii=False, sort_keys=True
        ).encode("utf-8")
        if len(encoded_result) > MAX_ANALYSIS_RESULT_BYTES:
            raise ValueError("analysis_result exceeds size limit")
        execution_ms = _analysis_execution_ms(execution_ms)
        temporary_path: Path | None = None
        final_path: Path | None = None
        quarantine_paths: list[Path] = []
        try:
            with self._connect() as connection:
                context = _load_generation_completion_context(
                    connection,
                    worker_id=worker_id,
                    lease_id=lease_id,
                    now=_utc_now(),
                )
            normalized = validate_generation_result(analysis_result)
            artifact_bytes = normalized["summary"].encode("utf-8")
            summary_dir = (
                self.workspace_dir
                / "media_artifacts"
                / context.snapshot.media_id
                / "summaries"
            )
            temporary_path = summary_dir / (
                f".{context.snapshot.run_id}.{uuid4().hex}.tmp"
            )
            digest, size_bytes = _write_verified_temporary(
                temporary_path,
                artifact_bytes,
            )
            now_dt = _utc_now()
            now = now_dt.isoformat()
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                current = _load_generation_completion_context(
                    connection,
                    worker_id=worker_id,
                    lease_id=lease_id,
                    now=now_dt,
                )
                if (
                    current.snapshot.lease_identity
                    != context.snapshot.lease_identity
                    or current.snapshot.input_fingerprint
                    != context.snapshot.input_fingerprint
                ):
                    raise LeaseConflictError(
                        "analysis generation snapshot changed before commit"
                    )
                media_id = context.snapshot.media_id
                version_row = connection.execute(
                    """
                    SELECT COALESCE(MAX(version_number), 0) + 1 AS next_version
                    FROM media_summary_versions WHERE media_id = ?
                    """,
                    (media_id,),
                ).fetchone()
                version_number = int(version_row["next_version"])
                summary_id = uuid4().hex
                relative_path = (
                    Path("media_artifacts")
                    / media_id
                    / "summaries"
                    / f"{version_number:04d}.md"
                )
                candidate_path = self.workspace_dir / relative_path
                if candidate_path.exists():
                    quarantine_path = self._quarantine_summary_publish_file(
                        connection,
                        candidate_path,
                    )
                    if quarantine_path is None and candidate_path.exists():
                        raise ArtifactIntegrityError(
                            "analysis summary version path already exists"
                        )
                    if quarantine_path is not None:
                        quarantine_paths.append(quarantine_path)
                temporary_path.replace(candidate_path)
                temporary_path = None
                final_path = candidate_path
                _fsync_directory(candidate_path.parent)
                connection.execute(
                    """
                    UPDATE media_summary_versions SET is_current = 0
                    WHERE media_id = ? AND summary_kind = ?
                    """,
                    (media_id, context.summary_kind),
                )
                connection.execute(
                    """
                    INSERT INTO media_summary_versions (
                        summary_id, run_id, media_id, transcript_version_id,
                        version_number, summary_kind, language, title, summary,
                        relative_path, sha256, size_bytes,
                        classification_version_id, is_current, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        summary_id,
                        context.snapshot.run_id,
                        media_id,
                        context.transcript_version_id,
                        version_number,
                        context.summary_kind,
                        normalized["language"],
                        normalized["title"],
                        normalized["summary"],
                        str(relative_path),
                        digest,
                        size_bytes,
                        context.classification_version_id,
                        now,
                    ),
                )
                _touch_worker(connection, worker_id, now_dt)
                _release_worker_slot(
                    connection,
                    worker_id,
                    context.capability,
                    now,
                    exclude_stage_id=context.snapshot.stage_id,
                )
                _clear_stage_lease(connection, context.snapshot.stage_id)
                _set_analysis_stage_status(
                    connection,
                    stage_id=context.snapshot.stage_id,
                    status="completed",
                    target_status="completed",
                    updated_at=now,
                )
                connection.execute(
                    """
                    UPDATE media_analysis_runs
                    SET status = 'completed', generation_model = ?,
                        generation_worker_id = ?,
                        validator_version = ?, generation_execution_ms = ?,
                        completed_at = ?, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (
                        context.generation_model,
                        worker_id,
                        normalized["validator_version"],
                        execution_ms,
                        now,
                        now,
                        context.snapshot.run_id,
                    ),
                )
        except Exception:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            if final_path is not None:
                final_path.unlink(missing_ok=True)
                _fsync_directory(final_path.parent)
            for quarantine_path in quarantine_paths:
                quarantine_path.unlink(missing_ok=True)
            raise
        for quarantine_path in quarantine_paths:
            try:
                quarantine_path.unlink(missing_ok=True)
            except OSError:
                pass
        return self.media_detail(media_id)

    def fail_work(
        self,
        worker_id: str,
        lease_id: str,
        *,
        error_code: str,
        message: str,
        retryable: bool,
        execution_ms: int = 0,
        lease_kind: str | None = None,
    ) -> dict[str, Any]:
        kind = lease_kind or self.leased_stage_kind(worker_id, lease_id)
        if kind == "transcribe":
            return self.fail_transcribe(
                worker_id,
                lease_id,
                error_code=error_code,
                message=message,
                retryable=retryable,
            )
        if kind not in {"analysis_route", "analysis_generate"}:
            raise LeaseConflictError("lease kind cannot be failed by media Worker")
        error_code = str(error_code or "").strip()
        message = str(message or "").strip()
        if error_code != "analysis_failed":
            raise ValueError("analysis Worker failures must use analysis_failed")
        if not message:
            raise ValueError("message must not be empty")
        message = _public_worker_failure_message(error_code, message)
        execution_ms = _analysis_execution_ms(execution_ms)
        now_dt = _utc_now()
        now = now_dt.isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT s.stage_id, s.kind, s.analysis_run_id,
                       s.lease_expires_at, t.media_id,
                       r.provider, r.provider_config_fingerprint
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                JOIN media_analysis_runs AS r ON r.run_id = s.analysis_run_id
                WHERE s.worker_id = ? AND s.lease_id = ? AND s.status = 'leased'
                  AND s.kind IN ('analysis_route', 'analysis_generate')
                """,
                (worker_id, lease_id),
            ).fetchone()
            if row is None:
                raise LeaseConflictError("lease is not current")
            if datetime.fromisoformat(str(row["lease_expires_at"])) <= now_dt:
                raise LeaseConflictError("lease has expired")
            _touch_worker(connection, worker_id, now_dt)
            _release_worker_slot(
                connection,
                worker_id,
                analysis_worker_capability(
                    row["provider"],
                    row["provider_config_fingerprint"],
                ),
                now,
                exclude_stage_id=str(row["stage_id"]),
            )
            _clear_stage_lease(connection, str(row["stage_id"]))
            connection.execute(
                """
                UPDATE processing_stages
                SET error_code = ?, error_message = ?, retryable = ?,
                    attention_reason = NULL
                WHERE stage_id = ?
                """,
                (error_code, message, 1 if retryable else 0, row["stage_id"]),
            )
            _set_analysis_stage_status(
                connection,
                stage_id=str(row["stage_id"]),
                status="failed",
                target_status="failed",
                updated_at=now,
            )
            connection.execute(
                f"""
                UPDATE media_analysis_runs
                SET status = 'failed', error_message = ?,
                    {'route_execution_ms' if str(row['kind']) == 'analysis_route' else 'generation_execution_ms'} = ?,
                    completed_at = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (message, execution_ms, now, now, row["analysis_run_id"]),
            )
            media_id = str(row["media_id"])
        return self.media_detail(media_id)

    def leased_media_source(self, worker_id: str, lease_id: str) -> dict[str, str]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT m.platform, m.normalized_url
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                JOIN media_entries AS m ON m.media_id = t.media_id
                WHERE s.worker_id = ? AND s.lease_id = ? AND s.status = 'leased'
                """,
                (worker_id, lease_id),
            ).fetchone()
        if row is None:
            raise LeaseConflictError("lease is not current")
        return {
            "platform": str(row["platform"]),
            "url": str(row["normalized_url"]),
        }

    def fail_transcribe(
        self,
        worker_id: str,
        lease_id: str,
        *,
        error_code: str,
        message: str,
        retryable: bool,
    ) -> dict[str, Any]:
        error_code = str(error_code or "").strip()
        message = str(message or "").strip()
        if not error_code:
            raise ValueError("error_code must not be empty")
        if not message:
            raise ValueError("message must not be empty")
        error_code = public_worker_error_code(error_code)
        message = _public_worker_failure_message(error_code, message)
        attention_reason, retryable = _failure_policy(error_code, retryable)
        now_dt = _utc_now()
        now = now_dt.isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT s.stage_id, s.lease_expires_at, t.media_id,
                       EXISTS (
                           SELECT 1 FROM media_transcript_versions AS v
                           WHERE v.media_id = t.media_id AND v.is_current = 1
                       ) AS has_current_version
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE
                    s.lease_id = ? AND s.worker_id = ? AND s.status = 'leased'
                """,
                (lease_id, worker_id),
            ).fetchone()
            if row is None:
                raise LeaseConflictError("lease is not current")
            if datetime.fromisoformat(str(row["lease_expires_at"])) <= now_dt:
                raise LeaseConflictError("lease has expired")
            _touch_worker(connection, worker_id, now_dt)
            _release_worker_slot(
                connection,
                worker_id,
                "transcribe",
                now,
                exclude_stage_id=str(row["stage_id"]),
            )
            connection.execute(
                """
                UPDATE processing_stages
                SET
                    lease_id = NULL,
                    worker_id = NULL,
                    leased_at = NULL,
                    lease_expires_at = NULL,
                    error_code = ?,
                    error_message = ?,
                    attention_reason = ?,
                    retryable = ?
                WHERE stage_id = ?
                """,
                (
                    error_code,
                    message,
                    attention_reason,
                    1 if retryable else 0,
                    row["stage_id"],
                ),
            )
            _set_processing_status(
                connection,
                stage_id=str(row["stage_id"]),
                status="failed",
                updated_at=now,
            )
            connection.execute(
                "UPDATE processing_stages SET resolution_json = NULL WHERE stage_id = ?",
                (row["stage_id"],),
            )
            if error_code == "source_unavailable" and bool(row["has_current_version"]):
                connection.execute(
                    """
                    UPDATE processing_stages
                    SET error_code = NULL, error_message = NULL,
                        attention_reason = NULL, retryable = NULL
                    WHERE stage_id = ?
                    """,
                    (row["stage_id"],),
                )
                _set_processing_status(
                    connection,
                    stage_id=str(row["stage_id"]),
                    status="completed",
                    updated_at=now,
                )
            media_id = str(row["media_id"])
            if error_code == "source_unavailable":
                connection.execute(
                    """
                    UPDATE media_entries
                    SET source_availability = 'unavailable', updated_at = ?
                    WHERE media_id = ?
                    """,
                    (now, media_id),
                )
        return self.media_detail(media_id)

    def retry_media(
        self,
        media_id: str,
        *,
        resolution: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        now = _utc_now_iso()
        force_local_asr = (
            isinstance(resolution, dict) and resolution.get("force_local_asr") is True
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            media = self._load_media(connection, media_id)
            row = connection.execute(
                """
                SELECT s.stage_id, s.status, s.error_code, s.retryable
                FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE t.media_id = ? AND s.kind = 'transcribe'
                """,
                (media_id,),
            ).fetchone()
            if row is None:
                raise FileNotFoundError(f"transcribe stage not found: {media_id}")
            elif str(media["status"]) == "completed" and force_local_asr:
                _ensure_current_transcript_version(
                    connection,
                    media_id=media_id,
                    stage_id=str(row["stage_id"]),
                    subtitle_source=str(media.get("subtitle_source") or "local_asr"),
                    subtitle_language=_optional_text(media.get("subtitle_language")),
                    created_at=str(media["updated_at"]),
                )
                _requeue_stage(
                    connection,
                    stage_id=str(row["stage_id"]),
                    updated_at=now,
                    resolution={"force_local_asr": True},
                )
                reused = False
            elif str(media["status"]) == "completed" or str(row["status"]) in {
                "queued",
                "leased",
            }:
                reused = True
            elif str(row["status"]) == "failed":
                if not bool(row["retryable"]):
                    raise LeaseConflictError("media failure is not retryable")
                retry_resolution = _retry_resolution(
                    str(row["error_code"] or ""),
                    resolution,
                )
                _requeue_stage(
                    connection,
                    stage_id=str(row["stage_id"]),
                    updated_at=now,
                    resolution=retry_resolution,
                )
                reused = False
            else:
                raise LeaseConflictError("media is not safe to retry")
        return self.media_detail(media_id), reused

    def read_artifact(self, media_id: str, kind: str) -> tuple[str, bytes]:
        with self._connect() as connection:
            if kind == "chatgpt_summary":
                row = connection.execute(
                    """
                    SELECT relative_path, sha256, size_bytes
                    FROM media_summary_versions
                    WHERE media_id = ? AND summary_kind = 'retelling' AND is_current = 1
                    ORDER BY version_number DESC LIMIT 1
                    """,
                    (media_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT relative_path, sha256, size_bytes
                    FROM media_artifacts
                    WHERE media_id = ? AND kind = ?
                    """,
                    (media_id, kind),
                ).fetchone()
        if row is None:
            raise FileNotFoundError(f"artifact not found: {media_id}/{kind}")
        path = (self.workspace_dir / str(row["relative_path"])).resolve()
        try:
            path.relative_to(self.workspace_dir.resolve())
        except ValueError as exc:
            raise FileNotFoundError(f"artifact not found: {media_id}/{kind}") from exc
        if kind == "srt":
            content_type = "application/x-subrip; charset=utf-8"
        elif kind == "source_subtitle":
            content_type = {
                ".vtt": "text/vtt; charset=utf-8",
                ".srt": "application/x-subrip; charset=utf-8",
                ".json3": "application/json; charset=utf-8",
            }.get(path.suffix.lower(), "text/plain; charset=utf-8")
        elif kind == "chatgpt_summary":
            content_type = "text/markdown; charset=utf-8"
        else:
            content_type = "text/plain; charset=utf-8"
        data = path.read_bytes()
        _verify_artifact_data(
            data,
            expected_sha256=str(row["sha256"]),
            expected_size=int(row["size_bytes"]),
        )
        return content_type, data

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _recover_summary_publish_files(self) -> None:
        artifacts_dir = self.workspace_dir / "media_artifacts"
        if not artifacts_dir.exists():
            return
        candidates = [
            path
            for path in artifacts_dir.glob("*/summaries/*")
            if path.is_file()
            and (
                _SUMMARY_VERSION_FILE_RE.fullmatch(path.name) is not None
                or _SUMMARY_TEMP_FILE_RE.fullmatch(path.name) is not None
                or _SUMMARY_QUARANTINE_FILE_RE.fullmatch(path.name) is not None
            )
        ]
        for path in candidates:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                quarantine_path = self._quarantine_summary_publish_file(
                    connection,
                    path,
                )
                connection.commit()
            if quarantine_path is not None:
                quarantine_path.unlink(missing_ok=True)

    def _quarantine_summary_publish_file(
        self,
        connection: sqlite3.Connection,
        path: Path,
    ) -> Path | None:
        if not path.exists():
            return None
        relative_path = str(path.relative_to(self.workspace_dir))
        referenced = connection.execute(
            """
            SELECT 1 FROM media_summary_versions
            WHERE relative_path = ?
            """,
            (relative_path,),
        ).fetchone()
        if referenced is not None:
            return None
        if _SUMMARY_QUARANTINE_FILE_RE.fullmatch(path.name) is not None:
            return path
        quarantine_path = path.with_name(
            f".{path.name}.{uuid4().hex}.summary-quarantine"
        )
        try:
            path.replace(quarantine_path)
        except FileNotFoundError:
            return None
        return quarantine_path

    @staticmethod
    def _upsert_subscription_row(
        connection: sqlite3.Connection,
        subscription: dict[str, Any],
        *,
        created_at: str,
        updated_at: str,
    ) -> None:
        subscription = dict(subscription)
        subscription_id = str(subscription.get("id") or "").strip()
        if not subscription_id:
            raise ValueError("subscription id is required")
        connection.execute(
            """
            INSERT INTO media_subscriptions (
                subscription_id, platform, creator_id, payload_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(subscription_id) DO UPDATE SET
                platform = excluded.platform,
                creator_id = excluded.creator_id,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                subscription_id,
                _optional_text(subscription.get("platform")),
                _optional_text(subscription.get("creator_id")),
                json.dumps(subscription, ensure_ascii=False, sort_keys=True),
                created_at,
                updated_at,
            ),
        )

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS media_entries (
                    media_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    content_id TEXT NOT NULL,
                    normalized_url TEXT NOT NULL,
                    title TEXT,
                    creator TEXT,
                    published_at TEXT,
                    thumbnail_url TEXT,
                    duration_seconds REAL,
                    download_provider TEXT,
                    transcript_metrics_json TEXT,
                    source_availability TEXT NOT NULL DEFAULT 'unknown',
                    subtitle_source TEXT,
                    subtitle_language TEXT,
                    relay_session_id TEXT,
                    relay_filename TEXT,
                    local_file_path TEXT,
                    local_file_sha256 TEXT,
                    bound_worker_id TEXT,
                    retired_to_media_id TEXT,
                    automatic_summary INTEGER NOT NULL DEFAULT 0,
                    request_id TEXT,
                    correlation_id TEXT,
                    completed_at TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (platform, content_id)
                );

                CREATE TABLE IF NOT EXISTS media_discoveries (
                    discovery_id TEXT PRIMARY KEY,
                    media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    source_kind TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    source_label TEXT NOT NULL,
                    discovered_at TEXT NOT NULL,
                    UNIQUE (media_id, source_kind, source_id)
                );

                CREATE TABLE IF NOT EXISTS processing_targets (
                    target_id TEXT PRIMARY KEY,
                    media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    summary_kind TEXT,
                    request_id TEXT,
                    correlation_id TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (media_id, kind)
                );

                CREATE TABLE IF NOT EXISTS processing_stages (
                    stage_id TEXT PRIMARY KEY,
                    target_id TEXT NOT NULL REFERENCES processing_targets(target_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    request_id TEXT,
                    correlation_id TEXT,
                    status TEXT NOT NULL,
                    lease_id TEXT,
                    worker_id TEXT,
                    leased_at TEXT,
                    lease_expires_at TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    attention_reason TEXT,
                    retryable INTEGER,
                    resolution_json TEXT,
                    analysis_run_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (target_id, kind)
                );

                CREATE TABLE IF NOT EXISTS processing_stage_events (
                    event_id TEXT PRIMARY KEY,
                    stage_id TEXT NOT NULL REFERENCES processing_stages(stage_id) ON DELETE CASCADE,
                    media_id TEXT,
                    status TEXT NOT NULL,
                    worker_id TEXT,
                    correlation_id TEXT,
                    lease_diagnostic_id TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    attention_reason TEXT,
                    retryable INTEGER,
                    resolution_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_workers (
                    worker_id TEXT PRIMARY KEY,
                    capabilities_json TEXT NOT NULL,
                    software_version TEXT,
                    protocol_version INTEGER NOT NULL DEFAULT 1,
                    model_revisions_json TEXT NOT NULL DEFAULT '{}',
                    slots_json TEXT NOT NULL DEFAULT '{}',
                    slot_capacity_json TEXT NOT NULL DEFAULT '{}',
                    mode TEXT NOT NULL DEFAULT 'remote',
                    registered_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    heartbeat_expires_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    stage_id TEXT NOT NULL REFERENCES processing_stages(stage_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (media_id, kind)
                );

                CREATE TABLE IF NOT EXISTS media_transcript_versions (
                    version_id TEXT PRIMARY KEY,
                    media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    stage_id TEXT NOT NULL REFERENCES processing_stages(stage_id) ON DELETE CASCADE,
                    version_number INTEGER NOT NULL,
                    subtitle_source TEXT NOT NULL,
                    subtitle_language TEXT,
                    selection_basis TEXT,
                    is_current INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (media_id, version_number)
                );

                CREATE TABLE IF NOT EXISTS media_subtitle_candidates (
                    candidate_id TEXT PRIMARY KEY,
                    version_id TEXT NOT NULL REFERENCES media_transcript_versions(version_id) ON DELETE CASCADE,
                    platform TEXT NOT NULL,
                    language TEXT NOT NULL,
                    candidate_type TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    raw_identifier TEXT NOT NULL,
                    selection_basis TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_transcript_version_artifacts (
                    version_id TEXT NOT NULL REFERENCES media_transcript_versions(version_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    PRIMARY KEY (version_id, kind)
                );

                CREATE TABLE IF NOT EXISTS media_analysis_runs (
                    run_id TEXT PRIMARY KEY,
                    target_id TEXT NOT NULL REFERENCES processing_targets(target_id) ON DELETE CASCADE,
                    media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    transcript_version_id TEXT NOT NULL REFERENCES media_transcript_versions(version_id),
                    provider TEXT NOT NULL,
                    model TEXT,
                    provider_config_fingerprint TEXT NOT NULL DEFAULT '',
                    text_egress INTEGER NOT NULL DEFAULT 1,
                    media_egress INTEGER NOT NULL DEFAULT 0,
                    route_worker_id TEXT,
                    route_model TEXT,
                    generation_worker_id TEXT,
                    generation_model TEXT,
                    content_type TEXT,
                    template_id TEXT,
                    template_version TEXT,
                    status TEXT NOT NULL,
                    route_execution_ms INTEGER NOT NULL DEFAULT 0,
                    generation_execution_ms INTEGER NOT NULL DEFAULT 0,
                    validator_version TEXT,
                    error_message TEXT,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    run_kind TEXT NOT NULL DEFAULT 'legacy_combined',
                    summary_kind TEXT,
                    classification_version_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_analysis_run_templates (
                    run_id TEXT NOT NULL REFERENCES media_analysis_runs(run_id) ON DELETE CASCADE,
                    template_id TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    template_version TEXT NOT NULL,
                    template_name TEXT NOT NULL,
                    template_content TEXT NOT NULL,
                    PRIMARY KEY (run_id, template_id)
                );

                CREATE TABLE IF NOT EXISTS media_classification_versions (
                    classification_version_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL UNIQUE REFERENCES media_analysis_runs(run_id) ON DELETE CASCADE,
                    media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    transcript_version_id TEXT NOT NULL REFERENCES media_transcript_versions(version_id),
                    version_number INTEGER NOT NULL,
                    content_type TEXT NOT NULL,
                    template_id TEXT NOT NULL,
                    template_version TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    execution_ms INTEGER NOT NULL,
                    is_current INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (media_id, version_number)
                );

                CREATE TABLE IF NOT EXISTS media_summary_versions (
                    summary_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL UNIQUE REFERENCES media_analysis_runs(run_id) ON DELETE CASCADE,
                    media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    transcript_version_id TEXT NOT NULL REFERENCES media_transcript_versions(version_id),
                    version_number INTEGER NOT NULL,
                    summary_kind TEXT NOT NULL DEFAULT 'legacy',
                    language TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    classification_version_id TEXT,
                    is_current INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (media_id, version_number)
                );

                CREATE TABLE IF NOT EXISTS media_auto_summary_intents (
                    media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    provider_json TEXT,
                    summary_kind TEXT NOT NULL DEFAULT 'legacy',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (media_id, summary_kind)
                );

                CREATE TABLE IF NOT EXISTS media_auto_classification_intents (
                    media_id TEXT PRIMARY KEY REFERENCES media_entries(media_id) ON DELETE CASCADE,
                    provider_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_schema_migrations (
                    name TEXT PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS media_subscriptions (
                    subscription_id TEXT PRIMARY KEY,
                    platform TEXT,
                    creator_id TEXT,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS media_subscriptions_creator_identity
                ON media_subscriptions(platform, creator_id);

                CREATE TABLE IF NOT EXISTS media_deletion_operations (
                    operation_id TEXT PRIMARY KEY,
                    media_id TEXT NOT NULL,
                    media_json TEXT NOT NULL,
                    paths_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            connection.execute(
                """
                UPDATE media_transcript_versions
                SET is_current = 0
                WHERE is_current = 1
                  AND version_number < (
                      SELECT MAX(newer.version_number)
                      FROM media_transcript_versions AS newer
                      WHERE newer.media_id = media_transcript_versions.media_id
                        AND newer.is_current = 1
                  )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS media_transcript_one_current
                ON media_transcript_versions(media_id) WHERE is_current = 1
                """
            )
            _ensure_column(connection, "processing_targets", "summary_kind", "TEXT")
            _ensure_column(
                connection,
                "media_workers",
                "protocol_version",
                "INTEGER NOT NULL DEFAULT 1",
            )
            _ensure_column(
                connection,
                "media_analysis_runs",
                "run_kind",
                "TEXT NOT NULL DEFAULT 'legacy_combined'",
            )
            _ensure_column(connection, "media_analysis_runs", "summary_kind", "TEXT")
            _ensure_column(
                connection,
                "media_analysis_runs",
                "classification_version_id",
                "TEXT",
            )
            _ensure_column(
                connection,
                "media_summary_versions",
                "summary_kind",
                "TEXT NOT NULL DEFAULT 'legacy'",
            )
            _ensure_column(
                connection,
                "media_summary_versions",
                "classification_version_id",
                "TEXT",
            )
            _ensure_column(
                connection,
                "media_auto_summary_intents",
                "summary_kind",
                "TEXT NOT NULL DEFAULT 'legacy'",
            )
            intent_columns = connection.execute(
                "PRAGMA table_info(media_auto_summary_intents)"
            ).fetchall()
            if not any(row["name"] == "summary_kind" and row["pk"] for row in intent_columns):
                connection.execute("""
                    CREATE TABLE media_auto_summary_intents_multi (
                        media_id TEXT NOT NULL REFERENCES media_entries(media_id) ON DELETE CASCADE,
                        provider_json TEXT,
                        summary_kind TEXT NOT NULL DEFAULT 'legacy',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (media_id, summary_kind)
                    )
                """)
                connection.execute("""
                    INSERT INTO media_auto_summary_intents_multi
                    SELECT media_id, provider_json, summary_kind, created_at, updated_at
                    FROM media_auto_summary_intents
                """)
                connection.execute("DROP TABLE media_auto_summary_intents")
                connection.execute(
                    "ALTER TABLE media_auto_summary_intents_multi RENAME TO media_auto_summary_intents"
                )
            markdown_only_migration = connection.execute(
                "SELECT 1 FROM media_schema_migrations WHERE name = ?",
                (SUMMARY_MARKDOWN_ONLY_MIGRATION,),
            ).fetchone()
            if markdown_only_migration is None:
                connection.execute(
                    """
                    DELETE FROM processing_targets
                    WHERE kind = 'summarize'
                       OR kind LIKE 'summarize:%'
                       OR summary_kind IS NOT NULL
                    """
                )
                connection.execute("DROP TABLE IF EXISTS media_summary_citations")
                connection.execute("DROP TABLE IF EXISTS media_summary_claims")
                connection.execute(
                    "INSERT INTO media_schema_migrations(name) VALUES (?)",
                    (SUMMARY_MARKDOWN_ONLY_MIGRATION,),
                )
            summary_identity_migration = connection.execute(
                "SELECT 1 FROM media_schema_migrations WHERE name = ?",
                (SUMMARY_RESULT_IDENTITIES_MIGRATION,),
            ).fetchone()
            if summary_identity_migration is None:
                connection.execute(
                    """
                    UPDATE processing_targets SET summary_kind = 'legacy'
                    WHERE kind = 'summarize' AND summary_kind IS NULL
                    """
                )
                connection.execute(
                    """
                    UPDATE media_analysis_runs SET summary_kind = 'legacy'
                    WHERE summary_kind IS NULL AND target_id IN (
                        SELECT target_id FROM processing_targets
                        WHERE summary_kind = 'legacy'
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO media_schema_migrations(name) VALUES (?)",
                    (SUMMARY_RESULT_IDENTITIES_MIGRATION,),
                )
            media_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(media_entries)")
            }
            for column, declaration in (
                ("duration_seconds", "REAL"),
                ("download_provider", "TEXT"),
                ("transcript_metrics_json", "TEXT"),
                ("thumbnail_url", "TEXT"),
                ("completed_at", "TEXT"),
            ):
                if column not in media_columns:
                    connection.execute(
                        f"ALTER TABLE media_entries ADD COLUMN {column} {declaration}"
                    )
            ensure_request_correlation_schema(connection)

    def _media_payload(
        self,
        connection: sqlite3.Connection,
        media_id: str,
    ) -> dict[str, Any]:
        media = self._load_media(connection, media_id)
        target_rows = connection.execute(
            """
            SELECT kind, summary_kind, status
            FROM processing_targets
            WHERE media_id = ?
            ORDER BY created_at, target_id
            """,
            (media_id,),
        ).fetchall()
        target_statuses = {
            "transcribe": "not_requested",
            "classify": "not_requested",
            "summarize": "not_requested",
        }
        summary_target_statuses: dict[str, str] = {}
        for row in target_rows:
            if row["summary_kind"] is not None:
                summary_target_statuses[str(row["summary_kind"])] = str(row["status"])
            else:
                target_statuses[str(row["kind"])] = str(row["status"])
        target_statuses["summarize"] = summary_target_statuses.get(
            "retelling", summary_target_statuses.get("legacy", "not_requested")
        )
        discovery_rows = connection.execute(
            """
            SELECT
                source_kind AS kind,
                source_id AS id,
                source_label AS label,
                discovered_at
            FROM media_discoveries
            WHERE media_id = ?
            ORDER BY discovered_at, discovery_id
            """,
            (media_id,),
        ).fetchall()
        target_failures = _unresolved_target_failures(connection, media_id)
        attention = None
        retry_available = False
        retry_target = None
        inbox_status = _inbox_status(str(media["status"]))
        artifact_kinds = {
            str(row["kind"])
            for row in connection.execute(
                "SELECT kind FROM media_artifacts WHERE media_id = ?",
                (media_id,),
            ).fetchall()
        }
        media["artifact_kinds"] = sorted(artifact_kinds)
        if str(media["status"]) == "completed":
            missing = {"main_transcript", "srt"} - artifact_kinds
            if missing:
                inbox_status = "needs_attention"
                attention = {
                    "reason": "unrecoverable",
                    "message": "已完成媒体缺少主文稿或 SRT 产物。",
                    "retryable": False,
                }
        if attention is None and target_failures:
            failure = next(
                (
                    item
                    for item in target_failures
                    if _failure_needs_attention(
                        item["attention_reason"], item["retryable"]
                    )
                ),
                target_failures[0],
            )
            reason = _optional_text(failure["attention_reason"])
            retryable = bool(failure["retryable"])
            target_kind = str(failure["target_kind"])
            retry_available = retryable
            retry_target = target_kind if target_kind in {"transcribe", "summarize"} else None
            if _failure_needs_attention(reason, retryable):
                inbox_status = "needs_attention"
                attention = {
                    "reason": reason or "unrecoverable",
                    "message": str(failure["error_message"] or "处理失败，需要检查后重试"),
                    "retryable": retryable,
                }
        media["target_statuses"] = target_statuses
        media["summary_target_statuses"] = summary_target_statuses
        classification = connection.execute(
            """
            SELECT classification_version_id, version_number, content_type,
                   template_id, template_version, created_at
            FROM media_classification_versions
            WHERE media_id = ? AND is_current = 1
            """,
            (media_id,),
        ).fetchone()
        media["current_classification"] = (
            dict(classification) if classification is not None else None
        )
        current_summaries = connection.execute(
            """
            SELECT summary_kind, transcript_version_id,
                   classification_version_id, summary
            FROM media_summary_versions
            WHERE media_id = ? AND is_current = 1
            """,
            (media_id,),
        ).fetchall()
        current_transcript = connection.execute(
            """
            SELECT version_id FROM media_transcript_versions
            WHERE media_id = ? AND is_current = 1
            """,
            (media_id,),
        ).fetchone()
        current_summary = next(
            (
                summary
                for summary in current_summaries
                if str(summary["summary_kind"]) == "retelling"
            ),
            current_summaries[0] if current_summaries else None,
        )
        media["summary_available"] = current_summary is not None
        media["summary_preview"] = (
            str(current_summary["summary"] or "").strip()[:240]
            if current_summary is not None
            else ""
        )
        media["summary_needs_refresh"] = any(
            (
                current_transcript is not None
                and str(summary["transcript_version_id"])
                != str(current_transcript["version_id"])
            )
            or (
                classification is not None
                and summary["classification_version_id"] is not None
                and str(summary["classification_version_id"] or "")
                != str(classification["classification_version_id"])
            )
            for summary in current_summaries
        )
        if (
            target_failures and attention is None and current_transcript is not None
            and {"main_transcript", "srt"} <= artifact_kinds
        ):
            inbox_status = "readable"
        media["discoveries"] = [dict(row) for row in discovery_rows]
        media["inbox_status"] = inbox_status
        media["attention"] = attention
        media["retry_available"] = retry_available
        media["retry_target"] = retry_target
        media["client_projection"] = MediaStore._client_projection(
            connection,
            media,
            target_statuses,
            artifact_kinds,
        )
        return media

    @staticmethod
    def _client_projection(
        connection: sqlite3.Connection,
        media: dict[str, Any],
        target_statuses: dict[str, str],
        artifact_kinds: set[str],
    ) -> dict[str, Any]:
        media_id = str(media["media_id"])
        stage_rows = connection.execute(
            """
            SELECT
                t.kind AS target_kind, t.summary_kind, s.kind AS stage_kind, s.status,
                s.error_code, s.error_message, s.retryable
            FROM processing_stages AS s
            JOIN processing_targets AS t ON t.target_id = s.target_id
            WHERE t.media_id = ?
            ORDER BY s.updated_at DESC, s.stage_id DESC
            """,
            (media_id,),
        ).fetchall()
        current_summary_kinds = {
            str(row["summary_kind"])
            for row in connection.execute(
                """
                SELECT summary_kind FROM media_summary_versions
                WHERE media_id = ? AND is_current = 1
                """,
                (media_id,),
            ).fetchall()
        }
        summary_kind = "retelling"
        latest_stages: dict[str, sqlite3.Row] = {}
        latest_summary_stages: dict[str, sqlite3.Row] = {}
        stage_statuses: dict[str, dict[str, str]] = {
            "transcribe": {},
            "summarize": {},
        }
        summary_stage_statuses: dict[str, dict[str, str]] = {}
        for row in stage_rows:
            target_kind = str(row["target_kind"])
            if row["summary_kind"] is not None:
                row_summary_kind = str(row["summary_kind"])
                latest_summary_stages.setdefault(row_summary_kind, row)
                summary_stage_statuses.setdefault(row_summary_kind, {})[
                    str(row["stage_kind"])
                ] = _client_status(str(row["status"]))
                if row_summary_kind != summary_kind:
                    continue
                target_kind = "summarize"
            latest_stages.setdefault(target_kind, row)
            stage_statuses.setdefault(target_kind, {})[str(row["stage_kind"])] = (
                _client_status(str(row["status"]))
            )

        has_transcript = "main_transcript" in artifact_kinds
        has_summary = summary_kind in current_summary_kinds
        artifacts = {
            "transcript": has_transcript,
            "transcript_md": has_transcript,
            "timed_segments": has_transcript,
            "verbose_transcript": has_transcript,
            "srt": "srt" in artifact_kinds,
            "chatgpt_summary": has_summary,
        }
        transcribe_status = _client_status(target_statuses.get("transcribe"))
        summary_status = _client_status(
            media.get("summary_target_statuses", {}).get("retelling")
        )
        transcribe_stage = latest_stages.get("transcribe")
        summary_stage = latest_stages.get("summarize")
        transcribe_failure = _client_failure(transcribe_stage, target="transcribe")
        summary_failure = _client_failure(summary_stage, target="summarize")
        summary_target_statuses = media.get("summary_target_statuses", {})
        summaries = {}
        for kind in ("retelling", "standard", "chapter", "legacy"):
            stage = latest_summary_stages.get(kind)
            failure = _client_failure(stage, target="summarize")
            summaries[kind] = {
                "summary_kind": kind,
                "status": _client_status(summary_target_statuses.get(kind)),
                "available": kind in current_summary_kinds,
                "current_stage": _active_stage(stage),
                "failure": failure,
                "retry_available": bool((failure or {}).get("retryable")),
                "stages": summary_stage_statuses.get(kind, {}),
            }
        encoded_id = quote(media_id, safe="")
        artifact_base = f"/api/media/{encoded_id}/artifacts"
        return {
            "media_id": media_id,
            "status": transcribe_status,
            "current_stage": _active_stage(transcribe_stage),
            "created_at": media.get("created_at"),
            "updated_at": media.get("updated_at"),
            "title": media.get("title"),
            "normalized_url": media.get("normalized_url"),
            "platform": media.get("platform"),
            "creator": media.get("creator"),
            "duration_seconds": media.get("duration_seconds"),
            "artifacts": artifacts,
            "artifact_urls": {
                "txt": f"{artifact_base}/transcript",
                "md": f"{artifact_base}/transcript_md",
                "srt": f"{artifact_base}/srt",
            },
            "detail_url": f"/?media_id={encoded_id}",
            "transcribe": {
                "status": transcribe_status,
                "current_stage": _active_stage(transcribe_stage),
                "failure": transcribe_failure,
                "retry_available": bool(
                    media.get("retry_available")
                    or (transcribe_failure or {}).get("retryable")
                ),
                "stages": stage_statuses["transcribe"],
            },
            "transcript": {
                "available": has_transcript,
                "timeline_available": has_transcript,
                "language": media.get("subtitle_language") or "auto",
            },
            "summary": {
                "summary_kind": summary_kind,
                "status": summary_status,
                "available": has_summary,
                "current_stage": _active_stage(summary_stage),
                "failure": summary_failure,
                "retry_available": bool((summary_failure or {}).get("retryable")),
                "stages": stage_statuses["summarize"],
            },
            "summaries": summaries,
        }

    @staticmethod
    def _mark_projection_integrity_failure(
        media: dict[str, Any],
        message: str,
    ) -> None:
        projection = media["client_projection"]
        for kind in (
            "transcript",
            "transcript_md",
            "timed_segments",
            "verbose_transcript",
            "srt",
        ):
            projection["artifacts"][kind] = False
        projection["transcript"]["available"] = False
        projection["transcript"]["timeline_available"] = False
        projection["transcribe"]["failure"] = {
            "category": "artifact_integrity_failed",
            "message": message,
            "retryable": False,
        }
        projection["transcribe"]["retry_available"] = False
        media["inbox_status"] = "needs_attention"
        media["attention"] = {
            "reason": "unrecoverable",
            "message": message,
            "retryable": False,
        }
        media["retry_available"] = False

    @staticmethod
    def _load_media(connection: sqlite3.Connection, media_id: str) -> dict[str, Any]:
        row = connection.execute(
            """
            SELECT
                media_id, platform, content_id, normalized_url,
                title, creator, published_at, thumbnail_url, duration_seconds,
                download_provider, transcript_metrics_json, source_availability,
                subtitle_source, subtitle_language,
                relay_session_id, relay_filename,
                local_file_path, bound_worker_id, retired_to_media_id,
                local_file_sha256,
                completed_at, status, created_at, updated_at
            FROM media_entries
            WHERE media_id = ?
            """,
            (media_id,),
        ).fetchone()
        if row is None:
            raise FileNotFoundError(f"media not found: {media_id}")
        media = dict(row)
        media["transcript_metrics"] = json.loads(
            str(media.pop("transcript_metrics_json") or "{}")
        )
        return media

    @staticmethod
    def _load_transcribe_target(
        connection: sqlite3.Connection,
        media_id: str,
    ) -> dict[str, Any]:
        row = connection.execute(
            """
            SELECT target_id, media_id, kind, status, created_at, updated_at
            FROM processing_targets
            WHERE media_id = ? AND kind = 'transcribe'
            """,
            (media_id,),
        ).fetchone()
        if row is None:
            raise FileNotFoundError(f"transcribe target not found: {media_id}")
        return dict(row)


def normalize_media_metadata(
    metadata: dict[str, Any] | None,
) -> dict[str, str | None]:
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    source_availability = _optional_text(metadata.get("source_availability"))
    if source_availability not in {None, "unknown", "available", "unavailable"}:
        raise ValueError(
            "metadata.source_availability must be unknown, available or unavailable"
        )
    published_at = _optional_text(metadata.get("published_at"))
    if published_at is not None:
        try:
            parsed = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("metadata.published_at must be an ISO timestamp") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        published_at = parsed.isoformat()
    thumbnail_url = _optional_text(metadata.get("thumbnail_url"))
    if thumbnail_url is not None:
        thumbnail_url = validate_strict_http_url(thumbnail_url, "metadata.thumbnail_url")
    return {
        "title": _optional_text(metadata.get("title")),
        "creator": _optional_text(metadata.get("creator")),
        "published_at": published_at,
        "thumbnail_url": thumbnail_url,
        "source_availability": source_availability,
    }


def _reader_media_payload(media: dict[str, Any]) -> dict[str, Any]:
    return {
        field: media[field]
        for field in (
            "media_id",
            "platform",
            "content_id",
            "normalized_url",
            "title",
            "creator",
            "published_at",
            "source_availability",
            "status",
            "created_at",
            "updated_at",
        )
    }


def _analysis_template_payload(template: AnalysisTemplate) -> dict[str, str]:
    return {
        "template_id": template.template_id,
        "content_type": template.content_type,
        "version": template.version,
        "name": template.name,
        "content": template.content,
    }


def _analysis_template_brief(content: object) -> str | None:
    lines = [line.strip() for line in str(content or "").splitlines()]
    for index, line in enumerate(lines):
        if "核心问题" in line:
            return next((item for item in lines[index + 1 :] if item), None)
    return None


def _analysis_template_from_payload(value: Any) -> AnalysisTemplate:
    if not isinstance(value, dict) or set(value) != {
        "template_id",
        "content_type",
        "version",
        "name",
        "content",
    }:
        raise ValueError("waiting summary template is invalid")
    fields = {key: str(value[key]).strip() for key in value}
    if any(not item for item in fields.values()):
        raise ValueError("waiting summary template is incomplete")
    return AnalysisTemplate(**fields)


def _supersede_pending_analysis_runs(
    connection: sqlite3.Connection,
    target_id: str,
    updated_at: str,
) -> None:
    connection.execute(
        """
        UPDATE media_analysis_runs
        SET status = 'failed',
            error_message = 'superseded by a newer manual request',
            completed_at = ?, updated_at = ?
        WHERE target_id = ? AND status NOT IN ('completed', 'failed')
        """,
        (updated_at, updated_at, target_id),
    )


def _analysis_provider_payload(provider: AnalysisProviderSpec) -> dict[str, Any]:
    return {
        "provider": provider.provider,
        "kind": provider.kind,
        "endpoint": provider.endpoint,
        "api_key_secret_ref": provider.api_key_secret_ref,
        "api_key_env": provider.api_key_env,
        "model": provider.model,
        "text_egress": provider.text_egress,
        "media_egress": provider.media_egress,
    }


def _analysis_provider_from_payload(value: Any) -> AnalysisProviderSpec:
    required_fields = {
        "provider",
        "kind",
        "endpoint",
        "api_key_env",
        "model",
        "text_egress",
        "media_egress",
    }
    allowed_fields = required_fields | {"api_key_secret_ref"}
    if not isinstance(value, dict) or set(value) not in (
        required_fields,
        allowed_fields,
    ):
        raise ValueError("waiting analysis provider is invalid")
    return AnalysisProviderSpec(
        provider=str(value["provider"]),
        kind=str(value["kind"]),
        endpoint=str(value["endpoint"]),
        api_key_secret_ref=str(value.get("api_key_secret_ref") or ""),
        api_key_env=str(value["api_key_env"]),
        model=str(value["model"]) if value["model"] is not None else None,
        text_egress=bool(value["text_egress"]),
        media_egress=bool(value["media_egress"]),
    )


def _normalize_summary_kind(value: Any) -> str:
    summary_kind = str(value or "").strip()
    if summary_kind not in _SUMMARY_KINDS:
        raise ValueError(
            "summary_kind must be legacy, retelling, standard or chapter"
        )
    return summary_kind


def _summary_target_kind(summary_kind: str) -> str:
    return "summarize" if summary_kind == "legacy" else f"summarize:{summary_kind}"


def _current_summary(detail: dict[str, Any]) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in reversed(detail["summaries"])
            if item["is_current"] and item["summary_kind"] == "retelling"
        ),
        None,
    )


def _reader_summary_needs_request(detail: dict[str, Any]) -> bool:
    if _current_summary(detail) is not None:
        return False
    target = next(
        (
            item
            for item in detail["targets"]
            if str(item["kind"]) == "summarize"
            and item.get("summary_kind") == "retelling"
        ),
        None,
    )
    return target is None or str(target["status"]) not in {
        "waiting_transcript",
        "queued",
        "processing",
        "completed",
    }


def _select_result_transcript_version(
    current_summary: sqlite3.Row | dict[str, Any] | None,
    transcript_versions: list[sqlite3.Row] | list[dict[str, Any]],
) -> sqlite3.Row | dict[str, Any] | None:
    if current_summary is not None:
        summary_version_id = str(current_summary["transcript_version_id"])
        return next(
            (
                item
                for item in reversed(transcript_versions)
                if str(item["version_id"]) == summary_version_id
            ),
            None,
        )
    return next(
        (
            item
            for item in reversed(transcript_versions)
            if bool(item["is_current"])
        ),
        None,
    )


def _normalize_discovery(
    discovery: dict[str, Any] | None,
) -> dict[str, str]:
    if discovery is None:
        return {"kind": "manual", "id": "manual", "label": "手动添加"}
    if not isinstance(discovery, dict):
        raise ValueError("discovery must be an object")
    kind = _optional_text(discovery.get("kind"))
    source_id = _optional_text(discovery.get("id"))
    label = _optional_text(discovery.get("label"))
    if kind is None or not re.fullmatch(r"[A-Za-z0-9_.:-]+", kind):
        raise ValueError("discovery.kind is invalid")
    if source_id is None or len(source_id) > 512:
        raise ValueError("discovery.id is required")
    return {"kind": kind, "id": source_id, "label": label or source_id}


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _normalize_worker_id(worker_id: Any) -> str:
    normalized = str(worker_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", normalized):
        raise ValueError("worker_id must contain only letters, digits, '.', '_' or '-'")
    return normalized


def _normalize_worker_capabilities(capabilities: list[str]) -> list[str]:
    normalized = sorted(
        {str(item).strip() for item in capabilities if str(item).strip()}
    )
    if not normalized:
        raise ValueError("capabilities must not be empty")
    return normalized


def _normalize_worker_revisions(
    revisions: dict[str, str] | None,
) -> dict[str, str]:
    if revisions is None:
        return {}
    if not isinstance(revisions, dict):
        raise ValueError("model_revisions must be an object")
    normalized: dict[str, str] = {}
    for raw_key, raw_value in revisions.items():
        key = str(raw_key or "").strip()
        value = str(raw_value or "").strip()
        if not key or not value:
            raise ValueError("model_revisions must contain non-empty string values")
        normalized[key] = value
    return normalized


def _worker_supports_analysis_model(
    revisions: dict[str, str],
    capability: str,
    model: str,
) -> bool:
    return str(revisions.get(capability) or "") == model


def _worker_analysis_revision_fingerprint(
    revisions: dict[str, str],
    capability: str,
) -> tuple[str, ...]:
    return (str(revisions.get(capability) or ""),)


def _normalize_worker_slots(slots: dict[str, int] | None) -> dict[str, int]:
    if slots is None:
        return {}
    if not isinstance(slots, dict):
        raise ValueError("slots must be an object")
    normalized: dict[str, int] = {}
    for raw_key, raw_value in slots.items():
        key = str(raw_key or "").strip()
        if not key or isinstance(raw_value, bool) or not isinstance(raw_value, int):
            raise ValueError("slots must contain non-negative integer values")
        if raw_value < 0:
            raise ValueError("slots must contain non-negative integer values")
        normalized[key] = raw_value
    if not normalized:
        raise ValueError("slots must not be empty")
    return normalized


def _worker_lease_payload(
    row: sqlite3.Row,
    *,
    lease_id: str | None = None,
    worker_id: str | None = None,
    leased_at: str | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    input_payload = {
        "platform": str(row["platform"]),
        "content_id": str(row["content_id"]),
        "url": str(row["normalized_url"]),
    }
    if row["relay_session_id"]:
        input_payload["relay_session_id"] = str(row["relay_session_id"])
        input_payload["relay_filename"] = str(row["relay_filename"])
    if row["local_file_path"]:
        input_payload["url"] = Path(str(row["local_file_path"])).as_uri()
        input_payload["local_file_sha256"] = str(row["local_file_sha256"])
    if row["resolution_json"]:
        input_payload["resolution"] = json.loads(str(row["resolution_json"]))
    return {
        "lease_id": lease_id or str(row["lease_id"]),
        "stage_id": str(row["stage_id"]),
        "target_id": str(row["target_id"]),
        "media_id": str(row["media_id"]),
        "kind": str(row["kind"]),
        "worker_id": worker_id or str(row["worker_id"]),
        "leased_at": leased_at or str(row["leased_at"]),
        "expires_at": expires_at or str(row["lease_expires_at"]),
        "input": input_payload,
    }


def _failure_policy(error_code: str, retryable: bool) -> tuple[str | None, bool]:
    policy = _ATTENTION_FAILURE_POLICIES.get(error_code)
    if policy is not None:
        return policy
    if retryable:
        return None, True
    return "unrecoverable", False


def _public_worker_failure_message(error_code: str, message: str = "") -> str:
    reasons = {
        "download_failed": (
            (("timed out", "timeout"), "媒体下载超时，请稍后重试"),
            (("http error 500", "http error 502", "http error 503", "http error 504"), "媒体平台暂不可用，请稍后重试"),
            (("sign in", "login required", "private video", "members-only"), "媒体需要登录或访问权限"),
            (("requested format is not available",), "媒体音频格式暂不可用"),
            (("http error 403", "http error 412", "http error 429", "rate limit"), "媒体平台限制访问，请稍后重试"),
            (("unable to extract initial state",), "媒体页面解析失败"),
            (("cookies database", "failed to decrypt"), "无法读取浏览器登录信息"),
        ),
        "asr_failed": (
            (("asr quality failed",), "转写结果未通过质量检查"),
        ),
        "analysis_failed": (
            (("http error 503",), "摘要服务暂不可用，请稍后重试"),
            (("timed out", "timeout"), "摘要服务请求超时"),
            (("http error 401", "http error 403"), "摘要服务认证失败，请检查服务配置"),
            (("http error 429",), "摘要服务请求过于频繁，请稍后重试"),
            (("returned an empty response",), "摘要服务返回空结果"),
            (("returned an invalid response",), "摘要服务返回格式无效"),
        ),
    }
    lower = message.rsplit("\n\n", 1)[-1].lower()
    for markers, label in reasons.get(error_code, ()):
        if message == label or any(marker in lower for marker in markers):
            return label
    if error_code == "download_failed":
        return "媒体下载出错"
    return _PUBLIC_WORKER_FAILURE_MESSAGES.get(
        error_code,
        GENERIC_WORKER_FAILURE_MESSAGE,
    )


def _failure_needs_attention(
    attention_reason: object,
    retryable: object,
) -> bool:
    return _optional_text(attention_reason) is not None or not bool(retryable)


def _retry_resolution(
    error_code: str,
    resolution: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if error_code == "conflict":
        if not isinstance(resolution, dict) or resolution.get("conflict_resolved") is not True:
            raise LeaseConflictError(
                "conflict_resolved must be true to retry this media"
            )
        return {"conflict_resolved": True}
    if error_code != "selection_required":
        if isinstance(resolution, dict) and resolution.get("force_local_asr") is True:
            return {"force_local_asr": True}
        return None
    selection_id = _optional_text(
        resolution.get("selection_id") if isinstance(resolution, dict) else None
    )
    if selection_id is None:
        raise LeaseConflictError("selection_id is required to retry this media")
    return {"selection_id": selection_id}


def _ensure_current_transcript_version(
    connection: sqlite3.Connection,
    *,
    media_id: str,
    stage_id: str,
    subtitle_source: str,
    subtitle_language: str | None,
    created_at: str,
) -> None:
    existing = connection.execute(
        """
        SELECT version_id
        FROM media_transcript_versions
        WHERE media_id = ? AND is_current = 1
        """,
        (media_id,),
    ).fetchone()
    if existing is not None:
        return
    artifacts = connection.execute(
        """
        SELECT kind, relative_path, sha256, size_bytes
        FROM media_artifacts
        WHERE media_id = ?
        ORDER BY kind
        """,
        (media_id,),
    ).fetchall()
    kinds = {str(row["kind"]) for row in artifacts}
    if not {"main_transcript", "srt"}.issubset(kinds):
        raise LeaseConflictError("completed media has no transcript version to preserve")
    version_id = uuid4().hex
    connection.execute(
        """
        INSERT INTO media_transcript_versions (
            version_id, media_id, stage_id, version_number,
            subtitle_source, subtitle_language, is_current, created_at
        ) VALUES (?, ?, ?, 1, ?, ?, 1, ?)
        """,
        (
            version_id,
            media_id,
            stage_id,
            subtitle_source,
            subtitle_language,
            created_at,
        ),
    )
    for artifact in artifacts:
        connection.execute(
            """
            INSERT INTO media_transcript_version_artifacts (
                version_id, kind, relative_path, sha256, size_bytes
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                version_id,
                artifact["kind"],
                artifact["relative_path"],
                artifact["sha256"],
                artifact["size_bytes"],
            ),
        )


def _merge_media_metadata(
    connection: sqlite3.Connection,
    *,
    media_id: str,
    metadata: dict[str, str | None],
    updated_at: str,
) -> bool:
    if not any(metadata.values()):
        return False
    connection.execute(
        """
        UPDATE media_entries
        SET
            title = COALESCE(title, ?),
            creator = COALESCE(creator, ?),
            published_at = COALESCE(published_at, ?),
            thumbnail_url = COALESCE(thumbnail_url, ?),
            source_availability = COALESCE(?, source_availability),
            updated_at = ?
        WHERE media_id = ?
        """,
        (
            metadata["title"],
            metadata["creator"],
            metadata["published_at"],
            metadata["thumbnail_url"],
            metadata["source_availability"],
            updated_at,
            media_id,
        ),
    )
    return True


def _upsert_discovery(
    connection: sqlite3.Connection,
    *,
    media_id: str,
    discovery: dict[str, str],
    discovered_at: str,
) -> bool:
    existing = connection.execute(
        """
        SELECT source_label
        FROM media_discoveries
        WHERE media_id = ? AND source_kind = ? AND source_id = ?
        """,
        (media_id, discovery["kind"], discovery["id"]),
    ).fetchone()
    if existing is not None and str(existing["source_label"]) == discovery["label"]:
        return False
    connection.execute(
        """
        INSERT INTO media_discoveries (
            discovery_id, media_id, source_kind, source_id,
            source_label, discovered_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(media_id, source_kind, source_id) DO UPDATE SET
            source_label = excluded.source_label
        """,
        (
            uuid4().hex,
            media_id,
            discovery["kind"],
            discovery["id"],
            discovery["label"],
            discovered_at,
        ),
    )
    return True


def _inbox_status(status: str) -> str:
    if status == "queued":
        return "unprocessed"
    if status in {"processing", "leased"}:
        return "processing"
    if status == "completed":
        return "readable"
    if status == "failed":
        return "failed"
    return status or "unknown"


def _unresolved_target_failures(
    connection: sqlite3.Connection,
    media_id: str,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT
            t.kind AS target_kind,
            s.error_message,
            s.attention_reason,
            s.retryable
        FROM processing_targets AS t
        JOIN processing_stages AS s ON s.target_id = t.target_id
        WHERE t.media_id = ?
          AND t.status = 'failed'
          AND s.status = 'failed'
        ORDER BY
            CASE t.kind
                WHEN 'transcribe' THEN 0
                WHEN 'summarize' THEN 1
                ELSE 2
            END,
            s.updated_at DESC,
            s.stage_id DESC
        """,
        (media_id,),
    ).fetchall()
    failures: dict[str, dict[str, Any]] = {}
    for row in rows:
        failures.setdefault(str(row["target_kind"]), dict(row))
    return list(failures.values())


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _record_stage_event(
    connection: sqlite3.Connection,
    *,
    stage_id: str,
    created_at: str,
) -> None:
    request_id = current_request_id()
    correlation_id = current_correlation_id()
    if request_id and correlation_id:
        connection.execute(
            """
            UPDATE media_entries SET request_id = COALESCE(request_id, ?),
                correlation_id = COALESCE(correlation_id, ?)
            WHERE media_id = (
                SELECT t.media_id FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE s.stage_id = ?
            )
            """,
            (request_id, correlation_id, stage_id),
        )
        connection.execute(
            """
            UPDATE processing_targets SET request_id = COALESCE(request_id, ?),
                correlation_id = COALESCE(correlation_id, ?)
            WHERE target_id = (SELECT target_id FROM processing_stages WHERE stage_id = ?)
            """,
            (request_id, correlation_id, stage_id),
        )
        connection.execute(
            """
            UPDATE processing_stages SET request_id = COALESCE(request_id, ?),
                correlation_id = COALESCE(correlation_id, ?)
            WHERE stage_id = ?
            """,
            (request_id, correlation_id, stage_id),
        )
    stage = connection.execute(
        """
        SELECT
            s.status, s.worker_id, s.lease_id, s.correlation_id,
            s.error_code, s.error_message,
            s.attention_reason, s.retryable, s.resolution_json,
            t.target_id, t.media_id
        FROM processing_stages AS s
        JOIN processing_targets AS t ON t.target_id = s.target_id
        WHERE s.stage_id = ?
        """,
        (stage_id,),
    ).fetchone()
    if stage is None:
        raise FileNotFoundError(f"processing stage not found: {stage_id}")
    for resource_type, resource_id in (
        ("media", str(stage["media_id"])),
        ("media_target", str(stage["target_id"])),
        ("media_stage", stage_id),
    ):
        record_resource_correlation(
            connection,
            resource_type,
            resource_id,
            created_at,
            correlation_id=str(stage["correlation_id"] or "") or None,
        )
    connection.execute(
        """
        INSERT INTO processing_stage_events (
            event_id, stage_id, media_id, status, worker_id,
            correlation_id, lease_diagnostic_id, error_code, error_message, attention_reason,
            retryable, resolution_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            uuid4().hex,
            stage_id,
            stage["media_id"],
            stage["status"],
            stage["worker_id"],
            stage["correlation_id"],
            _lease_diagnostic_id(stage["lease_id"]),
            stage["error_code"],
            stage["error_message"],
            stage["attention_reason"],
            stage["retryable"],
            stage["resolution_json"],
            created_at,
        ),
    )


def _lease_diagnostic_id(value: object) -> str | None:
    lease_id = str(value or "")
    if not lease_id:
        return None
    return f"lease-{sha256(lease_id.encode()).hexdigest()[:16]}"


def _set_processing_status(
    connection: sqlite3.Connection,
    *,
    stage_id: str,
    status: str,
    updated_at: str,
) -> None:
    propagated_status = "processing" if status == "leased" else status
    _transition_stage(
        connection,
        stage_id=stage_id,
        status=status,
        target_status=propagated_status,
        media_status=propagated_status,
        updated_at=updated_at,
    )


def _transition_stage(
    connection: sqlite3.Connection,
    *,
    stage_id: str,
    status: str,
    target_status: str,
    updated_at: str,
    media_status: str | None = None,
) -> None:
    relation = connection.execute(
        """
        SELECT s.status, s.target_id, t.media_id
        FROM processing_stages AS s
        JOIN processing_targets AS t ON t.target_id = s.target_id
        WHERE s.stage_id = ?
        """,
        (stage_id,),
    ).fetchone()
    if relation is None:
        raise FileNotFoundError(f"processing stage not found: {stage_id}")
    _assert_stage_status_transition(str(relation["status"]), status)
    connection.execute(
        "UPDATE processing_stages SET status = ?, updated_at = ? WHERE stage_id = ?",
        (status, updated_at, stage_id),
    )
    connection.execute(
        "UPDATE processing_targets SET status = ?, updated_at = ? WHERE target_id = ?",
        (target_status, updated_at, relation["target_id"]),
    )
    if media_status is not None:
        connection.execute(
            "UPDATE media_entries SET status = ?, updated_at = ? WHERE media_id = ?",
            (media_status, updated_at, relation["media_id"]),
        )
    _record_stage_event(connection, stage_id=stage_id, created_at=updated_at)


def _assert_stage_transition(
    connection: sqlite3.Connection,
    *,
    stage_id: str,
    status: str,
) -> None:
    row = connection.execute(
        "SELECT status FROM processing_stages WHERE stage_id = ?",
        (stage_id,),
    ).fetchone()
    if row is None:
        raise FileNotFoundError(f"processing stage not found: {stage_id}")
    _assert_stage_status_transition(str(row["status"]), status)


def _assert_stage_status_transition(current_status: str, status: str) -> None:
    if status not in _STAGE_STATUS_TRANSITIONS.get(current_status, frozenset()):
        raise LeaseConflictError(
            f"invalid processing stage transition: {current_status} -> {status}"
        )


def _requeue_stage(
    connection: sqlite3.Connection,
    *,
    stage_id: str,
    updated_at: str,
    resolution: dict[str, Any] | None,
) -> None:
    _clear_stage_lease(connection, stage_id)
    connection.execute(
        """
        UPDATE processing_stages
        SET
            error_code = NULL,
            error_message = NULL,
            attention_reason = NULL,
            retryable = NULL,
            resolution_json = ?
        WHERE stage_id = ?
        """,
        (
            (
                json.dumps(resolution, ensure_ascii=False)
                if resolution is not None
                else None
            ),
            stage_id,
        ),
    )
    _set_processing_status(
        connection,
        stage_id=stage_id,
        status="queued",
        updated_at=updated_at,
    )


def _clear_stage_lease(connection: sqlite3.Connection, stage_id: str) -> None:
    connection.execute(
        """
        UPDATE processing_stages
        SET lease_id = NULL, worker_id = NULL, leased_at = NULL,
            lease_expires_at = NULL
        WHERE stage_id = ?
        """,
        (stage_id,),
    )


def _touch_worker(
    connection: sqlite3.Connection,
    worker_id: str,
    now: datetime,
    *,
    slots: dict[str, int] | None = None,
) -> None:
    expires_at = (
        now + timedelta(seconds=_WORKER_HEARTBEAT_TIMEOUT_SECONDS)
    ).isoformat()
    if slots is None:
        connection.execute(
            """
            UPDATE media_workers
            SET last_seen_at = ?, heartbeat_expires_at = ?, updated_at = ?
            WHERE worker_id = ?
            """,
            (now.isoformat(), expires_at, now.isoformat(), worker_id),
        )
        return
    capacity_row = connection.execute(
        "SELECT slots_json, slot_capacity_json FROM media_workers WHERE worker_id = ?",
        (worker_id,),
    ).fetchone()
    capacity = (
        json.loads(str(capacity_row["slot_capacity_json"] or "{}"))
        if capacity_row is not None
        else {}
    )
    reported_slots = (
        json.loads(str(capacity_row["slots_json"] or "{}"))
        if capacity_row is not None
        else {}
    )
    updated_slots = dict(slots)
    for capability, value in updated_slots.items():
        if capability in capacity:
            updated_slots[capability] = min(value, int(capacity[capability]))
    for capability in updated_slots:
        if capability not in capacity:
            continue
        updated_slots[capability] = min(
            updated_slots[capability],
            max(
                0,
                int(capacity[capability])
                - _active_worker_slot_count(
                    connection, worker_id, capability, now.isoformat()
                ),
            ),
        )
    reported_slots.update(updated_slots)
    connection.execute(
        """
        UPDATE media_workers
        SET slots_json = ?, last_seen_at = ?, heartbeat_expires_at = ?, updated_at = ?
        WHERE worker_id = ?
        """,
        (
            json.dumps(reported_slots, ensure_ascii=False, sort_keys=True),
            now.isoformat(),
            expires_at,
            now.isoformat(),
            worker_id,
        ),
    )


def _release_worker_slot(
    connection: sqlite3.Connection,
    worker_id: str,
    capability: str,
    updated_at: str,
    *,
    exclude_stage_id: str,
) -> None:
    row = connection.execute(
        """
        SELECT slots_json, slot_capacity_json
        FROM media_workers
        WHERE worker_id = ?
        """,
        (worker_id,),
    ).fetchone()
    if row is None:
        return
    slots = json.loads(str(row["slots_json"] or "{}"))
    if capability not in slots:
        return
    capacity = json.loads(str(row["slot_capacity_json"] or "{}"))
    if capability not in capacity:
        return
    current_available = max(0, int(slots[capability]))
    headroom = max(
        0,
        int(capacity[capability])
        - _active_worker_slot_count(
            connection,
            worker_id,
            capability,
            updated_at,
            exclude_stage_id=exclude_stage_id,
        ),
    )
    slots[capability] = max(
        0,
        min(current_available + 1, headroom),
    )
    connection.execute(
        "UPDATE media_workers SET slots_json = ?, updated_at = ? WHERE worker_id = ?",
        (json.dumps(slots, ensure_ascii=False, sort_keys=True), updated_at, worker_id),
    )


def _active_worker_slot_count(
    connection: sqlite3.Connection,
    worker_id: str,
    capability: str,
    now: str,
    *,
    exclude_stage_id: str = "",
) -> int:
    rows = connection.execute(
        """
        SELECT s.stage_id, s.kind, r.provider,
               r.provider_config_fingerprint
        FROM processing_stages AS s
        LEFT JOIN media_analysis_runs AS r ON r.run_id = s.analysis_run_id
        WHERE s.worker_id = ? AND s.status = 'leased'
          AND s.lease_expires_at > ? AND s.stage_id != ?
        """,
        (worker_id, now, exclude_stage_id),
    ).fetchall()
    count = 0
    for row in rows:
        kind = str(row["kind"])
        row_capability = (
            "transcribe"
            if kind == "transcribe"
            else analysis_worker_capability(
                row["provider"],
                row["provider_config_fingerprint"],
            )
            if kind in {"analysis_route", "analysis_generate"}
            else ""
        )
        if row_capability == capability:
            count += 1
    return count


def _worker_payload(
    connection: sqlite3.Connection,
    worker_id: str,
    now: datetime,
) -> dict[str, Any]:
    row = connection.execute(
        """
        SELECT
            worker_id, capabilities_json, software_version, protocol_version,
            model_revisions_json, slots_json, slot_capacity_json, mode,
            registered_at, last_seen_at, heartbeat_expires_at, updated_at
        FROM media_workers
        WHERE worker_id = ?
        """,
        (worker_id,),
    ).fetchone()
    if row is None:
        raise FileNotFoundError(f"worker not found: {worker_id}")
    active = connection.execute(
        """
        SELECT COUNT(*) AS count
        FROM processing_stages
        WHERE worker_id = ? AND status = 'leased' AND lease_expires_at > ?
        """,
        (worker_id, now.isoformat()),
    ).fetchone()
    heartbeat_expires_at = _optional_text(row["heartbeat_expires_at"])
    online = (
        heartbeat_expires_at is not None
        and datetime.fromisoformat(heartbeat_expires_at) > now
    )
    return {
        "worker_id": str(row["worker_id"]),
        "software_version": _optional_text(row["software_version"]),
        "protocol_version": int(row["protocol_version"]),
        "capabilities": json.loads(str(row["capabilities_json"])),
        "model_revisions": json.loads(str(row["model_revisions_json"] or "{}")),
        "slots": json.loads(str(row["slots_json"] or "{}")),
        "slot_capacity": json.loads(str(row["slot_capacity_json"] or "{}")),
        "mode": str(row["mode"] or "remote"),
        "health": "online" if online else "offline",
        "active_lease_count": int(active["count"] if active is not None else 0),
        "registered_at": str(row["registered_at"]),
        "last_seen_at": _optional_text(row["last_seen_at"]),
        "heartbeat_expires_at": heartbeat_expires_at,
        "updated_at": str(row["updated_at"]),
    }


def _analysis_execution_ms(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("execution_ms must be a non-negative integer")
    return value


def _set_analysis_stage_status(
    connection: sqlite3.Connection,
    *,
    stage_id: str,
    status: str,
    target_status: str,
    updated_at: str,
) -> None:
    _transition_stage(
        connection,
        stage_id=stage_id,
        status=status,
        target_status=target_status,
        updated_at=updated_at,
    )


def _transcript_version_content(
    workspace_dir: Path,
    connection: sqlite3.Connection,
    version_id: str,
) -> tuple[str, str, list[dict[str, Any]]]:
    version = connection.execute(
        """
        SELECT subtitle_source, selection_basis
        FROM media_transcript_versions
        WHERE version_id = ?
        """,
        (version_id,),
    ).fetchone()
    if version is None:
        raise ArtifactIntegrityError("analysis transcript version is missing")
    snapshot = _transcript_version_artifact_snapshot(connection, version_id)
    main_transcript, srt, timeline = _transcript_artifact_snapshot_content(
        workspace_dir,
        snapshot,
    )
    precision = _transcript_timestamp_precision(
        str(version["subtitle_source"] or ""),
        str(version["selection_basis"] or ""),
    )
    return (
        main_transcript,
        srt,
        [{**segment, "precision": precision} for segment in timeline],
    )


def _transcript_timestamp_precision(
    subtitle_source: str,
    selection_basis: str,
) -> str:
    if subtitle_source == "platform_human":
        return "exact"
    if subtitle_source == "local_asr" and selection_basis in {
        "forced_local_asr",
        "local_asr_fallback",
    }:
        return "exact"
    return "approximate"


def _transcript_version_artifact_snapshot(
    connection: sqlite3.Connection,
    version_id: str,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT kind, relative_path, sha256, size_bytes
        FROM media_transcript_version_artifacts
        WHERE version_id = ? AND kind IN ('main_transcript', 'srt')
        """,
        (version_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _transcript_artifact_snapshot_content(
    workspace_dir: Path,
    snapshot: list[dict[str, Any]],
) -> tuple[str, str, list[dict[str, Any]]]:
    artifacts = {str(row["kind"]): row for row in snapshot}
    if set(artifacts) != {"main_transcript", "srt"}:
        raise ArtifactIntegrityError(
            "analysis transcript version is missing main transcript or SRT"
        )
    contents: dict[str, str] = {}
    root = workspace_dir.resolve()
    for kind, artifact in artifacts.items():
        max_bytes = (
            MAX_TRANSCRIPT_BYTES if kind == "main_transcript" else MAX_SRT_BYTES
        )
        expected_size = int(artifact["size_bytes"])
        if expected_size > max_bytes:
            raise ArtifactIntegrityError(
                f"analysis artifact exceeds size limit: {kind}"
            )
        relative_path = str(artifact["relative_path"])
        path = (workspace_dir / relative_path).resolve()
        if path != root and root not in path.parents:
            raise ArtifactIntegrityError("analysis artifact path escapes workspace")
        try:
            with path.open("rb") as stream:
                data = stream.read(max_bytes + 1)
        except OSError as exc:
            raise ArtifactIntegrityError(
                f"analysis artifact is unavailable: {kind}"
            ) from exc
        if len(data) > max_bytes:
            raise ArtifactIntegrityError(
                f"analysis artifact exceeds size limit: {kind}"
            )
        _verify_artifact_data(
            data,
            expected_sha256=str(artifact["sha256"]),
            expected_size=expected_size,
        )
        try:
            contents[kind] = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ArtifactIntegrityError(
                f"analysis artifact is not valid UTF-8: {kind}"
            ) from exc
    return (
        contents["main_transcript"],
        contents["srt"],
        parse_srt_segments(contents["srt"]),
    )


def _capture_analysis_lease_snapshot(
    connection: sqlite3.Connection,
    *,
    stage_id: str,
) -> _AnalysisLeaseSnapshot:
    row = connection.execute(
        """
        SELECT s.stage_id, s.target_id, s.kind, s.analysis_run_id,
               s.status AS stage_status, s.lease_id, s.worker_id,
               s.leased_at, s.lease_expires_at,
               t.media_id, m.title,
               r.provider, r.provider_config_fingerprint, r.text_egress,
               r.status AS run_status, r.transcript_version_id,
               r.model, r.route_model, r.route_worker_id,
               r.generation_model, r.generation_worker_id,
               r.content_type, r.template_id, r.template_version,
               r.summary_kind, r.updated_at,
               v.version_number, v.subtitle_source, v.subtitle_language,
               v.selection_basis, v.is_current, v.created_at AS transcript_created_at,
               w.model_revisions_json
        FROM processing_stages AS s
        JOIN processing_targets AS t ON t.target_id = s.target_id
        JOIN media_entries AS m ON m.media_id = t.media_id
        JOIN media_analysis_runs AS r ON r.run_id = s.analysis_run_id
        JOIN media_transcript_versions AS v
          ON v.version_id = r.transcript_version_id
        JOIN media_workers AS w ON w.worker_id = s.worker_id
        WHERE s.stage_id = ?
        """,
        (stage_id,),
    ).fetchone()
    if row is None:
        raise LeaseConflictError("analysis lease snapshot is unavailable")
    artifact_rows = connection.execute(
        """
        SELECT kind, relative_path, sha256, size_bytes
        FROM media_transcript_version_artifacts
        WHERE version_id = ? AND kind IN ('main_transcript', 'srt')
        ORDER BY kind
        """,
        (row["transcript_version_id"],),
    ).fetchall()
    artifacts = tuple(
        (
            str(item["kind"]),
            str(item["relative_path"]),
            str(item["sha256"]),
            int(item["size_bytes"]),
        )
        for item in artifact_rows
    )
    template_rows = connection.execute(
        """
        SELECT template_id, content_type, template_version,
               template_name, template_content
        FROM media_analysis_run_templates
        WHERE run_id = ? ORDER BY template_id
        """,
        (row["analysis_run_id"],),
    ).fetchall()
    templates = tuple(
        (
            str(item["template_id"]),
            str(item["content_type"]),
            str(item["template_version"]),
            str(item["template_name"]),
            str(item["template_content"]),
        )
        for item in template_rows
    )
    revisions = json.loads(str(row["model_revisions_json"] or "{}"))
    worker_capability = analysis_worker_capability(
        row["provider"],
        row["provider_config_fingerprint"],
    )
    return _AnalysisLeaseSnapshot(
        stage_id=str(row["stage_id"]),
        target_id=str(row["target_id"]),
        media_id=str(row["media_id"]),
        kind=str(row["kind"]),
        run_id=str(row["analysis_run_id"]),
        lease_id=str(row["lease_id"] or ""),
        worker_id=str(row["worker_id"] or ""),
        leased_at=str(row["leased_at"] or ""),
        expires_at=str(row["lease_expires_at"] or ""),
        input_fingerprint=(
            str(row["stage_status"]),
            str(row["run_status"]),
            str(row["provider"]),
            str(row["provider_config_fingerprint"] or ""),
            bool(row["text_egress"]),
            str(row["transcript_version_id"]),
            str(row["model"] or ""),
            str(row["route_model"] or ""),
            str(row["route_worker_id"] or ""),
            str(row["generation_model"] or ""),
            str(row["generation_worker_id"] or ""),
            str(row["content_type"] or ""),
            str(row["template_id"] or ""),
            str(row["template_version"] or ""),
            str(row["summary_kind"] or ""),
            str(row["updated_at"]),
            str(row["title"] or ""),
            int(row["version_number"]),
            str(row["subtitle_source"] or ""),
            str(row["subtitle_language"] or ""),
            str(row["selection_basis"] or ""),
            bool(row["is_current"]),
            str(row["transcript_created_at"]),
            _worker_analysis_revision_fingerprint(revisions, worker_capability),
            artifacts,
            templates,
        ),
    )


def _load_generation_completion_context(
    connection: sqlite3.Connection,
    *,
    worker_id: str,
    lease_id: str,
    now: datetime,
) -> _GenerationCompletionContext:
    row = connection.execute(
        """
        SELECT s.stage_id, r.transcript_version_id, r.content_type,
               r.template_id, r.template_version,
               r.summary_kind,
               r.provider, r.provider_config_fingerprint, r.text_egress,
               r.route_model, r.route_worker_id, r.generation_model,
               r.classification_version_id,
               w.model_revisions_json
        FROM processing_stages AS s
        JOIN media_analysis_runs AS r ON r.run_id = s.analysis_run_id
        JOIN media_workers AS w ON w.worker_id = s.worker_id
        WHERE s.worker_id = ? AND s.lease_id = ?
          AND s.status = 'leased' AND s.kind = 'analysis_generate'
        """,
        (worker_id, lease_id),
    ).fetchone()
    if row is None:
        raise LeaseConflictError("lease is not a current analysis generation")
    snapshot = _capture_analysis_lease_snapshot(
        connection,
        stage_id=str(row["stage_id"]),
    )
    if datetime.fromisoformat(snapshot.expires_at) <= now:
        raise LeaseConflictError("lease has expired")
    revisions = json.loads(str(row["model_revisions_json"] or "{}"))
    provider = str(row["provider"])
    capability = analysis_worker_capability(
        provider,
        row["provider_config_fingerprint"],
    )
    generation_model = str(row["generation_model"] or "")
    if not generation_model or not _worker_supports_analysis_model(
        revisions,
        capability,
        generation_model,
    ):
        raise LeaseConflictError(
            "worker no longer reports the selected analysis model"
        )
    return _GenerationCompletionContext(
        snapshot=snapshot,
        provider=provider,
        capability=capability,
        transcript_version_id=str(row["transcript_version_id"]),
        content_type=str(row["content_type"]),
        template_id=str(row["template_id"]),
        template_version=str(row["template_version"]),
        route_model=str(row["route_model"] or ""),
        route_worker_id=str(row["route_worker_id"] or ""),
        generation_model=generation_model,
        summary_kind=_normalize_summary_kind(row["summary_kind"]),
        classification_version_id=(
            str(row["classification_version_id"])
            if row["classification_version_id"]
            else None
        ),
    )


def _analysis_lease_payload(
    workspace_dir: Path,
    connection: sqlite3.Connection,
    snapshot: _AnalysisLeaseSnapshot,
) -> dict[str, Any]:
    run = connection.execute(
        """
        SELECT transcript_version_id, template_id, summary_kind,
               provider, provider_config_fingerprint,
               route_model, generation_model
        FROM media_analysis_runs WHERE run_id = ?
        """,
        (snapshot.run_id,),
    ).fetchone()
    if run is None:
        raise ArtifactIntegrityError("analysis run is missing")
    main_transcript, _, timeline = _transcript_version_content(
        workspace_dir,
        connection,
        str(run["transcript_version_id"]),
    )
    media = connection.execute(
        "SELECT title FROM media_entries WHERE media_id = ?",
        (snapshot.media_id,),
    ).fetchone()
    title = str(media["title"] or "未命名媒体")
    template_rows = connection.execute(
        """
        SELECT template_id, content_type, template_version,
               template_name, template_content
        FROM media_analysis_run_templates
        WHERE run_id = ? ORDER BY template_id
        """,
        (snapshot.run_id,),
    ).fetchall()
    templates = [
        AnalysisTemplate(
            template_id=str(item["template_id"]),
            content_type=str(item["content_type"]),
            version=str(item["template_version"]),
            name=str(item["template_name"]),
            content=str(item["template_content"]),
        )
        for item in template_rows
    ]
    if snapshot.kind == "analysis_route":
        prompt = build_routing_prompt(
            title=title,
            main_transcript=main_transcript,
            timeline=timeline,
            templates=templates,
        )
    else:
        selected_id = str(run["template_id"] or "")
        selected = next(
            (item for item in templates if item.template_id == selected_id), None
        )
        if selected is None:
            raise ArtifactIntegrityError("analysis run has no Hub-bound template")
        prompt = build_generation_prompt(
            timeline=timeline,
            template=selected,
        )
    provider = str(run["provider"])
    raw_model = (
        run["route_model"]
        if snapshot.kind == "analysis_route"
        else run["generation_model"]
    )
    model = str(raw_model or "")
    payload = {
        "lease_id": snapshot.lease_id,
        "stage_id": snapshot.stage_id,
        "target_id": snapshot.target_id,
        "media_id": snapshot.media_id,
        "kind": snapshot.kind,
        "worker_id": snapshot.worker_id,
        "leased_at": snapshot.leased_at,
        "expires_at": snapshot.expires_at,
        "provider": provider,
        "provider_config_fingerprint": str(
            run["provider_config_fingerprint"] or ""
        ),
        "model": model,
        "input": {"prompt": prompt},
    }
    if run["summary_kind"] is not None:
        payload["summary_kind"] = str(run["summary_kind"])
    if snapshot.kind == "analysis_route":
        payload["allowed_template_ids"] = [
            template.template_id for template in templates
        ]
    return payload


def _requeue_expired_leases(
    connection: sqlite3.Connection,
    now: str,
) -> None:
    expired = connection.execute(
        """
        SELECT s.stage_id, s.kind, s.worker_id, s.analysis_run_id,
               s.target_id, r.provider, r.provider_config_fingerprint
        FROM processing_stages AS s
        LEFT JOIN media_analysis_runs AS r ON r.run_id = s.analysis_run_id
        WHERE s.status = 'leased' AND s.lease_expires_at <= ?
        """,
        (now,),
    ).fetchall()
    for row in expired:
        _restore_expired_stage(connection, row, now)


def _restore_expired_stage(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    now: str,
) -> None:
    kind = str(row["kind"])
    worker_id = str(row["worker_id"] or "")
    if worker_id:
        capability = (
            analysis_worker_capability(
                row["provider"],
                row["provider_config_fingerprint"],
            )
            if kind in {"analysis_route", "analysis_generate"}
            else "transcribe"
        )
        _release_worker_slot(
            connection,
            worker_id,
            capability,
            now,
            exclude_stage_id=str(row["stage_id"]),
        )
    _clear_stage_lease(connection, str(row["stage_id"]))
    if kind not in {"analysis_route", "analysis_generate"}:
        _set_processing_status(
            connection,
            stage_id=str(row["stage_id"]),
            status="queued",
            updated_at=now,
        )
        return
    _set_analysis_stage_status(
        connection,
        stage_id=str(row["stage_id"]),
        status="queued",
        target_status="queued",
        updated_at=now,
    )
    if kind == "analysis_route":
        connection.execute(
            """
            UPDATE media_analysis_runs
            SET route_worker_id = NULL, status = 'queued', updated_at = ?
            WHERE run_id = ?
            """,
            (now, row["analysis_run_id"]),
        )
    else:
        connection.execute(
            """
            UPDATE media_analysis_runs
            SET generation_model = NULL, generation_worker_id = NULL,
                status = 'generation_queued', updated_at = ?
            WHERE run_id = ?
            """,
            (now, row["analysis_run_id"]),
        )


def _stage_payload(row: sqlite3.Row) -> dict[str, Any]:
    payload = _row_payload(row)
    payload["expires_at"] = payload.pop("lease_expires_at")
    return payload


def _target_payload(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    payload = dict(row)
    summary_kind = payload.get("summary_kind")
    if summary_kind is not None:
        payload["kind"] = "summarize"
        payload["summary_kind"] = str(summary_kind)
    else:
        payload.pop("summary_kind", None)
    return payload


def _analysis_run_payload(row: sqlite3.Row) -> dict[str, Any]:
    payload = dict(row)
    if payload.get("summary_kind") is None:
        payload.pop("summary_kind", None)
    payload["text_egress"] = bool(payload.get("text_egress"))
    payload["media_egress"] = bool(payload.get("media_egress"))
    return payload


def _row_payload(row: sqlite3.Row) -> dict[str, Any]:
    payload = dict(row)
    if payload.get("retryable") is not None:
        payload["retryable"] = bool(payload["retryable"])
    return payload


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_verified_atomic(path: Path, data: bytes) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    expected_sha256 = sha256(data).hexdigest()
    expected_size = len(data)
    committed = False
    try:
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # The PRD requires verification both before and after the atomic replace.
        _verify_artifact_data(
            temporary.read_bytes(),
            expected_sha256=expected_sha256,
            expected_size=expected_size,
        )
        temporary.replace(path)
        committed = True
        _fsync_directory(path.parent)
        _verify_artifact_data(
            path.read_bytes(),
            expected_sha256=expected_sha256,
            expected_size=expected_size,
        )
    except Exception:
        if committed:
            path.unlink(missing_ok=True)
            _fsync_directory(path.parent)
        raise
    finally:
        temporary.unlink(missing_ok=True)
    return expected_sha256, expected_size


def _publish_transcript_version(
    workspace_dir: Path,
    connection: sqlite3.Connection,
    *,
    media_id: str,
    stage_id: str,
    main_transcript: str,
    srt: str,
    subtitle_source: str,
    subtitle_language: str | None,
    selection_basis: str,
    created_at: str,
    source_subtitle: str | None = None,
    source_subtitle_format: str | None = None,
    verified_platform_caption: PlatformCaption | None = None,
    platform: str | None = None,
    cleanup_paths: list[Path],
) -> str:
    version_row = connection.execute(
        """
        SELECT COALESCE(MAX(version_number), 0) + 1 AS next_version
        FROM media_transcript_versions WHERE media_id = ?
        """,
        (media_id,),
    ).fetchone()
    version_number = int(version_row["next_version"])
    version_id = uuid4().hex
    version_dir = (
        Path("media_artifacts")
        / media_id
        / "versions"
        / f"{version_number:04d}"
    )
    artifact_inputs = [
        ("main_transcript", "main_transcript.txt", main_transcript),
        ("srt", "transcript.srt", srt),
    ]
    if source_subtitle is not None and source_subtitle_format is not None:
        artifact_inputs.append(
            (
                "source_subtitle",
                f"source_subtitle.{source_subtitle_format}",
                source_subtitle,
            )
        )
    written: list[tuple[str, str, str, int]] = []
    for kind, file_name, content in artifact_inputs:
        relative_path = version_dir / file_name
        absolute_path = workspace_dir / relative_path
        data = content.encode("utf-8")
        digest, size_bytes = _write_verified_atomic(absolute_path, data)
        cleanup_paths.append(absolute_path)
        written.append((kind, str(relative_path), digest, size_bytes))

    connection.execute(
        """
        UPDATE media_transcript_versions SET is_current = 0
        WHERE media_id = ? AND is_current = 1
        """,
        (media_id,),
    )
    connection.execute(
        """
        INSERT INTO media_transcript_versions (
            version_id, media_id, stage_id, version_number,
            subtitle_source, subtitle_language, selection_basis,
            is_current, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (
            version_id,
            media_id,
            stage_id,
            version_number,
            subtitle_source,
            subtitle_language,
            selection_basis,
            created_at,
        ),
    )
    if verified_platform_caption is not None:
        connection.execute(
            """
            INSERT INTO media_subtitle_candidates (
                candidate_id, version_id, platform, language,
                candidate_type, fetched_at, raw_identifier,
                selection_basis
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid4().hex,
                version_id,
                verified_platform_caption.platform or platform,
                verified_platform_caption.track_language,
                subtitle_source,
                verified_platform_caption.fetched_at,
                verified_platform_caption.track_id,
                selection_basis,
            ),
        )
    connection.execute(
        """
        DELETE FROM media_artifacts
        WHERE media_id = ? AND kind IN ('main_transcript', 'srt', 'source_subtitle')
        """,
        (media_id,),
    )
    for kind, relative_path, digest, size_bytes in written:
        connection.execute(
            """
            INSERT INTO media_transcript_version_artifacts (
                version_id, kind, relative_path, sha256, size_bytes
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (version_id, kind, relative_path, digest, size_bytes),
        )
        connection.execute(
            """
            INSERT INTO media_artifacts (
                artifact_id, media_id, stage_id, kind, relative_path,
                sha256, size_bytes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid4().hex,
                media_id,
                stage_id,
                kind,
                relative_path,
                digest,
                size_bytes,
                created_at,
            ),
        )
    return version_id


def _ensure_column(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    existing = {
        str(row["name"])
        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _client_status(status: str | None) -> str:
    value = str(status or "not_requested")
    if value in {
        "waiting_transcript",
        "waiting_classification",
        "queued",
        "generation_queued",
    }:
        return "queued"
    if value in {"processing", "leased", "running"}:
        return "running"
    if value == "failed":
        return "failed"
    if value == "completed":
        return "completed"
    return "not_requested"


def _active_stage(stage: sqlite3.Row | None) -> str | None:
    if stage is None or _client_status(str(stage["status"])) not in {"queued", "running"}:
        return None
    return str(stage["stage_kind"])


def _client_failure(
    stage: sqlite3.Row | None,
    *,
    target: str,
) -> dict[str, Any] | None:
    if stage is None or _client_status(str(stage["status"])) != "failed":
        return None
    retryable = bool(stage["retryable"])
    if target == "summarize":
        hint = "可重新生成总结。" if retryable else "请检查分析配置后重新总结。"
    else:
        hint = "可安全重试媒体转写。" if retryable else "请在媒体详情中处理需关注项。"
    return {
        "category": str(stage["error_code"] or "processing_failed"),
        "stage": str(stage["stage_kind"]),
        "message": str(stage["error_message"] or "处理失败"),
        "hint": hint,
        "retryable": retryable,
    }


def _write_verified_temporary(path: Path, data: bytes) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    expected_sha256 = sha256(data).hexdigest()
    expected_size = len(data)
    try:
        with path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _verify_artifact_data(
            path.read_bytes(),
            expected_sha256=expected_sha256,
            expected_size=expected_size,
        )
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return expected_sha256, expected_size


def _verify_artifact_data(
    data: bytes,
    *,
    expected_sha256: str,
    expected_size: int,
) -> None:
    if len(data) != expected_size or sha256(data).hexdigest() != expected_sha256:
        raise ArtifactIntegrityError("artifact size or SHA-256 does not match metadata")


def _validate_transcript_and_srt(
    main_transcript: str,
    srt: str,
    *,
    media_duration_seconds: float | None = None,
) -> None:
    normalized_transcript = re.sub(r"\s+", "", main_transcript)
    cue_texts, first_start_ms, last_end_ms, max_gap_ms = _validated_srt(srt)
    if re.sub(r"\s+", "", "".join(cue_texts)) != normalized_transcript:
        raise ValueError("srt cue text must cover main_transcript in order")
    if isinstance(media_duration_seconds, bool) or not isinstance(
        media_duration_seconds,
        (int, float),
    ):
        raise ValueError("media_duration_seconds must be a finite number")
    duration = float(media_duration_seconds)
    if duration <= 0 or not math.isfinite(duration):
        raise ValueError("media_duration_seconds must be a positive finite number")
    duration_ms = duration * 1000
    tolerance_ms = max(250, min(1000, round(duration_ms * 0.1)))
    if last_end_ms > duration_ms + tolerance_ms:
        raise ValueError("srt timeline exceeds media duration")
    if timeline_is_obviously_incomplete(
        first_start_ms=first_start_ms,
        last_end_ms=last_end_ms,
        max_gap_ms=max_gap_ms,
        media_duration_seconds=duration,
    ):
        raise ValueError("srt timeline is obviously incomplete for media duration")


def transcript_text_from_srt(srt: str) -> str:
    cue_texts, _, _, _ = _validated_srt(srt)
    return "\n".join(cue_texts)


def _validated_srt(srt: str) -> tuple[list[str], int, int, int]:
    blocks = re.split(r"\n\s*\n", srt.replace("\r\n", "\n").strip())
    expected_index = 1
    previous_start_ms = -1
    previous_end_ms = 0
    first_start_ms = 0
    last_end_ms = 0
    max_gap_ms = 0
    cue_texts: list[str] = []
    for block in blocks:
        lines = block.splitlines()
        if len(lines) < 3:
            raise ValueError("srt must contain numbered cues with timestamps and text")
        try:
            index = int(lines[0].lstrip("\ufeff").strip())
        except ValueError as exc:
            raise ValueError("srt cue index must be an integer") from exc
        if index != expected_index:
            raise ValueError("srt cue indexes must start at 1 and be sequential")

        timeline = parse_srt_timeline(lines[1])
        if timeline is None:
            raise ValueError("srt cue timestamp is invalid")
        start_ms, end_ms = timeline
        if end_ms <= start_ms:
            raise ValueError("srt cue end must be after its start")
        if start_ms < previous_start_ms:
            raise ValueError("srt cue timestamps must be ordered")

        cue_text = " ".join(" ".join(lines[2:]).split())
        plain_cue_text = " ".join(re.sub(r"<[^>]+>", "", cue_text).split())
        if not plain_cue_text:
            raise ValueError("srt cue text must not be empty")
        cue_texts.append(plain_cue_text)
        if expected_index == 1:
            first_start_ms = start_ms
        else:
            max_gap_ms = max(max_gap_ms, start_ms - previous_end_ms)
        expected_index += 1
        previous_start_ms = start_ms
        previous_end_ms = max(previous_end_ms, end_ms)
        last_end_ms = max(last_end_ms, end_ms)
    return cue_texts, first_start_ms, last_end_ms, max_gap_ms
