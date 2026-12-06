import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from atg import server
from atg.server import Workspace, create_app
from test_init import FakeProber, git_identity, template  # noqa: F401

PETSTORE = Path(__file__).parent / "fixtures" / "petstore-v2.json"
TOKEN = "test-token"
ANSWERS = {"base_url": "https://petstore.example", "verify": False, "roles": "user", "key.user": "${PET_KEY}"}


@pytest.fixture
def workspace(tmp_path, template):
    return Workspace(tmp_path / "home", tmp_path / "projects", template, prober=FakeProber())


@pytest.fixture
def client(workspace):
    with TestClient(create_app(workspace, TOKEN), base_url="http://127.0.0.1",
                    headers={"X-ATG-Token": TOKEN}) as test_client:
        yield test_client


def wait(client, op_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        view = client.get(f"/api/operations/{op_id}").json()
        if view["status"] != "running":
            return view
        time.sleep(0.05)
    raise AssertionError(f"operation {op_id} still running")


@pytest.fixture
def project(client):
    response = client.post("/api/projects", json={"name": "petstore", "spec": str(PETSTORE), "answers": ANSWERS})
    assert response.status_code == 200, response.text
    return response.json()


# --- the guard ---------------------------------------------------------------------------------

def test_every_api_call_needs_the_token(workspace):
    with TestClient(create_app(workspace, TOKEN), base_url="http://127.0.0.1") as anonymous:
        assert anonymous.get("/api/health").status_code == 401
        assert anonymous.get("/api/health", headers={"X-ATG-Token": "guess"}).status_code == 401
        assert anonymous.get(f"/api/health?token={TOKEN}").status_code == 200


def test_requests_for_another_host_are_refused(workspace):
    """A web page that rebinds its own domain to 127.0.0.1 still sends its own Host header."""
    with TestClient(create_app(workspace, TOKEN), base_url="http://evil.example",
                    headers={"X-ATG-Token": TOKEN}) as remote:
        assert remote.get("/api/health").status_code == 403


# --- projects and the wizard -------------------------------------------------------------------

def test_spec_preview_shows_what_the_first_wizard_step_needs(client):
    preview = client.post("/api/spec/preview", json={"source": str(PETSTORE)}).json()

    assert preview["title"] == "Swagger Petstore" and preview["endpoints"] == 20
    assert set(preview["tags"]) == {"pet", "store", "user"}
    assert {a["type"] for a in preview["auth"]} == {"apiKey", "oauth2"}


def test_a_bad_spec_is_a_400_with_the_reason(client):
    response = client.post("/api/spec/preview", json={"source": "no-such-file.json"})

    assert response.status_code == 400 and response.json()["detail"]


def test_create_project_runs_init_and_lists_it(client, project, tmp_path):
    folder = Path(project["path"])

    assert folder == (tmp_path / "projects" / "petstore").resolve() and project["available"]
    assert (folder / "tests" / "pom.xml").exists()
    assert "${PET_KEY}" in (folder / "tests/src/test/resources/credentials-qa.properties").read_text()
    assert [p["id"] for p in client.get("/api/projects").json()] == [project["id"]]
    again = client.post("/api/projects", json={"name": "petstore", "spec": str(PETSTORE), "answers": ANSWERS})
    assert again.status_code == 409


def test_a_missing_wizard_answer_is_a_400_naming_it(client):
    answers = {k: v for k, v in ANSWERS.items() if k != "key.user"}

    response = client.post("/api/projects", json={"name": "p2", "spec": str(PETSTORE), "answers": answers})

    assert response.status_code == 400 and "key.user" in response.json()["detail"]


def test_projects_survive_a_restart_and_can_be_forgotten(client, project, workspace, template):
    again = Workspace(workspace.home, workspace.projects_root, template)
    assert [p["id"] for p in again.projects()] == [project["id"]]

    client.delete(f"/api/projects/{project['id']}")

    assert client.get("/api/projects").json() == []
    assert Path(project["path"], "atg.db").exists()  # forgetting keeps the files
    reopened = client.post("/api/projects/open", json={"path": project["path"]}).json()
    assert reopened["id"] == project["id"]


def test_settings_validate_the_provider(client):
    assert client.get("/api/settings").json() == {"provider": "sdk"}
    assert client.put("/api/settings", json={"provider": "openai"}).status_code == 400
    assert client.put("/api/settings", json={"theme": "dark"}).status_code == 400
    assert client.put("/api/settings", json={"provider": "anthropic"}).json()["provider"] == "anthropic"


# --- operations ----------------------------------------------------------------------------------

def test_plan_without_the_agent_runs_in_the_background_and_reports(client, project):
    started = client.post(f"/api/projects/{project['id']}/operations",
                          json={"kind": "plan", "options": {"agent": False}})
    assert started.status_code == 202

    done = wait(client, started.json()["id"])

    assert done["status"] == "done", done["error"]
    assert len(done["result"]["planned_endpoints"]) == 20
    assert done["result"]["added"] == []  # init planned already; nothing changed since
    assert done["events"][-1]["kind"] == "finished"
    summary = client.get(f"/api/projects/{project['id']}").json()
    assert summary["report"]["total"]["scenarios"] > 0 and summary["operations"][0]["kind"] == "plan"


@pytest.fixture
def slow(monkeypatch):
    """An operation that runs until cancelled, reporting each step."""
    release = threading.Event()

    def operation(ws, repo, options, progress):
        for step in range(500):
            progress.check()
            progress.event("tag_started", step="slow", tag=f"t{step}")
            release.wait(0.01)
        return {"steps": 500}

    monkeypatch.setitem(server.OPERATIONS, "slow", operation)
    return release


def test_one_operation_per_project_and_cancel_stops_it(client, project, slow):
    first = client.post(f"/api/projects/{project['id']}/operations", json={"kind": "slow"}).json()

    busy = client.post(f"/api/projects/{project['id']}/operations", json={"kind": "plan"})
    assert busy.status_code == 409 and "slow is still running" in busy.json()["detail"]
    assert client.get("/api/projects").json()[0]["running"] == first["id"]

    client.post(f"/api/operations/{first['id']}/cancel")
    done = wait(client, first["id"])

    assert done["status"] == "cancelled" and done["result"] is None
    assert client.get("/api/projects").json()[0]["running"] is None
    again = client.post(f"/api/projects/{project['id']}/operations", json={"kind": "plan",
                                                                         "options": {"agent": False}})
    assert again.status_code == 202


def test_the_event_stream_replays_from_since_and_ends_with_the_operation(client, project, slow):
    op = client.post(f"/api/projects/{project['id']}/operations", json={"kind": "slow"}).json()
    time.sleep(0.1)
    client.post(f"/api/operations/{op['id']}/cancel")
    wait(client, op["id"])

    with client.stream("GET", f"/api/operations/{op['id']}/events?since=2") as response:
        events = [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: ")]

    assert events[0]["seq"] == 2
    assert [e["seq"] for e in events] == list(range(2, 2 + len(events)))
    assert events[-1]["kind"] == "finished" and events[-1]["data"]["status"] == "cancelled"


def test_a_failing_operation_reports_the_error_and_frees_the_project(client, project, monkeypatch):
    def broken(ws, repo, options, progress):
        raise RuntimeError("maven is not installed")

    monkeypatch.setitem(server.OPERATIONS, "broken", broken)
    op = client.post(f"/api/projects/{project['id']}/operations", json={"kind": "broken"}).json()

    done = wait(client, op["id"])

    assert done["status"] == "failed" and done["error"] == "RuntimeError: maven is not installed"
    assert client.get("/api/projects").json()[0]["running"] is None


def test_unknown_operations_and_projects_are_refused(client, project):
    assert client.post(f"/api/projects/{project['id']}/operations", json={"kind": "deploy"}).status_code == 400
    assert client.post("/api/projects/nope/operations", json={"kind": "plan"}).status_code == 404
    assert client.get("/api/operations/nope").status_code == 404


# --- plan review, acceptance, secrets ------------------------------------------------------------

def test_the_plan_view_groups_scenarios_by_tag_and_scenarios_can_be_excluded(client, project):
    view = client.get(f"/api/projects/{project['id']}/plan").json()

    assert [t["tag"] for t in view["tags"]] == ["pet", "store", "user"]
    assert view["roles"] == ["user"] and view["default_role"] == "user"
    scenario = view["tags"][0]["endpoints"][0]["scenarios"][0]
    assert scenario["status"] == "planned"

    excluded = client.patch(f"/api/projects/{project['id']}/scenarios/{scenario['id']}", json={"status": "excluded"})
    assert excluded.json() == {"id": scenario["id"], "status": "excluded"}
    assert client.patch(f"/api/projects/{project['id']}/scenarios/{scenario['id']}",
                        json={"status": "implemented"}).status_code == 400
    assert client.patch(f"/api/projects/{project['id']}/scenarios/SCN-99999",
                        json={"status": "planned"}).status_code == 404


def test_confirmed_permissions_become_auth_scenarios_at_once(client, project):
    cells = [{"role": "user", "endpoint": "DELETE /pet/{}", "allowed": False}]

    result = client.put(f"/api/projects/{project['id']}/permissions", json={"cells": cells}).json()

    assert result["confirmed"] == 1 and result["added"] >= 1
    view = client.get(f"/api/projects/{project['id']}/plan").json()
    cell = next(p for p in view["permissions"] if p["endpoint_key"] == "DELETE /pet/{}")
    assert (cell["allowed"], cell["confirmed"], cell["reason"]) == (False, True, "set in review")
    assert client.put(f"/api/projects/{project['id']}/permissions",
                      json={"cells": [{"role": "root", "endpoint": "DELETE /pet/{}"}]}).status_code == 400


def git(folder, *args):
    import subprocess
    return subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, check=True).stdout


def test_generated_work_is_listed_and_accepted_into_the_projects_own_branch(client, project):
    tests = Path(project["path"]) / "tests"
    base = git(tests, "branch", "--show-current").strip()
    assert client.get(f"/api/projects/{project['id']}/work").json()["pending"] is False

    git(tests, "checkout", "-q", "-b", "gen/20261206-pet")
    (tests / "PetTest.java").write_text("class PetTest {}\n", encoding="utf-8")
    git(tests, "add", "-A")
    git(tests, "commit", "-q", "-m", "Generate pet tests")
    git(tests, "checkout", "-q", "-b", "ci/20261206")
    (tests / "Jenkinsfile").write_text("pipeline {}\n", encoding="utf-8")
    git(tests, "add", "-A")
    git(tests, "commit", "-q", "-m", "Add CI files")

    work = client.get(f"/api/projects/{project['id']}/work").json()
    assert work["pending"] and work["base"] == base and work["branch"] == "ci/20261206"
    assert [c["subject"] for c in work["commits"]] == ["Generate pet tests", "Add CI files"]
    assert {f["path"] for f in work["files"]} == {"PetTest.java", "Jenkinsfile"}

    accepted = client.post(f"/api/projects/{project['id']}/work/accept").json()

    assert accepted["merged_into"] == base and set(accepted["branches"]) == {"gen/20261206-pet", "ci/20261206"}
    assert git(tests, "branch", "--show-current").strip() == base
    assert (tests / "PetTest.java").exists() and git(tests, "branch", "--list", "gen/*", "ci/*") == ""
    assert client.post(f"/api/projects/{project['id']}/work/accept").status_code == 409


class MemorySecrets:
    def __init__(self):
        self.values = {}

    def get(self, name):
        return self.values.get(name)

    def set(self, name, value):
        if value:
            self.values[name] = value
        else:
            self.values.pop(name, None)


def test_the_ai_key_goes_to_the_credential_store_and_is_never_returned(client, workspace):
    workspace.secrets = MemorySecrets()

    assert client.get("/api/secrets").json() == {"anthropic": False}
    assert client.put("/api/secrets/anthropic", json={"value": " sk-ant-123 "}).json() == {"anthropic": True}
    assert workspace.secrets.values == {"anthropic": "sk-ant-123"}
    assert "sk-ant" not in client.get("/api/secrets").text
    assert client.put("/api/secrets/anthropic", json={"value": ""}).json() == {"anthropic": False}
    assert client.put("/api/secrets/github", json={"value": "x"}).status_code == 404


def test_the_test_browser_endpoints_answer_for_a_project_without_runs(client, project):
    listing = client.get(f"/api/projects/{project['id']}/tests").json()

    assert listing == {"run": None, "tests": []}
    assert client.get(f"/api/projects/{project['id']}/tests/detail?scenario=SCN-1").status_code == 404


# --- app-wide: version, updates, Java/Maven/Git ------------------------------------------------------

def test_about_reports_the_version_and_no_update_check_without_a_repo(client, monkeypatch):
    from atg import __version__, updates
    monkeypatch.setattr(updates, "RELEASES_REPO", None)
    monkeypatch.delenv("SPECSTRIKE_RELEASES_REPO", raising=False)

    about = client.get("/api/about").json()

    assert about["version"] == __version__ and about["update"]["latest"] is None and not about["update"]["newer"]


def test_tools_install_runs_once_in_the_background_and_reports(client, workspace, monkeypatch):
    from atg import toolchain
    release = threading.Event()

    def fake_install(report):
        report("tool_started", tool="git")
        release.wait(5)
        report("tool_finished", tool="git", path="C:/t/git.exe", version="")
        return {"git": toolchain.Tool("git", "C:/t/git.exe", "app")}

    monkeypatch.setattr(toolchain, "install", fake_install)
    first = client.post("/api/toolchain/install").json()
    second = client.post("/api/toolchain/install").json()
    assert second["id"] == first["id"]  # one download at a time
    assert client.get("/api/toolchain").json()["installing"] == first["id"]

    release.set()
    done = wait(client, first["id"])

    assert done["status"] == "done" and done["result"]["git"]["source"] == "app"
    assert [e["kind"] for e in done["events"]] == ["tool_started", "tool_finished", "finished"]
    assert client.get("/api/toolchain").json()["installing"] is None


def test_the_spec_picker_filters_are_valid_for_pywebview():
    from webview.util import parse_file_type

    from atg.server import SPEC_FILE_TYPES

    assert [parse_file_type(f)[0] for f in SPEC_FILE_TYPES] == ["OpenAPI or Swagger", "All files"]


def test_finished_steps_come_from_the_project_itself(client, project):
    from atg.repository import SqliteRepository
    tests = Path(project["path"]) / "tests"
    steps = lambda: client.get(f"/api/projects/{project['id']}").json()["steps"]

    assert steps() == {"plan": False, "generate": False, "accept": False, "run": False, "ci": False,
                       "dashboard": False}  # init plans without AI: nothing is done yet

    repo = SqliteRepository(Path(project["path"]) / "atg.db")
    repo.set_agent_planned("GET /pet/{}", "h")
    repo.close()
    git(tests, "checkout", "-q", "-b", "ci/20261206")
    (tests / "Dockerfile").write_text("FROM maven\n", encoding="utf-8")
    git(tests, "add", "-A")
    git(tests, "commit", "-q", "-m", "Add CI files")
    assert steps()["plan"] and not steps()["ci"]  # CI files still wait on their branch

    client.post(f"/api/projects/{project['id']}/work/accept")
    assert steps()["ci"]


def test_ai_cost_is_kept_per_step_even_when_the_operation_fails(client, project, monkeypatch):
    def generate_then_fail(ws, repo, options, progress):
        progress.event("tag_finished", step="generate", tag="pet", cost_usd=0.40)
        progress.event("tag_finished", step="generate", tag="store", cost_usd=0.25)
        progress.event("tag_finished", step="diagnose", tag="pet", cost_usd=0.05)
        progress.event("tag_finished", step="generate", tag="user", cost_usd=0.0)
        raise RuntimeError("maven is not installed")

    monkeypatch.setitem(server.OPERATIONS, "costly", generate_then_fail)
    op = client.post(f"/api/projects/{project['id']}/operations", json={"kind": "costly"}).json()
    assert wait(client, op["id"])["status"] == "failed"

    usage = client.get(f"/api/projects/{project['id']}").json()["ai_usage"]

    assert usage == {"generate": 0.65, "diagnose": 0.05}


def test_accept_ignores_untracked_files_and_names_real_changes(client, project):
    tests = Path(project["path"]) / "tests"
    git(tests, "checkout", "-q", "-b", "gen/20261206-pet")
    (tests / "PetTest.java").write_text("class PetTest {}\n", encoding="utf-8")
    git(tests, "add", "-A")
    git(tests, "commit", "-q", "-m", "Generate pet tests")
    (tests / ".idea").mkdir()
    (tests / ".idea" / "misc.xml").write_text("<ide/>", encoding="utf-8")
    (tests / "pom.xml").write_text((tests / "pom.xml").read_text(encoding="utf-8") + "<!-- edit -->\n", encoding="utf-8")

    blocked = client.post(f"/api/projects/{project['id']}/work/accept")
    assert blocked.status_code == 409 and "(pom.xml)" in blocked.json()["detail"]

    git(tests, "checkout", "-q", "--", "pom.xml")
    assert client.post(f"/api/projects/{project['id']}/work/accept").status_code == 200
    assert (tests / ".idea" / "misc.xml").exists() and (tests / "PetTest.java").exists()
