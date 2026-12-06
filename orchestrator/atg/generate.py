"""`atg generate`: one agent session per tag writes the tests for its planned scenarios."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from atg.agent import Agent
from atg.build import Build
from atg.agent_report import ReportError, parse_report
from atg.repository import DependencyRecord, EndpointRecord, ScenarioRecord, SqliteRepository
from atg.progress import NO_PROGRESS, Cancelled, Progress
from atg import toolchain

MAX_BUILD_OUTPUT = 8000


@dataclass
class TagResult:
    tag: str
    status: str
    """`ok` or `failed`."""
    reason: str = ""
    implemented: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    core_requests: list[str] = field(default_factory=list)
    spec_doubts: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    compiled_first_try: bool = False
    """The session's own code compiled without the follow-up turn on build errors."""


@dataclass
class GenerateReport:
    branch: str | None
    tags: list[TagResult] = field(default_factory=list)


def generate(repo: SqliteRepository, project: Path, template: Path, system_prompt: str,
             agent: Agent, build: Build, only_tags: list[str] | None = None,
             progress: Progress = NO_PROGRESS) -> GenerateReport:
    """One agent session per tag, each committed on its own; a cancel keeps the finished tags."""
    project, template = Path(project), Path(template)
    endpoints = repo.endpoints()
    pending = _pending_by_tag(repo, endpoints)
    if only_tags:
        pending = {tag: group for tag, group in pending.items() if tag in only_tags}
    if not pending:
        return GenerateReport(branch=None)

    create_project(project, template)
    dependencies = repo.dependencies()
    tags = order_tags(list(pending), endpoints, dependencies)
    branch = work_branch("gen", tags)
    git(project, "checkout", "-b", branch)

    report = GenerateReport(branch=branch)
    core = core_files(template)
    for tag in tags:
        progress.check()
        tag_endpoints = pending[tag]
        scenarios = {e.key: _scenarios_to_send(repo, e) for e in tag_endpoints}
        prompt = session_input(project, tag, tag_endpoints, scenarios,
                               [d for d in dependencies if d.endpoint_key in {e.key for e in tag_endpoints}])
        progress.event("tag_started", step="generate", tag=tag, endpoints=len(tag_endpoints),
                       scenarios=sum(len(group) for group in scenarios.values()))
        before = untracked(project)
        try:
            result = _run_tag(repo, project, tag, tag_endpoints, scenarios, prompt, system_prompt,
                              agent, build, core, before)
        except Cancelled:
            discard_work(project, before)
            progress.event("tag_discarded", step="generate", tag=tag)
            raise
        progress.event("tag_finished", step="generate", tag=tag, status=result.status, reason=result.reason,
                       implemented=len(result.implemented), cost_usd=result.cost_usd)
        report.tags.append(result)
    return report


def _run_tag(repo, project, tag, tag_endpoints, scenarios, prompt, system_prompt, agent, build, core_files,
             before: set[str] = frozenset()) -> TagResult:
    core_before = file_hashes(project, core_files)
    session = agent.start(system_prompt, project)
    outcome = session.run(prompt)
    cost = outcome.cost_usd
    texts = [outcome.text]

    def fail(reason: str) -> TagResult:
        discard_work(project, before)
        return TagResult(tag=tag, status="failed", reason=reason, cost_usd=cost)

    if file_hashes(project, core_files) != core_before:
        return fail("the session changed read-only core files")

    built = build.compile(project)
    first_try = built.ok
    if not built.ok:
        retry = session.follow_up(
            "The project does not compile. Fix every error below, run the build again, "
            "and end with the report.\n\n```\n" + built.output[-MAX_BUILD_OUTPUT:] + "\n```")
        cost += retry.cost_usd
        texts.append(retry.text)
        if file_hashes(project, core_files) != core_before:
            return fail("the session changed read-only core files")
        built = build.compile(project)
        if not built.ok:
            return fail("the project still does not compile after one fix attempt")

    agent_report = None
    for text in reversed(texts):
        try:
            candidate = parse_report(text)
        except ReportError:
            continue
        if candidate.scenarios or candidate.skipped:
            agent_report = candidate
            break
    if agent_report is None:
        return fail("the session did not end with a report")

    planned_ids = {s.id for group in scenarios.values() for s in group}
    implemented = [i for i in agent_report.scenarios if i in planned_ids]
    for scenario_id in implemented:
        repo.mark_scenario_implemented(scenario_id, agent_report.scenarios[scenario_id])
    for endpoint in tag_endpoints:
        if any(s.id in implemented for s in scenarios[endpoint.key]):
            repo.mark_generated(endpoint.key)

    repo.replace_notes(tag, agent_report.core_requests, agent_report.spec_doubts)

    message = f"Generate {tag} tests\n\n" + "\n".join(
        f"{i} -> {agent_report.scenarios[i]}" for i in implemented)
    commit_work(project, before, message, allow_empty=True)
    return TagResult(tag=tag, status="ok", implemented=implemented, skipped=agent_report.skipped,
                     core_requests=agent_report.core_requests, spec_doubts=agent_report.spec_doubts,
                     cost_usd=cost, compiled_first_try=first_try)


