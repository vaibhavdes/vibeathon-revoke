"""Start everything with one command.

    python -m scripts.start --fresh

1. PeopleHub and Ledgerly (the two legacy systems) and the Revoke console on :8700.
2. Every app connected with `python -m connect` and listed in .env as REVOKE_CONNECTED=<name>[,<name>...]:
   its own start command (<NAME>_START in .env, if it has one), then a console for it on :8701, :8702, ...
   Each console has a switcher to the others.

--fresh restores the seed data first (and the connected app's, if its start command does that).
Ctrl-C stops everything. The container runs `python -m scripts.start --host 0.0.0.0 --port 7860 --fresh`.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time

import requests

from agent.config import ROOT, systems
from scripts.run_systems import wait_healthy

LOGS = ROOT / "runtime"


def wait_url(url: str, timeout: float = 90) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if requests.get(url, timeout=3).status_code < 500:
                return True
        except requests.RequestException:
            pass
        time.sleep(1)
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8700")))
    parser.add_argument("--fresh", action="store_true", help="restore seed data and remove the live update first")
    parser.add_argument("--only-legacy", action="store_true", help="skip connected apps")
    args = parser.parse_args(argv)
    LOGS.mkdir(exist_ok=True)
    shown = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    procs: list[subprocess.Popen] = []

    if args.fresh:
        subprocess.run([sys.executable, "-m", "scripts.reset"], cwd=ROOT, check=False)

    # Which consoles will run, so each one can link to the others.
    names = [] if args.only_legacy else [n.strip() for n in os.getenv("REVOKE_CONNECTED", "").split(",") if n.strip()]
    connected = []
    for name in names:
        exposure = ROOT / "runtime" / "connect" / f"{name}.exposure.json"
        if not exposure.exists():
            print(f"{name:<10} skipped: run python -m connect {name} first", flush=True)
            continue
        app = next(s for s in json.loads(exposure.read_text())["systems"].values() if s.get("role") == "app")
        connected.append({"name": name, "exposure": exposure, "app": app})
    workspaces = [{"name": "Ledgerly (legacy)", "url": f"http://{shown}:{args.port}"}] + [
        {"name": c["app"].get("display_name", c["name"]), "url": f"http://{shown}:{args.port + i + 1}"}
        for i, c in enumerate(connected)]
    env_ws = {**os.environ, "REVOKE_WORKSPACES": json.dumps(workspaces)}
    env_ws.pop("REVOKE_EXPOSURE", None)

    # 1. The legacy systems and their console.
    for spec in systems().values():
        cmd = [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(spec.port),
               "--reload", "--log-level", "warning"]
        procs.append(subprocess.Popen(cmd, cwd=spec.path))
    for spec in systems().values():
        print(f"{spec.key:<10} {spec.base_url}  {'up' if wait_healthy(spec.base_url, 40) else 'NOT RESPONDING'}",
              flush=True)
    procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "web.server:app", "--host", args.host,
                                   "--port", str(args.port), "--log-level", "warning"], cwd=ROOT, env=env_ws))

    # 2. Connected apps and their consoles.
    for i, c in enumerate(connected):
        start = os.getenv(f"{c['name'].upper()}_START")
        base = c["app"].get("base_url", "")
        if start:
            log = open(LOGS / f"{c['name']}.log", "w")
            procs.append(subprocess.Popen(shlex.split(os.path.expanduser(start)), cwd=ROOT, stdout=log, stderr=log))
        up = wait_url(base.rstrip("/") + c["app"].get("health", "/"), 120) if base else False
        print(f"{c['name']:<10} {base}  {'up' if up else 'NOT RESPONDING (see runtime/' + c['name'] + '.log)'}", flush=True)
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "web.server:app", "--host", args.host,
                                       "--port", str(args.port + i + 1), "--log-level", "warning"], cwd=ROOT,
                                      env={**env_ws, "REVOKE_EXPOSURE": str(c["exposure"]),
                                           "REVOKE_APP_RESET": os.getenv(f"{c['name'].upper()}_RESET", ""),
                                           "REVOKE_APP_CONNECT": os.getenv(f"{c['name'].upper()}_CONNECT", "")}))

    time.sleep(2)
    print("\nConsoles:", flush=True)
    for w in workspaces:
        print(f"  {w['name']:<22} {w['url']}", flush=True)

    def stop(*_):
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # If any process dies, stop the rest so the container restarts cleanly.
    while True:
        for p in procs:
            if p.poll() is not None:
                print(f"process exited ({' '.join(map(str, p.args[:4]))}), stopping", flush=True)
                stop()
        time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
