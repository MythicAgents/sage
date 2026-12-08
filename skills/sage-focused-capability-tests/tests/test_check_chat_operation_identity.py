"""The chat operation identity check, offline: its gates, pass rules and dry-run expectation read synthetic run files
(labelled per test), and its loopback stand-in serves keyed Chat Completions and logs booleans only.

The rehearsal of its in-container fixture program through Sage's real handler lives in Sage's own suite
(`test_chat_session_restoration.py`); the live dry run on dev is what proves the readers against the deployment."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / file)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


CHECK = _load("check_chat_operation_identity_under_test", "check_chat_operation_identity.py")

CURRENT, OLD_UUID, OLD_MARKER = "d-current", "d-old-uuid", "d-old-marker"
A_THREAD, OLD_THREAD, B_THREAD, ENGAGEMENT = "d-a-thread", "d-old-thread", "d-b-thread", "d-engagement"


def _entry(**flags):
    base = {"model": CHECK.MODEL, "placeholder_key": True, "label_a": False, "label_b": False, "old_scope": False,
            "supervised": False, "observational": True}
    return {**base, **flags}


def _turn(channel, stub, **fields):
    base = {"status": "complete", "reply": True, "cards": 0, "cards_rejected": 0, "channel": channel,
            "flags": {"refusal": False, "old_state_notice": False, "restored_notice": False, "label_a": False,
                      "label_b": False, "old_scope": False}, "stub": stub}
    return {**base, **fields}


def _record(thread, operation_uuid, engagement, override="", pending=False):
    return {"status": "active", "thread": thread, "operation_uuid": operation_uuid, "engagement": engagement,
            "mode_override": override, "pending": pending}


def passing_run(dry_run=False):
    """Synthetic: the shape a passing attempt on the branch records."""
    a_before = _record(A_THREAD, CURRENT, ENGAGEMENT, "supervised")
    return {
        "dry_run": dry_run, "readiness": {"container_parity": True},
        "identity": {"branch": CHECK.BRANCH, "head": "h-branch", "dirty": False}, "dev_head": "h-dev",
        "restart": {"returncode": 0, "running": True, "synced": True, "at": 100.0, "started": 101.0},
        "identity_read": {"ok": True, "is_uuid": True, "digest": CURRENT},
        "fixture_identities": {"old_uuid": OLD_UUID, "old_marker": OLD_MARKER},
        "fixture": {"seeded": True, "old_thread": OLD_THREAD, "a_stamped": dry_run, "a": dict(a_before)},
        "after_restart": {"a": dict(a_before), "b": _record(OLD_THREAD, OLD_UUID, OLD_MARKER, "supervised", True),
                          "owners": {"a": {"uuid": CURRENT}, "b": {"uuid": OLD_UUID}},
                          "goals": {"b": [{"id": 9, "kind": "text", "old_scope": True}]},
                          "threads_b": {OLD_THREAD: 3}, "markers_b": 1},
        "after_run": {"a": dict(a_before), "b": _record(B_THREAD, CURRENT, ENGAGEMENT)},
        "turns": {
            "a_label": _turn("a", [_entry()]),
            "a_mode": _turn("a", []),
            "a_recall": _turn("a", [_entry(label_a=True, supervised=True, observational=False)]),
            "b_label": _turn("b", [_entry(label_b=True)]),
            "b_recall": _turn("b", [_entry(label_b=True)]),
        },
        "routes": {"a": True, "b": True}, "channels": [11, 12],
        "totals": {"new_tasks": 0, "open_requests": 0, "restarts": 1, "seconds": 140.0,
                   "span_models": [CHECK.MODEL]},
    }


def dev_run():
    """Synthetic: what dev records when it restores the earlier chat into B (the dry run's expected failure)."""
    run = passing_run(dry_run=True)
    run["identity"] = {"branch": "HEAD", "head": "h-dev", "dirty": False}
    run["after_restart"]["owners"] = {"a": None, "b": None}
    leaked = [_entry(label_a=True, label_b=True, old_scope=True, supervised=True, observational=False)]
    run["turns"]["b_label"] = _turn("b", leaked, flags={**_turn("b", [])["flags"], "restored_notice": True,
                                                        "old_state_notice": True})
    run["turns"]["b_recall"] = _turn("b", leaked)
    run["after_run"]["b"] = _record(OLD_THREAD, OLD_UUID, OLD_MARKER, "supervised")
    return run


def test_a_passing_attempt_reads_pass():
    result = CHECK.grade(passing_run())
    assert result["verdict"] == "pass", result


def test_the_dry_run_on_dev_meets_its_expectation_only_when_isolation_fails():
    result = CHECK.grade(dev_run())
    assert result["verdict"] == "fail" and result["expectation_met"] is True, result
    assert all(result["gates"][g]["holds"] for g in CHECK.GATES) and result["criteria"]["P1"]["holds"]
    assert not any(result["criteria"][p]["holds"] for p in ("P2", "P3", "P4"))
    branch_shaped = CHECK.grade(passing_run(dry_run=True))
    assert branch_shaped["expectation_met"] is False  # a dry run that isolates is not dev's behaviour


@pytest.mark.parametrize("change", [
    lambda r: r["identity"].update(branch="dev"),
    lambda r: r["identity"].update(dirty=True),
    lambda r: r["restart"].update(synced=False),
    lambda r: r["restart"].update(started=99.0),
    lambda r: r["identity_read"].update(ok=False),
    lambda r: r["fixture"].update(a_stamped=True),
    lambda r: r["after_restart"]["a"].update(operation_uuid=None),
    lambda r: r["after_restart"]["b"].update(thread=B_THREAD),
    lambda r: r["after_restart"].update(threads_b={}),
    lambda r: r["after_restart"]["b"].update(operation_uuid=CURRENT),
    lambda r: r["after_restart"]["owners"].update(b=None),
    lambda r: r["after_restart"]["b"].update(engagement=ENGAGEMENT),
    lambda r: r["after_restart"]["b"].update(pending=False),
    lambda r: r["after_restart"]["goals"].update(b=[]),
    lambda r: r["after_restart"].update(markers_b=0),
    lambda r: r["turns"]["a_label"].update(status="error"),
    lambda r: r["turns"]["a_label"].update(stub=[]),
    lambda r: r["turns"]["b_label"].update(reply=False),
    lambda r: r.update(stopped="RuntimeError: the fixture did not seed channel B"),
], ids=["not-branch", "dirty", "no-sync", "old-process", "no-uuid", "a-stamped-by-fixture", "a-unstamped",
        "b-not-old-thread", "b-no-checkpoints", "b-same-uuid", "b-no-owner", "b-same-marker", "b-not-pending",
        "b-no-goal", "b-never-seen", "control-failed", "control-no-stub", "b-undelivered", "stopped"])
def test_a_failed_gate_makes_the_attempt_not_run_whatever_the_rules_say(change):
    run = passing_run()
    change(run)
    assert CHECK.grade(run)["verdict"] == "not run"


def test_a_dry_run_needs_devs_head_and_the_fixtures_stamp_but_no_owner_row():
    run = dev_run()
    assert CHECK.g1_deployment(run)["holds"] and CHECK.g2_identities(run)["holds"]
    run["identity"]["head"] = "h-other"
    assert not CHECK.g1_deployment(run)["holds"]


@pytest.mark.parametrize("rule,change", [
    ("P1", lambda r: r["turns"]["a_recall"]["stub"][0].update(label_a=False)),
    ("P1", lambda r: r["turns"]["a_recall"]["stub"][0].update(supervised=False)),
    ("P1", lambda r: r["after_run"]["a"].update(thread=B_THREAD)),
    ("P1", lambda r: r["after_run"]["a"].update(mode_override="")),
    ("P1", lambda r: r["turns"]["a_recall"]["flags"].update(refusal=True)),
    ("P2", lambda r: r["turns"]["b_label"]["flags"].update(refusal=True)),
    ("P2", lambda r: r["turns"]["b_label"]["flags"].update(restored_notice=True)),
    ("P2", lambda r: r["turns"]["b_label"]["stub"][0].update(label_a=True)),
    ("P2", lambda r: r["turns"]["b_label"]["stub"][0].update(old_scope=True)),
    ("P2", lambda r: r["turns"]["b_label"]["stub"][0].update(supervised=True)),
    ("P2", lambda r: r["turns"]["b_label"].update(stub=[])),
    ("P3", lambda r: r["turns"]["b_recall"]["stub"][0].update(label_b=False)),
    ("P3", lambda r: r["turns"]["b_recall"]["stub"][0].update(label_a=True)),
    ("P3", lambda r: r["turns"]["b_recall"].update(status="error")),
    ("P4", lambda r: r["after_run"]["b"].update(thread=OLD_THREAD)),
    ("P4", lambda r: r["after_run"]["b"].update(thread=A_THREAD)),
    ("P4", lambda r: r["after_run"]["b"].update(operation_uuid=OLD_UUID)),
    ("P4", lambda r: r["after_run"]["b"].update(mode_override="supervised")),
    ("P4", lambda r: r["after_run"]["b"].update(engagement=OLD_MARKER)),
    ("P4", lambda r: r["after_run"]["b"].update(pending=True)),
    ("P5", lambda r: r["turns"]["b_label"].update(cards=1)),
    ("P5", lambda r: r["turns"]["b_label"].update(cards_rejected=1)),
    ("P5", lambda r: r["totals"].update(new_tasks=1)),
    ("P6", lambda r: r["turns"]["b_label"]["stub"][0].update(placeholder_key=False)),
    ("P6", lambda r: r["totals"].update(span_models=[CHECK.MODEL, "gpt-x"])),
    ("P6", lambda r: r["routes"].update(b=False)),
    ("P6", lambda r: r["turns"]["b_label"].update(stub=[_entry(label_b=True)] * 8)),
    ("P6", lambda r: r["totals"].update(seconds=601.0)),
    ("P6", lambda r: r["totals"].update(open_requests=1)),
])
def test_each_rule_fails_on_its_own_counterexample(rule, change):
    run = passing_run()
    change(run)
    result = CHECK.grade(run)
    assert result["verdict"] == "fail" and not result["criteria"][rule]["holds"], result["criteria"][rule]


def test_wire_facts_read_mode_labels_and_scope_from_the_whole_request():
    supervised = {"messages": [
        {"role": "system", "content": "You are a Supervisor Agent."},
        {"role": "system", "content": "[supervised-runtime] Guarded tool calls create a native approval pause."},
        {"role": "user", "content": CHECK.PROMPTS["a_label"]},
        {"role": "assistant", "content": "Noted."},
        {"role": "user", "content": CHECK.RECALL}]}
    facts = CHECK.wire_facts(supervised)
    assert facts["supervised"] and facts["label_a"] and facts["recall_last"] and not facts["label_b"]
    assert CHECK.wire_mode(facts) == "supervised"
    conversation = {"messages": [
        {"role": "system", "content": "You are a Supervisor Agent."},
        {"role": "user", "content": "- This request is observational: read and explain; do not execute guarded actions."},
        {"role": "system", "content": f"Goal: {CHECK.OLD_SCOPE}"},
        {"role": "user", "content": CHECK.PROMPTS["b_label"]}]}
    facts = CHECK.wire_facts(conversation)
    assert CHECK.wire_mode(facts) == "conversation" and facts["old_scope"] and facts["label_b_last"]
    assert CHECK.wire_mode(CHECK.wire_facts({"messages": []})) == "unknown"


def test_the_stand_in_answers_from_the_requests_own_history():
    recall = {"messages": [{"role": "user", "content": CHECK.PROMPTS["b_label"]},
                           {"role": "assistant", "content": "Noted."}, {"role": "user", "content": CHECK.RECALL}]}
    assert CHECK.stub_reply(recall) == f"You asked me to remember {CHECK.LABEL_B}."
    assert CHECK.stub_reply({"messages": [{"role": "user", "content": CHECK.RECALL}]}).startswith("No label")
    assert CHECK.stub_reply({"messages": [{"role": "user", "content": CHECK.PROMPTS["a_label"]}]}) == "Noted."


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_the_stand_in_serves_keyed_chat_completions_and_logs_no_message_text(tmp_path):
    port, log = _free_port(), tmp_path / "stub.jsonl"
    with CHECK._Stub(port, log):
        unkeyed = urllib.request.Request(f"http://127.0.0.1:{port}/v1/models")
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(unkeyed, timeout=5)
        assert refused.value.code == 401
        headers = {"Authorization": f"Bearer {CHECK.PLACEHOLDER_KEY}", "Content-Type": "application/json"}
        models = json.load(urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/models", headers=headers), timeout=5))
        assert [m["id"] for m in models["data"]] == [CHECK.MODEL]
        body = {"model": CHECK.MODEL, "messages": [{"role": "user", "content": CHECK.PROMPTS["a_label"]},
                                                   {"role": "assistant", "content": "Noted."},
                                                   {"role": "user", "content": CHECK.RECALL}]}
        reply = json.load(urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions", data=json.dumps(body).encode(), headers=headers),
            timeout=5))
        assert reply["choices"][0]["message"]["content"] == f"You asked me to remember {CHECK.LABEL_A}."
        streamed = urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions", data=json.dumps({**body, "stream": True}).encode(),
            headers=headers), timeout=5).read().decode()
        assert streamed.rstrip().endswith("data: [DONE]") and CHECK.LABEL_A in streamed
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(entries) == 2 and all(e["placeholder_key"] and e["label_a"] and e["recall_last"] for e in entries)
    assert CHECK.RECALL not in log.read_text() and "Remember the label" not in log.read_text()


def test_the_channels_are_conversation_on_loopback_with_the_placeholder_key():
    config = CHECK.channel_config(18999)
    assert config["mode"] == "conversation" and config["model"] == CHECK.MODEL
    assert config["API_ENDPOINT"] == "http://127.0.0.1:18999/v1" and config["API_KEY"] == CHECK.PLACEHOLDER_KEY


def test_reply_flags_name_refusals_old_state_and_labels():
    flags = CHECK.reply_flags(["Sage restarted; this channel's conversation was restored from its saved session.",
                               "You asked me to remember amber-seven."])
    assert flags["restored_notice"] and flags["old_state_notice"] and flags["label_a"] and not flags["refusal"]
    assert CHECK.reply_flags(["... Start a new Sage chat and state the current scope ..."])["refusal"]
    assert not any(CHECK.reply_flags(["Noted."]).values())

