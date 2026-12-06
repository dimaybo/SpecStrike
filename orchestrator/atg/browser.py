"""The test browser: every test of the latest run with its result, diagnosis, HTTP exchanges and source,
plus each exchange as a cURL command and a failure as a bug report.

Secrets are hidden unless the caller asks to reveal them: the values in the project's credentials file
(with `${NAME}` placeholders expanded from the environment), and any header, query parameter or JSON field
whose name looks like a secret (Authorization, cookies, tokens, passwords, the API key's name).
"""
from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from atg.repository import SqliteRepository

HIDDEN = "<hidden>"
SECRET_NAME = re.compile(r"authorization|cookie|api[-_]?key|token|secret|session|passw(or)?d|credential", re.I)
SKIPPED_HEADERS = {"content-length", "host", "connection", "user-agent", "accept-encoding"}
RESOURCES = Path("src/test/resources")
MAX_REPORT_BODY = 3000
_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


# --- secrets --------------------------------------------------------------------------------

@dataclass
class Secrets:
    values: dict[str, str] = field(default_factory=dict)
    """Secret value -> the credential it is (`role.admin.password`), longest first."""
    names: set[str] = field(default_factory=set)
    """Lower-cased header or parameter names that always hold a secret here (the API key's name)."""

    def is_secret_name(self, name: str) -> bool:
        return name.lower() in self.names or bool(SECRET_NAME.search(name))

    def scrub(self, text: str | None) -> str | None:
        if not text:
            return text
        for value, credential in self.values.items():
            text = text.replace(value, f"<{credential}>")
        return text


def project_secrets(project: Path, env: str | None, environ: dict[str, str] | None = None) -> Secrets:
    environ = os.environ if environ is None else environ
    resources = Path(project) / RESOURCES
    secrets = Secrets()
    config = _properties(resources / f"{env}.properties") if env else {}
    if config.get("auth.apikey.name"):
        secrets.names.add(config["auth.apikey.name"].lower())
    found: dict[str, str] = {}
    for key, value in _properties(resources / f"credentials-{env}.properties").items():
        expanded = _PLACEHOLDER.sub(lambda m: environ.get(m.group(1), m.group(0)), value)
        if len(expanded) >= 4 and not _PLACEHOLDER.fullmatch(expanded):
            found[expanded] = key
    secrets.values = dict(sorted(found.items(), key=lambda item: -len(item[0])))
    return secrets


