"""Parse a Swagger 2.0 / OpenAPI 3.x document into the tool's internal model.

Every endpoint gets a `definition`: a plain dict with all local `$ref`s resolved, in the same
shape for both spec versions:

    {
      "parameters":   [{"name", "in", "required", "schema"}],   # path, query, header, cookie
      "request_body": {"content_types": [...], "required": bool, "schema": {...}} | None,
      "responses":    {"<status>": <schema> | None},
      "security":     ["<scheme name>", ...],
      "deprecated":   bool,
    }

A schema that refers back to itself is cut at the cycle as `{"$recursive": "<Name>"}`.
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
_PATH_PARAM = re.compile(r"\{[^}]*\}")
# Swagger 2.0 non-body parameter keywords that describe the value, i.e. belong in a schema.
_SWAGGER2_SCHEMA_KEYS = (
    "type", "format", "items", "enum", "default", "collectionFormat", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength", "pattern",
    "minItems", "maxItems", "uniqueItems", "multipleOf",
)


class SpecError(ValueError):
    """The document is not a spec this tool can use."""


@dataclass(frozen=True)
class Endpoint:
    key: str
    tag: str
    definition: dict[str, Any]

    @property
    def hash(self) -> str:
        """Changes exactly when the behaviour-relevant definition changes (key order and docs don't count)."""
        return definition_hash(self.definition)


@dataclass(frozen=True)
class ParsedSpec:
    endpoints: list[Endpoint]


def load_spec(source: str | Path) -> ParsedSpec:
    """Load from a local file or an http(s) URL; JSON and YAML both parse as YAML."""
    return parse_document(read_document(source))


def read_document(source: str | Path) -> dict[str, Any]:
    """The raw Swagger/OpenAPI document from a local file or an http(s) URL."""
    try:
        if isinstance(source, str) and source.startswith(("http://", "https://")):
            with urllib.request.urlopen(source, timeout=30) as response:
                text = response.read().decode("utf-8")
        else:
            text = Path(source).read_text(encoding="utf-8")
        document = yaml.safe_load(text)
    except (OSError, UnicodeDecodeError) as error:
        raise SpecError(f"Cannot read {source}: {error}") from error
    except yaml.YAMLError as error:
        raise SpecError(f"Not valid JSON or YAML: {source}") from error
    if not isinstance(document, dict) or not ("swagger" in document or "openapi" in document):
        raise SpecError(f"Not a Swagger/OpenAPI document: {source}")
    return document


def parse_document(document: dict[str, Any]) -> ParsedSpec:
    resolver = _Resolver(document)
    is_swagger2 = str(document.get("swagger", "")).startswith("2")
    endpoints = []
    for path, path_item in (document.get("paths") or {}).items():
        path_item = resolver.resolve(path_item)
        shared_params = path_item.get("parameters", [])
        for method, operation in path_item.items():
            if method not in HTTP_METHODS:
                continue
            params = _merge_parameters(shared_params, operation.get("parameters", []))
            if is_swagger2:
                definition = _swagger2_definition(document, operation, params)
            else:
                definition = _oas3_definition(operation, params)
            definition["security"] = _security(document, operation)
            definition["deprecated"] = bool(operation.get("deprecated", False))
            definition.update(_documentation(document, operation))
            tags = operation.get("tags") or [None]
            endpoints.append((f"{method.upper()} {normalize_path(path)}", tags[0], path, definition))

    # A spec with no tags, or one tag on everything, doesn't group anything: group by resource instead.
    distinct_tags = {tag for _, tag, _, _ in endpoints}
    by_resource = len(distinct_tags) <= 1
    return ParsedSpec(endpoints=[
        Endpoint(key=key, tag=_first_segment(path) if by_resource or tag is None else tag, definition=definition)
        for key, tag, path, definition in endpoints
    ])


def _first_segment(path: str) -> str:
    segment = next((s for s in path.split("/") if s and not s.startswith("{")), "")
    return segment or "root"


def normalize_path(path: str) -> str:
    """Path parameter names don't identify an endpoint: /pet/{petId} and /pet/{id} are the same."""
    normalized = _PATH_PARAM.sub("{}", path.strip())
    return normalized.rstrip("/") or "/"


_DOCUMENTATION_KEYS = frozenset({"description", "summary", "title", "example", "examples", "externalDocs", "xml",
                                 "response_descriptions", "security_scopes"})
"""Left out of the hash: changing them changes no test. Scopes are hints for the permission matrix only."""
# Keywords whose value maps names to schemas: its keys are data (property names), never documentation.
_NAME_MAP_KEYS = frozenset({"properties", "patternProperties", "definitions", "$defs", "responses"})


def definition_hash(definition: dict[str, Any]) -> str:
    canonical = json.dumps(_without_documentation(definition), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _without_documentation(node: Any, names_only: bool = False) -> Any:
    if isinstance(node, dict):
        return {
            key: _without_documentation(value, names_only=key in _NAME_MAP_KEYS and not names_only)
            for key, value in node.items()
            if names_only or key not in _DOCUMENTATION_KEYS
        }
    if isinstance(node, list):
        return [_without_documentation(item) for item in node]
    return node


def _merge_parameters(shared: list[dict], own: list[dict]) -> list[dict]:
    """Operation parameters override path-level ones with the same name and location."""
    merged = {(p["name"], p["in"]): p for p in shared}
    merged.update({(p["name"], p["in"]): p for p in own})
    return list(merged.values())


def _swagger2_definition(document: dict, operation: dict, params: list[dict]) -> dict:
    consumes = operation.get("consumes") or document.get("consumes") or ["application/json"]
    request_body = None
    form_properties: dict[str, Any] = {}
    form_required: list[str] = []
    parameters = []
    for param in params:
        if param["in"] == "body":
            request_body = {
                "content_types": list(consumes),
                "required": bool(param.get("required", False)),
                "schema": param.get("schema", {}),
            }
        elif param["in"] == "formData":
            form_properties[param["name"]] = _swagger2_param_schema(param)
            if param.get("required"):
                form_required.append(param["name"])
        else:
            parameters.append(_parameter(param, _swagger2_param_schema(param)))
    if form_properties:
        schema: dict[str, Any] = {"type": "object", "properties": form_properties}
        if form_required:
            schema["required"] = form_required
        request_body = {"content_types": list(consumes), "required": bool(form_required), "schema": schema}
    responses = {
        str(code): response.get("schema") if isinstance(response, dict) else None
        for code, response in (operation.get("responses") or {}).items()
    }
    return {"parameters": parameters, "request_body": request_body, "responses": responses}


def _swagger2_param_schema(param: dict) -> dict:
    return {k: param[k] for k in _SWAGGER2_SCHEMA_KEYS if k in param}


def _oas3_definition(operation: dict, params: list[dict]) -> dict:
    parameters = [_parameter(p, p.get("schema", {})) for p in params]
    request_body = None
    body = operation.get("requestBody")
    if body:
        content = body.get("content") or {}
        request_body = {
            "content_types": list(content),
            "required": bool(body.get("required", False)),
            "schema": _first_schema(content),
        }
    responses = {
        str(code): _first_schema(response.get("content") or {})
        for code, response in (operation.get("responses") or {}).items()
    }
    return {"parameters": parameters, "request_body": request_body, "responses": responses}


def _first_schema(content: dict) -> dict | None:
    """The schema of the JSON media type if there is one, else of the first media type."""
    if not content:
        return None
    media = content.get("application/json") or next(iter(content.values()))
    return media.get("schema")


def _parameter(param: dict, schema: dict) -> dict:
    return {
        "name": param["name"],
        "in": param["in"],
        "required": bool(param.get("required", param["in"] == "path")),
        "schema": schema,
    }


def _documentation(document: dict, operation: dict) -> dict[str, Any]:
    """Hints for the planning agent: what the operation and each response are for, and the scopes it needs."""
    documentation: dict[str, Any] = {}
    for key in ("summary", "description"):
        if str(operation.get(key) or "").strip():
            documentation[key] = str(operation[key]).strip()
    descriptions = {str(code): str(response.get("description") or "").strip()
                    for code, response in (operation.get("responses") or {}).items() if isinstance(response, dict)}
    if any(descriptions.values()):
        documentation["response_descriptions"] = {code: text for code, text in descriptions.items() if text}
    requirements = operation.get("security", document.get("security", []))
    scopes = sorted({scope for requirement in requirements for values in requirement.values() for scope in values or []})
    if scopes:
        documentation["security_scopes"] = scopes
    return documentation


def _security(document: dict, operation: dict) -> list[dict[str, str]]:
    """Schemes the operation accepts, as {"name", "type"}; type is apiKey, basic, bearer, oauth2 or openIdConnect."""
    requirements = operation.get("security", document.get("security", []))
    schemes = document.get("securityDefinitions") or (document.get("components") or {}).get("securitySchemes") or {}
    names = sorted({name for requirement in requirements for name in requirement})
    return [{"name": name, "type": _scheme_type(schemes.get(name) or {})} for name in names]


def _scheme_type(scheme: dict) -> str:
    if scheme.get("type") == "http":
        return str(scheme.get("scheme", "http")).lower()
    return scheme.get("type", "unknown")


class _Resolver:
    def __init__(self, document: dict) -> None:
        self.document = document

    def resolve(self, node: Any, stack: tuple[str, ...] = ()) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                if ref in stack:
                    return {"$recursive": ref.rsplit("/", 1)[-1]}
                return self.resolve(self._target(ref), stack + (ref,))
            return {key: self.resolve(value, stack) for key, value in node.items()}
        if isinstance(node, list):
            return [self.resolve(item, stack) for item in node]
        return node

    def _target(self, ref: str) -> Any:
        if not ref.startswith("#/"):
            raise SpecError(f"Only local $refs are supported, got: {ref}")
        node: Any = self.document
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                raise SpecError(f"Unresolvable $ref: {ref}")
            node = node[part]
        return node
