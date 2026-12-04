"""The build adapter: compiles the generated project."""
from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class BuildResult:
    ok: bool
    output: str


class Build(Protocol):
    def compile(self, project: Path) -> BuildResult: ...


class MavenBuild:
    def compile(self, project: Path) -> BuildResult:
        mvn = shutil.which("mvn") or shutil.which("mvn.cmd") or "mvn"
        completed = subprocess.run([mvn, "-q", "-B", "test-compile"], cwd=project,
                                   capture_output=True, text=True)
        return BuildResult(ok=completed.returncode == 0, output=completed.stdout + completed.stderr)
