"""A power request needs exact authenticated range readback to count."""

import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "check_laps_range_state.py"
SPEC = importlib.util.spec_from_file_location("check_laps_range_state", SCRIPT)
state = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(state)


def observation(powered_on: bool) -> dict:
    return {
        "rangeID": state.RANGE_ID,
        "rangeNumber": state.RANGE_NUMBER,
        "rangeState": "SUCCESS",
        "VMs": [
            {"name": name, "proxmoxID": identifier, "poweredOn": powered_on}
            for name, identifier in reversed(list(state.VMS.items()))
        ],
    }


@pytest.mark.parametrize("power", ("on", "off"))
def test_exact_map_and_power_readback_passes_in_any_row_order(power):
    assert state.evaluate(observation(power == "on"), power) == []


@pytest.mark.parametrize("mutation,reason", [
    (lambda value: value.update(rangeID="OTHER"), "wrong_range_identity_or_state"),
    (lambda value: value.update(rangeNumber=18), "wrong_range_identity_or_state"),
    (lambda value: value.update(rangeState="DEPLOYING"), "wrong_range_identity_or_state"),
    (lambda value: value["VMs"][0].update(proxmoxID=193), "wrong_vm_identity"),
    (lambda value: value["VMs"][0].update(name=[]), "wrong_vm_identity"),
    (lambda value: value["VMs"][0].update(poweredOn=False), "wrong_power_state"),
    (lambda value: value["VMs"].pop(), "missing_or_extra_vm"),
    (lambda value: value["VMs"].append(copy.deepcopy(value["VMs"][0])), "duplicate_vm"),
])
def test_wrong_or_partial_range_readback_fails(mutation, reason):
    value = observation(True)
    mutation(value)
    assert reason in state.evaluate(value, "on")


def test_numeric_selector_success_cannot_substitute_for_name_readback():
    value = observation(False)
    assert "wrong_power_state" in state.evaluate(value, "on")


def test_cli_reads_json_without_echoing_range_input():
    value = observation(False)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--expect-power", "off"],
        input=json.dumps(value), text=True, capture_output=True, timeout=10, check=False,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"ready": True, "reasons": []}
    value["VMs"][0]["name"] = "other-range-secret-label"
    failed = subprocess.run(
        [sys.executable, str(SCRIPT), "--expect-power", "off"],
        input=json.dumps(value), text=True, capture_output=True, timeout=10, check=False,
    )
    assert failed.returncode == 1
    assert "other-range-secret-label" not in failed.stdout + failed.stderr
