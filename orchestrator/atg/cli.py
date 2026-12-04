"""Command line entry point: `atg <command> ...`."""
from __future__ import annotations

import argparse
import sys

from atg.plan import PlanReport, plan
from atg.repository import SqliteRepository
from atg.spec import SpecError
from atg.sync import SyncReport, sync


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(prog="atg", description="Generate API integration test suites from OpenAPI specs.")
    parser.add_argument("--db", default="atg.db", help="SQLite database file (default: atg.db)")
    commands = parser.add_subparsers(dest="command", required=True)
    sync_parser = commands.add_parser("sync", help="Parse the spec and mark endpoints new, stale or removed")
    sync_parser.add_argument("source", help="Spec URL or file (Swagger 2.0 / OpenAPI 3.x, JSON or YAML)")
    commands.add_parser("plan", help="Derive test scenarios for new and stale endpoints")
    args = parser.parse_args(argv)

    repo = SqliteRepository(args.db)
    try:
        if args.command == "sync":
            print_sync_report(sync(args.source, repo))
        elif args.command == "plan":
            print_plan_report(plan(repo), repo)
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


if __name__ == "__main__":
    sys.exit(main())
