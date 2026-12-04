"""`atg init`: the setup wizard. Creates the project, writes one environment's config, syncs and plans."""
from __future__ import annotations

import base64
import getpass
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from atg.generate import create_project, git
from atg.plan import plan
from atg.repository import SqliteRepository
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


class Prompter(Protocol):
    def ask(self, key: str, question: str, default: str | None = None) -> str: ...

    def secret(self, key: str, question: str) -> str: ...

    def confirm(self, key: str, question: str, default: bool = True) -> bool: ...

    def say(self, text: str) -> None: ...


class Prober(Protocol):
    def probe(self, url: str, headers: dict[str, str], query: dict[str, str]) -> ProbeResult: ...


@dataclass
class _Auth:
    scheme: AuthScheme | None
    roles: dict[str, dict[str, str]]
    """Role -> credential properties without the `role.<name>.` prefix."""
    default_role: str | None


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
            schemes.append(AuthScheme(name, kind, kind == "basic"))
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


# --- the wizard --------------------------------------------------------------------

def init(prompter: Prompter, repo: SqliteRepository, template: Path, prober: Prober,
         spec: str | None = None, env: str | None = None) -> None:
    existing = repo.setting("project")
    if env and existing:
        _environment(prompter, prober, Path(existing), read_document(repo.setting("spec")), repo.setting("spec"), env)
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
    _environment(prompter, prober, project, document, source, env)

    repo.set_setting("project", str(project))
    repo.set_setting("env", env)
    repo.set_setting("spec", source)
    sync(source, repo)
    report = plan(repo)
    prompter.say(f"Planned {len(report.added)} scenarios for {len(report.planned_endpoints)} endpoints. "
                 f"Next: atg generate (one tag at a time: atg generate --tag {tags[0] if tags else '<tag>'})")


def _environment(prompter: Prompter, prober: Prober, project: Path, document: dict,
                 source: str, env: str) -> None:
    base_url = prompter.ask("base_url", f"Base URL of the {env} environment", default_base_url(document, source))
    auth = _ask_auth(prompter, detect_auth(document))
    resources = project / RESOURCES
    resources.mkdir(parents=True, exist_ok=True)
    (resources / f"{env}.properties").write_text(_config(base_url, auth), encoding="utf-8")
    (resources / f"credentials-{env}.properties").write_text(_credentials(auth), encoding="utf-8")
    git(project, "add", "-A")
    git(project, "commit", "-q", "--allow-empty", "-m", f"Configure {env} environment")

    if auth.scheme is not None and prompter.confirm("verify", "Check the credentials with one read-only request?"):
        _verify(prompter, prober, document, base_url, auth)


def _ask_auth(prompter: Prompter, schemes: list[AuthScheme]) -> _Auth:
    for scheme in schemes:
        if not scheme.supported:
            prompter.say(f"{scheme.name} ({scheme.type}) auth is not supported yet; "
                         "endpoints that accept only this scheme get no auth scenarios.")
    supported = [s for s in schemes if s.supported]
    if not supported:
        return _Auth(None, {}, None)
    if not prompter.confirm("auth", f"Configure {' or '.join(s.type for s in supported)} auth?"):
        return _Auth(None, {}, None)
    scheme = supported[0]
    if len(supported) > 1:
        names = [s.name for s in supported]
        chosen = prompter.ask("auth_scheme", f"Which scheme ({', '.join(names)})?", names[0])
        scheme = next((s for s in supported if s.name == chosen), supported[0])

    roles = [r.strip() for r in prompter.ask("roles", "Role names, comma separated", "user").split(",") if r.strip()]
    credentials: dict[str, dict[str, str]] = {}
    for role in roles:
        if scheme.type == "apiKey":
            credentials[role] = {"apikey": prompter.secret(f"key.{role}", f"API key of role '{role}'")}
        else:
            credentials[role] = {"username": prompter.ask(f"username.{role}", f"Username of role '{role}'"),
                                 "password": prompter.secret(f"password.{role}", f"Password of role '{role}'")}
    default_role = roles[0]
    if len(roles) > 1:
        default_role = prompter.ask("default_role", "Role for tests that don't name one", roles[0])
    return _Auth(scheme, credentials, default_role)


def _config(base_url: str, auth: _Auth) -> str:
    lines = [f"base.url={base_url}", ""]
    if auth.scheme is None:
        lines.append("auth.type=none")
    else:
        lines += [f"auth.type={auth.scheme.type}", f"auth.default.role={auth.default_role}"]
        if auth.scheme.type == "apiKey":
            lines += [f"auth.apikey.name={auth.scheme.param_name}", f"auth.apikey.in={auth.scheme.location}"]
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
    headers, query = _credential_params(auth.scheme, auth.roles[auth.default_role])
    url = base_url + path
    with_credentials = prober.probe(url, headers, query)
    without = prober.probe(url, {}, {})
    prompter.say(f"GET {path}: {_status(with_credentials)} with credentials, {_status(without)} without; "
                 + _verdict(with_credentials.status, without.status))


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


def _credential_params(scheme: AuthScheme, credentials: dict[str, str]) -> tuple[dict, dict]:
    if scheme.type == "apiKey":
        param = {scheme.param_name: credentials["apikey"]}
        return (param, {}) if scheme.location == "header" else ({}, param)
    token = base64.b64encode(f"{credentials['username']}:{credentials['password']}".encode()).decode()
    return {"Authorization": f"Basic {token}"}, {}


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
