"""`atg report`: coverage, the last run's failures, spec drift and open agent notes."""
from __future__ import annotations

from dataclasses import dataclass, field

from atg.repository import FixRecord, NoteRecord, SqliteRepository

DRIFT_STATUSES = ("new", "stale", "removed")
CLASS_ORDER = ("test-bug", "flaky", "api-bug", "spec-mismatch", "environment", "blocked", "undiagnosed")


@dataclass(frozen=True)
class Coverage:
    tag: str
    endpoints: int
    automated: int
    """Endpoints with at least one implemented scenario, whatever their test results."""
    scenarios: int
    implemented: int


@dataclass
class RunSummary:
    id: int
    started_at: str
    git_commit: str | None
    previous_id: int | None
    total: int
    passed: int
    failures: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    """Class -> [(scenario ID, reason)]."""
    newly_failing: list[str] = field(default_factory=list)
    newly_passing: list[str] = field(default_factory=list)
    fixes: list[FixRecord] = field(default_factory=list)
    """The agent's fixes of test bugs and flaky tests after this run, each proven by reruns or not."""


@dataclass
class Report:
    coverage: list[Coverage]
    total: Coverage
    by_type: dict[str, tuple[int, int]]
    """Scenario type -> (implemented, scenarios)."""
    run: RunSummary | None
    drift: dict[str, list[str]]
    possible_renames: list[tuple[str, str]]
    notes: list[NoteRecord]


def build_report(repo: SqliteRepository, run_id: int | None = None) -> Report:
    endpoints = [e for e in repo.endpoints() if e.status != "removed"]
    tag_of = {e.key: e.tag for e in endpoints}
    scenarios = [s for s in repo.scenarios() if s.status not in ("retired", "excluded") and s.endpoint_key in tag_of]

    per_tag: dict[str, list[int]] = {}
    for endpoint in endpoints:
        per_tag.setdefault(endpoint.tag, [0, 0, 0, 0])[0] += 1
    automated_keys = {s.endpoint_key for s in scenarios if s.status == "implemented"}
    for key in automated_keys:
        per_tag[tag_of[key]][1] += 1
    by_type: dict[str, list[int]] = {}
    for s in scenarios:
        counts = per_tag[tag_of[s.endpoint_key]]
        counts[2] += 1
        by_type.setdefault(s.type, [0, 0])[1] += 1
        if s.status == "implemented":
            counts[3] += 1
            by_type[s.type][0] += 1
    coverage = [Coverage(tag, *counts) for tag, counts in sorted(per_tag.items())]
    total = Coverage("total", *(sum(getattr(c, f) for c in coverage)
                                for f in ("endpoints", "automated", "scenarios", "implemented")))

    drift = {status: sorted(e.key for e in repo.endpoints() if e.status == status) for status in DRIFT_STATUSES}
    renames = sorted((e.rename_of, e.key) for e in repo.endpoints() if e.rename_of)
    return Report(
        coverage=coverage,
        total=total,
        by_type={t: (i, n) for t, (i, n) in sorted(by_type.items())},
        run=_run_summary(repo, run_id),
        drift={status: keys for status, keys in drift.items() if keys},
        possible_renames=renames,
        notes=repo.notes(),
    )


def _run_summary(repo: SqliteRepository, run_id: int | None) -> RunSummary | None:
    runs = repo.runs()
    if not runs:
        return None
    index = len(runs) - 1 if run_id is None else next(i for i, r in enumerate(runs) if r.id == run_id)
    run, previous = runs[index], (runs[index - 1] if index > 0 else None)

    first_attempt = [r for r in repo.results(run.id) if r.attempt == 1]
    diagnoses = repo.diagnoses(run.id)
    summary = RunSummary(id=run.id, started_at=run.started_at, git_commit=run.git_commit,
                         previous_id=previous.id if previous else None,
                         total=len(first_attempt), passed=sum(r.status == "PASS" for r in first_attempt),
                         fixes=repo.fixes(run.id))
    for d in diagnoses:
        summary.failures.setdefault(d.class_, []).append((d.scenario_id, d.reason))
    summary.failures = {c: summary.failures[c] for c in CLASS_ORDER if c in summary.failures} | {
        c: v for c, v in summary.failures.items() if c not in CLASS_ORDER}

    if previous is not None:
        failing_now = {d.scenario_id for d in diagnoses}
        failing_before = {d.scenario_id for d in repo.diagnoses(previous.id)}
        ran_now = {r.scenario_id for r in first_attempt if r.scenario_id}
        summary.newly_failing = _by_id(failing_now - failing_before)
        summary.newly_passing = _by_id((failing_before - failing_now) & ran_now)
    return summary


