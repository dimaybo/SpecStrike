"""Persistence for spec snapshots and endpoint tracking.

The rest of the tool talks to storage only through `SqliteRepository`'s public methods,
so another backend (Postgres) can replace it behind the same interface.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atg.spec import Endpoint

_SCHEMA = """
CREATE TABLE IF NOT EXISTS spec_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshot_endpoints (
    snapshot_id INTEGER NOT NULL REFERENCES spec_snapshots(id),
    key         TEXT NOT NULL,
    tag         TEXT NOT NULL,
    hash        TEXT NOT NULL,
    definition  TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, key)
);
CREATE TABLE IF NOT EXISTS endpoints (
    key            TEXT PRIMARY KEY,
    tag            TEXT NOT NULL,
    hash           TEXT NOT NULL,
    definition     TEXT NOT NULL,
    status         TEXT NOT NULL,
    generated_hash TEXT,
    rename_of      TEXT
);
"""


@dataclass(frozen=True)
class EndpointRecord:
    key: str
    tag: str
    hash: str
    definition: dict[str, Any]
    status: str
    generated_hash: str | None
    rename_of: str | None


class SqliteRepository:
    def __init__(self, path: str | Path) -> None:
        self._db = sqlite3.connect(str(path))
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    # --- snapshots -------------------------------------------------------

    def save_snapshot(self, source: str, endpoints: list[Endpoint]) -> int:
        with self._db:
            cursor = self._db.execute(
                "INSERT INTO spec_snapshots (source, fetched_at) VALUES (?, ?)",
                (source, datetime.now(timezone.utc).isoformat()),
            )
            snapshot_id = cursor.lastrowid
            self._db.executemany(
                "INSERT INTO snapshot_endpoints (snapshot_id, key, tag, hash, definition) VALUES (?, ?, ?, ?, ?)",
                [(snapshot_id, e.key, e.tag, e.hash, json.dumps(e.definition)) for e in endpoints],
            )
        return snapshot_id

    # --- endpoints -------------------------------------------------------

    def endpoints(self) -> list[EndpointRecord]:
        rows = self._db.execute("SELECT * FROM endpoints ORDER BY key").fetchall()
        return [_record(row) for row in rows]

    def endpoint(self, key: str) -> EndpointRecord | None:
        row = self._db.execute("SELECT * FROM endpoints WHERE key = ?", (key,)).fetchone()
        return _record(row) if row else None

    def upsert_endpoint(self, endpoint: Endpoint, status: str, rename_of: str | None = None) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT INTO endpoints (key, tag, hash, definition, status, rename_of)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (key) DO UPDATE SET
                    tag = excluded.tag, hash = excluded.hash, definition = excluded.definition,
                    status = excluded.status, rename_of = excluded.rename_of
                """,
                (endpoint.key, endpoint.tag, endpoint.hash, json.dumps(endpoint.definition), status, rename_of),
            )

    def set_status(self, key: str, status: str) -> None:
        with self._db:
            self._db.execute("UPDATE endpoints SET status = ? WHERE key = ?", (status, key))

    def mark_generated(self, key: str) -> None:
        """Tests now exist for the endpoint's current definition."""
        with self._db:
            self._db.execute(
                "UPDATE endpoints SET status = 'generated', generated_hash = hash, rename_of = NULL WHERE key = ?",
                (key,),
            )


def _record(row: sqlite3.Row) -> EndpointRecord:
    return EndpointRecord(
        key=row["key"],
        tag=row["tag"],
        hash=row["hash"],
        definition=json.loads(row["definition"]),
        status=row["status"],
        generated_hash=row["generated_hash"],
        rename_of=row["rename_of"],
    )
