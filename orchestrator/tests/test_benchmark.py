from pathlib import Path

import pytest

from atg.benchmark import (BenchmarkError, Case, Rule, Scorecard, ScriptedPrompter, load_case, metrics,
                           render_markdown, rescore, score, _card_data)
from atg.generate import TagResult
from atg.init import InitError
from atg.plan import plan
from atg.repository import SqliteRepository
from atg.results import TestRun
from atg.sync import sync

CRM = Path(__file__).parent / "fixtures" / "crm-oas3.yaml"
CASES = Path(__file__).parents[2] / "benchmark" / "cases"
MISMATCH = "Unexpected response status code. Expected: {}, actual: {}\n\nRESPONSE: ..."


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    sync(CRM, repository)
    plan(repository)
    yield repository
    repository.close()


def scenario(repo, endpoint_key, type_):
    return next(s for s in repo.scenarios(endpoint_key) if s.type == type_)


def write_case(tmp_path, text):
    path = tmp_path / "case.yaml"
    path.write_text(text, encoding="utf-8")
    return path


# --- cases ------------------------------------------------------------------------

def test_the_shipped_cases_load():
    names = {load_case(p).name for p in CASES.glob("*.yaml")}
    assert {"fakerestapi", "petstore"} <= names


@pytest.mark.parametrize("rule, message", [
    ("{class: api-bug, why: x, status: 404}", "unknown fields status"),
    ("{class: bug, why: x}", "class must be one of"),
    ("{class: api-bug}", "say why"),
])
def test_an_invalid_key_rule_is_refused(tmp_path, rule, message):
    path = write_case(tmp_path, f"spec: s.json\nkey:\n  - {rule}\n")

    with pytest.raises(BenchmarkError, match=message):
        load_case(path)


def test_rule_matches_endpoint_glob_type_statuses_and_intent(repo):
    happy = scenario(repo, "GET /customers/{}", "happy")

    assert Rule("api-bug", "x", endpoint="GET /customers/*", type="happy", expected=200, actual=404,
                intent="(?i)valid").matches(happy, 404)
    assert not Rule("api-bug", "x", actual=500).matches(happy, 404)
    assert not Rule("api-bug", "x", endpoint="POST *").matches(happy, 404)


def test_scripted_prompter_answers_then_defaults_then_refuses():
    prompter = ScriptedPrompter({"base_url": "https://x", "auth": False})

    assert prompter.ask("base_url", "Base URL") == "https://x"
    assert prompter.ask("env", "Environment", "qa") == "qa"
    assert prompter.confirm("auth", "Configure auth?") is False
    assert prompter.confirm("verify", "Check?") is True
    with pytest.raises(InitError, match="no answer for `key.user`"):
        prompter.secret("key.user", "API key of role 'user'")


# --- scoring ----------------------------------------------------------------------

