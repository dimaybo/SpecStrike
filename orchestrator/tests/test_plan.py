from pathlib import Path

import pytest

from atg.plan import derive_scenarios
from atg.spec import load_spec

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def petstore():
    return {e.key: e for e in load_spec(FIXTURES / "petstore-v2.json").endpoints}


@pytest.fixture(scope="module")
def shop():
    return {e.key: e for e in load_spec(FIXTURES / "shop-oas3.yaml").endpoints}


def summary(drafts):
    """(type, target, expected status, assumed) per scenario."""
    return {(d.type, d.target, d.expected_status, d.assumed) for d in drafts}


def test_create_with_body_and_security(petstore):
    # POST /pet documents only 405 "Invalid input" and petstore_auth security.
    assert summary(derive_scenarios(petstore["POST /pet"])) == {
        ("happy", "", 200, True),
        ("required-field", "", 405, False),
        ("constraint", "body.status", 405, False),
        ("type", "body", 405, False),
    }


def test_read_by_id_with_documented_400_and_404(petstore):
    assert summary(derive_scenarios(petstore["GET /pet/{}"])) == {
        ("happy", "", 200, False),
        ("type", "path.petId", 400, False),
        ("status-code", "", 404, False),
        ("auth", "", 401, True),
    }


def test_enum_inside_array_query_parameter_is_a_constraint(petstore):
    assert summary(derive_scenarios(petstore["GET /pet/findByStatus"])) == {
        ("happy", "", 200, False),
        ("constraint", "query.status", 400, False),
    }


def test_oas3_create_uses_documented_201_and_400(shop):
    assert summary(derive_scenarios(shop["POST /orders"])) == {
        ("happy", "", 201, False),
        ("required-field", "", 400, False),
        ("constraint", "body.quantity", 400, False),
        ("type", "body", 400, False),
    }


def test_undocumented_input_error_status_is_assumed_400(shop):
    # GET /orders/{orderId} documents only 200 and 404.
    assert summary(derive_scenarios(shop["GET /orders/{}"])) == {
        ("happy", "", 200, False),
        ("type", "path.orderId", 400, True),
        ("status-code", "", 404, False),
    }


def test_update_with_id_in_body_plans_404_when_documented(petstore):
    # PUT /pet documents 400, 404 and 405; the pet id travels in the body.
    assert summary(derive_scenarios(petstore["PUT /pet"])) == {
        ("happy", "", 200, True),
        ("required-field", "", 400, False),
        ("constraint", "body.status", 400, False),
        ("type", "body", 400, False),
        ("status-code", "", 404, False),
    }


def test_bearer_secured_endpoint_plans_anonymous_401(shop):
    assert ("auth", "", 401, True) in summary(derive_scenarios(shop["GET /categories"]))


def test_every_draft_has_a_readable_intent(petstore):
    for draft in derive_scenarios(petstore["POST /pet"]):
        assert draft.intent and str(draft.expected_status) in draft.intent


# --- plan(repo) -------------------------------------------------------------

import yaml

from atg.plan import plan
from atg.repository import SqliteRepository
from atg.sync import sync

PETSTORE = FIXTURES / "petstore-v2.json"


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    yield repository
    repository.close()


def petstore_variant(tmp_path, change):
    document = yaml.safe_load(PETSTORE.read_text(encoding="utf-8"))
    change(document)
    path = tmp_path / "petstore-variant.json"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def by_identity(repo):
    return {(s.endpoint_key, s.type, s.target): s for s in repo.scenarios()}


def test_first_plan_gives_every_scenario_a_unique_sequential_id(repo):
    sync(PETSTORE, repo)

    report = plan(repo)

    scenarios = repo.scenarios()
    assert len(scenarios) == len(report.added) > 20
    assert sorted(int(s.id.removeprefix("SCN-")) for s in scenarios) == list(range(1, len(scenarios) + 1))
    assert {s.status for s in scenarios} == {"planned"}
    assert {s.endpoint_key for s in scenarios} == {e.key for e in repo.endpoints()}


def test_replanning_an_unchanged_spec_changes_nothing(repo):
    sync(PETSTORE, repo)
    plan(repo)
    before = by_identity(repo)

    report = plan(repo)

    assert report.added == report.retired == []
    assert by_identity(repo) == before


def test_stale_endpoint_keeps_scenario_ids_and_retires_what_no_longer_applies(repo, tmp_path):
    sync(PETSTORE, repo)
    plan(repo)
    before = by_identity(repo)
    repo.mark_generated("POST /pet")

    def drop_status_enum(document):
        del document["definitions"]["Pet"]["properties"]["status"]["enum"]

    sync(petstore_variant(tmp_path, drop_status_enum), repo)
    report = plan(repo)
    after = by_identity(repo)

    happy = ("POST /pet", "happy", "")
    enum = ("POST /pet", "constraint", "body.status")
    assert after[happy].id == before[happy].id
    assert after[happy].status == "planned"
    assert after[enum].status == "retired"
    assert before[enum].id in report.retired
    assert report.added == []


def test_generated_and_removed_endpoints_are_not_replanned(repo, tmp_path):
    sync(PETSTORE, repo)
    plan(repo)
    repo.mark_generated("DELETE /store/order/{}")

    def drop_delete_and_change_pet(document):
        del document["paths"]["/pet/{petId}"]["delete"]
        del document["definitions"]["Pet"]["properties"]["status"]["enum"]

    sync(petstore_variant(tmp_path, drop_delete_and_change_pet), repo)
    report = plan(repo)

    assert "DELETE /store/order/{}" not in report.planned_endpoints
    assert "DELETE /pet/{}" not in report.planned_endpoints
    assert "POST /pet" in report.planned_endpoints
    assert all(s.status == "planned" for s in repo.scenarios() if s.endpoint_key in ("DELETE /store/order/{}", "DELETE /pet/{}"))
