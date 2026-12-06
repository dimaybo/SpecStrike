"""`atg plan`: derive the test scenarios the spec supports, before any code is written.

Planned scenarios are the coverage denominator: `report` measures implemented / planned.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from atg.plan_agent import (PlanReportError, Proposals, planning_input, read_proposals,
                            request_fields)
from atg.progress import NO_PROGRESS, Progress

CONSTRAINT_KEYWORDS = ("enum", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
                       "minLength", "maxLength", "pattern")
NON_STRING_TYPES = ("integer", "number", "boolean")
INPUT_ERROR_STATUSES = (400, 422, 405)
NOT_INPUT_ERRORS = (401, 403, 404)
SUPPORTED_AUTH_TYPES = ("apiKey", "basic", "bearer")


class HasDefinition(Protocol):
    key: str
    definition: dict[str, Any]


@dataclass(frozen=True)
class ScenarioDraft:
    endpoint_key: str
    type: str
    target: str
    """What the scenario aims at, e.g. "body.status" or "path.petId"; empty for whole-endpoint scenarios."""
    expected_status: int
    assumed: bool
    """True when the spec documents no status for this case and a default was used."""
    intent: str

    @property
    def identity(self) -> tuple[str, str, str]:
        """Stable across re-plans: the same scenario keeps its ID."""
        return self.endpoint_key, self.type, self.target


def derive_scenarios(endpoint: HasDefinition) -> list[ScenarioDraft]:
    definition = endpoint.definition
    statuses = _documented_statuses(definition)
    success, success_assumed = _success_status(statuses)
    invalid, invalid_assumed = _input_error_status(statuses)
    body = (definition.get("request_body") or {}).get("schema") or {}
    body_properties = body.get("properties") or {}
    parameters = definition.get("parameters") or []

    def draft(type_: str, target: str, status: int, assumed: bool, intent: str) -> ScenarioDraft:
        suffix = " (status assumed: not documented)" if assumed else ""
        return ScenarioDraft(endpoint.key, type_, target, status, assumed, f"{intent} -> {status}{suffix}")

    drafts = [draft("happy", "", success, success_assumed, "Valid request")]

    if body.get("required"):
        drafts.append(draft("required-field", "", invalid, invalid_assumed,
                            f"Each required body field ({', '.join(body['required'])}) removed"))

    for param in parameters:
        if _constraints(param["schema"]):
            drafts.append(draft("constraint", f"{param['in']}.{param['name']}", invalid, invalid_assumed,
                                f"{param['in']} parameter `{param['name']}` outside its constraints"))
    for name, schema in body_properties.items():
        if _constraints(schema):
            drafts.append(draft("constraint", f"body.{name}", invalid, invalid_assumed,
                                f"Body field `{name}` outside its constraints"))

    for param in parameters:
        if param["in"] in ("path", "query") and param["schema"].get("type") in NON_STRING_TYPES:
            drafts.append(draft("type", f"{param['in']}.{param['name']}", invalid, invalid_assumed,
                                f"Wrong type for {param['in']} parameter `{param['name']}`"))
    typed_fields = [n for n, s in body_properties.items() if s.get("type") in NON_STRING_TYPES]
    if typed_fields:
        drafts.append(draft("type", "body", invalid, invalid_assumed,
                            f"Wrong JSON types for body fields ({', '.join(typed_fields)})"))

    identifies_resource = any(p["in"] == "path" for p in parameters) or "id" in body_properties
    if 404 in statuses and identifies_resource:
        drafts.append(draft("status-code", "", 404, False, "Non-existing resource id"))

    # Only schemes the generated suite can authenticate with; OAuth2 waits for its AuthProvider.
    if any(s["type"] in SUPPORTED_AUTH_TYPES for s in definition.get("security") or []):
        drafts.append(draft("auth", "", 401, 401 not in statuses, "Anonymous request"))

    return drafts


def _documented_statuses(definition: dict) -> list[int]:
    return sorted(int(code) for code in (definition.get("responses") or {}) if str(code).isdigit())


def _success_status(statuses: list[int]) -> tuple[int, bool]:
    success = [s for s in statuses if 200 <= s < 300]
    return (success[0], False) if success else (200, True)


def _input_error_status(statuses: list[int]) -> tuple[int, bool]:
    for status in INPUT_ERROR_STATUSES:
        if status in statuses:
            return status, False
    other = [s for s in statuses if 400 <= s < 500 and s not in NOT_INPUT_ERRORS]
    return (other[0], False) if other else (400, True)


def _constraints(schema: dict) -> bool:
    """A constraint on the value itself, or on the items of an array value."""
    items = schema.get("items") or {}
    return any(k in schema for k in CONSTRAINT_KEYWORDS) or any(k in items for k in CONSTRAINT_KEYWORDS)


# --- dependencies ----------------------------------------------------------------

_ID_FIELD = re.compile(r"^([A-Za-z][A-Za-z0-9]*?)Id$")


def find_dependencies(endpoints: list) -> list[tuple[str, str, str]]:
    """(endpoint, field, producer): a field `<x>Id` depends on the POST endpoint whose last static
    path segment is `<x>` or `<x>s`."""
    producers: dict[str, str] = {}
    for endpoint in endpoints:
        method, path = endpoint.key.split(" ", 1)
        segments = [s for s in path.split("/") if s and s != "{}"]
        if method == "POST" and segments and path.endswith(segments[-1]):
            producers.setdefault(segments[-1].lower(), endpoint.key)

    dependencies = []
    for endpoint in endpoints:
        for name in sorted(request_fields(endpoint)):
            match = _ID_FIELD.match(name)
            if not match:
                continue
            stem = match.group(1).lower()
            producer = producers.get(stem) or producers.get(stem + "s")
            if producer and producer != endpoint.key:
                dependencies.append((endpoint.key, name, producer))
    return dependencies


# --- plan(repo) ----------------------------------------------------------------

PLANNED_ENDPOINT_STATUSES = ("new", "stale")


class Planner(Protocol):
    def propose(self, prompt: str) -> tuple[str, float]:
        """Return the planning session's answer and its cost in USD."""
        ...


