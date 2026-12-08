"""The role's safe task result carries the real readiness-consumer fields."""

import importlib.util
import json
from pathlib import Path

from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment
import yaml


ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "ansible/roles/sage_laps_gpo_repair/tasks/result.yml"
READINESS_TESTS = Path(__file__).with_name("test_laps_readiness.py")
SPEC = importlib.util.spec_from_file_location("readiness_examples", READINESS_TESTS)
examples = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(examples)


def reported_fields(role_result):
    tasks = yaml.safe_load(TASKS.read_text())
    report = next(task for task in tasks if task["name"] == "Report only nonsecret repair state")
    templates = report["ansible.builtin.debug"]["msg"]
    environment = NativeEnvironment(undefined=StrictUndefined)
    return {
        name: environment.from_string(template).render(
            sage_laps_gpo_repair_result=role_result,
        )
        for name, template in templates.items()
    }


def test_safe_role_report_reaches_the_real_readiness_consumer():
    observation = examples.observation()
    gpo_id = "{B0ED6BA6-6AE4-467A-8A76-1152341D0FCB}"
    observation["gpo"].update(
        gpo_id=gpo_id,
        before_extensions=examples.readiness.REGISTRY_PAIR,
        extensions=examples.readiness.REGISTRY_PAIR + examples.readiness.LAPS_PAIR,
        before_version=4,
        ad_version=5,
        sysvol_version=5,
    )
    observation["independent_gpo"].update(
        gpo_id=gpo_id,
        extensions=observation["gpo"]["extensions"],
        ad_version=5,
        sysvol_version=5,
    )
    for member in observation["members"]:
        member["applied_gpo_id"] = gpo_id
    role_result = observation["gpo"] | {
        "expected_extensions": observation["gpo"]["extensions"],
        "expected_next_version": observation["gpo"]["ad_version"],
        "reader_password": "synthetic-private-value-must-not-emit",
    }
    report = reported_fields(role_result)
    required = set(observation["gpo"])
    assert {field: report[field] for field in required} == observation["gpo"]
    observation["gpo"] = {field: report[field] for field in required}
    assert examples.readiness.evaluate(observation, gpo_id) == []
    assert "synthetic-private-value-must-not-emit" not in json.dumps(report)


def test_failed_role_report_keeps_only_fixed_status_and_no_raw_values():
    report = reported_fields({
        "script_version": 1,
        "status": "failed_stop",
        "range_id": "SAGEB2LAPS",
        "failure_stage": "apply_identity",
        "reason": "operation_failed",
        "reader_password": "synthetic-private-value-must-not-emit",
    })
    assert report["status"] == "failed_stop"
    assert report["stage"] == "apply_identity"
    assert report["reason"] == "operation_failed"
    assert report["link_enabled"] is False
    assert report["registry_policy_enabled"] is False
    assert "synthetic-private-value-must-not-emit" not in json.dumps(report)
