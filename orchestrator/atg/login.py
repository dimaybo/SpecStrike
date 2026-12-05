"""Find the endpoint that issues bearer tokens."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from atg.spec import parse_document

PATH_WORDS = re.compile(r"login|token|auth|sign-?in|session", re.IGNORECASE)
USERNAME_FIELDS = ("username", "email", "login", "user", "userName", "user_name")
PASSWORD_FIELDS = ("password", "pass", "passwd", "secret")
TOKEN_FIELDS = ("access_token", "accessToken", "token", "jwt", "id_token", "idToken")


@dataclass(frozen=True)
class LoginEndpoint:
    method: str
    path: str
    body: str
    """How credentials are sent: `json`, `form` or `query`."""
    username_field: str
    password_field: str
    token_field: str
    """Dotted path to the token in the JSON response; empty when the whole body is the token."""


def find_login_endpoints(document: dict[str, Any]) -> list[LoginEndpoint]:
    """Candidates, best first."""
    scored = []
    for endpoint in parse_document(document).endpoints:
        method, path = endpoint.key.split(" ", 1)
        if "{}" in path or not PATH_WORDS.search(path) or method not in ("GET", "POST"):
            continue
        definition = endpoint.definition
        credentials = _credentials(definition)
        if credentials is None:
            continue
        body, username, password = credentials
        token_field = _token_field(definition)
        if token_field is None:
            continue
        score = (2 if token_field else 0) + (1 if method == "POST" else 0)
        scored.append((-score, path, LoginEndpoint(method, path, body, username, password, token_field)))
    return [candidate for *_, candidate in sorted(scored)]


def _credentials(definition: dict) -> tuple[str, str, str] | None:
    request_body = definition.get("request_body")
    if request_body and request_body.get("schema"):
        names = list((request_body["schema"].get("properties") or {}))
        kind = "form" if any("form-urlencoded" in t for t in request_body.get("content_types") or []) else "json"
    else:
        names = [p["name"] for p in definition.get("parameters") or [] if p["in"] == "query"]
        kind = "query"
    username = _pick(names, USERNAME_FIELDS)
    password = _pick(names, PASSWORD_FIELDS)
    return (kind, username, password) if username and password else None


def _pick(names: list[str], wanted: tuple[str, ...]) -> str | None:
    lowered = {name.lower(): name for name in names}
    return next((lowered[w.lower()] for w in wanted if w.lower() in lowered), None)


def _token_field(definition: dict) -> str | None:
    """Dotted path of the token, "" for a plain string body, None when no token is returned."""
    responses = definition.get("responses") or {}
    successes = sorted(code for code in responses if str(code).startswith("2"))
    for code in successes:
        schema = responses[code] or {}
        found = _find_token(schema, "", depth=2)
        if found:
            return found
        if schema.get("type") == "string":
            return ""
    return None


def _find_token(schema: dict, prefix: str, depth: int) -> str | None:
    properties = schema.get("properties") or {}
    for name in TOKEN_FIELDS:
        if name in properties:
            return prefix + name
    if depth > 1:
        for name, child in properties.items():
            if isinstance(child, dict) and child.get("properties"):
                found = _find_token(child, f"{prefix}{name}.", depth - 1)
                if found:
                    return found
    return None
