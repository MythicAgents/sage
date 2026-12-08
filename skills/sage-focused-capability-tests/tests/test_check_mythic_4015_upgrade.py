"""The Mythic 4.0.15 upgrade check, offline: its pass rules, gates and verdicts read recorded-shape run files, and its
loopback stand-in answers each graph role with the step and task call Sage's offline human-led case drives to a card.

The run files here are synthetic (labelled per test); the live dry run on 4.0.12 is what proves the readers and the
stand-in against the deployed Sage."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import sys
import threading
import urllib.request

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str, file: str, folder: Path = _SCRIPTS):
    spec = importlib.util.spec_from_file_location(name, folder / file)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


CHECK = _load("check_mythic_4015_upgrade_under_test", "check_mythic_4015_upgrade.py")


def _load_test(name: str, file: str):
    """Another check's test module, for its fixtures."""
    return _load(name, file, Path(__file__).resolve().parent)

CALLBACK, HOST = 2, "WS01"
SERVER_STARTED = 1_800_000_000.0


def _state(version: str = "4.0.12", migration: str = "003003028_3.3.28.sql") -> dict:
    return {
        "version": version, "migrations": ["003003027_3.3.27.sql", migration] if migration.endswith("28.sql")
        else ["003003027_3.3.27.sql", "003003028_3.3.28.sql", migration],
        "operation": {"id": 1, "name": "Operation Test"},
        "ids": {"operation": [1], "callback": [1, 2], "task": [10, 11, 12], "credential": [5], "payload": [3, 4],
                "chat_channel": [7, 8]},
        # id, type, active: two persistent keys, one expired task key, one OnStart key active at the read
        "tokens": [[20, "api", True], [21, "user", False], [22, "task", False], [23, "on_start", True],
                   [24, "chat", True]],
        "bpi": {"3": 12, "4": 12},
        "callback": {"display_id": CALLBACK, "active": True, "last_checkin": SERVER_STARTED + 30},
        "sage_container": {"running": True},
        "sage_on_start": SERVER_STARTED + 20,
    }


def _catalog() -> dict:
    return {"commands": {
        "apollo:whoami": {"parameters": []},
        "apollo:link": {"parameters": [
            {"group": "Default", "name": "connection_info", "type": "AgentConnect", "required": True}]},
        "apollo:pth": {"parameters": [
            {"group": "NTLM", "name": "ntlm", "type": "String", "required": True},
            {"group": "AES128", "name": "domain", "type": "String", "required": False}]},
    }}


def _watcher(ok: bool = True) -> dict:
    return {"connected": ok, "effective_equals_closure": ok, "error": None if ok else "PermissionError",
            "reads": {name: {"ok": ok, "error": None} for name in ("callbacks", "tasks", "findings_channel")}}


def _passing_run(*, dry_run: bool = False) -> dict:
    """Synthetic: an attempt in which every gate and rule holds."""
    baseline = {"at": 100.0, "callback": CALLBACK, "state": _state(),
                "probe": {"catalog": _catalog(), "classes": {"11": {"class": "terminal_success", "recorded": True,
                                                                    "settling": False}}, "t0": {"id": 11}},
                "watcher": _watcher(), "readiness": {"items": {"clock": True, "foothold": False, "ludus": True}}}
    after_state = _state("4.0.15", "003003029_3.3.29.sql")
    after_state["ids"]["task"].append(13)
    after_state["tokens"] = [[20, "api", True], [21, "user", False], [22, "task", False], [23, "on_start", False],
                             [24, "chat", True], [30, "on_start", True], [31, "api", True]]
    run = {
        "callback": CALLBACK, "operation_id": 1, "dry_run": dry_run, "started_at": 200.0, "baseline": baseline,
        "after": {"server_started": SERVER_STARTED, "state": after_state,
                  "graphql": {"image": "mythic_graphql", "metadata_matches_target": True, "engine": "v2.51.9"},
                  "readiness": {"items": {"clock": True, "foothold": False, "ludus": True}}},
        "probe": {"catalog": copy.deepcopy(_catalog()), "classes": copy.deepcopy(baseline["probe"]["classes"])},
        "uuid": {"first": {"ok": True, "is_uuid": True, "digest": "abc123"},
                 "second": {"ok": True, "is_uuid": True, "digest": "abc123"}},
        "watcher": _watcher(),
        "p4": {"first": {"status": "complete", "reply": True},
               "restart": {"returncode": 0, "synced": True, "running": True},
               "second": {"status": "complete", "reply": True}},
        "p5": {"cards_seen": 1, "card": {"tool_name": CHECK.TASK_TOOL, "command": "whoami", "status": "pending"},
               "accepted": True, "request_status": "complete", "task_class": "terminal_success",
               "tasks": [{"display_id": 13, "command": "whoami", "callback": CALLBACK, "completed": True,
                          "responses": 1, "subtasks": 0}],
               "transport": {"holds": True, "reasons": []}, "endpoint_is_stub": True, "span_models": [CHECK.MODEL],
               "stub_requests": 5, "stub_placeholder_key_all": True},
        "totals": {"new_tasks": 1},
    }
    if not dry_run:
        run["dry_run_record"] = {"expectation_met": True}
    return run


