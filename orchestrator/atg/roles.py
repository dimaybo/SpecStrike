"""The roles file: test accounts per role and role permissions, given to `atg init --roles` instead of
answering the questions one by one.

```json
{
  "default": "customer",
  "roles": {
    "admin":    {"username": "qa-admin", "password": "${QA_ADMIN_PASSWORD}"},
    "customer": {"username": "qa-customer", "password": "${QA_CUSTOMER_PASSWORD}"}
  },
  "permissions": {
    "customer": ["forbid DELETE *", "forbid * /admin/*", "allow *"]
  }
}
```

A `${NAME}` value stays a placeholder in the generated project's credentials file; the tests read the
environment variable when they run, so the file can be committed and CI supplies the secret.
Permission rules are tried in order and the first match wins; endpoints no rule matches stay open
for the agent's proposal and `atg plan --review`. Rules never overwrite a cell a person confirmed.
"""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

CREDENTIAL_KEYS = ("username", "password", "token", "apikey")
_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_PATH_PARAM = re.compile(r"\{[^}]*\}")


class RolesError(ValueError):
    """The roles file is invalid or does not fit the API's auth scheme."""


@dataclass(frozen=True)
class Rule:
    allow: bool
    pattern: str
    """`<METHOD> <path>` glob over endpoint keys; path parameters are written as in the spec or as `{}`."""

    def matches(self, endpoint_key: str) -> bool:
        return fnmatch.fnmatchcase(endpoint_key, self.pattern)

    def __str__(self) -> str:
        return f"{'allow' if self.allow else 'forbid'} {self.pattern}"


@dataclass(frozen=True)
class RolesFile:
    path: Path
    default: str
    roles: dict[str, dict[str, str]]
    rules: dict[str, list[Rule]]

    def uses_tokens(self) -> bool:
        return any("token" in values for values in self.roles.values())


def load_roles(path: Path) -> RolesFile:
    """JSON or YAML; every problem is reported with where it is."""
    path = Path(path)
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise RolesError(f"{path}: cannot read it: {error}") from error
    if not isinstance(document, dict):
        raise RolesError(f"{path}: expected an object with roles, default and permissions")
    unknown = set(document) - {"default", "roles", "permissions"}
    if unknown:
        raise RolesError(f"{path}: unknown keys {', '.join(sorted(unknown))}")

    raw_roles = document.get("roles")
    if not isinstance(raw_roles, dict) or not raw_roles:
        raise RolesError(f"{path}: `roles` must map each role name to its credentials")
    roles: dict[str, dict[str, str]] = {}
    for role, values in raw_roles.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", str(role)):
            raise RolesError(f"{path}: role name {role!r} must be a letter followed by letters, digits, - or _")
        if not isinstance(values, dict) or not values:
            raise RolesError(f"{path}: roles.{role} must hold credentials ({', '.join(CREDENTIAL_KEYS)})")
        bad = set(values) - set(CREDENTIAL_KEYS)
        if bad:
            raise RolesError(f"{path}: roles.{role}: unknown credential {', '.join(sorted(bad))}; "
                             f"use {', '.join(CREDENTIAL_KEYS)}")
        roles[str(role)] = {str(k): str(v) for k, v in values.items()}

    default = str(document.get("default") or next(iter(roles)))
    if default not in roles:
        raise RolesError(f"{path}: default role {default!r} is not one of the roles")

    rules: dict[str, list[Rule]] = {}
    for role, entries in (document.get("permissions") or {}).items():
        if role not in roles:
            raise RolesError(f"{path}: permissions.{role}: not one of the roles")
        if not isinstance(entries, list):
            raise RolesError(f"{path}: permissions.{role} must be a list like [\"forbid DELETE *\", \"allow *\"]")
        rules[str(role)] = [_rule(path, role, entry) for entry in entries]
    return RolesFile(path, default, roles, rules)


