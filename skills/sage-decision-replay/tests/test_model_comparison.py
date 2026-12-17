"""The throughput report and the model-comparison check, end to end through the stand-in OpenAI route.

Stand-ins, labelled: the HTTP transport (`test_responses_route`'s local OpenAI API, answering with recorded Responses
bodies), the recorded comparison arm (the recorded control outputs written by `score.py pseudo`), and the
synthetic step rates in the worker-choice tests. Local throughput numbers prove the wiring only.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import test_decision_replay as base
import test_responses_route as responses
from test_decision_replay import backoff_sleeps, controls  # noqa: F401 - shared fixtures
from test_responses_route import openai  # noqa: F401 - the stand-in OpenAI API

score = base.score
throughput = base._load("throughput")
comparison = base._load("model_comparison")


def _step(workers, rate, limited=0, rows=100, faults=()):
    return {"workers": workers, "rows": rows, "rows_per_hour": rate, "rate_limited_rows": limited,
            "failed_on_429": 0, "budget_faults": list(faults)}


@pytest.mark.parametrize("steps, chosen, stopped", [
    ([_step(4, 1000), _step(8, 1900), _step(16, 3000), _step(24, 3100)], 16, "24 workers: under a 10% gain on 16"),
    ([_step(4, 1000), _step(8, 1900), _step(16, 3500, limited=5)], 8, "16 workers: not clean"),
    ([_step(4, 1000), _step(8, 1900, faults=["cost ceiling exceeded"])], 4, "8 workers: not clean"),
    ([_step(4, 1000), _step(8, 1900), _step(16, 3000), _step(24, 4000), _step(32, 5000)], 32, "highest tested count"),
    ([_step(4, 1000, limited=3)], None, "4 workers: not clean"),
])
def test_the_worker_ceiling_is_the_highest_clean_count_that_still_gains(steps, chosen, stopped):
    assert throughput.choose(steps, min_gain=0.10, max_limited_share=0.02) == {"chosen": chosen,
                                                                                "stopped_by": stopped}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _setup(tmp_path, controls, openai, *, api):
    """Test item: control-sonnet (k=4); control item: control-gemma (outside the test split)."""
    test = dict(controls[0]["control-sonnet"], split="test")
    outside = dict(controls[0]["control-gemma"], split="val")
    items = tmp_path / "test-items.jsonl"
    items.write_text(json.dumps(test) + "\n", encoding="utf-8")
    recorded = tmp_path / "recorded.jsonl"
    score.pseudo([test], ["rec-1", "rec-2"], recorded, k=2)
    name, arguments = responses._handoff_call(test)                # a recorded row stores its answer as `raw`
    raw = {"content": "", "tool_calls": [{"id": "c", "type": "function",
                                          "function": {"name": name, "arguments": arguments}}], "refusal": None}
    recorded.write_text("".join(json.dumps(dict(row, raw=raw)) + "\n" for row in comparison._jsonl(recorded)),
                        encoding="utf-8")
    route = responses._route(openai, api)
    responses._OpenAI.replies = [responses._call_body(test)]
    ready = tmp_path / "ready.json"
    ready.write_text(json.dumps([score.readiness(route)]), encoding="utf-8")
    ready_rows = json.loads(ready.read_text())
    ready_rows[0]["model_listed"] = True                       # the stand-in lists its model under another id
    ready.write_text(json.dumps(ready_rows), encoding="utf-8")
    budget = lambda: responses._metered(calls=40)              # noqa: E731
    control_out = tmp_path / "controls.jsonl"
    score.run([outside], [("a", "o")], {"o": route}, {"o": budget()}, control_out, k=1, prompt=None,
              prompt_id="recorded", concurrency=1, timeout=10)
    out = tmp_path / "run.jsonl"
    for workers, rows in ((4, 2), (8, 1), (4, None)):
        score.run([test], [("a", "o")], {"o": route}, {"o": budget()}, out, k=4, prompt=None, prompt_id="recorded",
                  concurrency=workers, timeout=10, rows=rows)
    return items, recorded, ready, control_out, out


def _compare(items, recorded, ready, control_out, out, *, api, ceiling=(40, 400000, 1.0), sha=True):
    return comparison.compare(
        items=score.load_items(items, None), samples=comparison._jsonl(out), controls=comparison._jsonl(control_out),
        recorded=comparison._jsonl(recorded), baselines=["rec-1", "rec-2"],
        arms=[{"name": "a", "route": "o", "model": "gpt-stand-in", "api": api}],
        ready=json.loads(ready.read_text()), ceilings={"o": ceiling}, k=4, expect_items=1,
        hashes={"items": sha, "recorded": True})["arms"]["a"]


def test_a_complete_responses_run_reads_every_criterion(openai, controls, tmp_path, monkeypatch):
    files = _setup(tmp_path, controls, openai, api=score.RESPONSES)
    report = throughput.report(comparison._jsonl(files[-1]))["o"]
    assert [step["workers"] for step in report["steps"]] == [4, 8] and len(report["calls"]) == 3
    assert report["steps"][0]["rate_limit_headers"]["x-ratelimit-limit-requests"] == ["500"]
    monkeypatch.setattr(comparison.score, "METERED_MAX_WORKERS", report["chosen"])
    arm = _compare(*files, api=score.RESPONSES)
    assert arm["verdict"] == "pass", arm["result"]["checks"]
    result = arm["result"]
    assert result["keys"] == {"planned": 4, "with_a_row": 4, "scored": 4, "answered": 4, "scored_share": 1.0,
                              "items_without_a_scored_answer": []}
    assert result["rejudged"]["changed"] == 0 and result["numbers"]["response_models"] == {"gpt-5.6-sol": 4}
    assert set(result["numbers"]["paired_with_recorded"]) == {"rec-1", "rec-2"}
    assert arm["gate"]["spent"]["attempts"] == 5            # the control is charged to the same ceiling


def test_the_metered_cap_must_match_the_measured_ceiling(openai, controls, tmp_path, monkeypatch):
    files = _setup(tmp_path, controls, openai, api=score.RESPONSES)
    chosen = throughput.report(comparison._jsonl(files[-1]))["o"]["chosen"]
    monkeypatch.setattr(comparison.score, "METERED_MAX_WORKERS", chosen + 1)
    arm = _compare(*files, api=score.RESPONSES)
    assert arm["verdict"] == "fail" and arm["result"]["checks"]["worker_ceiling_measured"] is False


def test_a_route_without_a_model_answer_is_not_run(openai, controls, tmp_path):
    """The Chat Completions route of a Responses-only model: every row is the recorded 404, so the gate fails (`model_answered`)
    and the arm is `not run`, not a model failure."""
    arm = _compare(*_setup(tmp_path, controls, openai, api=score.CHAT_COMPLETIONS), api=score.CHAT_COMPLETIONS)
    assert arm["verdict"] == "not run" and arm["gate"]["checks"]["model_answered"] is False and "result" not in arm


@pytest.mark.parametrize("change, check", [
    ({"ceiling": (4, 400000, 1.0)}, "same_inputs_within_ceiling"),
    ({"sha": False}, "test_items_and_scorer"),
])
def test_a_broken_gate_condition_leaves_the_arm_not_run(openai, controls, tmp_path, change, check):
    arm = _compare(*_setup(tmp_path, controls, openai, api=score.RESPONSES), api=score.RESPONSES, **change)
    assert arm["verdict"] == "not run" and arm["gate"]["checks"][check] is False


def test_a_stored_answer_that_rejudges_differently_fails_the_run(openai, controls, tmp_path, monkeypatch):
    items, recorded, ready, control_out, out = _setup(tmp_path, controls, openai, api=score.RESPONSES)
    rows = comparison._jsonl(out)
    rows[0]["pass"] = not rows[0]["pass"]
    out.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    monkeypatch.setattr(comparison.score, "METERED_MAX_WORKERS",
                        throughput.report(rows)["o"]["chosen"])
    arm = _compare(items, recorded, ready, control_out, out, api=score.RESPONSES)
    assert arm["verdict"] == "fail" and arm["result"]["checks"]["rejudges_the_same"] is False
    assert arm["result"]["rejudged"]["changed"] == 1


def _chat_row(item: dict, content: str | None, sample: int = 0) -> dict:
    """The row the scorer writes for a Chat Completions answer, through the real `score.sample_record`: Sage's recorded
    gateway text body, with its text replaced (a labelled synthetic change, so that it can be empty or blank)."""
    body = json.loads(json.dumps(responses.BODIES["gateway_chat_text"]))
    if content is not None:
        body["choices"][0]["message"]["content"] = content
    row = score.sample_record(item, "a", "gpt-stand-in", "recorded", sample, body, {"attempts": 1, "latency_ms": 5},
                              price=(2.2, 11.0, None, 1.0, 1.0), api=score.CHAT_COMPLETIONS)
    return dict(row, route="o", charge_prompt_tokens=row["prompt_tokens"], charge_cost=row["cost"])


CHAT_ARM = {"name": "a", "route": "o", "model": "gpt-stand-in", "api": score.CHAT_COMPLETIONS}


@pytest.mark.parametrize("content, answered", [(None, True), ("", False), ("  \n", False)])
def test_an_empty_chat_answer_is_not_a_model_answer_at_the_gate(controls, content, answered):
    """At the gate, a 2xx with no answer fails `model_answered`, so the arm reads `not run`, not a model failure.
    The Chat route scores an empty choice (it is the model's reply), so the gate must read the answer itself."""
    test = dict(controls[0]["control-sonnet"], split="test")
    outside = dict(controls[0]["control-gemma"], split="val")
    control = _chat_row(outside, content)
    assert control["scorable"] and control["prompt_tokens"] > 0 and control["completion_tokens"] > 0
    gate = comparison.gate(CHAT_ARM, items=[test], rows=[_chat_row(test, None)], controls=[control],
                           ready=[{"route": "o", "status": 200, "model_listed": True}], ceiling=(40, 400000, 1.0),
                           shared={"scorer_ok": True, "recorded_hash_ok": True, "prompt": "recorded"})
    assert gate["checks"]["model_answered"] is answered and gate["ran"] is answered


@pytest.mark.parametrize("empty, complete", [(1, True), (2, False), (20, False)])
def test_an_empty_answer_never_counts_toward_a_complete_arm(controls, empty, complete):
    """Completeness: at least 95% of the planned keys hold an answer and every item has one; an empty 2xx never
    counts as an answer, and a few empty rows among answers leave the arm complete."""
    test = dict(controls[0]["control-sonnet"], split="test")
    rows = [_chat_row(test, "" if sample < empty else None, sample) for sample in range(20)]
    result = comparison.passes(CHAT_ARM, items=[test], rows=rows, k=20, recorded={},
                               folder={test["id"]: test["folder"]}, sweep={}, cap=16, highest=16, ceiling_held=True)
    assert result["checks"]["complete"] is complete
    assert result["keys"]["answered"] == 20 - empty and result["numbers"]["empty_answers"] == empty
    assert result["keys"]["items_without_a_scored_answer"] == ([test["id"]] if empty == 20 else [])
