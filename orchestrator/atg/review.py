"""`atg plan --review`: a person edits the plan of new and stale endpoints in a YAML file.

Scenarios can be excluded or corrected, dependencies changed, and the role x endpoint matrix
confirmed. A person's decisions outlast re-planning; see `plan._apply`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import yaml

from atg.plan import PLANNED_ENDPOINT_STATUSES, PlanReport, _with_status, plan
from atg.plan_agent import request_fields

DEFAULT_FILE = "atg-plan-review.yaml"
_STATUS_SUFFIX = re.compile(r"\s*->\s*\d{3}( \(status assumed: not documented\))?$")
_VALUE = re.compile(r"^\s*(\d{3})\s*\|\s*(.+?)\s*$")

HEADER = """\
# atg plan review: edit this file, save it, then press Enter in the terminal.
#
# scenarios     "<status> | <intent>" per scenario ID. Delete a line to exclude that scenario
#               from generation and coverage; change the status or intent to correct it.
#               To bring back an excluded scenario, move its line from `excluded` into `scenarios`.
# dependencies  The endpoint that creates each field's value. Delete a line when none does.
# permissions   allowed or forbidden per role; every cell left here counts as confirmed.
#               Forbidden cells become 403 scenarios; allowed cells become success scenarios as that role.
"""


class ReviewError(ValueError):
    """The edited file cannot be applied; nothing was changed."""


class Prompter(Protocol):
    def ask(self, key: str, question: str, default: str | None = None) -> str: ...

    def say(self, text: str) -> None: ...


@dataclass
class ReviewReport:
    edited: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    dependencies_changed: int = 0
    permissions_confirmed: int = 0
    plan: PlanReport | None = None
    """The re-plan after review: scenarios added or retired by the confirmed permissions."""


# --- writing the file ------------------------------------------------------------

def write_review(repo, path: Path, roles: list[str]) -> None:
    endpoints = _planned(repo)
    keys = [e.key for e in endpoints]
    scenarios = [s for s in repo.scenarios() if s.endpoint_key in keys and s.status in ("planned", "excluded")]
    lines = [HEADER, "scenarios:"]
    lines += _scenario_lines(keys, [s for s in scenarios if s.status == "planned"])
    lines += ["", "excluded:"]
    lines += _scenario_lines(keys, [s for s in scenarios if s.status == "excluded"])

    lines += ["", "dependencies:"]
    dependencies = [d for d in repo.dependencies() if d.endpoint_key in keys]
    for key in keys:
        own = [d for d in dependencies if d.endpoint_key == key]
        if own:
            lines.append(f"  {_q(key)}:")
            lines += [f"    {_q(d.field)}: {_q(d.producer_key)}  # {d.origin}" for d in own]

    lines += ["", "permissions:"]
    cells = {(p.endpoint_key, p.role): p for p in repo.permissions()}
    for key in keys if roles else []:
        lines.append(f"  {_q(key)}:")
        for role in roles:
            cell = cells.get((key, role))
            verdict = "forbidden" if cell and not cell.allowed else "allowed"
            note = ("confirmed" if cell.confirmed else "proposed") + f": {cell.reason}" if cell else "no proposal"
            lines.append(f"    {_q(role)}: {verdict}  # {note}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _scenario_lines(keys: list[str], scenarios: list) -> list[str]:
    lines = []
    for key in keys:
        own = [s for s in scenarios if s.endpoint_key == key]
        if own:
            lines.append(f"  {_q(key)}:")
            lines += [f"    {s.id}: {_q(f'{s.expected_status} | {display_intent(s.intent)}')}  "
                      f"# {s.type}, {s.origin}{', status assumed: not documented' if s.assumed else ''}"
                      f"{', reviewed' if s.reviewed else ''}"
                      for s in own]
    return lines


def display_intent(intent: str) -> str:
    return _STATUS_SUFFIX.sub("", intent)


def _q(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


# --- applying the file -----------------------------------------------------------

def apply_review(repo, path: Path, roles: list[str]) -> ReviewReport:
    """Check the whole file first, then apply it; a file with any error changes nothing."""
    try:
        document = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as error:
        raise ReviewError(f"{path} is not valid YAML: {error}") from error
    if not isinstance(document, dict):
        raise ReviewError(f"{path} must be a mapping with scenarios, dependencies and permissions")

    endpoints = {e.key: e for e in _planned(repo)}
    all_keys = {e.key for e in repo.endpoints() if e.status != "removed"}
    shown = {s.id: s for s in repo.scenarios()
             if s.endpoint_key in endpoints and s.status in ("planned", "excluded")}

    kept: dict[str, tuple[int, str]] = {}
    for key, entries in _mapping(document, "scenarios").items():
        for scenario_id, value in _entries(entries, f"scenarios.{key}").items():
            scenario = shown.get(str(scenario_id))
            if scenario is None or scenario.endpoint_key != key:
                raise ReviewError(f"scenarios.{key}.{scenario_id}: not a planned scenario of {key}")
            match = _VALUE.match(str(value))
            if not match:
                raise ReviewError(f'scenarios.{key}.{scenario_id}: expected "<status> | <intent>", got {value!r}')
            kept[scenario.id] = (int(match.group(1)), match.group(2))

    dependencies: list[tuple[str, str, str]] = []
    for key, entries in _mapping(document, "dependencies").items():
        _known(key, endpoints, "dependencies")
        for field_name, producer in _entries(entries, f"dependencies.{key}").items():
            if field_name not in request_fields(endpoints[key]):
                raise ReviewError(f"dependencies.{key}.{field_name}: {key} has no field `{field_name}`")
            if producer not in all_keys or producer == key:
                raise ReviewError(f"dependencies.{key}.{field_name}: unknown producer {producer!r}")
            dependencies.append((key, str(field_name), str(producer)))

    cells: list[tuple[str, str, bool]] = []
    for key, entries in _mapping(document, "permissions").items():
        _known(key, endpoints, "permissions")
        for role, verdict in _entries(entries, f"permissions.{key}").items():
            if role not in roles:
                raise ReviewError(f"permissions.{key}.{role}: unknown role; roles are {', '.join(roles) or 'none'}")
            if verdict not in ("allowed", "forbidden"):
                raise ReviewError(f"permissions.{key}.{role}: expected allowed or forbidden, got {verdict!r}")
            cells.append((str(role), key, verdict == "allowed"))

    report = ReviewReport()
    for scenario in shown.values():
        if scenario.id not in kept:
            if scenario.status != "excluded":
                repo.set_scenario_status(scenario.id, "excluded")
                report.excluded.append(scenario.id)
            continue
        if scenario.status == "excluded":
            repo.set_scenario_status(scenario.id, "planned")
            report.restored.append(scenario.id)
        status, intent = kept[scenario.id]
        if status != scenario.expected_status or intent != display_intent(scenario.intent):
            assumed = scenario.assumed and status == scenario.expected_status
            repo.review_scenario(scenario.id, status, assumed, _with_status(intent, status, assumed))
            report.edited.append(scenario.id)

    before = {(d.endpoint_key, d.field): d.producer_key for d in repo.dependencies() if d.endpoint_key in endpoints}
    after = {(e, f): p for e, f, p in dependencies}
    rows = dependencies + [(e, f, "") for (e, f) in before if (e, f) not in after]
    repo.replace_dependencies("review", list(endpoints), rows)
    report.dependencies_changed = sum(before.get(k) != v for k, v in after.items()) + len(set(before) - set(after))

    reasons = {(p.endpoint_key, p.role): p for p in repo.permissions()}
    confirmed = []
    for role, key, allowed in cells:
        previous = reasons.get((key, role))
        reason = previous.reason if previous and previous.allowed == allowed else "set in review"
        confirmed.append((role, key, allowed, reason))
    repo.confirm_permissions([k for k in endpoints if roles], confirmed)
    report.permissions_confirmed = len(confirmed)
    return report


def review(repo, prompter: Prompter, path: Path, roles: list[str], default_role: str | None) -> ReviewReport:
    """Write the file, wait for the person, apply it (asking again while it has errors), then re-plan
    so confirmed permissions become scenarios."""
    write_review(repo, path, roles)
    while True:
        prompter.ask("review", f"Edit {path}, save it, then press Enter", "")
        try:
            report = apply_review(repo, path, roles)
            break
        except ReviewError as error:
            prompter.say(f"error: {error}. Nothing was applied; fix the file and press Enter again.")
    report.plan = plan(repo, None, roles, default_role)
    return report


def _planned(repo) -> list:
    return [e for e in repo.endpoints() if e.status in PLANNED_ENDPOINT_STATUSES]


def _mapping(document: dict, section: str) -> dict:
    value = document.get(section) or {}
    if not isinstance(value, dict):
        raise ReviewError(f"{section} must map endpoints to entries")
    return value


def _entries(value, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReviewError(f"{where} must map names to values")
    return value


def _known(key: str, endpoints: dict, section: str) -> None:
    if key not in endpoints:
        raise ReviewError(f"{section}.{key}: not an endpoint being planned")
