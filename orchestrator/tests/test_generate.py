import re
import subprocess
from pathlib import Path

import pytest

from atg.agent import AgentResult
from atg.build import BuildResult
from atg.generate import generate
from atg.plan import plan
from atg.repository import SqliteRepository
from atg.sync import sync

FIXTURES = Path(__file__).parent / "fixtures"
CRM = FIXTURES / "crm-oas3.yaml"
CORE_FILE = "src/main/java/api/client/ApiClient.java"


# --- fakes for the two external adapters -------------------------------------

class FakeSession:
    def __init__(self, agent, project):
        self.agent, self.project, self.prompts = agent, project, []

    def run(self, prompt):
        self.prompts.append(prompt)
        tag = re.search(r"\*\*Tag:\*\* `([^`]+)`", prompt).group(1)
        ids = sorted(set(re.findall(r"\| (SCN-\d+) \|", prompt)), key=lambda s: int(s[4:]))
        test_file = self.project / f"src/test/java/api/tests/{tag}/{tag.title()}Test.java"
        test_file.parent.mkdir(parents=True, exist_ok=True)
        test_file.write_text("// " + " ".join(ids), encoding="utf-8")
        if tag in self.agent.touch_core_for:
            (self.project / CORE_FILE).write_text("// changed by the agent", encoding="utf-8")
        skipped = [i for i in ids if i in self.agent.skip]
        lines = ["FILES:", str(test_file), "SCENARIOS:"]
        lines += [f"{i} -> {tag.title()}Test#case{i[4:]}" for i in ids if i not in skipped]
        lines += ["SKIPPED:"] + ([f"{i}: core (no multipart)" for i in skipped] or ["none"])
        lines += ["CORE REQUESTS:"] + [f"- {n}" for n in self.agent.core_requests.get(tag, ["none"])]
        lines += ["SPEC DOUBTS:"] + [f"- {n}" for n in self.agent.spec_doubts.get(tag, ["none"])]
        return AgentResult(text="\n".join(lines), cost_usd=0.25)

    def follow_up(self, prompt):
        self.prompts.append(prompt)
        return AgentResult(text="FILES: none\nSCENARIOS: none\n", cost_usd=0.05)


class FakeAgent:
    def __init__(self, touch_core_for=(), skip=(), core_requests=None, spec_doubts=None):
        self.touch_core_for, self.skip, self.sessions = set(touch_core_for), set(skip), []
        self.core_requests, self.spec_doubts = core_requests or {}, spec_doubts or {}

    def start(self, system_prompt, project):
        session = FakeSession(self, Path(project))
        self.sessions.append(session)
        return session


class FakeBuild:
    """Returns the queued results in order, then passes."""

    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    def compile(self, project):
        self.calls += 1
        return self.results.pop(0) if self.results else BuildResult(ok=True, output="")


# --- fixtures ----------------------------------------------------------------

