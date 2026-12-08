"""Map an app's own account API onto what Revoke needs: list accounts, read one, disable one.

A model proposes the mapping from the OpenAPI operations; rules fill or replace anything it gets
wrong; the probe (probe.py) then checks it against the live app before anything uses it.
"""
from __future__ import annotations

import json
import re

ID = ("id", "pk", "uuid", "user_id")
USERNAME = ("username", "login", "user_name", "userName", "name", "handle")
EMAIL = ("email", "mail", "email_address", "emailAddress", "work_email")
ACTIVE = ("is_active", "active", "enabled", "isActive")
FLAGS = ("is_superuser", "is_staff", "is_admin", "admin", "superuser")
ROLE_LISTS = ("groups", "roles", "role", "permissions_groups", "teams")


def _pick(fields: dict, names: tuple) -> str | None:
    lower = {f.lower(): f for f in fields}
    return next((lower[n.lower()] for n in names if n.lower() in lower), None)


def heuristic(candidates: list[dict]) -> dict:
    """The rule-based mapping: the shortest GET list whose items carry an email, and its detail path."""
    lists = [o for o in candidates if o["method"] == "GET" and not o["path_params"]
             and _pick(o["response_fields"], EMAIL)]
    if not lists:
        raise RuntimeError("No operation lists accounts with an email field")
    lst = min(lists, key=lambda o: len(o["path"]))
    fields = lst["response_fields"]
    detail_re = re.compile("^" + re.escape(lst["path"].rstrip("/")) + r"/\{\w+\}/?$")
    detail = next((o for o in candidates if o["method"] == "GET" and detail_re.match(o["path"])), None)
    update = None
    if detail:
        for method in ("PATCH", "PUT"):
            update = next((o for o in candidates if o["method"] == method and o["path"] == detail["path"]
                           and _pick(o["body_fields"] or fields, ACTIVE)), None)
            if update:
                break
    role_list = next((f for f in ROLE_LISTS if f in fields), None)
    return {
        "list": {"method": "GET", "path": lst["path"]},
        "detail": {"method": "GET", "path": detail["path"]} if detail else None,
        "deactivate": {"method": update["method"], "path": update["path"]} if update else None,
        "fields": {"id": _pick(fields, ID), "username": _pick(fields, USERNAME), "email": _pick(fields, EMAIL),
                   "active": _pick(fields, ACTIVE), "role_list": role_list,
                   "role_flags": [f for f in FLAGS if f in fields]},
        "proposed_by": "rules",
    }


PROMPT = """You map a web app's API onto an access-review tool. From the operations below, choose:
- list: the GET operation that returns every user account (with email)
- detail: the GET operation that returns one account by its id
- deactivate: the PATCH or PUT operation on that same account path that can set it inactive
- fields: the response field for id, username, email, active (a boolean), role_list (a list of groups
  or roles, or null) and role_flags (boolean admin-like fields such as is_superuser, or [])
Reply with JSON only, shaped exactly like:
{"list":{"method":"GET","path":"..."},"detail":{"method":"GET","path":"..."},
 "deactivate":{"method":"PATCH","path":"..."},
 "fields":{"id":"...","username":"...","email":"...","active":"...","role_list":"...","role_flags":["..."]}}

Operations:
"""


def propose(candidates: list[dict]) -> dict:
    """Ask the model; keep each part only where it names a real operation or field, else use the rules."""
    rules = heuristic(candidates)
    try:
        from agent.llm import LLM
        llm = LLM()
        text = "\n".join(json.dumps({k: o[k] for k in ("method", "path", "summary", "response_fields", "body_fields")})
                         for o in candidates[:40])
        reply = llm.complete([{"role": "user", "content": PROMPT + text}], tools=[], max_wait=60)
        raw = re.search(r"\{.*\}", reply.content or "", re.S)
        model = json.loads(raw.group(0)) if raw else {}
    except Exception as exc:   # no key, limit reached, bad JSON: the rules mapping stands
        rules["note"] = f"model mapping unavailable ({type(exc).__name__}); rules used"
        return rules
    paths = {(o["method"], o["path"]) for o in candidates}
    fields = next((o["response_fields"] for o in candidates if o["path"] == (model.get("list") or {}).get("path")
                   and o["method"] == "GET"), rules and {})
    out, agreed = dict(rules), []
    for part in ("list", "detail", "deactivate"):
        m = model.get(part) or {}
        if (str(m.get("method", "")).upper(), m.get("path")) in paths:
            out[part] = {"method": m["method"].upper(), "path": m["path"]}
            agreed.append(part)
    for key, value in (model.get("fields") or {}).items():
        valid = (value in fields if isinstance(value, str) else
                 isinstance(value, list) and all(v in fields for v in value)) if fields else False
        if valid and key in out["fields"]:
            # Admin-like flags: keep any that either the model or the rules found, so none is lost.
            out["fields"][key] = sorted(set(value) | set(rules["fields"]["role_flags"])) if key == "role_flags" else value
            agreed.append(key)
    out["proposed_by"] = "model, checked against the spec" if agreed else "rules (model answer did not match the spec)"
    return out
