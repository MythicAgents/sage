"""Supervised and auto take their steps through one request-step driver; the lanes differ only by policy.

Real: ``Model`` with its compiled Supervisor/worker graph (static breaks around every worker), the handoff tool and
brief check, the worker wrapper, the HITL middleware and native approval path, the ``AutonomousController`` loop,
the shared stall detector (``worker_outcome.StepStallDetector``) and the shared objective proof
(``engagement_state.objective_proof``). Substituted: the chat model (scripted; it proves wiring, not model choice),
Mythic's transport and its stored ledger rows (the external boundary), and the frontier lane's capability sink.

The driver is observed through its own seam calls (``AutonomousController._seam`` is wrapped, never replaced), which
is also what the live check joins in Phoenix: each selection and each executed step is a driver seam.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langgraph.types import Command

from ai.langgraph import autonomous_controller as ctrl
from ai.langgraph import engagement_state as es
from ai.langgraph import model as model_module
from ai.langgraph import worker_outcome as wo
from tests.goal_lanes import EACH_PROMPT_GOAL
from tests.test_autonomous_controller_wiring import (  # noqa: F401  (autouse BloodHound contract)
    _bare_model,
    _connected_ingest_ready_bloodhound,
    _state_with_remote_exec,
)
from tests.test_operator_handoff_routing import _assemble, _model as _routing_model
from tests.test_scripted_handoff import _Harness, _READ_BRIEF, drive_request
from tests.test_supervisor_approval_card_decisions import (  # noqa: F401  (fixture)
    CLOSING,
    _run as _run_episode,
    episode,
)


class _DriverLog(list):
    """Driver seam calls as (lane policy, seam name), in order; ``results`` holds each driver run's result."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[ctrl.ControllerResult] = []


@pytest.fixture
def driver_log(monkeypatch):
    log = _DriverLog()
    results = log.results
    seam, run = ctrl.AutonomousController._seam, ctrl.AutonomousController.run

    async def recording_seam(self, thunk, name, annotate=None):
        policy = getattr(self, "_step_policy", None)
        log.append(("frontier" if policy is None else type(policy).__name__, name))
        return await seam(self, thunk, name, annotate)

    async def recording_run(self):
        result = await run(self)
        results.append(result)
        return result

    monkeypatch.setattr(ctrl.AutonomousController, "_seam", recording_seam)
    monkeypatch.setattr(ctrl.AutonomousController, "run", recording_run)
    return log


def _graph_seams(log) -> list[str]:
    return [name for policy, name in log if policy == "_GraphStepPolicy"]


def _handoff(n: int, title: str) -> AIMessage:
    """A distinct Supervisor delegation (distinct titles, so none is an answered-step repeat)."""
    return AIMessage(content="", tool_calls=[{
        "name": "transfer_to_Mythic_Operator",
        "args": {"handoff_title": title, "handoff_instruction": f"{title}: report what callback 3 shows.",
                 **_READ_BRIEF},
        "id": f"call_handoff_{n}", "type": "tool_call",
    }])


# --- both lanes, one driver ------------------------------------------------------------------------------------

def test_a_supervised_request_takes_each_step_through_the_shared_driver(driver_log):
    harness = _Harness([_handoff(1, "check callbacks"), AIMessage(content="Callback 3 is alive."),
                        AIMessage(content="One callback is alive.")])
    asyncio.run(harness.run("Are any callbacks alive?", assisted=True))

    seams = _graph_seams(driver_log)
    assert seams.count("execute") == 1, seams          # exactly the one admitted assignment ran as a step
    assert seams.count("policy_select") == 2, seams    # the Supervisor's handoff, then its closing
    for index, name in enumerate(seams):
        if name == "policy_select":                    # the stop policy is read before every selection
            assert seams[index - 1] == "objective_met", seams
    [result] = [r for r in driver_log.results if r.transactions and r.transactions[0]["kind"] == "delegation"]
    assert result.status == ctrl.STATUS_ANSWERED


def test_a_frontier_request_takes_its_steps_through_the_same_driver(driver_log):
    calls: list = []
    model = _bare_model(json.dumps({"ok": True}), _state_with_remote_exec(), calls)
    asyncio.run(model._run_autonomous_controller("obtain administrative control of essos.local"))

    assert calls, "the frontier lane executed no capability"
    frontier = [name for policy, name in driver_log if policy == "frontier"]
    assert "execute" in frontier and "objective_met" in frontier
    # The same driver class ran both lanes; only the step policy differs.
    assert {policy for policy, _ in driver_log} == {"frontier"}


