import subprocess
from pathlib import Path

import pytest

from atg.agent import AgentResult
from atg.build import BuildResult, rerun_suite_xml
from atg.fix import fixer_prompt
from atg.plan import plan
from atg.report import build_report, render_markdown
from atg.repository import SqliteRepository
from atg.results import ConfigFailure, RunResults, TestRun
from atg.run import Fixing, run
from atg.sync import sync

CRM = Path(__file__).parent / "fixtures" / "crm-oas3.yaml"
INVOICES = "api.tests.billing.PostInvoicesTest"
CUSTOMERS = "api.tests.customers.GetCustomersTest"
CORE = Path("src/main/java/api/client/ApiClient.java")
TEST_FILE = Path("src/test/java/api/tests/billing/PostInvoicesTest.java")


# --- fakes -------------------------------------------------------------------

class QueueRunner:
    """run_all returns `first`; reruns return the queued results in order."""

    def __init__(self, first, *reruns):
        self.first, self.reruns, self.selections = first, list(reruns), []

    def run_all(self, project):
        return self.first

    def rerun(self, project, selection):
        self.selections.append(selection)
        return self.reruns.pop(0)


class FakeDiagnoser:
    def __init__(self, answer=""):
        self.answer = answer

    def diagnose(self, project, tag, prompt):
        return self.answer, 0.02


class FixSession:
    def __init__(self, agent, project):
        self.agent, self.project = agent, Path(project)

    def run(self, prompt):
        self.agent.prompts.append(prompt)
        (self.project / TEST_FILE).write_text("// fixed", encoding="utf-8")
        if self.agent.touch_core:
            (self.project / CORE).write_text("// changed", encoding="utf-8")
        return AgentResult(text=self.agent.answer, cost_usd=0.3)

    def follow_up(self, prompt):
        self.agent.prompts.append(prompt)
        return AgentResult(text=self.agent.answer, cost_usd=0.1)


class FakeFixer:
    def __init__(self, answer="", touch_core=False):
        self.answer, self.touch_core, self.prompts = answer, touch_core, []

    def start(self, system_prompt, project):
        return FixSession(self, project)


class FakeBuild:
    def __init__(self, *results):
        self.results = list(results)

    def compile(self, project):
        return self.results.pop(0) if self.results else BuildResult(ok=True, output="")


def fail(cls, method, invocation, scenario, message="Expected: 201, actual: 400"):
    return TestRun(cls, method, invocation, scenario, "FAIL", exception="java.lang.AssertionError", message=message)


def ok(cls, method, invocation, scenario):
    return TestRun(cls, method, invocation, scenario, "PASS")


# --- fixtures ----------------------------------------------------------------

@pytest.fixture(autouse=True)
def git_identity(monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.com")


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    sync(CRM, repository)
    plan(repository)
    yield repository
    repository.close()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    for path, text in ((CORE, "// core"), (TEST_FILE, "// broken")):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "generated"]):
        subprocess.run(["git", *args], cwd=root, check=True)
    return root


@pytest.fixture
def ids(repo):
    def first(key, type_):
        return next(s.id for s in repo.scenarios(key) if s.type == type_)
    return {"happy": first("POST /invoices", "happy"), "constraint": first("POST /invoices", "constraint"),
            "customer": first("GET /customers/{}", "status-code"), "customer_type": first("GET /customers/{}", "type")}


def git(project, *args):
    return subprocess.run(["git", *args], cwd=project, capture_output=True, text=True, check=True).stdout.strip()


def run_and_fix(repo, project, runner, diagnoser, fixer, build=None):
    fixing = Fixing(fixer, build or FakeBuild(), "SYSTEM", [CORE])
    return run(repo, project, runner, diagnoser, fixing)


def results(*tests, config_failures=()):
    return RunResults(tests=list(tests), config_failures=list(config_failures))


# --- tests -------------------------------------------------------------------

