"""Fix test bugs and flaky tests that `atg run` found, and prove every fix by rerunning.

The agent changes test code; the verdict is the tool's: a case counts as fixed only when its
scenarios pass on every verification rerun, and a tag's change is dropped when it breaks a test
that passed before. Fixes go on a `fix/...` branch, one commit per tag, for a person to review.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from atg.agent import Agent
from atg.build import Build
from atg.generate import MAX_BUILD_OUTPUT, file_hashes, git
from atg.results import RunResults
from atg.progress import NO_PROGRESS, Cancelled, Progress

VERIFY_RERUNS = 3
_ANSWER = re.compile(r"^\s*[-*]?\s*((?:SCN|SETUP)-\d+)\s*:\s*(fixed|not fixed)\s*[-–—:]\s*(.+?)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class FixCase:
    id: str
    """`SCN-n`, or `SETUP-n` for a failed setup method that blocked scenarios."""
    class_: str
    """`test-bug` or `flaky`."""
    reason: str
    """The diagnosis: why the test is wrong, or the pass/fail pattern of a flaky test."""
    tag: str
    test_class: str
    scenario_ids: list[str]
    """Scenarios that must pass for the case to count as fixed."""
    evidence: str
    """Markdown: scenario, failing test runs and their messages, as the diagnosis saw them."""
    endpoint_keys: list[str] = field(default_factory=list)


@dataclass
class FixReport:
    branch: str | None = None
    outcomes: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Case ID -> (`fixed`, `not-fixed` or `rejected`, detail)."""
    skipped: str = ""
    """Why nothing was attempted, e.g. uncommitted changes in the project."""
    cost_usd: float = 0.0


def fixer_prompt(fixer: str, writer: str) -> str:
    """The fixer's instructions plus the test writer's Reference (layout, core, conventions, test data),
    so both sessions follow one set of conventions."""
    start = writer.index("## Reference")
    end = writer.find("\n## ", start + 1)
    return fixer.rstrip() + "\n\n" + (writer[start:end] if end != -1 else writer[start:]).strip() + "\n"


def fix(project: Path, cases: list[FixCase], baseline: RunResults, runner, agent: Agent, build: Build,
        system_prompt: str, core: list[Path], definitions: dict[str, dict],
        progress: Progress = NO_PROGRESS) -> FixReport:
    report = FixReport()
    if not cases:
        return report
    project = Path(project)
    if git(project, "status", "--porcelain").strip():
        report.skipped = "the project has uncommitted changes; commit or stash them, then run again"
        return report

    by_tag: dict[str, list[FixCase]] = {}
    for case in cases:
        by_tag.setdefault(case.tag, []).append(case)
    report.branch = f"fix/{datetime.now():%Y%m%d-%H%M%S}-{'-'.join(sorted(by_tag))}"
    git(project, "checkout", "-b", report.branch)

    for tag, tag_cases in sorted(by_tag.items()):
        progress.check()
        progress.event("tag_started", step="fix", tag=tag, cases=len(tag_cases))
        try:
            outcomes, cost = _fix_tag(project, tag, tag_cases, baseline, runner, agent, build, system_prompt,
                                      core, definitions)
        except Cancelled:
            git(project, "reset", "--hard", "HEAD")
            git(project, "clean", "-fd")
            progress.event("tag_discarded", step="fix", tag=tag)
            raise
        progress.event("tag_finished", step="fix", tag=tag, cost_usd=cost,
                       fixed=sum(o == "fixed" for o, _ in outcomes.values()), cases=len(outcomes))
        report.outcomes.update(outcomes)
        report.cost_usd += cost
    return report


