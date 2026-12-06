"""The desktop app's local server: projects, the init wizard, and long operations with live progress.

It listens on 127.0.0.1 only, and every `/api` request carries the token printed at start (header
`X-ATG-Token`, or `?token=` for event streams), so no web page in a browser can drive it. Each project
runs one operation at a time (plan, generate, run, ...); different projects may run at once. Operations
run in background threads; the app follows them through `/api/operations/{id}/events` and may cancel them.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from datetime import datetime, timezone
import secrets
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from atg import toolchain, updates
from atg.adapters import PROVIDERS, make_adapters
from atg.build import RUN_LOG
from atg.console import hide_child_consoles
from atg.paths import FROZEN
from atg.browser import test_detail, test_list
from atg.ci import ci
from atg.generate import generate, git, tracked_changes, uncommitted_message
from atg.init import (HttpProber, InitError, ScriptedPrompter, default_base_url, detect_auth, init,
                      project_default_role, project_roles)
from atg.login import find_login_endpoints
from atg.plan import plan
from atg.progress import Cancelled, Progress
from atg.report import build_report
from atg.repository import SqliteRepository
from atg.roles import RolesError, apply_permissions, load_roles
from atg.run import run
from atg.spec import SpecError, parse_document, read_document
from atg.sync import sync

DB = "atg.db"
LOCAL_HOSTS = ("127.0.0.1", "localhost")
DEFAULT_SETTINGS = {"provider": "anthropic" if FROZEN else "sdk"}
"""The packaged app defaults to an API key: the Claude Code login (`sdk`) is for developers."""
WEB = Path(__file__).parent / "web"
"""The built wizard UI (`app/` builds into it)."""
KEYRING_SERVICE = "SpecStrike"
SECRET_NAMES = ("anthropic",)
WORK_PREFIXES = ("gen/", "fix/", "ci/")
TOOLS_ID = "_tools"
"""Pseudo project ID of the app-wide Java/Maven/Git download."""
"""Branches the tool writes; a person accepts them into the project's own branch."""


@dataclass
class Operation:
    id: str
    project_id: str
    kind: str
    options: dict
    progress: Progress = field(default_factory=Progress)
    status: str = "running"
    """`running`, `done`, `failed` or `cancelled`."""
    result: Any = None
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    def view(self, since: int = 0) -> dict:
        return {"id": self.id, "project_id": self.project_id, "kind": self.kind, "options": self.options,
                "status": self.status, "result": self.result, "error": self.error,
                "started_at": self.started_at, "finished_at": self.finished_at,
                "events": [dataclasses.asdict(e) for e in self.progress.events(since)]}


