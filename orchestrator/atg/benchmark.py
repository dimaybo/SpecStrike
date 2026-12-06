"""`atg benchmark`: the whole flow on known APIs, scored, so a change to the agents is measured, not guessed.

Each case (`benchmark/cases/*.yaml`) names a spec, the answers `init` asks for, and an answer key: rules
that give the right class of a failing scenario on that API. A case runs init, plan, generate and run in a
fresh folder and ends in a scorecard; diagnoses the key covers are scored, the rest are listed so a person
can extend the key.
"""
from __future__ import annotations

import fnmatch
import json
import re
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Callable

import yaml

from atg.generate import TagResult, generate
from atg.init import Prober, init, project_default_role, project_roles
from atg.plan import plan
from atg.repository import ScenarioRecord, SqliteRepository
from atg.run import _STATUS_MISMATCH, Fixing, TestRunner, run

KEY_CLASSES = ("test-bug", "api-bug", "spec-mismatch")
TOOL_CLASSES = ("flaky", "environment", "blocked")
"""Classes the tool decides without the agent; they say nothing about the agent's diagnosis."""
_RULE_FIELDS = {"class", "why", "endpoint", "type", "expected", "actual", "intent"}


class BenchmarkError(ValueError):
    """A case file is invalid, or a case needs an answer it does not have."""


# --- cases ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    class_: str
    why: str
    endpoint: str = "*"
    """Glob over the endpoint key, e.g. `GET /api/v1/*`."""
    type: str | None = None
    expected: int | None = None
    actual: int | None = None
    """The status the API answered, when the failure was a status mismatch."""
    intent: str | None = None
    """Regex searched in the scenario's intent."""

    def matches(self, scenario: ScenarioRecord, actual: int | None) -> bool:
        return (fnmatch.fnmatchcase(scenario.endpoint_key, self.endpoint)
                and self.type in (None, scenario.type)
                and self.expected in (None, scenario.expected_status)
                and self.actual in (None, actual)
                and (self.intent is None or re.search(self.intent, scenario.intent) is not None))


@dataclass(frozen=True)
class Case:
    name: str
    spec: str
    answers: dict[str, object]
    """`init` answers by prompt key: base_url, auth, roles, key.<role>, ..."""
    key: list[Rule]


def load_case(path: Path) -> Case:
    path = Path(path)
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not document.get("spec"):
        raise BenchmarkError(f"{path.name}: no spec")
    rules = []
    for index, raw in enumerate(document.get("key") or []):
        where = f"{path.name}: key[{index}]"
        unknown = set(raw) - _RULE_FIELDS
        if unknown:
            raise BenchmarkError(f"{where}: unknown fields {', '.join(sorted(unknown))}")
        if raw.get("class") not in KEY_CLASSES:
            raise BenchmarkError(f"{where}: class must be one of {', '.join(KEY_CLASSES)}")
        if not raw.get("why"):
            raise BenchmarkError(f"{where}: say why this class is right")
        rules.append(Rule(raw["class"], raw["why"], raw.get("endpoint", "*"), raw.get("type"),
                          raw.get("expected"), raw.get("actual"), raw.get("intent")))
    return Case(document.get("name") or path.stem, str(document["spec"]), dict(document.get("answers") or {}), rules)


class ScriptedPrompter:
    """Answers `init` from a case: the case's answer, else the question's default."""

    def __init__(self, answers: dict[str, object]):
        self.answers, self.said = answers, []

    def ask(self, key: str, question: str, default: str | None = None) -> str:
        if key in self.answers:
            return str(self.answers[key])
        if default is not None:
            return default
        raise BenchmarkError(f"the case has no answer for `{key}` ({question})")

    def secret(self, key: str, question: str) -> str:
        return self.ask(key, question)

    def confirm(self, key: str, question: str, default: bool = True) -> bool:
        return bool(self.answers.get(key, default))

    def say(self, text: str) -> None:
        self.said.append(text)


# --- scoring ------------------------------------------------------------------------------

