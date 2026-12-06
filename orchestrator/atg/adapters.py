"""The agents, builds and runners for every step, on the Claude Agent SDK (`sdk`) or on our own loop
(`anthropic`). Shared by the CLI, the benchmark and the app's server."""
from __future__ import annotations

from pathlib import Path

from atg.agent import READ_ONLY_TOOLS, AgentSettings, ClaudeAgent, ClaudeDiagnoser, ClaudePlanner
from atg.benchmark import Adapters
from atg.build import MavenBuild, MavenRunner
from atg.fix import fixer_prompt
from atg.generate import core_files
from atg.init import HttpProber
from atg.progress import NO_PROGRESS, Progress
from atg.run import Fixing
from atg.paths import resource_root

REPO_ROOT = resource_root()
PROVIDERS = ("sdk", "anthropic")
PLAN_SETTINGS = AgentSettings(effort="low", max_turns=3, max_budget_usd=0.5, tools=())
DIAGNOSE_SETTINGS = AgentSettings(effort="low", max_turns=30, max_budget_usd=1.0, tools=READ_ONLY_TOOLS)


def prompt(name: str) -> str:
    return (REPO_ROOT / "agent" / name).read_text(encoding="utf-8")


def make_adapters(provider: str, template: Path, fix: bool = True, progress: Progress = NO_PROGRESS,
                  anthropic_client=None) -> Adapters:
    """With our own loop, `progress` also stops a session between turns; SDK sessions stop after they end."""
    writer = prompt("test-writer.md")
    if provider == "sdk":
        agent = ClaudeAgent(AgentSettings())
        planner = ClaudePlanner(prompt("plan-writer.md"), PLAN_SETTINGS)
        diagnoser = ClaudeDiagnoser(prompt("failure-diagnoser.md"), DIAGNOSE_SETTINGS)
    elif provider == "anthropic":
        from atg.anthropic_provider import AnthropicProvider
        from atg.loop import LoopAgent, LoopDiagnoser, LoopPlanner

        client = AnthropicProvider(anthropic_client)
        client.check(AgentSettings.model)
        agent = LoopAgent(client, AgentSettings(), progress)
        planner = LoopPlanner(client, prompt("plan-writer.md"), PLAN_SETTINGS, progress)
        diagnoser = LoopDiagnoser(client, prompt("failure-diagnoser.md"), DIAGNOSE_SETTINGS, progress)
    else:
        raise ValueError(f"unknown provider {provider}; choose from {', '.join(PROVIDERS)}")
    fixing = None
    if fix:
        fixing = Fixing(agent, MavenBuild(), fixer_prompt(prompt("test-fixer.md"), writer), core_files(template))
    return Adapters(planner=planner, writer_prompt=writer, agent=agent, build=MavenBuild(), diagnoser=diagnoser,
                    runner=MavenRunner, fixing=fixing, prober=HttpProber())
