import { ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { api, follow, OperationView, ProgressEvent, windowApi } from "./api";

export function Notice({ kind = "info", children }: { kind?: "info" | "warn" | "error" | "ok"; children: ReactNode }) {
  const body = useRef<HTMLDivElement>(null);
  if (kind !== "error") return <div className={`notice notice-${kind}`}>{children}</div>;
  return (
    <div className={`notice notice-${kind} notice-copyable`}>
      <div ref={body}>{children}</div>
      <CopyButton label="Copy" text={() => body.current?.innerText ?? ""} />
    </div>
  );
}

export async function copy(text: string): Promise<boolean> {
  try {
    const native = windowApi();
    if (native && (await native.copy(text))) return true;
  } catch {
    // fall through to the browser clipboard
  }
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

export function CopyButton({ text, label }: { text: string | (() => string); label: string }) {
  const [state, setState] = useState<"" | "copied" | "failed">("");
  return (
    <button className="secondary small" onClick={async () => {
      setState((await copy(typeof text === "function" ? text() : text)) ? "copied" : "failed");
      setTimeout(() => setState(""), 1500);
    }}>{state === "copied" ? "Copied" : state === "failed" ? "Copy failed" : label}</button>
  );
}


export function Field({ label, hint, children }: { label: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </label>
  );
}

export function money(usd: number | undefined): string {
  return usd === undefined ? "" : `$${usd.toFixed(2)}`;
}

/** One line per event, in words a person reads. */
export function describe(event: ProgressEvent): string {
  const d = event.data;
  switch (event.kind) {
    case "tag_started":
      return `${d.step}: ${d.tag}${d.endpoints ? ` (${d.endpoints} endpoints)` : ""}${d.cases ? ` (${d.cases} failures)` : ""}…`;
    case "tag_finished":
      if (d.step === "plan") return `plan: ${d.tag} +${d.added} scenarios ${money(d.cost_usd)}${d.error ? ` (${d.error})` : ""}`;
      if (d.step === "generate")
        return `generate: ${d.tag} ${d.status}, ${d.implemented} scenarios ${money(d.cost_usd)}${d.reason ? ` (${d.reason})` : ""}`;
      if (d.step === "fix") return `fix: ${d.tag} fixed ${d.fixed} of ${d.cases} ${money(d.cost_usd)}`;
      return `${d.step}: ${d.tag} done ${money(d.cost_usd)}`;
    case "tag_discarded":
      return `${d.step}: ${d.tag} discarded (cancelled before it finished)`;
    case "tests_started":
      return "Running the whole suite…";
    case "tests_finished":
      return `${d.passed} of ${d.total} tests passed`;
    case "rerun_started":
      return `Rerunning ${d.tests} failing tests (attempt ${d.attempt} of ${d.of}) to tell flaky from consistent`;
    case "diagnosed":
      return "Diagnosed: " + Object.entries(d.classes as Record<string, number>).map(([c, n]) => `${n} ${c}`).join(", ");
    case "cancel_requested":
      return "Cancelling: stops at the next safe point; finished work is kept";
    case "finished":
      return d.status === "failed" ? `Failed: ${d.error}` : `Finished: ${d.status}`;
    default:
      return `${event.kind} ${JSON.stringify(d)}`;
  }
}

/** Start or reattach to an operation of a project, and follow its events. */
export function useOperation(projectId: string, kind: string, onDone?: (op: OperationView) => void) {
  const [op, setOp] = useState<OperationView | null>(null);
  const [events, setEvents] = useState<ProgressEvent[]>([]);
  const [error, setError] = useState("");
  const stop = useRef<() => void>(() => {});
  const done = useRef(onDone);
  done.current = onDone;

  const attach = useCallback((view: OperationView) => {
    stop.current();
    setOp(view);
    setEvents([]);
    stop.current = follow(view.id, 0, (event) => {
      setEvents((previous) => [...previous, event]);
      if (event.kind === "finished") {
        api.operation(view.id).then((final) => {
          setOp(final);
          done.current?.(final);
        });
      }
    });
  }, []);

  useEffect(() => {
    // An operation of this kind may still be running from before (the app was closed or the step left).
    api.summary(projectId).then((summary) => {
      const latest = summary.operations.filter((o) => o.kind === kind).sort((a, b) => b.started_at - a.started_at)[0];
      if (latest?.status === "running") attach(latest);
      else if (latest) setOp(latest);
    }).catch(() => {});
    return () => stop.current();
  }, [projectId, kind, attach]);

  const start = async (options: Record<string, unknown> = {}) => {
    setError("");
    try {
      attach(await api.start(projectId, kind, options));
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const cancel = () => op && api.cancel(op.id);
  return { op, events, error, start, cancel, running: op?.status === "running" };
}

export function OperationLog({ op, events, onCancel }: {
  op: OperationView | null; events: ProgressEvent[]; onCancel: () => void;
}) {
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => {
    end.current?.scrollIntoView({ block: "nearest" });  // braces: newer browsers return a promise, not a cleanup
  }, [events.length]);
  if (!op) return null;
  const running = op.status === "running";
  const cost = events.reduce((sum, e) => sum + (e.kind === "tag_finished" ? Number(e.data.cost_usd ?? 0) : 0), 0);
  return (
    <div className="oplog">
      <div className="oplog-head">
        <span className={`badge badge-${op.status}`}>{running ? "running" : op.status}</span>
        <span>{op.kind}</span>
        {cost > 0 && <span className="muted">AI cost so far {money(cost)}</span>}
        {running && <button className="secondary" onClick={onCancel}>Cancel</button>}
      </div>
      <div className="oplog-lines">
        {events.filter((e) => e.kind !== "finished" || op.status === "failed").map((e) => (
          <div key={e.seq} className={`oplog-line kind-${e.kind}`}>{describe(e)}</div>
        ))}
        {running && <div className="oplog-line muted">working…</div>}
        <div ref={end} />
      </div>
      {op.status === "failed" && <Notice kind="error">{op.error}</Notice>}
    </div>
  );
}

/** Opens a native file or folder picker; a failure is shown instead of the click doing nothing. */
export async function pick(open: () => Promise<string | null> | undefined,
                           onError: (message: string) => void): Promise<string | null> {
  try {
    return (await open()) ?? null;
  } catch (error) {
    onError(`The file picker failed: ${error instanceof Error ? error.message : String(error)}`);
    return null;
  }
}
