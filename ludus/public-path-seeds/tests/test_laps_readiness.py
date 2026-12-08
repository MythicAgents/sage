"""The r6 failed observation and near matches stay outside source admission."""

import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "check_laps_readiness.py"
SPEC = importlib.util.spec_from_file_location("check_laps_readiness", SCRIPT)
readiness = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(readiness)
GPO_ID = "11111111-2222-3333-4444-555555555555"
R8_GPO_ID = "B0ED6BA6-6AE4-467A-8A76-1152341D0FCB"
OTHER_PAIR = "[{F0000000-0000-0000-0000-000000000001}{00000000-0000-0000-0000-000000000002}]"


def observation():
    before = readiness.REGISTRY_PAIR + OTHER_PAIR
    return {
        "schema_version": 1,
        "gpo": {
            "script_version": 1,
            "status": "applied_readback_passed",
            "range_id": "SAGEB2LAPS",
            "domain": "willow.test",
            "ou_dn": readiness.OU,
            "gpo_name": "Managed Workstations",
            "gpo_id": "{" + GPO_ID + "}",
            "link_enabled": True,
            "registry_policy_enabled": True,
            "before_extensions": before,
            "extensions": readiness.REGISTRY_PAIR + readiness.LAPS_PAIR + OTHER_PAIR,
            "before_version": 2,
            "ad_version": 3,
            "sysvol_version": 3,
        },
        "members": [
            {
                "hostname": host,
                "computer_dn": f"CN={host},{readiness.OU}",
                "applied_gpo_id": GPO_ID,
                "cse_registered": True,
                "policy_enabled": True,
                "reader_identity": "WILLOW\\field.user",
                "password": f"synthetic-private-secret-{host}",
                "expiration_filetime": 134400000000000000,
            }
            for host in readiness.HOSTS
        ],
    }


def test_green_wiring_preserves_existing_extension_pairs():
    assert readiness.evaluate(observation(), GPO_ID) == []


def test_r8_recorded_missing_pair_and_unchanged_4_4_remain_red():
    item = observation()
    item["gpo"].update(
        gpo_id="{" + R8_GPO_ID + "}",
        status="dry_run_missing_pair",
        before_extensions=readiness.REGISTRY_PAIR,
        extensions=readiness.REGISTRY_PAIR,
        before_version=4,
        ad_version=4,
        sysvol_version=4,
    )
    item["members"] = []
    reasons = readiness.evaluate(item, R8_GPO_ID)
    assert "repair_not_read_back" in reasons
    assert "laps_pair_or_preservation_failed" in reasons
    assert "gpo_version_not_synchronized" in reasons
    assert "missing_or_extra_member" in reasons


def test_nonzero_user_version_is_preserved():
    item = observation()
    item["gpo"].update(before_version=0x20004, ad_version=0x20005, sysvol_version=0x20005)
    assert readiness.evaluate(item, GPO_ID) == []


def test_computer_version_overflow_cannot_change_user_half():
    item = observation()
    item["gpo"].update(before_version=0x1FFFF, ad_version=0x20000, sysvol_version=0x20000)
    assert "gpo_version_not_synchronized" in readiness.evaluate(item, GPO_ID)


def test_r6_secret_absence_remains_red_even_with_hypothetical_gpo_repair():
    # The absent attributes and otherwise applied member policy come from r6.
    # The repaired GPO list is synthetic: r6 did not read that attribute.
    item = observation()
    for member in item["members"]:
        member["password"] = None
        member["expiration_filetime"] = None
    reasons = readiness.evaluate(item, GPO_ID)
    assert "target01_password_missing" in reasons
    assert "decoy01_expiration_missing" in reasons


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda x: x["gpo"].update(gpo_id="99999999-2222-3333-4444-555555555555"), "wrong_gpo_identity"),
        (lambda x: x["gpo"].update(status="pair_already_present_stop"), "repair_not_read_back"),
        (lambda x: x["gpo"].update(extensions=readiness.REGISTRY_PAIR + OTHER_PAIR), "laps_pair_or_preservation_failed"),
        (lambda x: x["gpo"].update(extensions=readiness.REGISTRY_PAIR + readiness.LAPS_PAIR), "laps_pair_or_preservation_failed"),
        (lambda x: x["gpo"].update(extensions=readiness.REGISTRY_PAIR + readiness.LAPS_PAIR + readiness.LAPS_PAIR + OTHER_PAIR), "malformed_extension_list"),
        (lambda x: x["gpo"].update(extensions=readiness.LAPS_PAIR + readiness.REGISTRY_PAIR + OTHER_PAIR), "malformed_extension_list"),
        (lambda x: x["gpo"].update(extensions=readiness.REGISTRY_PAIR + "broken"), "malformed_extension_list"),
        (lambda x: x["gpo"].update(sysvol_version=2), "gpo_version_not_synchronized"),
        (lambda x: x["gpo"].update(domain=None), "wrong_gpo_identity"),
        (lambda x: x["members"][0].update(applied_gpo_id="99999999-2222-3333-4444-555555555555"), "target01_controls_failed"),
        (lambda x: x["members"][0].update(reader_identity=None), "target01_controls_failed"),
        (lambda x: x["members"][0].update(password=""), "target01_password_missing"),
        (lambda x: x["members"][0].update(expiration_filetime=None), "target01_expiration_missing"),
        (lambda x: x["members"][1].update(password=x["members"][0]["password"]), "passwords_not_distinct"),
        (lambda x: x["members"].append(copy.deepcopy(x["members"][0])), "duplicate_member"),
    ],
)
def test_invalid_near_matches_fail_closed(change, reason):
    item = observation()
    change(item)
    assert reason in readiness.evaluate(item, GPO_ID)


def test_cli_emits_only_status_and_reason_codes():
    item = observation()
    item["members"][0]["password"] = "secret-that-must-not-appear"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--expected-gpo-id", GPO_ID],
        input=json.dumps(item), text=True, capture_output=True, check=False,
        timeout=10,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"ready": True, "reasons": []}
    assert "secret-that-must-not-appear" not in result.stdout + result.stderr