class Workspace:
    """App state: the list of project folders, app settings, and the operations of this app session."""

    def __init__(self, home: Path, projects_root: Path, template: Path,
                 adapters: Callable = make_adapters, prober=None):
        self.home, self.projects_root, self.template = Path(home), Path(projects_root), Path(template)
        self.home.mkdir(parents=True, exist_ok=True)
        self.make_adapters, self.prober = adapters, prober or HttpProber()
        self.operations: dict[str, Operation] = {}
        self.running: dict[str, str] = {}
        """Project ID -> its running operation's ID."""
        self.lock = threading.Lock()
        self.secrets = Secrets()

    # --- projects ---------------------------------------------------------------------

    def _registry(self) -> list[str]:
        path = self.home / "projects.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def _save_registry(self, paths: list[str]) -> None:
        (self.home / "projects.json").write_text(json.dumps(paths, indent=1), encoding="utf-8")

    def projects(self) -> list[dict]:
        return [self._project_view(Path(p)) for p in self._registry()]

    def _project_view(self, folder: Path) -> dict:
        return {"id": project_id(folder), "name": folder.name, "path": str(folder),
                "available": (folder / DB).exists(), "running": self.running.get(project_id(folder))}

    def add_project(self, folder: Path) -> dict:
        folder = Path(folder).resolve()
        if not (folder / DB).exists():
            raise HTTPException(400, f"{folder} has no {DB}; create the project with the wizard or `atg init`")
        paths = self._registry()
        if str(folder) not in paths:
            self._save_registry(paths + [str(folder)])
        return self._project_view(folder)

    def forget_project(self, pid: str) -> None:
        folder = self.folder(pid)
        self._save_registry([p for p in self._registry() if p != str(folder)])

    def folder(self, pid: str) -> Path:
        for path in self._registry():
            if project_id(Path(path)) == pid:
                return Path(path)
        raise HTTPException(404, f"no project {pid}")

    def create_project(self, name: str, spec: str, answers: dict, roles: dict | None,
                       folder: str | None = None) -> dict:
        """The init wizard in one call: every answer the questions need, by question key."""
        target = Path(folder) if folder else self.projects_root / name
        target = target.resolve()
        if (target / DB).exists():
            raise HTTPException(409, f"{target} already holds a project; open it instead")
        target.mkdir(parents=True, exist_ok=True)
        roles_file = None
        if roles:
            (target / "roles.json").write_text(json.dumps(roles, indent=1), encoding="utf-8")
            roles_file = load_roles(target / "roles.json")
        repo = SqliteRepository(target / DB)
        prompter = ScriptedPrompter({"project": str(target / "tests"), **answers})
        try:
            init(prompter, repo, self.template, self.prober, spec=spec, roles_file=roles_file)
        finally:
            repo.close()
        view = self.add_project(target)
        view["messages"] = prompter.said
        return view

    def summary(self, pid: str) -> dict:
        folder = self.folder(pid)
        repo = SqliteRepository(folder / DB)
        try:
            report = plain(build_report(repo))
            settings = {k: repo.setting(k) for k in ("spec", "env", "project", "roles_file")}
            ai_planned = repo.agent_planned_count() > 0
            ai_usage = repo.ai_usage()
        finally:
            repo.close()
        history = [op.view() for op in self.operations.values() if op.project_id == pid]
        for op in history:
            op.pop("events")
        return {**self._project_view(folder), "settings": settings, "report": report, "operations": history,
                "steps": self._steps_done(pid, report, ai_planned, Path(settings["project"] or folder)),
                "ai_usage": ai_usage}

    def _steps_done(self, pid: str, report: dict, ai_planned: bool, tests: Path) -> dict[str, bool]:
        """Which project steps are finished, from the project itself (not this session), for the step list."""
        generated = report["total"]["implemented"] > 0
        try:
            pending = self.work(pid)["pending"] if (tests / ".git").exists() else False
        except Exception:  # noqa: BLE001 - a broken repository only costs the checkmark
            pending = True
        return {"plan": ai_planned or generated, "generate": generated, "accept": generated and not pending,
                "run": report["run"] is not None, "ci": (tests / "Dockerfile").exists() and not pending,
                "dashboard": False}

    # --- settings -------------------------------------------------------------------------

    def settings(self) -> dict:
        path = self.home / "settings.json"
        stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return {**DEFAULT_SETTINGS, **stored}

    def update_settings(self, changes: dict) -> dict:
        unknown = set(changes) - set(DEFAULT_SETTINGS)
        if unknown:
            raise HTTPException(400, f"unknown settings {', '.join(sorted(unknown))}")
        if "provider" in changes and changes["provider"] not in PROVIDERS:
            raise HTTPException(400, f"provider must be one of {', '.join(PROVIDERS)}")
        merged = {**self.settings(), **changes}
        (self.home / "settings.json").write_text(json.dumps(merged, indent=1), encoding="utf-8")
        return merged

    # --- operations -----------------------------------------------------------------------

    def start(self, pid: str, kind: str, options: dict) -> Operation:
        if kind not in OPERATIONS:
            raise HTTPException(400, f"unknown operation {kind}; choose from {', '.join(OPERATIONS)}")
        folder = self.folder(pid)
        with self.lock:
            if pid in self.running:
                busy = self.operations[self.running[pid]]
                raise HTTPException(409, f"{busy.kind} is still running in this project; wait or cancel it")
            operation = Operation(uuid.uuid4().hex[:12], pid, kind, options)
            self.operations[operation.id] = operation
            self.running[pid] = operation.id
        threading.Thread(target=self._execute, args=(operation, folder), daemon=True,
                         name=f"atg-{kind}-{operation.id}").start()
        return operation

    def _execute(self, operation: Operation, folder: Path) -> None:
        repo = SqliteRepository(folder / DB)
        try:
            operation.result = plain(OPERATIONS[operation.kind](self, repo, operation.options, operation.progress))
            operation.status = "done"
        except Cancelled:
            operation.status = "cancelled"
        except Exception as error:  # the app shows it; the server keeps serving
            operation.status, operation.error = "failed", f"{type(error).__name__}: {error}"
        finally:
            _record_ai_usage(repo, operation)
            repo.close()
            operation.finished_at = time.time()
            operation.progress.event("finished", status=operation.status, error=operation.error)
            with self.lock:
                self.running.pop(operation.project_id, None)

    # --- Java, Maven and Git -------------------------------------------------------------------

    def tools_status(self) -> dict:
        tools = toolchain.status()
        installing = self.running.get(TOOLS_ID)
        return {"tools": {name: plain(tool) for name, tool in tools.items()},
                "ready": all(t.source != "missing" for t in tools.values()), "installing": installing}

    def install_tools(self, install=None) -> Operation:
        install = install or toolchain.install
        with self.lock:
            if TOOLS_ID in self.running:
                return self.operations[self.running[TOOLS_ID]]
            operation = Operation(uuid.uuid4().hex[:12], TOOLS_ID, "tools", {})
            self.operations[operation.id] = operation
            self.running[TOOLS_ID] = operation.id

        def work():
            try:
                operation.result = {n: plain(t) for n, t in install(operation.progress.event).items()}
                operation.status = "done"
            except Exception as error:
                operation.status, operation.error = "failed", f"{type(error).__name__}: {error}"
            finally:
                operation.finished_at = time.time()
                operation.progress.event("finished", status=operation.status, error=operation.error)
                with self.lock:
                    self.running.pop(TOOLS_ID, None)
        threading.Thread(target=work, daemon=True, name="atg-tools").start()
        return operation

    def operation(self, op_id: str) -> Operation:
        if op_id not in self.operations:
            raise HTTPException(404, f"no operation {op_id}")
        return self.operations[op_id]

    def adapters(self, repo, progress: Progress, fix: bool = True):
        provider, extra = self.settings()["provider"], {}
        if provider == "anthropic" and self.secrets.get("anthropic"):
            import anthropic

            extra["anthropic_client"] = anthropic.Anthropic(api_key=self.secrets.get("anthropic"))
        return self.make_adapters(provider, self.template, fix=fix, progress=progress, **extra)

    # --- plan review ----------------------------------------------------------------------

    def plan_view(self, pid: str) -> dict:
        repo = SqliteRepository(self.folder(pid) / DB)
        try:
            endpoints = [e for e in repo.endpoints() if e.status != "removed"]
            scenarios: dict[str, list] = {}
            for s in repo.scenarios():
                if s.status != "retired":
                    scenarios.setdefault(s.endpoint_key, []).append(plain(s))
            tags: dict[str, list] = {}
            for e in sorted(endpoints, key=lambda e: e.key.split(" ", 1)[1] + e.key):
                tags.setdefault(e.tag, []).append({"key": e.key, "status": e.status,
                                                    "summary": e.definition.get("summary") or "",
                                                    "scenarios": scenarios.get(e.key, [])})
            project = Path(repo.setting("project"))
            return {"tags": [{"tag": t, "endpoints": eps} for t, eps in sorted(tags.items())],
                    "roles": project_roles(project),
                    "default_role": project_default_role(project, repo.setting("env")),
                    "permissions": [plain(c) for c in repo.permissions()]}
        finally:
            repo.close()

    def set_scenario(self, pid: str, scenario_id: str, status: str) -> dict:
        if status not in ("planned", "excluded"):
            raise HTTPException(400, "status must be planned or excluded")
        self._idle(pid)
        repo = SqliteRepository(self.folder(pid) / DB)
        try:
            current = next((s for s in repo.scenarios() if s.id == scenario_id), None)
            if current is None:
                raise HTTPException(404, f"no scenario {scenario_id}")
            if current.status not in ("planned", "excluded"):
                raise HTTPException(409, f"{scenario_id} is {current.status}; only planned scenarios can be "
                                         "excluded or brought back")
            repo.set_scenario_status(scenario_id, status)
            return {"id": scenario_id, "status": status}
        finally:
            repo.close()

    def confirm_permissions(self, pid: str, cells: list[dict]) -> dict:
        """The person's decisions in the matrix; the `auth` scenarios follow at once (a plan without the agent)."""
        self._idle(pid)
        repo = SqliteRepository(self.folder(pid) / DB)
        try:
            keys = {e.key for e in repo.endpoints()}
            project = Path(repo.setting("project"))
            roles = project_roles(project)
            decided = []
            for cell in cells:
                if cell.get("role") not in roles or cell.get("endpoint") not in keys:
                    raise HTTPException(400, f"unknown role or endpoint in {cell}")
                decided.append((cell["role"], cell["endpoint"], bool(cell.get("allowed")), "set in review"))
            repo.confirm_cells(decided)
            report = plan(repo, None, roles, project_default_role(project, repo.setting("env")))
            return {"confirmed": len(decided), "added": len(report.added), "retired": len(report.retired)}
        finally:
            repo.close()

    def _idle(self, pid: str) -> None:
        if pid in self.running:
            raise HTTPException(409, f"{self.operations[self.running[pid]].kind} is still running in this project")

    # --- the test browser ------------------------------------------------------------------------

    def tests(self, pid: str, reveal: bool = False) -> dict:
        repo = SqliteRepository(self.folder(pid) / DB)
        try:
            return test_list(repo, reveal)
        finally:
            repo.close()

    def test(self, pid: str, key: str | None, scenario: str | None, reveal: bool) -> dict:
        repo = SqliteRepository(self.folder(pid) / DB)
        try:
            detail = test_detail(repo, key, scenario, reveal)
        finally:
            repo.close()
        if detail is None:
            raise HTTPException(404, f"no test {key or scenario}")
        return detail

    # --- generated work waiting for acceptance --------------------------------------------------

    def work(self, pid: str) -> dict:
        project = self._tests_folder(pid)
        branch = git(project, "branch", "--show-current").strip()
        base = _base_branch(project)
        if not branch.startswith(WORK_PREFIXES) or base is None:
            return {"branch": branch, "base": base, "pending": False, "commits": [], "files": []}
        commits = [line.split("\t", 1) for line in
                   git(project, "log", "--reverse", "--format=%h\t%s", f"{base}..HEAD").splitlines()]
        files = [line.split("\t") for line in git(project, "diff", "--numstat", f"{base}...HEAD").splitlines()]
        return {"branch": branch, "base": base, "pending": bool(commits), "path": str(project),
                "commits": [{"sha": c[0], "subject": c[1]} for c in commits],
                "files": [{"path": f[2], "added": f[0], "removed": f[1]} for f in files]}

    def accept(self, pid: str) -> dict:
        """Merge the tool's branch (and the branches it stacked on) into the project's own branch."""
        self._idle(pid)
        project = self._tests_folder(pid)
        current = self.work(pid)
        if not current["pending"]:
            raise HTTPException(409, "nothing waits for acceptance")
        changes = tracked_changes(project)
        if changes:
            raise HTTPException(409, uncommitted_message(changes, "commit or discard them first"))
        git(project, "checkout", "-q", current["base"])
        git(project, "merge", "-q", "--no-ff", current["branch"], "-m", f"Accept {current['branch']}")
        merged = [b for b in git(project, "branch", "--format=%(refname:short)", "--merged", "HEAD").split()
                  if b.startswith(WORK_PREFIXES)]
        for name in merged:
            git(project, "branch", "-q", "-d", name)
        return {"merged_into": current["base"], "branches": merged, "commits": len(current["commits"])}

    def _tests_folder(self, pid: str) -> Path:
        repo = SqliteRepository(self.folder(pid) / DB)
        try:
            return Path(repo.setting("project"))
        finally:
            repo.close()