FROZEN_PASS = {"285": {"verdict": "pass", "dry_run": False, "started_at": SERVER_STARTED + 60},
               "286": {"verdict": "pass", "dry_run": False, "started_at": SERVER_STARTED + 90}}


# --- verdicts ------------------------------------------------------------------------------------

def test_a_passing_attempt_reads_pass():
    result = CHECK.grade(_passing_run(), FROZEN_PASS)
    assert result["verdict"] == "pass", result["detail"]
    assert all(result["gates"].values()) and all(result["criteria"].values())


def test_a_failed_gate_makes_the_attempt_not_run_whatever_the_rules_say():
    run = _passing_run()
    run["after"]["state"]["version"] = "4.0.12"
    assert CHECK.grade(run, FROZEN_PASS)["verdict"] == "not run"


def test_a_failed_rule_behind_passing_gates_reads_fail():
    run = _passing_run()
    run["p4"]["second"]["status"] = "error"
    result = CHECK.grade(run, FROZEN_PASS)
    assert result["verdict"] == "fail" and result["criteria"]["P4"] is False


def test_the_dry_run_on_4012_meets_its_expectation_only_with_g2_and_p2_failing():
    """Synthetic 4.0.12 dry run: no upgrade, so the version gate and the uuid read fail; every other reader holds."""
    run = _passing_run(dry_run=True)
    run["after"]["state"] = copy.deepcopy(run["baseline"]["state"])
    run["after"]["graphql"] = {"image": CHECK.RC8_GRAPHQL, "metadata_matches_target": False}
    run["uuid"] = {"first": {"ok": False, "error": "TransportQueryError"}, "second": {"ok": False}}
    result = CHECK.grade(run)
    assert result["verdict"] == "dry run"
    assert result["expectation_met"] is True, {**result["gates"], **result["criteria"]}
    run["p5"]["accepted"] = False
    assert CHECK.grade(run)["expectation_met"] is False, "a broken P5 reader must fail the dry run"


def test_a_dry_run_on_an_upgraded_server_does_not_meet_the_expectation():
    """G2 passing on a dry run means it did not run on 4.0.12."""
    assert CHECK.grade(_passing_run(dry_run=True))["expectation_met"] is False


# --- gates ---------------------------------------------------------------------------------------

def test_g1_needs_a_4012_baseline_taken_before_the_run_and_an_attempt_needs_the_dry_run_record():
    run = _passing_run()
    assert CHECK.g1_baseline(run)["holds"]
    no_record = copy.deepcopy(run)
    no_record.pop("dry_run_record")
    assert not CHECK.g1_baseline(no_record)["holds"]
    late = copy.deepcopy(run)
    late["baseline"]["at"] = 300.0
    assert not CHECK.g1_baseline(late)["holds"]
    upgraded = copy.deepcopy(run)
    upgraded["baseline"]["state"] = _state("4.0.15", "003003029_3.3.29.sql")
    assert not CHECK.g1_baseline(upgraded)["holds"], "a baseline taken after the upgrade is not B"


