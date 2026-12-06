"""`atg init`: the setup wizard. Creates the project, writes one environment's config, syncs and plans."""
from __future__ import annotations

import base64
import getpass
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from atg.generate import create_project, git
from atg.login import LoginEndpoint, find_login_endpoints
from atg.plan import plan
from atg.repository import SqliteRepository
from atg.roles import FileAnswers, RolesError, RolesFile, apply_permissions, credential_answers, expand
from atg.spec import parse_document, read_document
from atg.sync import sync

RESOURCES = Path("src/test/resources")
SUPPORTED_API_KEY_LOCATIONS = ("header", "query")


class InitError(RuntimeError):
    """The wizard cannot continue (for example, the project folder holds something else)."""


@dataclass(frozen=True)
class AuthScheme:
    name: str
    type: str
    """apiKey, basic, bearer, oauth2, openIdConnect, ..."""
    supported: bool
    param_name: str | None = None
    location: str | None = None


@dataclass(frozen=True)
class ProbeResult:
    status: int | None
    error: str = ""


@dataclass(frozen=True)
class LoginResult:
    status: int | None
    body: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    error: str = ""


class Prompter(Protocol):
    def ask(self, key: str, question: str, default: str | None = None) -> str: ...

    def secret(self, key: str, question: str) -> str: ...

    def confirm(self, key: str, question: str, default: bool = True) -> bool: ...

    def say(self, text: str) -> None: ...


class Prober(Protocol):
    def probe(self, url: str, headers: dict[str, str], query: dict[str, str]) -> ProbeResult: ...

    def login(self, url: str, method: str, body: str, fields: dict[str, str]) -> LoginResult:
        """Send credentials as `body` (`json`, `form` or `query`)."""
        ...


@dataclass
class _Auth:
    scheme: AuthScheme | None
    roles: dict[str, dict[str, str]]
    """Role -> credential properties without the `role.<name>.` prefix."""
    default_role: str | None
    login: LoginEndpoint | None = None
    mode: str | None = None
    """Bearer only: `reusable` or `per-call` (from a login endpoint), or `static` (fixed tokens)."""


# --- what the spec says -----------------------------------------------------------

def detect_auth(document: dict[str, Any]) -> list[AuthScheme]:
    declared = document.get("securityDefinitions") or (document.get("components") or {}).get("securitySchemes") or {}
    schemes = []
    for name, scheme in sorted(declared.items()):
        kind = scheme.get("type", "unknown")
        if kind == "http":
            kind = str(scheme.get("scheme", "http")).lower()
        if kind == "apiKey":
            location = scheme.get("in")
            schemes.append(AuthScheme(name, kind, location in SUPPORTED_API_KEY_LOCATIONS,
                                      scheme.get("name"), location))
        else:
            schemes.append(AuthScheme(name, kind, kind in ("basic", "bearer")))
    return schemes


def default_base_url(document: dict[str, Any], source: str) -> str | None:
    source_url = urllib.parse.urlparse(source) if source.startswith(("http://", "https://")) else None
    if "swagger" in document:
        host = document.get("host") or (source_url.netloc if source_url else None)
        if not host:
            return None
        schemes = document.get("schemes") or [source_url.scheme if source_url else "https"]
        scheme = "https" if "https" in schemes else schemes[0]
        return f"{scheme}://{host}{document.get('basePath', '')}".rstrip("/")
    servers = document.get("servers") or []
    if not servers:
        return None
    server = servers[0]
    url = server.get("url", "")
    for variable, spec in (server.get("variables") or {}).items():
        url = url.replace("{" + variable + "}", str(spec.get("default", "")))
    if not url.startswith(("http://", "https://")):
        if source_url is None:
            return None
        url = urllib.parse.urljoin(source, url)
    return url.rstrip("/")


def project_default_role(project: Path, env: str | None) -> str | None:
    """`auth.default.role` of the environment's config."""
    config = Path(project) / RESOURCES / f"{env}.properties"
    if not env or not config.exists():
        return None
    for line in config.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("auth.default.role="):
            return line.split("=", 1)[1].strip() or None
    return None


def project_roles(project: Path) -> list[str]:
    """Role names from the project's credentials files, in the order first written."""
    roles: list[str] = []
    for path in sorted((Path(project) / RESOURCES).glob("credentials-*.properties")):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(r"\s*role\.([^.=\s]+)\.", line)
            if match and match.group(1) not in roles:
                roles.append(match.group(1))
    return roles


# --- the wizard --------------------------------------------------------------------

