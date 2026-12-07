"""Offline checks for the sender-scoped model-setting check's grading (no Mythic).

Every observation here is synthetic: hand-built rows in the shape the run file records, labelled per test. They prove
the verifier's branches, not Mythic's or Sage's behavior.
"""

from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_sender_model_setting.py"
SPEC = importlib.util.spec_from_file_location("check_sender_model_setting", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

V = check.VALUES


def _row(model: str, *, profile: str = "Sage", key: int = 7) -> dict:
    metadata = check.seed_metadata()
    metadata["config"]["model"] = model
    return {"ai_metadata": metadata, "chat_model": profile, "apitokens_id": key, "locked": False, "archived": False,
            "name": "Sender model check X", "description": "fixture"}


def _gate(sender: str, owner: str, dialog: str) -> dict:
    stored = _row(check.SEED_MODEL)
    return {"expected_sender_role": sender, "expected_key_owner_role": owner, "sender_role": sender,
            "key_owner_role": owner, "bare_status": "complete",
            "bare_reply": f"This chat's model is `{check.SEED_MODEL}` (ui-config).", "stored_model": check.SEED_MODEL,
            "expected_dialog": dialog, "dialog_status": "success" if dialog == "allow" else "error",
            "dialog_error": "" if dialog == "allow" else check.REFUSAL, "dialog_before": stored,
            "dialog_after": copy.deepcopy(stored)}


def _success(before_model: str, value: str) -> dict:
    before, neighbor = _row(before_model), _row(check.SEED_MODEL, key=8)
    return {"status": "complete", "reply": f"Model set to `{value}` in this chat's settings.", "before": before,
            "after": _row(value), "neighbor_before": neighbor, "neighbor_after": copy.deepcopy(neighbor)}


def _refusal(model: str) -> dict:
    before, neighbor = _row(model), _row(check.SEED_MODEL, key=8)
    return {"status": "complete", "reply": f"Mythic did not change this chat's model: {check.REFUSAL}.",
            "before": before, "after": copy.deepcopy(before), "neighbor_before": neighbor,
            "neighbor_after": copy.deepcopy(neighbor)}


def _passing_run() -> dict:
    return {
        "requested_cases": list(check.CASES),
        "cases": {
            "creator": {"gates": {"admin": _gate("admin", "member", "allow")},
                        "steps": {"change": _success(check.SEED_MODEL, V["creator"]),
                                  "readback": {"status": "complete",
                                               "reply": f"This chat's model is `{V['creator']}`."}}},
            "member": {"gates": {"bot": _gate("member", "admin", "refuse")},
                       "steps": {"change": _refusal(check.SEED_MODEL)}},
            "switch": {"gates": {"admin": _gate("admin", "admin", "allow"), "bot": _gate("member", "admin", "refuse")},
                       "steps": {"admin": _success(check.SEED_MODEL, V["switch_admin"]),
                                 "bot": _refusal(V["switch_admin"])}},
        },
        "totals": {"chat_requests": 8, "seconds": 120.0, "llm_spans": 0, "target_tasks": 0, "open_requests": 0},
    }


def test_synthetic_all_cases_meeting_every_rule_pass():
    assert check.grade_run(_passing_run())["verdict"] == "pass"


def test_synthetic_false_success_fails_the_creator_case():
    """Synthetic: the reply claims success but the stored model never changed."""
    run = _passing_run()
    change = run["cases"]["creator"]["steps"]["change"]
    change["after"] = copy.deepcopy(change["before"])
    graded = check.grade_run(run)
    assert graded["verdict"] == "fail"
    assert graded["cases"]["creator"]["criteria"]["change:only_model_changed"] is False


def test_synthetic_dropped_nested_sibling_fails_the_success_rule():
    """Synthetic: the write kept the model but lost a nested config sibling."""
    run = _passing_run()
    del run["cases"]["creator"]["steps"]["change"]["after"]["ai_metadata"]["config"]["fixture_nested_sibling"]
    graded = check.grade_run(run)
    assert graded["verdict"] == "fail"
    assert graded["cases"]["creator"]["criteria"]["change:only_model_changed"] is False


def test_synthetic_switched_profile_fails_the_success_rule():
    """Synthetic: the container profile (chat_model) changed along with the model."""
    run = _passing_run()
    run["cases"]["switch"]["steps"]["admin"]["after"]["chat_model"] = "Sage Watcher"
    assert check.grade_run(run)["cases"]["switch"]["criteria"]["admin:only_model_changed"] is False


def test_synthetic_dropped_top_level_key_fails_and_a_neighbor_change_fails():
    """Synthetic: an unknown top-level key vanished; separately, the other fixture channel changed."""
    run = _passing_run()
    del run["cases"]["member"]["steps"]["change"]["after"]["ai_metadata"]["fixture_top_level_sibling"]
    assert check.grade_run(run)["cases"]["member"]["criteria"]["settings_unchanged"] is False
    run = _passing_run()
    run["cases"]["creator"]["steps"]["change"]["neighbor_after"]["ai_metadata"]["config"]["model"] = "other"
    assert check.grade_run(run)["cases"]["creator"]["criteria"]["change:neighbor_unchanged"] is False


def test_synthetic_member_granted_a_change_fails():
    """Synthetic: the reproduced defect, an ordinary member's change accepted on an admin-keyed channel."""
    run = _passing_run()
    run["cases"]["member"]["steps"]["change"] = _success(check.SEED_MODEL, V["member"])
    graded = check.grade_run(run)
    assert graded["verdict"] == "fail"
    assert graded["cases"]["member"]["criteria"]["reply_refuses"] is False


def test_synthetic_gate_failures_make_the_run_not_run():
    """Synthetic: wrong roles, no delivery, a dialog control with the wrong decision, a step never recorded."""
    for mutate in (
        lambda r: r["cases"]["creator"]["gates"]["admin"].update(sender_role="member"),
        lambda r: r["cases"]["member"]["gates"]["bot"].update(bare_status="error", bare_reply=""),
        lambda r: r["cases"]["member"]["gates"]["bot"].update(dialog_status="success", dialog_error=""),
        lambda r: r["cases"]["member"]["gates"]["bot"].update(dialog_error="missing required scope"),
        lambda r: r["cases"]["switch"]["steps"].pop("bot"),
    ):
        run = _passing_run()
        mutate(run)
        assert check.grade_run(run)["verdict"] == "not run"


def test_synthetic_dialog_control_that_changed_settings_fails_the_gate():
    """Synthetic: the 'unchanged' write-back altered the stored row."""
    run = _passing_run()
    run["cases"]["creator"]["gates"]["admin"]["dialog_after"]["ai_metadata"]["config"]["model"] = "other"
    assert check.grade_run(run)["verdict"] == "not run"


def test_synthetic_a_ceiling_breach_fails_a_run_whose_gates_passed():
    run = _passing_run()
    run["totals"]["llm_spans"] = 1
    assert check.grade_run(run)["verdict"] == "fail"


def test_synthetic_dry_run_reads_only_the_creator_case_and_dev_refusal_fails_it():
    """Synthetic, the dev expectation: the gate passes and the creator's change is refused as the key owner."""
    run = _passing_run()
    run["requested_cases"] = ["creator"]
    run["cases"] = {"creator": run["cases"]["creator"]}
    run["cases"]["creator"]["steps"]["change"] = _refusal(check.SEED_MODEL)
    run["cases"]["creator"]["steps"]["readback"]["reply"] = f"This chat's model is `{check.SEED_MODEL}`."
    graded = check.grade_run(run)
    assert graded["dry_run"] and graded["cases"]["creator"]["ran"] and graded["verdict"] == "fail"


def test_synthetic_full_table_labelled_dry_run_is_reported_as_one():
    run = _passing_run()
    run["dry_run"] = True
    assert check.grade_run(run)["dry_run"] is True
    assert check.grade_run(_passing_run())["dry_run"] is False


def test_changed_paths_names_nested_and_missing_keys():
    assert check.changed_paths({"a": {"b": 1, "c": 2}}, {"a": {"b": 1, "c": 3}}) == ["a.c"]
    assert check.changed_paths({"a": {"b": 1}}, {"a": {}}) == ["a.b"]
    assert check.changed_paths({"a": 1}, {"a": 1}) == []


def test_seed_settings_carry_no_key_and_an_unreachable_endpoint():
    config = check.seed_metadata()["config"]
    assert "API_KEY" not in config and config["API_ENDPOINT"].startswith("http://127.0.0.1:9/")
    assert config["mode"] == "conversation"


def test_declares_model_command_reads_the_stored_definition():
    import json

    definition = {"name": "Sage", "metadata": {"slash_commands": [{"name": "mode"}, {"name": "model"}]}}
    assert check.declares_model_command([json.dumps(definition)])
    definition["metadata"]["slash_commands"] = [{"name": "mode"}]
    assert not check.declares_model_command([definition])
