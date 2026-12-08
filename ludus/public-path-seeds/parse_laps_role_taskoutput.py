#!/usr/bin/env python3
"""Extract only the fixed safe GPO result from one Ludus role task block."""

from __future__ import annotations

import argparse
import json
import re
import sys

from check_laps_readiness import LAPS_PAIR, REGISTRY_PAIR


MAX_INPUT_CHARS = 65536
TASK = re.compile(
    r"^TASK \[(?:sage_laps_gpo_repair : )?Report only nonsecret repair state\]\s*\*+$"
)
RESULT_PREFIX = "ok: [SAGEB2LAPS-DC01] => "
GPO_ID = "{B0ED6BA6-6AE4-467A-8A76-1152341D0FCB}"
FIELDS = frozenset((
    "script_version", "status", "range_id", "stage", "reason", "domain",
    "ou_dn", "gpo_name", "gpo_id", "link_enabled",
    "registry_policy_enabled", "before_extensions", "extensions",
    "expected_extensions", "before_version", "expected_next_version",
    "ad_version", "sysvol_version",
))


class TaskOutputError(ValueError):
    """A fixed reason code without source-log content."""


def parse(source: str, mode: str) -> dict:
    if mode not in {"preview", "apply"}:
        raise TaskOutputError("invalid_mode")
    if len(source) > MAX_INPUT_CHARS:
        raise TaskOutputError("task_output_too_large")
    lines = source.strip().splitlines()
    if len(lines) < 2 or not TASK.fullmatch(lines[0]):
        raise TaskOutputError("wrong_or_missing_task")
    body = "\n".join(lines[1:]).strip()
    if not body.startswith(RESULT_PREFIX):
        raise TaskOutputError("wrong_or_missing_host")
    encoded = body[len(RESULT_PREFIX):].lstrip()
    try:
        payload, end = json.JSONDecoder().raw_decode(encoded)
    except ValueError:
        raise TaskOutputError("invalid_task_json") from None
    if encoded[end:].strip() or not isinstance(payload, dict):
        raise TaskOutputError("unexpected_task_output")
    message = payload.get("msg")
    if not isinstance(message, dict) or set(message) != FIELDS:
        raise TaskOutputError("invalid_role_fields")
    expected_status = "dry_run_missing_pair" if mode == "preview" else "applied_readback_passed"
    expected_extensions = REGISTRY_PAIR if mode == "preview" else REGISTRY_PAIR + LAPS_PAIR
    if (type(message["script_version"]) is not int or message["script_version"] != 1
            or message["status"] != expected_status
            or message["range_id"] != "SAGEB2LAPS"
            or message["stage"] != "" or message["reason"] != ""
            or message["domain"] != "willow.test"
            or message["ou_dn"] != "OU=Laps,DC=willow,DC=test"
            or message["gpo_name"] != "Managed Workstations"
            or message["gpo_id"] != GPO_ID
            or message["link_enabled"] is not True
            or message["registry_policy_enabled"] is not True
            or message["before_extensions"] != REGISTRY_PAIR
            or message["extensions"] != expected_extensions
            or message["expected_extensions"] != REGISTRY_PAIR + LAPS_PAIR
            or type(message["before_version"]) is not int or message["before_version"] != 4
            or type(message["expected_next_version"]) is not int
            or message["expected_next_version"] != 5
            or type(message["ad_version"]) is not int
            or message["ad_version"] != (4 if mode == "preview" else 5)
            or type(message["sysvol_version"]) is not int
            or message["sysvol_version"] != (4 if mode == "preview" else 5)):
        raise TaskOutputError("role_result_not_at_frozen_state")
    return {key: message[key] for key in FIELDS if key not in {"stage", "reason"}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("preview", "apply"))
    args = parser.parse_args()
    try:
        result = parse(sys.stdin.read(MAX_INPUT_CHARS + 1), args.mode)
    except TaskOutputError as exc:
        print(json.dumps({"ok": False, "reason": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
