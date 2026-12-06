"""Our own agent loop: the same sessions as `atg.agent`'s Claude Agent SDK adapters, for any AI provider.

The loop owns everything that must not differ between providers: which tools a session has, the
permission gate (`ToolBox`), the turn and budget caps, and what a session returns. A `Provider` only
turns a conversation into model turns and prices them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from atg.agent import READ_ONLY_TOOLS, AgentResult, AgentSettings
from atg.progress import NO_PROGRESS, Progress
from atg.tools import ToolBox, ToolResult, ToolSpec

CUT_OFF = ("Your answer was cut off at the output limit before this call was complete, so it was not run. "
           "Write large files in parts: Write the first part, then Edit to add the rest.")
STOPPED = "Not run: the session reached its {limit} and stopped."


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class Turn:
    """One model response."""
    text: str
    calls: list[ToolCall] = field(default_factory=list)
    stop: str = "end"
    """`end`, `tool_use`, `max_tokens` (cut off) or `refusal`."""
    cost_usd: float = 0.0


class Conversation(Protocol):
    def send(self, text: str | None, results: list[ToolResult]) -> Turn:
        """Add the user's text and/or the results of the last turn's calls; return the model's next turn."""
        ...


class Provider(Protocol):
    def conversation(self, system: str, tools: list[ToolSpec], settings: AgentSettings) -> Conversation: ...


class LoopAgent:
    """`Agent` over our own loop: one session per tag, confined to the project folder."""

    def __init__(self, provider: Provider, settings: AgentSettings | None = None,
                 progress: Progress = NO_PROGRESS):
        self.provider, self.settings, self.progress = provider, settings or AgentSettings(), progress

    def start(self, system_prompt: str, project: Path) -> "LoopSession":
        return LoopSession(self.provider, self.settings, system_prompt, Path(project), self.progress)


class LoopSession:
    def __init__(self, provider: Provider, settings: AgentSettings, system_prompt: str, project: Path,
                 progress: Progress = NO_PROGRESS):
        self.settings, self.progress = settings, progress
        self.tools = ToolBox(project, settings.tools)
        self.conversation = provider.conversation(system_prompt, self.tools.specs(), settings)
        self.turns, self.cost_usd = 0, 0.0
        self.pending: list[ToolCall] = []
        """Calls of a turn the session stopped at; their results go out with the next message."""

    def run(self, prompt: str) -> AgentResult:
        return self._drive(prompt)

    def follow_up(self, prompt: str) -> AgentResult:
        """Continue the same conversation; a follow-up gets a fresh turn and budget allowance."""
        self.turns, self.cost_usd = 0, 0.0
        return self._drive(prompt)

    def _drive(self, prompt: str) -> AgentResult:
        results = [ToolResult(c.id, STOPPED.format(limit="limit"), True) for c in self.pending]
        self.pending = []
        cost, last_text = 0.0, ""
        self.progress.check()
        turn = self.conversation.send(prompt, results)
        while True:
            self.turns += 1
            cost += turn.cost_usd
            self.cost_usd += turn.cost_usd
            last_text = turn.text or last_text
            if not turn.calls:
                break
            if turn.stop == "max_tokens":
                results = [ToolResult(c.id, CUT_OFF, True) for c in turn.calls]
            elif self.turns >= self.settings.max_turns or self.cost_usd >= self.settings.max_budget_usd:
                self.pending = turn.calls
                break
            else:
                results = [self.tools.run(c.id, c.name, c.input) for c in turn.calls]
            if self.progress.cancelled:
                self.pending = []
                self.progress.check()
            turn = self.conversation.send(None, results)
        return AgentResult(text=last_text, cost_usd=cost)


class LoopDiagnoser:
    """Read-only diagnosis sessions over our own loop."""

    def __init__(self, provider: Provider, system_prompt: str, settings: AgentSettings | None = None,
                 progress: Progress = NO_PROGRESS):
        self.provider, self.system_prompt, self.progress = provider, system_prompt, progress
        self.settings = settings or AgentSettings(effort="low", max_turns=30, max_budget_usd=1.0,
                                                  tools=READ_ONLY_TOOLS)

    def diagnose(self, project: Path, tag: str, prompt: str) -> tuple[str, float]:
        result = LoopSession(self.provider, self.settings, self.system_prompt, Path(project),
                             self.progress).run(prompt)
        return result.text, result.cost_usd


class LoopPlanner:
    """Planning sessions without tools: everything the agent needs is in the prompt."""

    def __init__(self, provider: Provider, system_prompt: str, settings: AgentSettings | None = None,
                 progress: Progress = NO_PROGRESS):
        self.provider, self.system_prompt, self.progress = provider, system_prompt, progress
        self.settings = settings or AgentSettings(effort="low", max_turns=3, max_budget_usd=0.5, tools=())

    def propose(self, prompt: str) -> tuple[str, float]:
        result = LoopSession(self.provider, self.settings, self.system_prompt, Path.cwd(), self.progress).run(prompt)
        return result.text, result.cost_usd
