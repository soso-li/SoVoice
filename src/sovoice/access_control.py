from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import secrets
import sqlite3
from typing import Any
from uuid import uuid4

from .sqlite_connection import connect_sqlite


ROLE_SCOPES = {
    "user": ["admin"],
    "client": [
        "media:read",
        "media:import",
        "media:summarize",
        "media:retry",
        "media:complete",
    ],
    "worker": ["worker:register", "worker:lease", "worker:complete"],
    "reader": ["reader:associations:write", "reader:results:read"],
}
LOCAL_USER_ID = "local-loopback-user"


class ReaderAssociationConflictError(RuntimeError):
    pass


class IdempotencyConflictError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReaderAssociationInput:
    external_item_id: str
    action: str
    metadata: dict[str, str | None]

    def metadata_json(self) -> str:
        return json.dumps(
            self.metadata,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


def normalize_reader_association_input(
    external_item_id: Any,
    action: Any,
    metadata: Any,
) -> ReaderAssociationInput:
    normalized_external_item_id = str(external_item_id or "").strip()
    if not normalized_external_item_id:
        raise ValueError("external_item_id is required")
    if len(normalized_external_item_id) > 400:
        raise ValueError("external_item_id is too long")
    normalized_action = str(action or "").strip().lower()
    if normalized_action not in {"transcribe", "summarize"}:
        raise ValueError("action must be transcribe or summarize")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    if any(
        value is not None and not isinstance(value, str)
        for value in metadata.values()
    ):
        raise ValueError("metadata values must be strings")
    normalized = ReaderAssociationInput(
        external_item_id=normalized_external_item_id,
        action=normalized_action,
        metadata=dict(metadata),
    )
    if len(normalized.metadata_json().encode("utf-8")) > 16 * 1024:
        raise ValueError("metadata exceeds size limit")
    return normalized


class AccessStore:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def create_identity(self, name: str, role: str) -> tuple[dict[str, Any], str]:
        name = str(name or "").strip()
        role = str(role or "").strip().lower()
        if not name:
            raise ValueError("name is required")
        if role not in ROLE_SCOPES:
            raise ValueError("role must be user, client, worker or reader")
        identity_id = uuid4().hex
        credential = _new_credential(role)
        now = _utc_now_iso()
        stored_role = "user" if role == "client" else role
        scopes_json = json.dumps(ROLE_SCOPES[role]) if role == "client" else None
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO client_identities (
                    identity_id, name, role, scopes_json, credential_hash,
                    created_at, rotated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identity_id,
                    name,
                    stored_role,
                    scopes_json,
                    _secret_hash(credential),
                    now,
                    now,
                ),
            )
        return self.get_identity(identity_id), credential

    def create_device_invitation(self, name: str, issuer_id: str) -> dict[str, str]:
        name = name.strip()
        if not name or len(name) > 80:
            raise ValueError("device name must contain 1 to 80 characters")
        token = "sovoice_pair_" + secrets.token_urlsafe(32)
        now = _utc_now_iso()
        expires = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        with self._connect() as connection:
            connection.execute("DELETE FROM device_invitations WHERE expires_at <= ?", (now,))
            connection.execute(
                "INSERT INTO device_invitations VALUES (?, ?, ?, ?)",
                (_secret_hash(token), name, issuer_id, expires),
            )
        return {"invitation": token, "expires_at": expires}

    def redeem_device_invitation(self, token: str) -> tuple[dict[str, Any], str]:
        if not isinstance(token, str) or len(token) != 56 or not token.startswith("sovoice_pair_"):
            raise ValueError("invitation unavailable")
        now = _utc_now_iso()
        identity_id, credential = uuid4().hex, _new_credential("client")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM device_invitations WHERE invitation_hash = ? AND expires_at > ?",
                (_secret_hash(token), now),
            ).fetchone()
            if row is None:
                raise ValueError("invitation unavailable")
            if row["issuer_id"] != LOCAL_USER_ID:
                issuer = connection.execute(
                    "SELECT role, scopes_json, revoked_at FROM client_identities WHERE identity_id = ?",
                    (row["issuer_id"],),
                ).fetchone()
                if issuer is None or issuer["revoked_at"] or issuer["role"] != "user" or issuer["scopes_json"]:
                    raise ValueError("invitation unavailable")
            connection.execute(
                """INSERT INTO client_identities
                (identity_id, name, role, scopes_json, credential_hash, created_at, rotated_at)
                VALUES (?, ?, 'user', ?, ?, ?, ?)""",
                (identity_id, row["name"], json.dumps(ROLE_SCOPES["client"]), _secret_hash(credential), now, now),
            )
            connection.execute("DELETE FROM device_invitations WHERE invitation_hash = ?", (_secret_hash(token),))
        return self.get_identity(identity_id), credential

    def rename_device(self, identity_id: str, name: str) -> dict[str, Any]:
        if self.get_identity(identity_id)["role"] != "client":
            raise ValueError("only client devices can be renamed here")
        name = name.strip()
        if not name or len(name) > 80:
            raise ValueError("device name must contain 1 to 80 characters")
        with self._connect() as connection:
            connection.execute("UPDATE client_identities SET name = ? WHERE identity_id = ?", (name, identity_id))
        return self.get_identity(identity_id)

    def ensure_local_user(self) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO client_identities (
                    identity_id, name, role, credential_hash, created_at, rotated_at
                ) VALUES (?, ?, 'user', ?, ?, ?)
                ON CONFLICT(identity_id) DO UPDATE SET revoked_at = NULL
                """,
                (
                    LOCAL_USER_ID,
                    "Local administrator",
                    _secret_hash(secrets.token_urlsafe(32)),
                    now,
                    now,
                ),
            )
        return self.get_identity(LOCAL_USER_ID)

    def list_identities(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT identity_id, name, role, scopes_json, created_at, rotated_at,
                       last_used_at, revoked_at
                FROM client_identities
                WHERE identity_id != ?
                ORDER BY created_at, identity_id
                """,
                (LOCAL_USER_ID,),
            ).fetchall()
        return [_identity_payload(row) for row in rows]

    def get_identity(self, identity_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT identity_id, name, role, scopes_json, created_at, rotated_at,
                       last_used_at, revoked_at
                FROM client_identities
                WHERE identity_id = ?
                """,
                (identity_id,),
            ).fetchone()
        if row is None:
            raise FileNotFoundError(f"identity not found: {identity_id}")
        return _identity_payload(row)

    def rotate_identity(self, identity_id: str) -> tuple[dict[str, Any], str]:
        if identity_id == LOCAL_USER_ID:
            raise ValueError("local loopback identity is not managed")
        identity = self.get_identity(identity_id)
        if identity["status"] == "revoked":
            raise ValueError("revoked identity cannot be rotated")
        credential = _new_credential(str(identity["role"]))
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE client_identities
                SET credential_hash = ?, rotated_at = ?, last_used_at = NULL
                WHERE identity_id = ? AND revoked_at IS NULL
                """,
                (_secret_hash(credential), now, identity_id),
            )
            connection.execute(
                "DELETE FROM client_sessions WHERE identity_id = ?",
                (identity_id,),
            )
        return self.get_identity(identity_id), credential

    def revoke_identity(self, identity_id: str) -> dict[str, Any]:
        if identity_id == LOCAL_USER_ID:
            raise ValueError("local loopback identity is not managed")
        _ = self.get_identity(identity_id)
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE client_identities
                SET revoked_at = ?
                WHERE identity_id = ? AND revoked_at IS NULL
                """,
                (now, identity_id),
            )
            connection.execute(
                "DELETE FROM client_sessions WHERE identity_id = ?",
                (identity_id,),
            )
        return self.get_identity(identity_id)

    def authenticate_credential(self, credential: str) -> dict[str, Any] | None:
        return self.identity_for_credential(credential)

    def identity_for_credential(
        self,
        credential: str,
        *,
        include_revoked: bool = False,
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT identity_id, revoked_at
                FROM client_identities
                WHERE credential_hash = ?
                """,
                (_secret_hash(str(credential or "")),),
            ).fetchone()
            if row is None or (row["revoked_at"] and not include_revoked):
                return None
            if not row["revoked_at"]:
                connection.execute(
                    "UPDATE client_identities SET last_used_at = ? WHERE identity_id = ?",
                    (_utc_now_iso(), row["identity_id"]),
                )
        return self.get_identity(str(row["identity_id"]))

    def idempotency_result(
        self,
        identity_id: str,
        method: str,
        path: str,
        key: str,
        request_hash: str,
    ) -> tuple[int, dict[str, Any]] | None:
        cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM client_idempotency WHERE created_at < ?",
                (cutoff,),
            )
            row = connection.execute(
                """
                SELECT request_hash, response_status, response_json
                FROM client_idempotency
                WHERE identity_id = ? AND method = ? AND path = ? AND key = ?
                """,
                (identity_id, method, path, key),
            ).fetchone()
        if row is None:
            return None
        if str(row["request_hash"]) != request_hash:
            raise IdempotencyConflictError("idempotency key was used for another request")
        return int(row["response_status"]), json.loads(str(row["response_json"]))

    def record_idempotency(
        self,
        identity_id: str,
        method: str,
        path: str,
        key: str,
        request_hash: str,
        response_status: int,
        response: dict[str, Any],
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO client_idempotency (
                    identity_id, method, path, key, request_hash,
                    response_status, response_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identity_id,
                    method,
                    path,
                    key,
                    request_hash,
                    response_status,
                    json.dumps(response, ensure_ascii=False, sort_keys=True),
                    _utc_now_iso(),
                ),
            )

    def create_session(self, identity_id: str) -> str:
        identity = self.get_identity(identity_id)
        if identity["role"] != "user" or identity["status"] != "active":
            raise ValueError("only an active user identity can create a session")
        session = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO client_sessions (
                    session_hash, identity_id, created_at, expires_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    _secret_hash(session),
                    identity_id,
                    now.isoformat(),
                    (now + timedelta(days=7)).isoformat(),
                ),
            )
        return session

    def authenticate_session(self, session: str) -> dict[str, Any] | None:
        now = _utc_now_iso()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.identity_id
                FROM client_sessions AS s
                JOIN client_identities AS i ON i.identity_id = s.identity_id
                WHERE
                    s.session_hash = ?
                    AND s.expires_at > ?
                    AND i.revoked_at IS NULL
                    AND i.role = 'user'
                """,
                (_secret_hash(str(session or "")), now),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE client_identities SET last_used_at = ? WHERE identity_id = ?",
                (now, row["identity_id"]),
            )
        return self.get_identity(str(row["identity_id"]))

    def record_access(
        self,
        identity: dict[str, Any],
        *,
        method: str,
        path: str,
        client_ip: str,
        capability: str | None = None,
        target_worker: str | None = None,
        outcome: str | None = None,
        request_id: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO client_access_log (
                    occurred_at, identity_id, role, method, path, client_ip,
                    capability, target_worker, outcome, request_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _utc_now_iso(),
                    str(identity["identity_id"]),
                    str(identity["role"]),
                    str(method),
                    str(path),
                    str(client_ip),
                    capability,
                    target_worker,
                    outcome,
                    request_id,
                ),
            )

    def recent_access(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT occurred_at, identity_id, role, method, path, client_ip,
                       capability, target_worker, outcome, request_id
                FROM client_access_log
                ORDER BY event_id DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def reserve_reader_association(
        self,
        identity_id: str,
        normalized_url: str,
        request: ReaderAssociationInput,
    ) -> str:
        normalized_url = str(normalized_url or "").strip()
        if not normalized_url:
            raise ValueError("normalized_url is required")
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT normalized_url, action, metadata_json
                FROM reader_association_reservations
                WHERE identity_id = ? AND external_item_id = ?
                """,
                (identity_id, request.external_item_id),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO reader_association_reservations (
                        reservation_id, identity_id, external_item_id,
                        normalized_url, action, metadata_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid4().hex,
                        identity_id,
                        request.external_item_id,
                        normalized_url,
                        request.action,
                        request.metadata_json(),
                        now,
                        now,
                    ),
                )
                effective_action = request.action
            else:
                if str(existing["normalized_url"]) != normalized_url:
                    raise ReaderAssociationConflictError(
                        "external_item_id is already reserved for another media URL"
                    )
                next_action = (
                    "summarize"
                    if "summarize" in {str(existing["action"]), request.action}
                    else "transcribe"
                )
                effective_action = next_action
                next_metadata = (
                    request.metadata_json()
                    if request.metadata
                    else str(existing["metadata_json"] or "{}")
                )
                if (
                    next_action != str(existing["action"])
                    or next_metadata != str(existing["metadata_json"] or "{}")
                ):
                    connection.execute(
                        """
                        UPDATE reader_association_reservations
                        SET action = ?, metadata_json = ?, updated_at = ?
                        WHERE identity_id = ? AND external_item_id = ?
                        """,
                        (
                            next_action,
                            next_metadata,
                            now,
                            identity_id,
                            request.external_item_id,
                        ),
                    )
        return effective_action

    def finalize_reader_association(
        self,
        identity_id: str,
        external_item_id: str,
        normalized_url: str,
        media_id: str,
    ) -> tuple[dict[str, Any], bool]:
        now = _utc_now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reservation = connection.execute(
                """
                SELECT action, metadata_json, normalized_url, media_id
                FROM reader_association_reservations
                WHERE identity_id = ? AND external_item_id = ?
                """,
                (identity_id, external_item_id),
            ).fetchone()
            if reservation is None:
                raise FileNotFoundError("reader association reservation not found")
            if str(reservation["normalized_url"]) != normalized_url:
                raise ReaderAssociationConflictError(
                    "external_item_id is reserved for another media URL"
                )
            reserved_media_id = str(reservation["media_id"] or "")
            if reserved_media_id and reserved_media_id != media_id:
                raise ReaderAssociationConflictError(
                    "external_item_id is already associated with another media item"
                )
            media_exists = connection.execute(
                "SELECT 1 FROM media_entries WHERE media_id = ?",
                (media_id,),
            ).fetchone()
            if media_exists is None:
                raise FileNotFoundError("reserved media item not found")
            existing = connection.execute(
                """
                SELECT association_id, action, metadata_json, media_id, created_at
                FROM reader_associations
                WHERE identity_id = ? AND external_item_id = ?
                """,
                (identity_id, external_item_id),
            ).fetchone()
            created = existing is None
            if existing is None:
                association_id = uuid4().hex
                created_at = now
                action = str(reservation["action"])
                metadata_json = str(reservation["metadata_json"] or "{}")
                connection.execute(
                    """
                    INSERT INTO reader_associations (
                        association_id, identity_id, external_item_id, media_id,
                        action, metadata_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        association_id,
                        identity_id,
                        external_item_id,
                        media_id,
                        action,
                        metadata_json,
                        created_at,
                        now,
                    ),
                )
            else:
                if str(existing["media_id"]) != media_id:
                    raise ReaderAssociationConflictError(
                        "external_item_id is already associated with another media item"
                    )
                association_id = str(existing["association_id"])
                created_at = str(existing["created_at"])
                action = (
                    "summarize"
                    if "summarize"
                    in {str(existing["action"]), str(reservation["action"])}
                    else "transcribe"
                )
                metadata_json = (
                    str(reservation["metadata_json"] or "{}")
                    if json.loads(str(reservation["metadata_json"] or "{}"))
                    else str(existing["metadata_json"] or "{}")
                )
                connection.execute(
                    """
                    UPDATE reader_associations
                    SET action = ?, metadata_json = ?, updated_at = ?
                    WHERE association_id = ?
                    """,
                    (action, metadata_json, now, association_id),
                )
            connection.execute(
                """
                UPDATE reader_association_reservations
                SET action = ?, metadata_json = ?, media_id = ?, updated_at = ?
                WHERE identity_id = ? AND external_item_id = ?
                """,
                (
                    action,
                    metadata_json,
                    media_id,
                    now,
                    identity_id,
                    external_item_id,
                ),
            )
            row = connection.execute(
                """
                SELECT association_id, identity_id, external_item_id, media_id,
                       action, metadata_json, created_at, updated_at
                FROM reader_associations WHERE association_id = ?
                """,
                (association_id,),
            ).fetchone()
        return _reader_association_payload(row), created

    def list_reader_associations(self, identity_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT association_id, identity_id, external_item_id, media_id,
                       action, metadata_json, created_at, updated_at
                FROM reader_associations
                WHERE identity_id = ?
                ORDER BY created_at, association_id
                """,
                (identity_id,),
            ).fetchall()
        return [_reader_association_payload(row) for row in rows]

    def get_reader_association(
        self,
        identity_id: str,
        external_item_id: str,
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT association_id, identity_id, external_item_id, media_id,
                       action, metadata_json, created_at, updated_at
                FROM reader_associations
                WHERE identity_id = ? AND external_item_id = ?
                """,
                (identity_id, external_item_id),
            ).fetchone()
        if row is None:
            raise FileNotFoundError("reader result not found")
        return _reader_association_payload(row)

    def delete_reader_association(
        self,
        identity_id: str,
        external_item_id: str,
        discovery_source_id: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            association = connection.execute(
                """
                SELECT media_id FROM reader_associations
                WHERE identity_id = ? AND external_item_id = ?
                """,
                (identity_id, external_item_id),
            ).fetchone()
            if association is None:
                raise FileNotFoundError("reader result not found")
            connection.execute(
                """
                DELETE FROM reader_associations
                WHERE identity_id = ? AND external_item_id = ?
                """,
                (identity_id, external_item_id),
            )
            connection.execute(
                """
                DELETE FROM reader_association_reservations
                WHERE identity_id = ? AND external_item_id = ?
                """,
                (identity_id, external_item_id),
            )
            connection.execute(
                """
                DELETE FROM media_discoveries
                WHERE media_id = ? AND source_kind = 'reader' AND source_id = ?
                """,
                (association["media_id"], discovery_source_id),
            )
            connection.execute(
                "UPDATE media_entries SET updated_at = ? WHERE media_id = ?",
                (_utc_now_iso(), association["media_id"]),
            )

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS client_identities (
                    identity_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'worker', 'reader')),
                    credential_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    rotated_at TEXT NOT NULL,
                    last_used_at TEXT,
                    revoked_at TEXT
                );

                CREATE TABLE IF NOT EXISTS device_invitations (
                    invitation_hash TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    issuer_id TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS client_sessions (
                    session_hash TEXT PRIMARY KEY,
                    identity_id TEXT NOT NULL REFERENCES client_identities(identity_id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS client_access_log (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    identity_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    capability TEXT,
                    target_worker TEXT,
                    outcome TEXT,
                    request_id TEXT
                );

                CREATE TABLE IF NOT EXISTS client_idempotency (
                    identity_id TEXT NOT NULL REFERENCES client_identities(identity_id),
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    response_status INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (identity_id, method, path, key)
                );

                CREATE TABLE IF NOT EXISTS reader_associations (
                    association_id TEXT PRIMARY KEY,
                    identity_id TEXT NOT NULL REFERENCES client_identities(identity_id),
                    external_item_id TEXT NOT NULL,
                    media_id TEXT NOT NULL,
                    action TEXT NOT NULL DEFAULT 'transcribe',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (identity_id, external_item_id)
                );

                CREATE TABLE IF NOT EXISTS reader_association_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    identity_id TEXT NOT NULL REFERENCES client_identities(identity_id) ON DELETE CASCADE,
                    external_item_id TEXT NOT NULL,
                    normalized_url TEXT NOT NULL,
                    action TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    media_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (identity_id, external_item_id)
                );
                """
            )
            _ensure_column(connection, "client_access_log", "capability", "TEXT")
            _ensure_column(connection, "client_access_log", "target_worker", "TEXT")
            _ensure_column(connection, "client_access_log", "outcome", "TEXT")
            _ensure_column(connection, "client_access_log", "request_id", "TEXT")
            _ensure_column(connection, "client_identities", "scopes_json", "TEXT")
            _ensure_column(
                connection,
                "reader_associations",
                "action",
                "TEXT NOT NULL DEFAULT 'transcribe'",
            )
            _ensure_column(
                connection,
                "reader_associations",
                "metadata_json",
                "TEXT NOT NULL DEFAULT '{}'",
            )