def init(prompter: Prompter, repo: SqliteRepository, template: Path, prober: Prober,
         spec: str | None = None, env: str | None = None, roles_file: RolesFile | None = None) -> None:
    existing = repo.setting("project")
    if env and existing:
        _environment(prompter, prober, Path(existing), read_document(repo.setting("spec")), repo.setting("spec"),
                     env, roles_file)
        _remember_permissions(prompter, repo, roles_file)
        return

    source = spec or prompter.ask("spec", "Spec URL or file (Swagger 2.0 / OpenAPI 3.x)")
    document = read_document(source)
    parsed = parse_document(document)
    title = (document.get("info") or {}).get("title") or "api"
    tags = sorted({e.tag for e in parsed.endpoints})
    schemes = ", ".join(f"{s.name} ({s.type})" for s in detect_auth(document)) or "none"
    prompter.say(f"{title}: {len(parsed.endpoints)} endpoints, tags {', '.join(tags)}; security schemes: {schemes}")

    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "api"
    project = Path(prompter.ask("project", "Project folder", str(Path.cwd() / f"{slug}-tests"))).resolve()
    if project.exists() and any(project.iterdir()) and not (project / "pom.xml").exists():
        raise InitError(f"{project} is not empty and is not a generated project")
    env = env or prompter.ask("env", "Environment name", "qa")

    create_project(project, template)
    _environment(prompter, prober, project, document, source, env, roles_file)

    repo.set_setting("project", str(project))
    repo.set_setting("env", env)
    repo.set_setting("spec", source)
    sync(source, repo)
    _remember_permissions(prompter, repo, roles_file)
    report = plan(repo)
    prompter.say(f"Planned {len(report.added)} spec-derived scenarios for {len(report.planned_endpoints)} endpoints. "
                 "Next: atg plan (the agent adds scenarios, dependencies and role permissions), "
                 f"then atg generate (one tag at a time: atg generate --tag {tags[0] if tags else '<tag>'})")


def _remember_permissions(prompter: Prompter, repo: SqliteRepository, roles_file: RolesFile | None) -> None:
    """Apply the file's permission rules now and on every later `atg plan`."""
    if roles_file is None or not roles_file.rules:
        return
    repo.set_setting("roles_file", str(Path(roles_file.path).resolve()))
    count = apply_permissions(repo, roles_file)
    prompter.say(f"Roles file: {count} role permissions confirmed by its rules.")


def _environment(prompter: Prompter, prober: Prober, project: Path, document: dict,
                 source: str, env: str, roles_file: RolesFile | None = None) -> None:
    base_url = prompter.ask("base_url", f"Base URL of the {env} environment", default_base_url(document, source))
    auth = _ask_auth(prompter, detect_auth(document), document, roles_file)
    if auth.scheme is not None and prompter.confirm("verify", "Check the credentials with read-only requests?"):
        _verify(prompter, prober, document, base_url, auth)
    resources = project / RESOURCES
    resources.mkdir(parents=True, exist_ok=True)
    (resources / f"{env}.properties").write_text(_config(base_url, auth), encoding="utf-8")
    (resources / f"credentials-{env}.properties").write_text(_credentials(auth), encoding="utf-8")
    git(project, "add", "--", (RESOURCES / f"{env}.properties").as_posix(),
        (RESOURCES / f"credentials-{env}.properties").as_posix())
    git(project, "commit", "-q", "--allow-empty", "-m", f"Configure {env} environment")


def _ask_auth(prompter: Prompter, schemes: list[AuthScheme], document: dict,
              roles_file: RolesFile | None = None) -> _Auth:
    for scheme in schemes:
        if not scheme.supported:
            prompter.say(f"{scheme.name} ({scheme.type}) auth is not supported yet; "
                         "endpoints that accept only this scheme get no auth scenarios.")
    supported = [s for s in schemes if s.supported]
    if not supported:
        if roles_file is not None:
            prompter.say("The spec declares no supported auth scheme, so the roles file's credentials are not used.")
        return _Auth(None, {}, None)
    if roles_file is None and not prompter.confirm("auth", f"Configure {' or '.join(s.type for s in supported)} auth?"):
        return _Auth(None, {}, None)
    scheme = supported[0]
    if len(supported) > 1:
        names = [s.name for s in supported]
        chosen = prompter.ask("auth_scheme", f"Which scheme ({', '.join(names)})?", names[0])
        scheme = next((s for s in supported if s.name == chosen), supported[0])
    if roles_file is not None:
        prompter = FileAnswers(prompter, credential_answers(roles_file, scheme.type))

    login, mode = None, None
    if scheme.type == "bearer":
        login, mode = _ask_token_source(prompter, document)

    roles = [r.strip() for r in prompter.ask("roles", "Role names, comma separated", "user").split(",") if r.strip()]
    credentials: dict[str, dict[str, str]] = {}
    for role in roles:
        if mode == "static":
            credentials[role] = {"token": prompter.secret(f"token.{role}", f"Bearer token of role '{role}'")}
        elif scheme.type == "apiKey":
            credentials[role] = {"apikey": prompter.secret(f"key.{role}", f"API key of role '{role}'")}
        else:
            credentials[role] = {"username": prompter.ask(f"username.{role}", f"Username of role '{role}'"),
                                 "password": prompter.secret(f"password.{role}", f"Password of role '{role}'")}
    default_role = roles[0]
    if len(roles) > 1:
        default_role = prompter.ask("default_role", "Role for tests that don't name one", roles[0])
    return _Auth(scheme, credentials, default_role, login, mode)


