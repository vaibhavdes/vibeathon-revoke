"""MCP server for an app's account API, driven by the mapping that `python -m connect` wrote.

It serves the same tools, in the same shape, as the Synapse-generated Ledgerly server, so the agent,
grounding, policy and evidence pack work unchanged:
    list_active_accounts, get_account(username), disable_account(username, reason) (only if allowed)

    python -m connect.adapter_server --config runtime/connect/inventree.json
"""
from __future__ import annotations

import argparse
import json
import os
from typing import Any

import requests
from mcp.server.fastmcp import FastMCP


class AccountAPI:
    def __init__(self, config: dict, base_url: str):
        self.c, self.f = config, config["fields"]
        self.base = base_url.rstrip("/")
        auth = config.get("auth") or {}
        token = os.getenv(auth.get("env", ""), "")
        self.headers = {"Accept": "application/json"}
        if token:
            self.headers[auth.get("header", "Authorization")] = auth.get("prefix", "") + token

    def _url(self, path: str, ident: Any = None) -> str:
        if ident is not None:
            path = path.replace(path[path.index("{"):path.index("}") + 1], str(ident))
        return self.base + path

    def _all(self) -> list[dict]:
        """Every account, following DRF-style or wrapped pagination."""
        url, rows = self._url(self.c["list"]["path"]), []
        while url:
            r = requests.get(url, headers=self.headers, timeout=30)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                return rows + data
            items = next((data[k] for k in ("results", "data", "items", "users") if isinstance(data.get(k), list)), [])
            rows += items
            url = data.get("next")
        return rows

    def shape(self, row: dict) -> dict:
        """One account in Revoke's terms: username, email, roles, status."""
        f = self.f
        roles = []
        for item in row.get(f.get("role_list") or "", []) or []:
            roles.append(str(item.get("name", item)) if isinstance(item, dict) else str(item))
        roles += [flag.removeprefix("is_").upper() for flag in f.get("role_flags", []) if row.get(flag)]
        active = row.get(f["active"]) if f.get("active") else True
        return {"username": row.get(f["username"]), "email": row.get(f["email"]) or None,
                "type": "human", "roles": roles, "status": "active" if active else "disabled",
                "last_login": row.get("last_login"), "last_login_known": "last_login" in row,
                "created_at": row.get("date_joined") or row.get("created_at"), "app_id": row.get(f["id"])}

    def find(self, username: str) -> dict | None:
        username = str(username).strip().lower()
        return next((r for r in self._all() if str(r.get(self.f["username"], "")).lower() == username), None)


def build(config: dict, base_url: str) -> FastMCP:
    api = AccountAPI(config, base_url)
    name = config["name"]
    mcp = FastMCP(name)

    @mcp.tool(name="list_active_accounts",
              description=f"Every ACTIVE {config.get('display_name', name)} account: username, email, type, roles "
                          "(groups and admin flags), last_login if the app records it. Disabled accounts are left out.")
    def list_active_accounts() -> dict:
        accounts = [a for a in map(api.shape, api._all()) if a["status"] == "active"]
        return {"ok": True, "count": len(accounts), "accounts": accounts}

    @mcp.tool(name="get_account", description=f"One {config.get('display_name', name)} account by username, any status.")
    def get_account(username: str) -> dict:
        row = api.find(username)
        if not row:
            return {"ok": False, "error": f"No account named {username}."}
        if config.get("detail"):
            r = requests.get(api._url(config["detail"]["path"], row[api.f["id"]]), headers=api.headers, timeout=30)
            if r.ok:
                row = r.json()
        return {"ok": True, "account": api.shape(row)}

    if config.get("allow_writes") and config.get("deactivate") and api.f.get("active"):
        @mcp.tool(name="disable_account",
                  description=f"Disable one {config.get('display_name', name)} account (sets it inactive; reversible). "
                              "Runs only after a person approves.")
        def disable_account(username: str, reason: str = "") -> dict:
            row = api.find(username)
            if not row:
                return {"ok": False, "error": f"No account named {username}."}
            d = config["deactivate"]
            r = requests.request(d["method"], api._url(d["path"], row[api.f["id"]]), headers=api.headers,
                                 json={api.f["active"]: False}, timeout=30)
            if not r.ok:
                return {"ok": False, "error": f"{r.status_code}: {r.text[:200]}"}
            return {"ok": True, "account": api.shape(r.json() if r.content else row)}

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config = json.loads(open(args.config).read())
    base_url = os.environ.get("ENDPOINT_BASE_URL") or config["base_url"]
    build(config, base_url).run()


if __name__ == "__main__":
    main()
