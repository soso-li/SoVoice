from __future__ import annotations

from collections.abc import Callable
import base64
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any, Literal
import unicodedata
from uuid import uuid4

from .sqlite_connection import connect_sqlite
from .strict_http_url import parse_strict_http_url
from .voice_profile_assets import VoiceProfileAssetIntegrity
from .voice_profile_authorizations import VoiceAuthorizationStore
from .voice_profile_errors import (
    VoiceProfileConflictError,
    VoiceProfileLeaseError as VoiceProfileLeaseError,
)
from .voice_profile_handoffs import VoiceLocalFileHandoffStore
from .voice_profile_leases import VoiceProfileLeaseStore
from .voice_profile_sources import (
    VoiceSourceKind,
    normalize_voice_source,
    public_voice_source,
)
from .voice_profile_storage import write_atomic


VOICE_PROFILE_CAPABILITY = "voice_profile_extraction"
VOICE_PROFILE_LEASE_SECONDS = 5 * 60
VOICE_LOCAL_HANDOFF_TTL_SECONDS = 10 * 60
MAX_VOICE_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_VOICE_RESULT_BYTES = 96 * 1024 * 1024
FAKE_VOICE_PROFILE_REVISION = "fake-voice-profile-v1"
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


class VoiceProfileStore:
    """Persistent authorization and authorized voice-profile extraction state."""

    def __init__(
        self,
        workspace_dir: Path,
        *,
        clock: Callable[[], datetime] | None = None,
        backend_revision: str = FAKE_VOICE_PROFILE_REVISION,
    ) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.database_path = self.workspace_dir / "media.sqlite3"
        self.root = self.workspace_dir / "voice-studio"
        self.evidence_dir = self.root / "evidence"
        self.profiles_dir = self.root / "profiles"
        self.staging_dir = self.root / "staging"
        self.pending_sources_dir = self.root / "profile-sources"
        self.speaker_candidates_dir = self.root / "speaker-candidates"
        for path in (
            self.evidence_dir,
            self.profiles_dir,
            self.staging_dir,
            self.pending_sources_dir,
            self.speaker_candidates_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.backend_revision = _required_text(
            backend_revision, "backend_revision"
        )
        self._ensure_schema()
        self.authorizations = VoiceAuthorizationStore(
            self.database_path,
            self.evidence_dir,
            clock=self.clock,
            audit=self._event,
            max_evidence_bytes=MAX_VOICE_ARTIFACT_BYTES,
        )
        self.leases = VoiceProfileLeaseStore(
            self.database_path,
            clock=self.clock,
            audit=self._event,
            authorization_store=self.authorizations,
            profile_payload=self._profile_payload,
            capability=VOICE_PROFILE_CAPABILITY,
            lease_seconds=VOICE_PROFILE_LEASE_SECONDS,
        )
        self.asset_integrity = VoiceProfileAssetIntegrity(self.profiles_dir)
        self.local_file_handoffs = VoiceLocalFileHandoffStore(
            self.database_path,
            clock=self.clock,
            audit=self._event,
            capability=VOICE_PROFILE_CAPABILITY,
            ttl_seconds=VOICE_LOCAL_HANDOFF_TTL_SECONDS,
        )
        self._reconcile_storage()

    def create_authorization(self, **values: Any) -> dict[str, Any]:
        return self.authorizations.create(**values)

    def get_authorization(
        self, owner_id: str, authorization_id: str
    ) -> dict[str, Any]:
        return self.authorizations.get(owner_id, authorization_id)

    def list_authorizations(self, owner_id: str) -> list[dict[str, Any]]:
        return self.authorizations.list(owner_id)

    def create_ai_designed_profile(
        self,
        *,
        owner_id: str,
        display_name: str,
        source: dict[str, Any],
        reference_audio: bytes,
        reference_sha256: str,
        backend_revision: str,
    ) -> dict[str, Any]:
        owner_id = _required_text(owner_id, "owner_id")
        display_name = _required_text(display_name, "display_name")
        backend_revision = _required_text(backend_revision, "backend_revision")
        if not isinstance(source, dict) or source.get("type") != "ai_voice_design":
            raise ValueError("AI voice profile source is invalid")
        batch_id = _required_text(source.get("batch_id"), "source.batch_id")
        reference_sha256 = _required_text(
            reference_sha256, "reference_sha256"
        ).lower()
        if (
            not reference_audio
            or not re.fullmatch(r"[0-9a-f]{64}", reference_sha256)
            or sha256(reference_audio).hexdigest() != reference_sha256
        ):
            raise ValueError("AI voice reference checksum does not match")
        source = {**source, "candidate_sha256": reference_sha256}
        identity_seed = f"{owner_id}\0{batch_id}".encode("utf-8")
        identity_hash = sha256(identity_seed).hexdigest()
        profile_id = identity_hash[:32]
        authorization_id = f"ai-{identity_hash[32:]}"
        audit_identity = f"voice_{identity_hash}"
        now = self.clock().isoformat()
        source_path = self.pending_sources_dir / f"{profile_id}.wav"
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT * FROM voice_profiles WHERE profile_id = ? AND owner_id = ?",
                (profile_id, owner_id),
            ).fetchone()
            if existing is not None:
                existing_source = json.loads(str(existing["source_json"]))
                if str(existing_source.get("candidate_sha256") or "") == reference_sha256:
                    if str(existing["status"]) == "failed":
                        write_atomic(source_path, reference_audio)
                        retry_at = self.clock().isoformat()
                        connection.execute(
                            """
                            UPDATE voice_profiles
                            SET status = 'queued', updated_at = ?
                            WHERE profile_id = ? AND status = 'failed'
                            """,
                            (retry_at, profile_id),
                        )
                        connection.execute(
                            """
                            UPDATE voice_profile_jobs
                            SET status = 'queued', worker_id = NULL, lease_id = NULL,
                                leased_at = NULL, lease_expires_at = NULL,
                                error_code = NULL, error_message = NULL,
                                backend_revision = ?, updated_at = ?
                            WHERE profile_id = ? AND status = 'failed'
                            """,
                            (backend_revision, retry_at, profile_id),
                        )
                        existing = connection.execute(
                            "SELECT * FROM voice_profiles WHERE profile_id = ?",
                            (profile_id,),
                        ).fetchone()
                        assert existing is not None
                    return self._profile_payload(connection, existing)
                raise VoiceProfileConflictError(
                    "voice_profile_changed",
                    "AI voice profile promotion conflicts with an existing profile",
                )
        write_atomic(source_path, reference_audio)
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT INTO voice_authorizations (
                        authorization_id, owner_id, voice_owner, subject_kind,
                        rights_basis, purposes_json, expires_at, created_by,
                        created_at, status
                    ) VALUES (?, ?, ?, 'ai_generated', 'system_generated',
                              '["narration"]', '9999-12-31T23:59:59+00:00',
                              ?, ?, 'active')
                    """,
                    (
                        authorization_id,
                        owner_id,
                        "AI 设计音色",
                        owner_id,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO voice_profiles (
                        profile_id, owner_id, authorization_id,
                        profile_audit_identity, display_name, voice_owner,
                        purpose, source_json, speaker_count, target_speaker_id,
                        speaker_confirmed, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'AI 设计音色', 'narration', ?,
                              1, 'synthetic-design', 1, 'queued', ?, ?)
                    """,
                    (
                        profile_id,
                        owner_id,
                        authorization_id,
                        audit_identity,
                        display_name,
                        json.dumps(source, ensure_ascii=False, sort_keys=True),
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO voice_profile_jobs (
                        job_id, profile_id, owner_id, backend_revision, status, attempts,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?)
                    """,
                    (
                        uuid4().hex,
                        profile_id,
                        owner_id,
                        backend_revision,
                        now,
                        now,
                    ),
                )
                self._event(
                    connection,
                    owner_id=owner_id,
                    event="ai_voice_profile_queued",
                    authorization_id=authorization_id,
                    profile_id=profile_id,
                    detail={
                        "batch_id": batch_id,
                        "backend_revision": backend_revision,
                    },
                )
        except Exception:
            source_path.unlink(missing_ok=True)
            raise
        return self.get_profile(owner_id, profile_id)

    def pending_source(
        self, worker_id: str, profile_id: str, lease_id: str
    ) -> bytes:
        with self._connect() as connection:
            lease = self._current_lease(connection, worker_id, lease_id)
            if str(lease["profile_id"]) != profile_id:
                raise VoiceProfileLeaseError(
                    "voice profile source does not belong to this lease"
                )
            source = json.loads(str(lease["source_json"]))
        if VoiceSourceKind.from_source(source) is not VoiceSourceKind.AI_VOICE_DESIGN:
            raise VoiceProfileLeaseError("voice profile source is not Hub-managed")
        data = (self.pending_sources_dir / f"{profile_id}.wav").read_bytes()
        expected = str(source.get("candidate_sha256") or "")
        if not data or sha256(data).hexdigest() != expected:
            raise VoiceProfileLeaseError("voice profile source failed integrity validation")
        return data

    def read_evidence(
        self, owner_id: str, authorization_id: str
    ) -> tuple[str, bytes]:
        return self.authorizations.read_evidence(owner_id, authorization_id)

    def validate_authorization(
        self, owner_id: str, authorization_id: str, purpose: str
    ) -> dict[str, Any]:
        return self.authorizations.validate(owner_id, authorization_id, purpose)
    def create_profile(
        self,
        *,
        owner_id: str,
        authorization_id: str,
        display_name: str,
        purpose: str,
        source: dict[str, Any],
        speaker: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        profile, _ = self.create_profile_with_outcome(
            owner_id=owner_id,
            authorization_id=authorization_id,
            display_name=display_name,
            purpose=purpose,
            source=source,
            speaker=speaker,
        )
        return profile

    def create_profile_with_outcome(
        self,
        *,
        owner_id: str,
        authorization_id: str,
        display_name: str,
        purpose: str,
        source: dict[str, Any],
        speaker: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], Literal["created", "reused"]]:
        owner_id = _required_text(owner_id, "owner_id")
        display_name = _required_text(display_name, "display_name")
        purpose = _required_text(purpose, "purpose")
        normalized_source = normalize_voice_source(source)
        normalized_speaker = (
            _normalize_speaker(speaker, normalized_source)
            if speaker is not None
            else None
        )
        if normalized_speaker is not None and normalized_speaker["segments"]:
            normalized_source["_target_segments"] = normalized_speaker["segments"]
        source_kind = VoiceSourceKind.from_source(normalized_source)
        relay_session_id = (
            str(normalized_source["session_id"])
            if source_kind is VoiceSourceKind.RELAY_UPLOAD
            else None
        )
        request_fingerprint = (
            _voice_profile_request_fingerprint(
                authorization_id,
                display_name,
                purpose,
                normalized_source,
                normalized_speaker or {"selection": "pending"},
            )
            if relay_session_id is not None
            else None
        )
        profile_id = uuid4().hex
        audit_identity = "voice_" + sha256(uuid4().bytes).hexdigest()
        now = self.clock().isoformat()
        with self._connect() as connection:
            authorization = self._authorization_row(
                connection, owner_id, authorization_id
            )
            authorization_snapshot = self.authorizations.snapshot(authorization)
            self.authorizations.require_snapshot_current(
                authorization_snapshot, purpose
            )
        self.authorizations.verify_snapshot(authorization_snapshot)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            authorization = self._authorization_row(
                connection, owner_id, authorization_id
            )
            self.authorizations.require_unchanged_current(
                authorization, authorization_snapshot, purpose
            )
            if relay_session_id is not None:
                existing = connection.execute(
                    """
                    SELECT * FROM voice_profiles
                    WHERE owner_id = ? AND relay_session_id = ?
                    """,
                    (owner_id, relay_session_id),
                ).fetchone()
                if existing is not None:
                    return (
                        self._reused_relay_profile(
                            connection, existing, request_fingerprint
                        ),
                        "reused",
                    )
            if source_kind is VoiceSourceKind.WORKER_LOCAL:
                try:
                    normalized_source = self.local_file_handoffs.consume(
                        connection,
                        owner_id=owner_id,
                        handoff_id=str(normalized_source["handoff_id"]),
                        profile_id=profile_id,
                        mixed_audio=bool(normalized_source.get("mixed_audio")),
                    )
                except VoiceProfileConflictError:
                    connection.commit()
                    raise
            evidence_url = str(authorization["evidence_url"] or "").strip()
            source_url = str(normalized_source.get("url") or "").strip()
            if (
                str(authorization["subject_kind"]) == "third_party"
                and evidence_url
                and source_url
                and _public_source_identity(evidence_url)
                == _public_source_identity(source_url)
            ):
                raise ValueError(
                    "a public media URL cannot also be the third-party authorization evidence"
                )
            connection.execute(
                """
                INSERT INTO voice_profiles (
                    profile_id, owner_id, authorization_id, profile_audit_identity,
                    display_name, voice_owner, purpose, source_json,
                    speaker_count, target_speaker_id, speaker_confirmed,
                    relay_session_id, request_fingerprint, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    profile_id,
                    owner_id,
                    authorization_id,
                    audit_identity,
                    display_name,
                    str(authorization["voice_owner"]),
                    purpose,
                    json.dumps(normalized_source, ensure_ascii=False, sort_keys=True),
                    normalized_speaker["count"] if normalized_speaker else None,
                    normalized_speaker["target_id"] if normalized_speaker else None,
                    int(normalized_speaker is not None),
                    relay_session_id,
                    request_fingerprint,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO voice_profile_jobs (
                    job_id, profile_id, owner_id, backend_revision, status,
                    attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?)
                """,
                (
                    uuid4().hex,
                    profile_id,
                    owner_id,
                    self.backend_revision,
                    now,
                    now,
                ),
            )
            self._event(
                connection,
                owner_id=owner_id,
                event="voice_profile_queued",
                authorization_id=authorization_id,
                profile_id=profile_id,
            )
        return self.get_profile(owner_id, profile_id), "created"

    def lookup_relay_profile_request(
        self,
        *,
        owner_id: str,
        authorization_id: str,
        display_name: str,
        purpose: str,
        source: dict[str, Any],
        speaker: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], Literal["reused"]] | None:
        owner_id = _required_text(owner_id, "owner_id")
        display_name = _required_text(display_name, "display_name")
        purpose = _required_text(purpose, "purpose")
        normalized_source = normalize_voice_source(source)
        if VoiceSourceKind.from_source(normalized_source) is not VoiceSourceKind.RELAY_UPLOAD:
            raise ValueError("source must be a relay upload")
        relay_session_id = str(normalized_source["session_id"])
        with self._connect() as connection:
            existing = connection.execute(
                """
                SELECT * FROM voice_profiles
                WHERE owner_id = ? AND relay_session_id = ?
                """,
                (owner_id, relay_session_id),
            ).fetchone()
            if existing is None:
                return None
            if existing["source_json"] is not None:
                existing_source = json.loads(str(existing["source_json"]))
                for key in ("filename", "sha256"):
                    if key not in normalized_source and existing_source.get(key):
                        normalized_source[key] = existing_source[key]
                normalized_speaker = (
                    _normalize_speaker(speaker, normalized_source)
                    if speaker is not None
                    else None
                )
                if normalized_speaker is not None and normalized_speaker["segments"]:
                    normalized_source["_target_segments"] = normalized_speaker[
                        "segments"
                    ]
                request_fingerprint = _voice_profile_request_fingerprint(
                    authorization_id,
                    display_name,
                    purpose,
                    normalized_source,
                    normalized_speaker or {"selection": "pending"},
                )
            else:
                request_fingerprint = str(existing["request_fingerprint"] or "")
            return (
                self._reused_relay_profile(
                    connection, existing, request_fingerprint
                ),
                "reused",
            )

    def _reused_relay_profile(
        self,
        connection: sqlite3.Connection,
        existing: sqlite3.Row,
        request_fingerprint: str,
    ) -> dict[str, Any]:
        if str(existing["request_fingerprint"] or "") != request_fingerprint:
            raise VoiceProfileConflictError(
                "voice_source_conflict",
                "relay upload is already used by a different Voice Profile request",
            )
        existing_status = str(existing["status"])
        if existing_status in {"deleting", "deleted"}:
            raise VoiceProfileConflictError(
                "voice_profile_gone",
                "the Voice Profile for this relay upload was deleted",
            )
        if existing_status == "failed":
            raise VoiceProfileConflictError(
                "voice_profile_failed",
                "the Voice Profile for this relay upload has failed",
            )
        if existing_status not in {
            "queued",
            "processing",
            "selection_required",
            "ready",
        }:
            raise VoiceProfileConflictError(
                "voice_source_unavailable",
                "the Voice Profile for this relay upload is not active",
            )
        return self._profile_payload(connection, existing)

    def create_local_file_handoff(
        self, **values: Any
    ) -> dict[str, Any]:
        return self.local_file_handoffs.create(**values)

    def get_local_file_handoff(
        self, worker_id: str, handoff_id: str
    ) -> dict[str, Any]:
        return self.local_file_handoffs.get(worker_id, handoff_id)

    def cancel_local_file_handoff(
        self, worker_id: str, handoff_id: str
    ) -> dict[str, Any]:
        return self.local_file_handoffs.cancel(worker_id, handoff_id)
    def get_profile(self, owner_id: str, profile_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            return self._profile_payload(
                connection, self._profile_row(connection, owner_id, profile_id)
            )

    def list_profiles(self, owner_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            self._requeue_expired(connection)
            rows = connection.execute(
                """
                SELECT * FROM voice_profiles
                WHERE owner_id = ? ORDER BY created_at DESC, profile_id DESC
                """,
                (owner_id,),
            ).fetchall()
            return [self._profile_payload(connection, row) for row in rows]

    def profile_for_relay(self, owner_id: str, session_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM voice_profiles
                WHERE owner_id = ? AND relay_session_id = ?
                """,
                (owner_id, session_id),
            ).fetchone()
            if row is not None:
                return self._profile_payload(connection, row)
        return None

    def relay_processing_status(self, session_id: str) -> str | None:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT status, source_json FROM voice_profiles WHERE source_json IS NOT NULL"
            ).fetchall()
            for row in rows:
                source = json.loads(str(row["source_json"]))
                if source.get("session_id") != session_id:
                    continue
                status = str(row["status"])
                if status == "ready":
                    return "completed"
                if status in {"deleted", "deleting"}:
                    return "deleted"
                if status == "failed":
                    return "failed"
                return status
        return None

    def profile_status_for_relay(
        self, owner_id: str, profile_id: str
    ) -> str | None:
        """Resolve relay lifecycle from durable identity, including deleted tombstones."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT status FROM voice_profiles
                WHERE profile_id = ? AND owner_id = ?
                """,
                (profile_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        status = str(row["status"])
        if status == "ready":
            return "completed"
        if status in {"deleted", "deleting"}:
            return "deleted"
        if status == "failed":
            return "failed"
        return status

    def expire_relay_session(self, session_id: str) -> None:
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT profile_id, owner_id FROM voice_profiles
                WHERE status IN ('queued', 'processing', 'selection_required')
                  AND relay_session_id = ?
                """,
                (session_id,),
            ).fetchall()
            for row in rows:
                connection.execute(
                    """
                    UPDATE voice_profiles SET status = 'failed', updated_at = ?
                    WHERE profile_id = ?
                    """,
                    (now, row["profile_id"]),
                )
                connection.execute(
                    """
                    UPDATE voice_profile_jobs
                    SET status = 'failed', error_code = 'relay_expired',
                        error_message = 'voice reference upload expired',
                        worker_id = NULL, lease_id = NULL, leased_at = NULL,
                        lease_expires_at = NULL, updated_at = ?
                    WHERE profile_id = ?
                    """,
                    (now, row["profile_id"]),
                )
                self._event(
                    connection,
                    owner_id=str(row["owner_id"]),
                    event="voice_profile_failed",
                    profile_id=str(row["profile_id"]),
                    detail={"error_code": "relay_expired"},
                )

    def claim_profile(
        self, worker_id: str, worker: dict[str, Any]
    ) -> dict[str, Any] | None:
        return self.leases.claim_profile(worker_id, worker)

    def active_worker_leases(
        self, worker_id: str, worker: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        revisions = worker.get("model_revisions") if isinstance(worker, dict) else None
        backend_revision = (
            str(revisions.get(VOICE_PROFILE_CAPABILITY) or "") or None
            if isinstance(revisions, dict)
            else None
        )
        return self.leases.active_worker_leases(worker_id, backend_revision)

    def require_current_lease(self, worker_id: str, lease_id: str) -> None:
        self.leases.require_current_lease(worker_id, lease_id)

    def validate_relay_lease(
        self, worker_id: str, lease_id: str, session_id: str
    ) -> None:
        self.leases.validate_relay_lease(worker_id, lease_id, session_id)

    def heartbeat(self, worker_id: str, lease_ids: list[str]) -> list[dict[str, str]]:
        return self.leases.heartbeat(worker_id, lease_ids)

    def complete_speaker_discovery(
        self,
        worker_id: str,
        lease_id: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connect() as connection:
            lease = self._current_lease(connection, worker_id, lease_id)
            if lease["speaker_count"] is not None:
                raise VoiceProfileLeaseError(
                    "voice profile lease is not a speaker discovery lease"
                )
            authorization = self._authorization_row(
                connection, str(lease["owner_id"]), str(lease["authorization_id"])
            )
            authorization_snapshot = self.authorizations.snapshot(authorization)
            self.authorizations.require_snapshot_current(
                authorization_snapshot, str(lease["purpose"])
            )
            profile_id = str(lease["profile_id"])
            owner_id = str(lease["owner_id"])
            source = json.loads(str(lease["source_json"]))
        self.authorizations.verify_snapshot(authorization_snapshot)
        candidates = _normalize_speaker_candidates(
            result,
            expected_source_sha256=(
                str(source.get("sha256") or source.get("candidate_sha256") or "")
                or None
            ),
            expected_backend_revision=str(lease["backend_revision"]),
        )
        staging = self.staging_dir / f"{profile_id}-{lease_id}-speakers"
        final_dir = self.speaker_candidates_dir / profile_id
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=False)
        metadata: list[dict[str, Any]] = []
        try:
            for candidate in candidates["candidates"]:
                filename = f"{candidate['candidate_id']}.wav"
                write_atomic(staging / filename, candidate["data"])
                metadata.append(
                    {
                        "candidate_id": candidate["candidate_id"],
                        "ordinal": candidate["ordinal"],
                        "segments": candidate["segments"],
                        "filename": filename,
                        "sha256": candidate["sha256"],
                        "size_bytes": len(candidate["data"]),
                    }
                )
            if final_dir.exists():
                raise RuntimeError("speaker candidates already exist")
            os.replace(staging, final_dir)
            now = self.clock().isoformat()
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                current = self._current_lease(connection, worker_id, lease_id)
                if current["speaker_count"] is not None:
                    raise VoiceProfileLeaseError(
                        "voice profile speaker selection is already complete"
                    )
                current_authorization = self._authorization_row(
                    connection,
                    str(current["owner_id"]),
                    str(current["authorization_id"]),
                )
                self.authorizations.require_unchanged_current(
                    current_authorization,
                    authorization_snapshot,
                    str(current["purpose"]),
                )
                current_source = json.loads(str(current["source_json"]))
                current_source["_speaker_candidates"] = metadata
                connection.execute(
                    """
                    UPDATE voice_profiles
                    SET status = 'selection_required', source_json = ?,
                        source_sha256 = ?, updated_at = ?
                    WHERE profile_id = ?
                    """,
                    (
                        json.dumps(current_source, ensure_ascii=False, sort_keys=True),
                        candidates["source_sha256"],
                        now,
                        profile_id,
                    ),
                )
                connection.execute(
                    """
                    UPDATE voice_profile_jobs
                    SET status = 'selection_required', worker_id = NULL,
                        lease_id = NULL, leased_at = NULL, lease_expires_at = NULL,
                        error_code = NULL, error_message = NULL, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (now, current["job_id"]),
                )
                self._event(
                    connection,
                    owner_id=owner_id,
                    event="voice_profile_speaker_selection_required",
                    profile_id=profile_id,
                    detail={"candidate_count": len(metadata)},
                )
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT status FROM voice_profiles WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()
            if row is None or str(row["status"]) != "selection_required":
                shutil.rmtree(final_dir, ignore_errors=True)
            raise
        return self.get_profile(owner_id, profile_id)

    def select_speaker(
        self, owner_id: str, profile_id: str, candidate_id: str
    ) -> dict[str, Any]:
        candidate_id = _required_text(candidate_id, "candidate_id")
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._profile_row(connection, owner_id, profile_id)
            if str(row["status"]) != "selection_required":
                raise VoiceProfileConflictError(
                    "speaker_selection_unavailable",
                    "voice profile is not waiting for speaker selection",
                )
            authorization = self._authorization_row(
                connection, owner_id, str(row["authorization_id"])
            )
            self.authorizations.require_snapshot_current(
                self.authorizations.snapshot(authorization), str(row["purpose"])
            )
            source = json.loads(str(row["source_json"]))
            candidates = source.get("_speaker_candidates")
            if not isinstance(candidates, list):
                raise VoiceProfileConflictError(
                    "speaker_selection_unavailable",
                    "speaker candidates are unavailable",
                )
            selected = next(
                (
                    candidate
                    for candidate in candidates
                    if isinstance(candidate, dict)
                    and str(candidate.get("candidate_id") or "") == candidate_id
                ),
                None,
            )
            if selected is None:
                raise VoiceProfileConflictError(
                    "speaker_selection_invalid",
                    "selected speaker candidate does not exist",
                )
            source.pop("_speaker_candidates", None)
            source["_target_segments"] = selected["segments"]
            connection.execute(
                """
                UPDATE voice_profiles
                SET status = 'queued', source_json = ?, speaker_count = ?,
                    target_speaker_id = ?, speaker_confirmed = 1, updated_at = ?
                WHERE profile_id = ?
                """,
                (
                    json.dumps(source, ensure_ascii=False, sort_keys=True),
                    len(candidates),
                    candidate_id,
                    now,
                    profile_id,
                ),
            )
            connection.execute(
                """
                UPDATE voice_profile_jobs
                SET status = 'queued', attempts = 0, error_code = NULL,
                    error_message = NULL, updated_at = ?
                WHERE profile_id = ? AND status = 'selection_required'
                """,
                (now, profile_id),
            )
            self._event(
                connection,
                owner_id=owner_id,
                event="voice_profile_speaker_confirmed",
                profile_id=profile_id,
                detail={"candidate_id": candidate_id},
            )
        shutil.rmtree(self.speaker_candidates_dir / profile_id, ignore_errors=True)
        return self.get_profile(owner_id, profile_id)

    def speaker_candidate_audio(
        self, owner_id: str, profile_id: str, candidate_id: str
    ) -> bytes:
        with self._connect() as connection:
            row = self._profile_row(connection, owner_id, profile_id)
            if str(row["status"]) != "selection_required":
                raise FileNotFoundError("speaker candidate not found")
            source = json.loads(str(row["source_json"]))
        candidates = source.get("_speaker_candidates")
        candidate = next(
            (
                item
                for item in candidates
                if isinstance(item, dict)
                and str(item.get("candidate_id") or "") == candidate_id
            ),
            None,
        ) if isinstance(candidates, list) else None
        if candidate is None:
            raise FileNotFoundError("speaker candidate not found")
        path = self.speaker_candidates_dir / profile_id / str(candidate["filename"])
        data = path.read_bytes()
        if (
            len(data) != int(candidate["size_bytes"])
            or sha256(data).hexdigest() != str(candidate["sha256"])
        ):
            raise VoiceProfileConflictError(
                "speaker_candidate_integrity_failed",
                "speaker candidate audio failed integrity validation",
            )
        return data

    def complete_profile(
        self,
        worker_id: str,
        lease_id: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connect() as connection:
            lease = self._current_lease(connection, worker_id, lease_id)
            if lease["speaker_count"] is None:
                discover = True
            else:
                discover = False
        if discover:
            return self.complete_speaker_discovery(worker_id, lease_id, result)
        with self._connect() as connection:
            lease = self._current_lease(connection, worker_id, lease_id)
            authorization = self._authorization_row(
                connection, str(lease["owner_id"]), str(lease["authorization_id"])
            )
            authorization_snapshot = self.authorizations.snapshot(authorization)
            self.authorizations.require_snapshot_current(
                authorization_snapshot, str(lease["purpose"])
            )
            profile_id = str(lease["profile_id"])
            owner_id = str(lease["owner_id"])
            speaker_count = int(lease["speaker_count"])
            target_speaker_id = str(lease["target_speaker_id"])
            source = json.loads(str(lease["source_json"]))
        self.authorizations.verify_snapshot(authorization_snapshot)
        normalized = _normalize_worker_result(
            result,
            target_speaker_id=target_speaker_id,
            isolation_required=speaker_count > 1 or bool(source.get("mixed_audio")),
            expected_source_sha256=(
                str(
                    source.get("sha256")
                    or source.get("candidate_sha256")
                    or lease["source_sha256"]
                    or ""
                )
                or None
            ),
            expected_backend_revision=str(lease["backend_revision"]),
        )
        staging = self.staging_dir / f"{profile_id}-{lease_id}"
        final_dir = self.profiles_dir / profile_id
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=False)
        asset_rows: list[tuple[str, str, str, int]] = []
        segment_rows: list[tuple[Any, ...]] = []
        try:
            reference_path = staging / "reference.wav"
            write_atomic(reference_path, normalized["reference_audio"])
            asset_rows.append(
                (
                    "reference_audio",
                    "reference.wav",
                    normalized["reference_sha256"],
                    len(normalized["reference_audio"]),
                )
            )
            for index, segment in enumerate(normalized["segments"]):
                relative = f"segments/{index:03d}-{segment['segment_id']}.wav"
                write_atomic(staging / relative, segment["data"])
                asset_rows.append(
                    ("extracted_segment", relative, segment["sha256"], len(segment["data"]))
                )
                segment_rows.append(
                    (
                        segment["segment_id"],
                        segment["speaker_id"],
                        segment["start_ms"],
                        segment["end_ms"],
                        segment["quality_score"],
                        int(segment["recommended"]),
                        relative,
                        segment["sha256"],
                    )
                )
            feature_path = staging / "voice.feature"
            write_atomic(feature_path, normalized["feature"])
            asset_rows.append(
                ("voice_feature", "voice.feature", normalized["feature_sha256"], len(normalized["feature"]))
            )
            for cache in normalized["cache"]:
                relative = f"cache/{cache['name']}"
                write_atomic(staging / relative, cache["data"])
                asset_rows.append(
                    ("profile_cache", relative, cache["sha256"], len(cache["data"]))
                )
            if final_dir.exists():
                raise RuntimeError("voice profile asset directory already exists")
            os.replace(staging, final_dir)
            now = self.clock().isoformat()
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                current = self._current_lease(connection, worker_id, lease_id)
                current_authorization = self._authorization_row(
                    connection,
                    str(current["owner_id"]),
                    str(current["authorization_id"]),
                )
                self.authorizations.require_unchanged_current(
                    current_authorization,
                    authorization_snapshot,
                    str(current["purpose"]),
                )
                for kind, relative, digest, size in asset_rows:
                    connection.execute(
                        """
                        INSERT INTO voice_profile_assets (
                            asset_id, profile_id, kind, relative_path, sha256,
                            size_bytes, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (uuid4().hex, profile_id, kind, relative, digest, size, now),
                    )
                for segment in segment_rows:
                    connection.execute(
                        """
                        INSERT INTO voice_profile_segments (
                            segment_id, profile_id, speaker_id, start_ms, end_ms,
                            quality_score, recommended, relative_path, sha256, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (*segment[:1], profile_id, *segment[1:], now),
                    )
                connection.execute(
                    """
                    UPDATE voice_profiles
                    SET status = 'ready', backend = ?, backend_revision = ?,
                        source_sha256 = ?, reference_text = ?, completed_at = ?,
                        updated_at = ?
                    WHERE profile_id = ?
                    """,
                    (
                        normalized["backend"],
                        normalized["backend_revision"],
                        normalized["source_sha256"],
                        normalized["reference_text"],
                        now,
                        now,
                        profile_id,
                    ),
                )
                connection.execute(
                    """
                    UPDATE voice_profile_jobs
                    SET status = 'completed', lease_id = NULL, lease_expires_at = NULL,
                        updated_at = ? WHERE job_id = ?
                    """,
                    (now, current["job_id"]),
                )
                self._event(
                    connection,
                    owner_id=owner_id,
                    event="voice_profile_ready",
                    profile_id=profile_id,
                    detail={
                        "backend": normalized["backend"],
                        "backend_revision": normalized["backend_revision"],
                    },
                )
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            # If SQLite did not accept the completion, the directory is an orphan.
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT status FROM voice_profiles WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()
            if row is None or str(row["status"]) != "ready":
                shutil.rmtree(final_dir, ignore_errors=True)
            raise
        if VoiceSourceKind.from_source(source) is VoiceSourceKind.AI_VOICE_DESIGN:
            (self.pending_sources_dir / f"{profile_id}.wav").unlink(missing_ok=True)
        return self.get_profile(owner_id, profile_id)

    def fail_profile(
        self,
        worker_id: str,
        lease_id: str,
        *,
        error_code: str,
        message: str,
        retryable: bool,
    ) -> dict[str, Any]:
        return self.leases.fail_profile(
            worker_id,
            lease_id,
            error_code=error_code,
            message=message,
            retryable=retryable,
        )
    def authorize_usage(
        self,
        owner_id: str,
        profile_id: str,
        purpose: str,
        *,
        record_authorized: Callable[[sqlite3.Connection, dict[str, Any]], None]
        | None = None,
    ) -> dict[str, Any]:
        purpose = _required_text(purpose, "purpose")
        integrity_error: str | None = None
        usage: dict[str, Any] | None = None
        with self._connect() as connection:
            connection.execute("BEGIN")
            profile = self._profile_row(connection, owner_id, profile_id)
            if str(profile["status"]) != "ready":
                raise VoiceProfileConflictError(
                    "voice_profile_unavailable", "voice profile is not ready for generation"
                )
            profile_snapshot = tuple(profile)
            asset_snapshot = self.asset_integrity.snapshot(connection, profile_id)
            authorization = self._authorization_row(
                connection, owner_id, str(profile["authorization_id"])
            )
            authorization_snapshot = self.authorizations.snapshot(authorization)
            self.authorizations.require_snapshot_current(
                authorization_snapshot, purpose
            )
        integrity_error = self.asset_integrity.check(profile_id, asset_snapshot)
        self.authorizations.verify_snapshot(authorization_snapshot)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            profile = self._profile_row(connection, owner_id, profile_id)
            current_asset_snapshot = self.asset_integrity.snapshot(
                connection, profile_id
            )
            if (
                tuple(profile) != profile_snapshot
                or current_asset_snapshot != asset_snapshot
            ):
                raise VoiceProfileConflictError(
                    "voice_profile_changed",
                    "Voice Profile changed during integrity validation; retry the request",
                )
            authorization = self._authorization_row(
                connection, owner_id, str(profile["authorization_id"])
            )
            self.authorizations.require_unchanged_current(
                authorization, authorization_snapshot, purpose
            )
            now = self.clock().isoformat()
            if integrity_error is not None:
                connection.execute(
                    """
                    UPDATE voice_profiles SET status = 'failed', updated_at = ?
                    WHERE profile_id = ? AND status = 'ready'
                    """,
                    (now, profile_id),
                )
                connection.execute(
                    """
                    UPDATE voice_profile_jobs
                    SET status = 'failed', error_code = 'asset_integrity_failed',
                        error_message = 'Voice Profile assets are missing or corrupt',
                        updated_at = ? WHERE profile_id = ?
                    """,
                    (now, profile_id),
                )
                self._event(
                    connection,
                    owner_id=owner_id,
                    event="voice_profile_asset_integrity_failed",
                    profile_id=profile_id,
                    detail={"reason": integrity_error},
                )
            else:
                usage_id = uuid4().hex
                connection.execute(
                    """
                    INSERT INTO voice_profile_usage_audits (
                        usage_id, owner_id, profile_audit_identity,
                        profile_display_name, voice_owner, purpose, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        usage_id,
                        owner_id,
                        profile["profile_audit_identity"],
                        profile["display_name"],
                        profile["voice_owner"],
                        purpose,
                        now,
                    ),
                )
                self._event(
                    connection,
                    owner_id=owner_id,
                    event="voice_profile_usage_authorized",
                    authorization_id=str(profile["authorization_id"]),
                    profile_id=profile_id,
                    detail={"usage_id": usage_id, "purpose": purpose},
                )
                usage = {
                    "usage_id": usage_id,
                    "profile_audit_identity": str(profile["profile_audit_identity"]),
                    "profile_display_name": str(profile["display_name"]),
                    "voice_owner": str(profile["voice_owner"]),
                    "purpose": purpose,
                    "created_at": now,
                }
                if record_authorized is not None:
                    record_authorized(connection, usage)
        if integrity_error is not None:
            raise VoiceProfileConflictError(
                "voice_profile_assets_invalid",
                "Voice Profile assets are missing or failed integrity validation",
            )
        if usage is None:
            raise RuntimeError("Voice Profile usage authorization was not recorded")
        return usage

    def list_usage_audits(self, owner_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT usage_id, profile_audit_identity, profile_display_name,
                       voice_owner, purpose, created_at
                FROM voice_profile_usage_audits
                WHERE owner_id = ? ORDER BY created_at DESC, usage_id DESC
                """,
                (owner_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_profile(
        self,
        owner_id: str,
        profile_id: str,
        *,
        cancel_processing: bool = False,
    ) -> dict[str, Any]:
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._profile_row(connection, owner_id, profile_id)
            if str(row["status"]) == "deleted":
                return self._profile_payload(connection, row)
            if str(row["status"]) == "processing" and not cancel_processing:
                raise VoiceProfileConflictError(
                    "voice_profile_busy", "voice profile extraction is currently leased"
                )
            connection.execute(
                """
                UPDATE voice_profiles
                SET status = 'deleting', source_json = NULL, speaker_count = NULL,
                    target_speaker_id = NULL, speaker_confirmed = 0, updated_at = ?
                WHERE profile_id = ?
                """,
                (now, profile_id),
            )
            connection.execute(
                """
                UPDATE voice_profile_jobs SET status = 'cancelled', worker_id = NULL,
                    lease_id = NULL, lease_expires_at = NULL, updated_at = ?
                WHERE profile_id = ? AND status != 'completed'
                """,
                (now, profile_id),
            )
            self._event(
                connection,
                owner_id=owner_id,
                event="voice_profile_delete_requested",
                profile_id=profile_id,
            )
        self._finish_delete(profile_id)
        return self.get_profile(owner_id, profile_id)

    def _finish_delete(self, profile_id: str) -> None:
        profile_dir = self.profiles_dir / profile_id
        if profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=False)
        (self.pending_sources_dir / f"{profile_id}.wav").unlink(missing_ok=True)
        shutil.rmtree(self.speaker_candidates_dir / profile_id, ignore_errors=True)
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT owner_id, status FROM voice_profiles WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()
            if row is None or str(row["status"]) == "deleted":
                return
            if str(row["status"]) != "deleting":
                raise VoiceProfileConflictError(
                    "voice_profile_busy", "voice profile is not pending deletion"
                )
            connection.execute(
                "DELETE FROM voice_profile_segments WHERE profile_id = ?", (profile_id,)
            )
            connection.execute(
                "DELETE FROM voice_profile_assets WHERE profile_id = ?", (profile_id,)
            )
            connection.execute(
                """
                UPDATE voice_profiles SET status = 'deleted', backend = NULL,
                    backend_revision = NULL, source_sha256 = NULL,
                    reference_text = NULL, deleted_at = ?, updated_at = ?
                WHERE profile_id = ?
                """,
                (now, now, profile_id),
            )
            self._event(
                connection,
                owner_id=str(row["owner_id"]),
                event="voice_profile_deleted",
                profile_id=profile_id,
            )

    def _reconcile_storage(self) -> None:
        for path in self.staging_dir.iterdir():
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        with self._connect() as connection:
            deleting = connection.execute(
                "SELECT profile_id FROM voice_profiles WHERE status = 'deleting'"
            ).fetchall()
        for row in deleting:
            self._finish_delete(str(row["profile_id"]))
        with self._connect() as connection:
            waiting_for_selection = {
                str(row["profile_id"])
                for row in connection.execute(
                    "SELECT profile_id FROM voice_profiles WHERE status = 'selection_required'"
                ).fetchall()
            }
        for path in self.speaker_candidates_dir.iterdir():
            if path.name not in waiting_for_selection:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
        with self._connect() as connection:
            ready = {
                str(row["profile_id"])
                for row in connection.execute(
                    "SELECT profile_id FROM voice_profiles WHERE status = 'ready'"
                ).fetchall()
            }
            known_evidence = {
                Path(str(row["evidence_path"])).resolve()
                for row in connection.execute(
                    "SELECT evidence_path FROM voice_authorizations WHERE evidence_path IS NOT NULL"
                ).fetchall()
            }
            ready_rows = connection.execute(
                "SELECT profile_id, owner_id FROM voice_profiles WHERE status = 'ready'"
            ).fetchall()
            invalid_profiles: list[tuple[sqlite3.Row, str]] = []
            for row in ready_rows:
                profile_id = str(row["profile_id"])
                integrity_error = self.asset_integrity.error(connection, profile_id)
                if integrity_error is None:
                    continue
                invalid_profiles.append((row, integrity_error))
                shutil.rmtree(self.profiles_dir / profile_id, ignore_errors=True)
            if invalid_profiles:
                connection.execute("BEGIN IMMEDIATE")
            for row, integrity_error in invalid_profiles:
                profile_id = str(row["profile_id"])
                now = self.clock().isoformat()
                connection.execute(
                    "DELETE FROM voice_profile_segments WHERE profile_id = ?",
                    (profile_id,),
                )
                connection.execute(
                    "DELETE FROM voice_profile_assets WHERE profile_id = ?",
                    (profile_id,),
                )
                connection.execute(
                    """
                    UPDATE voice_profiles SET status = 'failed', backend = NULL,
                        backend_revision = NULL, updated_at = ? WHERE profile_id = ?
                    """,
                    (now, profile_id),
                )
                connection.execute(
                    """
                    UPDATE voice_profile_jobs SET status = 'failed',
                        error_code = 'asset_integrity_failed',
                        error_message = 'Voice Profile assets are missing or corrupt',
                        updated_at = ? WHERE profile_id = ?
                    """,
                    (now, profile_id),
                )
                self._event(
                    connection,
                    owner_id=str(row["owner_id"]),
                    event="voice_profile_asset_integrity_failed",
                    profile_id=profile_id,
                    detail={"reason": integrity_error},
                )
        for path in self.profiles_dir.iterdir():
            if path.name not in ready:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
        for path in self.evidence_dir.iterdir():
            if path.resolve() not in known_evidence:
                path.unlink(missing_ok=True)

    def _profile_payload(
        self, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        profile_id = str(row["profile_id"])
        authorization = self._authorization_payload(
            self._authorization_row(
                connection, str(row["owner_id"]), str(row["authorization_id"])
            )
        )
        assets = connection.execute(
            """
            SELECT asset_id, kind, sha256, size_bytes, created_at
            FROM voice_profile_assets WHERE profile_id = ? ORDER BY created_at, asset_id
            """,
            (profile_id,),
        ).fetchall()
        segments = connection.execute(
            """
            SELECT segment_id, speaker_id, start_ms, end_ms, quality_score,
                   recommended, sha256, created_at
            FROM voice_profile_segments WHERE profile_id = ?
            ORDER BY start_ms, segment_id
            """,
            (profile_id,),
        ).fetchall()
        job = connection.execute(
            """
            SELECT job_id, backend_revision, status, attempts, error_code, error_message,
                   created_at, updated_at
            FROM voice_profile_jobs WHERE profile_id = ?
            """,
            (profile_id,),
        ).fetchone()
        raw_source = (
            json.loads(str(row["source_json"]))
            if row["source_json"] is not None
            else None
        )
        source = public_voice_source(raw_source)
        speaker_candidates = (
            [
                {
                    "candidate_id": str(candidate["candidate_id"]),
                    "ordinal": int(candidate["ordinal"]),
                }
                for candidate in raw_source.get("_speaker_candidates", [])
                if isinstance(candidate, dict)
            ]
            if isinstance(raw_source, dict)
            else []
        )
        return {
            "profile_id": profile_id,
            "profile_audit_identity": str(row["profile_audit_identity"]),
            "display_name": str(row["display_name"]),
            "voice_owner": str(row["voice_owner"]),
            "purpose": str(row["purpose"]),
            "status": str(row["status"]),
            "authorization": authorization,
            "source": source,
            "speaker": (
                {
                    "count": int(row["speaker_count"]),
                    "target_id": str(row["target_speaker_id"]),
                    "confirmed": bool(row["speaker_confirmed"]),
                    **(
                        {"segments": raw_source["_target_segments"]}
                        if isinstance(raw_source, dict)
                        and raw_source.get("_target_segments")
                        else {}
                    ),
                }
                if row["speaker_count"] is not None
                else None
            ),
            "speaker_candidates": speaker_candidates,
            "backend": row["backend"],
            "backend_revision": row["backend_revision"],
            "source_sha256": row["source_sha256"],
            "reference_text": row["reference_text"],
            "assets": [dict(asset) for asset in assets],
            "segments": [
                {**dict(segment), "recommended": bool(segment["recommended"])}
                for segment in segments
            ],
            "job": dict(job) if job is not None else None,
            "created_at": str(row["created_at"]),
            "completed_at": row["completed_at"],
            "deleted_at": row["deleted_at"],
            "updated_at": str(row["updated_at"]),
        }

    def _authorization_payload(self, row: sqlite3.Row) -> dict[str, Any]:
        return self.authorizations.payload(row)

    def _current_lease(
        self, connection: sqlite3.Connection, worker_id: str, lease_id: str
    ) -> sqlite3.Row:
        return self.leases.current_lease(connection, worker_id, lease_id)
    def _requeue_expired(self, connection: sqlite3.Connection) -> None:
        self.leases.requeue_expired(connection)

    @staticmethod
    def _profile_row(
        connection: sqlite3.Connection, owner_id: str, profile_id: str
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM voice_profiles WHERE profile_id = ? AND owner_id = ?",
            (profile_id, owner_id),
        ).fetchone()
        if row is None:
            raise FileNotFoundError("voice profile not found")
        return row

    def _authorization_row(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        authorization_id: str,
    ) -> sqlite3.Row:
        return self.authorizations.row(connection, owner_id, authorization_id)

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS voice_authorizations (
                    authorization_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    voice_owner TEXT NOT NULL,
                    subject_kind TEXT NOT NULL,
                    rights_basis TEXT NOT NULL,
                    purposes_json TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    evidence_kind TEXT,
                    evidence_url TEXT,
                    evidence_filename TEXT,
                    evidence_path TEXT,
                    evidence_sha256 TEXT,
                    evidence_size INTEGER,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_profiles (
                    profile_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    authorization_id TEXT NOT NULL REFERENCES voice_authorizations(authorization_id),
                    profile_audit_identity TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    voice_owner TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    source_json TEXT,
                    speaker_count INTEGER,
                    target_speaker_id TEXT,
                    speaker_confirmed INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    backend TEXT,
                    backend_revision TEXT,
                    source_sha256 TEXT,
                    reference_text TEXT,
                    relay_session_id TEXT,
                    request_fingerprint TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    deleted_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_profile_jobs (
                    job_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL UNIQUE REFERENCES voice_profiles(profile_id),
                    owner_id TEXT NOT NULL,
                    backend_revision TEXT NOT NULL DEFAULT 'fake-voice-profile-v1',
                    status TEXT NOT NULL,
                    worker_id TEXT,
                    lease_id TEXT UNIQUE,
                    leased_at TEXT,
                    lease_expires_at TEXT,
                    attempts INTEGER NOT NULL,
                    error_code TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_profile_assets (
                    asset_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES voice_profiles(profile_id),
                    kind TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_profile_segments (
                    segment_id TEXT NOT NULL,
                    profile_id TEXT NOT NULL REFERENCES voice_profiles(profile_id),
                    speaker_id TEXT NOT NULL,
                    start_ms INTEGER NOT NULL,
                    end_ms INTEGER NOT NULL,
                    quality_score REAL NOT NULL,
                    recommended INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(profile_id, segment_id)
                );
                CREATE TABLE IF NOT EXISTS voice_profile_usage_audits (
                    usage_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    profile_audit_identity TEXT NOT NULL,
                    profile_display_name TEXT NOT NULL,
                    voice_owner TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_profile_audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    authorization_id TEXT,
                    profile_id TEXT,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS voice_local_file_handoffs (
                    handoff_id TEXT PRIMARY KEY,
                    worker_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    profile_id TEXT,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    consumed_at TEXT,
                    cancelled_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS voice_profile_audit_no_update
                BEFORE UPDATE ON voice_profile_audit_events
                BEGIN SELECT RAISE(ABORT, 'voice profile audit is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS voice_profile_audit_no_delete
                BEFORE DELETE ON voice_profile_audit_events
                BEGIN SELECT RAISE(ABORT, 'voice profile audit is append-only'); END;
                CREATE INDEX IF NOT EXISTS voice_profile_jobs_queue
                ON voice_profile_jobs(status, created_at);
                CREATE INDEX IF NOT EXISTS voice_profiles_owner
                ON voice_profiles(owner_id, created_at);
                """
            )
            profile_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(voice_profiles)"
                ).fetchall()
            }
            if "source_sha256" not in profile_columns:
                connection.execute(
                    "ALTER TABLE voice_profiles ADD COLUMN source_sha256 TEXT"
                )
            if "reference_text" not in profile_columns:
                connection.execute(
                    "ALTER TABLE voice_profiles ADD COLUMN reference_text TEXT"
                )
            if "relay_session_id" not in profile_columns:
                connection.execute(
                    "ALTER TABLE voice_profiles ADD COLUMN relay_session_id TEXT"
                )
            if "request_fingerprint" not in profile_columns:
                connection.execute(
                    "ALTER TABLE voice_profiles ADD COLUMN request_fingerprint TEXT"
                )
            job_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(voice_profile_jobs)"
                ).fetchall()
            }
            if "backend_revision" not in job_columns:
                connection.execute(
                    "ALTER TABLE voice_profile_jobs ADD COLUMN backend_revision TEXT"
                )
                connection.execute(
                    """
                    UPDATE voice_profile_jobs
                    SET backend_revision = COALESCE(
                        (SELECT backend_revision FROM voice_profiles
                         WHERE voice_profiles.profile_id = voice_profile_jobs.profile_id),
                        ?
                    )
                    """,
                    (self.backend_revision,),
                )
            relay_rows = connection.execute(
                """
                SELECT profile_id, authorization_id, display_name, purpose,
                       source_json, speaker_count, target_speaker_id
                FROM voice_profiles
                WHERE source_json IS NOT NULL AND relay_session_id IS NULL
                """
            ).fetchall()
            for row in relay_rows:
                source = json.loads(str(row["source_json"]))
                if VoiceSourceKind.from_source(source) is not VoiceSourceKind.RELAY_UPLOAD:
                    continue
                speaker = {
                    "count": int(row["speaker_count"]),
                    "target_id": str(row["target_speaker_id"]),
                    "confirmed": True,
                }
                connection.execute(
                    """
                    UPDATE voice_profiles
                    SET relay_session_id = ?, request_fingerprint = ?
                    WHERE profile_id = ?
                    """,
                    (
                        str(source["session_id"]),
                        _voice_profile_request_fingerprint(
                            str(row["authorization_id"]),
                            str(row["display_name"]),
                            str(row["purpose"]),
                            source,
                            speaker,
                        ),
                        row["profile_id"],
                    ),
                )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS voice_profiles_owner_relay
                ON voice_profiles(owner_id, relay_session_id)
                WHERE relay_session_id IS NOT NULL
                """
            )

    def _event(
        self,
        connection: sqlite3.Connection,
        *,
        owner_id: str,
        event: str,
        authorization_id: str | None = None,
        profile_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO voice_profile_audit_events (
                owner_id, event, authorization_id, profile_id, detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                owner_id,
                event,
                authorization_id,
                profile_id,
                json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
                self.clock().isoformat(),
            ),
        )

def _required_text(value: Any, name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    if len(normalized) > 2048:
        raise ValueError(f"{name} is too long")
    return normalized


def _voice_profile_request_fingerprint(
    authorization_id: str,
    display_name: str,
    purpose: str,
    source: dict[str, Any],
    speaker: dict[str, Any],
) -> str:
    payload = json.dumps(
        {
            "authorization_id": authorization_id,
            "display_name": display_name,
            "purpose": purpose,
            "source": source,
            "speaker": speaker,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(payload.encode("utf-8")).hexdigest()


def _public_source_identity(
    value: str,
) -> tuple[str, str, str, str, bool]:
    validated = parse_strict_http_url(value, "public URL")
    parsed = validated.parsed
    scheme = parsed.scheme.lower()
    host = validated.identity_host
    port = validated.port
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        host = f"{host}:{port}"

    path = _remove_url_dot_segments(
        _normalize_uri_component(parsed.path or "/")
    )
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    query_parts = []
    for raw_parameter in parsed.query.split("&") if parsed.query else []:
        parameter = _normalize_uri_component(raw_parameter)
        key = parameter.partition("=")[0]
        if key.isascii() and key.lower().startswith("utm_"):
            continue
        query_parts.append(parameter)
    query = "&".join(query_parts)
    empty_query = not parsed.query and validated.has_query_delimiter
    return scheme, host, path, query, empty_query


def _normalize_uri_component(value: str) -> str:
    raw = unicodedata.normalize("NFC", value)
    normalized: list[str] = []
    index = 0
    while index < len(raw):
        if (
            raw[index] == "%"
            and index + 2 < len(raw)
            and raw[index + 1] in _HEX_DIGITS
            and raw[index + 2] in _HEX_DIGITS
        ):
            hex_value = raw[index + 1] + raw[index + 2]
            character = chr(int(hex_value, 16))
            if character.isascii() and (
                character.isalnum() or character in "-._~"
            ):
                normalized.append(character)
            else:
                normalized.append(f"%{hex_value.upper()}")
            index += 3
            continue
        character = raw[index]
        if character.isascii():
            normalized.append(character)
        else:
            normalized.extend(f"%{byte:02X}" for byte in character.encode("utf-8"))
        index += 1
    return "".join(normalized)


def _remove_url_dot_segments(path: str) -> str:
    remaining = path
    result = ""
    while remaining:
        if remaining.startswith("../"):
            remaining = remaining[3:]
        elif remaining.startswith("./"):
            remaining = remaining[2:]
        elif remaining.startswith("/./"):
            remaining = remaining[2:]
        elif remaining == "/.":
            remaining = "/"
        elif remaining.startswith("/../"):
            remaining = remaining[3:]
            result = result.rsplit("/", 1)[0]
        elif remaining == "/..":
            remaining = "/"
            result = result.rsplit("/", 1)[0]
        elif remaining in {".", ".."}:
            remaining = ""
        else:
            separator = remaining.find("/", 1 if remaining.startswith("/") else 0)
            if separator < 0:
                result += remaining
                remaining = ""
            else:
                result += remaining[:separator]
                remaining = remaining[separator:]
    return result or "/"


def _normalize_speaker(speaker: Any, source: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(speaker, dict):
        raise ValueError("speaker must be an object")
    count = speaker.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError("speaker.count must be a positive integer")
    target_id = _required_text(speaker.get("target_id"), "speaker.target_id")
    confirmed = speaker.get("confirmed") is True
    raw_segments = speaker.get("segments", [])
    if not isinstance(raw_segments, list) or len(raw_segments) > 100:
        raise ValueError("speaker.segments must be a list of at most 100 ranges")
    segments: list[dict[str, int]] = []
    last_end = -1
    for raw in sorted(
        raw_segments,
        key=lambda item: item.get("start_ms", -1) if isinstance(item, dict) else -1,
    ):
        if not isinstance(raw, dict):
            raise ValueError("each speaker segment must be an object")
        start_ms = raw.get("start_ms")
        end_ms = raw.get("end_ms")
        if (
            isinstance(start_ms, bool)
            or isinstance(end_ms, bool)
            or not isinstance(start_ms, int)
            or not isinstance(end_ms, int)
            or start_ms < 0
            or end_ms <= start_ms
            or end_ms > 24 * 60 * 60 * 1000
            or start_ms < last_end
        ):
            raise ValueError("speaker segment ranges are invalid or overlap")
        raw_speaker_id = str(raw.get("speaker_id") or target_id).strip()
        if raw_speaker_id != target_id:
            raise ValueError("speaker segments must belong to the confirmed target")
        segments.append({"start_ms": start_ms, "end_ms": end_ms})
        last_end = end_ms
    if (
        not confirmed
        or (bool(source.get("mixed_audio")) and count < 2)
    ):
        raise VoiceProfileConflictError(
            "speaker_confirmation_required",
            "the target speaker and speaker count must be confirmed before extraction",
        )
    return {
        "count": count,
        "target_id": target_id,
        "confirmed": True,
        "segments": segments,
    }


def _decode_artifact(value: Any, name: str) -> tuple[bytes, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    try:
        data = base64.b64decode(
            _required_artifact_base64(
                value.get("data_base64"), f"{name}.data_base64"
            ),
            validate=True,
        )
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{name}.data_base64 is invalid") from exc
    if not data or len(data) > MAX_VOICE_ARTIFACT_BYTES:
        raise ValueError(f"{name} is empty or exceeds the size limit")
    digest = _required_text(value.get("sha256"), f"{name}.sha256").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or sha256(data).hexdigest() != digest:
        raise ValueError(f"{name} checksum does not match")
    return data, digest


def _required_artifact_base64(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    max_encoded_chars = 4 * ((MAX_VOICE_ARTIFACT_BYTES + 2) // 3)
    if len(value) > max_encoded_chars:
        raise ValueError(f"{name} is too long")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    return normalized


def _normalize_speaker_candidates(
    value: Any,
    *,
    expected_source_sha256: str | None,
    expected_backend_revision: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Worker result must be an object")
    raw_candidates = value.get("speaker_candidates")
    if (
        not isinstance(raw_candidates, list)
        or not 1 <= len(raw_candidates) <= 4
    ):
        raise ValueError("speaker_candidates must contain 1-4 detected speakers")
    candidates: list[dict[str, Any]] = []
    total_size = 0
    for expected_ordinal, raw in enumerate(raw_candidates, start=1):
        if not isinstance(raw, dict):
            raise ValueError("each speaker candidate must be an object")
        candidate_id = _required_text(
            raw.get("candidate_id"), "speaker_candidate.candidate_id"
        )
        if candidate_id != f"speaker-{expected_ordinal}":
            raise ValueError("speaker candidate IDs must use system detection order")
        if raw.get("ordinal") != expected_ordinal:
            raise ValueError("speaker candidate ordinals must be contiguous")
        raw_segments = raw.get("segments")
        if (
            not isinstance(raw_segments, list)
            or not raw_segments
            or len(raw_segments) > 100
        ):
            raise ValueError("speaker candidate segments must contain 1-100 ranges")
        segments: list[dict[str, int]] = []
        last_end = -1
        for segment in raw_segments:
            if not isinstance(segment, dict):
                raise ValueError("speaker candidate segment must be an object")
            start_ms = segment.get("start_ms")
            end_ms = segment.get("end_ms")
            if (
                isinstance(start_ms, bool)
                or isinstance(end_ms, bool)
                or not isinstance(start_ms, int)
                or not isinstance(end_ms, int)
                or start_ms < 0
                or end_ms <= start_ms
                or start_ms < last_end
            ):
                raise ValueError("speaker candidate segments are invalid or overlap")
            segments.append({"start_ms": start_ms, "end_ms": end_ms})
            last_end = end_ms
        data, digest = _decode_artifact(raw, "speaker_candidate")
        total_size += len(data)
        candidates.append(
            {
                "candidate_id": candidate_id,
                "ordinal": expected_ordinal,
                "segments": segments,
                "data": data,
                "sha256": digest,
            }
        )
    if total_size > MAX_VOICE_RESULT_BYTES:
        raise ValueError("speaker candidate result exceeds the size limit")
    source_sha256 = str(value.get("source_sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise ValueError("Worker must report the speaker source checksum")
    if (
        expected_source_sha256 is not None
        and source_sha256 != expected_source_sha256
    ):
        raise ValueError("Worker source checksum does not match the submitted material")
    backend_revision = _required_text(
        value.get("backend_revision"), "backend_revision"
    )
    if backend_revision != expected_backend_revision:
        raise ValueError("Worker result backend revision does not match the lease")
    return {
        "candidates": candidates,
        "source_sha256": source_sha256,
    }


def _normalize_worker_result(
    value: Any,
    *,
    target_speaker_id: str,
    isolation_required: bool,
    expected_source_sha256: str | None,
    expected_backend_revision: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Worker result must be an object")
    if _required_text(value.get("target_speaker_id"), "target_speaker_id") != target_speaker_id:
        raise ValueError("Worker result does not match the confirmed target speaker")
    if value.get("denoised") is not True:
        raise ValueError("Worker must confirm that reference audio was denoised")
    if isolation_required and value.get("isolated") is not True:
        raise ValueError("mixed audio cannot be used directly as a Voice Profile")
    raw_source_sha256 = str(value.get("source_sha256") or "").strip().lower()
    source_sha256 = raw_source_sha256 or None
    if source_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise ValueError("source_sha256 must be a SHA-256 digest")
    if expected_source_sha256 is not None:
        if source_sha256 is None:
            raise ValueError("Worker must report the source checksum")
        if source_sha256 != expected_source_sha256:
            raise ValueError("Worker source checksum does not match the submitted material")
    reference, reference_digest = _decode_artifact(
        value.get("reference_audio"), "reference_audio"
    )
    feature, feature_digest = _decode_artifact(value.get("feature"), "feature")
    raw_segments = value.get("segments")
    if not isinstance(raw_segments, list) or not raw_segments or len(raw_segments) > 100:
        raise ValueError("segments must contain 1-100 extracted segments")
    segments: list[dict[str, Any]] = []
    recommended = False
    total_size = len(reference) + len(feature)
    seen: set[str] = set()
    for raw in raw_segments:
        if not isinstance(raw, dict):
            raise ValueError("each segment must be an object")
        segment_id = _required_text(raw.get("segment_id"), "segment.segment_id")
        if (
            len(segment_id) > 100
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", segment_id)
            or segment_id in seen
        ):
            raise ValueError("segment IDs must be unique safe identifiers")
        seen.add(segment_id)
        speaker_id = _required_text(raw.get("speaker_id"), "segment.speaker_id")
        if speaker_id != target_speaker_id:
            raise ValueError("all extracted segments must belong to the confirmed target speaker")
        start_ms = raw.get("start_ms")
        end_ms = raw.get("end_ms")
        if (
            isinstance(start_ms, bool)
            or isinstance(end_ms, bool)
            or not isinstance(start_ms, int)
            or not isinstance(end_ms, int)
            or start_ms < 0
            or end_ms <= start_ms
        ):
            raise ValueError("segment timestamps are invalid")
        score = raw.get("quality_score")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= float(score) <= 1:
            raise ValueError("segment quality_score must be between 0 and 1")
        data, digest = _decode_artifact(raw, "segment")
        is_recommended = raw.get("recommended") is True
        recommended = recommended or is_recommended
        total_size += len(data)
        segments.append(
            {
                "segment_id": segment_id,
                "speaker_id": speaker_id,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "quality_score": float(score),
                "recommended": is_recommended,
                "data": data,
                "sha256": digest,
            }
        )
    if not recommended:
        raise ValueError("Worker must recommend at least one suitable segment")
    raw_cache = value.get("cache")
    if not isinstance(raw_cache, list) or not raw_cache or len(raw_cache) > 20:
        raise ValueError("cache must contain 1-20 profile cache artifacts")
    cache: list[dict[str, Any]] = []
    cache_names: set[str] = set()
    for raw in raw_cache:
        if not isinstance(raw, dict):
            raise ValueError("each cache artifact must be an object")
        name = _basename(raw.get("name"), "cache.name")
        if name in cache_names:
            raise ValueError("cache artifact names must be unique")
        cache_names.add(name)
        data, digest = _decode_artifact(raw, "cache")
        total_size += len(data)
        cache.append({"name": name, "data": data, "sha256": digest})
    if total_size > MAX_VOICE_RESULT_BYTES:
        raise ValueError("Worker voice profile result exceeds the size limit")
    backend_revision = _required_text(
        value.get("backend_revision"), "backend_revision"
    )
    if backend_revision != expected_backend_revision:
        raise ValueError("Worker result backend revision does not match the lease")
    return {
        "target_speaker_id": target_speaker_id,
        "reference_audio": reference,
        "reference_sha256": reference_digest,
        "segments": segments,
        "feature": feature,
        "feature_sha256": feature_digest,
        "cache": cache,
        "source_sha256": source_sha256,
        "reference_text": _required_text(
            value.get("reference_text"), "reference_text"
        ),
        "backend": _required_text(value.get("backend"), "backend"),
        "backend_revision": backend_revision,
    }


def _basename(value: Any, name: str) -> str:
    filename = Path(_required_text(value, name)).name
    if not filename or filename in {".", ".."} or len(filename) > 200:
        raise ValueError(f"{name} must name a file")
    return filename