def _ask_token_source(prompter: Prompter, document: dict) -> tuple[LoginEndpoint | None, str]:
    candidates = find_login_endpoints(document)
    if not candidates:
        prompter.say("No login endpoint found in the spec; tests will use a fixed token per role.")
        return None, "static"
    login = candidates[0]
    token = f"field '{login.token_field}'" if login.token_field else "the whole body"
    if prompter.confirm("login_endpoint", f"Get tokens from {login.method} {login.path} "
                        f"({login.body} {login.username_field}/{login.password_field}, token in {token})?"):
        return login, "reusable"
    return None, "static"


def _config(base_url: str, auth: _Auth) -> str:
    lines = [f"base.url={base_url}", ""]
    if auth.scheme is None:
        lines.append("auth.type=none")
    else:
        lines += [f"auth.type={auth.scheme.type}", f"auth.default.role={auth.default_role}"]
        if auth.scheme.type == "apiKey":
            lines += [f"auth.apikey.name={auth.scheme.param_name}", f"auth.apikey.in={auth.scheme.location}"]
        if auth.scheme.type == "bearer":
            lines.append(f"auth.token.mode={auth.mode}")
        if auth.login is not None:
            login = auth.login
            lines += [f"auth.token.method={login.method}", f"auth.token.path={login.path}",
                      f"auth.token.body={login.body}", f"auth.token.username.field={login.username_field}",
                      f"auth.token.password.field={login.password_field}", f"auth.token.field={login.token_field}"]
    return "\n".join(lines) + "\n"


def _credentials(auth: _Auth) -> str:
    lines = ["# Test-account credentials per role. Committed on purpose: test environments only."]
    for role, values in auth.roles.items():
        lines += [f"role.{role}.{key}={value}" for key, value in values.items()]
    return "\n".join(lines) + "\n"


def _verify(prompter: Prompter, prober: Prober, document: dict, base_url: str, auth: _Auth) -> None:
    path = _probe_path(document, auth.scheme)
    if path is None:
        prompter.say("No secured GET without required parameters to check the credentials with; skipped.")
        return
    try:
        credentials = {k: expand(v) for k, v in auth.roles[auth.default_role].items()}
    except RolesError as error:
        prompter.say(f"Credential check skipped: {error}.")
        return
    url = base_url + path
    if auth.login is None:
        headers, query = _credential_params(auth.scheme, credentials)
        with_credentials = prober.probe(url, headers, query)
        without = prober.probe(url, {}, {})
        prompter.say(f"GET {path}: {_status(with_credentials)} with credentials, {_status(without)} without; "
                     + _verdict(with_credentials.status, without.status))
        return

    login = auth.login
    result = prober.login(base_url + login.path, login.method, login.body,
                          {login.username_field: credentials["username"],
                           login.password_field: credentials["password"]})
    token = extract_token(result, login.token_field)
    if not token:
        prompter.say(f"{login.method} {login.path}: {_status(result)}, no token in the response; "
                     "check the credentials and auth.token.* in the config. Assuming reusable tokens.")
        return
    headers = {"Authorization": f"Bearer {token}"}
    first, second = prober.probe(url, headers, {}), prober.probe(url, headers, {})
    without = prober.probe(url, {}, {})
    if first.status is not None and 200 <= first.status < 300 and second.status in (401, 403):
        auth.mode = "per-call"
    prompter.say(f"GET {path}: {_status(first)} then {_status(second)} with one token, {_status(without)} without; "
                 + _verdict(first.status, without.status) + f" Tokens are {auth.mode}.")


