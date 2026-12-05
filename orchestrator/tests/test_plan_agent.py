from pathlib import Path

import pytest
import yaml

from atg.agent import check_tool_use
from atg.init import project_default_role, project_roles
from atg.plan import plan
from atg.plan_agent import PlanReportError, read_proposals
from atg.repository import SqliteRepository
from atg.spec import load_spec
from atg.sync import sync

FIXTURES = Path(__file__).parent / "fixtures"
PETSTORE = FIXTURES / "petstore-v2.json"


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    yield repository
    repository.close()


@pytest.fixture(scope="module")
def petstore():
    return load_spec(PETSTORE).endpoints


def tag(endpoints, name):
    return [e for e in endpoints if e.tag == name]


class FakePlanner:
    """Answers each tag with the report queued for it; records every prompt."""

    def __init__(self, reports):
        self.reports, self.prompts = reports, []

    def propose(self, prompt):
        self.prompts.append(prompt)
        name = next(line.split("`")[1] for line in prompt.splitlines() if line.startswith("- **Tag:**"))
        return self.reports.get(name, "SCENARIOS: none\nDEPENDENCIES: none\nPERMISSIONS: none"), 0.02


PET_REPORT = """Here is the plan.

SCENARIOS:
- PUT /pet | status-code | 404 | unknown-pet-update | Updating a pet id that does not exist -> 404
- GET /pet/findByStatus | happy | 200 | filter-matches | Every returned pet has the requested status
DEPENDENCIES:
- DELETE /pet/{} | petId | POST /pet
PERMISSIONS:
- admin | DELETE /pet/{} | allowed | scope write:pets
- viewer | DELETE /pet/{} | forbidden | only scope read:pets
"""


# --- reading the report -------------------------------------------------------

def test_valid_report_lines_are_kept(petstore):
    proposals = read_proposals(PET_REPORT, tag(petstore, "pet"), petstore, ["admin", "viewer"])

    assert [(s.endpoint_key, s.type, s.expected_status, s.target) for s in proposals.scenarios] == [
        ("PUT /pet", "status-code", 404, "agent.unknown-pet-update"),
        ("GET /pet/findByStatus", "happy", 200, "agent.filter-matches"),
    ]
    assert proposals.dependencies == [("DELETE /pet/{}", "petId", "POST /pet")]
    assert [(p.role, p.allowed) for p in proposals.permissions] == [("admin", True), ("viewer", False)]
    assert proposals.rejected == []


@pytest.mark.parametrize("line, reason", [
    ("- POST /pet | status-code | 409 | duplicate | Same pet twice", "status 409 is not documented for POST /pet"),
    ("- GET /store/inventory | happy | 200 | counts | Counts", "is not an endpoint of this tag"),
    ("- PUT /pet | smoke | 400 | x | y", "type must be one of"),
    ("- PUT /pet | status-code | 400 | Bad_Name | y", "name must be lower-case"),
    ("- PUT /pet | status-code | 400 | only-four-cells", "expected: endpoint | type | status | name | intent"),
])
def test_scenarios_the_spec_does_not_back_are_rejected_with_the_reason(petstore, line, reason):
    proposals = read_proposals(f"SCENARIOS:\n{line}", tag(petstore, "pet"), petstore, [])

    assert proposals.scenarios == []
    assert len(proposals.rejected) == 1 and reason in proposals.rejected[0]


def test_default_status_on_a_happy_path_means_an_assumed_200(petstore):
    text = """SCENARIOS:
- POST /user | happy | default | readable | The created user can be read by username
- GET /user/{} | happy | default | readable | Reads it
"""
    proposals = read_proposals(text, tag(petstore, "user"), petstore, [])

    assert [(s.endpoint_key, s.expected_status, s.assumed) for s in proposals.scenarios] == [("POST /user", 200, True)]
    assert "status default is not documented for GET /user/{}" in proposals.rejected[0]


