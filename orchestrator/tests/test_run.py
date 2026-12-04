from pathlib import Path

import pytest

from atg.plan import plan
from atg.repository import SqliteRepository
from atg.results import ConfigFailure, RunResults, TestRun
from atg.run import run
from atg.sync import sync

CRM = Path(__file__).parent / "fixtures" / "crm-oas3.yaml"
INVOICES = "api.tests.billing.PostInvoicesTest"
CUSTOMERS = "api.tests.customers.GetCustomersTest"
MISMATCH_400 = "Unexpected response status code. Expected: 400, actual: 200\n\nRESPONSE:\n\nHTTP/1.1 200 OK"


# --- fakes -------------------------------------------------------------------

class FakeRunner:
    """First call returns `first`; each rerun returns the next queued result (all passing when empty)."""

    def __init__(self, first, *reruns):
        self.first, self.reruns, self.selections = first, list(reruns), []

    def run_all(self, project):
        return self.first

    def rerun(self, project, selection):
        self.selections.append(selection)
        if self.reruns:
            return self.reruns.pop(0)
        return RunResults(tests=[TestRun(cls, method, i, None, "PASS")
                                 for (cls, method), positions in selection.items()
                                 for i in range(len(positions))])


class FakeDiagnoser:
    def __init__(self, answer=""):
        self.answer, self.inputs = answer, []

    def diagnose(self, project, tag, prompt):
        self.inputs.append((tag, prompt))
        return self.answer, 0.02


def fail(cls, method, invocation, scenario, message=MISMATCH_400, exception="java.lang.AssertionError"):
    return TestRun(cls, method, invocation, scenario, "FAIL", exception=exception, message=message)


def ok(cls, method, invocation, scenario):
    return TestRun(cls, method, invocation, scenario, "PASS")


# --- fixtures ----------------------------------------------------------------

@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    sync(CRM, repository)
    plan(repository)
    yield repository
    repository.close()


def scenario_id(repo, endpoint_key, type_):
    return next(s.id for s in repo.scenarios(endpoint_key) if s.type == type_)


@pytest.fixture
def ids(repo):
    return {
        "invoice_happy": scenario_id(repo, "POST /invoices", "happy"),
        "invoice_constraint": scenario_id(repo, "POST /invoices", "constraint"),  # 400 documented
        "customer_type": scenario_id(repo, "GET /customers/{}", "type"),  # 400 assumed
        "customer_404": scenario_id(repo, "GET /customers/{}", "status-code"),
    }


def run_with(repo, tmp_path, runner, diagnoser=None):
    return run(repo, tmp_path, runner, diagnoser or FakeDiagnoser())


# --- tests -------------------------------------------------------------------

def test_all_passing_run_needs_no_reruns_and_no_agent(repo, tmp_path, ids):
    runner = FakeRunner(RunResults(tests=[ok(INVOICES, "happy", 0, ids["invoice_happy"])]))
    diagnoser = FakeDiagnoser()

    report = run_with(repo, tmp_path, runner, diagnoser)

    assert report.ok and report.diagnoses == {}
    assert runner.selections == [] and diagnoser.inputs == []
    assert [(r.attempt, r.scenario_id, r.status) for r in repo.results(report.run_id)] == [
        (1, ids["invoice_happy"], "PASS")]


def test_reruns_only_failed_test_runs_three_times(repo, tmp_path, ids):
    first = RunResults(tests=[
        ok(INVOICES, "constraint", 0, ids["invoice_constraint"]),
        fail(INVOICES, "constraint", 1, ids["invoice_constraint"]),
        ok(INVOICES, "constraint", 2, ids["invoice_constraint"]),
        fail(INVOICES, "constraint", 3, ids["invoice_constraint"]),
    ])
    runner = FakeRunner(first)

    run_with(repo, tmp_path, runner)

    assert runner.selections == [{(INVOICES, "constraint"): [1, 3]}] * 3


def test_test_run_that_passes_on_a_rerun_is_flaky_and_the_run_is_not_ok(repo, tmp_path, ids):
    scn = ids["invoice_constraint"]
    first = RunResults(tests=[fail(INVOICES, "constraint", 0, scn), fail(INVOICES, "constraint", 3, scn)])
    # Rerun positions map back: 0 -> invocation 0, 1 -> invocation 3.
    still_failing = RunResults(tests=[fail(INVOICES, "constraint", 0, scn), fail(INVOICES, "constraint", 1, scn)])
    second_passes = RunResults(tests=[fail(INVOICES, "constraint", 0, scn), ok(INVOICES, "constraint", 1, scn)])
    diagnoser = FakeDiagnoser()

    report = run_with(repo, tmp_path, FakeRunner(first, still_failing, second_passes, still_failing), diagnoser)

    assert not report.ok
    assert report.diagnoses[scn][0] == "flaky"
    assert diagnoser.inputs == []
    attempts = [(r.attempt, r.invocation, r.status) for r in repo.results(report.run_id) if r.invocation == 3]
    assert attempts == [(1, 3, "FAIL"), (2, 3, "FAIL"), (3, 3, "PASS"), (4, 3, "FAIL")]


