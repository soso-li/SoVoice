from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any, NamedTuple
from uuid import uuid4

from .sqlite_connection import connect_sqlite
from .voice_profile_errors import VoiceEvidenceIntegrityError, VoiceProfileConflictError
from .voice_profile_storage import managed_path, write_atomic
from .strict_http_url import validate_strict_http_url


class VoiceAuthorizationSnapshot(NamedTuple):
    values: tuple[Any, ...]
    owner_id: str
    authorization_id: str
    status: str
    expires_at: str
    purposes_json: str
    evidence_path: str
    evidence_sha256: str
    evidence_size: Any


class VoiceAuthorizationStore:
    def __init__(
        self,
        database_path: Path,
        evidence_dir: Path,
        *,
        clock: Callable[[], datetime],
        audit: Callable[..., None],
        max_evidence_bytes: int,
    ) -> None:
        self.database_path = database_path
        self.evidence_dir = evidence_dir
        self.clock = clock
        self.audit = audit
        self.max_evidence_bytes = max_evidence_bytes

    def create(
        self,
        *,
        owner_id: str,
        voice_owner: str,
        subject_kind: str,
        rights_basis: str,
        purposes: list[str],
        expires_at: str,
        created_by: str,
        evidence: dict[str, Any] | None,
    ) -> dict[str, Any]:
        owner_id = _required_text(owner_id, "owner_id")
        voice_owner = _required_text(voice_owner, "voice_owner")
        created_by = _required_text(created_by, "created_by")
        rights_basis = _required_text(rights_basis, "rights_basis")
        subject_kind = str(subject_kind or "").strip().lower()
        if subject_kind not in {"self", "third_party"}:
            raise ValueError("subject_kind must be self or third_party")
        normalized_purposes = _purposes(purposes)
        expiry = _aware_time(expires_at, "expires_at")
        authorization_id = uuid4().hex
        created_at = self.clock().isoformat()
        evidence_metadata, evidence_bytes = self._normalize_evidence(
            evidence, require_evidence=subject_kind == "third_party"
        )
        evidence_path: Path | None = None
        if evidence_bytes is not None:
            evidence_path = self.evidence_dir / f"{authorization_id}.evidence"
            write_atomic(evidence_path, evidence_bytes)
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO voice_authorizations (
                        authorization_id, owner_id, voice_owner, subject_kind,
                        rights_basis, purposes_json, expires_at, created_by,
                        created_at, evidence_kind, evidence_url, evidence_filename,
                        evidence_path, evidence_sha256, evidence_size, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')
                    """,
                    (
                        authorization_id,
                        owner_id,
                        voice_owner,
                        subject_kind,
                        rights_basis,
                        json.dumps(normalized_purposes, ensure_ascii=False),
                        expiry.isoformat(),
                        created_by,
                        created_at,
                        evidence_metadata.get("kind"),
                        evidence_metadata.get("url"),
                        evidence_metadata.get("filename"),
                        str(evidence_path) if evidence_path else None,
                        evidence_metadata.get("sha256"),
                        evidence_metadata.get("size"),
                    ),
                )
                self.audit(
                    connection,
                    owner_id=owner_id,
                    event="authorization_created",
                    authorization_id=authorization_id,
                )
        except Exception:
            if evidence_path is not None:
                evidence_path.unlink(missing_ok=True)
            raise
        return self.get(owner_id, authorization_id)

    def get(self, owner_id: str, authorization_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            return self.payload(self.row(connection, owner_id, authorization_id))

    def list(self, owner_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM voice_authorizations
                WHERE owner_id = ? AND subject_kind != 'ai_generated'
                ORDER BY created_at DESC, authorization_id DESC
                """,
                (owner_id,),
            ).fetchall()
        return [self.payload(row) for row in rows]

    def read_evidence(self, owner_id: str, authorization_id: str) -> tuple[str, bytes]:
        with self._connect() as connection:
            row = self.row(connection, owner_id, authorization_id)
            path_text = str(row["evidence_path"] or "")
            if not path_text:
                raise FileNotFoundError("authorization evidence not found")
            path = managed_path(Path(path_text), self.evidence_dir)
            data = _read_evidence_file(
                path,
                expected_size=row["evidence_size"],
                expected_sha256=str(row["evidence_sha256"] or ""),
                max_bytes=self.max_evidence_bytes,
            )
            self.audit(
                connection,
                owner_id=owner_id,
                event="authorization_evidence_read",
                authorization_id=authorization_id,
            )
            return str(row["evidence_filename"] or "evidence.bin"), data

    def validate(
        self, owner_id: str, authorization_id: str, purpose: str
    ) -> dict[str, Any]:
        purpose = _required_text(purpose, "purpose")
        with self._connect() as connection:
            row = self.row(connection, owner_id, authorization_id)
            snapshot = self.snapshot(row)
            self.require_snapshot_current(snapshot, purpose)
        self.verify_snapshot(snapshot)
        with self._connect() as connection:
            row = self.row(connection, owner_id, authorization_id)
            self.require_unchanged_current(row, snapshot, purpose)
            return self.payload(row)

    @staticmethod
    def row(
        connection: sqlite3.Connection, owner_id: str, authorization_id: str
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM voice_authorizations
            WHERE authorization_id = ? AND owner_id = ?
            """,
            (authorization_id, owner_id),
        ).fetchone()
        if row is None:
            raise FileNotFoundError("voice authorization not found")
        return row

    @staticmethod
    def snapshot(row: sqlite3.Row) -> VoiceAuthorizationSnapshot:
        return VoiceAuthorizationSnapshot(
            values=tuple(row),
            owner_id=str(row["owner_id"]),
            authorization_id=str(row["authorization_id"]),
            status=str(row["status"]),
            expires_at=str(row["expires_at"]),
            purposes_json=str(row["purposes_json"]),
            evidence_path=str(row["evidence_path"] or ""),
            evidence_sha256=str(row["evidence_sha256"] or ""),
            evidence_size=row["evidence_size"],
        )

    def require_snapshot_current(
        self, snapshot: VoiceAuthorizationSnapshot, purpose: str
    ) -> None:
        if snapshot.status != "active":
            raise VoiceProfileConflictError(
                "authorization_unavailable", "voice authorization is unavailable"
            )
        if datetime.fromisoformat(snapshot.expires_at) <= self.clock():
            raise VoiceProfileConflictError(
                "authorization_expired", "voice authorization has expired"
            )
        if purpose not in json.loads(snapshot.purposes_json):
            raise VoiceProfileConflictError(
                "authorization_out_of_scope",
                "requested purpose is outside the voice authorization scope",
            )

    def verify_snapshot(self, snapshot: VoiceAuthorizationSnapshot) -> None:
        if snapshot.evidence_path:
            try:
                path = managed_path(Path(snapshot.evidence_path), self.evidence_dir)
                _verify_evidence_file(
                    path,
                    expected_size=snapshot.evidence_size,
                    expected_sha256=snapshot.evidence_sha256,
                    max_bytes=self.max_evidence_bytes,
                )
            except (
                FileNotFoundError,
                OSError,
                RuntimeError,
                ValueError,
                VoiceEvidenceIntegrityError,
            ) as exc:
                raise VoiceProfileConflictError(
                    "authorization_unavailable",
                    "voice authorization evidence is missing or corrupt",
                ) from exc

    def require_unchanged_current(
        self,
        row: sqlite3.Row,
        snapshot: VoiceAuthorizationSnapshot,
        purpose: str,
    ) -> None:
        current = self.snapshot(row)
        if current != snapshot:
            raise VoiceProfileConflictError(
                "authorization_changed",
                "voice authorization changed during evidence validation; retry the request",
            )
        self.require_snapshot_current(current, purpose)

    @staticmethod
    def payload(row: sqlite3.Row) -> dict[str, Any]:
        evidence = None
        if row["evidence_kind"]:
            evidence = {
                "kind": str(row["evidence_kind"]),
                "url": row["evidence_url"],
                "filename": row["evidence_filename"],
                "sha256": row["evidence_sha256"],
                "size": row["evidence_size"],
            }
        return {
            "authorization_id": str(row["authorization_id"]),
            "voice_owner": str(row["voice_owner"]),
            "subject_kind": str(row["subject_kind"]),
            "rights_basis": str(row["rights_basis"]),
            "purposes": json.loads(str(row["purposes_json"])),
            "expires_at": str(row["expires_at"]),
            "created_by": str(row["created_by"]),
            "created_at": str(row["created_at"]),
            "status": str(row["status"]),
            "evidence": evidence,
        }

    def _normalize_evidence(
        self, evidence: dict[str, Any] | None, *, require_evidence: bool
    ) -> tuple[dict[str, Any], bytes | None]:
        if evidence is None:
            if require_evidence:
                raise ValueError(
                    "third-party voices require an authorization file, license URL, or consent recording"
                )
            return {}, None
        if not isinstance(evidence, dict):
            raise ValueError("evidence must be an object")
        kind = str(evidence.get("kind") or "").strip().lower()
        if kind not in {"authorization_file", "license_url", "consent_recording"}:
            raise ValueError(
                "evidence.kind must be authorization_file, license_url, or consent_recording"
            )
        if kind == "license_url":
            return {"kind": kind, "url": _http_url(evidence.get("url"), "evidence.url")}, None
        filename = _basename(evidence.get("filename"), "evidence.filename")
        encoded = _required_base64(
            evidence.get("data_base64"),
            "evidence.data_base64",
            max_decoded_bytes=self.max_evidence_bytes,
        )
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError("evidence.data_base64 is invalid") from exc
        if not data or len(data) > self.max_evidence_bytes:
            raise ValueError("evidence file is empty or exceeds the size limit")
        digest = _required_text(evidence.get("sha256"), "evidence.sha256").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or sha256(data).hexdigest() != digest:
            raise ValueError("evidence checksum does not match")
        return {
            "kind": kind,
            "filename": filename,
            "sha256": digest,
            "size": len(data),
        }, data

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection


def _required_text(value: Any, name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    if len(normalized) > 2048:
        raise ValueError(f"{name} is too long")
    return normalized


def _aware_time(value: Any, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone")
    return parsed.astimezone(UTC)


def _purposes(values: Any) -> list[str]:
    if not isinstance(values, list):
        raise ValueError("purposes must be an array")
    normalized = sorted({_required_text(item, "purpose") for item in values})
    if not normalized:
        raise ValueError("purposes must not be empty")
    return normalized


def _http_url(value: Any, name: str) -> str:
    return validate_strict_http_url(value, name)


def _required_base64(value: Any, name: str, *, max_decoded_bytes: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    max_encoded_chars = 4 * ((max_decoded_bytes + 2) // 3)
    if len(value) > max_encoded_chars:
        raise ValueError(f"{name} is too long")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    return normalized


def _basename(value: Any, name: str) -> str:
    filename = Path(_required_text(value, name)).name
    if not filename or filename in {".", ".."} or len(filename) > 200:
        raise ValueError(f"{name} must name a file")
    return filename


def _read_evidence_file(
    path: Path,
    *,
    expected_size: Any,
    expected_sha256: str,
    max_bytes: int,
) -> bytes:
    data = _stream_evidence_file(
        path,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
        max_bytes=max_bytes,
        collect=True,
    )
    if data is None:
        raise RuntimeError("authorization evidence reader did not return data")
    return data


def _verify_evidence_file(
    path: Path,
    *,
    expected_size: Any,
    expected_sha256: str,
    max_bytes: int,
) -> None:
    _stream_evidence_file(
        path,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
        max_bytes=max_bytes,
        collect=False,
    )


def _stream_evidence_file(
    path: Path,
    *,
    expected_size: Any,
    expected_sha256: str,
    max_bytes: int,
    collect: bool,
) -> bytes | None:
    if (
        isinstance(expected_size, bool)
        or not isinstance(expected_size, int)
        or expected_size < 1
        or expected_size > max_bytes
    ):
        raise VoiceEvidenceIntegrityError(
            "authorization evidence failed size validation"
        )
    digest = sha256()
    chunks: list[bytes] | None = [] if collect else None
    total = 0
    try:
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_size < 1
                or opened.st_size > max_bytes
                or opened.st_size != expected_size
            ):
                raise VoiceEvidenceIntegrityError(
                    "authorization evidence failed size validation"
                )
            remaining = expected_size + 1
            while remaining > 0:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise VoiceEvidenceIntegrityError(
                        "authorization evidence exceeds size limit"
                    )
                digest.update(chunk)
                if chunks is not None:
                    chunks.append(chunk)
                remaining = expected_size + 1 - total
    except FileNotFoundError:
        raise
    except VoiceEvidenceIntegrityError:
        raise
    except OSError as exc:
        raise VoiceEvidenceIntegrityError(
            "authorization evidence could not be read safely"
        ) from exc
    if total != expected_size or digest.hexdigest() != expected_sha256:
        raise VoiceEvidenceIntegrityError(
            "authorization evidence failed integrity validation"
        )
    return b"".join(chunks) if chunks is not None else None
