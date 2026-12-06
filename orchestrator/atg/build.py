"""Maven adapters: compile the generated project, and run its tests."""
from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from atg.results import RunResults, parse_exchanges, parse_results
from atg import toolchain

SUITE = Path("src/test/resources/testng/suite.xml")
RESULTS = Path("target/surefire-reports/testng-results.xml")
RERUN_SUITE = Path("target/atg/rerun-suite.xml")
EXCHANGES = Path("target/atg-exchanges.jsonl")
"""Written by the template's ExchangeRecorder (projects generated before it existed write none)."""
MAX_OUTPUT = 4000


@dataclass(frozen=True)
class BuildResult:
    ok: bool
    output: str


class Build(Protocol):
    def compile(self, project: Path) -> BuildResult: ...


class TestRunError(RuntimeError):
    """Maven produced no TestNG results (compile error, missing Maven, broken suite file)."""


def _mvn() -> str:
    return toolchain.command("maven")


class MavenBuild:
    def compile(self, project: Path) -> BuildResult:
        completed = subprocess.run([_mvn(), "-q", "-B", "test-compile"], cwd=project,
                                   capture_output=True, text=True, env=toolchain.environment())
        return BuildResult(ok=completed.returncode == 0, output=completed.stdout + completed.stderr)


class MavenRunner:
    """Runs the suite with `mvn test`; reruns write a TestNG suite with only the selected invocations."""

    def __init__(self, env: str | None = None) -> None:
        self.env = env

    def run_all(self, project: Path) -> RunResults:
        return self._test(Path(project), [])

    def rerun(self, project: Path, selection: dict[tuple[str, str], list[int]]) -> RunResults:
        project = Path(project)
        suite = project / RERUN_SUITE
        suite.parent.mkdir(parents=True, exist_ok=True)
        suite.write_text(rerun_suite_xml((project / SUITE).read_text(encoding="utf-8"), selection), encoding="utf-8")
        return self._test(project, [f"-Dsuite={suite}"])

    def _test(self, project: Path, args: list[str]) -> RunResults:
        results, exchanges = project / RESULTS, project / EXCHANGES
        results.unlink(missing_ok=True)
        exchanges.unlink(missing_ok=True)
        if self.env:
            args = [f"-Denv={self.env}", *args]
        completed = subprocess.run([_mvn(), "-q", "-B", "test", "-Dmaven.test.failure.ignore=true", *args],
                                   cwd=project, capture_output=True, text=True, env=toolchain.environment())
        if not results.exists():
            output = (completed.stdout + completed.stderr)[-MAX_OUTPUT:]
            raise TestRunError(f"Maven produced no test results (exit {completed.returncode}):\n{output}")
        parsed = parse_results(results.read_text(encoding="utf-8"))
        if exchanges.exists():
            parsed.exchanges = parse_exchanges(exchanges.read_text(encoding="utf-8", errors="replace"))
        return parsed


def rerun_suite_xml(base_suite: str, selection: dict[tuple[str, str], list[int]]) -> str:
    """The project's suite (parameters, groups, parallelism) with its tests narrowed to the selection."""
    root = ET.fromstring(base_suite)
    for test in root.iter("test"):
        for child in list(test):
            if child.tag in ("packages", "classes"):
                test.remove(child)
        classes = ET.SubElement(test, "classes")
        by_class: dict[str, list[tuple[str, list[int]]]] = {}
        for (test_class, method), positions in selection.items():
            by_class.setdefault(test_class, []).append((method, positions))
        for test_class, methods in by_class.items():
            methods_element = ET.SubElement(ET.SubElement(classes, "class", name=test_class), "methods")
            for method, positions in methods:
                # No positions: every invocation of the method.
                numbers = {"invocation-numbers": " ".join(str(p) for p in positions)} if positions else {}
                ET.SubElement(methods_element, "include", name=method, **numbers)
    body = ET.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE suite SYSTEM "https://testng.org/testng-1.0.dtd">\n' + body + "\n")
