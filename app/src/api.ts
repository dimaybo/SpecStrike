// The local server's API. The window opens at `/#token=...`; the token is kept for this session only.

const TOKEN_KEY = "specstrike-token";

function token(): string {
  // The window opens at `#token=...` (optionally `&route=/project/<id>/<step>`); the token leaves the address.
  const params = new URLSearchParams(location.hash.slice(1));
  const fromHash = params.get("token");
  if (fromHash) {
    sessionStorage.setItem(TOKEN_KEY, fromHash);
    history.replaceState(null, "", `${location.pathname}${location.search}#${params.get("route") ?? "/"}`);
  }
  return sessionStorage.getItem(TOKEN_KEY) ?? "";
}

/** The screen in the address (`#/project/<id>/<step>`), so a reload keeps the place. */
export function currentRoute(): string {
  token();
  return location.hash.startsWith("#/") ? location.hash.slice(1) : "/";
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method,
    headers: { "X-ATG-Token": token(), ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail ?? response.statusText);
    throw new ApiError(response.status, detail);
  }
  return data as T;
}

// --- shapes ------------------------------------------------------------------------------

export interface AuthScheme { name: string; type: string; location?: string; param?: string; supported: boolean }
export interface LoginEndpoint {
  method: string; path: string; body: string; username_field: string; password_field: string; token_field: string;
}
export interface SpecPreview {
  title: string; version?: string; endpoints: number; tags: Record<string, number>;
  auth: AuthScheme[]; login_endpoints: LoginEndpoint[]; base_url: string | null;
}
export interface Project { id: string; name: string; path: string; available: boolean; running: string | null }
export interface Coverage { tag: string; endpoints: number; automated: number; scenarios: number; implemented: number }
export interface RunSummary {
  id: number; started_at: string; total: number; passed: number;
  failures: Record<string, [string, string][]>; newly_failing: string[]; newly_passing: string[];
}
export interface Report {
  coverage: Coverage[]; total: Coverage; by_type: Record<string, [number, number]>; run: RunSummary | null;
  drift: Record<string, string[]>; notes: { tag: string; kind: string; text: string }[];
}
export interface OperationView {
  id: string; project_id: string; kind: string; options: Record<string, unknown>;
  status: "running" | "done" | "failed" | "cancelled"; result: any; error: string;
  started_at: number; finished_at: number | null; events?: ProgressEvent[];
}
export interface ProjectSummary extends Project {
  settings: { spec: string; env: string; project: string; roles_file: string | null };
  report: Report; operations: OperationView[];
  steps: Record<string, boolean>;
  ai_usage: Record<string, number>;
}
export interface ProgressEvent { seq: number; at: number; kind: string; data: Record<string, any> }
export interface Scenario {
  id: string; endpoint_key: string; type: string; target: string; expected_status: number; assumed: boolean;
  intent: string; origin: string; status: string; implemented_by: string | null;
}
export interface PlanEndpoint { key: string; status: string; summary: string; scenarios: Scenario[] }
export interface Permission { role: string; endpoint_key: string; allowed: boolean; reason: string; confirmed: boolean }
export interface PlanView {
  tags: { tag: string; endpoints: PlanEndpoint[] }[]; roles: string[]; default_role: string | null;
  permissions: Permission[];
}
export interface Work {
  branch: string; base: string | null; pending: boolean; path?: string;
  commits: { sha: string; subject: string }[]; files: { path: string; added: string; removed: string }[];
}
export interface TestRow {
  key: string | null; scenario_id: string | null; test: string; invocation: number; tag: string; endpoint: string;
  type: string; intent: string; expected_status: number | null; status: string | null; outcome: string;
  attempts: string[]; diagnosis: { class: string; why: string } | null; message: string; summary: string;
}
export interface TestList { run: { id: number; started_at: string; git_commit: string | null } | null; tests: TestRow[] }
export interface Exchange {
  seq: number; test: string | null; phase: string; method: string; url: string; status?: number; error: string | null;
  request_headers: [string, string][]; request_body: string | null; request_form?: [string, string][];
  request_multipart?: { name: string; file?: string; value?: string }[];
  response_headers?: [string, string][]; response_body?: string; elapsed_ms: number; curl: string;
}
export interface TestDetail extends TestRow {
  revealed: boolean; exchanges: Exchange[]; setup: Exchange[]; recorded: boolean;
  source: { path: string; code: string } | null; bug_report: string;
}
export interface Tool { name: string; path: string | null; source: "system" | "app" | "missing"; version: string; problem: string }
export interface Toolchain { tools: Record<string, Tool>; ready: boolean; installing: string | null }
export interface About {
  version: string;
  update: { current: string; latest: string | null; url: string | null; newer: boolean; repo: string | null };
}
export interface Settings { provider: "sdk" | "anthropic" }