def test_dependencies_need_a_real_field_and_a_known_producer(petstore):
    text = """DEPENDENCIES:
- DELETE /pet/{} | ownerId | POST /owner
- DELETE /pet/{} | petId | POST /owners
- POST /pet | petId | POST /pet
"""
    proposals = read_proposals(text, tag(petstore, "pet"), petstore, [])

    assert proposals.dependencies == []
    assert [r.rsplit("(", 1)[1] for r in proposals.rejected] == [
        "DELETE /pet/{} has no field `ownerId`)", "unknown producer POST /owners)",
        "POST /pet has no field `petId`)"]


def test_permissions_for_unknown_roles_are_rejected(petstore):
    proposals = read_proposals("PERMISSIONS:\n- root | DELETE /pet/{} | allowed | no hint",
                               tag(petstore, "pet"), petstore, ["admin"])

    assert proposals.permissions == [] and "unknown role root" in proposals.rejected[0]


def test_answer_without_any_section_is_an_error(petstore):
    with pytest.raises(PlanReportError):
        read_proposals("I could not find anything to add.", tag(petstore, "pet"), petstore, [])


# --- plan(repo, planner) -------------------------------------------------------

def agent_scenarios(repo):
    return {(s.endpoint_key, s.target): s for s in repo.scenarios() if s.origin == "agent"}


def test_agent_scenarios_dependencies_and_permissions_are_stored(repo):
    sync(PETSTORE, repo)
    planner = FakePlanner({"pet": PET_REPORT})

    report = plan(repo, planner, ["admin", "viewer"])

    assert len(planner.prompts) == 3  # one session per tag
    scenarios = agent_scenarios(repo)
    assert set(scenarios) == {("PUT /pet", "agent.unknown-pet-update"), ("GET /pet/findByStatus", "agent.filter-matches")}
    assert scenarios[("PUT /pet", "agent.unknown-pet-update")].intent == "Updating a pet id that does not exist -> 404"
    assert scenarios[("GET /pet/findByStatus", "agent.filter-matches")].intent.endswith("requested status -> 200")
    assert {s.id for s in scenarios.values()} <= set(report.added)
    assert [(d.endpoint_key, d.field, d.producer_key, d.origin) for d in repo.dependencies()
            if d.endpoint_key == "DELETE /pet/{}"] == [("DELETE /pet/{}", "petId", "POST /pet", "agent")]
    assert [(p.role, p.endpoint_key, p.allowed, p.confirmed) for p in repo.permissions()] == [
        ("admin", "DELETE /pet/{}", True, False), ("viewer", "DELETE /pet/{}", False, False)]
    assert report.cost_usd == pytest.approx(0.06)


def test_planning_input_carries_roles_planned_scenarios_and_documentation(repo):
    sync(PETSTORE, repo)
    planner = FakePlanner({})

    plan(repo, planner, ["admin"])

    prompt = next(p for p in planner.prompts if "`pet`" in p)
    assert "- **Roles:** `admin`" in prompt
    assert "| GET /pet/{} | status-code | - | 404 | Non-existing resource id -> 404 |" in prompt
    assert '"Pet not found"' in prompt and '"write:pets"' in prompt
    assert "- GET /store/inventory (store): Returns pet inventories by status" in prompt


def test_replanning_does_not_call_the_agent_for_endpoints_it_has_seen(repo):
    sync(PETSTORE, repo)
    plan(repo, FakePlanner({"pet": PET_REPORT}), [])
    before = agent_scenarios(repo)
    planner = FakePlanner({})

    report = plan(repo, planner, [])

    assert planner.prompts == [] and report.added == report.retired == []
    assert agent_scenarios(repo) == before


def test_a_changed_endpoint_is_planned_again_and_dropped_proposals_are_retired(repo, tmp_path):
    sync(PETSTORE, repo)
    plan(repo, FakePlanner({"pet": PET_REPORT}), [])
    kept = agent_scenarios(repo)[("PUT /pet", "agent.unknown-pet-update")]
    document = yaml.safe_load(PETSTORE.read_text(encoding="utf-8"))
    document["paths"]["/pet"]["put"]["responses"]["409"] = {"description": "Conflict"}
    document["paths"]["/pet/findByStatus"]["get"]["responses"]["422"] = {"description": "Bad filter"}
    changed = tmp_path / "petstore.json"
    changed.write_text(yaml.safe_dump(document), encoding="utf-8")
    sync(changed, repo)
    planner = FakePlanner({"pet": "SCENARIOS:\n"
                                  "- PUT /pet | status-code | 404 | unknown-pet-update | Unknown id -> 404\n"})

    report = plan(repo, planner, [])

    prompt = planner.prompts[0]
    assert "### PUT /pet" in prompt and "### GET /pet/findByStatus" in prompt and "### POST /pet\n" not in prompt
    after = agent_scenarios(repo)
    assert after[("PUT /pet", "agent.unknown-pet-update")].id == kept.id
    assert after[("GET /pet/findByStatus", "agent.filter-matches")].status == "retired"
    assert after[("GET /pet/findByStatus", "agent.filter-matches")].id in report.retired


