import { useEffect, useMemo, useState } from "react";
import { api, Exchange, TestDetail, TestList, TestRow } from "./api";
import { Notice } from "./components";

const FAILING = new Set(["api-bug", "spec-mismatch", "test-bug", "environment", "blocked", "fail", "undiagnosed"]);
const OUTCOME_ORDER = ["api-bug", "spec-mismatch", "test-bug", "flaky", "environment", "blocked", "fail", "undiagnosed",
                       "pass", "not-run"];

async function copy(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const area = document.createElement("textarea");
    area.value = text;
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  }
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [state, setState] = useState<"" | "copied" | "failed">("");
  return (
    <button className="secondary small" onClick={async () => {
      setState((await copy(text)) ? "copied" : "failed");
      setTimeout(() => setState(""), 1500);
    }}>{state === "copied" ? "Copied" : state === "failed" ? "Copy failed" : label}</button>
  );
}

export function TestBrowser({ projectId }: { projectId: string }) {
  const [list, setList] = useState<TestList | null>(null);
  const [filter, setFilter] = useState("all");
  const [tag, setTag] = useState("");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<TestRow | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    api.tests(projectId).then(setList).catch((e) => setError(e.message));
  }, [projectId]);

  const counts = useMemo(() => {
    const c: Record<string, number> = {};
    list?.tests.forEach((t) => (c[t.outcome] = (c[t.outcome] ?? 0) + 1));
    return c;
  }, [list]);
  const tags = useMemo(() => [...new Set(list?.tests.map((t) => t.tag))].sort(), [list]);
  const shown = (list?.tests ?? []).filter((t) =>
    (filter === "all" || (filter === "failing" ? FAILING.has(t.outcome) : t.outcome === filter)) &&
    (!tag || t.tag === tag) &&
    (!query || `${t.scenario_id} ${t.endpoint} ${t.intent} ${t.test}`.toLowerCase().includes(query.toLowerCase())));

  if (error) return <Notice kind="error">{error}</Notice>;
  if (!list) return null;
  if (list.tests.length === 0) return <Notice>No tests yet: generate them, then run them, to browse them here.</Notice>;

  const failing = list.tests.filter((t) => FAILING.has(t.outcome)).length;
  return (
    <div className="browser">
      <div className="row">
        <h3 className="grow">Tests {list.run && <span className="muted">· run {list.run.id}, {new Date(list.run.started_at).toLocaleString()}</span>}</h3>
      </div>
      <div className="chips">
        {[["all", list.tests.length] as const, ["failing", failing] as const,
          ...OUTCOME_ORDER.filter((o) => counts[o]).map((o) => [o, counts[o]] as const)].map(([name, n]) => (
          <button key={name} className={`chip filter ${filter === name ? "active" : ""} outcome-${name}`}
                  onClick={() => setFilter(name)}>{name} {n}</button>
        ))}
      </div>
      <div className="row">
        <select value={tag} onChange={(e) => setTag(e.target.value)}>
          <option value="">All groups</option>
          {tags.map((t) => <option key={t}>{t}</option>)}
        </select>
        <input className="grow" placeholder="Search scenario, endpoint, intent or test" value={query}
               onChange={(e) => setQuery(e.target.value)} />
      </div>
      <div className="browser-body">
        <div className="browser-list">
          {shown.map((t) => (
            <button key={t.key ?? t.scenario_id} className={`testrow ${selected === t ? "selected" : ""}`}
                    onClick={() => setSelected(t)}>
              <span className={`outcome outcome-${t.outcome}`}>{t.outcome}</span>
              <span className="testrow-main">
                <span><code>{t.endpoint}</code> <span className="muted">{t.scenario_id}</span></span>
                <span className="testrow-intent">{t.intent || t.test}</span>
              </span>
            </button>
          ))}
          {shown.length === 0 && <p className="muted">No test matches.</p>}
        </div>
        <div className="browser-detail">
          {selected ? <Detail projectId={projectId} row={selected} key={selected.key ?? selected.scenario_id}
            /> : <p className="muted">Select a test to see its requests, result and code.</p>}
        </div>
      </div>
    </div>
  );
}

