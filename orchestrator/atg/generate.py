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
from atg.repository import EndpointRecord, ScenarioRecord, SqliteRepository

_ID_FIELD = re.compile(r"^([A-Za-z][A-Za-z0-9]*?)Id$")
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


@dataclass
class GenerateReport:
    branch: str | None
    tags: list[TagResult] = field(default_factory=list)


@dataclass(frozen=True)
class Dependency:
    endpoint_key: str
    field: str
    producer_key: str


def generate(repo: SqliteRepository, project: Path, template: Path, system_prompt: str,
             agent: Agent, build: Build, only_tags: list[str] | None = None) -> GenerateReport:
    project, template = Path(project), Path(template)
    endpoints = repo.endpoints()
    pending = _pending_by_tag(repo, endpoints)
    if only_tags:
        pending = {tag: group for tag, group in pending.items() if tag in only_tags}
    if not pending:
        return GenerateReport(branch=None)

    create_project(project, template)
    dependencies = find_dependencies(endpoints)
    tags = order_tags(list(pending), endpoints, dependencies)
    branch = f"gen/{datetime.now():%Y%m%d-%H%M%S}-{'-'.join(tags)}"
    git(project, "checkout", "-b", branch)

    report = GenerateReport(branch=branch)
    core_files = sorted(p.relative_to(template) for p in template.rglob("*")
                        if p.is_file() and "target" not in p.parts
                        and not any(_is_template_only(parent) for parent in [p, *p.parents]))
    for tag in tags:
        tag_endpoints = pending[tag]
        scenarios = {e.key: _scenarios_to_send(repo, e) for e in tag_endpoints}
        prompt = session_input(project, tag, tag_endpoints, scenarios,
                               [d for d in dependencies if d.endpoint_key in {e.key for e in tag_endpoints}])
        result = _run_tag(repo, project, tag, tag_endpoints, scenarios, prompt, system_prompt,
                          agent, build, core_files)
        report.tags.append(result)
    return report


def _run_tag(repo, project, tag, tag_endpoints, scenarios, prompt, system_prompt, agent, build, core_files) -> TagResult:
    core_before = _hashes(project, core_files)
    session = agent.start(system_prompt, project)
    outcome = session.run(prompt)
    cost = outcome.cost_usd
    texts = [outcome.text]

    def fail(reason: str) -> TagResult:
        git(project, "reset", "--hard", "HEAD")
        git(project, "clean", "-fd")
        return TagResult(tag=tag, status="failed", reason=reason, cost_usd=cost)

    if _hashes(project, core_files) != core_before:
        return fail("the session changed read-only core files")

    built = build.compile(project)
    if not built.ok:
        retry = session.follow_up(
            "The project does not compile. Fix every error below, run the build again, "
            "and end with the report.\n\n```\n" + built.output[-MAX_BUILD_OUTPUT:] + "\n```")
        cost += retry.cost_usd
        texts.append(retry.text)
        if _hashes(project, core_files) != core_before:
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

    git(project, "add", "-A")
    message = f"Generate {tag} tests\n\n" + "\n".join(
        f"{i} -> {agent_report.scenarios[i]}" for i in implemented)
    git(project, "commit", "-q", "--allow-empty", "-m", message)
    return TagResult(tag=tag, status="ok", implemented=implemented, skipped=agent_report.skipped,
                     core_requests=agent_report.core_requests, spec_doubts=agent_report.spec_doubts,
                     cost_usd=cost)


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


def find_dependencies(endpoints: list[EndpointRecord]) -> list[Dependency]:
    """A field `<x>Id` depends on the POST endpoint whose last static path segment is `<x>` or `<x>s`."""
    producers: dict[str, str] = {}
    for endpoint in endpoints:
        method, path = endpoint.key.split(" ", 1)
        segments = [s for s in path.split("/") if s and s != "{}"]
        if method == "POST" and segments and path.endswith(segments[-1]):
            producers.setdefault(segments[-1].lower(), endpoint.key)

    dependencies = []
    for endpoint in endpoints:
        for name in sorted(_field_names(endpoint)):
            match = _ID_FIELD.match(name)
            if not match:
                continue
            stem = match.group(1).lower()
            producer = producers.get(stem) or producers.get(stem + "s")
            if producer and producer != endpoint.key:
                dependencies.append(Dependency(endpoint.key, name, producer))
    return dependencies


def _field_names(endpoint: EndpointRecord) -> set[str]:
    definition = endpoint.definition
    names = {p["name"] for p in definition.get("parameters") or []}
    body = (definition.get("request_body") or {}).get("schema") or {}
    return names | set(body.get("properties") or {})


def order_tags(tags: list[str], endpoints: list[EndpointRecord], dependencies: list[Dependency]) -> list[str]:
    """Producers first; alphabetical where the order doesn't matter; cycles broken alphabetically."""
    tag_of = {e.key: e.tag for e in endpoints}
    needs = {tag: set() for tag in tags}
    for dependency in dependencies:
        consumer, producer = tag_of[dependency.endpoint_key], tag_of[dependency.producer_key]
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
                  scenarios: dict[str, list[ScenarioRecord]], dependencies: list[Dependency]) -> str:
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


def git(project: Path, *args: str) -> str:
    completed = subprocess.run(["git", *args], cwd=project, capture_output=True, text=True)
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout


def _hashes(project: Path, files: list[Path]) -> dict[str, str]:
    result = {}
    for relative in files:
        path = project / relative
        result[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""
    return result