# --- what to generate, in which order ---------------------------------------------

def _pending_by_tag(repo: SqliteRepository, endpoints: list[EndpointRecord]) -> dict[str, list[EndpointRecord]]:
    """New endpoints with planned scenarios, and every stale endpoint (its existing tests need updating)."""
    pending: dict[str, list[EndpointRecord]] = {}
    for endpoint in endpoints:
        stale = endpoint.status == "stale"
        planned = endpoint.status == "new" and any(s.status == "planned" for s in repo.scenarios(endpoint.key))
        if stale or planned:
            pending.setdefault(endpoint.tag, []).append(endpoint)
    return pending


def _scenarios_to_send(repo: SqliteRepository, endpoint: EndpointRecord) -> list[ScenarioRecord]:
    """Planned scenarios; for a stale endpoint also the implemented ones, whose tests may need changes."""
    wanted = ("planned", "implemented") if endpoint.status == "stale" else ("planned",)
    return [s for s in repo.scenarios(endpoint.key) if s.status in wanted]


def order_tags(tags: list[str], endpoints: list[EndpointRecord], dependencies: list[DependencyRecord]) -> list[str]:
    """Producers first; alphabetical where the order doesn't matter; cycles broken alphabetically."""
    tag_of = {e.key: e.tag for e in endpoints}
    needs = {tag: set() for tag in tags}
    for dependency in dependencies:
        consumer, producer = tag_of.get(dependency.endpoint_key), tag_of.get(dependency.producer_key)
        if consumer in needs and producer in needs and consumer != producer:
            needs[consumer].add(producer)
    ordered: list[str] = []
    while needs:
        ready = sorted(t for t, required in needs.items() if not required - set(ordered)) or sorted(needs)[:1]
        ordered.append(ready[0])
        del needs[ready[0]]
    return ordered


# --- session input -------------------------------------------------------------

def session_input(project: Path, tag: str, endpoints: list[EndpointRecord],
                  scenarios: dict[str, list[ScenarioRecord]], dependencies: list[DependencyRecord]) -> str:
    mode = "update" if any(e.status == "stale" for e in endpoints) else "new"
    existing = sorted(p.relative_to(project).as_posix() for p in (project / "src").rglob("*.java")
                      if "/api/tests/" in p.as_posix() or "/helpers/" in p.as_posix()
                      or "/models/" in p.as_posix() or "/assertions/" in p.as_posix()
                      or p.name == "Endpoint.java")
    lines = [
        "# Session input", "",
        f"- **Project root:** `{project.resolve()}`",
        f"- **Tag:** `{tag}` (package segment `{_package_segment(tag)}`)",
        f"- **Mode:** `{mode}`",
        "- **Existing code:** " + ("none" if not existing else ""),
    ]
    lines += [f"  - `{path}`" for path in existing]
    lines += ["", "## Dependencies", ""]
    if dependencies:
        lines += ["| Field | Provided by |", "| --- | --- |"]
        lines += [f"| `{d.field}` | `{d.producer_key}` |" for d in dependencies]
    else:
        lines.append("none")
    lines += ["", "## Scenarios", "", "| ID | Endpoint | Type | Intent |", "| --- | --- | --- | --- |"]
    for endpoint in endpoints:
        for s in scenarios[endpoint.key]:
            lines.append(f"| {s.id} | {endpoint.key} | {s.type} | {s.intent} |")
    lines += ["", "## Endpoints", ""]
    for endpoint in endpoints:
        lines += [f"### {endpoint.key}", "", "```json", json.dumps(endpoint.definition, indent=1), "```", ""]
    return "\n".join(lines)