def _properties(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    pairs = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith(("#", "!")) and "=" in line:
            key, value = line.split("=", 1)
            pairs[key.strip()] = value.strip()
    return pairs


def mask_exchange(exchange: dict, secrets: Secrets) -> dict:
    masked = dict(exchange)
    masked["url"] = _mask_url(exchange.get("url") or "", secrets)
    for key in ("request_headers", "response_headers"):
        masked[key] = [[n, HIDDEN if secrets.is_secret_name(n) else secrets.scrub(v)] for n, v in exchange.get(key) or []]
    for key in ("request_body", "response_body"):
        masked[key] = _mask_body(exchange.get(key), secrets)
    if exchange.get("request_form"):
        masked["request_form"] = [[n, HIDDEN if secrets.is_secret_name(n) else secrets.scrub(v)]
                                  for n, v in exchange["request_form"]]
    if exchange.get("request_multipart"):
        masked["request_multipart"] = [
            {**part, "value": HIDDEN} if "value" in part and secrets.is_secret_name(part.get("name", ""))
            else {**part, **({"value": secrets.scrub(part["value"])} if "value" in part else {})}
            for part in exchange["request_multipart"]]
    masked["error"] = secrets.scrub(exchange.get("error"))
    return masked


def _mask_url(url: str, secrets: Secrets) -> str:
    parts = urlsplit(url)
    if parts.query:
        query = [(n, HIDDEN if secrets.is_secret_name(n) else v) for n, v in parse_qsl(parts.query, keep_blank_values=True)]
        url = urlunsplit(parts._replace(query=urlencode(query, safe="<>.")))
    return secrets.scrub(url) or url


def _mask_body(body: str | None, secrets: Secrets) -> str | None:
    if not body:
        return body
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return secrets.scrub(body)
    masked = _mask_json(parsed, secrets)
    if masked == parsed:
        return secrets.scrub(body)  # the exact bytes that were sent, so a copied cURL repeats them
    return secrets.scrub(json.dumps(masked, ensure_ascii=False, separators=(",", ":")))


def _mask_json(value, secrets: Secrets):
    if isinstance(value, dict):
        return {k: HIDDEN if secrets.is_secret_name(k) and isinstance(v, (str, int, float)) else _mask_json(v, secrets)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_json(v, secrets) for v in value]
    return value


# --- cURL and bug reports ---------------------------------------------------------------------------

def curl(exchange: dict) -> str:
    """A bash-style cURL command that repeats the request."""
    parts = ["curl", "-X", exchange.get("method") or "GET", shlex.quote(exchange.get("url") or "")]
    form, multipart = exchange.get("request_form"), exchange.get("request_multipart")
    for name, value in exchange.get("request_headers") or []:
        lower = name.lower()
        if lower in SKIPPED_HEADERS or (lower == "content-type" and (form or multipart)):
            continue
        parts += ["-H", shlex.quote(f"{name}: {value}")]
    if multipart:
        for part in multipart:
            if "file" in part:
                parts += ["-F", shlex.quote(f"{part['name']}=@{part['file']}")]
            else:
                parts += ["--form-string", shlex.quote(f"{part['name']}={part.get('value', '')}")]
    elif form:
        for name, value in form:
            parts += ["--data-urlencode", shlex.quote(f"{name}={value}")]
    elif exchange.get("request_body") is not None:
        parts += ["--data-raw", shlex.quote(exchange["request_body"])]
    return " \\\n  ".join(_pairs(parts))


def _pairs(parts: list[str]) -> list[str]:
    """`curl -X GET 'url'` on the first line, then one option and its value per line."""
    lines = [" ".join(parts[:4])]
    lines += [f"{parts[i]} {parts[i + 1]}" for i in range(4, len(parts) - 1, 2)]
    return lines


def bug_report(test: dict, exchanges: list[dict], env: str | None, base_url: str | None) -> str:
    """Markdown a person can paste into an issue tracker."""
    failing = next((e for e in reversed(exchanges) if e.get("status") is not None or e.get("error")), None)
    actual = failing.get("status") if failing else None
    wrong_status = actual is not None and test.get("expected_status") not in (None, actual)
    if wrong_status:
        title = f"expected {test['expected_status']}, got {actual}"
    elif failing and failing.get("error"):
        title = "no response"
    else:
        title = f"{test['intent'] or 'check'} (fails)"  # right status, wrong content: the assertion says what
    lines = [f"## {test['endpoint']}: {title}", "",
             f"- **Scenario:** {test['scenario_id'] or test['key']} ({test['type']}): {test['intent']}",
             f"- **Environment:** {env or '?'}" + (f" ({base_url})" if base_url else ""),
             f"- **Test:** `{test['test']}`"]
    if test.get("diagnosis"):
        lines.append(f"- **Diagnosis:** {test['diagnosis']['class']}: {test['diagnosis']['why']}")
    lines += ["", "### Steps to reproduce", ""]
    if not exchanges:
        lines.append("No requests were recorded for this test.")
    for number, exchange in enumerate(exchanges, 1):
        lines += [f"{number}. `{exchange.get('method')} {exchange.get('url')}` → {exchange.get('status') or exchange.get('error')}",
                  "", "```bash", curl(exchange), "```", ""]
    expected = f"Status {test['expected_status']}" if test.get("expected_status") else "See the scenario"
    lines += ["### Expected", "", f"{expected}: {test['intent']}" if test.get("intent") else f"{expected}.",
              "", "### Actual", ""]
    message = _assertion(test.get("message") or "")
    if failing and failing.get("error"):
        lines.append(f"No response: {failing['error']}")
    elif failing:
        if wrong_status or not message:
            lines.append(f"Status {actual}.")
        else:
            lines += [f"Status {actual}, but the check failed:", "", "```", message, "```"]
        body = failing.get("response_body") or ""
        cut = body[:MAX_REPORT_BODY] + ("\n..." if len(body) > MAX_REPORT_BODY else "")
        lines += ["", "Response body:", "", "```", _pretty(cut) or "(empty body)", "```"]
    elif message:
        lines += ["```", message, "```"]
    return "\n".join(lines).rstrip() + "\n"


def _assertion(message: str) -> str:
    """The failure message without the request/response dump the template appends (the steps show those)."""
    message = message.split("REQUEST:", 1)[0].strip()
    lines = message.splitlines()
    return "\n".join(lines[:40] + (["..."] if len(lines) > 40 else []))[:MAX_REPORT_BODY]


def _pretty(body: str) -> str:
    try:
        return json.dumps(json.loads(body), indent=2, ensure_ascii=False)
    except (json.JSONDecodeError, ValueError):
        return body


# --- the list and the detail -------------------------------------------------------------------------

def test_list(repo: SqliteRepository, reveal: bool = False, environ: dict[str, str] | None = None) -> dict:
    """Every test of the latest run, and implemented scenarios that have not run; secrets hidden unless `reveal`."""
    runs = repo.runs()
    run = runs[-1] if runs else None
    scenarios = {s.id: s for s in repo.scenarios()}
    tag_of = {e.key: e.tag for e in repo.endpoints()}
    rows, seen = [], set()
    if run is not None:
        results = repo.results(run.id)
        diagnoses = {d.scenario_id: d for d in repo.diagnoses(run.id)}
        attempts: dict[str, list] = {}
        for r in results:
            attempts.setdefault(_key(r.test_class, r.method, r.invocation), []).append(r)
        for key, history in attempts.items():
            first = next((r for r in history if r.attempt == 1), history[0])
            scenario = scenarios.get(first.scenario_id) if first.scenario_id else None
            diagnosis = diagnoses.get(first.scenario_id) if first.scenario_id else None
            seen.add(first.scenario_id)
            rows.append(_row(key, first, history, scenario, tag_of, diagnosis))
    for scenario in scenarios.values():
        if scenario.status == "implemented" and scenario.id not in seen:
            rows.append(_row(None, None, [], scenario, tag_of, None))
    rows.sort(key=lambda r: (r["tag"], r["endpoint"], int(r["scenario_id"][4:]) if r["scenario_id"] else 10**9))
    if not reveal:
        secrets = project_secrets(Path(repo.setting("project")), repo.setting("env"), environ)
        rows = [_scrub_row(r, secrets) for r in rows]
    return {"run": {"id": run.id, "started_at": run.started_at, "git_commit": run.git_commit} if run else None,
            "tests": rows}


def _scrub_row(row: dict, secrets: Secrets) -> dict:
    """Failure messages quote requests, and the AI's diagnosis may quote them too."""
    scrubbed = {**row, "message": secrets.scrub(row["message"]) or "", "summary": secrets.scrub(row["summary"]) or ""}
    if row["diagnosis"]:
        scrubbed["diagnosis"] = {**row["diagnosis"], "why": secrets.scrub(row["diagnosis"]["why"])}
    return scrubbed


def _key(test_class: str, method: str, invocation: int) -> str:
    return f"{test_class}#{method}#{invocation}"


def _row(key, first, history, scenario, tag_of, diagnosis) -> dict:
    if first is None:
        outcome = "not-run"
    elif first.status == "PASS":
        outcome = "pass"
    elif diagnosis is not None:
        outcome = diagnosis.class_
    elif any(r.status == "PASS" for r in history):
        outcome = "flaky"
    else:
        outcome = "fail"
    endpoint = scenario.endpoint_key if scenario else "?"
    return {"key": key, "scenario_id": scenario.id if scenario else None,
            "test": f"{first.test_class}#{first.method}" if first else (scenario.implemented_by or ""),
            "invocation": first.invocation if first else 0,
            "tag": tag_of.get(endpoint, "?"), "endpoint": endpoint,
            "type": scenario.type if scenario else "?", "intent": scenario.intent if scenario else "",
            "expected_status": scenario.expected_status if scenario else None,
            "status": first.status if first else None, "outcome": outcome,
            "attempts": [r.status for r in sorted(history, key=lambda r: r.attempt)],
            "diagnosis": {"class": diagnosis.class_, "why": diagnosis.reason} if diagnosis else None,
            "message": first.message if first else "", "summary": (first.message or "").split("\n", 1)[0][:200] if first else ""}


def test_detail(repo: SqliteRepository, key: str | None, scenario_id: str | None, reveal: bool = False,
                environ: dict[str, str] | None = None) -> dict | None:
    listing = test_list(repo, reveal, environ)
    row = next((r for r in listing["tests"] if (key and r["key"] == key) or
                (not key and scenario_id and r["scenario_id"] == scenario_id)), None)
    if row is None:
        return None
    project = Path(repo.setting("project"))
    env = repo.setting("env")
    secrets = project_secrets(project, env, environ)
    exchanges, setup = [], []
    if listing["run"] and row["key"]:
        run_id = listing["run"]["id"]
        exchanges = repo.exchanges(run_id, row["test"], row["invocation"])
        setup = repo.exchanges(run_id, row["test"].split("#")[0])
    if not reveal:
        exchanges = [mask_exchange(e, secrets) for e in exchanges]
        setup = [mask_exchange(e, secrets) for e in setup]
    base_url = _properties(project / RESOURCES / f"{env}.properties").get("base.url") if env else None
    return {**row, "revealed": reveal,
            "exchanges": [{**e, "curl": curl(e)} for e in exchanges],
            "setup": [{**e, "curl": curl(e)} for e in setup],
            "source": method_source(project, row["test"]),
            "bug_report": bug_report(row, exchanges, env, base_url),
            "recorded": bool(exchanges or setup)}


def method_source(project: Path, test: str) -> dict | None:
    """The test method's code with its annotations, and the file it is in."""
    if "#" not in test:
        return None
    test_class, method = test.split("#", 1)
    simple = test_class.rsplit(".", 1)[-1]
    candidates = [Path(project) / "src/test/java" / (test_class.replace(".", "/") + ".java")]
    candidates += list((Path(project) / "src/test/java").rglob(f"{simple}.java"))
    path = next((p for p in candidates if p.exists()), None)
    if path is None:
        return None
    text = path.read_text(encoding="utf-8")
    match = re.search(rf"\b{re.escape(method)}\s*\(", text)
    if not match:
        return {"path": str(path.relative_to(project)), "code": text}
    lines = text[:match.start()].split("\n")
    start = len(lines) - 1
    while start > 0 and lines[start - 1].strip().startswith(("@", "*", "/**", "*/", "//")):
        start -= 1
    begin = len("\n".join(lines[:start])) + (1 if start else 0)
    brace = text.find("{", match.end())
    depth, end = 0, len(text)
    for index in range(brace, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break
    return {"path": str(path.relative_to(project)), "code": _dedent(text[begin:end])}


def _dedent(code: str) -> str:
    lines = code.split("\n")
    indent = min((len(l) - len(l.lstrip()) for l in lines if l.strip()), default=0)
    return "\n".join(l[indent:] for l in lines)
