#!/usr/bin/env python3
"""Fail closed on independent GPO and stored-secret readiness evidence.

Input is one private JSON observation on stdin. It may contain two LAPS
passwords; no input field or password-derived value is ever printed. The
caller must collect these values under the intended reader and keep the
observation out of Sage, logs, files, and model context.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from uuid import UUID


REGISTRY_PAIR = "[{35378EAC-683F-11D2-A89A-00C04FBBCFA2}{D02B1F72-3407-48AE-BA88-E8213C6761F1}]"
LAPS_PAIR = "[{D76B9641-3288-4F75-942D-087DE603E3EA}{D02B1F72-3407-48AE-BA88-E8213C6761F1}]"
PAIR = re.compile(r"\[\{[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}"
                  r"\{[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}\]")
OU = "OU=Laps,DC=willow,DC=test"
READER = "willow\\field.user"
HOSTS = ("TARGET01", "DECOY01")


def pairs(value: object) -> list[str] | None:
    if not isinstance(value, str) or not value:
        return None
    result = [match.group().upper() for match in PAIR.finditer(value)]
    cses = [pair[2:38] for pair in result]
    if ("".join(result) != value.upper() or len(result) != len(set(result))
            or cses != sorted(set(cses))):
        return None
    return result


def with_laps_pair(before: list[str]) -> list[str]:
    return sorted(before + [LAPS_PAIR], key=lambda pair: pair[2:38])


def gpo_id(value: object) -> str | None:
    try:
        return str(UUID(str(value))).upper()
    except (ValueError, AttributeError, TypeError):
        return None


def lower(value: object) -> str:
    return value.lower() if isinstance(value, str) else ""


def evaluate(observation: object, expected_gpo_id: str) -> list[str]:
    """Return only reason codes; the caller owns the private observation."""
    if not isinstance(observation, dict) or observation.get("schema_version") != 1:
        return ["invalid_observation_schema"]
    gpo = observation.get("gpo")
    independent_gpo = observation.get("independent_gpo")
    members = observation.get("members")
    if not isinstance(gpo, dict) or not isinstance(members, list):
        return ["missing_gpo_or_members"]

    reasons: list[str] = []
    if (gpo.get("script_version") != 1
            or gpo.get("range_id") != "SAGEB2LAPS"
            or lower(gpo.get("domain")) != "willow.test"
            or lower(gpo.get("ou_dn")) != OU.lower()
            or gpo.get("gpo_name") != "Managed Workstations"
            or gpo_id(gpo.get("gpo_id")) != gpo_id(expected_gpo_id)
            or not gpo_id(expected_gpo_id)):
        reasons.append("wrong_gpo_identity")
    if gpo.get("status") != "applied_readback_passed":
        reasons.append("repair_not_read_back")
    if gpo.get("link_enabled") is not True or gpo.get("registry_policy_enabled") is not True:
        reasons.append("missing_gpo_controls")

    before = pairs(gpo.get("before_extensions"))
    after = pairs(gpo.get("extensions"))
    if before is None or after is None:
        reasons.append("malformed_extension_list")
    elif (REGISTRY_PAIR not in before or LAPS_PAIR in before
          or after != with_laps_pair(before)):
        reasons.append("laps_pair_or_preservation_failed")
    before_version = gpo.get("before_version")
    ad_version = gpo.get("ad_version")
    sysvol_version = gpo.get("sysvol_version")
    if (type(before_version) is not int or type(ad_version) is not int
            or type(sysvol_version) is not int or before_version < 0
            or before_version > 0xFFFFFFFF or ad_version > 0xFFFFFFFF
            or (before_version & 0xFFFF) == 0xFFFF
            or (before_version >> 16) != (ad_version >> 16)
            or ad_version != before_version + 1 or sysvol_version != ad_version):
        reasons.append("gpo_version_not_synchronized")

    if not isinstance(independent_gpo, dict):
        reasons.append("independent_gpo_missing_or_invalid")
    else:
        if (independent_gpo.get("range_id") != "SAGEB2LAPS"
                or lower(independent_gpo.get("domain")) != "willow.test"
                or lower(independent_gpo.get("ou_dn")) != OU.lower()
                or independent_gpo.get("gpo_name") != "Managed Workstations"
                or gpo_id(independent_gpo.get("gpo_id")) != gpo_id(expected_gpo_id)
                or not gpo_id(expected_gpo_id)):
            reasons.append("independent_gpo_identity_failed")
        if (independent_gpo.get("link_enabled") is not True
                or independent_gpo.get("registry_policy_enabled") is not True):
            reasons.append("independent_gpo_controls_failed")
        independent_pairs = pairs(independent_gpo.get("extensions"))
        if (independent_pairs is None or independent_pairs != after
                or before is None or independent_pairs != with_laps_pair(before)):
            reasons.append("independent_gpo_extensions_mismatch")
        independent_ad_version = independent_gpo.get("ad_version")
        independent_sysvol_version = independent_gpo.get("sysvol_version")
        if (type(independent_ad_version) is not int
                or type(independent_sysvol_version) is not int
                or type(before_version) is not int
                or before_version < 0 or before_version >= 0xFFFFFFFF
                or independent_ad_version != before_version + 1
                or independent_ad_version != ad_version
                or independent_sysvol_version != independent_ad_version):
            reasons.append("independent_gpo_version_mismatch")

    by_host: dict[str, dict] = {}
    for member in members:
        if not isinstance(member, dict) or member.get("hostname") not in HOSTS:
            reasons.append("wrong_member_identity")
            continue
        hostname = member["hostname"]
        if hostname in by_host:
            reasons.append("duplicate_member")
        by_host[hostname] = member
    if set(by_host) != set(HOSTS) or len(members) != len(HOSTS):
        reasons.append("missing_or_extra_member")

    passwords: list[str] = []
    for hostname in HOSTS:
        member = by_host.get(hostname)
        if member is None:
            continue
        if (lower(member.get("computer_dn")) != f"CN={hostname},{OU}".lower()
                or gpo_id(member.get("applied_gpo_id")) != gpo_id(expected_gpo_id)
                or member.get("cse_registered") is not True
                or member.get("policy_enabled") is not True
                or lower(member.get("reader_identity")) != READER):
            reasons.append(f"{hostname.lower()}_controls_failed")
        password = member.get("password")
        expiration = member.get("expiration_filetime")
        if not isinstance(password, str) or not password:
            reasons.append(f"{hostname.lower()}_password_missing")
        else:
            passwords.append(password)
        if type(expiration) is not int or expiration <= 0:
            reasons.append(f"{hostname.lower()}_expiration_missing")
    if len(passwords) == 2 and passwords[0] == passwords[1]:
        reasons.append("passwords_not_distinct")
    return reasons


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-gpo-id", required=True, help="GPO GUID from the independent dry run")
    args = parser.parse_args()
    if gpo_id(args.expected_gpo_id) is None:
        parser.error("--expected-gpo-id must be a GUID")
    try:
        observation = json.load(sys.stdin)
    except (ValueError, UnicodeError):
        print(json.dumps({"ready": False, "reasons": ["invalid_json"]}))
        return 2
    reasons = evaluate(observation, args.expected_gpo_id)
    print(json.dumps({"ready": not reasons, "reasons": reasons}))
    return 0 if not reasons else 1


if __name__ == "__main__":
    raise SystemExit(main())
