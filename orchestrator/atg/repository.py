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
    reviewed        INTEGER NOT NULL DEFAULT 0,
    UNIQUE (endpoint_key, type, target)
);
CREATE TABLE IF NOT EXISTS runs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    project    TEXT NOT NULL,
    git_commit TEXT
);
CREATE TABLE IF NOT EXISTS results (
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    attempt     INTEGER NOT NULL,
    test_class  TEXT NOT NULL,
    method      TEXT NOT NULL,
    invocation  INTEGER NOT NULL,
    scenario_id TEXT,
    status      TEXT NOT NULL,
    params      TEXT NOT NULL,
    exception   TEXT NOT NULL,
    message     TEXT NOT NULL,
    PRIMARY KEY (run_id, attempt, test_class, method, invocation)
);
CREATE TABLE IF NOT EXISTS exchanges (
    run_id     INTEGER NOT NULL REFERENCES runs(id),
    seq        INTEGER NOT NULL,
    test       TEXT,
    invocation INTEGER NOT NULL,
    phase      TEXT NOT NULL,
    data       TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS exchanges_by_test ON exchanges (run_id, test, invocation);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notes (
    tag        TEXT NOT NULL,
    kind       TEXT NOT NULL,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_plans (
    endpoint_key TEXT PRIMARY KEY,
    hash         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dependencies (
    endpoint_key TEXT NOT NULL,
    field        TEXT NOT NULL,
    producer_key TEXT NOT NULL,
    origin       TEXT NOT NULL,
    PRIMARY KEY (endpoint_key, field, origin)
);
CREATE TABLE IF NOT EXISTS role_permissions (
    role         TEXT NOT NULL,
    endpoint_key TEXT NOT NULL,
    allowed      INTEGER NOT NULL,
    reason       TEXT NOT NULL,
    confirmed    INTEGER NOT NULL,
    PRIMARY KEY (role, endpoint_key)
);
CREATE TABLE IF NOT EXISTS fixes (
    run_id  INTEGER NOT NULL REFERENCES runs(id),
    case_id TEXT NOT NULL,
    class   TEXT NOT NULL,
    outcome TEXT NOT NULL,
    detail  TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id)
);
CREATE TABLE IF NOT EXISTS diagnoses (
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    scenario_id TEXT NOT NULL,
    class       TEXT NOT NULL,
    reason      TEXT NOT NULL,
    PRIMARY KEY (run_id, scenario_id)
);
CREATE TABLE IF NOT EXISTS ai_usage (
    at       TEXT NOT NULL,
    step     TEXT NOT NULL,
    tag      TEXT NOT NULL,
    cost_usd REAL NOT NULL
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
    """`planned`, `implemented`, `retired` (the spec or the agent no longer supports it)
    or `excluded` (a person dropped it in review)."""
    implemented_by: str | None = None
    """`TestClass#method` that implements the scenario."""
    reviewed: bool = False
    """A person set its status and intent in review; re-planning leaves them as they are."""


@dataclass(frozen=True)
class ResultRecord:
    run_id: int
    attempt: int
    """1 = the full run, 2-4 = diagnostic reruns."""
    test_class: str
    method: str
    invocation: int
    scenario_id: str | None
    status: str
    params: list[str]
    exception: str
    message: str


@dataclass(frozen=True)
class DiagnosisRecord:
    run_id: int
    scenario_id: str
    class_: str
    """test-bug, api-bug, spec-mismatch, environment, flaky, blocked or undiagnosed."""
    reason: str


@dataclass(frozen=True)
class FixRecord:
    run_id: int
    case_id: str
    """`SCN-n`, or `SETUP-n` for a setup method that blocked scenarios."""
    class_: str
    """`test-bug` or `flaky`."""
    outcome: str
    """`fixed` (passed every verification rerun), `not-fixed` or `rejected` (the change was dropped)."""
    detail: str


@dataclass(frozen=True)
class NoteRecord:
    tag: str
    kind: str
    """`core-request` or `spec-doubt`."""
    text: str
    created_at: str


@dataclass(frozen=True)
class RunRecord:
    id: int
    started_at: str
    project: str
    git_commit: str | None


@dataclass(frozen=True)
class DependencyRecord:
    endpoint_key: str
    field: str
    """The request field or parameter whose value another endpoint produces, e.g. `petId`."""
    producer_key: str
    origin: str
    """`derived` by the naming rule, or `agent` when proposed during planning; agent rows win."""


@dataclass(frozen=True)
class PermissionRecord:
    role: str
    endpoint_key: str
    allowed: bool
    reason: str
    confirmed: bool
    """Proposed by the agent until a person confirms it in `atg plan --review`."""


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
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(scenarios)")}
        if "reviewed" not in columns:
            self._db.execute("ALTER TABLE scenarios ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0")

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
                "INSERT INTO scenarios VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', NULL, 0)",
                (scenario_id, endpoint_key, type_, target, expected_status, int(assumed), intent, origin),
            )
        return scenario_id

    def update_scenario(self, scenario_id: str, expected_status: int, assumed: bool, intent: str, status: str) -> None:
        """A planning update: it replaces a person's review edits."""
        with self._db:
            self._db.execute(
                "UPDATE scenarios SET expected_status = ?, assumed = ?, intent = ?, status = ?, reviewed = 0 WHERE id = ?",
                (expected_status, int(assumed), intent, status, scenario_id),
            )

    def review_scenario(self, scenario_id: str, expected_status: int, assumed: bool, intent: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE scenarios SET expected_status = ?, assumed = ?, intent = ?, reviewed = 1 WHERE id = ?",
                (expected_status, int(assumed), intent, scenario_id),
            )

    def set_scenario_status(self, scenario_id: str, status: str) -> None:
        with self._db:
            self._db.execute("UPDATE scenarios SET status = ? WHERE id = ?", (status, scenario_id))


    def mark_scenario_implemented(self, scenario_id: str, test_ref: str) -> None:
        with self._db:
            self._db.execute("UPDATE scenarios SET status = 'implemented', implemented_by = ? WHERE id = ?",
                             (test_ref, scenario_id))


    # --- agent planning --------------------------------------------------

    def agent_planned_hash(self, endpoint_key: str) -> str | None:
        """The endpoint definition hash the planning agent last saw."""
        row = self._db.execute("SELECT hash FROM agent_plans WHERE endpoint_key = ?", (endpoint_key,)).fetchone()
        return row["hash"] if row else None

    def add_ai_usage(self, step: str, tag: str, cost_usd: float, at: str) -> None:
        with self._db:
            self._db.execute("INSERT INTO ai_usage VALUES (?, ?, ?, ?)", (at, step, tag, cost_usd))

    def ai_usage(self) -> dict[str, float]:
        """AI cost per step (plan, generate, diagnose, fix) over the project's life, in USD."""
        rows = self._db.execute("SELECT step, SUM(cost_usd) FROM ai_usage GROUP BY step").fetchall()
        return {row[0]: round(row[1], 4) for row in rows}

    def agent_planned_count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM agent_plans").fetchone()[0]

    def set_agent_planned(self, endpoint_key: str, hash_: str) -> None:
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO agent_plans VALUES (?, ?)", (endpoint_key, hash_))

    def dependencies(self) -> list[DependencyRecord]:
        """One producer per (endpoint, field): review beats agent beats derived. A review row
        without a producer says that no endpoint produces the field."""
        rows = self._db.execute(
            "SELECT * FROM dependencies ORDER BY endpoint_key, field, "
            "CASE origin WHEN 'derived' THEN 0 WHEN 'agent' THEN 1 ELSE 2 END").fetchall()
        chosen = {(r["endpoint_key"], r["field"]): DependencyRecord(
            r["endpoint_key"], r["field"], r["producer_key"], r["origin"]) for r in rows}
        return [d for d in chosen.values() if d.producer_key]

    def replace_dependencies(self, origin: str, endpoint_keys: list[str],
                             dependencies: list[tuple[str, str, str]]) -> None:
        """Replace the `origin` rows of these endpoints with (endpoint, field, producer) triples."""
        with self._db:
            self._db.executemany("DELETE FROM dependencies WHERE origin = ? AND endpoint_key = ?",
                                 [(origin, key) for key in endpoint_keys])
            self._db.executemany("INSERT OR REPLACE INTO dependencies VALUES (?, ?, ?, ?)",
                                 [(e, f, p, origin) for e, f, p in dependencies])

    def permissions(self) -> list[PermissionRecord]:
        rows = self._db.execute("SELECT * FROM role_permissions ORDER BY endpoint_key, role").fetchall()
        return [PermissionRecord(r["role"], r["endpoint_key"], bool(r["allowed"]), r["reason"], bool(r["confirmed"]))
                for r in rows]

    def propose_permissions(self, endpoint_keys: list[str], proposals: list[tuple[str, str, bool, str]]) -> None:
        """Replace the unconfirmed cells of these endpoints with (role, endpoint, allowed, reason);
        confirmed cells stay as the person left them."""
        with self._db:
            self._db.executemany("DELETE FROM role_permissions WHERE confirmed = 0 AND endpoint_key = ?",
                                 [(key,) for key in endpoint_keys])
            self._db.executemany("INSERT OR IGNORE INTO role_permissions VALUES (?, ?, ?, ?, 0)",
                                 [(r, e, int(a), reason) for r, e, a, reason in proposals])

    def confirm_permissions(self, endpoint_keys: list[str], cells: list[tuple[str, str, bool, str]]) -> None:
        """The reviewed matrix of these endpoints: exactly `cells` (role, endpoint, allowed, reason), confirmed."""
        with self._db:
            self._db.executemany("DELETE FROM role_permissions WHERE endpoint_key = ?", [(k,) for k in endpoint_keys])
            self._db.executemany("INSERT INTO role_permissions VALUES (?, ?, ?, ?, 1)",
                                 [(r, e, int(a), reason) for r, e, a, reason in cells])

    def confirm_cells(self, cells: list[tuple[str, str, bool, str]]) -> None:
        """Set and confirm these (role, endpoint, allowed, reason) cells; other cells stay as they are."""
        with self._db:
            self._db.executemany("INSERT OR REPLACE INTO role_permissions VALUES (?, ?, ?, ?, 1)",
                                 [(r, e, int(a), reason) for r, e, a, reason in cells])

    # --- runs ------------------------------------------------------------

    def start_run(self, project: str, git_commit: str | None) -> int:
        with self._db:
            cursor = self._db.execute("INSERT INTO runs (started_at, project, git_commit) VALUES (?, ?, ?)",
                                      (datetime.now(timezone.utc).isoformat(), project, git_commit))
        return cursor.lastrowid

    def add_results(self, run_id: int, attempt: int, tests: list) -> None:
        """Store `atg.results.TestRun`s of one attempt."""
        with self._db:
            self._db.executemany(
                "INSERT INTO results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(run_id, attempt, t.test_class, t.method, t.invocation, t.scenario_id, t.status,
                  json.dumps(t.params), t.exception, t.message) for t in tests],
            )

    def results(self, run_id: int) -> list[ResultRecord]:
        rows = self._db.execute(
            "SELECT * FROM results WHERE run_id = ? ORDER BY test_class, method, invocation, attempt", (run_id,)
        ).fetchall()
        return [ResultRecord(run_id=r["run_id"], attempt=r["attempt"], test_class=r["test_class"],
                             method=r["method"], invocation=r["invocation"], scenario_id=r["scenario_id"],
                             status=r["status"], params=json.loads(r["params"]), exception=r["exception"],
                             message=r["message"]) for r in rows]

    def add_exchanges(self, run_id: int, exchanges: list[dict]) -> None:
        """The HTTP exchanges of a run's full first attempt, as the template recorded them."""
        with self._db:
            self._db.executemany("INSERT OR REPLACE INTO exchanges VALUES (?, ?, ?, ?, ?, ?)",
                                 [(run_id, e.get("seq", i), e.get("test"), int(e.get("invocation") or 0),
                                   e.get("phase") or "unknown", json.dumps(e)) for i, e in enumerate(exchanges)])

    def exchanges(self, run_id: int, test: str, invocation: int | None = None) -> list[dict]:
        """A test's exchanges in order; `test` is `pkg.Class#method`, or `pkg.Class` for its class's setup."""
        if "#" in test:
            rows = self._db.execute(
                "SELECT data FROM exchanges WHERE run_id = ? AND test = ? AND (? IS NULL OR invocation = ?) "
                "ORDER BY seq", (run_id, test, invocation, invocation)).fetchall()
        else:
            rows = self._db.execute(
                "SELECT data FROM exchanges WHERE run_id = ? AND phase = 'setup' AND test LIKE ? ORDER BY seq",
                (run_id, test + "#%")).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def add_diagnosis(self, run_id: int, scenario_id: str, class_: str, reason: str) -> None:
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO diagnoses VALUES (?, ?, ?, ?)",
                             (run_id, scenario_id, class_, reason))

    def runs(self) -> list[RunRecord]:
        rows = self._db.execute("SELECT * FROM runs ORDER BY id").fetchall()
        return [RunRecord(r["id"], r["started_at"], r["project"], r["git_commit"]) for r in rows]

    # --- settings --------------------------------------------------------

    def setting(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))

    # --- agent notes -----------------------------------------------------

    def replace_notes(self, tag: str, core_requests: list[str], spec_doubts: list[str]) -> None:
        """The tag's latest session decides its open notes."""
        now = datetime.now(timezone.utc).isoformat()
        with self._db:
            self._db.execute("DELETE FROM notes WHERE tag = ?", (tag,))
            self._db.executemany("INSERT INTO notes VALUES (?, ?, ?, ?)",
                                 [(tag, "core-request", text, now) for text in core_requests]
                                 + [(tag, "spec-doubt", text, now) for text in spec_doubts])

    def notes(self) -> list[NoteRecord]:
        rows = self._db.execute("SELECT * FROM notes ORDER BY tag, kind, rowid").fetchall()
        return [NoteRecord(r["tag"], r["kind"], r["text"], r["created_at"]) for r in rows]

    def add_fix(self, run_id: int, case_id: str, class_: str, outcome: str, detail: str) -> None:
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO fixes VALUES (?, ?, ?, ?, ?)",
                             (run_id, case_id, class_, outcome, detail))

    def fixes(self, run_id: int) -> list[FixRecord]:
        rows = self._db.execute("SELECT * FROM fixes WHERE run_id = ? ORDER BY rowid", (run_id,)).fetchall()
        return [FixRecord(r["run_id"], r["case_id"], r["class"], r["outcome"], r["detail"]) for r in rows]

    def diagnoses(self, run_id: int) -> list[DiagnosisRecord]:
        rows = self._db.execute("SELECT * FROM diagnoses WHERE run_id = ?", (run_id,)).fetchall()
        records = [DiagnosisRecord(r["run_id"], r["scenario_id"], r["class"], r["reason"]) for r in rows]
        return sorted(records, key=lambda d: int(d.scenario_id.removeprefix("SCN-")))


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
        reviewed=bool(row["reviewed"]),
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
