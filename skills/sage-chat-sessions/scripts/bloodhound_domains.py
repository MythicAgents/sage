#!/usr/bin/env python3
"""Print BloodHound's domains with their collected flag, read-only, through the BloodHound MCP's own signed client.

Run inside the MCP checkout's environment (grade_battery.py does this):
  .venv/bin/python skills/sage-goad-reset/scripts/sage_runtime_env.py mcp-run skills/sage-chat-sessions/scripts/bloodhound_domains.py
Prints one JSON line: {"status": <HTTP status | "error:<type>">, "domains": [[name, collected], ...]}.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sage-goad-reset" / "scripts"))
import sage_runtime_env  # noqa: E402

status, domains = None, []
try:
    sys.path.insert(0, sage_runtime_env.require("SAGE_BLOODHOUND_MCP_DIR"))
    from lib.bloodhound_api import BloodhoundBaseClient  # noqa: E402

    response = BloodhoundBaseClient()._request("GET", "/api/v2/available-domains")
    status = getattr(response, "status_code", None)
    rows = (response.json() or {}).get("data") or []
    domains = sorted([str(row.get("name") or ""), bool(row.get("collected"))] for row in rows)
except Exception as exc:  # noqa: BLE001 - reported to the caller, which refuses to grade without it
    status = f"error:{type(exc).__name__}"
print(json.dumps({"status": status, "domains": domains}))
