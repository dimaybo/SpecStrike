import { useCallback, useEffect, useState } from "react";
import { About, api, follow, ProgressEvent, Toolchain } from "./api";
import { Notice } from "./components";

const LABELS: Record<string, string> = { java: "Java 17+", maven: "Maven", git: "Git" };

function describe(event: ProgressEvent): string {
  const d = event.data;
  switch (event.kind) {
    case "tool_started": return `${LABELS[d.tool] ?? d.tool}: finding the latest release…`;
    case "tool_downloading": return `${LABELS[d.tool] ?? d.tool}: downloading ${d.url}`;
    case "tool_finished": return `${LABELS[d.tool] ?? d.tool}: ready (${d.path})`;
    case "finished": return d.status === "failed" ? `Failed: ${d.error}` : "Done";
    default: return event.kind;
  }
}

function listed(names: string[]): string {
  return names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** Whether Java, Maven and Git are there; generating and running tests needs all three. */
export function useToolchain() {
  const [toolchain, setToolchain] = useState<Toolchain | null>(null);
  const refresh = useCallback(() => api.toolchain().then(setToolchain).catch(() => {}), []);
  useEffect(() => { refresh(); }, [refresh]);
  return { toolchain, refresh };
}

export function SetupCard() {
  const { toolchain, refresh } = useToolchain();
  const [events, setEvents] = useState<ProgressEvent[]>([]);
  const [running, setRunning] = useState(false);

  const install = async () => {
    setEvents([]);
    setRunning(true);
    const op = await api.installTools();
    follow(op.id, 0, (event) => {
      setEvents((previous) => [...previous, event]);
      if (event.kind === "finished") {
        setRunning(false);
        refresh();
      }
    });
  };
  useEffect(() => {
    if (toolchain?.installing && !running) {
      setRunning(true);
      follow(toolchain.installing, 0, (event) => {
        setEvents((previous) => [...previous, event]);
        if (event.kind === "finished") { setRunning(false); refresh(); }
      });
    }
  }, [toolchain?.installing]);  // eslint-disable-line react-hooks/exhaustive-deps

  if (!toolchain || (toolchain.ready && events.length === 0)) return null;
  const missing = Object.values(toolchain.tools).filter((t) => t.source === "missing");
  return (
    <div className="card setup">
      <h3>{toolchain.ready ? "Setup complete" : "One-time setup"}</h3>
      {!toolchain.ready && (
        <>
          <p>The generated tests are Java projects. To build and run them SpecStrike needs Java 17+, Maven and Git;
            this computer is missing {listed(missing.map((t) => LABELS[t.name] ?? t.name))}.</p>
          <p className="muted">It can download them for you (about 250 MB, only what is missing): Eclipse Temurin JDK 17,
            Apache Maven and MinGit, each checked against its publisher's checksum, into your user folder. Nothing is
            installed system-wide.</p>
          {missing.filter((t) => t.problem).map((t) => <Notice key={t.name} kind="warn">{t.problem}</Notice>)}
          <div className="row">
            <button onClick={install} disabled={running}>{running ? "Downloading…" : "Download and set up"}</button>
            <span className="muted">Or install them yourself and restart SpecStrike.</span>
          </div>
        </>
      )}
      {events.length > 0 && (
        <div className="oplog"><div className="oplog-lines">
          {events.map((e) => <div key={e.seq} className="oplog-line">{describe(e)}</div>)}
          {running && <div className="oplog-line muted">working…</div>}
        </div></div>
      )}
    </div>
  );
}

export function ToolsWarning() {
  const { toolchain } = useToolchain();
  if (!toolchain || toolchain.ready) return null;
  return <Notice kind="warn">Java, Maven or Git is missing. Finish the one-time setup on the Home screen first.</Notice>;
}

export function VersionBadge() {
  const [about, setAbout] = useState<About | null>(null);
  useEffect(() => { api.about().then(setAbout).catch(() => {}); }, []);
  if (!about) return null;
  return (
    <span className="version">
      v{about.version}
      {about.update.newer && about.update.url && (
        <a className="update" href={about.update.url} target="_blank" rel="noreferrer">
          {about.update.latest} is available
        </a>
      )}
    </span>
  );
}
