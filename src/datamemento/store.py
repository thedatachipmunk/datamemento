"""Transactional local storage for the Phase 1 ledger."""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import ClassVar
from weakref import WeakValueDictionary

import duckdb


class StoreError(RuntimeError):
    """The store cannot be safely opened or modified."""


# The first development schema conflated distinct statistical definitions.
SCHEMA_VERSION = 2
DDL = """
CREATE TABLE store_metadata (schema_version INTEGER NOT NULL);
CREATE TABLE dataset_revisions (
    revision_id VARCHAR PRIMARY KEY, dataset_id VARCHAR NOT NULL,
    revision INTEGER NOT NULL, recorded_at TIMESTAMPTZ NOT NULL, payload JSON NOT NULL,
    UNIQUE(dataset_id, revision)
);
CREATE TABLE knowledge_cards (
    knowledge_id VARCHAR PRIMARY KEY, signature VARCHAR UNIQUE NOT NULL,
    revision_id VARCHAR NOT NULL REFERENCES dataset_revisions(revision_id)
);
CREATE TABLE knowledge_versions (
    version_id VARCHAR PRIMARY KEY, knowledge_id VARCHAR NOT NULL REFERENCES knowledge_cards(knowledge_id),
    version INTEGER NOT NULL, dataset_id VARCHAR NOT NULL,
    revision_id VARCHAR NOT NULL REFERENCES dataset_revisions(revision_id),
    effective_from TIMESTAMPTZ NOT NULL, effective_to TIMESTAMPTZ,
    recorded_at TIMESTAMPTZ NOT NULL, payload JSON NOT NULL,
    UNIQUE(knowledge_id, version), CHECK(effective_to IS NULL OR effective_from < effective_to)
);
CREATE TABLE evidence (
    evidence_id VARCHAR PRIMARY KEY, revision_id VARCHAR NOT NULL REFERENCES dataset_revisions(revision_id),
    recorded_at TIMESTAMPTZ NOT NULL, payload JSON NOT NULL
);
CREATE TABLE knowledge_evidence (
    version_id VARCHAR NOT NULL REFERENCES knowledge_versions(version_id),
    evidence_id VARCHAR NOT NULL REFERENCES evidence(evidence_id),
    PRIMARY KEY(version_id, evidence_id)
);
"""


class Store:
    _open_stores: ClassVar[WeakValueDictionary[Path, Store]] = WeakValueDictionary()
    _registry_lock = RLock()

    def __init__(self, directory: str | Path):
        root = Path(directory)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = RLock()
        database = root / "knowledge.duckdb"
        wal = root / "knowledge.duckdb.wal"
        if database.is_symlink() or wal.is_symlink():
            raise StoreError("symlinked database files are unsupported")
        self._path = database.resolve()
        self._closed = False
        existed = self._path.exists()
        with self._registry_lock:
            if any(f.exists() and f.stat().st_nlink > 1 for f in (database, wal)):
                raise StoreError("hard-linked database files are unsupported")
            if self._path in self._open_stores:
                raise StoreError("store already has an open writer in this process")
            self._open_stores[self._path] = self
        try:
            try:
                self.connection = duckdb.connect(str(self._path))
            except duckdb.IOException as exc:
                raise StoreError(
                    "store is locked by another process or cannot be opened"
                ) from exc
            os.chmod(self._path, 0o600)
            self.connection.execute("SET TimeZone='UTC'")
            self._initialise(existed)
        except BaseException:
            try:
                if hasattr(self, "connection"):
                    self.connection.close()
            finally:
                self._release()
            raise

    def _release(self):
        with self._registry_lock:
            if self._open_stores.get(self._path) is self:
                del self._open_stores[self._path]
        self._closed = True

    def _require_open(self):
        if self._closed:
            raise StoreError("store is closed")

    def _initialise(self, existed: bool):
        tables = {row[0] for row in self.connection.execute("SHOW TABLES").fetchall()}
        if not tables and existed:
            raise StoreError(
                "existing database file is empty or not a DataMemento store"
            )
        if not tables:
            with self.transaction() as db:
                db.execute(DDL)
                db.execute("INSERT INTO store_metadata VALUES (?)", [SCHEMA_VERSION])
            return
        if "store_metadata" not in tables:
            raise StoreError("not a DataMemento store")
        versions = self.connection.execute(
            "SELECT schema_version FROM store_metadata"
        ).fetchall()
        if versions != [(SCHEMA_VERSION,)]:
            raise StoreError("unsupported store schema version")
        required = {
            "dataset_revisions",
            "knowledge_cards",
            "knowledge_versions",
            "evidence",
            "knowledge_evidence",
        }
        if not required <= tables:
            raise StoreError("incomplete store schema")

    @contextmanager
    def transaction(self):
        with self._lock:
            self._require_open()
            db = self.connection
            db.execute("BEGIN TRANSACTION")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                try:
                    db.execute("ROLLBACK")
                except duckdb.TransactionException:
                    # The database may have already aborted the transaction.
                    pass
                raise

    def all(self, sql: str, params: list | None = None):
        with self._lock:
            self._require_open()
            return self.connection.execute(sql, params or []).fetchall()

    def close(self):
        with self._lock:
            if not self._closed:
                self.connection.close()
                self._release()

    @staticmethod
    def next_time(db) -> datetime:
        last = db.execute("""SELECT epoch_us(max(recorded_at)) FROM (
            SELECT recorded_at FROM dataset_revisions
            UNION ALL SELECT recorded_at FROM knowledge_versions
        )""").fetchone()[0]
        current = datetime.now(UTC)
        if last is None:
            return current
        previous = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=last)
        return max(current, previous + timedelta(microseconds=1))
