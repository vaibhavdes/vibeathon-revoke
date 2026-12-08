"""Connecting a real app: reading its OpenAPI spec, mapping its account API, shaping its accounts."""
from __future__ import annotations

from connect import openapi
from connect.adapter_server import AccountAPI
from connect.mapping import heuristic

# A trimmed copy of the user endpoints in InvenTree's spec (Django REST Framework).
SPEC = {
    "openapi": "3.0.3",
    "paths": {
        "/api/user/": {"get": {"operationId": "user_list", "responses": {"200": {"content": {"application/json": {
            "schema": {"type": "array", "items": {"$ref": "#/components/schemas/User"}}}}}}}},
        "/api/user/{id}/": {
            "get": {"responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}}}}},
            "patch": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}}},
                      "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}}}}},
            "delete": {"responses": {"204": {}}}},
        "/api/user/me/token/": {"get": {"responses": {"200": {}}}},
        "/api/part/": {"get": {"responses": {"200": {}}}},
    },
    "components": {"schemas": {"User": {"type": "object", "properties": {
        "pk": {"type": "integer"}, "username": {"type": "string"}, "email": {"type": "string"},
        "is_active": {"type": "boolean"}, "is_staff": {"type": "boolean"}, "is_superuser": {"type": "boolean"},
        "groups": {"type": "array", "items": {"type": "object", "properties": {"pk": {}, "name": {}}}}}}}},
}


def test_operations_resolve_refs_and_skip_non_account_paths():
    ops = openapi.operations(SPEC)
    cands = openapi.account_candidates(ops)
    paths = {(o["method"], o["path"]) for o in cands}
    assert ("GET", "/api/user/") in paths and ("PATCH", "/api/user/{id}/") in paths
    assert not any("token" in p for _, p in paths) and ("GET", "/api/part/") not in paths
    user_list = next(o for o in ops if o["path"] == "/api/user/" and o["method"] == "GET")
    assert {"pk", "email", "is_active", "groups"} <= set(user_list["response_fields"])


def test_rules_map_the_account_api():
    m = heuristic(openapi.account_candidates(openapi.operations(SPEC)))
    assert m["list"]["path"] == "/api/user/" and m["detail"]["path"] == "/api/user/{id}/"
    assert m["deactivate"] == {"method": "PATCH", "path": "/api/user/{id}/"}
    assert m["fields"]["id"] == "pk" and m["fields"]["active"] == "is_active" and m["fields"]["role_list"] == "groups"
    assert set(m["fields"]["role_flags"]) == {"is_staff", "is_superuser"}


def test_accounts_come_out_in_revokes_shape():
    m = heuristic(openapi.account_candidates(openapi.operations(SPEC)))
    api = AccountAPI({"fields": m["fields"], "list": m["list"]}, "http://app.example")
    row = {"pk": 7, "username": "lsaxena", "email": "lokesh.saxena@tamarind.example", "is_active": True,
           "is_staff": True, "is_superuser": False, "groups": [{"pk": 2, "name": "Stock Control"}]}
    acc = api.shape(row)
    assert acc["username"] == "lsaxena" and acc["status"] == "active"
    assert acc["roles"] == ["Stock Control", "STAFF"]
    assert acc["last_login_known"] is False   # InvenTree's API doesn't report sign-ins
    assert api.shape({**row, "is_active": False})["status"] == "disabled"
    assert api._url("/api/user/{id}/", 7) == "http://app.example/api/user/7/"


def test_spec_loader_skips_web_pages(monkeypatch):
    class Page:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    answers = iter([Page("<html><body>app</body></html>"), Page('{"openapi": "3.0.3", "paths": {}}')])
    monkeypatch.setattr(openapi.requests, "get", lambda *a, **k: next(answers))
    spec, url = openapi.load_spec("", "http://app.example")
    assert spec["openapi"] == "3.0.3" and url.endswith("/api/schema/?format=json")