@dataclass(frozen=True)
class DiagnosisCheck:
    scenario_id: str
    endpoint_key: str
    type: str
    expected: int
    actual: int | None
    given: str
    reason: str
    wanted: str | None
    """The key's class, or None when no rule covers the scenario."""
    why: str = ""


@dataclass
class Scorecard:
    case: str
    error: str = ""
    tags: int = 0
    compiled: int = 0
    compiled_first_try: int = 0
    scenarios: int = 0
    implemented: int = 0
    test_runs: int = 0
    passed: int = 0
    diagnoses: list[DiagnosisCheck] = field(default_factory=list)
    fixes_attempted: int = 0
    fixed: int = 0
    cost_usd: dict[str, float] = field(default_factory=dict)
    seconds: dict[str, float] = field(default_factory=dict)

    @property
    def scored(self) -> list[DiagnosisCheck]:
        return [d for d in self.diagnoses if d.wanted is not None]

    @property
    def agreed(self) -> list[DiagnosisCheck]:
        return [d for d in self.scored if d.given == d.wanted]

    @property
    def disagreed(self) -> list[DiagnosisCheck]:
        return [d for d in self.scored if d.given != d.wanted]

    @property
    def unscored(self) -> list[DiagnosisCheck]:
        return [d for d in self.diagnoses if d.wanted is None]


def score(repo: SqliteRepository, run_id: int | None, key: list[Rule], tags: list[TagResult]) -> Scorecard:
    card = Scorecard(case="")
    card.tags = len(tags)
    card.compiled = sum(t.status == "ok" for t in tags)
    card.compiled_first_try = sum(t.status == "ok" and t.compiled_first_try for t in tags)
    live = [s for s in repo.scenarios() if s.status in ("planned", "implemented")]
    card.scenarios, card.implemented = len(live), sum(s.status == "implemented" for s in live)
    if run_id is None:
        return card

    first = [r for r in repo.results(run_id) if r.attempt == 1]
    card.test_runs, card.passed = len(first), sum(r.status == "PASS" for r in first)
    scenarios = {s.id: s for s in repo.scenarios()}
    for diagnosis in repo.diagnoses(run_id):
        scenario = scenarios.get(diagnosis.scenario_id)
        if scenario is None or diagnosis.class_ in TOOL_CLASSES:
            continue
        actual = _actual_status([r.message for r in first
                                 if r.scenario_id == scenario.id and r.status == "FAIL"])
        rule = next((r for r in key if r.matches(scenario, actual)), None)
        card.diagnoses.append(DiagnosisCheck(
            scenario.id, scenario.endpoint_key, scenario.type, scenario.expected_status, actual,
            diagnosis.class_, diagnosis.reason, rule.class_ if rule else None, rule.why if rule else ""))
    fixes = repo.fixes(run_id)
    card.fixes_attempted, card.fixed = len(fixes), sum(f.outcome == "fixed" for f in fixes)
    return card


def _actual_status(messages: list[str]) -> int | None:
    for message in messages:
        match = _STATUS_MISMATCH.search(message or "")
        if match:
            return int(match.group(2))
    return None


# --- running a case ---------------------------------------------------------------------------

@dataclass
class Adapters:
    """Everything that talks to an AI provider, Maven or the network; swapped to benchmark another setup."""
    planner: object
    writer_prompt: str
    agent: object
    build: object
    diagnoser: object
    runner: Callable[[str], TestRunner]
    """Environment name -> test runner."""
    fixing: Fixing | None
    prober: Prober


