"""SQLite WAL storage engine with BEGIN IMMEDIATE optimistic locking and safe fallback."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class VaultStorageError(RuntimeError):
    """Raised when SQLite storage cannot be opened or written."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class StaleEditionError(RuntimeError):
    """Raised when optimistic version check fails during edition mutation."""

    def __init__(self, expected: int, actual: int, edition_id: str) -> None:
        msg = (
            f"Stale version conflict for edition '{edition_id}': "
            f"expected version {expected}, current active version is {actual}"
        )
        super().__init__(msg)
        self.code = "STALE_VERSION_CONFLICT"
        self.expected = expected
        self.actual = actual
        self.edition_id = edition_id


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS dictionary_editions (
    edition_id TEXT PRIMARY KEY,
    version_seq INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    effective_start_utc TEXT NOT NULL,
    effective_end_utc TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS active_edition_state (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    active_edition_id TEXT NOT NULL,
    version_seq INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    canary_edition_id TEXT,
    canary_percent INTEGER NOT NULL DEFAULT 0,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rewrite_receipts (
    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT UNIQUE NOT NULL,
    query_id TEXT NOT NULL,
    edition_id TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    route_bucket TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canary_release_scopes (
    release_id TEXT PRIMARY KEY,
    stable_edition_id TEXT NOT NULL,
    canary_edition_id TEXT NOT NULL,
    status TEXT NOT NULL,
    annotation_seq INTEGER NOT NULL DEFAULT 0,
    receipt_id TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canary_query_decisions (
    release_id TEXT NOT NULL,
    query_id TEXT NOT NULL,
    routing_key TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    stable_edition_id TEXT NOT NULL,
    canary_edition_id TEXT NOT NULL,
    stable_top_grade TEXT,
    canary_top_grade TEXT,
    stable_reco_json TEXT NOT NULL,
    canary_reco_json TEXT NOT NULL,
    changed_alias_signals_json TEXT NOT NULL,
    annotation_seq INTEGER NOT NULL DEFAULT 0,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (release_id, query_id)
);

CREATE TABLE IF NOT EXISTS canary_annotation_events (
    annotation_id TEXT PRIMARY KEY,
    release_id TEXT NOT NULL,
    query_id TEXT NOT NULL,
    expected_grade TEXT,
    verdict TEXT NOT NULL,
    arrived_at_utc TEXT NOT NULL,
    applied INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS canary_release_receipts (
    release_id TEXT PRIMARY KEY,
    receipt_id TEXT UNIQUE NOT NULL,
    idempotency_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);
"""


class WalVaultDB:
    """Manages SQLite WAL connections, schema bootstrap, and BEGIN IMMEDIATE locks."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        fallback_to_memory: bool = False,
    ) -> None:
        self.requested_path = str(db_path)
        self.fallback_to_memory = fallback_to_memory
        self.degraded = False
        self.degraded_code: str | None = None
        self.degraded_reason: str | None = None
        self._conn: sqlite3.Connection | None = None
        self._open_connection()

    def _open_connection(self) -> None:
        if self.requested_path == ":memory:":
            self._conn = self._configure_conn(sqlite3.connect(":memory:", check_same_thread=False))
            self._conn.executescript(SCHEMA_SQL)
            return

        target = Path(self.requested_path)
        try:
            parent = target.parent
            if parent.exists() and not parent.is_dir():
                raise NotADirectoryError(f"Parent path is a regular file: {parent}")
            parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.is_dir():
                raise IsADirectoryError(f"Target DB path is a directory: {target}")
            conn = sqlite3.connect(str(target), timeout=10.0, isolation_level=None, check_same_thread=False)
            self._conn = self._configure_conn(conn)
            self._conn.executescript(SCHEMA_SQL)
        except (OSError, sqlite3.Error) as exc:
            if not self.fallback_to_memory:
                raise VaultStorageError("VAULT_STORAGE_UNWRITABLE", str(exc)) from exc
            self.degraded = True
            self.degraded_code = "VAULT_STORAGE_UNWRITABLE"
            self.degraded_reason = str(exc)
            mem = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            self._conn = self._configure_conn(mem, is_memory=True)
            self._conn.executescript(SCHEMA_SQL)

    @staticmethod
    def _configure_conn(conn: sqlite3.Connection, is_memory: bool = False) -> sqlite3.Connection:
        conn.row_factory = sqlite3.Row
        if not is_memory:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @property
    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise VaultStorageError("VAULT_STORAGE_CLOSED", "Database connection is closed")
        return self._conn

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        """Acquire a SQLite write lock up-front via BEGIN IMMEDIATE."""
        conn = self.connection
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def fetch_all(self, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, object]]:
        cur = self.connection.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def fetch_one(self, sql: str, params: tuple[object, ...] = ()) -> dict[str, object] | None:
        cur = self.connection.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def storage_status(self) -> dict[str, object]:
        mode = "memory_degraded" if self.degraded else ("memory" if self.requested_path == ":memory:" else "sqlite_wal")
        journal_mode = "memory"
        if not self.degraded and self.requested_path != ":memory:":
            row = self.fetch_one("PRAGMA journal_mode;")
            if row:
                journal_mode = str(next(iter(row.values())))
        return {
            "requested_path": self.requested_path,
            "mode": mode,
            "journal_mode": journal_mode,
            "degraded": self.degraded,
            "degraded_code": self.degraded_code,
            "degraded_reason": self.degraded_reason,
            "pid": os.getpid(),
        }

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
