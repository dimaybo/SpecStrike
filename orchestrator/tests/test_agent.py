import warnings
from pathlib import Path

import pytest

from atg.agent import AgentSettings, _ClaudeSession, check_tool_use

PROJECT = Path("D:/x/proj").resolve()


@pytest.mark.parametrize("tool, tool_input", [
    ("Bash", {"command": "mvn -q -B test-compile"}),
    ("Bash", {"command": f"cd {PROJECT} && mvn test-compile"}),
    ("Write", {"file_path": str(PROJECT / "src/A.java")}),
    ("Edit", {"file_path": str(PROJECT / "src/A.java")}),
    ("Read", {"file_path": str(PROJECT / "pom.xml")}),
    ("Glob", {"pattern": "**/*.java"}),
])
def test_allows_project_file_work_and_maven(tool, tool_input):
    assert check_tool_use(PROJECT, tool, tool_input)[0]


@pytest.mark.parametrize("tool, tool_input", [
    ("Bash", {"command": "mvn test && rm -rf /"}),
    ("Bash", {"command": "cat src/A.java"}),
    ("Bash", {"command": "mkdir -p src/x"}),
    ("Write", {"file_path": "D:/other/A.java"}),
    ("Read", {"file_path": str(PROJECT / ".." / "secret")}),
    ("WebFetch", {"url": "https://example.com"}),
    ("Agent", {"prompt": "do anything"}),
])
def test_denies_everything_else(tool, tool_input):
    assert not check_tool_use(PROJECT, tool, tool_input)[0]


def test_permission_callback_is_not_shadowed_by_allowed_tools():
    session = _ClaudeSession(AgentSettings(), "SYSTEM", PROJECT)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        session._options(resume=None)


def test_read_only_sessions_cannot_write_or_run_commands():
    from atg.agent import READ_ONLY_TOOLS

    assert check_tool_use(PROJECT, "Read", {"file_path": str(PROJECT / "pom.xml")}, READ_ONLY_TOOLS)[0]
    assert not check_tool_use(PROJECT, "Write", {"file_path": str(PROJECT / "a.txt")}, READ_ONLY_TOOLS)[0]
    assert not check_tool_use(PROJECT, "Bash", {"command": "mvn test"}, READ_ONLY_TOOLS)[0]