def test_unreadable_answer_changes_nothing_and_is_retried_next_time(repo):
    sync(PETSTORE, repo)

    report = plan(repo, FakePlanner({"pet": "Sorry, no idea."}), [])

    failed = next(r for r in report.agent if r.tag == "pet")
    assert "none of the sections" in failed.error
    assert agent_scenarios(repo) == {}
    planner = FakePlanner({})
    plan(repo, planner, [])
    assert len(planner.prompts) == 1 and "`pet`" in planner.prompts[0]


def test_confirmed_permissions_survive_a_new_proposal(repo):
    sync(PETSTORE, repo)
    repo.propose_permissions(["DELETE /pet/{}"], [("viewer", "DELETE /pet/{}", True, "no hint")])
    repo._db.execute("UPDATE role_permissions SET confirmed = 1")

    plan(repo, FakePlanner({"pet": PET_REPORT}), ["admin", "viewer"])

    cells = {(p.role, p.endpoint_key): (p.allowed, p.confirmed) for p in repo.permissions()}
    assert cells == {("admin", "DELETE /pet/{}"): (True, False), ("viewer", "DELETE /pet/{}"): (True, True)}


def test_plan_without_a_planner_stores_derived_dependencies_only(repo):
    sync(PETSTORE, repo)

    plan(repo)

    assert ("POST /store/order", "petId", "POST /pet", "derived") in {
        (d.endpoint_key, d.field, d.producer_key, d.origin) for d in repo.dependencies()}
    assert agent_scenarios(repo) == {} and repo.permissions() == []


# --- adapters and helpers -------------------------------------------------------

def test_a_session_without_tools_may_use_none(tmp_path):
    assert check_tool_use(tmp_path, "Read", {"file_path": str(tmp_path / "a")}, ())[0] is False


def test_roles_come_from_every_credentials_file_in_first_written_order(tmp_path):
    resources = tmp_path / "src/test/resources"
    resources.mkdir(parents=True)
    (resources / "credentials-qa.properties").write_text(
        "# comment\nrole.admin.username=a\nrole.admin.password=b\nrole.viewer.token=t\n", encoding="utf-8")
    (resources / "credentials-uat.properties").write_text("role.auditor.apikey=k\n", encoding="utf-8")

    assert project_roles(tmp_path) == ["admin", "viewer", "auditor"]


def test_documentation_is_kept_without_changing_the_definition_hash(tmp_path):
    document = yaml.safe_load(PETSTORE.read_text(encoding="utf-8"))
    document["paths"]["/pet"]["put"]["responses"]["404"]["description"] = "No such pet"
    document["paths"]["/pet"]["put"]["summary"] = "Replace a pet"
    changed = tmp_path / "petstore.json"
    changed.write_text(yaml.safe_dump(document), encoding="utf-8")

    before = {e.key: e for e in load_spec(PETSTORE).endpoints}["PUT /pet"]
    after = {e.key: e for e in load_spec(changed).endpoints}["PUT /pet"]

    assert after.hash == before.hash
    assert after.definition["response_descriptions"]["404"] == "No such pet"
    assert after.definition["summary"] == "Replace a pet"


def test_default_role_comes_from_the_environment_config(tmp_path):
    resources = tmp_path / "src/test/resources"
    resources.mkdir(parents=True)
    (resources / "qa.properties").write_text("base.url=http://x\nauth.default.role=admin\n", encoding="utf-8")

    assert project_default_role(tmp_path, "qa") == "admin"
    assert project_default_role(tmp_path, "uat") is None