@pytest.fixture(autouse=True)
def git_identity(monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.com")


@pytest.fixture
def template(tmp_path):
    root = tmp_path / "template"
    (root / CORE_FILE).parent.mkdir(parents=True)
    (root / CORE_FILE).write_text("// core", encoding="utf-8")
    (root / "pom.xml").write_text("<project/>", encoding="utf-8")
    return root


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    sync(CRM, repository)
    plan(repository)
    yield repository
    repository.close()


def run_generate(repo, tmp_path, template, agent=None, build=None):
    return generate(repo, tmp_path / "project", template, "SYSTEM PROMPT",
                    agent or FakeAgent(), build or FakeBuild())


def git(project, *args):
    return subprocess.run(["git", *args], cwd=project, capture_output=True, text=True, check=True).stdout


def tag_of(session):
    return re.search(r"\*\*Tag:\*\* `([^`]+)`", session.prompts[0]).group(1)


# --- tests -------------------------------------------------------------------

def test_tags_are_generated_in_dependency_order(repo, tmp_path, template):
    agent = FakeAgent()

    run_generate(repo, tmp_path, template, agent)

    assert [tag_of(s) for s in agent.sessions] == ["customers", "billing"]


def test_session_input_carries_endpoints_scenarios_and_dependencies(repo, tmp_path, template):
    agent = FakeAgent()

    run_generate(repo, tmp_path, template, agent)

    billing = agent.sessions[1].prompts[0]
    planned = [s.id for s in repo.scenarios("POST /invoices")]
    assert "**Mode:** `new`" in billing
    assert "POST /invoices" in billing and '"minimum": 0' in billing
    assert all(f"| {i} |" in billing for i in planned)
    assert "| `customerId` | `POST /customers` |" in billing
    assert "src/test/java/api/tests/customers/CustomersTest.java" in billing  # existing code from the first tag


def test_successful_run_creates_project_branch_and_one_commit_per_tag(repo, tmp_path, template):
    report = run_generate(repo, tmp_path, template)

    project = tmp_path / "project"
    assert (project / CORE_FILE).read_text(encoding="utf-8") == "// core"
    assert git(project, "branch", "--show-current").startswith("gen/")
    subjects = git(project, "log", "--format=%s").splitlines()
    assert subjects[:2] == ["Generate billing tests", "Generate customers tests"]
    assert [t.status for t in report.tags] == ["ok", "ok"]
    assert {s.status for s in repo.scenarios()} == {"implemented"}
    assert {e.status for e in repo.endpoints()} == {"generated"}
    assert repo.scenarios("POST /invoices")[0].implemented_by.startswith("BillingTest#case")


def test_session_that_changes_core_files_is_rejected_and_reverted(repo, tmp_path, template):
    report = run_generate(repo, tmp_path, template, FakeAgent(touch_core_for={"customers"}))

    project = tmp_path / "project"
    customers, billing = report.tags
    assert customers.status == "failed" and "core" in customers.reason
    assert (project / CORE_FILE).read_text(encoding="utf-8") == "// core"
    assert not (project / "src/test/java/api/tests/customers").exists()
    assert all(s.status == "planned" for s in repo.scenarios("POST /customers"))
    assert billing.status == "ok"


def test_compile_errors_get_one_fix_turn(repo, tmp_path, template):
    agent = FakeAgent()
    build = FakeBuild(BuildResult(ok=False, output="[ERROR] cannot find symbol PetModel"))

    report = run_generate(repo, tmp_path, template, agent, build)

    first = agent.sessions[0]
    assert len(first.prompts) == 2
    assert "cannot find symbol PetModel" in first.prompts[1]
    assert report.tags[0].status == "ok"
    assert report.tags[0].cost_usd == pytest.approx(0.30)


def test_tag_that_still_does_not_compile_fails_and_is_reverted(repo, tmp_path, template):
    build = FakeBuild(BuildResult(ok=False, output="error 1"), BuildResult(ok=False, output="error 2"))

    report = run_generate(repo, tmp_path, template, build=build)

    assert report.tags[0].status == "failed" and "compile" in report.tags[0].reason
    assert not (tmp_path / "project/src/test/java/api/tests/customers").exists()
    assert report.tags[1].status == "ok"


def test_skipped_scenarios_stay_planned_and_are_reported(repo, tmp_path, template):
    skipped_id = repo.scenarios("POST /invoices")[0].id

    report = run_generate(repo, tmp_path, template, FakeAgent(skip={skipped_id}))

    billing = report.tags[1]
    assert skipped_id in billing.skipped
    assert {s.id: s.status for s in repo.scenarios("POST /invoices")}[skipped_id] == "planned"


def test_second_run_with_nothing_planned_does_nothing(repo, tmp_path, template):
    run_generate(repo, tmp_path, template)
    agent = FakeAgent()

    report = run_generate(repo, tmp_path, template, agent)

    assert report.branch is None and report.tags == [] and agent.sessions == []


def test_stale_endpoint_is_sent_in_update_mode(repo, tmp_path, template):
    run_generate(repo, tmp_path, template)
    changed = tmp_path / "crm-changed.yaml"
    changed.write_text(CRM.read_text(encoding="utf-8").replace("minimum: 0", "minimum: 1"), encoding="utf-8")
    sync(changed, repo)
    plan(repo)
    agent = FakeAgent()

    run_generate(repo, tmp_path, template, agent)

    assert [tag_of(s) for s in agent.sessions] == ["billing"]
    assert "**Mode:** `update`" in agent.sessions[0].prompts[0]


def test_only_tags_limits_the_run_and_leaves_other_tags_planned(repo, tmp_path, template):
    agent = FakeAgent()

    generate(repo, tmp_path / "project", template, "SYSTEM PROMPT", agent, FakeBuild(), only_tags=["billing"])

    assert [tag_of(s) for s in agent.sessions] == ["billing"]
    assert all(s.status == "planned" for s in repo.scenarios("POST /customers"))


def test_agent_notes_are_stored_and_replaced_by_the_tags_next_session(repo, tmp_path, template):
    run_generate(repo, tmp_path, template, FakeAgent(
        core_requests={"billing": ["RestUtils cannot send custom headers"]},
        spec_doubts={"billing": ["POST /invoices documents no 409"], "customers": ["GET /customers/{} has no 400"]}))

    assert [(n.tag, n.kind, n.text) for n in repo.notes()] == [
        ("billing", "core-request", "RestUtils cannot send custom headers"),
        ("billing", "spec-doubt", "POST /invoices documents no 409"),
        ("customers", "spec-doubt", "GET /customers/{} has no 400"),
    ]

    changed = tmp_path / "crm-changed.yaml"
    changed.write_text(CRM.read_text(encoding="utf-8").replace("minimum: 0", "minimum: 1"), encoding="utf-8")
    sync(changed, repo)
    plan(repo)
    run_generate(repo, tmp_path, template, FakeAgent())

    assert [(n.tag, n.kind) for n in repo.notes()] == [("customers", "spec-doubt")]


def test_template_core_tests_are_not_copied_into_projects(repo, tmp_path, template):
    core_test = template / "src/test/java/api/core/BearerTokenAuthProviderTest.java"
    core_test.parent.mkdir(parents=True)
    core_test.write_text("// core test", encoding="utf-8")
    (template / "src/test/resources/testng").mkdir(parents=True)
    (template / "src/test/resources/testng/core-suite.xml").write_text("<suite/>", encoding="utf-8")
    (template / "src/test/resources/testng/suite.xml").write_text("<suite/>", encoding="utf-8")

    run_generate(repo, tmp_path, template)

    project = tmp_path / "project"
    assert not (project / "src/test/java/api/core").exists()
    assert not (project / "src/test/resources/testng/core-suite.xml").exists()
    assert (project / "src/test/resources/testng/suite.xml").exists()


def test_a_cancel_keeps_finished_tags_and_discards_the_one_in_progress(repo, tmp_path, template):
    from atg.progress import Cancelled, Progress

    progress = Progress()

    class CancelInSecondTag(FakeAgent):
        def start(self, system_prompt, project):
            session = super().start(system_prompt, project)
            if len(self.sessions) == 2:
                plain_run = session.run

                def run_and_cancel(prompt):
                    result = plain_run(prompt)  # writes BillingTest.java, then the person presses Cancel
                    progress.cancel()
                    progress.check()
                    return result
                session.run = run_and_cancel
            return session

    with pytest.raises(Cancelled):
        generate(repo, tmp_path / "project", template, "SYSTEM PROMPT", CancelInSecondTag(), FakeBuild(),
                 progress=progress)

    project = tmp_path / "project"
    assert git(project, "log", "--format=%s").splitlines()[0] == "Generate customers tests"
    assert git(project, "status", "--porcelain") == ""
    assert not (project / "src/test/java/api/tests/billing").exists()
    assert {s.status for s in repo.scenarios("POST /invoices")} == {"planned"}
    kinds = [(e.kind, e.data.get("tag")) for e in progress.events()]
    assert ("tag_finished", "customers") in kinds and ("tag_discarded", "billing") in kinds


def test_work_branches_are_valid_git_names_whatever_the_tags(tmp_path):
    import subprocess
    from datetime import datetime

    from atg.generate import work_branch

    now = datetime(2026, 12, 6, 13, 49, 22)
    tags = ["2FA", "Auth", "Custom Response", "HTTP", "IP", "Icon", "Image", "Posts", "Products"]
    assert work_branch("gen", tags, now) == "gen/20261206-134922-2FA-Auth-and-7-more"
    assert work_branch("fix", ["Custom Response"], now) == "fix/20261206-134922-Custom-Response"
    assert work_branch("gen", ["..", "~^:?*[ \\\\"], now) == "gen/20261206-134922"
    assert work_branch("gen", ["user.lock", "Ünïcode tag"], now) == "gen/20261206-134922-user-lock-n-code-tag"
    for name in [work_branch("gen", tags, now), work_branch("gen", ["user.lock", "a b", "c/d"], now)]:
        assert subprocess.run(["git", "check-ref-format", "--branch", name], capture_output=True).returncode == 0, name


def _repo(tmp_path):
    from atg.generate import git
    project = tmp_path / "p"
    (project / "src").mkdir(parents=True)
    (project / "src" / "A.java").write_text("class A {}\n", encoding="utf-8")
    git(project, "init", "-q")
    git(project, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    git(project, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    git(project, "config", "user.name", "t")
    git(project, "config", "user.email", "t@t")
    (project / ".idea").mkdir()
    (project / ".idea" / "workspace.xml").write_text("<ide/>", encoding="utf-8")  # the person's, untracked
    return project


def test_untracked_files_are_not_changes_and_survive_a_discard(tmp_path):
    from atg.generate import discard_work, tracked_changes, untracked
    project = _repo(tmp_path)
    assert tracked_changes(project) == []

    before = untracked(project)
    (project / "src" / "A.java").write_text("class A { broken }\n", encoding="utf-8")
    (project / "src" / "pet").mkdir()
    (project / "src" / "pet" / "PetTest.java").write_text("class PetTest {}\n", encoding="utf-8")
    assert tracked_changes(project) == ["src/A.java"]

    discard_work(project, before)

    assert (project / ".idea" / "workspace.xml").exists()
    assert not (project / "src" / "pet").exists()
    assert (project / "src" / "A.java").read_text(encoding="utf-8") == "class A {}\n"


def test_the_tools_commit_leaves_the_persons_untracked_files_out(tmp_path):
    from atg.generate import commit_work, git, untracked
    project = _repo(tmp_path)
    before = untracked(project)
    (project / "src" / "PetTest.java").write_text("class PetTest {}\n", encoding="utf-8")

    commit_work(project, before, "Generate pet tests")

    committed = git(project, "show", "--name-only", "--format=", "HEAD").split()
    assert committed == ["src/PetTest.java"] and untracked(project) == {".idea/workspace.xml"}