def test_a_test_bug_that_passes_every_verification_rerun_is_fixed_and_committed(repo, project, ids):
    happy, other = ids["happy"], ids["constraint"]
    first = results(fail(INVOICES, "happy", 0, happy), ok(INVOICES, "constraint", 0, other))
    still = results(fail(INVOICES, "happy", 0, happy))
    fixed = results(ok(INVOICES, "happy", 0, happy), ok(INVOICES, "constraint", 0, other))
    fixer = FakeFixer(f"{happy}: fixed - amount was sent as a string")

    report = run_and_fix(repo, project, QueueRunner(first, still, still, still, fixed, fixed, fixed),
                         FakeDiagnoser(f"{happy}: test-bug - amount is sent as a string"), fixer)

    assert report.fix.outcomes == {happy: ("fixed", "amount was sent as a string")}
    assert report.fix.branch.startswith("fix/") and git(project, "branch", "--show-current") == report.fix.branch
    assert git(project, "log", "-1", "--format=%s") == "Fix billing tests"
    assert (project / TEST_FILE).read_text(encoding="utf-8") == "// fixed"
    assert f"## {happy}: test-bug" in fixer.prompts[0] and "amount is sent as a string" in fixer.prompts[0]
    assert "### POST /invoices" in fixer.prompts[0]
    assert [(f.case_id, f.class_, f.outcome) for f in repo.fixes(report.run_id)] == [(happy, "test-bug", "fixed")]
    assert report.fix.cost_usd == pytest.approx(0.3)


def test_verification_reruns_whole_classes(repo, project, ids):
    happy, other = ids["happy"], ids["constraint"]
    first = results(fail(INVOICES, "happy", 0, happy), ok(INVOICES, "constraint", 0, other),
                    ok(INVOICES, "constraint", 1, other))
    still = results(fail(INVOICES, "happy", 0, happy))
    fixed = results(ok(INVOICES, "happy", 0, happy), ok(INVOICES, "constraint", 0, other))
    runner = QueueRunner(first, still, still, still, fixed, fixed, fixed)

    run_and_fix(repo, project, runner, FakeDiagnoser(f"{happy}: test-bug - wrong field"), FakeFixer())

    assert runner.selections[-1] == {(INVOICES, "happy"): [], (INVOICES, "constraint"): []}
    assert 'invocation-numbers' not in rerun_suite_xml(
        '<suite name="s"><test name="t"><packages/></test></suite>', runner.selections[-1])


def test_a_fix_that_still_fails_is_not_fixed_and_leaves_no_commit(repo, project, ids):
    happy = ids["happy"]
    failing = results(fail(INVOICES, "happy", 0, happy))
    passing_once = results(ok(INVOICES, "happy", 0, happy))
    head = git(project, "rev-parse", "HEAD")

    report = run_and_fix(repo, project, QueueRunner(failing, failing, failing, failing, passing_once, failing, failing),
                         FakeDiagnoser(f"{happy}: test-bug - wrong field"), FakeFixer())

    outcome, detail = report.fix.outcomes[happy]
    assert outcome == "not-fixed" and detail.startswith("1/3 verification runs passed")
    assert git(project, "rev-parse", "HEAD") == head and git(project, "status", "--porcelain") == ""


def test_a_fix_that_breaks_a_passing_test_is_rejected(repo, project, ids):
    happy, other = ids["happy"], ids["constraint"]
    first = results(fail(INVOICES, "happy", 0, happy), ok(INVOICES, "constraint", 0, other))
    still = results(fail(INVOICES, "happy", 0, happy))
    broke = results(ok(INVOICES, "happy", 0, happy), fail(INVOICES, "constraint", 0, other))

    report = run_and_fix(repo, project, QueueRunner(first, still, still, still, broke, broke, broke),
                         FakeDiagnoser(f"{happy}: test-bug - wrong field"), FakeFixer())

    assert report.fix.outcomes[happy] == ("rejected", "the change broke tests that passed before: PostInvoicesTest#constraint")
    assert (project / TEST_FILE).read_text(encoding="utf-8") == "// broken"


def test_a_flaky_scenario_goes_to_the_fixer_without_diagnosis(repo, project, ids):
    happy = ids["happy"]
    failing, passing = results(fail(INVOICES, "happy", 0, happy, "duplicate invoice number")), \
        results(ok(INVOICES, "happy", 0, happy))
    fixer = FakeFixer(f"{happy}: fixed - the invoice number is now unique per run")

    report = run_and_fix(repo, project, QueueRunner(failing, passing, failing, failing, passing, passing, passing),
                         FakeDiagnoser(), fixer)

    assert report.diagnoses[happy][0] == "flaky"
    assert f"## {happy}: flaky" in fixer.prompts[0] and "Attempts: FPFF" in fixer.prompts[0]
    assert report.fix.outcomes[happy][0] == "fixed"
    assert repo.fixes(report.run_id)[0].class_ == "flaky"