# --- one assignment never schedules the next -------------------------------------------------------------------

def test_a_worker_transfer_returns_to_the_driver_before_the_next_worker_runs(driver_log):
    model = _routing_model()
    events: list[str] = []

    async def operator(_state):
        events.append("node:operator")
        return Command(goto="Mythic_Payload")

    async def payload(_state):
        events.append("node:payload")
        return {}

    async def supervisor(_state):
        events.append("node:supervisor")
        return Command(goto="__end__")

    graph = _assemble(model, operator, payload, supervisor)
    seam = ctrl.AutonomousController._seam

    async def interleaved(self, thunk, name, annotate=None):
        events.append(f"seam:{name}")
        return await seam(self, thunk, name, annotate)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ctrl.AutonomousController, "_seam", interleaved)
        asyncio.run(drive_request(model, model.state, {"configurable": {"thread_id": "shared-transfer"}}))

    assert graph is model.graph
    between = events[events.index("node:operator") + 1:events.index("node:payload")]
    # The operator's direct transfer is not a schedule of its own: control came back to the driver, which read
    # the stop policy and took the transfer as the next step's selection before the payload worker ran.
    assert "seam:objective_met" in between and "seam:policy_select" in between, events
    assert events.count("node:payload") == 1 and events[-1] != "node:payload"


def test_a_static_step_break_is_never_read_as_an_approval_card():
    harness = _Harness([_handoff(1, "check callbacks"), AIMessage(content="ok"), AIMessage(content="done")])
    thread = "shared-static-break"

    async def first_phase():
        model = harness._build(harness.script)
        model._rebuild_graph()
        outcome = await model._run_graph_phase(model.state, thread)
        return model, outcome, await model._hitl_interrupt_pending(thread), await model._graph_pending_nodes(thread)

    model, outcome, card_pending, pending = asyncio.run(first_phase())
    assert outcome == "break"                       # the Supervisor's handoff returned control to the driver
    assert pending == ("Mythic_Operator",)          # ... with the admitted worker pending, not yet run
    assert card_pending is False                    # and the break carries no approval interrupt
    assert not model.state.get("mythic_operator_messages") or all(
        getattr(message, "type", "") != "ai" for message in model.state["mythic_operator_messages"]
    )


# --- the stall detector is one, with each lane's progress rule ---------------------------------------------------

@pytest.fixture
def long_requests(monkeypatch):
    from tests import test_scripted_handoff as harness_module
    monkeypatch.setattr(harness_module, "_RECURSION_LIMIT", 60)


def _analysis_script(count: int, closing: str) -> list[AIMessage]:
    script: list[AIMessage] = []
    for n in range(1, count + 1):
        script += [_handoff(n, f"analyse {n}"), AIMessage(content=f"Analysis {n}: nothing to task yet.")]
    return script + [AIMessage(content=closing)]


def test_repeated_non_progressing_delegations_halt_once_at_the_existing_cap(driver_log, long_requests):
    harness = _Harness(_analysis_script(wo.DELEGATION_NEUTRAL_CAP + 2, "never reached"))
    asyncio.run(harness.run("Analyse callback 3.", assisted=True))

    seams = _graph_seams(driver_log)
    assert seams.count("execute") == wo.DELEGATION_NEUTRAL_CAP, seams   # halted at the cap, not later
    [result] = [r for r in driver_log.results if r.transactions and r.transactions[0]["kind"] == "delegation"]
    assert result.status == ctrl.STATUS_NO_PROGRESS
    assert harness.model._stop_reason == model_module.STOP_REASON_NO_PROGRESS


def test_analysis_steps_are_neutral_and_do_not_halt_below_the_neutral_cap(driver_log, long_requests):
    # Today's rule, unchanged: a Supervisor turn that ends in plain text is itself a neutral return, so four
    # analysis steps plus the closing stay one below the cap.
    harness = _Harness(_analysis_script(wo.DELEGATION_NEUTRAL_CAP - 2, "Here is the analysis."))
    asyncio.run(harness.run("Analyse callback 3.", assisted=True))

    seams = _graph_seams(driver_log)
    assert seams.count("execute") == wo.DELEGATION_NEUTRAL_CAP - 2
    [result] = [r for r in driver_log.results if r.transactions and r.transactions[0]["kind"] == "delegation"]
    assert result.status == ctrl.STATUS_ANSWERED      # the closing ended it, not a false stall
    assert not harness.model._stop_requested