def run_case(case: Case, workdir: Path, template: Path, adapters: Adapters) -> Scorecard:
    workdir = Path(workdir)
    if workdir.exists() and any(workdir.iterdir()):
        raise BenchmarkError(f"{workdir} is not empty")
    workdir.mkdir(parents=True, exist_ok=True)
    repo = SqliteRepository(workdir / "atg.db")
    seconds: dict[str, float] = {}
    cost: dict[str, float] = {}
    tags: list[TagResult] = []
    run_id = None
    try:
        started = time.monotonic()
        answers = {"project": str(workdir / "tests"), "env": "qa", **case.answers}
        init(ScriptedPrompter(answers), repo, Path(template), adapters.prober, spec=case.spec)
        project, env = Path(repo.setting("project")), repo.setting("env")
        roles, default_role = project_roles(project), project_default_role(project, env)
        seconds["init"] = time.monotonic() - started

        started = time.monotonic()
        planned = plan(repo, adapters.planner, roles, default_role)
        cost["plan"], seconds["plan"] = planned.cost_usd, time.monotonic() - started

        started = time.monotonic()
        generated = generate(repo, project, Path(template), adapters.writer_prompt, adapters.agent, adapters.build)
        tags = generated.tags
        cost["generate"], seconds["generate"] = sum(t.cost_usd for t in tags), time.monotonic() - started

        started = time.monotonic()
        report = run(repo, project, adapters.runner(env), adapters.diagnoser, adapters.fixing)
        run_id = report.run_id
        cost["diagnose"] = report.cost_usd
        cost["fix"] = report.fix.cost_usd if report.fix else 0.0
        seconds["run"] = time.monotonic() - started
        card = score(repo, run_id, case.key, tags)
    except Exception as error:  # one broken case must not lose the others' results
        card = score(repo, run_id, case.key, tags)
        card.error = f"{type(error).__name__}: {error}"
    finally:
        repo.close()
    card.case, card.cost_usd, card.seconds = case.name, cost, seconds
    return card


# --- results --------------------------------------------------------------------------------