def _verdict(with_credentials: int | None, without: int | None) -> str:
    if with_credentials is None or without is None:
        return "the environment could not be reached."
    if with_credentials in (401, 403):
        return "the credentials of the default role were rejected."
    if 200 <= with_credentials < 300 and without in (401, 403):
        return "the credentials work and auth is enforced."
    if 200 <= with_credentials < 300 and 200 <= without < 300:
        return "the credentials work, but auth is not enforced."
    return "check the environment: neither answer is what auth would produce."


def _status(result: ProbeResult) -> str:
    return str(result.status) if result.status is not None else f"error ({result.error})"


def _probe_path(document: dict, scheme: AuthScheme) -> str | None:
    """A GET that needs the scheme and has no path or required parameters: safe to call twice."""
    for path, item in sorted((document.get("paths") or {}).items()):
        operation = (item or {}).get("get")
        if not operation or "{" in path:
            continue
        security = operation.get("security", document.get("security", []))
        if not any(scheme.name in requirement for requirement in security):
            continue
        params = (item.get("parameters") or []) + (operation.get("parameters") or [])
        if any(p.get("required") for p in params if "$ref" not in p) or any("$ref" in p for p in params):
            continue
        return path
    return None


def extract_token(result: LoginResult, token_field: str) -> str | None:
    """The token from a login response: a dotted JSON path, `header:<Name>`, or "" for the whole body."""
    if result.status is None or not 200 <= result.status < 300:
        return None
    if token_field.startswith("header:"):
        wanted = token_field.removeprefix("header:").lower()
        return next((v for k, v in result.headers.items() if k.lower() == wanted), None)
    if not token_field:
        return result.body.strip().strip('"') or None
    try:
        value: Any = json.loads(result.body)
    except ValueError:
        return None
    for part in token_field.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value if isinstance(value, str) and value else None


def _credential_params(scheme: AuthScheme, credentials: dict[str, str]) -> tuple[dict, dict]:
    if "token" in credentials:
        return {"Authorization": f"Bearer {credentials['token']}"}, {}
    if scheme.type == "apiKey":
        param = {scheme.param_name: credentials["apikey"]}
        return (param, {}) if scheme.location == "header" else ({}, param)
    token = base64.b64encode(f"{credentials['username']}:{credentials['password']}".encode()).decode()
    return {"Authorization": f"Basic {token}"}, {}


class ScriptedPrompter:
    """Answers `init` from a dict (a benchmark case, the app's wizard): the answer, else the default."""

    def __init__(self, answers: dict[str, object]):
        self.answers, self.said = answers, []

    def ask(self, key: str, question: str, default: str | None = None) -> str:
        if key in self.answers:
            return str(self.answers[key])
        if default is not None:
            return default
        raise InitError(f"no answer for `{key}` ({question})")

    def secret(self, key: str, question: str) -> str:
        return self.ask(key, question)

    def confirm(self, key: str, question: str, default: bool = True) -> bool:
        return bool(self.answers.get(key, default))

    def say(self, text: str) -> None:
        self.said.append(text)


# --- console adapters ----------------------------------------------------------------

class ConsolePrompter:
    def ask(self, key: str, question: str, default: str | None = None) -> str:
        suffix = f" [{default}]" if default else ""
        while True:
            answer = input(f"{question}{suffix}: ").strip()
            if answer or default is not None:
                return answer or default
            print("  an answer is required")

    def secret(self, key: str, question: str) -> str:
        while True:
            answer = getpass.getpass(f"{question} (hidden): ").strip()
            if answer:
                return answer
            print("  an answer is required")

    def confirm(self, key: str, question: str, default: bool = True) -> bool:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
        return default if not answer else answer.startswith("y")

    def say(self, text: str) -> None:
        print(text)


class HttpProber:
    def probe(self, url: str, headers: dict[str, str], query: dict[str, str]) -> ProbeResult:
        if query:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query)
        request = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return ProbeResult(status=response.status)
        except urllib.error.HTTPError as error:
            return ProbeResult(status=error.code)
        except (urllib.error.URLError, OSError) as error:
            return ProbeResult(status=None, error=str(getattr(error, "reason", error)))

    def login(self, url: str, method: str, body: str, fields: dict[str, str]) -> LoginResult:
        data, headers = None, {"Accept": "application/json"}
        if body == "query":
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(fields)
        elif body == "form":
            data = urllib.parse.urlencode(fields).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(fields).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return LoginResult(response.status, response.read().decode("utf-8", "replace"), dict(response.headers))
        except urllib.error.HTTPError as error:
            return LoginResult(error.code, error.read().decode("utf-8", "replace"), dict(error.headers))
        except (urllib.error.URLError, OSError) as error:
            return LoginResult(None, error=str(getattr(error, "reason", error)))