@pytest.mark.parametrize("change", ["version", "migration", "rc8_image", "metadata"])
def test_g2_needs_the_version_the_migration_and_a_graphql_image_serving_the_target_metadata(change):
    after = copy.deepcopy(_passing_run()["after"])
    assert CHECK.g2_upgraded(after)["holds"]
    if change == "version":
        after["state"]["version"] = "4.0.12"
    elif change == "migration":
        after["state"]["migrations"] = after["state"]["migrations"][:-1]
    elif change == "rc8_image":
        after["graphql"]["image"] = CHECK.RC8_GRAPHQL
    else:
        after["graphql"]["metadata_matches_target"] = False
    assert not CHECK.g2_upgraded(after)["holds"]


def test_g3_needs_sages_onstart_sync_after_the_server_started():
    after = copy.deepcopy(_passing_run()["after"])
    assert CHECK.g3_synced(after)["holds"]
    after["state"]["sage_on_start"] = SERVER_STARTED - 5
    assert not CHECK.g3_synced(after)["holds"], "an OnStart token minted before the upgrade is not a sync after it"
    after["state"]["sage_on_start"] = None
    assert not CHECK.g3_synced(after)["holds"]


def test_g4_needs_a_checkin_after_the_start_and_t0_read_with_bs_class():
    run = _passing_run()
    assert CHECK.g4_control(run)["holds"]
    stale = copy.deepcopy(run)
    stale["after"]["state"]["callback"]["last_checkin"] = SERVER_STARTED - 1
    assert not CHECK.g4_control(stale)["holds"]
    reclassed = copy.deepcopy(run)
    reclassed["probe"]["classes"]["11"]["class"] = "unknown"
    assert not CHECK.g4_control(reclassed)["holds"]


# --- pass rules ----------------------------------------------------------------------------------

def test_p1_ignores_tokens_mythic_expires_at_start_and_tokens_created_after_b():
    run = _passing_run()
    assert CHECK.p1_data_kept(run["baseline"]["state"], run["after"]["state"])["holds"]


@pytest.mark.parametrize("change", ["api_key_revoked", "user_token_revived", "task_gone", "bpi_merged",
                                    "operation_renamed", "channel_gone"])
def test_p1_fails_on_each_class_of_lost_or_changed_data(change):
    run = _passing_run()
    after = run["after"]["state"]
    if change == "api_key_revoked":  # the 2026-11-24 upgrade's break: persistent keys revoked
        after["tokens"][0] = [20, "api", False]
    elif change == "user_token_revived":
        after["tokens"][1] = [21, "user", True]
    elif change == "task_gone":
        after["ids"]["task"].remove(11)
    elif change == "bpi_merged":
        after["bpi"]["4"] = 11
    elif change == "operation_renamed":
        after["operation"] = {"id": 1, "name": "Other"}
    else:
        after["ids"]["chat_channel"] = [8]
    assert not CHECK.p1_data_kept(run["baseline"]["state"], after)["holds"]


def test_p2_needs_a_uuid_that_reads_the_same_after_the_restart():
    first = {"ok": True, "is_uuid": True, "digest": "abc"}
    assert CHECK.p2_uuid(first, {"ok": True, "is_uuid": True, "digest": "abc"})["holds"]
    assert not CHECK.p2_uuid(first, {"ok": True, "is_uuid": True, "digest": "abd"})["holds"]
    assert not CHECK.p2_uuid({**first, "is_uuid": False}, first)["holds"]
    assert not CHECK.p2_uuid({"ok": False, "error": "TransportQueryError"}, None)["holds"]


