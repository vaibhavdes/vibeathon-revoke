"""Connect a real app to Revoke: scan its code with Synapse, fill gaps from its OpenAPI spec, map its
account API, probe the mapping against the live app, and write the configs Revoke runs on.

    python -m connect inventree --repo ../realworld/inventree --base-url http://127.0.0.1:8300 \\
        --token-env INVENTREE_LOCAL_TOKEN --display-name "InvenTree" \\
        --description "the warehouse and purchasing system (InvenTree)" --allow-writes

Then review it against PeopleHub:
    REVOKE_EXPOSURE=runtime/connect/inventree.exposure.json python -m agent.revoke "Who has left but still has access?"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

from agent.config import ROOT
from connect.adapter_server import AccountAPI
from connect.mapping import propose
from connect.openapi import account_candidates, auth_scheme, load_spec, operations

SYNAPSE = ROOT / "node_modules" / ".bin" / "synapse"
OUT = ROOT / "runtime" / "connect"


def synapse_scan(repo: Path, name: str) -> dict:
    """What Synapse finds in the code (local, auto mode: no model call, nothing leaves the machine)."""
    if not SYNAPSE.exists():
        return {"ran": False, "note": "Synapse CLI not installed (npm install)"}
    env = {**os.environ, "SYNAPSE_TELEMETRY": "0", "SYNAPSE_LLM_PROVIDER": os.getenv("SYNAPSE_LLM_PROVIDER", "ollama")}
    proc = subprocess.run([str(SYNAPSE), "build", "--local", "--auto", "--yes", "--all-endpoints", "--discover",
                           "--server-name", name], cwd=repo, env=env, capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    found = re.search(r"Extracted (\d+) endpoint", out)
    lang = re.search(r"Language\s+(\S+(?: / \S+)?)", out)
    server = repo / "synapse_auto_server.py"
    urls = re.findall(r'ENDPOINT_BASE_URL"\]\}([^"]*)"', server.read_text()) if server.exists() and proc.returncode == 0 else []
    return {"ran": True, "endpoints": int(found.group(1)) if found else 0, "language": lang.group(1) if lang else "?",
            "paths": urls, "exit": proc.returncode}


def probe(config: dict, base_url: str) -> list[tuple[bool, str]]:
    """Read-only checks that the mapping means what it says, before any review uses it."""
    api, checks = AccountAPI(config, base_url), []
    try:
        rows = api._all()
    except Exception as exc:
        hint = ""
        if "401" in str(exc) or "403" in str(exc):
            env = (config.get("auth") or {}).get("env")
            hint = f" (the app needs an API token: put one in .env as {env})" if env else " (the app needs an API token: pass --token-env)"
        return [(False, f"listing accounts failed: {exc}{hint}")]
    shaped = [api.shape(r) for r in rows]
    checks.append((bool(rows), f"{len(rows)} accounts listed"))
    with_email = sum(1 for a in shaped if a["email"] and "@" in a["email"])
    joinable = with_email >= max(1, len(rows) * 0.6)
    checks.append((None if not joinable else True,
                   f"{with_email} of {len(rows)} have an email" + ("" if joinable else
                   ": too few to join with HR, so only checks on the app itself (roles, admin rights) will work")))
    names = [a["username"] for a in shaped]
    checks.append((all(names) and len(set(names)) == len(names), "usernames present and unique"))
    active_field = config["fields"].get("active")
    kinds = {type(r.get(active_field)).__name__ for r in rows} if active_field else set()
    checks.append((kinds == {"bool"}, f"status field '{active_field}' is a yes/no value"))
    active = sum(1 for a in shaped if a["status"] == "active")
    checks.append((True, f"{active} active, {len(rows) - active} disabled"))
    if config.get("detail") and rows:
        got = None
        try:
            got = api.find(names[0])
        except Exception:
            pass
        checks.append((bool(got), f"reading one account back by username ({names[0]}) works"))
    roles = sorted({r for a in shaped for r in a["roles"]})
    checks.append((True, f"roles seen: {', '.join(roles) or 'none'}"))
    return checks


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("name")
    p.add_argument("--repo", help="the app's source code, for the Synapse scan")
    p.add_argument("--base-url", required=True)
    p.add_argument("--spec", default="", help="OpenAPI file or URL (default: look under --base-url)")
    p.add_argument("--token-env", default="", help="env var in .env that holds the app's API token")
    p.add_argument("--display-name", default="")
    p.add_argument("--description", default="the application under review")
    p.add_argument("--allow-writes", action="store_true", help="expose disable_account (approval still required)")
    args = p.parse_args(argv)
    name = args.name.lower()
    OUT.mkdir(parents=True, exist_ok=True)

    print(f"1. Synapse scans the code of {args.repo or '(no repo given)'}")
    scan = synapse_scan(Path(args.repo).resolve(), name) if args.repo else {"ran": False}
    if scan.get("ran"):
        print(f"   {scan['language']}: Synapse found {scan['endpoints']} endpoint(s)")

    print("2. OpenAPI spec")
    spec, spec_url = load_spec(args.spec, args.base_url)
    ops = operations(spec)
    cands = account_candidates(ops)
    print(f"   {spec_url}: {len(ops)} operations, {len(cands)} about accounts")

    print("3. Mapping the account API")
    mapping = propose(cands)
    for part in ("list", "detail", "deactivate"):
        m = mapping.get(part)
        print(f"   {part:<10} {m['method'] + ' ' + m['path'] if m else '(none)'}")
    print(f"   fields     {mapping['fields']}  [{mapping['proposed_by']}]")
    needed = [mapping[p]["path"] for p in ("list", "detail", "deactivate") if mapping.get(p)]
    if scan.get("ran"):
        covered = [n for n in needed if any(n.rstrip("/").split("{")[0] == s.rstrip("/").split("<")[0] for s in scan["paths"])]
        print(f"   Synapse covered {len(covered)} of {len(needed)} needed endpoints; "
              f"{'the rest come from' if len(covered) < len(needed) else 'checked against'} the OpenAPI spec")

    auth = {**auth_scheme(spec), "env": args.token_env} if args.token_env else None
    config = {"name": name, "display_name": args.display_name or args.name, "base_url": args.base_url,
              "auth": auth, "allow_writes": args.allow_writes, **mapping,
              "synapse": {k: v for k, v in scan.items() if k != "paths"}}

    print("4. Probe (read-only, against the live app)")
    checks = probe(config, args.base_url)
    for ok, text in checks:
        print(f"   {'PASS' if ok else 'WARN' if ok is None else 'FAIL'}  {text}")
    if any(ok is False for ok, _ in checks):
        print("   The mapping did not hold up; nothing written.")
        return 1

    cfg_file, exp_file = OUT / f"{name}.json", OUT / f"{name}.exposure.json"
    cfg_file.write_text(json.dumps(config, indent=1))
    base = json.loads((ROOT / "mcp" / "exposure.json").read_text())
    hr_key, hr = next((k, s) for k, s in base["systems"].items() if s.get("role") == "hr")
    spec_path = urlparse(spec_url).path if spec_url.startswith(args.base_url) else "/"
    expose = [{"endpoint": f"{mapping['list']['method']} {mapping['list']['path']}", "tool": "list_active_accounts",
               "access": "read", "why": "Every account with its email and roles: the population under review."},
              {"endpoint": f"{(mapping.get('detail') or mapping['list'])['method']} {(mapping.get('detail') or mapping['list'])['path']}",
               "tool": "get_account", "access": "read", "why": "One account, and the verification read after a change."}]
    if args.allow_writes and mapping.get("deactivate"):
        expose.append({"endpoint": f"{mapping['deactivate']['method']} {mapping['deactivate']['path']}",
                       "tool": "disable_account", "access": "write",
                       "why": "Sets the account inactive. Runs only after a person approves."})
    used = {e["endpoint"] for e in expose}
    withheld = [{"endpoint": f"{o['method']} {o['path']}", "why": "Not needed for an access review."}
                for o in ops if o["method"] in ("POST", "PUT", "PATCH", "DELETE") and "user" in o["path"]
                and f"{o['method']} {o['path']}" not in used][:12]
    exposure = {"_about": f"Generated by python -m connect for {args.display_name or name}. {hr_key} is the HR system.",
                "systems": {hr_key: hr, name: {
                    "path": ".", "server_name": name, "namespace": name, "port": urlparse(args.base_url).port or 443,
                    "role": "app", "display_name": args.display_name or args.name, "description": args.description,
                    "base_url": args.base_url, "health": spec_path,
                    "server": {"module": "connect.adapter_server", "args": ["--config", str(cfg_file)]},
                    "expose": expose, "withheld": withheld, "live_demo": []}}}
    exp_file.write_text(json.dumps(exposure, indent=1))
    print(f"5. Wrote {cfg_file.relative_to(ROOT)} and {exp_file.relative_to(ROOT)}")
    print(f"   Review it:  REVOKE_EXPOSURE={exp_file.relative_to(ROOT)} python -m agent.revoke "
          f"\"Who has left the company but still has an active {args.display_name or name} account?\"")
    return 0


if __name__ == "__main__":
    sys.exit(main())