def test_scorecard_counts_and_checks_diagnoses_against_the_key(repo):
    happy = scenario(repo, "GET /customers/{}", "happy")
    missing = scenario(repo, "GET /customers/{}", "status-code")
    invoice = scenario(repo, "POST /invoices", "happy")
    flaky = scenario(repo, "POST /invoices", "constraint")
    for s in (happy, missing, invoice):
        repo.mark_scenario_implemented(s.id, "T#m")
    run_id = repo.start_run("p", None)
    repo.add_results(run_id, 1, [
        TestRun("T", "a", 0, happy.id, "FAIL", message=MISMATCH.format(200, 404)),
        TestRun("T", "b", 0, missing.id, "FAIL", message=MISMATCH.format(404, 400)),
        TestRun("T", "c", 0, invoice.id, "FAIL", message="Expecting actual not to be empty"),
        TestRun("T", "d", 0, flaky.id, "FAIL", message="x"),
        TestRun("T", "e", 0, None, "PASS"),
    ])
    repo.add_diagnosis(run_id, happy.id, "api-bug", "created customer is not stored")
    repo.add_diagnosis(run_id, missing.id, "test-bug", "wrong id")
    repo.add_diagnosis(run_id, invoice.id, "test-bug", "empty list")
    repo.add_diagnosis(run_id, flaky.id, "flaky", "FP")
    repo.add_fix(run_id, missing.id, "test-bug", "fixed", "ok")
    repo.add_fix(run_id, invoice.id, "test-bug", "not-fixed", "no")
    key = [Rule("api-bug", "not stored", endpoint="GET *", type="happy", actual=404),
           Rule("api-bug", "API answers 400 for unknown ids", type="status-code", actual=400)]
    tags = [TagResult("a", "ok", compiled_first_try=True), TagResult("b", "ok"), TagResult("c", "failed")]

    card = score(repo, run_id, key, tags)

    assert (card.tags, card.compiled, card.compiled_first_try) == (3, 2, 1)
    assert (card.test_runs, card.passed) == (5, 1)
    assert card.implemented == 3 and card.scenarios == len(
        [s for s in repo.scenarios() if s.status in ("planned", "implemented")])
    assert [d.scenario_id for d in card.agreed] == [happy.id]
    assert [(d.scenario_id, d.given, d.wanted, d.actual) for d in card.disagreed] == [
        (missing.id, "test-bug", "api-bug", 400)]
    assert [(d.scenario_id, d.actual) for d in card.unscored] == [(invoice.id, None)]  # flaky is the tool's call
    assert (card.fixes_attempted, card.fixed) == (2, 1)


def test_markdown_shows_metrics_baseline_and_what_to_review(repo):
    card = Scorecard("crm", tags=2, compiled=2, compiled_first_try=1, scenarios=10, implemented=9,
                     test_runs=20, passed=15, cost_usd={"generate": 1.5}, seconds={"run": 120})
    data = {"label": "loop", "date": "2026-12-06T10:00:00", "settings": {"provider": "own"},
            "cases": [_card_data(card)]}
    baseline = {"label": "sdk", "date": "2026-12-05T10:00:00",
                "cases": [{"case": "crm", "metrics": {**metrics(card), "pass_rate": 0.8, "cost_usd": 2.0}}]}

    text = render_markdown(data, baseline)

    assert "| Scenario coverage | 90% (9/10) [90%] |" in text
    assert "| First-run pass rate | 75% (15/20) [80%] |" in text
    assert "| Diagnoses agreeing with the key | — |" in text
    assert "| Cost | $1.50 [$2.00] |" in text
    assert "Compared with `sdk`" in text


def test_rescore_checks_an_old_run_against_a_changed_key_and_keeps_the_rest(tmp_path):
    (tmp_path / "run" / "crm").mkdir(parents=True)
    repository = SqliteRepository(tmp_path / "run" / "crm" / "atg.db")
    sync(CRM, repository)
    plan(repository)
    happy = scenario(repository, "GET /customers/{}", "happy")
    run_id = repository.start_run("p", None)
    repository.add_results(run_id, 1, [TestRun("T", "a", 0, happy.id, "FAIL", message=MISMATCH.format(200, 404))])
    repository.add_diagnosis(run_id, happy.id, "api-bug", "not stored")
    repository.close()
    old = Scorecard("crm", tags=1, compiled=1, test_runs=1, cost_usd={"generate": 1.0})
    data = {"label": "x", "date": "d", "settings": {}, "cases": [_card_data(old)]}

    rescore(data, tmp_path / "run", {"crm": Case("crm", "s", {}, [Rule("api-bug", "not stored", type="happy")])})

    entry = data["cases"][0]
    assert [(d["scenario_id"], d["wanted"]) for d in entry["diagnoses"]] == [(happy.id, "api-bug")]
    assert entry["metrics"]["diagnosis_agreement"] == 1.0
    assert (entry["compiled"], entry["cost_usd"]) == (1, {"generate": 1.0})
