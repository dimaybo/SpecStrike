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
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from atg.adapters import PROVIDERS, make_adapters
from atg.ci import ci
from atg.generate import generate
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
DEFAULT_SETTINGS = {"provider": "sdk"}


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
        finally:
            repo.close()
        history = [op.view() for op in self.operations.values() if op.project_id == pid]
        for op in history:
            op.pop("events")
        return {**self._project_view(folder), "settings": settings, "report": report, "operations": history}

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
            repo.close()
            operation.finished_at = time.time()
            operation.progress.event("finished", status=operation.status, error=operation.error)
            with self.lock:
                self.running.pop(operation.project_id, None)

    def operation(self, op_id: str) -> Operation:
        if op_id not in self.operations:
            raise HTTPException(404, f"no operation {op_id}")
        return self.operations[op_id]

    def adapters(self, repo, progress: Progress, fix: bool = True):
        return self.make_adapters(self.settings()["provider"], self.template, fix=fix, progress=progress)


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
    return run(repo, Path(repo.setting("project")), adapters.runner(env), adapters.diagnoser, adapters.fixing,
               progress)


def _ci(ws: Workspace, repo, options: dict, progress: Progress):
    targets = tuple(options.get("targets") or ("docker", "jenkins", "github"))
    return ci(Path(repo.setting("project")), targets, options.get("env"), bool(options.get("force")))


OPERATIONS: dict[str, Callable] = {"sync": _sync, "plan": _plan, "generate": _generate, "run": _run, "ci": _ci}


# --- helpers -------------------------------------------------------------------------------------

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

    return app


def serve(home: Path, projects_root: Path, template: Path, port: int) -> None:
    import uvicorn

    app = create_app(Workspace(home, projects_root, template))
    print(f"SpecStrike server: http://127.0.0.1:{port}/  token {app.state.token}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