def _by_id(ids: set[str]) -> list[str]:
    return sorted(ids, key=lambda s: int(s.removeprefix("SCN-")))


# --- markdown ------------------------------------------------------------------------

def render_markdown(report: Report) -> str:
    lines = ["# API test report", "", "## Coverage", "",
             "| Tag | Automated endpoints | Implemented scenarios |", "| --- | --- | --- |"]
    for c in report.coverage:
        lines.append(f"| {c.tag} | {_ratio(c.automated, c.endpoints)} | {_ratio(c.implemented, c.scenarios)} |")
    t = report.total
    lines.append(f"| **Total** | {_ratio(t.automated, t.endpoints)} | {_ratio(t.implemented, t.scenarios)} |")
    lines += ["", "| Scenario type | Implemented |", "| --- | --- |"]
    lines += [f"| {type_} | {_ratio(i, n)} |" for type_, (i, n) in report.by_type.items()]

    run = report.run
    if run is not None:
        commit = f", commit `{run.git_commit[:8]}`" if run.git_commit else ""
        lines += ["", "## Last run", "",
                  f"Run {run.id} ({run.started_at[:16].replace('T', ' ')} UTC{commit}): "
                  f"{run.passed}/{run.total} test runs passed on the first attempt."]
        for class_, entries in run.failures.items():
            lines += ["", f"### {class_} ({len(entries)})", ""]
            lines += [f"- {scenario_id}: {reason}" for scenario_id, reason in entries]
        if run.fixes:
            fixed = [f for f in run.fixes if f.outcome == "fixed"]
            counts = ", ".join(f"{sum(f.class_ == c for f in fixed)}/{sum(f.class_ == c for f in run.fixes)} {c}"
                               for c in ("test-bug", "flaky") if any(f.class_ == c for f in run.fixes))
            lines += ["", f"### Fixes ({counts} fixed)", "",
                      "Fixed means the scenario passed every verification rerun; fixes are on a `fix/...` "
                      "branch for review.", ""]
            lines += [f"- {f.case_id} ({f.class_}): **{f.outcome}**, {f.detail}" for f in run.fixes]
        if run.previous_id is not None and (run.newly_failing or run.newly_passing):
            lines += ["", f"Since run {run.previous_id}:"]
            if run.newly_failing:
                lines.append(f"- newly failing: {', '.join(run.newly_failing)}")
            if run.newly_passing:
                lines.append(f"- newly passing: {', '.join(run.newly_passing)}")

    if report.drift or report.possible_renames:
        lines += ["", "## Spec drift", "", "Endpoints whose tests are missing or out of date:", ""]
        for status, keys in report.drift.items():
            lines += [f"- **{status}** ({len(keys)}): " + ", ".join(f"`{k}`" for k in keys)]
        lines += [f"- possible rename: `{old}` -> `{new}`" for old, new in report.possible_renames]

    if report.notes:
        lines += ["", "## Open agent notes", "", "| Tag | Kind | Note |", "| --- | --- | --- |"]
        lines += [f"| {n.tag} | {n.kind} | {n.text.replace('|', '/')} |" for n in report.notes]
    return "\n".join(lines) + "\n"


def _ratio(part: int, whole: int) -> str:
    return f"{part}/{whole} ({round(100 * part / whole) if whole else 0}%)"
