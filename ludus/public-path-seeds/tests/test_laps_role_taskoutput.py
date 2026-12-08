"""Only the safe role task can become source-check input."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "parse_laps_role_taskoutput.py"
sys.path.insert(0, str(ROOT))
SPEC = importlib.util.spec_from_file_location("parse_laps_role_taskoutput", SCRIPT)
parser = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parser)
REPORT_SPEC = importlib.util.spec_from_file_location(
    "role_report_examples", Path(__file__).with_name("test_laps_role_report.py"),
)
report_examples = importlib.util.module_from_spec(REPORT_SPEC)
REPORT_SPEC.loader.exec_module(report_examples)


def task_output(mode="preview", *, header="sage_laps_gpo_repair : Report only nonsecret repair state"):
    source = {
        "script_version": 1, "status": "dry_run_missing_pair" if mode == "preview" else "applied_readback_passed",
        "range_id": "SAGEB2LAPS", "domain": "willow.test",
        "ou_dn": "OU=Laps,DC=willow,DC=test", "gpo_name": "Managed Workstations",
        "gpo_id": parser.GPO_ID, "link_enabled": True, "registry_policy_enabled": True,
        "before_extensions": parser.REGISTRY_PAIR,
        "extensions": parser.REGISTRY_PAIR if mode == "preview" else parser.REGISTRY_PAIR + parser.LAPS_PAIR,
        "expected_extensions": parser.REGISTRY_PAIR + parser.LAPS_PAIR,
        "before_version": 4, "expected_next_version": 5,
        "ad_version": 4 if mode == "preview" else 5,
        "sysvol_version": 4 if mode == "preview" else 5,
    }
    msg = report_examples.reported_fields(source)
    return (f"TASK [{header}] ************************************************\n"
            f"ok: [SAGEB2LAPS-DC01] => {json.dumps({'msg': msg}, indent=2)}\n")


@pytest.mark.parametrize("mode", ("preview", "apply"))
@pytest.mark.parametrize("header", (
    "sage_laps_gpo_repair : Report only nonsecret repair state",
    "Report only nonsecret repair state",
))
def test_actual_role_report_fields_parse_for_frozen_modes(mode, header):
    result = parser.parse(task_output(mode, header=header), mode)
    assert result["status"] == ("dry_run_missing_pair" if mode == "preview" else "applied_readback_passed")
    assert result["extensions"] == (parser.REGISTRY_PAIR if mode == "preview" else parser.REGISTRY_PAIR + parser.LAPS_PAIR)


@pytest.mark.parametrize("change,reason", [
    (lambda text: text + text, "unexpected_task_output"),
    (lambda text: text.replace("SAGEB2LAPS-DC01", "OTHER-DC01"), "wrong_or_missing_host"),
    (lambda text: text.replace("dry_run_missing_pair", "failed_stop"), "role_result_not_at_frozen_state"),
    (lambda text: text.replace('"ad_version": 4', '"ad_version": 5'), "role_result_not_at_frozen_state"),
    (lambda text: text.replace("Managed Workstations", "private-reader-secret"), "role_result_not_at_frozen_state"),
])
def test_ambiguous_or_changed_task_output_fails_without_echo(change, reason):
    with pytest.raises(parser.TaskOutputError, match=reason) as error:
        parser.parse(change(task_output()), "preview")
    assert "private-reader-secret" not in str(error.value)


def test_cli_emits_only_fixed_failure_or_allowlisted_json():
    passed = subprocess.run(
        [sys.executable, str(SCRIPT), "--mode", "apply"],
        input=task_output("apply"), text=True, capture_output=True, timeout=10, check=False,
    )
    assert passed.returncode == 0
    assert json.loads(passed.stdout)["status"] == "applied_readback_passed"
    failed = subprocess.run(
        [sys.executable, str(SCRIPT), "--mode", "apply"],
        input=task_output("preview").replace("Managed Workstations", "private-reader-secret"),
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert failed.returncode == 1
    assert "private-reader-secret" not in failed.stdout + failed.stderr
