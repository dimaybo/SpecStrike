"""`atg plan`: derive the test scenarios the spec supports, before any code is written.

Planned scenarios are the coverage denominator: `report` measures implemented / planned.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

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


# --- plan(repo) ----------------------------------------------------------------

PLANNED_ENDPOINT_STATUSES = ("new", "stale")


@dataclass
class PlanReport:
    planned_endpoints: list[str]
    added: list[str]
    """IDs of scenarios planned for the first time (or brought back after being retired)."""
    retired: list[str]
    """IDs of derived scenarios the current spec no longer supports."""


def plan(repo) -> PlanReport:
    report = PlanReport(planned_endpoints=[], added=[], retired=[])
    for endpoint in repo.endpoints():
        if endpoint.status not in PLANNED_ENDPOINT_STATUSES:
            continue
        report.planned_endpoints.append(endpoint.key)
        existing = {(s.type, s.target): s for s in repo.scenarios(endpoint.key)}
        drafts = derive_scenarios(endpoint)
        for draft in drafts:
            current = existing.get((draft.type, draft.target))
            if current is None:
                report.added.append(repo.add_scenario(
                    endpoint.key, draft.type, draft.target, draft.expected_status,
                    draft.assumed, draft.intent, origin="derived"))
                continue
            status = "planned" if current.status == "retired" else current.status
            if current.status == "retired":
                report.added.append(current.id)
            repo.update_scenario(current.id, draft.expected_status, draft.assumed, draft.intent, status)
        derived_now = {(d.type, d.target) for d in drafts}
        for identity, scenario in existing.items():
            if scenario.origin == "derived" and scenario.status != "retired" and identity not in derived_now:
                repo.update_scenario(scenario.id, scenario.expected_status, scenario.assumed,
                                     scenario.intent, "retired")
                report.retired.append(scenario.id)
    return report
