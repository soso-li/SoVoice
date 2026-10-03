from __future__ import annotations

from pathlib import Path
import sqlite3


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def connect_sqlite(
    database_path: Path,
    *,
    timeout: float = 5,
) -> sqlite3.Connection:
    return sqlite3.connect(
        database_path,
        timeout=timeout,
        factory=_ClosingConnection,
    )