def test_the_frontier_lane_keeps_its_effect_rule_and_run_scope_in_the_shared_detector():
    """Capability steps keep today's rule and limit, and today's scope: each controller run (an approval resume
    starts one) counts from zero in the request's one detector."""
    detector = wo.StepStallDetector()
    state = _state_with_remote_exec()

    class _NoEffect:
        name = "adcs-ca-private-key-export"
        target = "braavos"
        preconditions: list = []
        effects = ["adcs-ca-private-key:essos.local"]

    def run_once(max_cycles: int):
        controller = ctrl.AutonomousController(
            observe=lambda: state,
            execute=lambda _action: {"ok": True},
            frontier_fn=lambda _state: [_NoEffect()],
            config=ctrl.ControllerConfig(max_cycles=max_cycles, max_no_effect_cycles=2, token_budget=None,
                                         wall_clock_budget_s=None),
            stall_detector=detector,
        )
        return asyncio.run(controller.run())

    assert run_once(1).status == ctrl.STATUS_MAX_CYCLES     # one verified no-effect step, below the limit
    assert detector.no_effect == 1
    assert run_once(1).status == ctrl.STATUS_MAX_CYCLES     # a new run (e.g. after Accept) counts from zero
    assert run_once(5).status == ctrl.STATUS_NO_PROGRESS    # within one run the existing limit still halts
    assert detector.no_effect == 2


# --- one objective-complete check -------------------------------------------------------------------------------

def _remote_exec_state(objective: str) -> es.EngagementState:
    state = _state_with_remote_exec()
    return es.EngagementState(objective=objective, footholds=state.footholds, hops=state.hops, graph_facts=[])


@pytest.mark.parametrize("objective", [
    "Obtain remote execution on braavos.essos.local",
    "Get remote exec on BRAAVOS in ESSOS",
])
def test_a_remote_execution_objective_is_proved_and_rendered_with_its_evidence(objective):
    proof = es.objective_proof(_remote_exec_state(objective))
    assert proof is not None and proof["kind"] == "remote_execution"
    report = model_module._render_objective_proof(proof)
    assert "verified remote execution" in report and "remote-exec:braavos@essos.local" in report


def test_an_unproved_or_other_host_objective_is_not_complete():
    assert es.objective_proof(_remote_exec_state("Obtain remote execution on meereen.essos.local")) is None
    assert not es.objective_proved(_remote_exec_state("obtain administrative control of sevenkingdoms.local"))


def test_the_frontier_stop_and_the_graph_stop_read_the_same_proof(driver_log):
    """Proof recorded before the request starts stops it before any selection, in the frontier lane."""
    calls: list = []
    model = _bare_model(json.dumps({"ok": True}), _remote_exec_state("Obtain remote execution on braavos"), calls)
    asyncio.run(model._run_autonomous_controller("Obtain remote execution on braavos"))

    assert calls == []
    frontier = [name for policy, name in driver_log if policy == "frontier"]
    assert "policy_select" not in frontier and "execute" not in frontier
    assert driver_log.results[-1].status == ctrl.STATUS_COMPLETE


# --- approval stays the shared lifecycle's; every resume returns into the driver ---------------------------------

@pytest.mark.parametrize("action", ["accept", "reject", "respond"])
def test_an_approval_resume_continues_the_request_through_the_driver(episode, driver_log, action):
    async def body():
        card = await episode.open_card()
        opened = len(driver_log.results)
        await episode.chat.chat(episode.decision(card, action, response="Not now." if action == "respond" else ""))
        resumed = driver_log.results[opened:]
        assert resumed, "the decision did not resume the request through the step driver"
        assert resumed[-1].status == ctrl.STATUS_ANSWERED
        assert episode.reads == (1 if action == "accept" else 0)
        terminals = episode.terminals()
        assert len(terminals) == 1
        if action == "accept":
            assert terminals[0]["content"].strip() == CLOSING
    _run_episode(episode, body)


def test_a_replayed_decision_resumes_nothing(episode, driver_log):
    async def body():
        card = await episode.open_card()
        await episode.chat.chat(episode.decision(card, "accept"))
        after_first = len(driver_log.results)
        await episode.chat.chat(episode.decision(card, "accept"))
        assert len(driver_log.results) == after_first      # no second driver run, no second read
        assert episode.reads == 1
    _run_episode(episode, body)


# --- recorded frontier selections reach the driver unchanged ----------------------------------------------------

