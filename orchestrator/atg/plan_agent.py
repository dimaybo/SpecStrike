"""The planning agent's input and its report (see agent/plan-writer.md).

The agent proposes; this module keeps only what the spec and the project can back:
known endpoints, documented statuses, real request fields and configured roles.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from atg.repository import DependencyRecord, EndpointRecord, ScenarioRecord

SCENARIO_TYPES = ("happy", "required-field", "constraint", "type", "status-code", "auth")
AGENT_TARGET_PREFIX = "agent."
_HEADER = re.compile(r"^(SCENARIOS|DEPENDENCIES|PERMISSIONS):\s*(.*)$")
_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


class PlanReportError(ValueError):
    """The session did not end with a report in the agreed format."""


@dataclass(frozen=True)
class ScenarioProposal:
    endpoint_key: str
    type: str
    expected_status: int
    slug: str
    intent: str
    assumed: bool = False
    """True for a happy path on an endpoint that documents only `default`: 200 is assumed."""

    @property
    def target(self) -> str:
        return AGENT_TARGET_PREFIX + self.slug


@dataclass(frozen=True)
class PermissionProposal:
    role: str
    endpoint_key: str
    allowed: bool
    reason: str


@dataclass
class Proposals:
    scenarios: list[ScenarioProposal] = field(default_factory=list)
    dependencies: list[tuple[str, str, str]] = field(default_factory=list)
    """(endpoint, field, producer endpoint)."""
    permissions: list[PermissionProposal] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    """Report lines that were dropped, each with the reason."""


# --- input ---------------------------------------------------------------------

def planning_input(tag: str, endpoints: list[EndpointRecord], all_endpoints: list[EndpointRecord],
                   scenarios: list[ScenarioRecord], dependencies: list[DependencyRecord],
                   roles: list[str]) -> str:
    keys = {e.key for e in endpoints}
    lines = ["# Planning input", "", f"- **Tag:** `{tag}`",
             "- **Roles:** " + (", ".join(f"`{r}`" for r in roles) if roles else "none")]
    lines += ["", "## Planned scenarios", "", "| Endpoint | Type | Target | Status | Intent |",
              "| --- | --- | --- | --- | --- |"]
    for s in scenarios:
        if s.endpoint_key in keys and s.status != "retired":
            dropped = " (excluded by a person: leave it out)" if s.status == "excluded" else ""
            lines.append(f"| {s.endpoint_key} | {s.type} | {s.target or '-'} | {s.expected_status} | {s.intent}{dropped} |")
    lines += ["", "## Known dependencies", ""]
    known = [d for d in dependencies if d.endpoint_key in keys]
    if known:
        lines += ["| Endpoint | Field | Provided by |", "| --- | --- | --- |"]
        lines += [f"| {d.endpoint_key} | `{d.field}` | {d.producer_key} |" for d in known]
    else:
        lines.append("none")
    lines += ["", "## Other endpoints", ""]
    lines += [f"- {e.key} ({e.tag}): {_summary(e)}" for e in all_endpoints if e.key not in keys] or ["none"]
    lines += ["", "## Endpoints to plan", ""]
    for endpoint in endpoints:
        lines += [f"### {endpoint.key}", "", "```json", json.dumps(endpoint.definition, indent=1), "```", ""]
    return "\n".join(lines)


def _summary(endpoint: EndpointRecord) -> str:
    return (endpoint.definition.get("summary") or endpoint.definition.get("operation_id") or "").strip() or "-"


# --- report --------------------------------------------------------------------

def read_proposals(text: str, endpoints: list[EndpointRecord], all_endpoints: list[EndpointRecord],
                   roles: list[str]) -> Proposals:
    sections = _sections(text)
    by_key = {e.key: e for e in endpoints}
    all_keys = {e.key for e in all_endpoints}
    proposals = Proposals()
    seen: set[tuple[str, str]] = set()

    for line in sections.get("SCENARIOS", []):
        parts = _cells(line, 5)
        if parts is None:
            proposals.rejected.append(f"{line} (expected: endpoint | type | status | name | intent)")
            continue
        key, type_, status, slug, intent = parts
        assumed = status == "default" and type_ == "happy" and key in by_key and _default_only(by_key[key])
        if assumed:
            status = "200"
        problem = (_unknown(key, by_key)
                   or (f"type must be one of {', '.join(SCENARIO_TYPES)}" if type_ not in SCENARIO_TYPES else "")
                   or ("name must be lower-case words joined by hyphens" if not _SLUG.match(slug) else "")
                   or ("" if assumed or status.isdigit() and int(status) in _documented(by_key[key])
                       else f"status {status} is not documented for {key}")
                   or ("duplicate name" if (key, slug) in seen else ""))
        if problem:
            proposals.rejected.append(f"{line} ({problem})")
            continue
        seen.add((key, slug))
        proposals.scenarios.append(ScenarioProposal(key, type_, int(status), slug, intent, assumed))

    for line in sections.get("DEPENDENCIES", []):
        parts = _cells(line, 3)
        if parts is None:
            proposals.rejected.append(f"{line} (expected: endpoint | field | producer endpoint)")
            continue
        key, field_name, producer = parts
        field_name = field_name.strip("`")
        problem = (_unknown(key, by_key)
                   or (f"{key} has no field `{field_name}`" if field_name not in request_fields(by_key[key]) else "")
                   or (f"unknown producer {producer}" if producer not in all_keys else "")
                   or ("an endpoint cannot depend on itself" if producer == key else ""))
        if problem:
            proposals.rejected.append(f"{line} ({problem})")
            continue
        proposals.dependencies.append((key, field_name, producer))

    for line in sections.get("PERMISSIONS", []):
        parts = _cells(line, 4)
        if parts is None:
            proposals.rejected.append(f"{line} (expected: role | endpoint | allowed or forbidden | reason)")
            continue
        role, key, verdict, reason = parts
        problem = ((f"unknown role {role}" if role not in roles else "")
                   or _unknown(key, by_key)
                   or ("verdict must be allowed or forbidden" if verdict not in ("allowed", "forbidden") else ""))
        if problem:
            proposals.rejected.append(f"{line} ({problem})")
            continue
        proposals.permissions.append(PermissionProposal(role, key, verdict == "allowed", reason))
    return proposals


def request_fields(endpoint: EndpointRecord) -> set[str]:
    """Top-level parameter and body field names."""
    definition = endpoint.definition
    names = {p["name"] for p in definition.get("parameters") or []}
    body = (definition.get("request_body") or {}).get("schema") or {}
    return names | set(body.get("properties") or {})


def _sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            continue
        header = _HEADER.match(line)
        if header:
            current = header.group(1)
            sections[current] = [header.group(2)] if header.group(2) else []
        elif current and line:
            sections[current].append(line)
    if not sections:
        raise PlanReportError("Report has none of the sections SCENARIOS, DEPENDENCIES, PERMISSIONS")
    return {name: [v for v in (line.removeprefix("- ").strip() for line in lines)
                   if v and v.lower().strip('"') != "none"]
            for name, lines in sections.items()}


def _cells(line: str, count: int) -> list[str] | None:
    """Split on `|`; the last cell keeps any further `|`."""
    parts = [p.strip() for p in line.split("|", count - 1)]
    return parts if len(parts) == count and all(parts) else None


def _unknown(key: str, by_key: dict[str, EndpointRecord]) -> str:
    return "" if key in by_key else f"{key} is not an endpoint of this tag"


def _default_only(endpoint: EndpointRecord) -> bool:
    responses = endpoint.definition.get("responses") or {}
    return "default" in responses and not any(str(code).startswith("2") for code in responses)


def _documented(endpoint: EndpointRecord) -> set[int]:
    return {int(code) for code in endpoint.definition.get("responses") or {} if str(code).isdigit()}
