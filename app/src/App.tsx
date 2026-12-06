import { useCallback, useEffect, useState } from "react";
import { api, ApiError, currentRoute, Project, ProjectSummary, windowApi } from "./api";
import { Notice, pick } from "./components";
import { NEW_STEPS, NewProject } from "./NewProject";
import { SetupCard, VersionBadge } from "./Setup";
import { AcceptStep, CiStep, Dashboard, GenerateStep, PlanStep, PROJECT_STEPS, RunStep } from "./ProjectSteps";

type Screen = { kind: "home" } | { kind: "new"; step: number } | { kind: "project"; id: string; step: number };

const STEP_VIEWS = [PlanStep, GenerateStep, AcceptStep, RunStep, CiStep, Dashboard];

function fromRoute(route: string): Screen {
  const [, kind, id, step] = route.split("/");
  if (kind === "new") return { kind: "new", step: 0 };  // a draft is not kept across reloads
  if (kind === "project" && id) return { kind: "project", id, step: Number(step) || NEW_STEPS.length };
  return { kind: "home" };
}

function toRoute(screen: Screen): string {
  return screen.kind === "home" ? "/" : screen.kind === "new" ? `/new/${screen.step}` : `/project/${screen.id}/${screen.step}`;
}

export function App() {
  const [screen, setScreenState] = useState<Screen>(() => fromRoute(currentRoute()));
  const setScreen = (next: Screen) => {
    history.replaceState(null, "", `#${toRoute(next)}`);
    setScreenState(next);
  };
  const [problem, setProblem] = useState("");

  useEffect(() => {
    api.settings().catch((e) => setProblem(e instanceof ApiError && e.status === 401
      ? "This page was opened without its access token. Start SpecStrike from the app (atg app)."
      : `The SpecStrike server does not answer: ${e.message}`));
  }, []);

  return (
    <div className="app">
      <header className="topbar">
        <button className="brand" onClick={() => setScreen({ kind: "home" })}>SpecStrike</button>
        <span className="muted grow">API tests from your OpenAPI spec</span>
        <VersionBadge />
      </header>
      {problem ? <main className="content"><Notice kind="error">{problem}</Notice></main>
        : screen.kind === "home" ? <Home open={(id, step = 5) => setScreen({ kind: "project", id, step })}
                                         create={() => setScreen({ kind: "new", step: 0 })} />
        : screen.kind === "new" ? (
          <Wizard current={screen.step} reachable={screen.step}
                  go={(step) => step < NEW_STEPS.length && setScreen({ kind: "new", step })}>
            <NewProject step={screen.step} setStep={(step) => setScreen({ kind: "new", step })}
                        onCreated={(project, messages) => {
                          sessionStorage.setItem(`created-${project.id}`, JSON.stringify(messages));
                          setScreen({ kind: "project", id: project.id, step: NEW_STEPS.length });
                        }} />
          </Wizard>
        ) : <ProjectWizard id={screen.id} step={screen.step} go={(step) => setScreen({ kind: "project", id: screen.id, step })} />}
    </div>
  );
}

function Wizard({ current, reachable, go, children, done = [] }: {
  current: number; reachable: number; go: (step: number) => void; children: React.ReactNode; done?: boolean[];
}) {
  const steps = [...NEW_STEPS, ...PROJECT_STEPS];
  const isDone = (i: number) => i < NEW_STEPS.length ? reachable >= NEW_STEPS.length : !!done[i - NEW_STEPS.length];
  return (
    <div className="wizard">
      <nav className="steps">
        {steps.map((name, i) => (
          <button key={name} className={`stepitem ${i === current ? "current" : ""} ${isDone(i) ? "done" : ""}`}
                  disabled={i > reachable || (reachable >= NEW_STEPS.length && i < NEW_STEPS.length)}
                  onClick={() => go(i)}>
            <span className="stepnum">{isDone(i) ? "✓" : i + 1}</span>{name}
          </button>
        ))}
      </nav>
      <main className="content">{children}</main>
    </div>
  );
}

function ProjectWizard({ id, step, go }: { id: string; step: number; go: (step: number) => void }) {
  const [summary, setSummary] = useState<ProjectSummary | null>(null);
  const [error, setError] = useState("");
  const [created] = useState<string[]>(() => JSON.parse(sessionStorage.getItem(`created-${id}`) ?? "[]"));
  const refresh = useCallback(() => api.summary(id).then(setSummary).catch((e) => setError(e.message)), [id]);
  useEffect(() => { refresh(); }, [refresh]);

  const index = step - NEW_STEPS.length;
  const View = STEP_VIEWS[index];
  return (
    <Wizard current={step} reachable={NEW_STEPS.length + PROJECT_STEPS.length - 1} go={go}
            done={PROJECT_STEPS.map((name) => !!summary?.steps?.[name.toLowerCase()])}>
      {error && <Notice kind="error">{error}</Notice>}
      {created.length > 0 && index === 0 && (
        <Notice kind="ok">
          <strong>Project created.</strong>
          <ul>{created.map((m) => <li key={m}>{m.replace(/ Next: atg .*$/, "")}</li>)}</ul>
        </Notice>
      )}
      {summary && <View key={id + step} projectId={id} summary={summary} refresh={refresh} next={() => go(step + 1)} />}
    </Wizard>
  );
}

function Home({ open, create }: { open: (id: string, step?: number) => void; create: () => void }) {
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [path, setPath] = useState("");
  const [error, setError] = useState("");
  const load = () => api.projects().then(setProjects).catch((e) => setError(e.message));
  useEffect(() => { load(); }, []);

  const openFolder = async (folder: string) => {
    try {
      const project = await api.openProject(folder);
      open(project.id, NEW_STEPS.length + PROJECT_STEPS.length - 1);
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const browse = async () => {
    const chosen = await pick(() => windowApi()?.pick_folder(), setError);
    if (chosen) openFolder(chosen);
  };

  return (
    <main className="content home">
      <div className="row">
        <h1 className="grow">Projects</h1>
        <button onClick={create}>New project</button>
      </div>
      {error && <Notice kind="error">{error}</Notice>}
      <SetupCard />
      {projects?.length === 0 && (
        <div className="card empty">
          <h3>Cover an API with tests in a few steps</h3>
          <p className="muted">Point SpecStrike at an OpenAPI spec. It plans the scenarios, writes Java tests with AI,
            runs them against your test environment, and tells you which failures are API bugs.</p>
          <button onClick={create}>Start with a spec</button>
        </div>
      )}
      <div className="projects">
        {projects?.map((p) => (
          <div key={p.id} className={`card project ${p.available ? "" : "missing"}`}>
            <div className="grow">
              <h3>{p.name}</h3>
              <p className="muted"><code>{p.path}</code></p>
              {!p.available && <p className="bad">The folder is gone or moved.</p>}
              {p.running && <span className="badge badge-running">running</span>}
            </div>
            <div className="row">
              {p.available && <button onClick={() => open(p.id, NEW_STEPS.length + PROJECT_STEPS.length - 1)}>Open</button>}
              <button className="link" onClick={() => api.forgetProject(p.id).then(load)}
                      title="Removes it from this list; the files stay">Forget</button>
            </div>
          </div>
        ))}
      </div>
      <div className="row open-existing">
        <span className="muted">Open an existing project:</span>
        <input className="grow" placeholder="Folder that holds atg.db" value={path} onChange={(e) => setPath(e.target.value)} />
        {windowApi() && <button className="secondary" onClick={browse}>Browse…</button>}
        <button className="secondary" disabled={!path.trim()} onClick={() => openFolder(path.trim())}>Open</button>
      </div>
    </main>
  );
}