def _identity_payload(row: sqlite3.Row) -> dict[str, Any]:
    stored_role = str(row["role"])
    scopes_json = row["scopes_json"] if "scopes_json" in row.keys() else None
    role = "client" if scopes_json else stored_role
    return {
        "identity_id": str(row["identity_id"]),
        "name": str(row["name"]),
        "role": role,
        "scopes": json.loads(str(scopes_json)) if scopes_json else list(ROLE_SCOPES[role]),
        "status": "revoked" if row["revoked_at"] else "active",
        "created_at": str(row["created_at"]),
        "rotated_at": str(row["rotated_at"]),
        "last_used_at": str(row["last_used_at"]) if row["last_used_at"] else None,
        "revoked_at": str(row["revoked_at"]) if row["revoked_at"] else None,
    }


def _reader_association_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "association_id": str(row["association_id"]),
        "identity_id": str(row["identity_id"]),
        "external_item_id": str(row["external_item_id"]),
        "media_id": str(row["media_id"]),
        "action": str(row["action"]),
        "metadata": json.loads(str(row["metadata_json"] or "{}")),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _ensure_column(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    columns = {
        str(row["name"])
        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in columns:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _new_credential(role: str) -> str:
    return f"sovoice_{role}_{secrets.token_urlsafe(32)}"


def _secret_hash(secret: str) -> str:
    return sha256(str(secret or "").encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()