def test_a_setup_test_bug_is_fixed_when_the_blocked_scenarios_pass(repo, project, ids):
    a, b = ids["customer"], ids["customer_type"]
    blocked = results(TestRun(CUSTOMERS, "notFound", 0, a, "SKIP"), TestRun(CUSTOMERS, "wrongType", 0, b, "SKIP"),
                      config_failures=[ConfigFailure(CUSTOMERS, "createCustomer", "java.lang.AssertionError",
                                                     "Expected: 201, actual: 400")])
    passing = results(ok(CUSTOMERS, "notFound", 0, a), ok(CUSTOMERS, "wrongType", 0, b))
    fixer = FakeFixer("SETUP-1: fixed - the customer email had no @")

    report = run_and_fix(repo, project, QueueRunner(blocked, blocked, blocked, blocked, passing, passing, passing),
                         FakeDiagnoser("SETUP-1: test-bug - the customer email is invalid"), fixer)

    assert "## SETUP-1: test-bug" in fixer.prompts[0] and f"**Blocked scenarios:** {a}, {b}" in fixer.prompts[0]
    assert report.fix.outcomes == {"SETUP-1": ("fixed", "the customer email had no @")}


def test_api_bugs_are_never_sent_to_the_fixer(repo, project, ids):
    happy = ids["happy"]
    failing = results(fail(INVOICES, "happy", 0, happy))
    fixer = FakeFixer()

    report = run_and_fix(repo, project, QueueRunner(failing, failing, failing, failing),
                         FakeDiagnoser(f"{happy}: api-bug - 500 for a valid invoice"), fixer)

    assert fixer.prompts == [] and report.fix.branch is None and report.fix.outcomes == {}


def test_a_session_that_changes_the_core_is_rejected(repo, project, ids):
    happy = ids["happy"]
    failing = results(fail(INVOICES, "happy", 0, happy))

    report = run_and_fix(repo, project, QueueRunner(failing, failing, failing, failing),
                         FakeDiagnoser(f"{happy}: test-bug - wrong field"), FakeFixer(touch_core=True))

    assert report.fix.outcomes[happy] == ("rejected", "the session changed read-only core files")
    assert (project / CORE).read_text(encoding="utf-8") == "// core"


def test_a_build_that_stays_broken_after_one_follow_up_is_not_fixed(repo, project, ids):
    happy = ids["happy"]
    failing = results(fail(INVOICES, "happy", 0, happy))
    fixer = FakeFixer()
    build = FakeBuild(BuildResult(False, "cannot find symbol"), BuildResult(False, "cannot find symbol"))

    report = run_and_fix(repo, project, QueueRunner(failing, failing, failing, failing),
                         FakeDiagnoser(f"{happy}: test-bug - wrong field"), fixer, build)

    assert len(fixer.prompts) == 2 and "cannot find symbol" in fixer.prompts[1]
    assert report.fix.outcomes[happy] == ("not-fixed", "the project does not compile after the fix")


def test_uncommitted_changes_skip_fixing(repo, project, ids):
    happy = ids["happy"]
    failing = results(fail(INVOICES, "happy", 0, happy))
    (project / TEST_FILE).write_text("// edited by hand", encoding="utf-8")
    fixer = FakeFixer()

    report = run_and_fix(repo, project, QueueRunner(failing, failing, failing, failing),
                         FakeDiagnoser(f"{happy}: test-bug - wrong field"), fixer)

    assert fixer.prompts == [] and "uncommitted changes" in report.fix.skipped
    assert (project / TEST_FILE).read_text(encoding="utf-8") == "// edited by hand"


def test_report_shows_fix_outcomes(repo, project, ids):
    happy = ids["happy"]
    failing, passing = results(fail(INVOICES, "happy", 0, happy)), results(ok(INVOICES, "happy", 0, happy))
    run_and_fix(repo, project, QueueRunner(failing, failing, failing, failing, passing, passing, passing),
                FakeDiagnoser(f"{happy}: test-bug - wrong field"), FakeFixer(f"{happy}: fixed - right field now"))

    markdown = render_markdown(build_report(repo))

    assert "### Fixes (1/1 test-bug fixed)" in markdown
    assert f"- {happy} (test-bug): **fixed**, right field now" in markdown


def test_fixer_prompt_carries_the_writers_reference_and_not_its_steps():
    writer = "# Writer\n\n## Steps\n\nwrite\n\n## Reference\n\n### Layout\n\nfiles\n\n## Report\n\nreport\n"

    prompt = fixer_prompt("# Fixer\n\n## Steps\n\nfix\n", writer)

    assert prompt == "# Fixer\n\n## Steps\n\nfix\n\n## Reference\n\n### Layout\n\nfiles\n"