# --- the operations ---------------------------------------------------------------------------

def _sync(ws: Workspace, repo, options: dict, progress: Progress):
    return sync(options.get("spec") or repo.setting("spec"), repo)


def _plan(ws: Workspace, repo, options: dict, progress: Progress):
    if repo.setting("roles_file"):
        apply_permissions(repo, load_roles(Path(repo.setting("roles_file"))))
    project = Path(repo.setting("project"))
    roles, default_role = project_roles(project), project_default_role(project, repo.setting("env"))
    planner = ws.adapters(repo, progress, fix=False).planner if options.get("agent", True) else None
    return plan(repo, planner, roles, default_role, progress)


def _generate(ws: Workspace, repo, options: dict, progress: Progress):
    adapters = ws.adapters(repo, progress, fix=False)
    return generate(repo, Path(repo.setting("project")), ws.template, adapters.writer_prompt, adapters.agent,
                    adapters.build, only_tags=options.get("tags"), progress=progress)


def _run(ws: Workspace, repo, options: dict, progress: Progress):
    adapters = ws.adapters(repo, progress, fix=options.get("fix", True))
    env = options.get("env") or repo.setting("env")
    project = Path(repo.setting("project"))
    report = run(repo, project, adapters.runner(env, log_all=bool(options.get("log_all"))), adapters.diagnoser,
                 adapters.fixing, progress)
    log = project / RUN_LOG
    return {**plain(report), "log": str(log) if log.exists() else None}


