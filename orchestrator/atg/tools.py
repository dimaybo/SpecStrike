"""The tools an agent session works with, for any AI provider: read, write, edit and search files inside
the project, and run single Maven commands. Every call passes `check_tool_use` first.

Names and inputs follow the tools the prompts in `agent/` were written for (Read, Write, Edit, Glob, Grep,
Bash), so the prompts work unchanged whichever loop runs them.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from atg.agent import check_tool_use
from atg import toolchain

MAX_READ_LINES = 2000
MAX_LINE_CHARS = 2000
MAX_MATCHES = 200
MAX_COMMAND_OUTPUT = 30_000
COMMAND_TIMEOUT_SECONDS = 900
SKIPPED_DIRS = {".git", "target", ".idea", "node_modules"}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    schema: dict


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    text: str
    is_error: bool = False


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


SPECS = {
    "Read": ToolSpec("Read", "Read a text file inside the project. Lines come back numbered from 1 as "
                     "`<number>\\t<line>`; pass offset and limit to read part of a long file.",
                     _schema({"file_path": {"type": "string", "description": "Path, absolute or relative to the project root"},
                              "offset": {"type": "integer", "description": "First line to read, from 1"},
                              "limit": {"type": "integer", "description": "Number of lines to read"}}, ["file_path"])),
    "Write": ToolSpec("Write", "Create a file inside the project, or replace its whole content. Missing folders "
                      "are created.",
                      _schema({"file_path": {"type": "string"}, "content": {"type": "string"}},
                              ["file_path", "content"])),
    "Edit": ToolSpec("Edit", "Replace exact text in a file inside the project. old_string must occur exactly "
                     "once unless replace_all is true; copy it from Read output without the line-number prefix.",
                     _schema({"file_path": {"type": "string"}, "old_string": {"type": "string"},
                              "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
                             ["file_path", "old_string", "new_string"])),
    "Glob": ToolSpec("Glob", "List project files matching a glob pattern such as `src/**/*.java`, newest first.",
                     _schema({"pattern": {"type": "string"},
                              "path": {"type": "string", "description": "Folder to search in (default: project root)"}},
                             ["pattern"])),
    "Grep": ToolSpec("Grep", "Search project files with a regular expression. output_mode `files_with_matches` "
                     "(default) lists files; `content` lists matching lines as `path:line:text`.",
                     _schema({"pattern": {"type": "string"}, "path": {"type": "string"},
                              "glob": {"type": "string", "description": "Only files matching this glob, e.g. `*.java`"},
                              "output_mode": {"type": "string", "enum": ["files_with_matches", "content"]},
                              "case_insensitive": {"type": "boolean"}}, ["pattern"])),
    "Bash": ToolSpec("Bash", "Run one Maven command in the project root, e.g. `mvn -q test-compile`. Only single "
                     "`mvn ...` commands are allowed.",
                     _schema({"command": {"type": "string"}}, ["command"])),
}


class ToolBox:
    """The tools of one session, confined to `project` and to the names in `allowed`."""

    def __init__(self, project: Path, allowed: tuple[str, ...]):
        self.project, self.allowed = Path(project).resolve(), tuple(allowed)

    def specs(self) -> list[ToolSpec]:
        return [SPECS[name] for name in self.allowed]

    def run(self, call_id: str, name: str, tool_input: dict) -> ToolResult:
        if not isinstance(tool_input, dict):
            return ToolResult(call_id, "The tool input must be a JSON object.", True)
        spec = SPECS.get(name)
        if spec is not None:
            problem = _invalid(spec, tool_input)
            if problem:
                return ToolResult(call_id, problem, True)
        allowed, reason = check_tool_use(self.project, name, tool_input, self.allowed)
        if not allowed:
            return ToolResult(call_id, reason, True)
        try:
            return ToolResult(call_id, getattr(self, "_" + name.lower())(**tool_input))
        except ToolError as error:
            return ToolResult(call_id, str(error), True)
        except OSError as error:
            return ToolResult(call_id, f"{type(error).__name__}: {error}", True)

    # --- the tools --------------------------------------------------------------------

    def _read(self, file_path: str, offset: int = 1, limit: int = MAX_READ_LINES) -> str:
        path = self._file(file_path)
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(offset, 1)
        chosen = lines[start - 1:start - 1 + max(min(limit, MAX_READ_LINES), 1)]
        if not chosen:
            return f"(no lines from {start}; the file has {len(lines)} lines)"
        text = "\n".join(f"{start + i}\t{line[:MAX_LINE_CHARS]}" for i, line in enumerate(chosen))
        rest = len(lines) - (start - 1 + len(chosen))
        return text + (f"\n({rest} more lines; read on with offset {start + len(chosen)})" if rest > 0 else "")

    def _write(self, file_path: str, content: str) -> str:
        path = self._path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        path.write_text(content, encoding="utf-8", newline="")
        return f"{'Replaced' if existed else 'Created'} {self._rel(path)} ({len(content.splitlines())} lines)"

    def _edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        path = self._file(file_path)
        text = path.read_text(encoding="utf-8")
        count = text.count(old_string) if old_string else 0
        if count == 0:
            raise ToolError(f"old_string was not found in {self._rel(path)}; Read the file and copy the text exactly.")
        if count > 1 and not replace_all:
            raise ToolError(f"old_string occurs {count} times in {self._rel(path)}; add surrounding lines to make "
                            "it unique, or set replace_all.")
        path.write_text(text.replace(old_string, new_string), encoding="utf-8", newline="")
        return f"Edited {self._rel(path)} ({count} replacement{'s' if count > 1 else ''})"

    def _glob(self, pattern: str, path: str | None = None) -> str:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ToolError("The pattern must be relative to the search folder and stay inside the project.")
        base = self._dir(path)
        found = [p for p in base.glob(pattern) if p.is_file() and not _skipped(p, base)]
        found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        lines = [self._rel(p) for p in found[:MAX_MATCHES]]
        if len(found) > MAX_MATCHES:
            lines.append(f"({len(found) - MAX_MATCHES} more; narrow the pattern)")
        return "\n".join(lines) or "No files match."

    def _grep(self, pattern: str, path: str | None = None, glob: str | None = None,
              output_mode: str = "files_with_matches", case_insensitive: bool = False) -> str:
        try:
            regex = re.compile(pattern, re.IGNORECASE if case_insensitive else 0)
        except re.error as error:
            raise ToolError(f"Invalid regular expression: {error}") from error
        base = self._dir(path)
        files = [base] if base.is_file() else sorted(p for p in base.rglob("*") if p.is_file() and not _skipped(p, base))
        lines: list[str] = []
        for file in files:
            if glob and not fnmatch.fnmatch(file.name, glob) and not fnmatch.fnmatch(self._rel(file), glob):
                continue
            try:
                text = file.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if output_mode == "content":
                lines += [f"{self._rel(file)}:{n}:{line[:MAX_LINE_CHARS]}"
                          for n, line in enumerate(text.splitlines(), 1) if regex.search(line)]
            elif regex.search(text):
                lines.append(self._rel(file))
            if len(lines) > MAX_MATCHES:
                return "\n".join(lines[:MAX_MATCHES]) + "\n(more matches; narrow the search)"
        return "\n".join(lines) or "No matches."

    def _bash(self, command: str) -> str:
        command = command.strip().removeprefix(f'cd "{self.project}" && ').removeprefix(f"cd {self.project} && ")
        try:
            done = subprocess.run(command, shell=True, cwd=self.project, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=COMMAND_TIMEOUT_SECONDS,
                                  env=toolchain.environment())
        except subprocess.TimeoutExpired:
            raise ToolError(f"The command ran longer than {COMMAND_TIMEOUT_SECONDS // 60} minutes and was stopped.")
        output = (done.stdout or "") + (done.stderr or "")
        if len(output) > MAX_COMMAND_OUTPUT:
            output = "(output shortened to its end)\n" + output[-MAX_COMMAND_OUTPUT:]
        return f"Exit code {done.returncode}\n{output}".rstrip()

    # --- paths --------------------------------------------------------------------------

    def _path(self, given: str) -> Path:
        path = Path(given)
        return (path if path.is_absolute() else self.project / path).resolve()

    def _file(self, given: str) -> Path:
        path = self._path(given)
        if not path.is_file():
            raise ToolError(f"{given} is not a file in the project.")
        return path

    def _dir(self, given: str | None) -> Path:
        path = self._path(given) if given else self.project
        if not path.exists():
            raise ToolError(f"{given} does not exist in the project.")
        return path

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.project).as_posix()


class ToolError(Exception):
    """A tool call that cannot be done as asked; its message goes back to the agent."""


def _skipped(path: Path, base: Path) -> bool:
    return any(part in SKIPPED_DIRS for part in path.relative_to(base).parts[:-1])


_TYPES = {"string": str, "integer": int, "boolean": bool}


def _invalid(spec: ToolSpec, tool_input: dict) -> str:
    """Check the input against the tool's schema; a cut-off or malformed call must never run."""
    properties = spec.schema["properties"]
    unknown = set(tool_input) - set(properties)
    if unknown:
        return f"{spec.name} has no parameter {', '.join(sorted(unknown))}."
    missing = [name for name in spec.schema["required"] if name not in tool_input]
    if missing:
        return f"{spec.name} needs {', '.join(missing)}; the call was not run."
    for name, value in tool_input.items():
        wanted = _TYPES[properties[name]["type"]]
        if not isinstance(value, wanted) or (wanted is int and isinstance(value, bool)):
            return f"{spec.name}: {name} must be of type {properties[name]['type']}."
        allowed = properties[name].get("enum")
        if allowed and value not in allowed:
            return f"{spec.name}: {name} must be one of {', '.join(allowed)}."
    return ""
