import json
import shlex
from pathlib import Path

import pytest

import atg.browser as browser
from atg.browser import (HIDDEN, Secrets, bug_report, curl, mask_exchange, method_source, project_secrets)
from atg.plan import plan
from atg.repository import SqliteRepository
from atg.results import TestRun, parse_exchanges
from atg.sync import sync

PETSTORE = Path(__file__).parent / "fixtures" / "petstore-v2.json"
RESOURCES = "src/test/resources"


def exchange(**changes):
    base = {"test": "api.tests.pet.PetTest#createPet", "invocation": 0, "phase": "test", "seq": 1,
            "method": "POST", "url": "https://qa.example/v2/pet?api_key=k-admin-123&dry=1",
            "request_headers": [["Accept", "application/json"], ["Content-Type", "application/json"],
                                ["api_key", "k-admin-123"], ["Authorization", "Bearer eyJabc"], ["Content-Length", "20"]],
            "request_body": '{"name": "Rex", "password": "hunter22"}',
            "status": 500, "response_headers": [["Set-Cookie", "sid=1"]],
            "response_body": '{"message": "boom", "token": "t-999", "echo": "k-admin-123"}', "error": None,
            "elapsed_ms": 12}
    return {**base, **changes}


# --- secrets ---------------------------------------------------------------------------------

@pytest.fixture
def project(tmp_path):
    resources = tmp_path / "tests" / RESOURCES
    resources.mkdir(parents=True)
    (resources / "qa.properties").write_text(
        "base.url=https://qa.example/v2\nauth.type=apiKey\nauth.apikey.name=api_key\n", encoding="utf-8")
    (resources / "credentials-qa.properties").write_text(
        "# comment\nrole.admin.apikey=k-admin-123\nrole.viewer.apikey=${VIEWER_KEY}\nrole.ghost.apikey=${UNSET}\n",
        encoding="utf-8")
    return tmp_path / "tests"


def test_secrets_are_the_credentials_with_placeholders_expanded(project):
    secrets = project_secrets(project, "qa", {"VIEWER_KEY": "k-viewer-456"})

    assert secrets.values == {"k-admin-123": "role.admin.apikey", "k-viewer-456": "role.viewer.apikey"}
    assert secrets.is_secret_name("API_KEY") and secrets.is_secret_name("X-Auth-Token")
    assert not secrets.is_secret_name("name")


def test_masking_hides_secret_headers_params_fields_and_known_values(project):
    masked = mask_exchange(exchange(), project_secrets(project, "qa", {}))

    assert "k-admin-123" not in json.dumps(masked) and "eyJabc" not in json.dumps(masked)
    assert "hunter22" not in masked["request_body"] and "t-999" not in masked["response_body"]
    assert ["api_key", HIDDEN] in masked["request_headers"] and ["Accept", "application/json"] in masked["request_headers"]
    assert "api_key=%3Chidden%3E" in masked["url"] or f"api_key={HIDDEN}" in masked["url"]
    assert "dry=1" in masked["url"]
    assert json.loads(masked["response_body"])["echo"] == "<role.admin.apikey>"
    assert json.loads(masked["request_body"])["name"] == "Rex"


# --- cURL and the bug report -------------------------------------------------------------------

def test_curl_repeats_the_request_and_skips_transport_headers():
    command = curl(exchange())

    tokens = shlex.split(command.replace("\\\n", " "))
    assert tokens[:4] == ["curl", "-X", "POST", "https://qa.example/v2/pet?api_key=k-admin-123&dry=1"]
    assert "Content-Length: 20" not in tokens and "api_key: k-admin-123" in tokens
    assert tokens[tokens.index("--data-raw") + 1] == '{"name": "Rex", "password": "hunter22"}'


def test_curl_handles_quotes_forms_and_files():
    quoted = curl(exchange(request_body="{\"note\": \"it's\"}"))
    assert shlex.split(quoted.replace("\\\n", " "))[-1] == "{\"note\": \"it's\"}"

    form = curl(exchange(request_form=[["user", "a b"]], request_body=None))
    tokens = shlex.split(form.replace("\\\n", " "))
    assert tokens[tokens.index("--data-urlencode") + 1] == "user=a b" and "Content-Type: application/json" not in tokens

    multipart = curl(exchange(request_multipart=[{"name": "file", "file": "C:/x.png"}, {"name": "meta", "value": "@x"}],
                              request_body=None))
    tokens = shlex.split(multipart.replace("\\\n", " "))
    assert "file=@C:/x.png" in tokens and tokens[tokens.index("--form-string") + 1] == "meta=@x"


def test_the_bug_report_names_expected_and_actual_and_has_every_step():
    test = {"endpoint": "POST /pet", "expected_status": 200, "scenario_id": "SCN-3", "key": "k", "type": "happy",
            "intent": "creates a pet", "test": "api.tests.pet.PetTest#createPet",
            "diagnosis": {"class": "api-bug", "why": "500 on a valid pet"}, "message": "Expected: 200, actual: 500"}
    login = exchange(seq=0, method="GET", url="https://qa.example/v2/login", status=200, request_body=None)

    report = bug_report(test, [login, exchange()], "qa", "https://qa.example/v2")

    assert report.startswith("## POST /pet: expected 200, got 500")
    assert "**Diagnosis:** api-bug: 500 on a valid pet" in report and "(https://qa.example/v2)" in report
    assert report.count("```bash") == 2 and '"message": "boom"' in report