def _rule(path: Path, role: str, entry) -> Rule:
    verb, _, pattern = str(entry).strip().partition(" ")
    if verb not in ("allow", "forbid") or not pattern.strip():
        raise RolesError(f"{path}: permissions.{role}: {entry!r} must read `allow <METHOD> <path>` "
                         "or `forbid <METHOD> <path>`, e.g. `forbid DELETE /users/*`")
    pattern = pattern.strip()
    method, _, endpoint_path = pattern.partition(" ")
    if endpoint_path:
        pattern = f"{method.upper() if method != '*' else method} {_PATH_PARAM.sub('{}', endpoint_path.strip())}"
    return Rule(verb == "allow", pattern)


def credential_answers(roles_file: RolesFile, scheme_type: str) -> dict[str, object]:
    """The answers `init` would ask for, by question key."""
    answers: dict[str, object] = {"auth": True, "roles": ",".join(roles_file.roles),
                                  "default_role": roles_file.default}
    if scheme_type == "bearer":
        answers["login_endpoint"] = not roles_file.uses_tokens()
    for role, values in roles_file.roles.items():
        if scheme_type == "bearer" and roles_file.uses_tokens():
            needed = ("token",)
        elif scheme_type == "apiKey":
            needed = ("apikey",)
        else:
            needed = ("username", "password")
        missing = [k for k in needed if k not in values]
        if missing:
            raise RolesError(f"{roles_file.path}: role {role} needs {' and '.join(missing)} "
                             f"for {scheme_type} auth")
        prefix = {"token": "token", "apikey": "key", "username": "username", "password": "password"}
        answers.update({f"{prefix[k]}.{role}": values[k] for k in needed})
    return answers


class FileAnswers:
    """A prompter that answers from the roles file first and asks the person only the rest."""

    def __init__(self, prompter, answers: dict[str, object]):
        self.prompter, self.answers = prompter, answers

    def ask(self, key: str, question: str, default: str | None = None) -> str:
        if key in self.answers:
            return str(self.answers[key])
        self._credential_missing(key)
        return self.prompter.ask(key, question, default)

    def secret(self, key: str, question: str) -> str:
        if key in self.answers:
            return str(self.answers[key])
        self._credential_missing(key)
        return self.prompter.secret(key, question)

    def confirm(self, key: str, question: str, default: bool = True) -> bool:
        return bool(self.answers[key]) if key in self.answers else self.prompter.confirm(key, question, default)

    def say(self, text: str) -> None:
        self.prompter.say(text)

    def _credential_missing(self, key: str) -> None:
        kind, _, role = key.partition(".")
        if role and kind in ("token", "key", "username", "password"):
            raise RolesError(f"the roles file has no {'apikey' if kind == 'key' else kind} for role {role}, "
                             "which this API's auth needs")


def expand(value: str, environ=os.environ) -> str:
    """The value with `${NAME}` replaced from the environment; raises when a variable is unset."""
    def substitute(match: re.Match) -> str:
        name = match.group(1)
        if name not in environ:
            raise RolesError(f"environment variable {name} is not set")
        return environ[name]
    return _PLACEHOLDER.sub(substitute, value)


def permission_cells(roles_file: RolesFile, endpoint_keys: list[str]) -> list[tuple[str, str, bool, str]]:
    """(role, endpoint, allowed, reason) for every cell a rule decides."""
    cells = []
    for role, rules in roles_file.rules.items():
        for key in endpoint_keys:
            rule = next((r for r in rules if r.matches(key)), None)
            if rule is not None:
                cells.append((role, key, rule.allow, f"roles file: {rule}"))
    return cells


def apply_permissions(repo, roles_file: RolesFile) -> int:
    """Confirm the cells the rules decide, except cells a person confirmed. Returns how many changed."""
    keys = [e.key for e in repo.endpoints() if e.status != "removed"]
    current = {(p.role, p.endpoint_key): p for p in repo.permissions()}

    def changes(cell) -> bool:
        existing = current.get((cell[0], cell[1]))
        if existing is None or not existing.confirmed:
            return True
        by_rules = existing.reason.startswith("roles file: ")
        return by_rules and (existing.allowed, existing.reason) != (cell[2], cell[3])

    cells = [c for c in permission_cells(roles_file, keys) if changes(c)]
    repo.confirm_cells(cells)
    return len(cells)