def test_connection_errors_on_every_attempt_are_environment(repo, tmp_path, ids):
    scn = ids["invoice_happy"]
    refused = lambda i: fail(INVOICES, "happy", i, scn, "Connection refused: connect", "java.net.ConnectException")
    unavailable = fail(INVOICES, "happy", 0, scn, "Expected: 201, actual: 503")
    runner = FakeRunner(RunResults(tests=[refused(0)]), RunResults(tests=[refused(0)]),
                        RunResults(tests=[unavailable]), RunResults(tests=[refused(0)]))
    diagnoser = FakeDiagnoser()

    report = run_with(repo, tmp_path, runner, diagnoser)

    assert report.diagnoses[scn][0] == "environment"
    assert diagnoser.inputs == []


def test_status_mismatch_on_an_assumed_status_is_spec_mismatch_without_the_agent(repo, tmp_path, ids):
    scn = ids["customer_type"]
    failing = RunResults(tests=[fail(CUSTOMERS, "wrongType", 0, scn, "Expected: 400, actual: 404")])
    diagnoser = FakeDiagnoser()

    report = run_with(repo, tmp_path, FakeRunner(failing, failing, failing, failing), diagnoser)

    assert report.diagnoses[scn][0] == "spec-mismatch"
    assert "not documented" in report.diagnoses[scn][1]
    assert diagnoser.inputs == []


def test_consistent_failure_on_a_documented_status_goes_to_the_agent(repo, tmp_path, ids):
    scn = ids["invoice_constraint"]
    failing = RunResults(tests=[fail(INVOICES, "negativeAmount", 0, scn)])
    diagnoser = FakeDiagnoser(f"{scn}: api-bug - a negative amount is accepted although minimum is 0")

    report = run_with(repo, tmp_path, FakeRunner(failing, failing, failing, failing), diagnoser)

    (tag, prompt), = diagnoser.inputs
    assert tag == "billing"
    assert f"## {scn}" in prompt
    assert "POST /invoices" in prompt and '"minimum": 0' in prompt
    assert f"{INVOICES}#negativeAmount" in prompt
    assert "Expected: 400, actual: 200" in prompt
    assert report.diagnoses[scn] == ("api-bug", "a negative amount is accepted although minimum is 0")
    assert report.cost_usd == pytest.approx(0.02)
    assert {d.scenario_id: d.class_ for d in repo.diagnoses(report.run_id)} == {scn: "api-bug"}


def test_scenario_the_agent_leaves_out_is_undiagnosed(repo, tmp_path, ids):
    scn = ids["invoice_constraint"]
    failing = RunResults(tests=[fail(INVOICES, "negativeAmount", 0, scn)])

    report = run_with(repo, tmp_path, FakeRunner(failing, failing, failing, failing), FakeDiagnoser("no idea"))

    assert report.diagnoses[scn][0] == "undiagnosed"


def test_skipped_tests_after_a_failed_setup_are_blocked_and_the_setup_is_diagnosed(repo, tmp_path, ids):
    happy, not_found = ids["customer_404"], ids["customer_type"]
    blocked = RunResults(
        tests=[TestRun(CUSTOMERS, "notFound", 0, happy, "SKIP"), TestRun(CUSTOMERS, "wrongType", 0, not_found, "SKIP")],
        config_failures=[ConfigFailure(CUSTOMERS, "createCustomer", "java.lang.AssertionError",
                                       "Expected: 201, actual: 500")])
    diagnoser = FakeDiagnoser("SETUP-1: api-bug - POST /customers answers 500 for a valid customer")

    report = run_with(repo, tmp_path, FakeRunner(blocked, blocked, blocked, blocked), diagnoser)

    (tag, prompt), = diagnoser.inputs
    assert "## SETUP-1" in prompt and f"{CUSTOMERS}#createCustomer" in prompt
    for scn in (happy, not_found):
        class_, reason = report.diagnoses[scn]
        assert class_ == "blocked"
        assert "createCustomer" in reason and "answers 500" in reason


def test_assumed_status_answered_with_a_success_goes_to_the_agent(repo, tmp_path, ids):
    # Assumed 400 for a wrong type, but the API accepts the request: not a documentation gap.
    scn = ids["customer_type"]
    failing = RunResults(tests=[fail(CUSTOMERS, "wrongType", 0, scn, "Expected: 400, actual: 200")])
    diagnoser = FakeDiagnoser(f"{scn}: api-bug - a non-integer customerId is accepted")

    report = run_with(repo, tmp_path, FakeRunner(failing, failing, failing, failing), diagnoser)

    assert len(diagnoser.inputs) == 1
    assert report.diagnoses[scn][0] == "api-bug"
