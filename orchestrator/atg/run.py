"""`atg run`: run the suite, rerun failures to tell flaky from consistent, and classify every failure."""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from atg.agent import Agent
from atg.build import Build
from atg.fix import FixCase, FixReport, fix
from atg.results import ConfigFailure, DiagnosisError, RunResults, TestRun, parse_diagnosis
from atg.repository import ScenarioRecord, SqliteRepository
from atg.progress import NO_PROGRESS, Progress
from atg import toolchain

RERUNS = 3
MAX_MESSAGE = 2500
ENVIRONMENT_EXCEPTIONS = (
    "ConnectException", "UnknownHostException", "SocketTimeoutException", "ConnectTimeoutException",
    "NoRouteToHostException", "HttpHostConnectException", "SSLException", "SSLHandshakeException",
)
ENVIRONMENT_STATUSES = (502, 503, 504)
_STATUS_MISMATCH = re.compile(r"Expected: (\d{3}), actual: (\d{3})")

Selection = dict[tuple[str, str], list[int]]
"""(test class, method) -> invocation positions to run."""


class TestRunner(Protocol):
    def run_all(self, project: Path) -> RunResults: ...

    def rerun(self, project: Path, selection: Selection) -> RunResults:
        """Run only the selected invocations; results number them 0.. in selection order."""
        ...


class Diagnoser(Protocol):
    def diagnose(self, project: Path, tag: str, prompt: str) -> tuple[str, float]:
        """Return the session's answer and its cost in USD."""
        ...


@dataclass(frozen=True)
class Fixing:
    """What `run` needs to fix test bugs and flaky tests after diagnosing them."""
    agent: Agent
    build: Build
    system_prompt: str
    core: list[Path]
    """Template files the session may not change."""


@dataclass
class RunReport:
    run_id: int
    total: int
    passed: int
    diagnoses: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Scenario ID -> (class, reason) for every scenario with a failing test run."""
    untracked_failures: list[str] = field(default_factory=list)
    """`Class#method` of failing tests without a scenario ID."""
    cost_usd: float = 0.0
    fix: FixReport | None = None

    @property
    def ok(self) -> bool:
        return self.passed == self.total and not self.diagnoses and not self.untracked_failures


@dataclass
class _Case:
    """One failing scenario: every failing test run's attempts."""
    scenario: ScenarioRecord | None
    scenario_id: str
    histories: list[list[TestRun]]


