import json
import subprocess
from pathlib import Path

import pytest

from atg.init import AuthScheme, LoginResult, ProbeResult, default_base_url, detect_auth, init
from atg.repository import SqliteRepository
from atg.spec import read_document

FIXTURES = Path(__file__).parent / "fixtures"
PETSTORE = FIXTURES / "petstore-v2.json"
SHOP = FIXTURES / "shop-oas3.yaml"
CRM = FIXTURES / "crm-oas3.yaml"


# --- seam 1: what the spec says -------------------------------------------------

def test_detects_declared_schemes_and_which_are_supported():
    schemes = detect_auth(read_document(PETSTORE))

    assert schemes == [
        AuthScheme("api_key", "apiKey", supported=True, param_name="api_key", location="header"),
        AuthScheme("petstore_auth", "oauth2", supported=False),
    ]


def test_bearer_is_supported_and_no_security_means_no_schemes():
    assert detect_auth(read_document(SHOP)) == [AuthScheme("bearerAuth", "bearer", supported=True)]
    assert detect_auth(read_document(CRM)) == []


def test_api_key_in_a_cookie_is_not_supported():
    document = {"openapi": "3.0.3", "components": {"securitySchemes": {
        "session": {"type": "apiKey", "name": "SID", "in": "cookie"},
        "basicAuth": {"type": "http", "scheme": "basic"}}}}

    assert detect_auth(document) == [
        AuthScheme("basicAuth", "basic", supported=True),
        AuthScheme("session", "apiKey", supported=False, param_name="SID", location="cookie"),
    ]


def test_swagger2_base_url_prefers_https_and_appends_base_path():
    assert default_base_url(read_document(PETSTORE), str(PETSTORE)) == "https://petstore.swagger.io/v2"


def test_swagger2_without_host_uses_the_spec_urls_host():
    document = {"swagger": "2.0", "basePath": "/api"}

    assert default_base_url(document, "http://localhost:8080/v2/swagger.json") == "http://localhost:8080/api"
    assert default_base_url(document, "spec.json") is None


def test_oas3_server_variables_get_defaults_and_relative_urls_resolve_against_the_spec_url():
    absolute = {"openapi": "3.0.3", "servers": [
        {"url": "https://{region}.api.example.com/v1", "variables": {"region": {"default": "eu"}}}]}
    relative = {"openapi": "3.0.3", "servers": [{"url": "/api/v3"}]}

    assert default_base_url(absolute, "spec.yaml") == "https://eu.api.example.com/v1"
    assert default_base_url(relative, "https://shop.example.com/openapi.json") == "https://shop.example.com/api/v3"
    assert default_base_url(relative, "spec.yaml") is None
    assert default_base_url(read_document(SHOP), str(SHOP)) is None


# --- seam 2: the wizard ---------------------------------------------------------

class FakePrompter:
    """Answers by question key; a missing answer takes the question's default."""

    def __init__(self, **answers):
        self.answers, self.asked, self.said = answers, [], []

    def ask(self, key, question, default=None):
        self.asked.append(key)
        return str(self.answers.get(key, default if default is not None else ""))

    def secret(self, key, question):
        self.asked.append(key)
        return str(self.answers[key])

    def confirm(self, key, question, default=True):
        self.asked.append(key)
        return self.answers.get(key, default)

    def say(self, text):
        self.said.append(text)


class FakeProber:
    """Answers probes with the queued statuses, and logins with `login_body`."""

    def __init__(self, *statuses, login_body='{"accessToken": "t1"}'):
        self.calls, self.statuses, self.logins, self.login_body = [], list(statuses) or [200, 401], [], login_body

    def probe(self, url, headers, query):
        self.calls.append((url, headers, query))
        return ProbeResult(status=self.statuses[len(self.calls) - 1])

    def login(self, url, method, body, fields):
        self.logins.append((url, method, body, fields))
        return LoginResult(status=200, body=self.login_body)