function Detail({ projectId, row }: { projectId: string; row: TestRow }) {
  const [reveal, setReveal] = useState(false);
  const [detail, setDetail] = useState<TestDetail | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    api.test(projectId, row, reveal).then(setDetail).catch((e) => setError(e.message));
  }, [projectId, row, reveal]);

  if (error) return <Notice kind="error">{error}</Notice>;
  if (!detail) return <p className="muted">Loading…</p>;
  return (
    <div className="detail">
      <div className="row">
        <span className={`outcome outcome-${detail.outcome}`}>{detail.outcome}</span>
        <strong className="grow">{detail.scenario_id} · {detail.type}</strong>
        <label className="check small"><input type="checkbox" checked={reveal} onChange={(e) => setReveal(e.target.checked)} />
          Show secrets</label>
        {detail.outcome !== "pass" && detail.outcome !== "not-run" &&
          <CopyButton text={detail.bug_report} label="Copy as bug report" />}
      </div>
      <p><code>{detail.endpoint}</code> {detail.intent} <span className="muted">· expects {detail.expected_status}</span></p>
      <p className="muted"><code>{detail.test}</code>{detail.invocation ? ` [${detail.invocation}]` : ""}
        {detail.attempts.length > 1 && ` · attempts: ${detail.attempts.join(", ")}`}</p>
      {detail.diagnosis && (
        <Notice kind={detail.diagnosis.class === "api-bug" ? "error" : "warn"}>
          <strong>{detail.diagnosis.class}:</strong> {detail.diagnosis.why}
        </Notice>
      )}
      {reveal && <Notice kind="warn">Secrets are shown. Copied commands and reports include them.</Notice>}
      {detail.outcome === "not-run" && <Notice>This test has not run yet.</Notice>}
      {detail.outcome !== "not-run" && !detail.recorded && (
        <Notice>No requests were recorded. Projects generated before the request recorder existed record none;
          regenerate the project's core files to get them.</Notice>
      )}
      {detail.setup.length > 0 && (
        <details>
          <summary className="muted">Setup requests of the class ({detail.setup.length})</summary>
          {detail.setup.map((e) => <ExchangeView key={e.seq} exchange={e} />)}
        </details>
      )}
      {detail.exchanges.map((e, i) => <ExchangeView key={e.seq} exchange={e} open={i === detail.exchanges.length - 1} />)}
      {detail.message && (
        <details open={detail.exchanges.length === 0}>
          <summary>Failure message</summary>
          <pre className="code">{detail.message}</pre>
        </details>
      )}
      {detail.source && (
        <details>
          <summary>Code <span className="muted">{detail.source.path}</span></summary>
          <pre className="code">{detail.source.code}</pre>
        </details>
      )}
    </div>
  );
}

function ExchangeView({ exchange, open = false }: { exchange: Exchange; open?: boolean }) {
  const ok = exchange.status !== undefined && exchange.status < 400;
  return (
    <details className="exchange" open={open}>
      <summary>
        <span className="method">{exchange.method}</span>
        <code className="url">{exchange.url}</code>
        <span className={ok ? "good" : "bad"}>{exchange.status ?? "no response"}</span>
        <span className="muted">{exchange.elapsed_ms} ms</span>
      </summary>
      <div className="row"><span className="grow" /><CopyButton text={exchange.curl} label="Copy cURL" /></div>
      {exchange.error && <Notice kind="error">{exchange.error}</Notice>}
      <div className="exchange-grid">
        <div>
          <h4>Request</h4>
          <Headers headers={exchange.request_headers} />
          {exchange.request_body && <pre className="code">{pretty(exchange.request_body)}</pre>}
          {exchange.request_form && <Headers headers={exchange.request_form} />}
          {exchange.request_multipart?.map((p) => <div key={p.name}><code>{p.name}</code> = {p.file ? `@${p.file}` : p.value}</div>)}
        </div>
        <div>
          <h4>Response</h4>
          {exchange.response_headers && <Headers headers={exchange.response_headers} />}
          {exchange.response_body && <pre className="code">{pretty(exchange.response_body)}</pre>}
        </div>
      </div>
    </details>
  );
}

function Headers({ headers }: { headers: [string, string][] }) {
  return (
    <table className="headers">
      <tbody>{headers.map(([name, value], i) => <tr key={i}><td>{name}</td><td><code>{value}</code></td></tr>)}</tbody>
    </table>
  );
}

function pretty(body: string): string {
  try {
    return JSON.stringify(JSON.parse(body), null, 2);
  } catch {
    return body;
  }
}
