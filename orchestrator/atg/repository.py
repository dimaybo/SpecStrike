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
CREATE TABLE IF NOT EXISTS scenarios (
    id              TEXT PRIMARY KEY,
    endpoint_key    TEXT NOT NULL,
    type            TEXT NOT NULL,
    target          TEXT NOT NULL,
    expected_status INTEGER NOT NULL,
    assumed         INTEGER NOT NULL,
    intent          TEXT NOT NULL,
    origin          TEXT NOT NULL,
    status          TEXT NOT NULL,
    implemented_by  TEXT,
    UNIQUE (endpoint_key, type, target)
);
"""


@dataclass(frozen=True)
class ScenarioRecord:
    id: str
    endpoint_key: str
    type: str
    target: str
    expected_status: int
    assumed: bool
    intent: str
    origin: str
    """`derived` from the spec by rules, or `agent` when proposed during planning."""
    status: str
    """`planned`, `implemented` or `retired`."""
    implemented_by: str | None = None
    """`TestClass#method` that implements the scenario."""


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


    # --- scenarios -------------------------------------------------------

    def scenarios(self, endpoint_key: str | None = None) -> list[ScenarioRecord]:
        query, args = "SELECT * FROM scenarios", ()
        if endpoint_key is not None:
            query, args = query + " WHERE endpoint_key = ?", (endpoint_key,)
        rows = self._db.execute(query, args).fetchall()
        records = [_scenario(row) for row in rows]
        return sorted(records, key=lambda s: int(s.id.removeprefix("SCN-")))

    def add_scenario(self, endpoint_key: str, type_: str, target: str, expected_status: int,
                     assumed: bool, intent: str, origin: str) -> str:
        """Store a new planned scenario and return its ID (`SCN-<n>`, never reused)."""
        with self._db:
            (highest,) = self._db.execute(
                "SELECT COALESCE(MAX(CAST(SUBSTR(id, 5) AS INTEGER)), 0) FROM scenarios"
            ).fetchone()
            scenario_id = f"SCN-{highest + 1}"
            self._db.execute(
                "INSERT INTO scenarios VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', NULL)",
                (scenario_id, endpoint_key, type_, target, expected_status, int(assumed), intent, origin),
            )
        return scenario_id

    def update_scenario(self, scenario_id: str, expected_status: int, assumed: bool, intent: str, status: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE scenarios SET expected_status = ?, assumed = ?, intent = ?, status = ? WHERE id = ?",
                (expected_status, int(assumed), intent, status, scenario_id),
            )


    def mark_scenario_implemented(self, scenario_id: str, test_ref: str) -> None:
        with self._db:
            self._db.execute("UPDATE scenarios SET status = 'implemented', implemented_by = ? WHERE id = ?",
                             (test_ref, scenario_id))


def _scenario(row: sqlite3.Row) -> ScenarioRecord:
    return ScenarioRecord(
        id=row["id"],
        endpoint_key=row["endpoint_key"],
        type=row["type"],
        target=row["target"],
        expected_status=row["expected_status"],
        assumed=bool(row["assumed"]),
        intent=row["intent"],
        origin=row["origin"],
        status=row["status"],
        implemented_by=row["implemented_by"],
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