@pytest.fixture(autouse=True)
def git_identity(monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.com")


@pytest.fixture
def template(tmp_path):
    root = tmp_path / "template"
    (root / "src/test/resources").mkdir(parents=True)
    (root / "src/test/resources/qa.properties").write_text("base.url=https://example.invalid\n", encoding="utf-8")
    (root / "pom.xml").write_text("<project/>", encoding="utf-8")
    return root


@pytest.fixture
def repo(tmp_path):
    repository = SqliteRepository(tmp_path / "atg.db")
    yield repository
    repository.close()


def properties(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def git_log(project):
    return subprocess.run(["git", "log", "--format=%s"], cwd=project, capture_output=True, text=True).stdout.split("\n")


def test_api_key_wizard_writes_config_and_credentials_per_role(repo, tmp_path, template):
    project = tmp_path / "petstore-tests"
    prompter = FakePrompter(spec=str(PETSTORE), project=str(project), roles="admin, viewer",
                            **{"key.admin": "admin-key", "key.viewer": "viewer-key"}, default_role="viewer",
                            verify=False)

    init(prompter, repo, template, FakeProber())

    resources = project / "src/test/resources"
    assert properties(resources / "qa.properties") == {
        "base.url": "https://petstore.swagger.io/v2", "auth.type": "apiKey", "auth.default.role": "viewer",
        "auth.apikey.name": "api_key", "auth.apikey.in": "header"}
    assert properties(resources / "credentials-qa.properties") == {
        "role.admin.apikey": "admin-key", "role.viewer.apikey": "viewer-key"}
    assert git_log(project)[:2] == ["Configure qa environment", "Create project from atg template"]


def test_wizard_remembers_the_project_and_syncs_and_plans(repo, tmp_path, template):
    project = tmp_path / "petstore-tests"

    init(FakePrompter(spec=str(PETSTORE), project=str(project), auth=False, verify=False),
         repo, template, FakeProber())

    assert repo.setting("project") == str(project.resolve())
    assert repo.setting("env") == "qa"
    assert repo.setting("spec") == str(PETSTORE)
    assert len(repo.endpoints()) == 20 and repo.scenarios()
    assert properties(project / "src/test/resources/qa.properties") == {
        "base.url": "https://petstore.swagger.io/v2", "auth.type": "none"}


def test_basic_auth_asks_username_and_password_per_role(repo, tmp_path, template):
    spec = tmp_path / "basic.json"
    spec.write_text(json.dumps({
        "openapi": "3.0.3", "info": {"title": "Basic API", "version": "1"},
        "servers": [{"url": "https://basic.example.com"}],
        "components": {"securitySchemes": {"basicAuth": {"type": "http", "scheme": "basic"}}},
        "security": [{"basicAuth": []}],
        "paths": {"/me": {"get": {"responses": {"200": {"description": "ok"}}}}}}), encoding="utf-8")
    project = tmp_path / "basic-tests"
    prompter = FakePrompter(spec=str(spec), project=str(project), **{"username.user": "alice",
                                                                    "password.user": "s3cret"}, verify=False)

    init(prompter, repo, template, FakeProber())

    resources = project / "src/test/resources"
    assert properties(resources / "qa.properties")["auth.type"] == "basic"
    assert properties(resources / "credentials-qa.properties") == {
        "role.user.username": "alice", "role.user.password": "s3cret"}
    assert "default_role" not in prompter.asked  # one role is the default


def test_only_unsupported_schemes_configure_no_auth_and_say_why(repo, tmp_path, template):
    spec = tmp_path / "oauth.json"
    spec.write_text(json.dumps({
        "openapi": "3.0.3", "info": {"title": "OAuth API", "version": "1"},
        "components": {"securitySchemes": {"oauth": {"type": "oauth2", "flows": {}}}},
        "paths": {"/me": {"get": {"security": [{"oauth": []}], "responses": {"200": {"description": "ok"}}}}}}),
        encoding="utf-8")
    project = tmp_path / "oauth-tests"
    prompter = FakePrompter(spec=str(spec), project=str(project), base_url="https://oauth.example.com")

    init(prompter, repo, template, FakeProber())

    assert properties(project / "src/test/resources/qa.properties")["auth.type"] == "none"
    assert any("oauth2" in line and "not supported yet" in line for line in prompter.said)
    assert "roles" not in prompter.asked


def test_credential_check_probes_a_secured_get_with_and_without_the_key(repo, tmp_path, template):
    prober = FakeProber(200, 200)
    prompter = FakePrompter(spec=str(PETSTORE), project=str(tmp_path / "p"), **{"key.user": "special-key"})

    init(prompter, repo, template, prober)

    assert prober.calls == [
        ("https://petstore.swagger.io/v2/store/inventory", {"api_key": "special-key"}, {}),
        ("https://petstore.swagger.io/v2/store/inventory", {}, {}),
    ]
    assert any("GET /store/inventory" in line and "200 with" in line and "not enforced" in line
               for line in prompter.said)


def test_new_environment_on_an_existing_project_asks_only_environment_questions(repo, tmp_path, template):
    project = tmp_path / "petstore-tests"
    init(FakePrompter(spec=str(PETSTORE), project=str(project), auth=False, verify=False),
         repo, template, FakeProber())
    prompter = FakePrompter(base_url="https://staging.example.com/v2", **{"key.user": "staging-key"}, verify=False)

    init(prompter, repo, template, FakeProber(), env="staging")

    assert "spec" not in prompter.asked and "project" not in prompter.asked
    resources = project / "src/test/resources"
    assert properties(resources / "staging.properties")["base.url"] == "https://staging.example.com/v2"
    assert properties(resources / "credentials-staging.properties") == {"role.user.apikey": "staging-key"}
    assert properties(resources / "qa.properties")["auth.type"] == "none"
    assert repo.setting("env") == "qa"
    assert git_log(project)[0] == "Configure staging environment"


# --- bearer tokens ---------------------------------------------------------------

BEARER_SPEC = {
    "openapi": "3.0.3", "info": {"title": "Bearer API", "version": "1"},
    "servers": [{"url": "https://bearer.example.com"}],
    "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
    "paths": {
        "/auth/login": {"post": {
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object", "properties": {"username": {"type": "string"}, "password": {"type": "string"}}}}}},
            "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": {
                "type": "object", "properties": {"accessToken": {"type": "string"}}}}}}}}},
        "/me": {"get": {"security": [{"bearerAuth": []}], "responses": {"200": {"description": "ok"}}}},
    },
}


