"""Read an app's OpenAPI spec and find the endpoints an access review needs.

Most web frameworks publish a spec (FastAPI at /openapi.json, Django REST at /api/schema/), and it
has what a code scan can miss: the full path, path parameters, request bodies and the login scheme.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import requests

SPEC_PATHS = ("/openapi.json", "/api/schema/?format=json", "/api/openapi.json", "/swagger.json",
              "/api/v1/swagger.json", "/v3/api-docs")
ACCOUNT_WORDS = re.compile(r"user|account|member|staff|employee|people|person", re.I)
SKIP_WORDS = re.compile(r"token|password|login|logout|session|/me/|tips|avatar|notification|setting", re.I)


def load_spec(source: str, base_url: str | None = None) -> tuple[dict, str]:
    """A spec from a file, a URL, or the first well-known path under base_url that answers."""
    if source and Path(source).is_file():
        return _parse(Path(source).read_text()), source
    tries = [source] if source else [base_url.rstrip("/") + p for p in SPEC_PATHS]
    for url in tries:
        try:
            r = requests.get(url, headers={"Accept": "application/json"}, timeout=30)
            r.raise_for_status()
            spec = _parse(r.text)
        except Exception:   # unreachable, or not JSON/YAML (many apps answer unknown paths with their web page)
            continue
        if isinstance(spec, dict) and isinstance(spec.get("paths"), dict):
            return spec, url
    raise RuntimeError(f"No OpenAPI spec found (tried {', '.join(tries)})")


def _parse(text: str) -> dict:
    try:
        return json.loads(text)
    except ValueError:
        import yaml
        return yaml.safe_load(text)


def _resolve(spec: dict, node: dict | None, depth: int = 0) -> dict:
    if not isinstance(node, dict) or depth > 6:
        return node or {}
    if "$ref" in node:
        target = spec
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target.get(part, {})
        return _resolve(spec, target, depth + 1)
    for key in ("allOf", "oneOf", "anyOf"):
        if key in node:
            merged: dict = {"properties": {}}
            for sub in node[key]:
                merged["properties"].update(_resolve(spec, sub, depth + 1).get("properties", {}))
            return merged
    return node


def _fields(spec: dict, schema: dict) -> dict:
    """Field name -> short type for an object schema, or for the items of a list / paginated list."""
    schema = _resolve(spec, schema)
    if schema.get("type") == "array":
        schema = _resolve(spec, schema.get("items"))
    props = schema.get("properties", {})
    for wrapper in ("results", "data", "items", "users"):
        if wrapper in props and _resolve(spec, props[wrapper]).get("type") == "array":
            return _fields(spec, props[wrapper])
    out = {}
    for name, prop in props.items():
        prop = _resolve(spec, prop)
        kind = prop.get("type", "object")
        if kind == "array":
            item = _resolve(spec, prop.get("items"))
            kind = "array of " + ("objects with " + ",".join(list(item.get("properties", {}))[:4])
                                  if item.get("properties") else item.get("type", "?"))
        out[name] = kind
    return out


def operations(spec: dict) -> list[dict]:
    """Every operation, with its path parameters, request-body fields and response fields."""
    ops = []
    for path, item in spec.get("paths", {}).items():
        for method, op in item.items():
            if method not in ("get", "post", "put", "patch", "delete") or not isinstance(op, dict):
                continue
            ok = next((v for k, v in op.get("responses", {}).items() if str(k).startswith("2")), {})
            schema = next(iter(_resolve(spec, ok).get("content", {}).values()), {}).get("schema", {})
            body = next(iter(_resolve(spec, op.get("requestBody")).get("content", {}).values()), {}).get("schema", {})
            ops.append({"method": method.upper(), "path": path, "id": op.get("operationId", ""),
                        "summary": (op.get("summary") or op.get("description") or "")[:160],
                        "path_params": re.findall(r"{(\w+)}", path),
                        "response_fields": _fields(spec, schema), "body_fields": _fields(spec, body)})
    return ops


def account_candidates(ops: list[dict]) -> list[dict]:
    """Operations that look like they list, read or change user accounts."""
    return [o for o in ops if ACCOUNT_WORDS.search(o["path"]) and not SKIP_WORDS.search(o["path"])
            and (o["method"] == "GET" or o["path_params"])]


def auth_scheme(spec: dict) -> dict:
    """How an API key is sent: DRF-style 'Token <key>' or 'Bearer <key>' in Authorization."""
    schemes = spec.get("components", {}).get("securitySchemes", {})
    for name, s in schemes.items():
        if s.get("type") == "apiKey" and s.get("in") == "header":
            prefix = "Token " if "token" in name.lower() or s.get("name") == "Authorization" else ""
            return {"header": s.get("name", "Authorization"), "prefix": prefix}
        if s.get("type") == "http" and s.get("scheme") == "bearer":
            return {"header": "Authorization", "prefix": "Bearer "}
    return {"header": "Authorization", "prefix": "Token "}
