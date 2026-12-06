"""Command line entry point: `atg <command> ...`."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from atg.agent import READ_ONLY_TOOLS, AgentSettings, ClaudeAgent, ClaudeDiagnoser, ClaudePlanner
from atg.benchmark import (Adapters, BenchmarkError, Scorecard, load_case, metrics, rescore, run_case, save,
                           write_results)
from atg.ci import DEFAULT_TARGETS as CI_DEFAULT_TARGETS, TARGETS as CI_TARGETS, CiError, CiReport, ci
from atg.build import MavenBuild, MavenRunner, TestRunError
from atg.generate import GenerateReport, generate
from atg.init import ConsolePrompter, HttpProber, InitError, init, project_default_role, project_roles
from atg.plan import PlanReport, plan
from atg.report import Report, build_report, render_markdown
from atg.review import DEFAULT_FILE as REVIEW_FILE, ReviewReport, review
from atg.fix import fixer_prompt
from atg.generate import core_files
from atg.run import Fixing, RunReport, run
from atg.repository import SqliteRepository
from atg.roles import RolesError, apply_permissions, load_roles
from atg.spec import SpecError
from atg.sync import SyncReport, sync

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCHMARK = REPO_ROOT / "benchmark"


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(prog="atg", description="Generate API integration test suites from OpenAPI specs.")
    parser.add_argument("--db", default="atg.db", help="SQLite database file (default: atg.db)")
    commands = parser.add_subparsers(dest="command", required=True)
    init_parser = commands.add_parser("init", help="Set up a project: spec, environment, auth; then sync and plan")
    init_parser.add_argument("--spec", help="Spec URL or file (asked when missing)")
    init_parser.add_argument("--env", help="Environment name; on an existing project, adds this environment")
    init_parser.add_argument("--template", default=str(REPO_ROOT / "template"))
    init_parser.add_argument("--roles", help="Roles file (JSON or YAML): test accounts per role, ${ENV} secrets "
                                             "and permission rules, instead of the auth questions")
    sync_parser = commands.add_parser("sync", help="Parse the spec and mark endpoints new, stale or removed")
    sync_parser.add_argument("source", help="Spec URL or file (Swagger 2.0 / OpenAPI 3.x, JSON or YAML)")
    plan_parser = commands.add_parser(
        "plan", help="Derive test scenarios for new and stale endpoints; the agent adds scenarios, "
                     "dependencies and role permissions")
    plan_parser.add_argument("--no-agent", action="store_true", help="Only the scenarios derived from the spec")
    plan_parser.add_argument("--review", action="store_true",
                             help="Then edit the plan in a YAML file: exclude or correct scenarios, change "
                                  "dependencies, confirm role permissions")
    plan_parser.add_argument("--review-file", default=REVIEW_FILE)
    plan_parser.add_argument("--instructions", default=str(REPO_ROOT / "agent" / "plan-writer.md"))
    plan_parser.add_argument("--model", default=AgentSettings.model)
    plan_parser.add_argument("--effort", default="low")
    plan_parser.add_argument("--max-budget-usd", type=float, default=0.5, help="Spending limit per tag session")
    generate_parser = commands.add_parser("generate", help="Write tests for planned scenarios, one agent session per tag")
    generate_parser.add_argument("--project", help="Generated Maven project (default: the one from atg init)")
    generate_parser.add_argument("--tag", action="append", dest="tags", help="Only this tag (repeatable)")
    generate_parser.add_argument("--template", default=str(REPO_ROOT / "template"))
    generate_parser.add_argument("--instructions", default=str(REPO_ROOT / "agent" / "test-writer.md"))
    generate_parser.add_argument("--model", default=AgentSettings.model)
    generate_parser.add_argument("--effort", default=AgentSettings.effort)
    generate_parser.add_argument("--max-turns", type=int, default=AgentSettings.max_turns)
    generate_parser.add_argument("--max-budget-usd", type=float, default=AgentSettings.max_budget_usd,
                                 help="Spending limit per tag session")
    run_parser = commands.add_parser("run", help="Run the suite, rerun failures and classify every failure")
    run_parser.add_argument("--project", help="Generated Maven project (default: the one from atg init)")
    run_parser.add_argument("--env", help="Environment to run against (default: the one from atg init)")
    run_parser.add_argument("--instructions", default=str(REPO_ROOT / "agent" / "failure-diagnoser.md"))
    run_parser.add_argument("--model", default=AgentSettings.model)
    run_parser.add_argument("--effort", default="low")
    run_parser.add_argument("--max-budget-usd", type=float, default=1.0, help="Spending limit per diagnosis session")
    run_parser.add_argument("--no-fix", action="store_true", help="Diagnose only; leave test bugs and flaky tests")
    run_parser.add_argument("--fix-instructions", default=str(REPO_ROOT / "agent" / "test-fixer.md"))
    run_parser.add_argument("--fix-model", default=AgentSettings.model)
    run_parser.add_argument("--fix-effort", default=AgentSettings.effort)
    run_parser.add_argument("--fix-budget-usd", type=float, default=AgentSettings.max_budget_usd,
                            help="Spending limit per fix session")
    run_parser.add_argument("--template", default=str(REPO_ROOT / "template"))
    bench_parser = commands.add_parser(
        "benchmark", help="Run the whole flow on the benchmark APIs and score it (uses real AI sessions)")
    bench_parser.add_argument("--case", action="append", dest="cases",
                              help="Case name from benchmark/cases (repeatable; default: all)")
    bench_parser.add_argument("--label", default="run", help="Name for this result, e.g. sdk-sonnet")
    bench_parser.add_argument("--baseline", help="Earlier result JSON to compare with")
    bench_parser.add_argument("--no-fix", action="store_true", help="Skip fixing; diagnose only")
    bench_parser.add_argument("--provider", choices=("sdk", "anthropic"), default="sdk",
                              help="sdk: the Claude Agent SDK (Claude Code login); anthropic: our own loop on the "
                                   "Messages API (ANTHROPIC_API_KEY)")
    bench_parser.add_argument("--rescore", metavar="RESULT_JSON",
                              help="Check an earlier result's diagnoses against the current answer keys; no AI calls")
    bench_parser.add_argument("--run-dir", help="With --rescore: the run's folder, when the result does not name it")
    bench_parser.add_argument("--workdir", default=str(BENCHMARK / "runs"))
    bench_parser.add_argument("--results", default=str(BENCHMARK / "results"))
    bench_parser.add_argument("--template", default=str(REPO_ROOT / "template"))
    ci_parser = commands.add_parser("ci", help="Write CI files (Dockerfile, Jenkinsfile, GitHub Actions, GitLab) "
                                               "into the project on a ci/... branch")
    ci_parser.add_argument("--project", help="Generated Maven project (default: the one from atg init)")
    ci_parser.add_argument("--target", action="append", dest="targets", choices=CI_TARGETS,
                           help=f"Repeatable; default: {', '.join(CI_DEFAULT_TARGETS)}")
    ci_parser.add_argument("--env", help="Environment the jobs test by default (default: qa, or the only one)")
    ci_parser.add_argument("--force", action="store_true", help="Replace CI files that already exist")
    report_parser = commands.add_parser("report", help="Write coverage, last run, spec drift and agent notes as Markdown")
    report_parser.add_argument("--out", default="atg-report.md", help="Markdown file (default: atg-report.md)")
    report_parser.add_argument("--run", type=int, dest="run_id", help="Run to report (default: the latest)")
    args = parser.parse_args(argv)
    if args.command == "benchmark":
        return benchmark(args)

    repo = SqliteRepository(args.db)
    try:
        if args.command in ("generate", "run", "ci"):
            args.project = args.project or repo.setting("project")
            if not args.project:
                print("error: no project; pass --project or run atg init first", file=sys.stderr)
                return 2
        if args.command == "init":
            roles_file = load_roles(Path(args.roles)) if args.roles else None
            init(ConsolePrompter(), repo, Path(args.template), HttpProber(), spec=args.spec, env=args.env,
                 roles_file=roles_file)
        elif args.command == "sync":
            print_sync_report(sync(args.source, repo))
        elif args.command == "plan":
            planner = None
            if not args.no_agent:
                settings = AgentSettings(model=args.model, effort=args.effort, max_turns=3,
                                         max_budget_usd=args.max_budget_usd, tools=())
                planner = ClaudePlanner(Path(args.instructions).read_text(encoding="utf-8"), settings)
            if repo.setting("roles_file"):
                applied = apply_permissions(repo, load_roles(Path(repo.setting("roles_file"))))
                if applied:
                    print(f"roles file: {applied} role permissions set by its rules")
            project = repo.setting("project")
            roles = project_roles(Path(project)) if project else []
            default_role = project_default_role(Path(project), repo.setting("env")) if project else None
            report = plan(repo, planner, roles, default_role)
            print_plan_report(report, repo)
            if any(result.error for result in report.agent):
                return 1
            if args.review:
                print_review_report(review(repo, ConsolePrompter(), Path(args.review_file), roles, default_role))
        elif args.command == "generate":
            settings = AgentSettings(model=args.model, effort=args.effort, max_turns=args.max_turns,
                                     max_budget_usd=args.max_budget_usd)
            system_prompt = Path(args.instructions).read_text(encoding="utf-8")
            report = generate(repo, Path(args.project), Path(args.template), system_prompt,
                              ClaudeAgent(settings), MavenBuild(), only_tags=args.tags)
            print_generate_report(report)
            if any(t.status != "ok" for t in report.tags):
                return 1
        elif args.command == "run":
            settings = AgentSettings(model=args.model, effort=args.effort, max_turns=30,
                                     max_budget_usd=args.max_budget_usd, tools=READ_ONLY_TOOLS)
            diagnoser = ClaudeDiagnoser(Path(args.instructions).read_text(encoding="utf-8"), settings)
            fixing = None
            if not args.no_fix:
                fix_settings = AgentSettings(model=args.fix_model, effort=args.fix_effort,
                                             max_budget_usd=args.fix_budget_usd)
                prompt = fixer_prompt(Path(args.fix_instructions).read_text(encoding="utf-8"),
                                      (REPO_ROOT / "agent" / "test-writer.md").read_text(encoding="utf-8"))
                fixing = Fixing(ClaudeAgent(fix_settings), MavenBuild(), prompt, core_files(Path(args.template)))
            report = run(repo, Path(args.project), MavenRunner(args.env or repo.setting("env")), diagnoser, fixing)
            print_run_report(report)
            if not report.ok:
                return 1
        elif args.command == "ci":
            report = ci(Path(args.project), tuple(args.targets or CI_DEFAULT_TARGETS), args.env, args.force)
            print_ci_report(report)
        elif args.command == "report":
            report = build_report(repo, args.run_id)
            Path(args.out).write_text(render_markdown(report), encoding="utf-8")
            print_report_summary(report, args.out)
    except (EOFError, KeyboardInterrupt):
        print("\ncancelled", file=sys.stderr)
        return 130
    except (TestRunError, InitError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except (SpecError, RolesError, CiError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    finally:
        repo.close()
    return 0


def benchmark(args) -> int:
    paths = sorted((BENCHMARK / "cases").glob("*.yaml"))
    try:
        cases = [load_case(p) for p in paths]
    except BenchmarkError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.cases:
        unknown = set(args.cases) - {c.name for c in cases}
        if unknown:
            print(f"error: unknown cases {', '.join(sorted(unknown))}; known: "
                  f"{', '.join(c.name for c in cases)}", file=sys.stderr)
            return 2
        cases = [c for c in cases if c.name in args.cases]
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline else None
    if args.rescore:
        data = json.loads(Path(args.rescore).read_text(encoding="utf-8"))
        run_dir = args.run_dir or data["settings"].get("run_dir")
        if not run_dir:
            print("error: the result does not name its run folder; pass --run-dir", file=sys.stderr)
            return 2
        data["settings"]["run_dir"] = str(Path(run_dir).resolve())
        json_path, md_path = save(rescore(data, Path(run_dir), {c.name: c for c in cases}), Path(args.rescore),
                                  baseline)
        print(f"rescored: {md_path}")
        return 0

    template = Path(args.template)
    try:
        adapters = make_adapters(args.provider, template, fix=not args.no_fix)
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    run_dir = Path(args.workdir) / f"{datetime.now():%Y%m%d-%H%M%S}-{args.label}"
    settings = {"provider": "claude-agent-sdk" if args.provider == "sdk" else "own-loop-anthropic",
                "model": AgentSettings.model, "fix": not args.no_fix,
                "run_dir": str(run_dir.resolve())}
    cards: list[Scorecard] = []
    for case in cases:
        print(f"{case.name}: running init, plan, generate and run in {run_dir / case.name}", flush=True)
        card = run_case(case, run_dir / case.name, template, adapters)
        cards.append(card)
        m = metrics(card)
        print(f"{case.name}: " + (f"stopped: {card.error}; " if card.error else "") +
              f"coverage {_pct(m['coverage'])}, pass rate {_pct(m['pass_rate'])}, "
              f"diagnoses agreeing {len(card.agreed)}/{len(card.scored)} ({len(card.unscored)} not in the key), "
              f"${m['cost_usd']:.2f}, {m['minutes']} min", flush=True)
    json_path, md_path = write_results(cards, args.label, Path(args.results), settings, baseline)
    print(f"results: {md_path} and {json_path.name}")
    return 1 if any(c.error for c in cards) else 0


def make_adapters(provider: str, template: Path, fix: bool = True) -> Adapters:
    """The agents for every step, on the Claude Agent SDK (`sdk`) or on our own loop (`anthropic`)."""
    prompt = lambda name: (REPO_ROOT / "agent" / name).read_text(encoding="utf-8")
    writer = prompt("test-writer.md")
    plan_settings = AgentSettings(effort="low", max_turns=3, max_budget_usd=0.5, tools=())
    diagnose_settings = AgentSettings(effort="low", max_turns=30, max_budget_usd=1.0, tools=READ_ONLY_TOOLS)
    if provider == "sdk":
        agent = ClaudeAgent(AgentSettings())
        planner = ClaudePlanner(prompt("plan-writer.md"), plan_settings)
        diagnoser = ClaudeDiagnoser(prompt("failure-diagnoser.md"), diagnose_settings)
    else:
        from atg.anthropic_provider import AnthropicProvider
        from atg.loop import LoopAgent, LoopDiagnoser, LoopPlanner

        client = AnthropicProvider()
        client.check(AgentSettings.model)
        agent = LoopAgent(client, AgentSettings())
        planner = LoopPlanner(client, prompt("plan-writer.md"), plan_settings)
        diagnoser = LoopDiagnoser(client, prompt("failure-diagnoser.md"), diagnose_settings)
    fixing = None
    if fix:
        fixing = Fixing(agent, MavenBuild(), fixer_prompt(prompt("test-fixer.md"), writer), core_files(template))
    return Adapters(planner=planner, writer_prompt=writer, agent=agent, build=MavenBuild(), diagnoser=diagnoser,
                    runner=MavenRunner, fixing=fixing, prober=HttpProber())


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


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
                notes = [n for n in ("agent" if scenario.origin == "agent" else "",
                                     "excluded" if scenario.status == "excluded" else "",
                                     "reviewed" if scenario.reviewed else "") if n]
                suffix = f" ({', '.join(notes)})" if notes else ""
                print(f"  {scenario.id:<8} {scenario.type:<15} {scenario.intent}{suffix}")
    for result in report.agent:
        if result.error:
            print(f"{result.tag}: planning failed ({result.error}); its endpoints are planned again next time")
            continue
        print(f"{result.tag}: agent added {len(result.added)} scenarios, retired {len(result.retired)}, "
              f"proposed {result.dependencies} dependencies and {result.permissions} permissions")
        for line in result.rejected:
            print(f"  rejected: {line}")
    proposed = [p for p in repo.permissions() if not p.confirmed]
    if proposed:
        print(f"{len(proposed)} proposed role permissions are not used until confirmed: atg plan --review")
    if report.agent:
        print(f"planning cost ${report.cost_usd:.2f}")


def print_review_report(report: ReviewReport) -> None:
    print(f"review applied: {len(report.edited)} scenarios edited, {len(report.excluded)} excluded, "
          f"{len(report.restored)} restored, {report.dependencies_changed} dependencies changed, "
          f"{report.permissions_confirmed} permissions confirmed")
    if report.plan and (report.plan.added or report.plan.retired):
        print(f"role scenarios: {len(report.plan.added)} added, {len(report.plan.retired)} retired")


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


def print_run_report(report: RunReport) -> None:
    print(f"run {report.run_id}: {report.passed}/{report.total} test runs passed on the first attempt")
    by_class: dict[str, list[tuple[str, str]]] = {}
    for scenario_id, (class_, reason) in report.diagnoses.items():
        by_class.setdefault(class_, []).append((scenario_id, reason))
    for class_ in ("test-bug", "flaky", "api-bug", "spec-mismatch", "environment", "blocked", "undiagnosed"):
        entries = sorted(by_class.get(class_, []), key=lambda e: int(e[0].removeprefix("SCN-")))
        if entries:
            print(f"{class_} ({len(entries)}):")
            for scenario_id, reason in entries:
                print(f"  {scenario_id:<8} {reason}")
    for test in report.untracked_failures:
        print(f"failing test without a scenario ID: {test}")
    if report.cost_usd:
        print(f"diagnosis cost ${report.cost_usd:.2f}")
    fix = report.fix
    if fix is not None and fix.skipped:
        print(f"fixes skipped: {fix.skipped}")
    elif fix is not None and fix.outcomes:
        print(f"fixes on branch {fix.branch}:")
        for case_id, (outcome, detail) in sorted(fix.outcomes.items(), key=lambda e: (e[0][:2], int(e[0].split("-")[1]))):
            print(f"  {case_id:<8} {outcome:<10} {detail}")
        print(f"fix cost ${fix.cost_usd:.2f}")


def print_ci_report(report: CiReport) -> None:
    if report.branch:
        print(f"branch {report.branch}: " + ", ".join(report.written))
    if report.kept:
        print("kept (already there; --force replaces them): " + ", ".join(report.kept))
    if report.secrets:
        print("create these secrets in your CI system: " + ", ".join(report.secrets))
    print("see CI.md in the project; merge the branch after review")


def print_report_summary(report: Report, out: str) -> None:
    t = report.total
    print(f"endpoints automated {t.automated}/{t.endpoints}, scenarios implemented {t.implemented}/{t.scenarios}")
    if report.run is not None:
        failing = sum(len(entries) for entries in report.run.failures.values())
        print(f"run {report.run.id}: {report.run.passed}/{report.run.total} passed, {failing} failing scenarios")
    if report.drift:
        print("drift: " + ", ".join(f"{len(keys)} {status}" for status, keys in report.drift.items()))
    print(f"written to {out}")


if __name__ == "__main__":
    sys.exit(main())