export interface RolesDocument {
  default?: string;
  roles: Record<string, Record<string, string>>;
  permissions?: Record<string, string[]>;
}

// --- calls ---------------------------------------------------------------------------------

export const api = {
  about: () => call<About>("GET", "/about"),
  toolchain: () => call<Toolchain>("GET", "/toolchain"),
  installTools: () => call<OperationView>("POST", "/toolchain/install"),
  settings: () => call<Settings>("GET", "/settings"),
  saveSettings: (changes: Partial<Settings>) => call<Settings>("PUT", "/settings", changes),
  secrets: () => call<Record<string, boolean>>("GET", "/secrets"),
  saveSecret: (name: string, value: string) => call<Record<string, boolean>>("PUT", `/secrets/${name}`, { value }),

  preview: (source: string) => call<SpecPreview>("POST", "/spec/preview", { source }),
  projects: () => call<Project[]>("GET", "/projects"),
  createProject: (body: { name: string; spec: string; folder?: string; answers: Record<string, unknown>;
                          roles?: RolesDocument }) =>
    call<Project & { messages: string[] }>("POST", "/projects", body),
  openProject: (path: string) => call<Project>("POST", "/projects/open", { path }),
  forgetProject: (id: string) => call<unknown>("DELETE", `/projects/${id}`),
  summary: (id: string) => call<ProjectSummary>("GET", `/projects/${id}`),

  plan: (id: string) => call<PlanView>("GET", `/projects/${id}/plan`),
  setScenario: (id: string, scenario: string, status: "planned" | "excluded") =>
    call<unknown>("PATCH", `/projects/${id}/scenarios/${scenario}`, { status }),
  confirmPermissions: (id: string, cells: { role: string; endpoint: string; allowed: boolean }[]) =>
    call<{ confirmed: number; added: number; retired: number }>("PUT", `/projects/${id}/permissions`, { cells }),
  tests: (id: string) => call<TestList>("GET", `/projects/${id}/tests`),
  test: (id: string, row: { key: string | null; scenario_id: string | null }, reveal: boolean) =>
    call<TestDetail>("GET", `/projects/${id}/tests/detail?${new URLSearchParams({
      ...(row.key ? { key: row.key } : { scenario: row.scenario_id ?? "" }), reveal: String(reveal) })}`),
  work: (id: string) => call<Work>("GET", `/projects/${id}/work`),
  accept: (id: string) => call<{ merged_into: string; branches: string[]; commits: number }>(
    "POST", `/projects/${id}/work/accept`),

  start: (id: string, kind: string, options: Record<string, unknown> = {}) =>
    call<OperationView>("POST", `/projects/${id}/operations`, { kind, options }),
  operation: (opId: string) => call<OperationView>("GET", `/operations/${opId}`),
  cancel: (opId: string) => call<OperationView>("POST", `/operations/${opId}/cancel`),
};

/** Follow an operation's events from `since`; returns a function that stops listening. */
export function follow(opId: string, since: number, onEvent: (event: ProgressEvent) => void): () => void {
  const source = new EventSource(`/api/operations/${opId}/events?since=${since}&token=${encodeURIComponent(token())}`);
  source.onmessage = (message) => {
    const event = JSON.parse(message.data) as ProgressEvent;
    onEvent(event);
    if (event.kind === "finished") source.close();
  };
  return () => source.close();
}

// --- the desktop window ------------------------------------------------------------------------

interface WindowApi { pick_file(): Promise<string | null>; pick_folder(): Promise<string | null>; copy(text: string): Promise<boolean>; open_log(path: string): Promise<boolean> }

/** Native file pickers when running in the app window; absent in a plain browser. */
export function windowApi(): WindowApi | null {
  return (window as unknown as { pywebview?: { api?: WindowApi } }).pywebview?.api ?? null;
}