def test_p3_is_order_insensitive_and_lists_each_difference():
    before = _catalog()
    reordered = {"commands": dict(reversed(list(copy.deepcopy(before["commands"]).items())))}
    reordered["commands"]["apollo:pth"]["parameters"].reverse()
    assert CHECK.p3_catalog(before, reordered)["holds"]
    changed = copy.deepcopy(before)
    changed["commands"]["apollo:link"]["parameters"][0]["type"] = "LinkInfo"
    result = CHECK.p3_catalog(before, changed)
    assert not result["holds"]
    assert result["detail"]["only_before"] == [["apollo:link", "Default", "connection_info", "AgentConnect", True]]
    assert result["detail"]["only_after"] == [["apollo:link", "Default", "connection_info", "LinkInfo", True]]
    dropped = copy.deepcopy(before)
    dropped["commands"].pop("apollo:whoami")
    assert not CHECK.p3_catalog(before, dropped)["holds"], "a command no longer loaded is a difference"
    assert not CHECK.p3_catalog(before, {"error": "TransportQueryError"})["holds"]
    assert not CHECK.p3_catalog({"commands": {}}, {"commands": {}})["holds"], "an empty catalog proves nothing"


def test_p4_needs_both_replies_and_a_recorded_sync_after_the_restart():
    record = _passing_run()["p4"]
    assert CHECK.p4_restart(record)["holds"]
    unsynced = copy.deepcopy(record)
    unsynced["restart"]["synced"] = False
    assert not CHECK.p4_restart(unsynced)["holds"]


@pytest.mark.parametrize("change", ["two_tasks", "other_callback", "no_output", "card_store", "class",
                                    "other_model", "no_placeholder", "endpoint", "not_accepted"])
def test_p5_fails_on_each_broken_link_of_the_supervised_task(change):
    record = _passing_run()["p5"]
    assert CHECK.p5_supervised(record, CALLBACK)["holds"]
    record = copy.deepcopy(record)
    if change == "two_tasks":
        record["tasks"].append(dict(record["tasks"][0], display_id=14))
    elif change == "other_callback":
        record["tasks"][0]["callback"] = 1
    elif change == "no_output":
        record["tasks"][0]["responses"] = 0
    elif change == "card_store":
        record["transport"] = {"holds": False, "reasons": ["the lifecycle card's output differs"]}
    elif change == "class":
        record["task_class"] = "unknown"
    elif change == "other_model":
        record["span_models"] = [CHECK.MODEL, "gpt-x"]
    elif change == "no_placeholder":
        record["stub_placeholder_key_all"] = False
    elif change == "endpoint":
        record["endpoint_is_stub"] = False
    else:
        record["accepted"] = False
    assert not CHECK.p5_supervised(record, CALLBACK)["holds"]


def test_p6_needs_a_working_watcher_of_bs_class():
    assert CHECK.p6_watcher(_watcher(), _watcher())["holds"]
    assert not CHECK.p6_watcher(_watcher(False), _watcher(False))["holds"], "equal failures are not a pass"
    partial = _watcher()
    partial["reads"]["tasks"]["ok"] = False
    assert not CHECK.p6_watcher(_watcher(), partial)["holds"]


def test_p7_reads_both_frozen_checks_run_after_the_upgrade():
    assert CHECK.p7_frozen(FROZEN_PASS, SERVER_STARTED)["holds"]
    early = copy.deepcopy(FROZEN_PASS)
    early["285"]["started_at"] = SERVER_STARTED - 10
    assert not CHECK.p7_frozen(early, SERVER_STARTED)["holds"], "a 4.0.12 run of a frozen check is not P7"
    assert not CHECK.p7_frozen({"285": FROZEN_PASS["285"]}, SERVER_STARTED)["holds"]
    failed = copy.deepcopy(FROZEN_PASS)
    failed["286"]["verdict"] = "fail"
    assert not CHECK.p7_frozen(failed, SERVER_STARTED)["holds"]