def run(repo: SqliteRepository, project: Path, runner: TestRunner, diagnoser: Diagnoser,
        fixing: Fixing | None = None, progress: Progress = NO_PROGRESS) -> RunReport:
    project = Path(project)
    run_id = repo.start_run(str(project.resolve()), _git_commit(project))
    progress.event("tests_started", step="run", run_id=run_id)
    first = runner.run_all(project)
    repo.add_results(run_id, 1, first.tests)
    repo.add_exchanges(run_id, first.exchanges)
    report = RunReport(run_id=run_id, total=len(first.tests),
                       passed=sum(t.status == "PASS" for t in first.tests))
    progress.event("tests_finished", step="run", total=report.total, passed=report.passed)

    failing = [t for t in first.tests if t.status != "PASS"]
    if not failing:
        return report

    histories = {_key(t): [t] for t in failing}
    selection: Selection = {}
    for test in failing:
        selection.setdefault((test.test_class, test.method), []).append(test.invocation)
    for positions in selection.values():
        positions.sort()
    for attempt in range(2, RERUNS + 2):
        progress.check()
        progress.event("rerun_started", step="run", attempt=attempt, of=RERUNS + 1, tests=len(failing))
        mapped = _map_back(runner.rerun(project, selection), selection)
        repo.add_results(run_id, attempt, mapped)
        for test in mapped:
            histories.setdefault(_key(test), []).append(test)

    scenarios = {s.id: s for s in repo.scenarios()}
    cases: dict[str, _Case] = {}
    for test in failing:
        if test.scenario_id is None:
            report.untracked_failures.append(f"{test.test_class}#{test.method}")
            continue
        case = cases.setdefault(test.scenario_id, _Case(scenarios.get(test.scenario_id), test.scenario_id, []))
        case.histories.append(histories[_key(test)])

    to_agent: list[_Case] = []
    blocked: list[_Case] = []
    for case in cases.values():
        class_, reason = _classify(case)
        if class_ is None:
            to_agent.append(case)
        elif class_ == "blocked":
            blocked.append(case)
        else:
            report.diagnoses[case.scenario_id] = (class_, reason)

    setups = _setup_cases(blocked, first.config_failures)
    progress.check()
    answers, report.cost_usd = _diagnose(repo, project, diagnoser, to_agent, setups, progress)
    for case in to_agent:
        report.diagnoses[case.scenario_id] = answers.get(
            case.scenario_id, ("undiagnosed", "the diagnosis session did not classify this scenario"))
    for setup_id, (failure, blocked_cases) in setups.items():
        setup_class, setup_reason = answers.get(setup_id, ("undiagnosed", _first_line(failure.message)))
        for case in blocked_cases:
            report.diagnoses[case.scenario_id] = (
                "blocked", f"setup {_short(failure.test_class)}#{failure.method} failed ({setup_class}): {setup_reason}")
    for case in blocked:
        report.diagnoses.setdefault(case.scenario_id, ("blocked", "skipped; no failed setup method was reported"))

    for scenario_id, (class_, reason) in report.diagnoses.items():
        repo.add_diagnosis(run_id, scenario_id, class_, reason)
    report.untracked_failures = sorted(set(report.untracked_failures))

    progress.event("diagnosed", step="run",
                   classes={c: sum(1 for k, _ in report.diagnoses.values() if k == c)
                            for c in {k for k, _ in report.diagnoses.values()}})
    if fixing is not None:
        progress.check()
        fix_cases = _fix_cases(repo, cases, report.diagnoses, setups, answers)
        definitions = {k: e.definition for k in {key for c in fix_cases for key in c.endpoint_keys}
                       if (e := repo.endpoint(k)) is not None}
        report.fix = fix(project, fix_cases, first, runner, fixing.agent, fixing.build, fixing.system_prompt,
                         fixing.core, definitions, progress)
        classes = {case.id: case.class_ for case in fix_cases}
        for case_id, (outcome, detail) in report.fix.outcomes.items():
            repo.add_fix(run_id, case_id, classes[case_id], outcome, detail)
    return report


def _fix_cases(repo, cases: dict[str, _Case], diagnoses: dict[str, tuple[str, str]],
               setups: dict[str, tuple[ConfigFailure, list[_Case]]],
               answers: dict[str, tuple[str, str]]) -> list[FixCase]:
    """Test bugs, flaky scenarios and setup methods diagnosed as test bugs."""
    fix_cases = []
    for scenario_id, case in cases.items():
        class_, reason = diagnoses.get(scenario_id, ("", ""))
        if class_ in ("test-bug", "flaky"):
            keys = [case.scenario.endpoint_key] if case.scenario is not None else []
            fix_cases.append(FixCase(scenario_id, class_, reason, _tag(repo, case), case.histories[0][0].test_class,
                                     [scenario_id], "\n".join(_case_lines(case)), keys))
    for setup_id, (failure, blocked_cases) in setups.items():
        class_, reason = answers.get(setup_id, ("", ""))
        if class_ == "test-bug":
            keys = list(dict.fromkeys(c.scenario.endpoint_key for c in blocked_cases if c.scenario is not None))
            fix_cases.append(FixCase(setup_id, "test-bug", reason, _tag(repo, blocked_cases[0]), failure.test_class,
                                     [c.scenario_id for c in blocked_cases],
                                     "\n".join(_setup_lines(failure, blocked_cases)), keys))
    return fix_cases


# --- classification without the agent ---------------------------------------------

def _classify(case: _Case) -> tuple[str | None, str]:
    """Deterministic class of a failing scenario, or (None, "") when the agent has to decide."""
    kinds = [_classify_history(history, case.scenario) for history in case.histories]
    for wanted in ("flaky", "environment"):
        for kind, history in zip(kinds, case.histories):
            if kind == wanted:
                return kind, _reason(kind, history, case.scenario)
    if None in kinds:
        return None, ""
    for wanted in ("blocked", "spec-mismatch"):
        for kind, history in zip(kinds, case.histories):
            if kind == wanted:
                return kind, _reason(kind, history, case.scenario)
    return None, ""


