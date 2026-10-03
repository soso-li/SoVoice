from __future__ import annotations

from contextvars import ContextVar, Token
from hashlib import sha256
import re
import sqlite3


_request_id: ContextVar[str] = ContextVar("sovoice_request_id", default="")


def bind_request_id(request_id: str) -> Token[str]:
    return _request_id.set(str(request_id))


def reset_request_id(token: Token[str]) -> None:
    _request_id.reset(token)


def current_request_id() -> str:
    return _request_id.get()


def current_correlation_id() -> str:
    request_id = current_request_id()
    if not request_id:
        return ""
    return f"corr-{sha256(request_id.encode()).hexdigest()[:20]}"


def external_request_diagnostic_id(value: str) -> str:
    if re.fullmatch(r"req-[0-9a-f]{24}", value):
        return value
    return f"req-{sha256(value.encode()).hexdigest()[:24]}"


def ensure_request_correlation_schema(connection: sqlite3.Connection) -> None:
    connection.execute("SAVEPOINT request_correlation_schema")
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS request_resource_correlations (
                request_id TEXT NOT NULL,
                resource_type TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                correlation_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (request_id, resource_type, resource_id)
            )
            """
        )
    except Exception:
        connection.execute("ROLLBACK TO request_correlation_schema")
        connection.execute("RELEASE request_correlation_schema")
        raise
    connection.execute("RELEASE request_correlation_schema")


def record_resource_correlation(
    connection: sqlite3.Connection,
    resource_type: str,
    resource_id: str,
    created_at: str,
    *,
    request_id: str | None = None,
    correlation_id: str | None = None,
) -> None:
    request_id = request_id or current_request_id()
    correlation_id = correlation_id or current_correlation_id()
    if not request_id or not correlation_id:
        return
    connection.execute(
        "INSERT OR IGNORE INTO request_resource_correlations "
        "(request_id, resource_type, resource_id, correlation_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (request_id, resource_type, resource_id, correlation_id, created_at),
    )