def write_results(cards: list[Scorecard], label: str, out_dir: Path, settings: dict,
                  baseline: dict | None = None) -> tuple[Path, Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = {"label": label, "date": datetime.now().isoformat(timespec="seconds"), "settings": settings,
            "cases": [_card_data(c) for c in cards]}
    return save(data, out_dir / f"{datetime.now():%Y%m%d-%H%M}-{label}.json", baseline)


def save(data: dict, json_path: Path, baseline: dict | None = None) -> tuple[Path, Path]:
    """Write the result JSON and its Markdown beside it."""
    md_path = Path(json_path).with_suffix(".md")
    Path(json_path).write_text(json.dumps(data, indent=1), encoding="utf-8")
    md_path.write_text(render_markdown(data, baseline), encoding="utf-8")
    return Path(json_path), md_path


def rescore(data: dict, run_dir: Path, cases: dict[str, Case]) -> dict:
    """The same result with its diagnoses checked against the current answer keys; nothing is rerun.

    Each case's last run is read from `<run_dir>/<case>/atg.db`; counts, costs and durations stay."""
    for entry in data["cases"]:
        case, db = cases.get(entry["case"]), Path(run_dir) / entry["case"] / "atg.db"
        if case is None or not db.exists():
            continue
        repo = SqliteRepository(db)
        try:
            runs = repo.runs()
            fresh = score(repo, runs[-1].id if runs else None, case.key, [])
        finally:
            repo.close()
        entry["diagnoses"] = [asdict(d) for d in fresh.diagnoses]
        entry["metrics"] = metrics(card_from_data(entry))
    return data


def card_from_data(entry: dict) -> Scorecard:
    names = {f.name for f in fields(Scorecard)}
    card = Scorecard(**{k: v for k, v in entry.items() if k in names and k != "diagnoses"})
    card.diagnoses = [DiagnosisCheck(**d) for d in entry.get("diagnoses", [])]
    return card


def _card_data(card: Scorecard) -> dict:
    data = asdict(card)
    data["metrics"] = metrics(card)
    return data


def metrics(card: Scorecard) -> dict[str, float | None]:
    """Ratios in 0..1 (None when there is nothing to divide), plus total cost and minutes."""
    def ratio(part: int, whole: int) -> float | None:
        return part / whole if whole else None
    return {
        "compiled": ratio(card.compiled, card.tags),
        "compiled_first_try": ratio(card.compiled_first_try, card.tags),
        "coverage": ratio(card.implemented, card.scenarios),
        "pass_rate": ratio(card.passed, card.test_runs),
        "diagnosis_agreement": ratio(len(card.agreed), len(card.scored)),
        "fixed": ratio(card.fixed, card.fixes_attempted),
        "cost_usd": round(sum(card.cost_usd.values()), 2),
        "minutes": round(sum(card.seconds.values()) / 60, 1),
    }


_ROWS = [
    ("Tags compiled", "compiled", "compiled", "tags"),
    ("Compiled on the first try", "compiled_first_try", "compiled_first_try", "tags"),
    ("Scenario coverage", "coverage", "implemented", "scenarios"),
    ("First-run pass rate", "pass_rate", "passed", "test_runs"),
    ("Diagnoses agreeing with the key", "diagnosis_agreement", None, None),
    ("Test bugs and flaky tests fixed", "fixed", "fixed", "fixes_attempted"),
]


def render_markdown(data: dict, baseline: dict | None = None) -> str:
    cases = data["cases"]
    before = {c["case"]: c for c in (baseline or {}).get("cases", [])}
    lines = [f"# Benchmark: {data['label']}", "", f"{data['date']}; " +
             ", ".join(f"{k} {v}" for k, v in data["settings"].items() if k != "run_dir"), ""]
    if baseline:
        lines += [f"Compared with `{baseline['label']}` ({baseline['date']}), shown in brackets.", ""]
    lines += ["| Metric | " + " | ".join(c["case"] for c in cases) + " |",
              "| --- |" + " --- |" * len(cases)]
    for title, metric, part, whole in _ROWS:
        cells = []
        for c in cases:
            value = c["metrics"][metric]
            if metric == "diagnosis_agreement":
                scored = [d for d in c["diagnoses"] if d["wanted"] is not None]
                counts = f"{sum(d['given'] == d['wanted'] for d in scored)}/{len(scored)}"
            else:
                counts = f"{c[part]}/{c[whole]}"
            cell = "—" if value is None else f"{value:.0%} ({counts})"
            old = before.get(c["case"], {}).get("metrics", {}).get(metric)
            cells.append(cell + (f" [{old:.0%}]" if old is not None else ""))
        lines.append(f"| {title} | " + " | ".join(cells) + " |")
    for title, metric, unit in (("Cost", "cost_usd", "$"), ("Duration", "minutes", "min")):
        cells = []
        for c in cases:
            value, old = c["metrics"][metric], before.get(c["case"], {}).get("metrics", {}).get(metric)
            text = f"${value:.2f}" if unit == "$" else f"{value} {unit}"
            if old is not None:
                text += f" [${old:.2f}]" if unit == "$" else f" [{old} {unit}]"
            cells.append(text)
        lines.append(f"| {title} | " + " | ".join(cells) + " |")

    for c in cases:
        lines += ["", f"## {c['case']}", ""]
        if c["error"]:
            lines += [f"**Stopped:** {c['error']}", ""]
        if c["cost_usd"]:
            lines += ["Cost by step: " + ", ".join(f"{k} ${v:.2f}" for k, v in c["cost_usd"].items()), ""]
        wrong = [d for d in c["diagnoses"] if d["wanted"] is not None and d["given"] != d["wanted"]]
        unscored = [d for d in c["diagnoses"] if d["wanted"] is None]
        if wrong:
            lines += ["**Disagreeing with the key** (a wrong diagnosis, or a key rule to correct):", ""]
            lines += [f"- {_describe(d)}: given **{d['given']}**, key says **{d['wanted']}** ({d['why']}). "
                      f"Diagnosis: {d['reason']}" for d in wrong]
            lines.append("")
        if unscored:
            lines += ["**Not covered by the key** (add a rule once the right class is known):", ""]
            lines += [f"- {_describe(d)}: **{d['given']}**. {d['reason']}" for d in unscored]
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _describe(d: dict) -> str:
    actual = f", actual {d['actual']}" if d["actual"] else ""
    return f"{d['scenario_id']} {d['endpoint_key']} ({d['type']}, expected {d['expected']}{actual})"
