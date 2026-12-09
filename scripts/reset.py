"""Put everything back to the start of the demo.

Removes the live-update endpoint, rebuilds Ledgerly's MCP server without it,
and discards every change made to either system (disabled accounts, revoked
roles). Run it before each rehearsal.

    python -m scripts.reset
"""
from __future__ import annotations

import sys

from agent.config import generated_tool_names, systems
from scripts import build_mcp, live_update


def main() -> int:
    if live_update.is_applied():
        live_update.remove()
    # Rebuild whenever the generated server doesn't match exposure.json, not only right after removing the
    # endpoint: an earlier reset may have removed it and failed before its rebuild finished.
    ledgerly = systems()["ledgerly"]
    want = sorted(e["tool"] for e in ledgerly.endpoints())
    server = ledgerly.server_file()
    if server is None or sorted(generated_tool_names(server)) != want:
        if build_mcp.main(["--system", "ledgerly", "--discover"]) != 0:
            return 1
    for spec in systems().values():
        state = spec.path / ".state.json"
        if state.exists():
            state.unlink()
            print(f"Restored {spec.key} seed data")
    print("Reset: 12 tools, seed data, no activity endpoint.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