def _classify_history(attempts: list[TestRun], scenario: ScenarioRecord | None) -> str | None:
    if any(a.status == "PASS" for a in attempts):
        return "flaky"
    if all(a.status == "SKIP" for a in attempts):
        return "blocked"
    failures = [a for a in attempts if a.status == "FAIL"]
    if all(_is_environment(a) for a in failures):
        return "environment"
    if scenario is not None and scenario.assumed and all(_same_status_family(a) for a in failures):
        return "spec-mismatch"
    return None


def _reason(kind: str, attempts: list[TestRun], scenario: ScenarioRecord | None) -> str:
    test = attempts[0]
    where = f"{_short(test.test_class)}#{test.method} run {test.invocation}"
    if kind == "flaky":
        outcomes = "".join("P" if a.status == "PASS" else "F" for a in attempts)
        return f"{where} passed on some attempts and failed on others ({outcomes})"
    if kind == "environment":
        failed = next(a for a in attempts if a.status == "FAIL")
        return f"{where}: {_first_line(failed.message) or failed.exception}"
    if kind == "spec-mismatch":
        expected, actual = _status_mismatch(attempts[0])
        return f"expected {expected} was assumed (not documented in the spec); the API answered {actual}"
    return ""


def _is_environment(test: TestRun) -> bool:
    if any(test.exception.endswith(name) or name in test.message for name in ENVIRONMENT_EXCEPTIONS):
        return True
    mismatch = _status_mismatch(test)
    return mismatch is not None and mismatch[1] in ENVIRONMENT_STATUSES


def _same_status_family(test: TestRun) -> bool:
    """A status mismatch within one family (400 vs 404): the assumption was wrong, not the API."""
    mismatch = _status_mismatch(test)
    return mismatch is not None and mismatch[0] // 100 == mismatch[1] // 100


def _status_mismatch(test: TestRun) -> tuple[int, int] | None:
    match = _STATUS_MISMATCH.search(test.message)
    return (int(match.group(1)), int(match.group(2))) if match else None


# --- diagnosis by the agent ----------------------------------------------------------

def _setup_cases(blocked: list[_Case], config_failures: list[ConfigFailure]) -> dict[str, tuple[ConfigFailure, list[_Case]]]:
    by_class: dict[str, list[ConfigFailure]] = {}
    for failure in config_failures:
        by_class.setdefault(failure.test_class, []).append(failure)
    setups: dict[str, tuple[ConfigFailure, list[_Case]]] = {}
    for case in blocked:
        test_class = case.histories[0][0].test_class
        for failure in by_class.get(test_class, [])[:1]:
            existing = next((sid for sid, (f, _) in setups.items() if f == failure), None)
            setup_id = existing or f"SETUP-{len(setups) + 1}"
            setups.setdefault(setup_id, (failure, []))[1].append(case)
    return setups


def _diagnose(repo, project, diagnoser, cases, setups,
              progress: Progress = NO_PROGRESS) -> tuple[dict[str, tuple[str, str]], float]:
    by_tag: dict[str, tuple[list[_Case], list[str]]] = {}
    for case in cases:
        by_tag.setdefault(_tag(repo, case), ([], []))[0].append(case)
    for setup_id, (_, blocked_cases) in setups.items():
        by_tag.setdefault(_tag(repo, blocked_cases[0]), ([], []))[1].append(setup_id)

    answers: dict[str, tuple[str, str]] = {}
    cost = 0.0
    for tag, (tag_cases, setup_ids) in sorted(by_tag.items()):
        progress.check()
        progress.event("tag_started", step="diagnose", tag=tag, cases=len(tag_cases) + len(setup_ids))
        prompt = diagnosis_input(repo, project, tag, tag_cases, {s: setups[s] for s in setup_ids})
        text, session_cost = diagnoser.diagnose(project, tag, prompt)
        cost += session_cost
        progress.event("tag_finished", step="diagnose", tag=tag, cost_usd=session_cost)
        try:
            answers.update(parse_diagnosis(text))
        except DiagnosisError:
            continue
    return answers, cost


