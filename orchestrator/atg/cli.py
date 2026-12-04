"""Command line entry point: `atg <command> ...`."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from atg.agent import AgentSettings, ClaudeAgent
from atg.build import MavenBuild
from atg.generate import GenerateReport, generate
from atg.plan import PlanReport, plan
from atg.repository import SqliteRepository
from atg.spec import SpecError
from atg.sync import SyncReport, sync

REPO_ROOT = Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(prog="atg", description="Generate API integration test suites from OpenAPI specs.")
    parser.add_argument("--db", default="atg.db", help="SQLite database file (default: atg.db)")
    commands = parser.add_subparsers(dest="command", required=True)
    sync_parser = commands.add_parser("sync", help="Parse the spec and mark endpoints new, stale or removed")
    sync_parser.add_argument("source", help="Spec URL or file (Swagger 2.0 / OpenAPI 3.x, JSON or YAML)")
    commands.add_parser("plan", help="Derive test scenarios for new and stale endpoints")
    generate_parser = commands.add_parser("generate", help="Write tests for planned scenarios, one agent session per tag")
    generate_parser.add_argument("--project", required=True, help="Generated Maven project (created from the template if missing)")
    generate_parser.add_argument("--tag", action="append", dest="tags", help="Only this tag (repeatable)")
    generate_parser.add_argument("--template", default=str(REPO_ROOT / "template"))
    generate_parser.add_argument("--instructions", default=str(REPO_ROOT / "agent" / "test-writer.md"))
    generate_parser.add_argument("--model", default=AgentSettings.model)
    generate_parser.add_argument("--effort", default=AgentSettings.effort)
    generate_parser.add_argument("--max-turns", type=int, default=AgentSettings.max_turns)
    generate_parser.add_argument("--max-budget-usd", type=float, default=AgentSettings.max_budget_usd,
                                 help="Spending limit per tag session")
    args = parser.parse_args(argv)

    repo = SqliteRepository(args.db)
    try:
        if args.command == "sync":
            print_sync_report(sync(args.source, repo))
        elif args.command == "plan":
            print_plan_report(plan(repo), repo)
        elif args.command == "generate":
            settings = AgentSettings(model=args.model, effort=args.effort, max_turns=args.max_turns,
                                     max_budget_usd=args.max_budget_usd)
            system_prompt = Path(args.instructions).read_text(encoding="utf-8")
            report = generate(repo, Path(args.project), Path(args.template), system_prompt,
                              ClaudeAgent(settings), MavenBuild(), only_tags=args.tags)
            print_generate_report(report)
            if any(t.status != "ok" for t in report.tags):
                return 1
    except SpecError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    finally:
        repo.close()
    return 0


def print_sync_report(report: SyncReport) -> None:
    sections = [
        ("new", report.new),
        ("stale", report.stale),
        ("updated (no tests yet)", report.updated),
        ("removed", report.removed),
        ("restored", report.restored),
    ]
    print(f"{len(report.unchanged)} unchanged")
    for title, keys in sections:
        if keys:
            print(f"{len(keys)} {title}:")
            for key in sorted(keys):
                print(f"  {key}")
    for old, new in report.possible_renames:
        print(f"possible rename: {old} -> {new}")


def print_plan_report(report: PlanReport, repo: SqliteRepository) -> None:
    print(f"{len(report.planned_endpoints)} endpoints planned, "
          f"{len(report.added)} scenarios added, {len(report.retired)} retired")
    for key in report.planned_endpoints:
        print(key)
        for scenario in repo.scenarios(key):
            if scenario.status != "retired":
                print(f"  {scenario.id:<8} {scenario.type:<15} {scenario.intent}")


def print_generate_report(report: GenerateReport) -> None:
    if report.branch is None:
        print("Nothing to generate: no new scenarios or stale endpoints.")
        return
    print(f"branch {report.branch}")
    for tag in report.tags:
        line = f"{tag.tag}: {tag.status}, {len(tag.implemented)} implemented, ${tag.cost_usd:.2f}"
        print(line + (f" ({tag.reason})" if tag.reason else ""))
        for scenario_id, reason in tag.skipped.items():
            print(f"  skipped {scenario_id}: {reason}")
        for request in tag.core_requests:
            print(f"  core request: {request}")
        for doubt in tag.spec_doubts:
            print(f"  spec doubt: {doubt}")
    print(f"total ${sum(t.cost_usd for t in report.tags):.2f}")


if __name__ == "__main__":
    sys.exit(main())
