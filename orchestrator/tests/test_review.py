import re
from pathlib import Path

import pytest
import yaml

from atg.plan import plan
from atg.report import build_report
from atg.repository import SqliteRepository
from atg.review import ReviewError, apply_review, review, write_review
from atg.sync import sync

FIXTURES = Path(__file__).parent / "fixtures"
PETSTORE = FIXTURES / "petstore-v2.json"
ROLES = ["admin", "viewer"]


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    sync(PETSTORE, repository)
    plan(repository)
    repository.propose_permissions(["DELETE /pet/{}"], [
        ("admin", "DELETE /pet/{}", True, "scope write:pets"),
        ("viewer", "DELETE /pet/{}", False, "read-only role")])
    yield repository
    repository.close()


@pytest.fixture
def path(tmp_path):
    return tmp_path / "review.yaml"


def scenario(repo, endpoint_key, type_, target=""):
    return next(s for s in repo.scenarios(endpoint_key) if s.type == type_ and s.target == target)


def edit(path, change):
    """Load the written file, let `change` edit the data, write it back."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(document)
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")


class EditingPrompter:
    """Plays the person: each Enter applies the next edit to the file."""

    def __init__(self, path, *edits):
        self.path, self.edits, self.said = path, list(edits), []

    def ask(self, key, question, default=None):
        if self.edits:
            self.edits.pop(0)(self.path)
        return ""

    def say(self, text):
        self.said.append(text)


# --- the written file --------------------------------------------------------------

def test_file_lists_planned_scenarios_dependencies_and_every_role_cell(repo, path):
    write_review(repo, path, ROLES)

    text = path.read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    not_found = scenario(repo, "GET /pet/{}", "status-code")
    assert document["scenarios"]["GET /pet/{}"][not_found.id] == "404 | Non-existing resource id"
    assert document["dependencies"]["DELETE /pet/{}"] == {"petId": "POST /pet"}
    assert document["permissions"]["DELETE /pet/{}"] == {"admin": "allowed", "viewer": "forbidden"}
    assert document["permissions"]["GET /pet/{}"] == {"admin": "allowed", "viewer": "allowed"}
    assert '"viewer": forbidden  # proposed: read-only role' in text
    assert '"admin": allowed  # no proposal' in text
    assert '"200 | Valid request"  # happy, derived, status assumed: not documented' in text


def test_without_roles_there_is_no_matrix(repo, path):
    write_review(repo, path, [])

    assert yaml.safe_load(path.read_text(encoding="utf-8"))["permissions"] is None


# --- applying it ---------------------------------------------------------------------

def test_unchanged_file_confirms_the_matrix_and_changes_nothing_else(repo, path):
    before = {s.id: s for s in repo.scenarios()}
    write_review(repo, path, ROLES)

    report = apply_review(repo, path, ROLES)

    assert report.edited == report.excluded == report.restored == [] and report.dependencies_changed == 0
    assert {s.id: s for s in repo.scenarios()} == before
    cells = {(p.role, p.endpoint_key): (p.allowed, p.confirmed, p.reason) for p in repo.permissions()}
    assert cells[("viewer", "DELETE /pet/{}")] == (False, True, "read-only role")
    assert cells[("admin", "GET /pet/{}")] == (True, True, "set in review")


def test_deleted_scenario_is_excluded_from_generation_coverage_and_replanning(repo, path):
    target = scenario(repo, "GET /pet/{}", "auth")
    write_review(repo, path, [])
    edit(path, lambda d: d["scenarios"]["GET /pet/{}"].pop(target.id))
    planned_before = build_report(repo, None).total.scenarios

    report = apply_review(repo, path, [])
    plan(repo)

    assert report.excluded == [target.id]
    assert scenario(repo, "GET /pet/{}", "auth").status == "excluded"
    assert build_report(repo, None).total.scenarios == planned_before - 1


def test_excluded_scenario_comes_back_when_its_line_moves_back(repo, path):
    target = scenario(repo, "GET /pet/{}", "auth")
    write_review(repo, path, ROLES)
    edit(path, lambda d: d["scenarios"]["GET /pet/{}"].pop(target.id))
    apply_review(repo, path, ROLES)
    write_review(repo, path, ROLES)

    def move_back(document):
        line = document["excluded"]["GET /pet/{}"].pop(target.id)
        document["scenarios"]["GET /pet/{}"][target.id] = line
    edit(path, move_back)
    report = apply_review(repo, path, ROLES)

    assert report.restored == [target.id]
    assert scenario(repo, "GET /pet/{}", "auth").status == "planned"


def test_edited_status_and_intent_survive_replanning(repo, path):
    target = scenario(repo, "POST /pet", "happy")
    assert target.assumed
    write_review(repo, path, ROLES)
    edit(path, lambda d: d["scenarios"]["POST /pet"].update({target.id: "201 | A complete pet is created"}))

    report = apply_review(repo, path, ROLES)
    plan(repo)

    edited = scenario(repo, "POST /pet", "happy")
    assert report.edited == [target.id]
    assert (edited.expected_status, edited.assumed, edited.intent, edited.reviewed) == (
        201, False, "A complete pet is created -> 201", True)


def test_dependency_changes_win_and_a_deleted_line_means_no_producer(repo, path):
    write_review(repo, path, ROLES)

    def change(document):
        document["dependencies"]["DELETE /pet/{}"] = None
        document["dependencies"]["PUT /pet"] = {"id": "POST /pet"}
    edit(path, change)
    report = apply_review(repo, path, ROLES)
    plan(repo)

    chosen = {(d.endpoint_key, d.field): (d.producer_key, d.origin) for d in repo.dependencies()}
    assert ("DELETE /pet/{}", "petId") not in chosen
    assert chosen[("PUT /pet", "id")] == ("POST /pet", "review")
    assert report.dependencies_changed == 2


@pytest.mark.parametrize("change, message", [
    (lambda d: d["scenarios"]["POST /pet"].update({"SCN-999": "200 | x"}), "SCN-999: not a planned scenario"),
    (lambda d: d["scenarios"]["POST /pet"].update({k: "two hundred" for k in d["scenarios"]["POST /pet"]}),
     'expected "<status> | <intent>"'),
    (lambda d: d["permissions"]["DELETE /pet/{}"].update({"root": "allowed"}), "unknown role"),
    (lambda d: d["permissions"]["DELETE /pet/{}"].update({"viewer": "maybe"}), "expected allowed or forbidden"),
    (lambda d: d["dependencies"]["DELETE /pet/{}"].update({"petId": "POST /pets"}), "unknown producer"),
])
def test_a_file_with_an_error_changes_nothing(repo, path, change, message):
    write_review(repo, path, ROLES)
    edit(path, lambda d: d["scenarios"]["GET /pet/{}"].clear())
    edit(path, change)
    before = (repo.scenarios(), repo.permissions(), repo.dependencies())

    with pytest.raises(ReviewError, match=re.escape(message)):
        apply_review(repo, path, ROLES)

    assert (repo.scenarios(), repo.permissions(), repo.dependencies()) == before


# --- the whole flow --------------------------------------------------------------------

def test_review_asks_again_after_an_error_and_turns_confirmed_cells_into_role_scenarios(repo, path):
    prompter = EditingPrompter(
        path,
        lambda p: edit(p, lambda d: d["permissions"]["DELETE /pet/{}"].update({"viewer": "nope"})),
        lambda p: edit(p, lambda d: d["permissions"]["DELETE /pet/{}"].update({"viewer": "forbidden"})),
    )

    report = review(repo, prompter, path, ROLES, default_role="admin")

    assert len(prompter.said) == 1 and "expected allowed or forbidden" in prompter.said[0]
    forbidden = scenario(repo, "DELETE /pet/{}", "auth", "role.viewer")
    assert (forbidden.expected_status, forbidden.assumed, forbidden.origin) == (403, True, "review")
    assert forbidden.intent == ("Request as role `viewer`, which may not call it -> 403 "
                                "(status assumed: not documented)")
    allowed = scenario(repo, "GET /pet/{}", "auth", "role.viewer")
    assert (allowed.expected_status, allowed.assumed) == (200, False)
    assert not [s for s in repo.scenarios() if s.target == "role.admin"]  # the default role's happy path covers it
    assert forbidden.id in report.plan.added


def test_a_cell_changed_in_a_later_review_replaces_its_scenario(repo, path):
    review(repo, EditingPrompter(path), path, ROLES, default_role="admin")
    first = scenario(repo, "DELETE /pet/{}", "auth", "role.viewer")

    review(repo, EditingPrompter(path, lambda p: edit(
        p, lambda d: d["permissions"]["DELETE /pet/{}"].update({"viewer": "allowed"}))), path, ROLES, "admin")

    again = scenario(repo, "DELETE /pet/{}", "auth", "role.viewer")
    assert again.id == first.id and again.expected_status == 200