def diagnosis_input(repo: SqliteRepository, project: Path, tag: str, cases: list[_Case],
                    setups: dict[str, tuple[ConfigFailure, list[_Case]]]) -> str:
    lines = ["# Failure diagnosis input", "",
             f"- **Project root:** `{project.resolve()}`",
             f"- **Tag:** `{tag}`",
             f"- **Attempts per test run:** {RERUNS + 1} (1 full run + {RERUNS} reruns); every failure below "
             "failed on all of them.", ""]
    endpoint_keys: list[str] = []
    for case in cases:
        lines += [f"## {case.scenario_id}", ""] + _case_lines(case) + [""]
        if case.scenario is not None and case.scenario.endpoint_key not in endpoint_keys:
            endpoint_keys.append(case.scenario.endpoint_key)
    for setup_id, (failure, blocked_cases) in setups.items():
        lines += [f"## {setup_id}", ""] + _setup_lines(failure, blocked_cases) + [""]
        for case in blocked_cases:
            if case.scenario is not None and case.scenario.endpoint_key not in endpoint_keys:
                endpoint_keys.append(case.scenario.endpoint_key)
    lines += ["## Endpoint definitions", ""]
    for key in endpoint_keys:
        endpoint = repo.endpoint(key)
        if endpoint is not None:
            lines += [f"### {key}", "", "```json", json.dumps(endpoint.definition, indent=1), "```", ""]
    return "\n".join(lines)


def _case_lines(case: _Case) -> list[str]:
    """The scenario and its failing test runs, one failing attempt each."""
    lines = []
    scenario = case.scenario
    if scenario is not None:
        documented = "assumed, not documented" if scenario.assumed else "documented"
        lines += [f"- **Endpoint:** `{scenario.endpoint_key}`",
                  f"- **Type:** {scenario.type} {scenario.target}".rstrip(),
                  f"- **Intent:** {scenario.intent}",
                  f"- **Expected status:** {scenario.expected_status} ({documented})"]
    for history in case.histories:
        test = next((a for a in history if a.status == "FAIL"), history[0])
        params = f" with params {json.dumps(test.params)}" if test.params else ""
        outcomes = "".join("P" if a.status == "PASS" else "F" if a.status == "FAIL" else "S" for a in history)
        lines += ["", f"### `{test.test_class}#{test.method}` run {test.invocation}{params}", "",
                  f"Attempts: {outcomes}. Exception `{test.exception}`:", "", "```", _trim(test.message), "```"]
    return lines


def _setup_lines(failure: ConfigFailure, blocked_cases: list[_Case]) -> list[str]:
    blocked_ids = ", ".join(c.scenario_id for c in blocked_cases)
    return [f"- **Setup method:** `{failure.test_class}#{failure.method}` failed and blocked {blocked_ids}",
            f"- **Exception:** `{failure.exception}`", "", "```", _trim(failure.message), "```"]


# --- helpers -----------------------------------------------------------------------

def _map_back(results: RunResults, selection: Selection) -> list[TestRun]:
    mapped = []
    for test in results.tests:
        positions = selection.get((test.test_class, test.method))
        if positions and test.invocation < len(positions):
            mapped.append(replace(test, invocation=positions[test.invocation]))
    return mapped


def _key(test: TestRun) -> tuple[str, str, int]:
    return test.test_class, test.method, test.invocation


def _tag(repo: SqliteRepository, case: _Case) -> str:
    if case.scenario is not None:
        endpoint = repo.endpoint(case.scenario.endpoint_key)
        if endpoint is not None:
            return endpoint.tag
    parts = case.histories[0][0].test_class.split(".")
    return parts[-2] if len(parts) >= 2 else "unknown"


def _short(test_class: str) -> str:
    return test_class.rsplit(".", 1)[-1]


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


def _trim(text: str) -> str:
    return text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE] + "\n... (truncated)"


def _git_commit(project: Path) -> str | None:
    completed = subprocess.run([toolchain.command("git"), "rev-parse", "HEAD"], cwd=project, capture_output=True,
                               text=True, env=toolchain.environment())
    return completed.stdout.strip() if completed.returncode == 0 else None