def _ci(ws: Workspace, repo, options: dict, progress: Progress):
    targets = tuple(options.get("targets") or ("docker", "jenkins", "github"))
    return ci(Path(repo.setting("project")), targets, options.get("env"), bool(options.get("force")))


OPERATIONS: dict[str, Callable] = {"sync": _sync, "plan": _plan, "generate": _generate, "run": _run, "ci": _ci}


# --- helpers -------------------------------------------------------------------------------------

class Secrets:
    """AI keys in the OS credential store (Windows Credential Manager), never in files."""

    def get(self, name: str) -> str | None:
        import keyring

        return keyring.get_password(KEYRING_SERVICE, name)

    def set(self, name: str, value: str | None) -> None:
        import keyring
        from keyring.errors import PasswordDeleteError

        if value:
            keyring.set_password(KEYRING_SERVICE, name, value)
        else:
            try:
                keyring.delete_password(KEYRING_SERVICE, name)
            except PasswordDeleteError:
                pass


def _base_branch(project: Path) -> str | None:
    """The project's own branch: the one `init` committed on, i.e. the oldest branch the tool did not write."""
    names = git(project, "for-each-ref", "--sort=creatordate", "--format=%(refname:short)", "refs/heads").split()
    own = [n for n in names if not n.startswith(WORK_PREFIXES)]
    return own[0] if own else None


