"""auto_policy_run.py: the policy a run asks for reaches the runtime, and the oracle is what the runtime published.

Producer: `policy_metadata` (the channel's ai_metadata). Consumer: the runtime's own `build_model_kwargs`, given a
ChatRequest whose config is that metadata's `config` (Mythic hands a request its channel's config). Oracle: the
runtime's `build_channel_metadata` publishes `cfg_policy`; `resolved_policy` reads it back. The recorded shape is the
`channel_metadata.items` list read from a live Mythic channel on 2026-12-12 (chips only, no config values). Base
configs are synthetic.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from sage_chat.config import build_model_kwargs
from sage_chat.headless import build_chat_request
from sage_chat.metadata import build_channel_metadata

SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "sage-live-runner" / "scripts"
SPEC = importlib.util.spec_from_file_location("auto_policy_run_under_test", SCRIPTS / "auto_policy_run.py")
apr = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = apr
SPEC.loader.exec_module(apr)

BASE = {"config": {"provider": "openai", "model": "gpt-test", "mode": "auto", "autonomous_solve": True, "max_steps": 0,
                   "API_ENDPOINT": "https://route.example/v1"},
        "channel_metadata_display": {"display": ["Policy"]}}
SECRETS = {"API_KEY": "sk-synthetic", "AWS_ACCESS_KEY_ID": "AKIASYNTHETIC", "AWS_SECRET_ACCESS_KEY": "synthetic",
           "AWS_SESSION_TOKEN": "synthetic"}
RECORDED_ITEMS = [
    {"key": "channel_id", "label": "Channel", "value": "3", "order": 0, "color": "neutral"},
    {"key": "active_agent", "label": "Agent", "value": "Supervisor", "order": 1, "color": "info"},
    {"key": "cfg_policy", "label": "Policy", "value": "hybrid", "order": 2, "color": "info"},
    {"key": "cfg_mode", "label": "Mode", "value": "supervised", "order": 3, "color": "info"},
    {"key": "rounds", "label": "Rounds", "value": 13, "order": 30, "color": None},
]


@pytest.mark.parametrize("policy", ["llm", "symbolic", "hybrid"])
def test_the_requested_policy_reaches_the_runtime_over_its_environment_default(policy, monkeypatch):
    other = next(p for p in apr.POLICY_MODES if p != policy)
    monkeypatch.setenv("SAGE_POLICY_MODE", other)
    metadata, dropped = apr.policy_metadata(policy, BASE)
    assert dropped == []
    assert {k: v for k, v in metadata["config"].items() if k != "policy_mode"} == BASE["config"]
    assert metadata["channel_metadata_display"] == BASE["channel_metadata_display"]
    assert "policy_mode" not in BASE["config"]  # the base is not mutated
    kwargs = build_model_kwargs(build_chat_request("objective", config=metadata["config"]))
    assert kwargs["policy_mode"] == policy


def test_without_the_option_the_environment_decides(monkeypatch):
    monkeypatch.setenv("SAGE_POLICY_MODE", "symbolic")
    kwargs = build_model_kwargs(build_chat_request("objective", config=BASE["config"]))
    assert kwargs["policy_mode"] == "symbolic"


def test_an_unknown_policy_is_refused():
    with pytest.raises(ValueError):
        apr.policy_metadata("greedy", BASE)


def test_a_base_that_is_not_an_auto_channel_is_refused():
    with pytest.raises(ValueError):
        apr.policy_metadata("llm", {"config": {**BASE["config"], "mode": "supervised"}})


def test_the_channel_carries_no_model_credential_and_keeps_bloodhound_settings():
    base = {**BASE, "config": {**BASE["config"], **SECRETS}}
    metadata, dropped = apr.policy_metadata("hybrid", base, extra_config={"BLOODHOUND_URL": "http://bh.example:8083"})
    assert dropped == sorted(SECRETS)
    assert not set(SECRETS) & set(metadata["config"])
    assert all(value not in json.dumps(metadata) for value in SECRETS.values())
    assert metadata["config"]["BLOODHOUND_URL"] == "http://bh.example:8083"
    assert set(SECRETS) <= set(base["config"])  # the base is not mutated


def test_the_identity_check_names_what_was_sent_in_native_chats_form():
    metadata, _ = apr.policy_metadata("llm", BASE)
    identity = apr.expected_identity(metadata)
    assert identity == apr.nc._chat_runtime_identity_from_metadata(metadata)
    assert identity["model"] == "gpt-test" and identity["provider"] == "openai" and identity["route"]


@pytest.mark.parametrize("policy", ["llm", "symbolic", "hybrid"])
def test_the_oracle_reads_what_the_runtime_publishes(policy):
    model = SimpleNamespace(policy_mode=policy, mode="auto", model="gpt-test", channel_id=9)
    published = build_channel_metadata(model)
    assert apr.resolved_policy({"channel_metadata": published}) == policy
    assert apr.resolved_policy(json.dumps({"channel_metadata": published})) == policy


def test_the_oracle_reads_the_recorded_channel_shape_and_nothing_else():
    assert apr.resolved_policy({"config": {"policy_mode": "llm"}, "channel_metadata": {"items": RECORDED_ITEMS}}) == "hybrid"
    # The requested config is never the oracle: with no published chip there is no resolved policy.
    assert apr.resolved_policy({"config": {"policy_mode": "llm"}}) is None
    assert apr.resolved_policy({"channel_metadata": {"items": [i for i in RECORDED_ITEMS if i["key"] != "cfg_policy"]}}) is None
    assert apr.resolved_policy(None) is None


def test_the_run_log_is_what_the_auto_grader_reads():
    log = apr.run_log(start_at="2026-12-12T10:00:00+00:00", protocol="p-auto", callback=4, baseline=17, policy="llm",
                      channel=12, request=40, sent_at="2026-12-12T10:00:01+00:00", end_at="2026-12-12T11:00:00+00:00",
                      status="completed", resolved="llm", result="completed")
    assert [e["event"] for e in log] == ["start", "send", "end"]
    assert log[0] == {"at": "2026-12-12T10:00:00+00:00", "event": "start", "protocol": "p-auto", "channel": 12,
                      "callback": "4", "task_baseline": 17, "policy_requested": "llm"}
    assert log[1]["segment"] == "auto" and log[1]["request"] == 40
    assert log[2]["policy_resolved"] == "llm"
    # A run that never started a request still ends its log, so the failure is recorded.
    failed = apr.run_log(start_at="a", protocol="p", callback=4, baseline=0, policy="llm", channel=None, request=None,
                         sent_at=None, end_at="b", status="", resolved=None, result="error")
    assert [e["event"] for e in failed] == ["start", "end"]


def test_run_refuses_without_the_autonomous_acknowledgement(capsys):
    assert apr.main(["run", "--prompt", "x", "--policy-mode", "llm", "--callback", "1", "--protocol", "p",
                     "--log", "unused.jsonl"]) == 2
    assert "refused" in capsys.readouterr().out
