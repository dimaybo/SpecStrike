"""Parse TestNG's testng-results.xml and the diagnosis agent's answer."""
from __future__ import annotations

import json

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

AGENT_CLASSES = ("test-bug", "api-bug", "spec-mismatch")
_SCENARIO_ID = re.compile(r"^SCN-\d+$")
_DIAGNOSIS = re.compile(r"^\s*[-*]?\s*((?:SCN|SETUP)-\d+)\s*:\s*([a-z-]+)\s*[-–—:]\s*(.+?)\s*$")


class DiagnosisError(ValueError):
    """The diagnosis session answered outside the agreed format."""


@dataclass(frozen=True)
class TestRun:
    __test__ = False  # not a pytest test class
    test_class: str
    method: str
    invocation: int
    """Position among this method's runs in the report (data-provider invocation order)."""
    scenario_id: str | None
    status: str
    """`PASS`, `FAIL` or `SKIP`."""
    params: list[str] = field(default_factory=list)
    exception: str = ""
    message: str = ""


@dataclass(frozen=True)
class ConfigFailure:
    test_class: str
    method: str
    exception: str
    message: str


@dataclass
class RunResults:
    tests: list[TestRun] = field(default_factory=list)
    config_failures: list[ConfigFailure] = field(default_factory=list)
    exchanges: list[dict] = field(default_factory=list)
    """HTTP exchanges the template's `ExchangeRecorder` wrote, one dict per request, in order."""


def parse_exchanges(text: str) -> list[dict]:
    """`target/atg-exchanges.jsonl`; a line cut off by a killed JVM is skipped."""
    exchanges = []
    for line in text.splitlines():
        if line.strip():
            try:
                exchanges.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return exchanges


def parse_results(xml_text: str) -> RunResults:
    root = ET.fromstring(xml_text)
    results = RunResults()
    for class_element in root.iter("class"):
        test_class = class_element.get("name", "")
        positions: dict[str, int] = {}
        for method in class_element.findall("test-method"):
            name = method.get("name", "")
            exception = method.find("exception")
            exception_class = exception.get("class", "") if exception is not None else ""
            message = (exception.findtext("message") or "").strip() if exception is not None else ""
            if method.get("is-config") == "true":
                if method.get("status") == "FAIL":
                    results.config_failures.append(ConfigFailure(test_class, name, exception_class, message))
                continue
            position = positions.get(name, 0)
            positions[name] = position + 1
            description = (method.get("description") or "").strip()
            results.tests.append(TestRun(
                test_class=test_class,
                method=name,
                invocation=position,
                scenario_id=description if _SCENARIO_ID.match(description) else None,
                status=method.get("status", ""),
                params=[(p.findtext("value") or "").strip() for p in method.iter("param")],
                exception=exception_class,
                message=message,
            ))
    return results


def parse_diagnosis(text: str) -> dict[str, tuple[str, str]]:
    """`SCN-n: <class> - <reason>` lines -> {scenario ID: (class, reason)}."""
    diagnoses = {}
    for line in text.splitlines():
        match = _DIAGNOSIS.match(line)
        if not match:
            continue
        scenario_id, class_, reason = match.groups()
        if class_ not in AGENT_CLASSES:
            raise DiagnosisError(f"{scenario_id}: unknown failure class '{class_}'")
        diagnoses[scenario_id] = (class_, reason)
    return diagnoses