_POLICY_ROWS = json.loads(
    (Path(__file__).parent / "fixtures" / "model_input_boundaries" / "controller_policy_decisions.json").read_text()
)["rows"]


def _recorded_candidates(row: dict) -> list[SimpleNamespace]:
    return [SimpleNamespace(name=c["name"], target=c.get("target", ""), preconditions=c.get("preconditions", []),
                            effects=c.get("effects", []), operational_cost=c.get("operational_cost"),
                            reason=c.get("reason", ""))
            for c in row["candidates"]]


def _replay_selection(row: dict, reply: str, *, episode: str = "episode-recorded", decided_episode: str | None = None):
    from ai.langgraph import policy as policy_module

    candidates = _recorded_candidates(row)
    # Built as supervised goal chat builds it (model.py): every singleton is judged by the model before a card.
    backend = policy_module.HybridPolicy(lambda _request: reply, provider="openai", model_id=row["model"],
                                         consult_model_for_singleton=True)
    driver = ctrl.AutonomousController(observe=lambda: None, execute=lambda _a: {"ok": True},
                                       policy_backend=backend, objective=row["objective"], episode_id=episode)
    if decided_episode is not None:
        original = backend.select

        async def other_episode(**kwargs):
            return await original(**{**kwargs, "episode_id": decided_episode})
        backend.select = other_episode  # type: ignore[method-assign]
    selected, decision = asyncio.run(driver._policy_select(_remote_exec_state(row["objective"]), candidates, []))
    return candidates, selected, decision


@pytest.mark.parametrize("row", _POLICY_ROWS, ids=[str(r["phoenix_span_id"]) for r in _POLICY_ROWS])
def test_a_recorded_frontier_selection_reaches_the_driver_as_the_same_candidate(row):
    from ai.langgraph import policy as policy_module

    candidates, selected, decision = _replay_selection(row, row["reply"])
    assert [policy_module.semantic_candidate_id(c) for c in candidates] == [c["candidate_id"] for c in row["candidates"]]
    assert selected is not None, decision
    assert policy_module.semantic_candidate_id(selected) == row["selected_candidate_id"]
    assert decision.disposition == "select"


@pytest.mark.parametrize("row", _POLICY_ROWS[:2], ids=[str(r["phoenix_span_id"]) for r in _POLICY_ROWS[:2]])
@pytest.mark.parametrize("near_match", ["other_candidate", "execute_disposition", "other_episode"])
def test_a_near_match_of_a_recorded_selection_selects_nothing(row, near_match):
    reply, decided_episode = row["reply"], None
    if near_match == "other_candidate":
        reply = reply.replace(row["selected_candidate_id"], row["selected_candidate_id"][:-1] + "0"
                              if not row["selected_candidate_id"].endswith("0") else row["selected_candidate_id"][:-1] + "1")
    elif near_match == "execute_disposition":
        reply = reply.replace('"disposition": "select"', '"disposition": "execute"')
    else:
        decided_episode = "episode-of-another-request"
    _candidates, selected, _decision = _replay_selection(row, reply, decided_episode=decided_episode)
    assert selected is None


# --- what each entry records stays as before ---------------------------------------------------------------------

def test_a_new_request_does_not_copy_the_continuation_flag_into_the_model_state(driver_log):
    """The main path never mirrored request-control flags from graph events; only the continuation path does."""
    harness = _Harness([AIMessage(content="", tool_calls=[{
        "name": "request_continuation", "args": {"summary": "Progress so far."},
        "id": "call_continuation_1", "type": "tool_call"}])])
    asyncio.run(harness.run("Keep going on callback 3.", assisted=True))

    assert _graph_seams(driver_log).count("policy_select") >= 1
    assert not harness.model.state.get("recursion_summary_requested")


def test_an_approval_resume_runs_on_a_fresh_graph_budget_and_records_nothing_in_the_mirror(episode, driver_log):
    async def body():
        card = await episode.open_card()
        episode.model._graph_request_steps = 10_000          # the paused request's spent budget
        mirrored = {key: len(value) for key, value in episode.model.state.items() if isinstance(value, list)}
        await episode.chat.chat(episode.decision(card, "accept"))
        assert episode.reads == 1                              # a spent budget did not stop the resume
        assert episode.model._graph_request_steps < 10_000
        assert {key: len(value) for key, value in episode.model.state.items()
                if isinstance(value, list) and key in mirrored} == mirrored
    _run_episode(episode, body)