# --- the list and the detail ------------------------------------------------------------------------

@pytest.fixture
def repo(tmp_path, project):
    repository = SqliteRepository(tmp_path / "atg.db")
    sync(str(PETSTORE), repository)
    plan(repository)
    repository.set_setting("project", str(project))
    repository.set_setting("env", "qa")
    yield repository
    repository.close()


def test_list_and_detail_join_results_diagnoses_exchanges_and_source(repo, project):
    happy, other = [s for s in repo.scenarios("POST /pet") if s.type == "happy"][0], repo.scenarios("GET /pet/{}")[0]
    repo.mark_scenario_implemented(happy.id, "PetTest#createPet")
    repo.mark_scenario_implemented(other.id, "PetTest#getPet")
    source = project / "src/test/java/api/tests/pet/PetTest.java"
    source.parent.mkdir(parents=True)
    source.write_text("package api.tests.pet;\n\npublic class PetTest {\n    @Test(description = \"creates\")\n"
                      "    public void createPet() {\n        if (true) { send(); }\n    }\n\n    void other() {}\n}\n",
                      encoding="utf-8")
    run_id = repo.start_run(str(project), "abc")
    repo.add_results(run_id, 1, [TestRun("api.tests.pet.PetTest", "createPet", 0, happy.id, "FAIL", [], "AssertionError",
                                         "Expected 200, actual 500, key k-admin-123")])
    repo.add_results(run_id, 2, [TestRun("api.tests.pet.PetTest", "createPet", 0, happy.id, "FAIL", [], "", "")])
    setup = exchange(seq=1, test="api.tests.pet.PetTest#createFixtures", phase="setup", method="GET", status=200)
    repo.add_exchanges(run_id, parse_exchanges(json.dumps(setup) + "\n" + json.dumps(exchange(seq=2)) + "\n{cut"))
    repo.add_diagnosis(run_id, happy.id, "api-bug", "500 on a valid pet with key k-admin-123")

    listing = browser.test_list(repo, environ={})
    assert "k-admin-123" not in json.dumps(listing)

    rows = {r["scenario_id"]: r for r in listing["tests"]}
    assert listing["run"]["id"] == run_id
    assert rows[happy.id]["outcome"] == "api-bug" and rows[happy.id]["attempts"] == ["FAIL", "FAIL"]
    assert rows[other.id]["outcome"] == "not-run" and rows[other.id]["key"] is None

    detail = browser.test_detail(repo, rows[happy.id]["key"], None, environ={})

    assert [e["seq"] for e in detail["exchanges"]] == [2] and [e["seq"] for e in detail["setup"]] == [1]
    assert "k-admin-123" not in json.dumps(detail) and detail["recorded"]
    assert detail["source"] == {"path": str(Path("src/test/java/api/tests/pet/PetTest.java")),
                                "code": '@Test(description = "creates")\npublic void createPet() {\n'
                                        "    if (true) { send(); }\n}"}
    assert "expected 200, got 500" in detail["bug_report"]
    revealed = browser.test_detail(repo, rows[happy.id]["key"], None, reveal=True, environ={})
    assert "k-admin-123" in revealed["exchanges"][0]["curl"]
    assert browser.test_detail(repo, None, other.id)["exchanges"] == []
    assert browser.test_detail(repo, "nope", None) is None


def test_method_source_finds_a_class_by_its_simple_name(project):
    path = project / "src/test/java/api/tests/billing/BillingTest.java"
    path.parent.mkdir(parents=True)
    path.write_text("class BillingTest {\n  void case3() { a(); }\n}\n", encoding="utf-8")

    assert method_source(project, "BillingTest#case3")["code"] == "void case3() { a(); }"
    assert method_source(project, "Missing#x") is None


def test_unknown_secrets_object_scrubs_nothing():
    assert Secrets().scrub("plain") == "plain"


def test_a_content_failure_is_titled_by_the_scenario_and_quotes_the_assertion():
    test = {"endpoint": "GET /pets", "expected_status": 200, "scenario_id": "SCN-9", "key": "k", "type": "happy",
            "intent": "the list contains the created pet", "test": "PetsTest#list", "diagnosis": None,
            "message": "Expecting ArrayList:\n  [1, 2]\nto contain:\n  [7]\n\nREQUEST:\n\nGET /pets"}

    report = bug_report(test, [exchange(method="GET", status=200, response_body="[1,2]")], "qa", None)

    assert report.startswith("## GET /pets: the list contains the created pet (fails)")
    assert "Status 200, but the check failed:" in report and "to contain:" in report
    assert "REQUEST:" not in report


def test_unmasked_bodies_keep_their_exact_bytes(project):
    body = '{"name":"Rex",  "age": 3}'

    masked = mask_exchange(exchange(request_body=body), project_secrets(project, "qa", {}))

    assert masked["request_body"] == body
