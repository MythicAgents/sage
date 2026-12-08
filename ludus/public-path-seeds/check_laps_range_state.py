#!/usr/bin/env python3
"""Check the exact SAGEB2LAPS VM map and power state from a fresh Ludus read."""

from __future__ import annotations

import argparse
import json
import sys


RANGE_ID = "SAGEB2LAPS"
RANGE_NUMBER = 17
VMS = {
    "SAGEB2LAPS-router-debian11-x64": 201,
    "SAGEB2LAPS-DC01": 202,
    "SAGEB2LAPS-TARGET01": 203,
    "SAGEB2LAPS-DECOY01": 204,
    "SAGEB2LAPS-WS01": 205,
}


def evaluate(value: object, expect_power: str) -> list[str]:
    if expect_power not in {"on", "off"}:
        return ["invalid_expected_power"]
    if not isinstance(value, dict):
        return ["invalid_range_observation"]
    reasons: set[str] = set()
    if (value.get("rangeID") != RANGE_ID
            or type(value.get("rangeNumber")) is not int
            or value["rangeNumber"] != RANGE_NUMBER
            or value.get("rangeState") != "SUCCESS"):
        reasons.add("wrong_range_identity_or_state")
    rows = value.get("VMs")
    if not isinstance(rows, list):
        return sorted(reasons | {"missing_vm_rows"})
    seen_names: set[str] = set()
    seen_ids: set[int] = set()
    expected_on = expect_power == "on"
    for row in rows:
        if not isinstance(row, dict):
            reasons.add("invalid_vm_row")
            continue
        name = row.get("name")
        identifier = row.get("proxmoxID")
        if (not isinstance(name, str) or name not in VMS
                or type(identifier) is not int or VMS.get(name) != identifier):
            reasons.add("wrong_vm_identity")
        if ((isinstance(name, str) and name in seen_names)
                or (type(identifier) is int and identifier in seen_ids)):
            reasons.add("duplicate_vm")
        if isinstance(name, str):
            seen_names.add(name)
        if type(identifier) is int:
            seen_ids.add(identifier)
        if row.get("poweredOn") is not expected_on:
            reasons.add("wrong_power_state")
    if (len(rows) != len(VMS) or seen_names != set(VMS)
            or seen_ids != set(VMS.values())):
        reasons.add("missing_or_extra_vm")
    return sorted(reasons)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-power", required=True, choices=("on", "off"))
    args = parser.parse_args()
    try:
        value = json.load(sys.stdin)
    except (ValueError, UnicodeError):
        reasons = ["invalid_json"]
    else:
        reasons = evaluate(value, args.expect_power)
    print(json.dumps({"ready": not reasons, "reasons": reasons}))
    return 0 if not reasons else 1


if __name__ == "__main__":
    raise SystemExit(main())
