import { useCallback, useEffect, useMemo, useState } from "react";
import { api, OperationView, Permission, PlanView, ProjectSummary, windowApi, Work } from "./api";
import { Field, money, Notice, OperationLog, useOperation } from "./components";
import { TestBrowser } from "./TestBrowser";
import { ToolsWarning } from "./Setup";

export const PROJECT_STEPS = ["Plan", "Generate", "Accept", "Run", "CI", "Dashboard"];

type StepProps = { projectId: string; summary: ProjectSummary; refresh: () => void; next: () => void };

// --- Plan -----------------------------------------------------------------------------------

export function PlanStep({ projectId, refresh, next }: StepProps) {
  const [view, setView] = useState<PlanView | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(() => api.plan(projectId).then(setView).catch((e) => setError(e.message)), [projectId]);
  const operation = useOperation(projectId, "plan", () => { load(); refresh(); });
  useEffect(() => { load(); }, [load]);

  const toggle = async (id: string, status: string) => {
    try {
      await api.setScenario(projectId, id, status === "excluded" ? "planned" : "excluded");
      await load();
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const counts = useMemo(() => {
    const all = view?.tags.flatMap((t) => t.endpoints.flatMap((e) => e.scenarios)) ?? [];
    return { total: all.length, excluded: all.filter((s) => s.status === "excluded").length,
             agent: all.filter((s) => s.origin === "agent").length };
  }, [view]);

  return (
    <div className="step">
      <h2>Plan the tests</h2>
      <p className="muted">
        Scenarios derived from the spec are already planned. The AI adds scenarios the spec implies, finds which
        endpoints depend on others, and proposes which role may call what. Then review: drop scenarios you don't want.
      </p>
      <div className="row">
        <button onClick={() => operation.start({ agent: true })} disabled={operation.running}>
          {counts.agent ? "Plan again with AI (new and changed endpoints)" : "Plan with AI"}
        </button>
        <span className="muted">{counts.total} scenarios · {counts.agent} from AI · {counts.excluded} excluded</span>
      </div>
      {operation.error && <Notice kind="error">{operation.error}</Notice>}
      <OperationLog op={operation.op} events={operation.events} onCancel={operation.cancel} />
      {error && <Notice kind="error">{error}</Notice>}
      {view && view.roles.length > 0 && view.permissions.length > 0 && (
        <PermissionMatrix projectId={projectId} view={view} onSaved={load} disabled={operation.running} />
      )}
      {view?.tags.map((group) => (
        <details key={group.tag} className="group">
          <summary>
            <strong>{group.tag}</strong>{" "}
            <span className="muted">{group.endpoints.length} endpoints · {group.endpoints.reduce(
              (n, e) => n + e.scenarios.filter((s) => s.status !== "excluded").length, 0)} scenarios</span>
          </summary>
          {group.endpoints.map((endpoint) => (
            <div key={endpoint.key} className="endpoint">
              <div className="endpoint-key"><code>{endpoint.key}</code> <span className="muted">{endpoint.summary}</span></div>
              <table className="scenarios">
                <tbody>
                  {endpoint.scenarios.map((s) => (
                    <tr key={s.id} className={s.status === "excluded" ? "excluded" : ""}>
                      <td>
                        <input type="checkbox" checked={s.status !== "excluded"}
                               disabled={!["planned", "excluded"].includes(s.status) || operation.running}
                               title={s.status === "implemented" ? "Already implemented" : "Include this scenario"}
                               onChange={() => toggle(s.id, s.status)} />
                      </td>
                      <td className="muted">{s.id}</td>
                      <td><span className={`type type-${s.type}`}>{s.type}</span></td>
                      <td>{s.intent || s.target}</td>
                      <td className="status-code">→ {s.expected_status}{s.assumed ? "?" : ""}</td>
                      <td className="muted">{s.origin === "agent" ? "AI" : ""} {s.status === "implemented" ? "✓ implemented" : ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ))}
        </details>
      ))}
      <div className="nav"><span className="grow" /><button onClick={next}>Next: generate</button></div>
    </div>
  );
}

function PermissionMatrix({ projectId, view, onSaved, disabled }: {
  projectId: string; view: PlanView; onSaved: () => void; disabled: boolean;
}) {
  const cells = useMemo(() => {
    const map = new Map<string, Permission>();
    view.permissions.forEach((p) => map.set(`${p.role}|${p.endpoint_key}`, p));
    return map;
  }, [view]);
  const [changes, setChanges] = useState<Record<string, boolean>>({});
  const [message, setMessage] = useState("");
  const endpoints = [...new Set(view.permissions.map((p) => p.endpoint_key))].sort();
  const unconfirmed = view.permissions.filter((p) => !p.confirmed).length;

  const value = (role: string, endpoint: string) => {
    const key = `${role}|${endpoint}`;
    return key in changes ? changes[key] : cells.get(key)?.allowed;
  };
  const save = async (all: boolean) => {
    const decided = endpoints.flatMap((endpoint) => view.roles.flatMap((role) => {
      const key = `${role}|${endpoint}`;
      const cell = cells.get(key);
      if (key in changes) return [{ role, endpoint, allowed: changes[key] }];
      if (all && cell && !cell.confirmed) return [{ role, endpoint, allowed: cell.allowed }];
      return [];
    }));
    try {
      const result = await api.confirmPermissions(projectId, decided);
      setChanges({});
      setMessage(`${result.confirmed} decisions saved; ${result.added} auth scenarios added, ${result.retired} retired.`);
      onSaved();
    } catch (e) {
      setMessage((e as Error).message);
    }
  };

  return (
    <details className="group" open={unconfirmed > 0}>
      <summary><strong>Who may call what</strong> <span className="muted">{unconfirmed} proposed by the AI, not yet confirmed</span></summary>
      <p className="muted">Click a cell to switch it. Confirmed decisions become tests that the role is allowed or refused.</p>
      <div className="matrix-wrap">
        <table className="matrix">
          <thead><tr><th>Endpoint</th>{view.roles.map((r) => <th key={r}>{r}</th>)}</tr></thead>
          <tbody>
            {endpoints.map((endpoint) => (
              <tr key={endpoint}>
                <td><code>{endpoint}</code></td>
                {view.roles.map((role) => {
                  const cell = cells.get(`${role}|${endpoint}`);
                  const allowed = value(role, endpoint);
                  const changed = `${role}|${endpoint}` in changes;
                  return (
                    <td key={role}>
                      {allowed === undefined ? <span className="muted">–</span> : (
                        <button className={`cell ${allowed ? "allow" : "forbid"} ${cell?.confirmed || changed ? "confirmed" : "proposed"}`}
                                title={cell?.reason} disabled={disabled}
                                onClick={() => setChanges({ ...changes, [`${role}|${endpoint}`]: !allowed })}>
                          {allowed ? "allowed" : "forbidden"}{cell?.confirmed || changed ? "" : "?"}
                        </button>
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="row">
        <button onClick={() => save(true)} disabled={disabled}>Confirm all shown</button>
        <button className="secondary" onClick={() => save(false)} disabled={disabled || !Object.keys(changes).length}>
          Save my changes only
        </button>
        {message && <span className="muted">{message}</span>}
      </div>
    </details>
  );
}

// --- Generate ---------------------------------------------------------------------------------------

export function GenerateStep({ projectId, summary, refresh, next }: StepProps) {
  const [selected, setSelected] = useState<string[] | null>(null);
  const operation = useOperation(projectId, "generate", refresh);
  const pending = summary.report.coverage.filter((c) => c.implemented < c.scenarios);
  const chosen = selected ?? pending.map((c) => c.tag);
  const result = operation.op?.status === "done" ? operation.op.result : null;

  return (
    <div className="step">
      <h2>Generate the tests</h2>
      <ToolsWarning />
      <p className="muted">
        One AI session per group writes Java tests (TestNG + RestAssured), compiles them, and commits each group on a
        new branch. Cancelling keeps the groups that finished.
      </p>
      {pending.length === 0 ? <Notice kind="ok">Every planned scenario is implemented.</Notice> : (
        <div className="chips">
          {pending.map((c) => (
            <label key={c.tag} className="chip check">
              <input type="checkbox" checked={chosen.includes(c.tag)} disabled={operation.running}
                     onChange={(e) => setSelected(e.target.checked ? [...chosen, c.tag] : chosen.filter((t) => t !== c.tag))} />
              {c.tag} <span className="muted">{c.scenarios - c.implemented} to write</span>
            </label>
          ))}
        </div>
      )}
      <div className="row">
        <button disabled={operation.running || chosen.length === 0}
                onClick={() => operation.start({ tags: chosen.length === pending.length ? null : chosen })}>
          Generate {chosen.length} group{chosen.length === 1 ? "" : "s"}
        </button>
      </div>
      {operation.error && <Notice kind="error">{operation.error}</Notice>}
      <OperationLog op={operation.op} events={operation.events} onCancel={operation.cancel} />
      {result && (
        <table className="results">
          <thead><tr><th>Group</th><th>Result</th><th>Scenarios</th><th>Skipped</th><th>Cost</th></tr></thead>
          <tbody>
            {result.tags.map((t: any) => (
              <tr key={t.tag}>
                <td>{t.tag}</td>
                <td className={t.status === "ok" ? "good" : "bad"}>{t.status}{t.reason ? `: ${t.reason}` : ""}</td>
                <td>{t.implemented.length}</td>
                <td title={Object.entries(t.skipped).map(([k, v]) => `${k}: ${v}`).join("\n")}>{Object.keys(t.skipped).length}</td>
                <td>{money(t.cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div className="nav"><span className="grow" /><button onClick={next}>Next: review and accept</button></div>
    </div>
  );
}

// --- Accept --------------------------------------------------------------------------------------------

export function AcceptStep({ projectId, refresh, next }: StepProps) {
  const [work, setWork] = useState<Work | null>(null);
  const [message, setMessage] = useState<{ kind: "ok" | "error"; text: string } | null>(null);
  const load = useCallback(() => api.work(projectId).then(setWork).catch((e) => setMessage({ kind: "error", text: e.message })),
                           [projectId]);
  useEffect(() => { load(); }, [load]);

  const accept = async () => {
    try {
      const result = await api.accept(projectId);
      setMessage({ kind: "ok", text: `${result.commits} commits merged into ${result.merged_into}.` });
      load();
      refresh();
    } catch (e) {
      setMessage({ kind: "error", text: (e as Error).message });
    }
  };

  return (
    <div className="step">
      <h2>Review and accept</h2>
      <p className="muted">
        Everything SpecStrike writes lands on its own branch (gen/…, fix/…, ci/…). Look at the code in your IDE,
        then accept it into the project's branch.
      </p>
      {message && <Notice kind={message.kind}>{message.text}</Notice>}
      {work && !work.pending && <Notice>Nothing waits for acceptance; the project is on {work.branch || "its branch"}.</Notice>}
      {work?.pending && (
        <div className="card">
          <p>Branch <code>{work.branch}</code> → <code>{work.base}</code> · folder <code>{work.path}</code></p>
          <h4>Commits</h4>
          <ul>{work.commits.map((c) => <li key={c.sha}><code>{c.sha}</code> {c.subject}</li>)}</ul>
          <h4>Files ({work.files.length})</h4>
          <table className="files">
            <tbody>
              {work.files.map((f) => (
                <tr key={f.path}><td><code>{f.path}</code></td><td className="good">+{f.added}</td><td className="bad">-{f.removed}</td></tr>
              ))}
            </tbody>
          </table>
          <button onClick={accept}>Accept into {work.base}</button>
        </div>
      )}
      <div className="nav"><span className="grow" /><button onClick={next}>Next: run</button></div>
    </div>
  );
}

// --- Run -------------------------------------------------------------------------------------------------

const CLASS_HELP: Record<string, string> = {
  "api-bug": "the API breaks its own spec",
  "spec-mismatch": "the spec is wrong or vague; the API may be right",
  "test-bug": "the test is wrong",
  flaky: "passed on a rerun",
  environment: "the environment failed (network, timeouts)",
  blocked: "a setup step failed, so the test could not run",
};

export function RunStep({ projectId, summary, refresh, next }: StepProps) {
  const [env, setEnv] = useState(summary.settings.env);
  const [fix, setFix] = useState(true);
  const [logAll, setLogAll] = useState(false);
  const operation = useOperation(projectId, "run", refresh);
  const result = operation.op?.status === "done" ? operation.op.result : null;
  const byClass = useMemo(() => {
    const groups: Record<string, [string, string][]> = {};
    if (result) Object.entries(result.diagnoses as Record<string, [string, string]>).forEach(([id, [cls, why]]) =>
      (groups[cls] ??= []).push([id, why]));
    return groups;
  }, [result]);

  return (
    <div className="step">
      <h2>Run the tests</h2>
      <ToolsWarning />
      <p className="muted">
        Runs the whole suite with Maven, reruns failures to tell flaky from consistent, and has the AI diagnose each
        consistent failure: a bug in the API, in the spec, or in the test. Test bugs can be fixed on a fix/ branch.
      </p>
      <div className="row">
        <Field label="Environment"><input value={env} onChange={(e) => setEnv(e.target.value)} /></Field>
        <label className="check"><input type="checkbox" checked={fix} onChange={(e) => setFix(e.target.checked)} />
          Let the AI fix test bugs</label>
        <label className="check" title="Prints every request and response (headers and bodies) into the run log. Slower, and the log holds your test credentials.">
          <input type="checkbox" checked={logAll} onChange={(e) => setLogAll(e.target.checked)} />
          Log every request and response</label>
        <button onClick={() => operation.start({ env, fix, log_all: logAll })} disabled={operation.running}>Run</button>
      </div>
      {operation.error && <Notice kind="error">{operation.error}</Notice>}
      <OperationLog op={operation.op} events={operation.events} onCancel={operation.cancel} />
      {result && (
        <div className="card">
          <h3>{result.passed} of {result.total} passed <span className="muted">· diagnosis {money(result.cost_usd)}</span></h3>
          {result.log && (
            <div className="row">
              <span className="muted grow">Maven output{operation.op?.options?.log_all ? " with every request and response" : ""}: <code>{result.log}</code></span>
              {windowApi() && <button className="secondary small" onClick={() => windowApi()?.open_log(result.log)}>Open log</button>}
            </div>
          )}
          {Object.entries(byClass).map(([cls, items]) => (
            <details key={cls} open={cls === "api-bug"}>
              <summary><span className={`class class-${cls}`}>{cls}</span> {items.length} <span className="muted">— {CLASS_HELP[cls] ?? ""}</span></summary>
              <ul>{items.map(([id, why]) => <li key={id}><code>{id}</code> {why}</li>)}</ul>
            </details>
          ))}
          {result.fix?.branch && (
            <Notice kind="ok">Fixes are on <code>{result.fix.branch}</code>; review them in the Accept step.</Notice>
          )}
          {result.fix?.skipped && <Notice>{result.fix.skipped}</Notice>}
        </div>
      )}
      <div className="nav"><span className="grow" /><button onClick={next}>Next: CI</button></div>
    </div>
  );
}

// --- CI --------------------------------------------------------------------------------------------------

const TARGETS: [string, string][] = [["docker", "Dockerfile"], ["jenkins", "Jenkinsfile"],
                                     ["github", "GitHub Actions"], ["gitlab", "GitLab CI"]];

export function CiStep({ projectId, summary, refresh, next }: StepProps) {
  const [targets, setTargets] = useState(["docker", "jenkins", "github"]);
  const [env, setEnv] = useState(summary.settings.env);
  const [force, setForce] = useState(false);
  const operation = useOperation(projectId, "ci", refresh);
  const result = operation.op?.status === "done" ? operation.op.result : null;

  return (
    <div className="step">
      <h2>Run in CI</h2>
      <p className="muted">Writes CI files into the project on a ci/ branch. Every <code>{"${NAME}"}</code> in the credentials becomes a CI secret.</p>
      <div className="chips">
        {TARGETS.map(([key, label]) => (
          <label key={key} className="chip check">
            <input type="checkbox" checked={targets.includes(key)}
                   onChange={(e) => setTargets(e.target.checked ? [...targets, key] : targets.filter((t) => t !== key))} />
            {label}
          </label>
        ))}
      </div>
      <div className="row">
        <Field label="Default environment"><input value={env} onChange={(e) => setEnv(e.target.value)} /></Field>
        <label className="check"><input type="checkbox" checked={force} onChange={(e) => setForce(e.target.checked)} />
          Replace CI files that exist</label>
        <button onClick={() => operation.start({ targets, env, force })} disabled={operation.running || !targets.length}>
          Write CI files
        </button>
      </div>
      {operation.error && <Notice kind="error">{operation.error}</Notice>}
      <OperationLog op={operation.op} events={operation.events} onCancel={operation.cancel} />
      {result && (
        <div className="card">
          {result.branch ? <p>Written on <code>{result.branch}</code>: {result.written.join(", ")}</p> : <p>Nothing new to write.</p>}
          {result.kept.length > 0 && <p className="muted">Kept (already there): {result.kept.join(", ")}</p>}
          {result.secrets.length > 0 && <p>Create these secrets in your CI system: {result.secrets.map((s: string) => <code key={s}>{s} </code>)}</p>}
          <p className="muted">CI.md in the project explains each file. Accept the branch in the Accept step.</p>
        </div>
      )}
      <div className="nav"><span className="grow" /><button onClick={next}>Next: dashboard</button></div>
    </div>
  );
}

// --- Dashboard ------------------------------------------------------------------------------------------

const DRIFT_WORDS: Record<string, string> = {
  new: "new endpoints without tests", stale: "endpoints changed since their tests were written",
  removed: "endpoints removed from the spec",
};

function pct(part: number, whole: number) {
  return whole ? `${Math.round((100 * part) / whole)}%` : "–";
}

export function Dashboard({ projectId, summary }: StepProps) {
  const { report } = summary;
  const run = report.run;
  return (
    <div className="step">
      <h2>{summary.name}</h2>
      <div className="tiles">
        <div className="tile"><span className="tile-value">{pct(report.total.implemented, report.total.scenarios)}</span>
          <span className="tile-label">scenarios automated ({report.total.implemented} of {report.total.scenarios})</span></div>
        <div className="tile"><span className="tile-value">{pct(report.total.automated, report.total.endpoints)}</span>
          <span className="tile-label">endpoints covered ({report.total.automated} of {report.total.endpoints})</span></div>
        <div className="tile"><span className="tile-value">{run ? pct(run.passed, run.total) : "–"}</span>
          <span className="tile-label">{run ? `passing in run ${run.id} (${run.passed} of ${run.total})` : "no run yet"}</span></div>
        <div className="tile"><span className="tile-value">{run ? (run.failures["api-bug"]?.length ?? 0) : "–"}</span>
          <span className="tile-label">API bugs found</span></div>
      </div>
      <AiCost usage={summary.ai_usage ?? {}} />
      <h3>Coverage by group</h3>
      <table className="results">
        <thead><tr><th>Group</th><th>Endpoints covered</th><th>Scenarios automated</th><th /></tr></thead>
        <tbody>
          {report.coverage.map((c) => (
            <tr key={c.tag}>
              <td>{c.tag}</td>
              <td>{c.automated} / {c.endpoints}</td>
              <td>{c.implemented} / {c.scenarios}</td>
              <td className="bar-cell"><div className="bar"><div style={{ width: pct(c.implemented, c.scenarios) }} /></div></td>
            </tr>
          ))}
        </tbody>
      </table>
      {report.total.implemented > 0 && Object.values(report.drift).some((v) => v.length) && (
        <Notice kind="warn">The spec changed since the tests were generated: {Object.entries(report.drift)
          .filter(([, v]) => v.length).map(([k, v]) => `${v.length} ${DRIFT_WORDS[k] ?? k}`).join(", ")}.
          Run Plan and Generate again.</Notice>
      )}
      <TestBrowser projectId={projectId} />
      <p className="muted">Spec: {summary.settings.spec} · environment {summary.settings.env} · tests in <code>{summary.settings.project}</code></p>
    </div>
  );
}

export type { OperationView };

const COST_STEPS: [string, string][] = [["plan", "Planning"], ["generate", "Writing tests"], ["diagnose", "Diagnosing failures"],
                                         ["fix", "Fixing tests"]];

function AiCost({ usage }: { usage: Record<string, number> }) {
  const total = Object.values(usage).reduce((a, b) => a + b, 0);
  if (!total) return null;
  return (
    <>
      <h3>AI cost so far <span className="muted">· {money(total)}</span></h3>
      <table className="results">
        <tbody>
          {COST_STEPS.filter(([key]) => usage[key]).map(([key, label]) => (
            <tr key={key}><td>{label}</td><td>{money(usage[key])}</td>
              <td className="bar-cell"><div className="bar"><div style={{ width: `${(100 * usage[key]) / total}%` }} /></div></td></tr>
          ))}
        </tbody>
      </table>
      <p className="muted">At Anthropic API prices. With a Claude Code subscription you pay no extra, but the same work
        counts against your plan's usage limits.</p>
    </>
  );
}
