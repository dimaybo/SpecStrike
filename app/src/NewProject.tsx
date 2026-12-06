import { useEffect, useState } from "react";
import { api, AuthScheme, Project, RolesDocument, SpecPreview, windowApi } from "./api";
import { Field, Notice, pick } from "./components";

export const NEW_STEPS = ["Spec", "Project", "Environment", "Auth & roles", "AI"];

type CredentialKind = "apikey" | "token" | "userpass";
interface RoleRow { name: string; apikey: string; token: string; username: string; password: string; rules: string }

const emptyRole = (name: string): RoleRow => ({ name, apikey: "", token: "", username: "", password: "", rules: "" });
const NON_PRODUCTION = /localhost|127\.0\.0\.1|\bqa\b|qa[.-]|test|stag|dev|sandbox|demo|local|preprod|uat/i;

function slug(text: string): string {
  return text.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "api";
}

function credentialKind(scheme: AuthScheme | undefined, useLogin: boolean): CredentialKind {
  if (scheme?.type === "apiKey") return "apikey";
  if (scheme?.type === "bearer" && !useLogin) return "token";
  return "userpass";
}

export function NewProject({ step, setStep, onCreated }: {
  step: number; setStep: (step: number) => void; onCreated: (project: Project, messages: string[]) => void;
}) {
  // 1 Spec
  const [source, setSource] = useState("");
  const [preview, setPreview] = useState<SpecPreview | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  // 2 Project
  const [name, setName] = useState("");
  const [folder, setFolder] = useState("");
  // 3 Environment
  const [env, setEnv] = useState("qa");
  const [baseUrl, setBaseUrl] = useState("");
  // 4 Auth & roles
  const [useAuth, setUseAuth] = useState(true);
  const [schemeName, setSchemeName] = useState("");
  const [useLogin, setUseLogin] = useState(true);
  const [roles, setRoles] = useState<RoleRow[]>([emptyRole("user")]);
  const [defaultRole, setDefaultRole] = useState("user");
  const [verify, setVerify] = useState(true);
  // 5 AI
  const [provider, setProvider] = useState<"sdk" | "anthropic">("sdk");
  const [apiKey, setApiKey] = useState("");
  const [hasKey, setHasKey] = useState(false);
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    api.settings().then((s) => setProvider(s.provider)).catch(() => {});
    api.secrets().then((s) => setHasKey(!!s.anthropic)).catch(() => {});
  }, []);

  const supported = preview?.auth.filter((s) => s.supported) ?? [];
  const scheme = supported.find((s) => s.name === schemeName) ?? supported[0];
  const login = preview?.login_endpoints[0];
  const kind = credentialKind(scheme, useLogin && !!login);
  const authOn = useAuth && supported.length > 0;

  const load = async () => {
    setLoading(true);
    setError("");
    try {
      const loaded = await api.preview(source.trim());
      setPreview(loaded);
      setName(slug(loaded.title));
      setBaseUrl(loaded.base_url ?? "");
      setSchemeName(loaded.auth.find((s) => s.supported)?.name ?? "");
    } catch (e) {
      setPreview(null);
      setError((e as Error).message);
    } finally {
      setLoading(false);
    }
  };

  const browseSpec = async () => {
    const chosen = await pick(() => windowApi()?.pick_file(), setError);
    if (chosen) setSource(chosen);
  };
  const browseFolder = async () => {
    const chosen = await pick(() => windowApi()?.pick_folder(), setError);
    if (chosen) setFolder(chosen);
  };

  const roleProblems = (): string[] => {
    if (!authOn) return [];
    const problems: string[] = [];
    const names = roles.map((r) => r.name.trim());
    if (names.some((n) => !/^[A-Za-z][A-Za-z0-9_-]*$/.test(n))) problems.push("Role names start with a letter and use letters, digits, - or _.");
    if (new Set(names).size !== names.length) problems.push("Role names must be different.");
    for (const r of roles) {
      const missing = kind === "apikey" ? !r.apikey : kind === "token" ? !r.token : !r.username || !r.password;
      if (missing) problems.push(`Role ${r.name || "?"} needs ${kind === "apikey" ? "an API key" : kind === "token" ? "a token" : "a username and password"}.`);
      for (const rule of r.rules.split("\n").map((l) => l.trim()).filter(Boolean)) {
        if (!/^(allow|forbid)\s+\S+(\s+\S+)?$/i.test(rule)) problems.push(`Rule "${rule}" must read "allow|forbid METHOD path", e.g. "forbid DELETE *".`);
      }
    }
    return problems;
  };

  const canNext = [
    !!preview,
    /^[A-Za-z0-9][A-Za-z0-9 ._-]*$/.test(name),
    /^[a-z][a-z0-9-]*$/.test(env) && /^https?:\/\/\S+$/.test(baseUrl),
    roleProblems().length === 0,
    provider === "sdk" || hasKey || apiKey.trim().length > 0,
  ][step];

  const create = async () => {
    setCreating(true);
    setError("");
    try {
      await api.saveSettings({ provider });
      if (provider === "anthropic" && apiKey.trim()) {
        setHasKey(!!(await api.saveSecret("anthropic", apiKey.trim())).anthropic);
        setApiKey("");
      }
      const answers: Record<string, unknown> = { env, base_url: baseUrl.trim(), verify };
      let rolesDocument: RolesDocument | undefined;
      if (!authOn) {
        answers.auth = false;
      } else {
        answers.auth_scheme = scheme?.name;
        answers.login_endpoint = kind === "userpass" && scheme?.type === "bearer";
        rolesDocument = { default: defaultRole, roles: {}, permissions: {} };
        for (const r of roles) {
          rolesDocument.roles[r.name] = kind === "apikey" ? { apikey: r.apikey } : kind === "token" ? { token: r.token }
            : { username: r.username, password: r.password };
          const rules = r.rules.split("\n").map((l) => l.trim()).filter(Boolean);
          if (rules.length) rolesDocument.permissions![r.name] = rules;
        }
      }
      const created = await api.createProject({ name, spec: source.trim(), folder: folder || undefined, answers,
                                                roles: rolesDocument });
      onCreated(created, created.messages);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setCreating(false);
    }
  };

  const setRole = (index: number, change: Partial<RoleRow>) =>
    setRoles(roles.map((r, i) => (i === index ? { ...r, ...change } : r)));

  return (
    <div className="step">
      {step === 0 && (
        <>
          <h2>Which API do you want to test?</h2>
          <p className="muted">An OpenAPI 3 or Swagger 2 document: a URL, or a JSON/YAML file on your computer.</p>
          <div className="row">
            <input className="grow" placeholder="https://api.example.com/openapi.json or C:\specs\api.yaml"
                   value={source} onChange={(e) => setSource(e.target.value)}
                   onKeyDown={(e) => e.key === "Enter" && source.trim() && load()} />
            {windowApi() && <button className="secondary" onClick={browseSpec}>Browse…</button>}
            <button onClick={load} disabled={!source.trim() || loading}>{loading ? "Reading…" : "Load"}</button>
          </div>
          {error && <Notice kind="error">{error}</Notice>}
          {preview && (
            <div className="card">
              <h3>{preview.title} {preview.version && <span className="muted">v{preview.version}</span>}</h3>
              <p>{preview.endpoints} endpoints in {Object.keys(preview.tags).length} groups</p>
              <div className="chips">
                {Object.entries(preview.tags).map(([tag, count]) => <span key={tag} className="chip">{tag} · {count}</span>)}
              </div>
              <p>Auth: {preview.auth.length === 0 ? "none declared" : preview.auth.map((s) =>
                `${s.name} (${s.type}${s.supported ? "" : ", not supported yet"})`).join(", ")}</p>
            </div>
          )}
        </>
      )}

      {step === 1 && (
        <>
          <h2>Project</h2>
          <Field label="Name" hint="The project folder's name; the generated Maven project goes in its tests\ folder.">
            <input value={name} onChange={(e) => setName(e.target.value)} />
          </Field>
          <Field label="Folder (optional)" hint="Leave empty to use the default projects folder (~\SpecStrike\<name>).">
            <div className="row">
              <input className="grow" value={folder} onChange={(e) => setFolder(e.target.value)} />
              {windowApi() && <button className="secondary" onClick={browseFolder}>Browse…</button>}
            </div>
          </Field>
        </>
      )}

      {step === 2 && (
        <>
          <h2>Environment</h2>
          <Field label="Environment name" hint="e.g. qa, staging. You can add more environments later.">
            <input value={env} onChange={(e) => setEnv(e.target.value)} />
          </Field>
          <Field label="Base URL" hint="Where the tests send their requests.">
            <input value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} placeholder="https://qa.api.example.com" />
          </Field>
          {/^https?:\/\/\S+$/.test(baseUrl) && !NON_PRODUCTION.test(baseUrl) && (
            <Notice kind="warn">
              This looks like a production address. The tests create, change and delete data, and send invalid
              requests on purpose. Use a test environment unless you are sure.
            </Notice>
          )}
        </>
      )}

      {step === 3 && (
        <>
          <h2>Auth & roles</h2>
          {supported.length === 0 ? (
            <Notice>The spec declares no auth scheme SpecStrike supports (API key, basic, bearer), so tests run without credentials.</Notice>
          ) : (
            <>
              <label className="check">
                <input type="checkbox" checked={useAuth} onChange={(e) => setUseAuth(e.target.checked)} />
                Test with credentials ({supported.map((s) => s.type).join(" or ")})
              </label>
              {authOn && (
                <>
                  {supported.length > 1 && (
                    <Field label="Scheme">
                      <select value={scheme?.name} onChange={(e) => setSchemeName(e.target.value)}>
                        {supported.map((s) => <option key={s.name} value={s.name}>{s.name} ({s.type})</option>)}
                      </select>
                    </Field>
                  )}
                  {scheme?.type === "bearer" && login && (
                    <label className="check">
                      <input type="checkbox" checked={useLogin} onChange={(e) => setUseLogin(e.target.checked)} />
                      Get tokens by logging in with {login.method} {login.path} (otherwise: a fixed token per role)
                    </label>
                  )}
                  <p className="muted">
                    One account per role. Values are written to the project's credentials file; to keep a secret out
                    of git, write <code>{"${NAME}"}</code> and set the environment variable NAME (also in CI).
                  </p>
                  <table className="roles">
                    <thead>
                      <tr>
                        <th>Role</th>
                        {kind === "apikey" && <th>API key</th>}
                        {kind === "token" && <th>Token</th>}
                        {kind === "userpass" && <><th>Username</th><th>Password</th></>}
                        <th>Permission rules (optional)</th>
                        <th />
                      </tr>
                    </thead>
                    <tbody>
                      {roles.map((r, i) => (
                        <tr key={i}>
                          <td><input value={r.name} onChange={(e) => {
                            if (defaultRole === r.name) setDefaultRole(e.target.value);
                            setRole(i, { name: e.target.value });
                          }} /></td>
                          {kind === "apikey" && <td><input type="password" value={r.apikey} onChange={(e) => setRole(i, { apikey: e.target.value })} /></td>}
                          {kind === "token" && <td><input type="password" value={r.token} onChange={(e) => setRole(i, { token: e.target.value })} /></td>}
                          {kind === "userpass" && <>
                            <td><input value={r.username} onChange={(e) => setRole(i, { username: e.target.value })} /></td>
                            <td><input type="password" value={r.password} onChange={(e) => setRole(i, { password: e.target.value })} /></td>
                          </>}
                          <td><textarea rows={2} placeholder={"forbid DELETE *\nallow *"} value={r.rules}
                                        onChange={(e) => setRole(i, { rules: e.target.value })} /></td>
                          <td>{roles.length > 1 && <button className="link" onClick={() => {
                            setRoles(roles.filter((_, j) => j !== i));
                            if (defaultRole === r.name) setDefaultRole(roles.find((_, j) => j !== i)!.name);
                          }}>Remove</button>}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <button className="secondary" onClick={() => setRoles([...roles, emptyRole(`role${roles.length + 1}`)])}>
                    Add role
                  </button>
                  <p className="muted">
                    Rules decide which role may call which endpoint, first match wins: <code>forbid DELETE *</code>,{" "}
                    <code>forbid * /admin/*</code>, <code>allow *</code>. Endpoints no rule covers are proposed by the AI
                    and reviewed in the Plan step.
                  </p>
                  {roles.length > 1 && (
                    <Field label="Default role" hint="For tests that don't name a role.">
                      <select value={defaultRole} onChange={(e) => setDefaultRole(e.target.value)}>
                        {roles.map((r) => <option key={r.name}>{r.name}</option>)}
                      </select>
                    </Field>
                  )}
                  <label className="check">
                    <input type="checkbox" checked={verify} onChange={(e) => setVerify(e.target.checked)} />
                    Check the credentials now with read-only requests
                  </label>
                  {roleProblems().map((p) => <Notice key={p} kind="warn">{p}</Notice>)}
                </>
              )}
            </>
          )}
        </>
      )}

      {step === 4 && (
        <>
          <h2>AI</h2>
          <div className="choices">
            <label className={`choice ${provider === "anthropic" ? "selected" : ""}`}>
              <input type="radio" checked={provider === "anthropic"} onChange={() => setProvider("anthropic")} />
              <div>
                <strong>Anthropic API key</strong>
                <p className="muted">Billed to your Anthropic Console account. The key is kept in Windows Credential Manager.</p>
              </div>
            </label>
            <label className={`choice ${provider === "sdk" ? "selected" : ""}`}>
              <input type="radio" checked={provider === "sdk"} onChange={() => setProvider("sdk")} />
              <div>
                <strong>Claude Agent SDK (developer mode)</strong>
                <p className="muted">Uses the Claude Code installed on this computer and its login.</p>
              </div>
            </label>
          </div>
          {provider === "anthropic" && (
            <Field label="API key" hint={hasKey ? "A key is stored. Enter a new one to replace it." : "From console.anthropic.com → API keys."}>
              <input type="password" value={apiKey} placeholder={hasKey ? "••••••••" : "sk-ant-..."}
                     onChange={(e) => setApiKey(e.target.value)} />
            </Field>
          )}
          <Notice>
            Privacy: the spec, the generated test code and test results are sent to the AI provider. Credentials
            are not, and nothing else leaves your computer.
          </Notice>
          {error && <Notice kind="error">{error}</Notice>}
        </>
      )}

      <div className="nav">
        {step > 0 && <button className="secondary" onClick={() => setStep(step - 1)} disabled={creating}>Back</button>}
        <span className="grow" />
        {step < NEW_STEPS.length - 1 && <button onClick={() => setStep(step + 1)} disabled={!canNext}>Next</button>}
        {step === NEW_STEPS.length - 1 && (
          <button onClick={create} disabled={!canNext || creating}>{creating ? "Creating the project…" : "Create project"}</button>
        )}
      </div>
    </div>
  );
}