def _fix_tag(project, tag, cases, baseline, runner, agent, build, system_prompt, core, definitions):
    core_before = file_hashes(project, core)
    session = agent.start(system_prompt, project)
    answer = session.run(fix_input(project, tag, cases, definitions))
    cost, texts = answer.cost_usd, [answer.text]

    def drop(outcome: str, detail: str):
        git(project, "reset", "--hard", "HEAD")
        git(project, "clean", "-fd")
        return {case.id: (outcome, detail) for case in cases}, cost

    if file_hashes(project, core) != core_before:
        return drop("rejected", "the session changed read-only core files")
    built = build.compile(project)
    if not built.ok:
        retry = session.follow_up("The project does not compile. Fix every error below, run the build again, "
                                  "and end with the answer.\n\n```\n" + built.output[-MAX_BUILD_OUTPUT:] + "\n```")
        cost += retry.cost_usd
        texts.append(retry.text)
        if file_hashes(project, core) != core_before:
            return drop("rejected", "the session changed read-only core files")
        if not build.compile(project).ok:
            return drop("not-fixed", "the project does not compile after the fix")

    classes = {case.test_class for case in cases}
    selection = {(t.test_class, t.method): [] for t in baseline.tests if t.test_class in classes}
    reruns = [runner.rerun(project, selection) for _ in range(VERIFY_RERUNS)]

    fixed_ids = {sid for case in cases for sid in case.scenario_ids}
    broken = _regressions(baseline, reruns, classes, fixed_ids)
    if broken:
        return drop("rejected", "the change broke tests that passed before: " + ", ".join(broken))

    explanations = _explanations(texts)
    outcomes = {}
    for case in cases:
        runs = [t for rerun in reruns for t in rerun.tests if t.scenario_id in case.scenario_ids]
        setup_failed = any(f.test_class == case.test_class for rerun in reruns for f in rerun.config_failures)
        seen = {t.scenario_id for t in runs}
        if setup_failed and case.id.startswith("SETUP-"):
            outcomes[case.id] = ("not-fixed", "the setup method still fails")
        elif set(case.scenario_ids) - seen:
            outcomes[case.id] = ("not-fixed", "no test reports " + ", ".join(sorted(set(case.scenario_ids) - seen)))
        elif all(t.status == "PASS" for t in runs):
            outcomes[case.id] = ("fixed", explanations.get(case.id, "passed every verification rerun"))
        else:
            failed = next(t for t in runs if t.status != "PASS")
            passes = sum(t.status == "PASS" for t in runs)
            outcomes[case.id] = ("not-fixed", f"{passes}/{len(runs)} verification runs passed; "
                                              f"{_first_line(failed.message) or failed.exception or failed.status}")

    if any(outcome == "fixed" for outcome, _ in outcomes.values()):
        git(project, "add", "-A")
        lines = [f"- {case_id}: {detail}" for case_id, (outcome, detail) in sorted(outcomes.items())
                 if outcome == "fixed"]
        git(project, "commit", "-q", "-m", f"Fix {tag} tests\n\n" + "\n".join(lines))
    else:
        git(project, "reset", "--hard", "HEAD")
        git(project, "clean", "-fd")
    return outcomes, cost


def _regressions(baseline: RunResults, reruns: list[RunResults], classes: set[str], fixed_ids: set[str]) -> list[str]:
    """Methods of the rerun classes that passed every first-run invocation and now fail."""
    passed_before: dict[tuple[str, str], bool] = {}
    for t in baseline.tests:
        if t.test_class in classes and t.scenario_id not in fixed_ids:
            key = (t.test_class, t.method)
            passed_before[key] = passed_before.get(key, True) and t.status == "PASS"
    broken = {f"{_short(t.test_class)}#{t.method}" for rerun in reruns for t in rerun.tests
              if passed_before.get((t.test_class, t.method)) and t.status != "PASS"}
    return sorted(broken)


def _explanations(texts: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for text in texts:
        for line in text.splitlines():
            match = _ANSWER.match(line)
            if match and match.group(2).lower() == "fixed":
                found[match.group(1)] = match.group(3)
    return found


# --- session input -------------------------------------------------------------------

def fix_input(project: Path, tag: str, cases: list[FixCase], definitions: dict[str, dict]) -> str:
    lines = ["# Fix input", "",
             f"- **Project root:** `{Path(project).resolve()}`",
             f"- **Tag:** `{tag}`", ""]
    keys: list[str] = []
    for case in cases:
        lines += [f"## {case.id}: {case.class_}", "", f"- **Diagnosis:** {case.reason}"]
        if case.id.startswith("SETUP-"):
            lines.append(f"- **Blocked scenarios:** {', '.join(case.scenario_ids)}")
        lines += ["", case.evidence.strip(), ""]
        keys += [k for k in case.endpoint_keys if k not in keys]
    lines += ["## Endpoint definitions", ""]
    for key in keys:
        if key in definitions:
            lines += [f"### {key}", "", "```json", json.dumps(definitions[key], indent=1), "```", ""]
    return "\n".join(lines)


def _short(test_class: str) -> str:
    return test_class.rsplit(".", 1)[-1]


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""