@dataclass
class AgentPlanResult:
    tag: str
    endpoints: list[str]
    added: list[str] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    dependencies: int = 0
    permissions: int = 0
    rejected: list[str] = field(default_factory=list)
    error: str = ""
    """Set when the session's answer could not be read; its endpoints are planned again next time."""
    cost_usd: float = 0.0


@dataclass
class PlanReport:
    planned_endpoints: list[str]
    added: list[str]
    """IDs of scenarios planned for the first time (or brought back after being retired)."""
    retired: list[str]
    """IDs of scenarios the current spec, or the planning agent, no longer supports."""
    agent: list[AgentPlanResult] = field(default_factory=list)

    @property
    def cost_usd(self) -> float:
        return sum(result.cost_usd for result in self.agent)


def plan(repo, planner: Planner | None = None, roles: list[str] | None = None,
         default_role: str | None = None, progress: Progress = NO_PROGRESS) -> PlanReport:
    """Derive scenarios for new and stale endpoints; with a planner, the agent then adds scenarios,
    dependencies and role permissions for endpoints it has not seen in their current form.
    Confirmed permission cells become `auth` scenarios as that role."""
    report = PlanReport(planned_endpoints=[], added=[], retired=[])
    endpoints = repo.endpoints()
    for endpoint in endpoints:
        if endpoint.status not in PLANNED_ENDPOINT_STATUSES:
            continue
        report.planned_endpoints.append(endpoint.key)
        drafts = derive_scenarios(endpoint)
        _apply(repo, endpoint.key, "derived",
               [(d.type, d.target, d.expected_status, d.assumed, d.intent) for d in drafts], report.added, report.retired)

    live = [e for e in endpoints if e.status != "removed"]
    repo.replace_dependencies("derived", [e.key for e in endpoints], find_dependencies(live))

    if planner is not None:
        for tag, group in _unplanned_by_tag(repo, endpoints).items():
            progress.check()
            progress.event("tag_started", step="plan", tag=tag, endpoints=len(group))
            result = _plan_tag(repo, planner, tag, group, live, roles or [])
            progress.event("tag_finished", step="plan", tag=tag, cost_usd=result.cost_usd,
                           added=len(result.added), error=result.error or "")
            report.agent.append(result)
            report.added += result.added
            report.retired += result.retired

    confirmed: dict[str, list] = {}
    for cell in repo.permissions():
        if cell.confirmed:
            confirmed.setdefault(cell.endpoint_key, []).append(cell)
    for endpoint in endpoints:
        if endpoint.status in PLANNED_ENDPOINT_STATUSES:
            wanted = permission_scenarios(endpoint, confirmed.get(endpoint.key, []), default_role)
            _apply(repo, endpoint.key, "review", wanted, report.added, report.retired)
    return report