def _package_segment(tag: str) -> str:
    return re.sub(r"[^a-z0-9]", "", tag.lower()) or "api"


# --- project and git -----------------------------------------------------------

def create_project(project: Path, template: Path) -> None:
    """Copy the template into a new git repository; an existing project is left as it is."""
    if project.exists():
        return
    shutil.copytree(template, project, ignore=_template_only)
    git(project, "init", "-q")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "Create project from atg template")


TEMPLATE_ONLY = ("target", "src/test/java/api/core", "src/test/resources/testng/core-suite.xml")
"""Template paths that stay in the template: build output and the template's own core tests."""


def _template_only(directory: str, names: list[str]) -> set[str]:
    return {name for name in names if _is_template_only(Path(directory) / name)}


def _is_template_only(path: Path) -> bool:
    posix = path.as_posix()
    return path.name == "target" or any(posix.endswith("/" + entry) for entry in TEMPLATE_ONLY[1:])


def work_branch(prefix: str, tags: list[str], now: datetime | None = None) -> str:
    """`gen/20261206-134922-pet-store`: a valid Git branch name whatever the tags are called; past
    three tags only the first two are named (`...-pet-store-and-16-more`)."""
    slugs = [s for s in (re.sub(r"[^A-Za-z0-9_]+", "-", tag).strip("-") for tag in tags) if s]
    if len(slugs) > 3:
        slugs = slugs[:2] + [f"and-{len(slugs) - 2}-more"]
    name = "-".join(slugs)[:60].rstrip("-")
    stamp = f"{now or datetime.now():%Y%m%d-%H%M%S}"
    return f"{prefix}/{stamp}-{name}" if name else f"{prefix}/{stamp}"


def tracked_changes(project: Path) -> list[str]:
    """Changed, added or deleted tracked files. Untracked files, such as an IDE's `.idea/`, don't count:
    merging, branching and the tool's own commits leave them alone."""
    lines = git(project, "status", "--porcelain", "--untracked-files=no").splitlines()
    return [line[3:] for line in lines if line.strip()]


def uncommitted_message(changes: list[str], then: str) -> str:
    shown = ", ".join(changes[:5]) + (f" and {len(changes) - 5} more" if len(changes) > 5 else "")
    return f"the project has uncommitted changes ({shown}); {then}"


def untracked(project: Path) -> set[str]:
    """Untracked files that .gitignore does not hide, relative to the project."""
    return set(git(project, "ls-files", "--others", "--exclude-standard", "-z").split("\0")) - {""}


def commit_work(project: Path, before: set[str], message: str, allow_empty: bool = False) -> None:
    """Commits what the tool changed: tracked files, plus files that were not there before it started."""
    git(project, "add", "-u")
    for chunk in _chunks(sorted(untracked(project) - before)):
        git(project, "add", "--", *chunk)
    git(project, "commit", "-q", *(["--allow-empty"] if allow_empty else []), "-m", message)


def discard_work(project: Path, before: set[str]) -> None:
    """Undoes the tool's uncommitted work; untracked files that were there before it started stay."""
    git(project, "reset", "-q", "--hard", "HEAD")
    for relative in sorted(untracked(project) - before):
        path = project / relative
        path.unlink(missing_ok=True)
        for parent in path.parents:  # folders the session created and left empty
            if parent == project or not parent.is_relative_to(project):
                break
            try:
                parent.rmdir()
            except OSError:
                break


def _chunks(items: list[str], size: int = 100):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def git(project: Path, *args: str) -> str:
    completed = subprocess.run([toolchain.command("git"), *args], cwd=project, capture_output=True, text=True,
                               env=toolchain.environment())
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout


def core_files(template: Path) -> list[Path]:
    """The template's files, relative to it: read-only for every agent session."""
    template = Path(template)
    return sorted(p.relative_to(template) for p in template.rglob("*")
                  if p.is_file() and "target" not in p.parts
                  and not any(_is_template_only(parent) for parent in [p, *p.parents]))


def file_hashes(project: Path, files: list[Path]) -> dict[str, str]:
    result = {}
    for relative in files:
        path = project / relative
        result[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""
    return result
