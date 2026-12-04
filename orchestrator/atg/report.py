"""Parse the fixed-format report a test-writer session ends with (see agent/test-writer.md, "Report")."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

SECTIONS = ("FILES", "SCENARIOS", "SKIPPED", "CORE REQUESTS", "SPEC DOUBTS")
_HEADER = re.compile(r"^(FILES|SCENARIOS|SKIPPED|CORE REQUESTS|SPEC DOUBTS):\s*(.*)$")
_SCENARIO = re.compile(r"^(SCN-\d+)\s*->\s*(\S+)")
_SKIPPED = re.compile(r"^(SCN-\d+)\s*:\s*(.+)$")


class ReportError(ValueError):
    """The session did not end with a report in the agreed format."""


@dataclass
class AgentReport:
    files: list[str] = field(default_factory=list)
    scenarios: dict[str, str] = field(default_factory=dict)
    """Scenario ID -> `TestClass#method`."""
    skipped: dict[str, str] = field(default_factory=dict)
    """Scenario ID -> reason."""
    core_requests: list[str] = field(default_factory=list)
    spec_doubts: list[str] = field(default_factory=list)


def parse_report(text: str) -> AgentReport:
    lines_by_section: dict[str, list[str]] = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            continue
        header = _HEADER.match(line)
        if header:
            current = header.group(1)
            lines_by_section[current] = [header.group(2)] if header.group(2) else []
        elif current and line:
            lines_by_section[current].append(line)

    if "SCENARIOS" not in lines_by_section:
        raise ReportError("Report has no SCENARIOS section")

    def items(section: str) -> list[str]:
        values = [line.removeprefix("- ").strip() for line in lines_by_section.get(section, [])]
        return [v for v in values if v and v.lower().strip('"') != "none"]

    report = AgentReport(files=items("FILES"), core_requests=items("CORE REQUESTS"),
                         spec_doubts=items("SPEC DOUBTS"))
    for line in items("SCENARIOS"):
        match = _SCENARIO.match(line)
        if match:
            report.scenarios[match.group(1)] = match.group(2)
    for line in items("SKIPPED"):
        match = _SKIPPED.match(line)
        if match:
            report.skipped[match.group(1)] = match.group(2).strip()
    return report