def permission_scenarios(endpoint, cells: list, default_role: str | None) -> list[tuple[str, str, int, bool, str]]:
    """Forbidden -> 403 as that role; allowed -> the success status as that role (the default role's
    happy path already covers it)."""
    statuses = _documented_statuses(endpoint.definition)
    success, success_assumed = _success_status(statuses)
    wanted = []
    for cell in sorted(cells, key=lambda c: c.role):
        if cell.allowed and cell.role == default_role:
            continue
        status, assumed = (success, success_assumed) if cell.allowed else (403, 403 not in statuses)
        verb = "may" if cell.allowed else "may not"
        wanted.append(("auth", f"role.{cell.role}", status, assumed,
                       _with_status(f"Request as role `{cell.role}`, which {verb} call it", status, assumed)))
    return wanted


def _apply(repo, endpoint_key: str, origin: str, wanted: list[tuple[str, str, int, bool, str]],
           added: list[str], retired: list[str]) -> None:
    """Make the endpoint's `origin` scenarios match `wanted` (type, target, status, assumed, intent):
    matching ones keep their ID, missing ones are added, the rest are retired."""
    existing = {(s.type, s.target): s for s in repo.scenarios(endpoint_key) if s.origin == origin}
    for type_, target, status, assumed, intent in wanted:
        current = existing.get((type_, target))
        if current is None:
            added.append(repo.add_scenario(endpoint_key, type_, target, status, assumed, intent, origin=origin))
            continue
        if current.status == "retired":
            added.append(current.id)
            repo.update_scenario(current.id, status, assumed, intent, "planned")
        elif not current.reviewed:
            repo.update_scenario(current.id, status, assumed, intent, current.status)
    wanted_now = {(type_, target) for type_, target, *_ in wanted}
    for identity, scenario in existing.items():
        if scenario.status != "retired" and identity not in wanted_now:
            repo.update_scenario(scenario.id, scenario.expected_status, scenario.assumed, scenario.intent, "retired")
            retired.append(scenario.id)


def _unplanned_by_tag(repo, endpoints: list) -> dict[str, list]:
    """Planned endpoints whose current definition the agent has not planned yet."""
    groups: dict[str, list] = {}
    for endpoint in endpoints:
        if endpoint.status in PLANNED_ENDPOINT_STATUSES and repo.agent_planned_hash(endpoint.key) != endpoint.hash:
            groups.setdefault(endpoint.tag, []).append(endpoint)
    return groups


def _plan_tag(repo, planner: Planner, tag: str, group: list, live: list, roles: list[str]) -> AgentPlanResult:
    keys = [e.key for e in group]
    result = AgentPlanResult(tag=tag, endpoints=keys)
    prompt = planning_input(tag, group, live, repo.scenarios(), repo.dependencies(), roles)
    text, result.cost_usd = planner.propose(prompt)
    try:
        proposals: Proposals = read_proposals(text, group, live, roles)
    except PlanReportError as error:
        result.error = str(error)
        return result

    for endpoint in group:
        wanted = [(p.type, p.target, p.expected_status, p.assumed, _with_status(p.intent, p.expected_status, p.assumed))
                  for p in proposals.scenarios if p.endpoint_key == endpoint.key]
        _apply(repo, endpoint.key, "agent", wanted, result.added, result.retired)
    repo.replace_dependencies("agent", keys, proposals.dependencies)
    repo.propose_permissions(keys, [(p.role, p.endpoint_key, p.allowed, p.reason) for p in proposals.permissions])
    for endpoint in group:
        repo.set_agent_planned(endpoint.key, endpoint.hash)
    result.dependencies, result.permissions = len(proposals.dependencies), len(proposals.permissions)
    result.rejected = proposals.rejected
    return result


def _with_status(intent: str, status: int, assumed: bool) -> str:
    """Intents end in `-> <status>`, as the derived ones do."""
    intent = intent.strip()
    intent = intent if re.search(rf"->\s*{status}$", intent) else f"{intent} -> {status}"
    return intent + (" (status assumed: not documented)" if assumed else "")
