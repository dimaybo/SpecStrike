"""The agent adapter: one test-writer session per tag.

`generate` depends only on the `Agent` / `AgentSession` protocols; `ClaudeAgent` is the real
adapter over the Claude Agent SDK, and tests substitute a fake.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class AgentResult:
    text: str
    """The session's final message, which ends with the report."""
    cost_usd: float


class AgentSession(Protocol):
    def run(self, prompt: str) -> AgentResult: ...

    def follow_up(self, prompt: str) -> AgentResult:
        """Continue the same conversation, e.g. with compiler errors to fix."""
        ...


class Agent(Protocol):
    def start(self, system_prompt: str, project: Path) -> AgentSession: ...


READ_ONLY_TOOLS = ("Read", "Glob", "Grep")
AGENT_TOOLS = READ_ONLY_TOOLS + ("Write", "Edit", "Bash")


@dataclass(frozen=True)
class AgentSettings:
    model: str = "claude-sonnet-5-5"
    effort: str = "medium"
    max_turns: int = 60
    max_budget_usd: float = 3.0
    tools: tuple[str, ...] = AGENT_TOOLS


class ClaudeAgent:
    """Runs sessions through the Claude Agent SDK, confined to the project folder."""

    def __init__(self, settings: AgentSettings | None = None) -> None:
        self.settings = settings or AgentSettings()

    def start(self, system_prompt: str, project: Path) -> AgentSession:
        return _ClaudeSession(self.settings, system_prompt, Path(project).resolve())


class _ClaudeSession:
    def __init__(self, settings: AgentSettings, system_prompt: str, project: Path) -> None:
        self.settings, self.system_prompt, self.project = settings, system_prompt, project
        self.session_id: str | None = None

    def run(self, prompt: str) -> AgentResult:
        return asyncio.run(self._query(prompt))

    def follow_up(self, prompt: str) -> AgentResult:
        return asyncio.run(self._query(prompt, resume=self.session_id))

    def _options(self, resume: str | None):
        from claude_agent_sdk import ClaudeAgentOptions

        return ClaudeAgentOptions(
            system_prompt=self.system_prompt,
            model=self.settings.model,
            effort=self.settings.effort,
            max_turns=self.settings.max_turns,
            max_budget_usd=self.settings.max_budget_usd,
            cwd=str(self.project),
            tools=list(self.settings.tools),
            # Nothing is pre-approved: an allowed_tools entry would bypass check_tool_use.
            allowed_tools=[],
            can_use_tool=self._can_use_tool,
            setting_sources=[],
            resume=resume,
        )

    async def _query(self, prompt: str, resume: str | None = None) -> AgentResult:
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, query

        last_text, cost = "", 0.0
        async for message in query(prompt=_as_stream(prompt), options=self._options(resume)):
            if isinstance(message, AssistantMessage):
                texts = [block.text for block in message.content if isinstance(block, TextBlock)]
                if texts:
                    last_text = "\n".join(texts)
            elif isinstance(message, ResultMessage):
                self.session_id = message.session_id
                cost = message.total_cost_usd or 0.0
                if getattr(message, "result", None):
                    last_text = message.result
        return AgentResult(text=last_text, cost_usd=cost)

    async def _can_use_tool(self, tool_name, tool_input, context):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        allowed, reason = check_tool_use(self.project, tool_name, tool_input, self.settings.tools)
        return PermissionResultAllow() if allowed else PermissionResultDeny(message=reason)


async def _as_stream(prompt: str):
    """`can_use_tool` needs streaming input mode."""
    yield {"type": "user", "message": {"role": "user", "content": prompt}}


def check_tool_use(project: Path, tool_name: str, tool_input: dict,
                   tools: tuple[str, ...] = None) -> tuple[bool, str]:
    """The agent may use `tools` (default: read and write inside the project and run Maven); nothing else."""
    if tool_name not in (AGENT_TOOLS if tools is None else tools):
        return False, f"{tool_name} is not available in test-writer sessions."
    if tool_name == "Bash":
        command = str(tool_input.get("command", "")).strip()
        command = command.removeprefix(f'cd "{project}" && ').removeprefix(f"cd {project} && ")
        if command.startswith("mvn ") and not any(sep in command for sep in ("&&", "||", ";", "|", "`", "$(")):
            return True, ""
        return False, ("Bash runs only single `mvn ...` commands in the project root. "
                       "Use Read, Glob and Grep to inspect files and Write or Edit to change them.")
    path = tool_input.get("file_path") or tool_input.get("path")
    if path is not None:
        target = (project / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
        if project != target and project not in target.parents:
            return False, f"Only files inside {project} may be accessed."
    return True, ""


class ClaudeDiagnoser:
    """Read-only diagnosis sessions: the agent reads the project and answers; it changes nothing."""

    def __init__(self, system_prompt: str, settings: AgentSettings | None = None) -> None:
        self.system_prompt = system_prompt
        self.settings = settings or AgentSettings(effort="low", max_turns=30, max_budget_usd=1.0,
                                                  tools=READ_ONLY_TOOLS)

    def diagnose(self, project: Path, tag: str, prompt: str) -> tuple[str, float]:
        result = _ClaudeSession(self.settings, self.system_prompt, Path(project).resolve()).run(prompt)
        return result.text, result.cost_usd


class ClaudePlanner:
    """Planning sessions without tools: everything the agent needs is in the prompt."""

    def __init__(self, system_prompt: str, settings: AgentSettings | None = None) -> None:
        self.system_prompt = system_prompt
        self.settings = settings or AgentSettings(effort="low", max_turns=3, max_budget_usd=0.5, tools=())

    def propose(self, prompt: str) -> tuple[str, float]:
        result = _ClaudeSession(self.settings, self.system_prompt, Path.cwd().resolve()).run(prompt)
        return result.text, result.cost_usd