def project_id(folder: Path) -> str:
    return hashlib.sha1(str(Path(folder).resolve()).lower().encode()).hexdigest()[:10]


def plain(value: Any) -> Any:
    """JSON-ready: dataclasses become dicts, tuples and sets lists, paths strings."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return plain(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, set):
        return sorted(plain(v) for v in value)
    if isinstance(value, Path):
        return str(value)
    return value


def spec_preview(source: str) -> dict:
    """What the wizard's first step shows: endpoints, tags, auth schemes and the default base URL."""
    document = read_document(source)
    parsed = parse_document(document)
    tags: dict[str, int] = {}
    for endpoint in parsed.endpoints:
        tags[endpoint.tag] = tags.get(endpoint.tag, 0) + 1
    return {"title": (document.get("info") or {}).get("title") or "api",
            "version": (document.get("info") or {}).get("version"),
            "endpoints": len(parsed.endpoints), "tags": tags,
            "auth": [dataclasses.asdict(s) for s in detect_auth(document)],
            "login_endpoints": [dataclasses.asdict(e) for e in find_login_endpoints(document)],
            "base_url": default_base_url(document, source)}


# --- the HTTP app -------------------------------------------------------------------------------------

def create_app(workspace: Workspace, token: str | None = None) -> FastAPI:
    token = token or secrets.token_urlsafe(24)
    app = FastAPI(title="SpecStrike local server", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.token, app.state.workspace = token, workspace

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.hostname not in LOCAL_HOSTS:
            return JSONResponse({"detail": "only local requests are served"}, status_code=403)
        if request.url.path.startswith("/api/"):
            given = request.headers.get("x-atg-token") or request.query_params.get("token")
            if not given or not secrets.compare_digest(given, token):
                return JSONResponse({"detail": "missing or wrong token"}, status_code=401)
        return await call_next(request)

    @app.exception_handler(SpecError)
    @app.exception_handler(InitError)
    @app.exception_handler(RolesError)
    async def bad_input(request: Request, error: Exception):
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/about")
    def about():
        return {"version": updates.__version__, "update": updates.check()}

    @app.get("/api/toolchain")
    def tools():
        return workspace.tools_status()

    @app.post("/api/toolchain/install", status_code=202)
    def install_tools():
        return workspace.install_tools().view()

    @app.get("/api/settings")
    def get_settings():
        return workspace.settings()

    @app.put("/api/settings")
    def put_settings(changes: dict = Body(...)):
        return workspace.update_settings(changes)

    @app.post("/api/spec/preview")
    def preview(body: dict = Body(...)):
        return spec_preview(str(body.get("source", "")))

    @app.get("/api/projects")
    def projects():
        return workspace.projects()

    @app.post("/api/projects")
    def create(body: dict = Body(...)):
        for key in ("name", "spec"):
            if not body.get(key):
                raise HTTPException(400, f"{key} is required")
        return workspace.create_project(body["name"], body["spec"], body.get("answers") or {}, body.get("roles"),
                                        body.get("folder"))

    @app.post("/api/projects/open")
    def open_project(body: dict = Body(...)):
        return workspace.add_project(Path(str(body.get("path", ""))))

    @app.delete("/api/projects/{pid}")
    def forget(pid: str):
        workspace.forget_project(pid)
        return {"forgotten": pid}

    @app.get("/api/projects/{pid}")
    def summary(pid: str):
        return workspace.summary(pid)

    @app.get("/api/projects/{pid}/plan")
    def plan_view(pid: str):
        return workspace.plan_view(pid)

    @app.patch("/api/projects/{pid}/scenarios/{scenario_id}")
    def set_scenario(pid: str, scenario_id: str, body: dict = Body(...)):
        return workspace.set_scenario(pid, scenario_id, str(body.get("status")))

    @app.put("/api/projects/{pid}/permissions")
    def permissions(pid: str, body: dict = Body(...)):
        return workspace.confirm_permissions(pid, list(body.get("cells") or []))

    @app.get("/api/projects/{pid}/tests")
    def tests(pid: str, reveal: bool = False):
        return workspace.tests(pid, reveal)

    @app.get("/api/projects/{pid}/tests/detail")
    def test(pid: str, key: str | None = None, scenario: str | None = None, reveal: bool = False):
        return workspace.test(pid, key, scenario, reveal)

    @app.get("/api/projects/{pid}/work")
    def work(pid: str):
        return workspace.work(pid)

    @app.post("/api/projects/{pid}/work/accept")
    def accept(pid: str):
        return workspace.accept(pid)

    @app.get("/api/secrets")
    def secret_status():
        return {name: bool(workspace.secrets.get(name)) for name in SECRET_NAMES}

    @app.put("/api/secrets/{name}")
    def set_secret(name: str, body: dict = Body(...)):
        if name not in SECRET_NAMES:
            raise HTTPException(404, f"no secret {name}")
        workspace.secrets.set(name, str(body.get("value") or "").strip() or None)
        return {name: bool(workspace.secrets.get(name))}

    @app.post("/api/projects/{pid}/operations", status_code=202)
    def start(pid: str, body: dict = Body(...)):
        return workspace.start(pid, str(body.get("kind")), body.get("options") or {}).view()

    @app.get("/api/operations/{op_id}")
    def operation(op_id: str, since: int = 0):
        return workspace.operation(op_id).view(since)

    @app.post("/api/operations/{op_id}/cancel")
    def cancel(op_id: str):
        operation = workspace.operation(op_id)
        if operation.status == "running":
            operation.progress.cancel()
        return operation.view()

    @app.get("/api/operations/{op_id}/events")
    def events(op_id: str, since: int = 0):
        operation = workspace.operation(op_id)

        def stream():
            seen = since
            while True:
                fresh = operation.progress.wait(seen, timeout=15)
                for event in fresh:
                    yield f"id: {event.seq}\ndata: {json.dumps(dataclasses.asdict(event))}\n\n"
                    seen = event.seq + 1
                if not fresh:
                    yield ": keep-alive\n\n"
                if operation.status != "running" and seen >= len(operation.progress.events()):
                    return
        return StreamingResponse(stream(), media_type="text/event-stream")

    if (WEB / "index.html").exists():
        app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
    return app


def serve(home: Path, projects_root: Path, template: Path, port: int) -> None:
    import uvicorn

    app = create_app(Workspace(home, projects_root, template))
    print(f"SpecStrike server: http://127.0.0.1:{port}/#token={app.state.token}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def _record_ai_usage(repo: SqliteRepository, operation: Operation) -> None:
    """Every AI session's cost (its `tag_finished` event), kept even when the operation fails or is cancelled."""
    for event in operation.progress.events():
        cost = event.data.get("cost_usd")
        if event.kind == "tag_finished" and cost:
            stamp = datetime.fromtimestamp(event.at, timezone.utc).isoformat()
            repo.add_ai_usage(event.data.get("step") or operation.kind, event.data.get("tag", ""), float(cost), stamp)


def copy_to_clipboard(text: str) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    data = text.encode("utf-16-le") + b"\x00\x00"
    for _ in range(10):  # another program may hold the clipboard for a moment
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        pointer = kernel32.GlobalLock(handle)
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        return bool(user32.SetClipboardData(13, handle))  # CF_UNICODETEXT; the clipboard owns it now
    finally:
        user32.CloseClipboard()


SPEC_FILE_TYPES = ("OpenAPI or Swagger (*.json;*.yaml;*.yml)", "All files (*.*)")
"""pywebview accepts only letters, digits and spaces before the parentheses."""


class WindowApi:
    """What the page can ask the desktop window for (`window.pywebview.api`): native file pickers."""

    def __init__(self):
        self._window = None
        """Private: pywebview exposes every public attribute to the page and would walk the whole WinForms window."""

    def pick_file(self) -> str | None:
        import webview

        chosen = self._window.create_file_dialog(webview.FileDialog.OPEN, file_types=SPEC_FILE_TYPES)
        return chosen[0] if chosen else None

    def copy(self, text: str) -> bool:
        """The Windows clipboard directly: WebView2 refuses the browser clipboard without a fresh user gesture."""
        return copy_to_clipboard(text)

    def open_log(self, path: str) -> bool:
        """Opens a run log in the default text editor; only `.log` files."""
        target = Path(path)
        if target.suffix != ".log" or not target.is_file():
            return False
        os.startfile(target)  # noqa: S606 - Windows only, a file the run wrote
        return True

    def pick_folder(self) -> str | None:
        import webview

        chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        return chosen[0] if chosen else None


def app_window(home: Path, projects_root: Path, template: Path, port: int = 0) -> None:
    """The desktop app: the server on a free local port, in a native window."""
    import socket

    import uvicorn
    import webview

    hide_child_consoles()
    if not (WEB / "index.html").exists():
        raise SystemExit(f"the UI is not built: run `npm run build` in app/ (it writes {WEB})")
    if not port:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
    app = create_app(Workspace(home, projects_root, template))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True, name="atg-server").start()
    while not server.started:
        time.sleep(0.05)
    print(f"SpecStrike {updates.__version__} serving the window on http://127.0.0.1:{port}/", flush=True)
    api = WindowApi()
    api._window = webview.create_window("SpecStrike", f"http://127.0.0.1:{port}/#token={app.state.token}",
                                       js_api=api, width=1280, height=860, min_size=(960, 640),
                                       text_select=True)  # people copy errors, paths and test output
    webview.start()
    server.should_exit = True