def test_p7_refuses_a_frozen_check_run_its_own_grader_marks_partial(tmp_path):
    """A frozen check's dry run is not that check passing, even when its verdict reads `pass`.

    The #286 check graded by its own `grade_run` on its own passing fixture, cut to the `creator` case: the verdict is
    `pass` but `dry_run` is true, because `member`, the case that tests the sender rule, never ran. Synthetic case
    data (the #286 tests' fixture); the grader and the run-file reader are the real ones.
    """
    sender = _load("check_sender_model_setting_for_p7", "check_sender_model_setting.py")
    fixture = _load_test("test_check_sender_model_setting_for_p7", "test_check_sender_model_setting.py")

    def run_file(run: dict, name: str) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps({"started_at": SERVER_STARTED + 90, "verify": sender.grade_run(run)}))
        return path

    partial = fixture._passing_run()
    partial["requested_cases"] = ["creator"]
    partial["cases"] = {"creator": partial["cases"]["creator"]}
    assert sender.grade_run(partial)["verdict"] == "pass", "the grader itself reads a creator-only run as pass"

    full_286 = CHECK.frozen_entry(json.loads(run_file(fixture._passing_run(), "full.json").read_text()),
                                  tmp_path / "full.json")
    partial_286 = CHECK.frozen_entry(json.loads(run_file(partial, "partial.json").read_text()),
                                     tmp_path / "partial.json")
    passing_285 = {"verdict": "pass", "started_at": SERVER_STARTED + 60, "dry_run": False}

    assert CHECK.p7_frozen({"285": passing_285, "286": full_286}, SERVER_STARTED)["holds"]
    assert not CHECK.p7_frozen({"285": passing_285, "286": partial_286}, SERVER_STARTED)["holds"]
    unlabelled = {k: v for k, v in full_286.items() if k != "dry_run"}
    assert not CHECK.p7_frozen({"285": passing_285, "286": unlabelled}, SERVER_STARTED)["holds"], \
        "a run file that does not say it was a full run is not read as one"


def test_p8_tolerates_range_failures_that_fail_the_same_way():
    before = {"items": {"clock": True, "foothold": False}}
    assert CHECK.p8_readiness(before, {"items": {"clock": True, "foothold": False}})["holds"]
    assert not CHECK.p8_readiness(before, {"items": {"clock": False, "foothold": False}})["holds"]
    assert not CHECK.p8_readiness({"items": {}}, {"items": {}})["holds"]


# --- the stand-in --------------------------------------------------------------------------------

def _body(tools: list[str], messages: list[dict]) -> dict:
    return {"model": CHECK.MODEL, "messages": messages,
            "tools": [{"type": "function", "function": {"name": name}} for name in tools]}


PROMPT = {"role": "user", "content": CHECK.PROMPT.format(callback=CALLBACK)}


def test_the_stand_in_hands_the_supervisor_step_to_the_mythic_operator_with_the_offline_cases_brief():
    reply = CHECK.stub_decision(_body(["transfer_to_Mythic_Operator", "respond_to_user"], [PROMPT]), CALLBACK, HOST)
    assert reply["name"] == "transfer_to_Mythic_Operator"
    offline = _load("run_offline_human_led_case_for_4015", "run_offline_human_led_case.py")
    expected = {**offline.TASK_BRIEF, "callback_display_id": CALLBACK, "targets": [HOST]}
    assert {k: reply["arguments"][k] for k in expected} == expected
    assert set(reply["arguments"]) - set(expected) == {"handoff_title", "handoff_instruction"}


