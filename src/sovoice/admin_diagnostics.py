from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Any

from .sqlite_connection import connect_sqlite


ERROR_CATEGORIES = (
    "retryable",
    "configuration_required",
    "authorization_required",
    "selection_required",
    "quality_gate_failed",
    "permanently_unsupported",
)


def user_error_category(error_code: object, message: object, *, retryable: object) -> str:
    code = str(error_code or "").lower()
    text = str(message or "").lower()
    if code in {"authorization_required", "download_forbidden", "download_po_token_required"}:
        return "authorization_required"
    if code in {"selection_required", "speaker_selection_required"}:
        return "selection_required"
    if "quality" in code or "quality gate" in text:
        return "quality_gate_failed"
    if "configuration" in code or code.endswith("_dependency_missing"):
        return "configuration_required"
    if code in {"drm_protected", "download_drm_protected", "permanently_unsupported"}:
        return "permanently_unsupported"
    if retryable is True or retryable == 1:
        return "retryable"
    return "permanently_unsupported"


class AdminDiagnostics:
    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()
        self.database_path = self.workspace / "media.sqlite3"

    def snapshot(self, *, request_id: str) -> dict[str, Any]:
        now = datetime.now(UTC)
        with self._connect() as connection:
            stages = self._stages(connection)
            leases = self._leases(connection)
            leases.extend(self._relay_leases())
            workers = self._workers(connection, now)
            backlog = self._queue_backlog(connection)
            feeds = self._feed_health(connection)
            slots = self._realtime_slots(connection, workers)
            errors = self._recent_errors(connection)
            correlations = self._correlations(connection)
        return {
            "schema_version": 1,
            "generated_at": now.isoformat(),
            "request_id": str(request_id),
            "media_stages": stages,
            "leases": leases,
            "workers": workers,
            "queue_backlog": backlog,
            "feed_health": feeds,
            "temporary_files": self._temporary_files(),
            "realtime_slots": slots,
            "recent_errors": errors,
            "correlations": correlations,
            "error_categories": list(ERROR_CATEGORIES),
        }

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _stages(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        persisted = _optional_column(connection, "processing_stages", "correlation_id", "stage")
        rows = connection.execute(
            f"""
            SELECT media.media_id, target.target_id, stage.stage_id, stage.kind,
                   stage.status, stage.worker_id, stage.lease_id,
                   {persisted} AS correlation_id, stage.updated_at
            FROM processing_stages AS stage
            JOIN processing_targets AS target ON target.target_id = stage.target_id
            JOIN media_entries AS media ON media.media_id = target.media_id
            ORDER BY stage.updated_at DESC, stage.stage_id DESC
            LIMIT 100
            """
        ).fetchall()
        return [
            {
                "correlation_id": _resource_correlation(
                    connection,
                    "media_stage",
                    row["stage_id"],
                    row["correlation_id"],
                ),
                "media_id": str(row["media_id"]),
                "target_id": str(row["target_id"]),
                "stage_id": str(row["stage_id"]),
                "kind": str(row["kind"]),
                "status": str(row["status"]),
                "worker_id": row["worker_id"],
                "lease_diagnostic_id": _diagnostic_id("lease", row["lease_id"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in rows
        ]

    @staticmethod
    def _leases(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        persisted = _optional_column(connection, "processing_stages", "correlation_id", "stage")
        rows = connection.execute(
            f"""
            SELECT media.media_id, stage.stage_id AS resource_id, stage.lease_id,
                   {persisted} AS correlation_id,
                   stage.worker_id, stage.status, stage.lease_expires_at
            FROM processing_stages AS stage
            JOIN processing_targets AS target ON target.target_id = stage.target_id
            JOIN media_entries AS media ON media.media_id = target.media_id
            WHERE stage.lease_id IS NOT NULL
            ORDER BY stage.updated_at DESC
            LIMIT 100
            """
        ).fetchall()
        leases = [
            {
                "correlation_id": _resource_correlation(
                    connection,
                    "media_stage",
                    row["resource_id"],
                    row["correlation_id"],
                ),
                "resource_type": "media_stage",
                "resource_id": str(row["resource_id"]),
                "media_id": str(row["media_id"]),
                "lease_diagnostic_id": _diagnostic_id("lease", row["lease_id"]),
                "worker_id": str(row["worker_id"] or ""),
                "status": str(row["status"]),
                "expires_at": row["lease_expires_at"],
            }
            for row in rows
        ]
        active_status_by_table = {
            "realtime_operations": "status = 'leased'",
            "realtime_tts_generations": "status IN ('reserved', 'processing')",
        }
        for table, resource_column, resource_type, link_type in (
            ("realtime_operations", "operation_id", "realtime_asr", "realtime_operation"),
            ("realtime_tts_generations", "generation_id", "realtime_tts", "realtime_tts"),
            ("voice_generations", "generation_id", "offline_tts", "voice_generation"),
            ("voice_profile_jobs", "job_id", "voice_profile", "voice_profile"),
            ("atomic_operations", "operation_id", "atomic_operation", "atomic_operation"),
            ("voice_generation_segments", "segment_id", "longform_segment", "longform_segment"),
            ("voice_generation_segment_candidates", "candidate_id", "longform_candidate", "longform_candidate"),
        ):
            if not _has_columns(
                connection, table, resource_column, "lease_id", "worker_id", "status", "updated_at"
            ):
                continue
            expires = "lease_expires_at" if _column_exists(connection, table, "lease_expires_at") else "NULL"
            persisted = "correlation_id" if _column_exists(connection, table, "correlation_id") else "NULL"
            active_status = active_status_by_table.get(table, "1 = 1")
            query = (
                f"SELECT {resource_column} AS resource_id, lease_id, worker_id, status, "
                f"{expires} AS expires_at, {persisted} AS persisted_correlation "
                f"FROM {table} WHERE lease_id IS NOT NULL AND {active_status} "
                "ORDER BY updated_at DESC LIMIT 100"
            )
            for row in connection.execute(query).fetchall():
                leases.append(
                    {
                        "correlation_id": _resource_correlation(
                            connection,
                            link_type,
                            row["resource_id"],
                            row["persisted_correlation"],
                        ),
                        "resource_type": resource_type,
                        "resource_id": str(row["resource_id"]),
                        "lease_diagnostic_id": _diagnostic_id("lease", row["lease_id"]),
                        "worker_id": str(row["worker_id"] or ""),
                        "status": str(row["status"]),
                        "expires_at": row["expires_at"],
                    }
                )
        if _has_columns(
            connection,
            "voice_design_batches",
            "batch_id",
            "validation_lease_id",
            "validation_worker_id",
            "validation_lease_expires_at",
            "status",
        ):
            for row in connection.execute(
                """
                SELECT batch_id AS resource_id,
                       validation_lease_id AS lease_id,
                       validation_worker_id AS worker_id,
                       validation_lease_expires_at AS expires_at, status
                FROM voice_design_batches
                WHERE validation_lease_id IS NOT NULL
                """
            ).fetchall():
                leases.append(
                    {
                        "correlation_id": _correlation(row["resource_id"], row["lease_id"]),
                        "resource_type": "voice_design_validation",
                        "resource_id": str(row["resource_id"]),
                        "lease_diagnostic_id": _diagnostic_id("lease", row["lease_id"]),
                        "worker_id": str(row["worker_id"] or ""),
                        "status": str(row["status"]),
                        "expires_at": row["expires_at"],
                    }
                )
        if _has_columns(
            connection,
            "voice_design_candidates",
            "candidate_id",
            "lease_id",
            "worker_id",
            "lease_expires_at",
            "status",
        ):
            for row in connection.execute(
                """
                SELECT candidate_id AS resource_id, lease_id, worker_id,
                       lease_expires_at AS expires_at, status
                FROM voice_design_candidates WHERE lease_id IS NOT NULL
                """
            ).fetchall():
                leases.append(
                    {
                        "correlation_id": _correlation(row["resource_id"], row["lease_id"]),
                        "resource_type": "voice_design_generation",
                        "resource_id": str(row["resource_id"]),
                        "lease_diagnostic_id": _diagnostic_id("lease", row["lease_id"]),
                        "worker_id": str(row["worker_id"] or ""),
                        "status": str(row["status"]),
                        "expires_at": row["expires_at"],
                    }
                )
        return leases

    def _relay_leases(self) -> list[dict[str, Any]]:
        database_path = self.workspace / "file-relay" / "relay.sqlite3"
        if not database_path.is_file():
            return []
        with connect_sqlite(database_path) as connection:
            connection.row_factory = sqlite3.Row
            if not _has_columns(
                connection,
                "relay_grants",
                "session_id",
                "worker_id",
                "lease_id",
                "expires_at",
            ):
                return []
            return [
                {
                    "correlation_id": _resource_correlation(
                        connection,
                        "relay_grant",
                        row["session_id"],
                        None,
                    ),
                    "resource_type": "relay_grant",
                    "resource_id": str(row["session_id"]),
                    "lease_diagnostic_id": _diagnostic_id("lease", row["lease_id"]),
                    "worker_id": str(row["worker_id"]),
                    "status": "active",
                    "expires_at": row["expires_at"],
                }
                for row in connection.execute(
                    "SELECT session_id, worker_id, lease_id, expires_at "
                    "FROM relay_grants WHERE expires_at > ? "
                    "ORDER BY created_at DESC LIMIT 100",
                    (datetime.now(UTC).isoformat(),),
                ).fetchall()
            ]

    @staticmethod
    def _workers(connection: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
        rows = connection.execute(
            """
            SELECT worker_id, capabilities_json, software_version, model_revisions_json,
                   slots_json, slot_capacity_json, mode, last_seen_at, heartbeat_expires_at
            FROM media_workers ORDER BY worker_id
            """
        ).fetchall()
        workers = []
        for row in rows:
            expires = str(row["heartbeat_expires_at"] or "")
            workers.append(
                {
                    "worker_id": str(row["worker_id"]),
                    "heartbeat": "active" if expires > now.isoformat() else "expired",
                    "last_seen_at": row["last_seen_at"],
                    "heartbeat_expires_at": row["heartbeat_expires_at"],
                    "capabilities": sorted(_json(row["capabilities_json"], [])),
                    "model_revisions": _json(row["model_revisions_json"], {}),
                    "slots": _json(row["slots_json"], {}),
                    "slot_capacity": _json(row["slot_capacity_json"], {}),
                    "software_version": row["software_version"],
                    "mode": str(row["mode"]),
                }
            )
        return workers

    @staticmethod
    def _queue_backlog(connection: sqlite3.Connection) -> dict[str, Any]:
        by_domain = {
            "media_stage": _status_count(connection, "processing_stages", "queued"),
            "realtime_asr": _status_count(connection, "realtime_operations", "pending"),
            "realtime_tts": _status_count(connection, "realtime_tts_generations", "reserved"),
            "voice_profile": _status_count(connection, "voice_profile_jobs", "queued"),
            "voice_design": _status_count(connection, "voice_design_candidates", "queued"),
            "voice_design_validation": _status_count(
                connection, "voice_design_batches", "validation_queued"
            ),
            "voice_generation": _status_count(connection, "voice_generations", "queued"),
            "longform_tts": _status_count(connection, "voice_generation_segments", "queued"),
            "longform_candidate": _status_count(
                connection, "voice_generation_segment_candidates", "queued"
            ),
            "atomic_operation": _status_count(connection, "atomic_operations", "queued"),
        }
        rows = (
            connection.execute(
                "SELECT kind, COUNT(*) AS count FROM processing_stages WHERE status = 'queued' GROUP BY kind ORDER BY kind"
            ).fetchall()
            if _has_columns(connection, "processing_stages", "kind", "status")
            else []
        )
        by_kind = {str(row["kind"]): int(row["count"]) for row in rows}
        return {
            "total": sum(by_domain.values()),
            "by_domain": by_domain,
            "by_kind": by_kind,
        }

    @staticmethod
    def _feed_health(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = connection.execute(
            "SELECT subscription_id, platform, creator_id, payload_json FROM media_subscriptions ORDER BY rowid"
        ).fetchall()
        feeds = []
        for row in rows:
            payload = _json(row["payload_json"], {})
            feeds.append(
                {
                    "subscription_id": str(row["subscription_id"]),
                    "platform": row["platform"],
                    "creator_id": row["creator_id"],
                    "status": str(payload.get("status") or "active"),
                    "health": str(payload.get("feed_health") or "unknown"),
                    "last_checked_at": payload.get("last_checked_at"),
                    "next_retry_at": payload.get("next_retry_at"),
                    "consecutive_failure_count": int(payload.get("consecutive_failure_count") or 0),
                    "error_present": bool(payload.get("last_error")),
                }
            )
        return feeds

    @staticmethod
    def _realtime_slots(connection: sqlite3.Connection, workers: list[dict[str, Any]]) -> dict[str, Any]:
        capacity = {
            "asr": sum(int(worker["slot_capacity"].get("realtime_asr", 0)) for worker in workers),
            "tts": sum(int(worker["slot_capacity"].get("realtime_tts", 0)) for worker in workers),
        }
        asr_used = sum(
            _status_count(connection, "realtime_sessions", status)
            for status in ("active", "finalizing")
        )
        tts_used = sum(
            _status_count(connection, "realtime_tts_generations", status)
            for status in ("reserved", "processing")
        )
        return {
            "asr": {"capacity": capacity["asr"], "used": int(asr_used), "available": max(0, capacity["asr"] - int(asr_used))},
            "tts": {"capacity": capacity["tts"], "used": int(tts_used), "available": max(0, capacity["tts"] - int(tts_used))},
        }

    @staticmethod
    def _recent_errors(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        errors: list[dict[str, Any]] = []
        stage_correlation = _optional_column(
            connection, "processing_stages", "correlation_id", "stage"
        )
        realtime_tts_correlation = _optional_column(
            connection, "realtime_tts_generations", "correlation_id"
        )
        generation_correlation = _optional_column(
            connection, "voice_generations", "correlation_id"
        )
        queries = (
            (
                "media_stage",
                ("processing_stages", "processing_targets", "media_entries"),
                f"""
                SELECT stage.stage_id AS resource_id, media.media_id, stage.worker_id,
                       stage.lease_id, stage.error_code, stage.error_message,
                       stage.retryable, {stage_correlation} AS persisted_correlation,
                       stage.updated_at
                FROM processing_stages AS stage
                JOIN processing_targets AS target ON target.target_id = stage.target_id
                JOIN media_entries AS media ON media.media_id = target.media_id
                WHERE stage.status = 'failed'
                """,
            ),
            (
                "realtime_asr",
                ("realtime_operations",),
                "SELECT operation_id AS resource_id, NULL AS media_id, worker_id, lease_id, "
                "'realtime_asr_failed' AS error_code, error_message, 1 AS retryable, "
                "NULL AS persisted_correlation, updated_at "
                "FROM realtime_operations WHERE status = 'failed'",
            ),
            (
                "realtime_tts",
                ("realtime_tts_generations",),
                "SELECT generation_id AS resource_id, NULL AS media_id, worker_id, lease_id, "
                "'realtime_tts_failed' AS error_code, error_message, 1 AS retryable, "
                f"{realtime_tts_correlation} AS persisted_correlation, updated_at "
                "FROM realtime_tts_generations WHERE status IN ('failed', 'canceled') AND error_message IS NOT NULL",
            ),
            (
                "voice_profile",
                ("voice_profile_jobs",),
                "SELECT job_id AS resource_id, NULL AS media_id, worker_id, lease_id, error_code, "
                "error_message, 0 AS retryable, NULL AS persisted_correlation, updated_at "
                "FROM voice_profile_jobs WHERE status = 'failed'",
            ),
            (
                "voice_design",
                ("voice_design_candidates",),
                "SELECT candidate_id AS resource_id, NULL AS media_id, worker_id, lease_id, "
                "'voice_design_failed' AS error_code, failure_reason AS error_message, 1 AS retryable, "
                "NULL AS persisted_correlation, COALESCE(failed_at, '') AS updated_at "
                "FROM voice_design_candidates WHERE status = 'failed'",
            ),
            (
                "voice_generation",
                ("voice_generations",),
                "SELECT generation_id AS resource_id, NULL AS media_id, worker_id, lease_id, error_code, "
                f"error_message, 1 AS retryable, {generation_correlation} AS persisted_correlation, "
                "COALESCE(updated_at, created_at) AS updated_at "
                "FROM voice_generations WHERE status IN ('failed', 'integrity_failed')",
            ),
            (
                "longform_tts",
                ("voice_generation_segment_attempts",),
                "SELECT attempt_id AS resource_id, NULL AS media_id, worker_id, NULL AS lease_id, "
                "'longform_tts_failed' AS error_code, error_message, 1 AS retryable, "
                "NULL AS persisted_correlation, COALESCE(completed_at, started_at) AS updated_at "
                "FROM voice_generation_segment_attempts "
                "WHERE status IN ('failed', 'integrity_failed')",
            ),
            (
                "atomic_operation",
                ("atomic_operations",),
                "SELECT operation_id AS resource_id, NULL AS media_id, worker_id, lease_id, "
                "'atomic_operation_failed' AS error_code, error_message, 1 AS retryable, "
                "NULL AS persisted_correlation, updated_at "
                "FROM atomic_operations WHERE status = 'failed'",
            ),
        )
        for resource_type, tables, query in queries:
            if not all(_table_exists(connection, table) for table in tables):
                continue
            try:
                rows = connection.execute(query).fetchall()
            except sqlite3.OperationalError:
                continue
            for row in rows:
                category = user_error_category(
                    row["error_code"], row["error_message"], retryable=row["retryable"]
                )
                errors.append(
                    {
                        "correlation_id": _resource_correlation(
                            connection,
                            _link_type(resource_type),
                            row["resource_id"],
                            row["persisted_correlation"],
                        ),
                        "resource_type": resource_type,
                        "resource_id": str(row["resource_id"]),
                        "media_id": row["media_id"],
                        "worker_id": row["worker_id"],
                        "lease_diagnostic_id": _diagnostic_id("lease", row["lease_id"]),
                        "error_code": str(row["error_code"] or "unknown"),
                        "category": category,
                        "user_category": category,
                        "detail_sha256": sha256(
                            str(row["error_message"] or "").encode()
                        ).hexdigest(),
                        "updated_at": str(row["updated_at"] or ""),
                    }
                )
        if _has_columns(
            connection,
            "voice_design_validation_events",
            "event_id",
            "batch_id",
            "event_type",
            "detail",
            "created_at",
        ):
            for row in connection.execute(
                "SELECT event_id, batch_id, worker_id, lease_id, detail, created_at "
                "FROM voice_design_validation_events WHERE event_type IN ('failed', 'interrupted')"
            ).fetchall():
                errors.append(
                    {
                        "correlation_id": _resource_correlation(
                            connection,
                            "voice_design_validation",
                            row["batch_id"],
                            None,
                        ),
                        "resource_type": "voice_design_validation",
                        "resource_id": str(row["batch_id"]),
                        "media_id": None,
                        "worker_id": row["worker_id"],
                        "lease_diagnostic_id": _diagnostic_id("lease", row["lease_id"]),
                        "error_code": "voice_design_validation_failed",
                        "category": "retryable",
                        "user_category": "retryable",
                        "detail_sha256": sha256(str(row["detail"] or "").encode()).hexdigest(),
                        "updated_at": str(row["created_at"]),
                    }
                )
        errors.sort(key=lambda item: str(item["updated_at"]), reverse=True)
        return errors[:100]

    @staticmethod
    def _correlations(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        if not _has_columns(
            connection,
            "voice_generations",
            "generation_id",
            "snapshot_json",
            "request_id",
            "correlation_id",
        ):
            return []
        correlations = []
        rows = connection.execute(
            "SELECT generation_id, snapshot_json, request_id, correlation_id "
            "FROM voice_generations ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
        for row in rows:
            snapshot = _json(row["snapshot_json"], {})
            request_id = str(row["request_id"] or snapshot.get("request_id") or "")
            correlation_id = str(
                row["correlation_id"] or snapshot.get("correlation_id") or ""
            )
            source = snapshot.get("source") if isinstance(snapshot.get("source"), dict) else {}
            media_id = str(source.get("media_id") or "")
            if not request_id or not media_id or not correlation_id:
                continue
            if not all(
                _table_exists(connection, table)
                for table in ("processing_stages", "processing_targets")
            ):
                continue
            stages = connection.execute(
                """
                SELECT stage.stage_id
                FROM processing_stages AS stage
                JOIN processing_targets AS target ON target.target_id = stage.target_id
                WHERE target.media_id = ? AND stage.correlation_id = ?
                ORDER BY stage.created_at, stage.stage_id
                """,
                (media_id, correlation_id),
            ).fetchall()
            stage_ids = [str(stage["stage_id"]) for stage in stages]
            lease_ids = []
            if stage_ids and _has_columns(
                connection, "processing_stage_events", "stage_id", "lease_diagnostic_id"
            ):
                placeholders = ",".join("?" for _ in stage_ids)
                lease_ids = [
                    str(event["lease_diagnostic_id"])
                    for event in connection.execute(
                        f"SELECT DISTINCT lease_diagnostic_id FROM processing_stage_events "
                        f"WHERE stage_id IN ({placeholders}) AND correlation_id = ? "
                        "AND lease_diagnostic_id IS NOT NULL",
                        [*stage_ids, correlation_id],
                    ).fetchall()
                ]
            correlations.append(
                {
                    "correlation_id": correlation_id,
                    "request_id": request_id,
                    "media_id": media_id,
                    "stage_ids": stage_ids,
                    "lease_diagnostic_ids": sorted(lease_ids),
                    "generation_id": str(row["generation_id"]),
                }
            )
        return correlations

    def _temporary_files(self) -> dict[str, Any]:
        files = []
        for path in self.workspace.rglob("*"):
            if not path.is_file() or "evidence" in path.parts:
                continue
            if not (path.name.endswith(".tmp") or path.name.startswith(".")):
                continue
            stat = path.stat()
            files.append(
                {
                    "path_sha256": sha256(
                        path.relative_to(self.workspace).as_posix().encode()
                    ).hexdigest(),
                    "suffix": path.suffix,
                    "size_bytes": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                }
            )
        files.sort(key=lambda item: str(item["path_sha256"]))
        return {"count": len(files), "total_bytes": sum(int(item["size_bytes"]) for item in files), "files": files[:100]}


def _json(value: object, fallback: Any) -> Any:
    try:
        parsed = json.loads(str(value))
    except (TypeError, json.JSONDecodeError):
        return fallback
    return parsed if isinstance(parsed, type(fallback)) else fallback


def _correlation(*values: object) -> str:
    material = "\x00".join(str(value or "") for value in values)
    return f"corr-{sha256(material.encode()).hexdigest()[:20]}"


def _resource_correlation(
    connection: sqlite3.Connection,
    resource_type: str,
    resource_id: object,
    persisted: object,
) -> str:
    direct = str(persisted or "")
    if direct:
        return direct
    if _has_columns(
        connection,
        "request_resource_correlations",
        "resource_type",
        "resource_id",
        "correlation_id",
        "created_at",
    ):
        row = connection.execute(
            "SELECT correlation_id FROM request_resource_correlations "
            "WHERE resource_type = ? AND resource_id = ? "
            "ORDER BY created_at DESC, request_id DESC LIMIT 1",
            (resource_type, str(resource_id)),
        ).fetchone()
        if row is not None and row[0]:
            return str(row[0])
    return _correlation(resource_type, resource_id)


def _link_type(resource_type: str) -> str:
    return {
        "realtime_asr": "realtime_operation",
        "voice_generation": "voice_generation",
    }.get(resource_type, resource_type)


def _diagnostic_id(prefix: str, value: object) -> str | None:
    raw = str(value or "")
    if not raw:
        return None
    return f"{prefix}-{sha256(raw.encode()).hexdigest()[:16]}"


def _status_count(connection: sqlite3.Connection, table: str, status: str) -> int:
    if not _has_columns(connection, table, "status"):
        return 0
    return int(
        connection.execute(
            f"SELECT COUNT(*) FROM {table} WHERE status = ?", (status,)
        ).fetchone()[0]
    )


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _column_exists(connection: sqlite3.Connection, table: str, column: str) -> bool:
    return any(str(row[1]) == column for row in connection.execute(f"PRAGMA table_info({table})"))


def _optional_column(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    alias: str = "",
) -> str:
    if not _column_exists(connection, table, column):
        return "NULL"
    return f"{alias}.{column}" if alias else column


def _has_columns(connection: sqlite3.Connection, table: str, *columns: str) -> bool:
    return _table_exists(connection, table) and all(
        _column_exists(connection, table, column) for column in columns
    )
