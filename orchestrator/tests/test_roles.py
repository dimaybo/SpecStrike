import json
from pathlib import Path

import pytest

from atg.init import init
from atg.roles import RolesError, apply_permissions, credential_answers, expand, load_roles, permission_cells
from test_init import FakePrompter, FakeProber, properties, git_identity, repo, template  # noqa: F401

PETSTORE = Path(__file__).parent / "fixtures" / "petstore-v2.json"


def roles_file(tmp_path, document, name="roles.json"):
    path = tmp_path / name
    path.write_text(json.dumps(document) if name.endswith(".json") else document, encoding="utf-8")
    return path


API_KEY_ROLES = {
    "default": "viewer",
    "roles": {"admin": {"apikey": "${QA_ADMIN_KEY}"}, "viewer": {"apikey": "viewer-key"}},
    "permissions": {"viewer": ["forbid DELETE /pet/{petId}", "forbid POST *", "allow *"]},
}


# --- the file --------------------------------------------------------------------------

def test_yaml_works_too_and_rules_normalise_path_parameters(tmp_path):
    path = roles_file(tmp_path, "roles:\n  admin: {username: a, password: b}\n"
                                "permissions:\n  admin: ['allow get /pet/{petId}/uploadImage']\n", "roles.yaml")

    loaded = load_roles(path)

    assert loaded.default == "admin"
    assert str(loaded.rules["admin"][0]) == "allow GET /pet/{}/uploadImage"


@pytest.mark.parametrize("document, message", [
    ({"roles": {}}, "`roles` must map"),
    ({"roles": {"admin": {"pin": "1"}}}, "unknown credential pin"),
    ({"roles": {"admin": {"token": "t"}}, "default": "root"}, "default role 'root'"),
    ({"roles": {"admin": {"token": "t"}}, "permissions": {"root": ["allow *"]}}, "permissions.root: not one of"),
    ({"roles": {"admin": {"token": "t"}}, "permissions": {"admin": ["deny *"]}}, "must read `allow"),
    ({"roles": {"admin": {"token": "t"}}, "users": {}}, "unknown keys users"),
    ({"roles": {"1st": {"token": "t"}}}, "role name '1st'"),
])
def test_an_invalid_file_is_refused_with_where_the_problem_is(tmp_path, document, message):
    with pytest.raises(RolesError, match=message):
        load_roles(roles_file(tmp_path, document))


def test_rules_decide_cells_in_order_and_leave_unmatched_endpoints_open(tmp_path):
    loaded = load_roles(roles_file(tmp_path, {"roles": {"viewer": {"token": "t"}},
                                              "permissions": {"viewer": ["forbid DELETE *", "allow GET *"]}}))

    cells = permission_cells(loaded, ["GET /pet/{}", "DELETE /pet/{}", "POST /pet"])

    assert cells == [("viewer", "GET /pet/{}", True, "roles file: allow GET *"),
                     ("viewer", "DELETE /pet/{}", False, "roles file: forbid DELETE *")]


def test_answers_must_fit_the_scheme(tmp_path):
    loaded = load_roles(roles_file(tmp_path, API_KEY_ROLES))

    assert credential_answers(loaded, "apiKey") == {
        "auth": True, "roles": "admin,viewer", "default_role": "viewer",
        "key.admin": "${QA_ADMIN_KEY}", "key.viewer": "viewer-key"}
    with pytest.raises(RolesError, match="role admin needs username and password for basic auth"):
        credential_answers(loaded, "basic")


def test_placeholders_expand_from_the_environment():
    assert expand("${A}-${B}", {"A": "x", "B": "y"}) == "x-y"
    with pytest.raises(RolesError, match="QA_MISSING is not set"):
        expand("${QA_MISSING}", {})


# --- init with a roles file ---------------------------------------------------------------

def test_init_takes_accounts_from_the_file_keeps_placeholders_and_confirms_rule_cells(repo, tmp_path, template):
    project = tmp_path / "petstore-tests"
    prompter = FakePrompter(spec=str(PETSTORE), project=str(project), verify=False)

    init(prompter, repo, template, FakeProber(), roles_file=load_roles(roles_file(tmp_path, API_KEY_ROLES)))

    resources = project / "src/test/resources"
    assert properties(resources / "credentials-qa.properties") == {
        "role.admin.apikey": "${QA_ADMIN_KEY}", "role.viewer.apikey": "viewer-key"}
    assert properties(resources / "qa.properties")["auth.default.role"] == "viewer"
    assert not {"auth", "roles", "key.admin", "key.viewer", "default_role"} & set(prompter.asked)
    cells = {(p.role, p.endpoint_key): (p.allowed, p.confirmed) for p in repo.permissions()}
    assert cells[("viewer", "DELETE /pet/{}")] == (False, True)
    assert cells[("viewer", "POST /pet")] == (False, True)
    assert cells[("viewer", "GET /pet/{}")] == (True, True)
    assert not any(role == "admin" for role, _ in cells)  # no rules for admin: left to the agent and review
    assert repo.setting("roles_file") == str((tmp_path / "roles.json").resolve())


def test_the_credential_check_uses_the_expanded_secret_or_skips_without_it(repo, tmp_path, template, monkeypatch):
    monkeypatch.setenv("QA_ADMIN_KEY", "real-admin-key")
    document = {**API_KEY_ROLES, "default": "admin"}
    prober = FakeProber(200, 401)

    init(FakePrompter(spec=str(PETSTORE), project=str(tmp_path / "p"), verify=True), repo, template, prober,
         roles_file=load_roles(roles_file(tmp_path, document)))

    assert prober.calls[0][1] == {"api_key": "real-admin-key"}


def test_a_file_that_lacks_what_the_scheme_needs_stops_init(repo, tmp_path, template):
    document = {"roles": {"admin": {"token": "t"}}}

    with pytest.raises(RolesError, match="needs apikey"):
        init(FakePrompter(spec=str(PETSTORE), project=str(tmp_path / "p"), verify=False), repo, template,
             FakeProber(), roles_file=load_roles(roles_file(tmp_path, document)))


def test_rules_never_overwrite_a_cell_a_person_confirmed_and_count_only_changes(repo, tmp_path, template):
    loaded = load_roles(roles_file(tmp_path, API_KEY_ROLES))
    init(FakePrompter(spec=str(PETSTORE), project=str(tmp_path / "p"), verify=False), repo, template,
         FakeProber(), roles_file=loaded)
    repo.confirm_cells([("viewer", "POST /pet", True, "set in review")])

    assert apply_permissions(repo, loaded) == 0
    cell = next(p for p in repo.permissions() if (p.role, p.endpoint_key) == ("viewer", "POST /pet"))
    assert (cell.allowed, cell.reason) == (True, "set in review")