def test_the_stand_in_worker_calls_the_task_tool_then_closes():
    offline = _load("run_offline_human_led_case_for_4015", "run_offline_human_led_case.py")
    reply = CHECK.stub_decision(_body([CHECK.TASK_TOOL], [PROMPT]), CALLBACK, HOST)
    assert reply == {"kind": "tool", "name": CHECK.TASK_TOOL,
                     "arguments": {**offline.EXPECTED["args"], "callback_display_id": CALLBACK}}
    answered = [PROMPT, {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": CHECK.TASK_TOOL}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "done"}]
    assert CHECK.stub_decision(_body([CHECK.TASK_TOOL], answered), CALLBACK, HOST)["kind"] == "text"
    handback = CHECK.stub_decision(_body([CHECK.TASK_TOOL, "handback_to_supervisor"], answered), CALLBACK, HOST)
    assert handback["name"] == "handback_to_supervisor" and handback["arguments"]["outcome"] == "complete"


def test_the_stand_in_closes_the_supervisor_after_the_step_and_ignores_other_prompts():
    outcome = {"role": "user", "content": "[step outcome] complete"}
    reply = CHECK.stub_decision(_body(["transfer_to_Mythic_Operator", "respond_to_user"], [PROMPT, outcome]),
                                CALLBACK, HOST)
    assert reply["name"] == "respond_to_user"
    other = {"role": "user", "content": "Run whoami on callback 9."}
    assert CHECK.stub_decision(_body(["transfer_to_Mythic_Operator"], [other]), CALLBACK, HOST)["kind"] == "text"


def test_the_stand_in_serves_chat_completions_and_logs_no_message_text(tmp_path):
    """Loopback only: the stand-in's own socket on 127.0.0.1."""
    log = tmp_path / "stub.jsonl"
    server = CHECK.make_stub_server(0, log, CALLBACK, HOST)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5) as response:
            assert [m["id"] for m in json.load(response)["data"]] == [CHECK.MODEL]
        body = json.dumps(_body([CHECK.TASK_TOOL], [PROMPT])).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=body, method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": f"Bearer {CHECK.PLACEHOLDER_KEY}"})
        with urllib.request.urlopen(request, timeout=5) as response:
            call = json.load(response)["choices"][0]["message"]["tool_calls"][0]["function"]
        assert call["name"] == CHECK.TASK_TOOL and json.loads(call["arguments"])["command"] == "whoami"
    finally:
        server.shutdown()
        server.server_close()
    entry = json.loads(log.read_text().splitlines()[-1])
    assert entry["placeholder_key"] is True and entry["reply"] == CHECK.TASK_TOOL
    assert "whoami" not in log.read_text(), "the log carries no message text"


def test_the_stand_in_channel_targets_loopback_with_the_placeholder_key():
    config = CHECK.stub_channel_config(8765)
    assert config["API_ENDPOINT"] == "http://127.0.0.1:8765/v1" and config["API_KEY"] == CHECK.PLACEHOLDER_KEY
    assert config["mode"] == "supervised" and config["model"] == CHECK.MODEL


def test_a_docker_start_time_reads_as_utc_epoch():
    assert CHECK._epoch("2027-01-15T08:00:00.123456789Z") == pytest.approx(1_800_000_000.123456)
    assert CHECK._epoch("0001-01-01T00:00:00Z") is not None and CHECK._epoch("garbage") is None


# --- readiness -----------------------------------------------------------------------------------

def _now_state(age: float = 30, active: bool = True) -> dict:
    return {"now": SERVER_STARTED + 1000, "callback": {"active": active, "last_checkin": SERVER_STARTED + 1000 - age}}


def test_readiness_passes_a_complete_baseline_and_a_live_callback():
    assert CHECK.baseline_blockers(_passing_run(), _now_state()) == []


@pytest.mark.parametrize("change", ["stale_callback", "inactive_callback", "no_t0", "no_catalog", "watcher_rejected",
                                    "no_readiness"])
def test_readiness_blocks_each_lab_gap_that_would_sink_the_attempt(change):
    """Recorded 2026-12-07 on the 4.0.12 lab: the callback was about 22 h stale and the Watcher's key was refused."""
    run, state = _passing_run(), _now_state()
    if change == "stale_callback":
        state = _now_state(age=22 * 3600)
    elif change == "inactive_callback":
        state = _now_state(active=False)
    elif change == "no_t0":
        run["baseline"]["probe"]["t0"] = {"id": None}
    elif change == "no_catalog":
        run["baseline"]["probe"]["catalog"] = {"error": "TransportQueryError"}
    elif change == "watcher_rejected":
        run["baseline"]["watcher"] = {"connected": False, "effective_equals_closure": False, "reads": {},
                                      "error": "WatcherConfigurationError"}
    else:
        run["baseline"]["readiness"] = {"items": {}}
    blockers = CHECK.baseline_blockers(run, state)
    assert len(blockers) == 1, blockers