@pytest.fixture
def bearer_spec(tmp_path):
    spec = tmp_path / "bearer.json"
    spec.write_text(json.dumps(BEARER_SPEC), encoding="utf-8")
    return spec


def bearer_answers(spec, tmp_path, **extra):
    return FakePrompter(spec=str(spec), project=str(tmp_path / "bearer-tests"),
                        **{"username.user": "alice", "password.user": "s3cret"}, **extra)


def test_token_reused_on_a_second_call_configures_a_reusable_login(repo, tmp_path, template, bearer_spec):
    prober = FakeProber(200, 200, 401)
    prompter = bearer_answers(bearer_spec, tmp_path)

    init(prompter, repo, template, prober)

    assert prober.logins == [("https://bearer.example.com/auth/login", "POST", "json",
                              {"username": "alice", "password": "s3cret"})]
    me = "https://bearer.example.com/me"
    assert prober.calls == [(me, {"Authorization": "Bearer t1"}, {}), (me, {"Authorization": "Bearer t1"}, {}),
                            (me, {}, {})]
    resources = tmp_path / "bearer-tests/src/test/resources"
    assert properties(resources / "qa.properties") == {
        "base.url": "https://bearer.example.com", "auth.type": "bearer", "auth.default.role": "user",
        "auth.token.mode": "reusable", "auth.token.method": "POST", "auth.token.path": "/auth/login",
        "auth.token.body": "json", "auth.token.username.field": "username",
        "auth.token.password.field": "password", "auth.token.field": "accessToken"}
    assert properties(resources / "credentials-qa.properties") == {
        "role.user.username": "alice", "role.user.password": "s3cret"}
    assert any("reusable" in line and "auth is enforced" in line for line in prompter.said)


def test_token_rejected_on_its_second_use_configures_a_login_per_call(repo, tmp_path, template, bearer_spec):
    init(bearer_answers(bearer_spec, tmp_path), repo, template, FakeProber(200, 401, 401))

    qa = properties(tmp_path / "bearer-tests/src/test/resources/qa.properties")
    assert qa["auth.token.mode"] == "per-call"


def test_without_the_check_the_login_is_assumed_reusable(repo, tmp_path, template, bearer_spec):
    prober = FakeProber()

    init(bearer_answers(bearer_spec, tmp_path, verify=False), repo, template, prober)

    assert prober.logins == [] and prober.calls == []
    qa = properties(tmp_path / "bearer-tests/src/test/resources/qa.properties")
    assert qa["auth.token.mode"] == "reusable"


def test_rejecting_the_detected_login_falls_back_to_fixed_tokens_per_role(repo, tmp_path, template, bearer_spec):
    prompter = FakePrompter(spec=str(bearer_spec), project=str(tmp_path / "bearer-tests"), login_endpoint=False,
                            **{"token.user": "long-lived-token"})
    prober = FakeProber(200, 401)

    init(prompter, repo, template, prober)

    resources = tmp_path / "bearer-tests/src/test/resources"
    qa = properties(resources / "qa.properties")
    assert qa["auth.token.mode"] == "static" and "auth.token.path" not in qa
    assert properties(resources / "credentials-qa.properties") == {"role.user.token": "long-lived-token"}
    assert prober.logins == []
    assert prober.calls[0][1] == {"Authorization": "Bearer long-lived-token"}
    assert "username.user" not in prompter.asked
