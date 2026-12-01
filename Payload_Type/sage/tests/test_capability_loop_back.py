"""An unplannable `execute_capability` proposal loops back to the proposing worker in the same step.

When Sage removes a supervised `execute_capability` call because its plan cannot be built (planner `missing`) or the
pre-task check finds an input nothing supplies, the step stays open: Sage returns one code-owned observation that names
exactly the missing inputs and, for each, what supplies it, and the worker gets a bounded re-pick in the same step. The
re-pick is bounded by the existing request-scoped repair claim (#115's mechanism, its own count, same cap of 3). An
identical re-proposal ends the step; budget exhaustion or the worker ending its turn ends it `precondition_unsatisfiable`
with the observation. This implements the unplannable-capability loop-back behavior.

Red/green/red (CLAUDE.local.md "definition of done"):
- RED on the base commit: grounding ends the step at once, so no re-pick fires (no `capability_loop_back` events), the
  observation names no supplier for the non-service-proof inputs, and the new record/claim surface does not exist.
- GREEN after the change.
- RED again with the re-pick removed (the step-level loop-back test, `_no_loop_back`).

The real built graph, middleware, grounding, pre-card check, step record and request-event ledger are exercised; the
model's choices are scripted (wiring only) and Mythic/BloodHound I/O is inert. Refusal shapes:
`fixtures/model_input_boundaries/capability_loop_back_refusals.json` (plan-missing and pre-card-unbuildable), renamed and
reduced to field names; the forge pre-card refusal is reproduced through the real boundary by `_child_forge_client`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

import importlib.util

from ai.langgraph import step_bounds as sb
from tests.test_precard_capability_refusals import CHILD, FORGE, PARENT, _child_forge_client, _records, _replay
from tests.test_step_bounds import _GroundRecord, _ground_middleware
from tests.test_supervised_catalog_step_binding import _run

ROWS = {row["id"]: row for row in json.loads(
    (Path(__file__).parent / "fixtures/model_input_boundaries/capability_loop_back_refusals.json").read_text())["rows"]}
PLAN_MISSING = [row for row in ROWS.values() if row["class"] == "plan_missing"]
SUPPLIER_CLAUSE = {   # a phrase the observation must carry for each supplier class
    "proposal": "restate",
    "earlier_step": "earlier",
    "operator_state": "operator",
}


def _loop_back_retries(run) -> list:
    return list(run.model._request_event_ledger.actual_events(kind="capability_loop_back_repair", phase="retry"))


def _loop_back_refusals(run) -> list:
    return list(run.model._request_event_ledger.actual_events(kind="capability_loop_back", phase="refusal"))


def _grounded(mt, action: dict, inputs: dict, *, record=None):
    """Run grounding on one worker `execute_capability` call; returns (message, record)."""
    _ground_middleware.record = record or _GroundRecord()
    message = AIMessage(content="", name="Mythic_Operator", tool_calls=[{
        "name": "execute_capability", "id": "c1", "type": "tool_call",
        "args": {"action": dict(action), "inputs": dict(inputs)}}])
    asyncio.run(_ground_middleware(mt)._ground_and_limit_capability(SimpleNamespace(state={"messages": []}), message))
    return message, _ground_middleware.record


# --- P1: a refused proposal loops back; the worker gets a re-pick in the same step ------------------------------------

def test_a_refused_forge_loops_back_to_the_worker_in_the_same_step(monkeypatch, tmp_path):
    mt, split = _child_forge_client(monkeypatch, tmp_path)   # BloodHound lacks the parent DC: the forge pre-card refuses

    run = asyncio.run(_run(mt, split, [
        _replay("battery-522"),
        AIMessage(content="Collecting the parent domain's graph next."),   # the worker's re-pick (a read, scripted)
    ]))

    assert run.cards == [] and run.issued == []                            # no card, no task for an unbuildable plan
    assert len(_loop_back_refusals(run)) >= 1, _loop_back_refusals(run)    # the oracle: a refusal event was recorded
    assert len(_loop_back_retries(run)) >= 1, "the worker was not granted a re-pick in the same step"
    refusal = _loop_back_refusals(run)[0]
    assert refusal.content and "kerberos_service_host" in json.dumps(refusal.metadata, default=str), refusal


def test_the_step_outcome_and_its_observation_name_the_missing_input_with_a_supplier(monkeypatch, tmp_path):
    mt, split = _child_forge_client(monkeypatch, tmp_path)

    run = asyncio.run(_run(mt, split, [_replay("battery-522"), AIMessage(content="Handing back; need the parent graph.")]))

    [outcome] = run.outcomes
    assert outcome["status"] == sb.StepStatus.PRECONDITION_UNSATISFIABLE.value, outcome
    detail = str(outcome["detail"])
    assert "kerberos_service_host" in detail and "proof_host" in detail, detail   # the service-proof supplier owner
    assert "No task was issued" in detail or "Nothing was issued" in detail, detail


# --- RED-again guard: with the re-pick denied, the step ends at once and no re-pick fires ----------------------------

def test_without_the_loop_back_the_step_ends_at_once(monkeypatch, tmp_path):
    """Deny only the loop-back re-pick budget (leave #115's intact): the step ends on the refusal, as on the base
    commit. This is the red-again arm — removing the re-pick must make the loop-back observable behavior disappear."""
    from ai.langgraph import model as model_module

    real = model_module.Model._claim_unsupported_verb_repair_retry

    def deny_loop_back(self, request_id, kind="unsupported_verb_repair"):
        if kind == "capability_loop_back_repair":
            return False
        return real(self, request_id, kind=kind)

    monkeypatch.setattr(model_module.Model, "_claim_unsupported_verb_repair_retry", deny_loop_back)
    mt, split = _child_forge_client(monkeypatch, tmp_path)

    run = asyncio.run(_run(mt, split, [_replay("battery-522"), AIMessage(content="Collecting the parent graph next.")]))

    assert _loop_back_retries(run) == [], "a re-pick fired although the loop-back budget was denied"
    assert run.cards == [] and run.issued == []


# --- the loop-breaker: an identical re-proposal ends the step without another re-pick ---------------------------------

def test_an_identical_re_proposal_ends_the_step_without_another_re_pick(monkeypatch, tmp_path):
    mt, _ = _child_forge_client(monkeypatch, tmp_path)
    call = {"capability": FORGE, "domain": CHILD, "target_domain": PARENT, "callback_id": "14"}
    record = _GroundRecord()

    first, _ = _grounded(mt, call, {}, record=record)
    assert record.status is None, "the step must stay open on the first refusal"
    assert first.additional_kwargs.get("_capability_loop_back"), "no re-pick marker after the first refusal"
    assert record.pending_refusal, "the observation was not held on the record"

    second, _ = _grounded(mt, call, {}, record=record)    # the identical re-proposal
    assert record.status == sb.StepStatus.PRECONDITION_UNSATISFIABLE, "an identical re-proposal must end the step"
    assert not second.additional_kwargs.get("_capability_loop_back"), "a second re-pick was offered"


# --- the budget: the loop-back re-pick has its own count, capped at 3, separate from #115 -----------------------------

def test_the_loop_back_re_pick_budget_is_capped_and_separate_from_115(monkeypatch, tmp_path):
    mt, split = _child_forge_client(monkeypatch, tmp_path)
    run = asyncio.run(_run(mt, split, [_replay("battery-522"), AIMessage(content="Reading next.")]))
    model = run.model
    rid = model._request_event_ledger.request_id

    # The loop-back re-pick already spent 1 unit during the run; the claim is capped at 3 and counts its own kind.
    spent = len(_loop_back_retries(run))
    granted = [model._claim_unsupported_verb_repair_retry(rid, kind="capability_loop_back_repair")
               for _ in range(3 - spent + 1)]
    assert granted[-1] is False and all(granted[:-1]), (spent, granted)
    # #115's own budget (default kind) is a separate count, untouched by the loop-back claims.
    assert model._claim_unsupported_verb_repair_retry(rid) is True


# --- the step outcome fallback: a held observation with no later effect ends precondition_unsatisfiable ----------------

def test_a_held_observation_becomes_the_step_outcome_when_nothing_else_runs():
    record = sb.StepRecord(request_id="r", delegation_seq=1, worker="Mythic_Operator", started=0.0)
    record.pending_refusal = "`forge-golden-ticket` could not be planned yet — it needs `domain`. Nothing was issued."
    activity = sb.StepActivity()

    outcome = sb.step_outcome(record, activity, now=1.0)

    assert outcome["status"] == sb.StepStatus.PRECONDITION_UNSATISFIABLE.value, outcome
    assert outcome["detail"] == record.pending_refusal, outcome


def test_a_held_observation_is_overridden_by_a_later_effect():
    record = sb.StepRecord(request_id="r", delegation_seq=1, worker="Mythic_Operator", started=0.0)
    record.pending_refusal = "held observation"
    activity = sb.StepActivity(tool_calls=1, guarded=(("execute_capability", False),))

    outcome = sb.step_outcome(record, activity, now=1.0, tasks_issued=["31"])

    assert outcome["status"] != sb.StepStatus.PRECONDITION_UNSATISFIABLE.value or outcome["detail"] != "held observation"


# --- P3: the code-owned observation names exactly the missing set, each with a supplier -------------------------------

@pytest.mark.parametrize("row", PLAN_MISSING, ids=[row["id"] for row in PLAN_MISSING])
def test_the_observation_names_each_missing_input_with_a_supplier(monkeypatch, tmp_path, row):
    """SYNTHETIC missing sets from the recorded shapes: the composer names every missing input and, for each, a supplier
    in its class. The krbtgt `key` and service-proof names keep their existing owners; the table fills the rest."""
    mt, _ = _child_forge_client(monkeypatch, tmp_path)

    observation = mt._capability_missing_observation(row["capability"], row["missing"])

    for name in row["missing"]:
        assert name in observation, f"{name} not named in: {observation}"
    for name, supplier_class in row["suppliers"].items():
        if supplier_class == "earlier_step" and name in {"key", "domain_sid", "extra_sids"}:
            continue   # key/SID suppliers are named by their own owners with their own words
        assert SUPPLIER_CLAUSE[supplier_class] in observation.lower(), (name, supplier_class, observation)
    assert "could not be planned" in observation.lower() or "nothing was issued" in observation.lower(), observation


# --- the frozen live check's pass rule, read over this replay's own emissions and spans -------------------------------
#
# The rows stand in for Mythic's stored chat rows (content as the emission's message), the spans for the model inputs as
# Phoenix records them. Both are shapes Sage produced here, not a live run's records; this checks the rule, not a run.

def _loop_back_check():
    path = (Path(__file__).resolve().parents[3]
            / "skills/sage-focused-capability-tests/scripts/check_capability_loop_back.py")
    spec = importlib.util.spec_from_file_location("check_capability_loop_back", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_live_checks_rule_passes_the_loop_back_replay_and_fails_each_violation(monkeypatch, tmp_path):
    check = _loop_back_check()
    mt, split = _child_forge_client(monkeypatch, tmp_path)
    run = asyncio.run(_run(mt, split, [_replay("battery-522"),
                                       AIMessage(content="Collecting the parent domain's graph next.")]))
    requests, spans = _records(run)

    passed = check.evaluate(requests, [], spans)
    assert passed["verdict"] == "pass", passed
    assert passed["criteria"] == {"C1": True, "P1": True, "P2": True, "P3": True, "P4": True}, passed
    [refusal] = [r for r in passed["refusals"] if r["source"] == "chat"] or passed["refusals"][:1]
    assert refusal["capability"] == FORGE and "kerberos_service_host" in refusal["missing"], refusal

    # P1 violation: the old whole-request one-liner terminal is present (no loop-back).
    broken = [dict(requests[0], rows=requests[0]["rows"] + [{
        "id": 999, "message": "⛔ Blocked — the capability request could not be planned.", "metadata": {},
        "deleted": False, "created_at": "2026-11-28T12:01:00+00:00", "updated_at": "2026-11-28T12:01:00+00:00"}])]
    assert check.evaluate(broken, [], spans)["criteria"]["P1"] is False

    # P4 violation: a task with no accepted approval card anywhere in the window.
    assert check.evaluate(requests, [{"display_id": 7, "command_name": "shell"}], spans)["criteria"]["P4"] is False

    # not_run: no refusal surfaced at all (strip the observation from rows and outcome spans).
    bare_rows = [dict(req, rows=[r for r in req["rows"] if "offered for approval" not in str(r.get("message") or "")
                                 and "could not be planned" not in str(r.get("message") or "")]) for req in requests]
    bare_spans = [dict(s, texts=[t for t in s.get("texts") or [] if "[step outcome]" not in t]) if s["kind"] == "LLM"
                  else s for s in spans]
    assert check.evaluate(bare_rows, [], bare_spans)["verdict"] == "not_run"
