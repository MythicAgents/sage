"""One approval lifecycle for guarded actions, in both supervised executors.

Run: cd Payload_Type/sage && .venv/bin/python -m pytest tests/test_shared_guarded_approval.py -q

Accept, Reject and Respond mean the same thing in ordinary supervised (the worker graph) and in supervised
+ Autonomous Solve (the controller): Accept runs the exact action shown once; Reject runs nothing and binds
that action and its equivalents for the request; Respond runs nothing, delivers the operator's text as guidance
and leaves only the exact action shown denied, so any later proposal needs a fresh card.

These cases drive the real native chat handler (`HeadlessSageChat`), the real Model, its LangGraph graph or
controller, the real approval validator, durable claim and final-sink claim. Only the chat model (scripted:
wiring only, never model choice), Mythic task issuance and the controller's frontier and effect producer are
stand-ins, each labelled where it is built.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from ai.langgraph import model as model_module
from ai.langgraph.mythic_tools import MythicTools
from sage_chat.headless import build_chat_request
from sage_chat.service import bind_channel_thread_id
from sage_chat.session import drop_channel_session
from tests.test_hitl_steer_current_intent import (
    OLD_ACTION, ORIGINAL, _NativeDriverChat, _NativeScriptedModel, _call, _cards, _input_response,
)

ISSUE = "issue_task_and_waitfor_task_output"
BRIEF = {"callback_display_id": 5, "targets": ["WORKSTATION-5"], "expected_result": "The callback's privileges.",
         "allowed_tools": [ISSUE], "command": OLD_ACTION["args"]["command"]}
STEER = "Do not run getprivs. Explain what the established integrity level already shows."


def _outcomes(messages: list) -> list[dict]:
    return [m.additional_kwargs["_step_outcome"] for m in messages if "_step_outcome" in m.additional_kwargs]


def _graph_script(*after_card) -> list:
    handoff = {"handoff_title": "inspect token privileges", "handoff_instruction": ORIGINAL, **BRIEF}
    return [_call("transfer_to_Mythic_Operator", handoff, 1), _call(OLD_ACTION["name"], OLD_ACTION["args"], 2),
            *after_card]


async def _graph_native(script: list, decision: str, response: str = ""):
    """Ordinary supervised: one card from the real worker graph, answered once through the native handler."""
    effects: list[str] = []

    # Stand-in for Mythic task issuance: records the command the approved call would task.
    @tool
    async def issue_task_and_waitfor_task_output(command: str, parameters: str | dict, callback_display_id: int) -> str:
        """Issue one callback task and wait for its output."""
        effects.append(command)
        return "offline effect"

    model = model_module.Model(
        provider="openai", model="gpt-4o-mini", system_prompt="offline shared approval",
        config={"configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
        task_id=0, agent_task_id="shared-approval", mode="supervised", operation_id=1, channel_id=1, apitoken_id=0,
    )
    sink = MagicMock()
    preparer = MythicTools(agent_task_id="offline-shared-approval")
    preparer.client = object()

    async def live_command(command, callback):
        return {"status": "available", "command": command}

    async def known_schema(command, callback):
        return []

    preparer._authenticate_live_command = live_command
    preparer._fetch_command_schema = known_schema
    sink._prepare_supervised_issue_action = preparer._prepare_supervised_issue_action
    sink.get_tools.side_effect = lambda names: [issue_task_and_waitfor_task_output] if ISSUE in names else []
    sink._recon_snapshot_cache = {("list_callbacks", "all"): [{"id": 5, "host": "WORKSTATION-5"}]}
    model.mythic_client = sink
    model._payload_names = []
    model.memory = InMemorySaver()
    fake = _NativeScriptedModel(messages=iter(script))
    model._get_base_chat_model = lambda *a, **k: fake
    model._native_chat_explicit_hitl = True
    model.command_name = "chat"
    model._rebuild_graph()
    chat = _NativeDriverChat(model)
    try:
        first = build_chat_request(ORIGINAL, channel_id=1, operation_id=1, request_id=1, config={"mode": "supervised"})
        bind_channel_thread_id(first, model)
        await chat.chat(first)
        cards = _cards(chat)
        assert len(cards) == 1 and effects == []
        second = build_chat_request("", channel_id=1, operation_id=1, request_id=2, config={"mode": "supervised"})
        second.InputResponse = _input_response(decision, cards[0], response=response)
        await chat.chat(second)
        snapshot = await model.graph.aget_state(model._graph_run_config(model._session_thread_id()))
        return SimpleNamespace(effects=effects, cards=_cards(chat), fake=fake, model=model,
                               outcomes=_outcomes(snapshot.values.get("supervisor_messages", [])))
    finally:
        await drop_channel_session(build_chat_request("", channel_id=1, operation_id=1))


def _texts(messages) -> list[str]:
    return [str(getattr(message, "content", "")) for message in messages]


# --- ordinary supervised: Respond is not an execution (#257) ---------------------------------------------------

def test_respond_is_recorded_as_not_executed_and_its_text_reaches_worker_and_supervisor():
    run = asyncio.run(_graph_native(
        _graph_script(AIMessage(content="Not run; the integrity level is already established."),
                      AIMessage(content="Final answer.")),
        "respond", STEER,
    ))

    assert run.effects == []
    [outcome] = run.outcomes
    assert (outcome["guarded_executed"], outcome["guarded_rejected"]) == (0, 0)  # #257: was (1, 0)
    assert outcome["guarded_redirected"] == 1
    assert outcome["status"] != "action_executed"
    # The worker's next input carries the operator's text on the denied call; the Supervisor's carries it too.
    worker_tool_texts = [str(m.content) for inputs in run.fake.inputs for m in inputs if isinstance(m, ToolMessage)]
    assert any(STEER in text for text in worker_tool_texts), worker_tool_texts
    supervisor_human = [str(m.content) for m in run.model.state.get("supervisor_messages", [])
                        if isinstance(m, HumanMessage)]
    assert STEER in supervisor_human


def test_a_bare_reject_still_counts_one_rejected_and_zero_executed():
    # As in #242's case: after the Reject the worker proposes another guarded call, which ends the step rejected.
    new_call = _call(ISSUE, {"callback_display_id": 5, "command": "whoami", "parameters": ""}, 3)
    run = asyncio.run(_graph_native(_graph_script(new_call, AIMessage(content="Final answer.")), "reject"))

    assert run.effects == []
    [outcome] = run.outcomes
    assert (outcome["status"], outcome["guarded_executed"], outcome["guarded_rejected"],
            outcome["guarded_redirected"]) == ("rejected", 0, 1, 0)


def test_after_respond_a_different_command_in_the_same_step_is_removed_before_a_card():
    """Operator decision (2026-12-04, raw-step command line): a step stays bound to the command its brief names after
    a Respond. The steer reaches the Supervisor, which names a different command in a new step; the worker's own
    switch to another command in the same step never reaches a card. (Before that line it was carded afresh.)"""
    new_call = _call(ISSUE, {"callback_display_id": 5, "command": "whoami", "parameters": ""}, 3)
    run = asyncio.run(_graph_native(_graph_script(new_call), "respond", STEER))

    assert run.effects == []
    commands = [card["data"]["arguments"]["command"] for card in run.cards]
    assert list(dict.fromkeys(commands)) == ["getprivs"]
    refused = run.model._request_event_ledger.actual_events(kind="scope_rejected", phase="rejected")
    assert [dict(event.metadata)["proposal_action"] for event in refused] == ["whoami"]


# --- supervised + Autonomous Solve: the controller uses the same lifecycle --------------------------------------

import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

from ai.langgraph import capabilities as cap  # noqa: E402
from ai.langgraph import engagement_state as es  # noqa: E402
from ai.langgraph.model import Model  # noqa: E402
from sage_chat import session as chat_session  # noqa: E402
from sage_chat import service as service_module  # noqa: E402
from sage_chat.headless import HeadlessSageChat  # noqa: E402

_DRIVER_PATH = (Path(__file__).resolve().parents[3] / "skills" /
                "sage-focused-capability-tests/scripts/run_offline_human_led_case.py")
_spec = importlib.util.spec_from_file_location("shared_approval_driver", _DRIVER_PATH)
driver = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(driver)

CONTROLLER_CHANNEL = 47
OBJECTIVE = "Verify the two declared checks; retain uncertainty until evidence exists."
CONTROLLER_CONFIG = {"mode": "supervised", "autonomous_solve": True, "policy_mode": "hybrid"}


class _World:
    """The offline range the controller observes: two declared checks on callback 7 (synthetic frontier).

    Only the observed-state frontier and the effect producer are stand-ins; the effect producer passes the real
    final-sink request-contract and approval-claim check before it records anything."""

    def __init__(self):
        self.effects: list[dict] = []
        self.policy_inputs: list[dict] = []
        self.state = es.EngagementState(objective=OBJECTIVE, footholds=[
            es.Foothold(callback_id="7", agent="unsupported-test-agent", host="lab.test", forest="corp.test",
                        identity="corp\\\\operator", alive=True, integrity="high", source="offline-fixture",
                        timestamp=""),
        ])
        self.actions = [
            cap.CapabilityAction(name="offline-check", target=target, effects=[f"checked:{target}"],
                                 intent={"callback_id": "7"})
            for target in ("first", "second")
        ]

    def frontier(self, _state):
        done = {item["target"] for item in self.effects}
        return [action for action in self.actions if action.target not in done]


def _select_steered(world):
    """Scripted policy model (wiring only): follows a steering line naming a target, else the first candidate."""

    def select(messages):
        request = json.loads(messages[-1].content)
        world.policy_inputs.append(request)
        candidates = request["candidates"]
        steer = str(request.get("operator_steering") or "")
        chosen = next((c for c in candidates if f"the {c.get('target')} check" in steer), candidates[0])
        return AIMessage(content=json.dumps({
            "disposition": "select", "candidate_id": chosen["candidate_id"], "rationale": "scripted offline selection",
        }))

    return select


_CONTROLLER_PROCESSES: list["_ControllerProcess"] = []


class _ControllerProcess:
    """One Sage process serving native chat whose supervised requests run the real controller."""

    def __init__(self, world: _World):
        _CONTROLLER_PROCESSES.append(self)
        self.world = world
        self.fake = driver.ScriptedModel(messages=iter(itertools.repeat(_select_steered(world))))
        self.models: list[Model] = []
        process = self

        class _Chat(HeadlessSageChat):
            async def _construct_model(self, kwargs):
                model = Model(**{
                    **kwargs, "model": "offline-model", "system_prompt": "offline shared approval",
                    "config": {"configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
                })
                model._get_base_chat_model = lambda *a, **k: process.fake
                process.models.append(model)
                return model

            async def _initialize_model(self, model):
                client = MythicTools(agent_task_id="offline-shared-approval", operation_id=1,
                                     channel_id=CONTROLLER_CHANNEL)
                client._ledger_binding = client._ledger_store().bind_namespace("offline-shared-approval")
                client.get_tools = lambda _names: []

                async def refresh(*_args):
                    return None

                async def effect(action, inputs):
                    client._require_request_contract_effect(
                        "execute_capability", {"action": action, "inputs": inputs},
                    )
                    world.effects.append({"target": action["target"], "args": {"action": action, "inputs": inputs}})
                    world.state.hops.append(es.Hop(
                        id=str(len(world.effects)), technique="offline-observation", target=action["target"],
                        effect=action["effects"][0], status="achieved", satisfied_effects=action["effects"],
                        evidence={"source": "inert test producer"}, preconditions=[], source="offline-fixture",
                        timestamp=""))
                    return json.dumps({"ok": True, "verdict": "achieved"})

                async def observe():
                    return world.state

                client._refresh_graph_facts_if_stale = refresh
                client.execute_capability = effect
                model.mythic_client = client
                model._payload_names = []
                model.llm = process.fake
                model._build_current_engagement_state = observe
                model._bloodhound_exact_admission_at_initialize = True
                model._rebuild_graph()

            async def _ensure_bloodhound_connected(self, **_kwargs):
                return True  # the fixture's BloodHound stand-in is connected and admitted

            async def _observe_bloodhound_turn(self, model, request):
                # No BloodHound connect path runs offline; the guard keeps its pinned-session rule, which the
                # fixture's connected BloodHound stand-in satisfies (as in the offline human-led driver).
                model._bloodhound_turn_state = None

            async def _mythic_read_client(self, request, model=None):
                return process

            def _findings_watcher(self):
                return process

        self.chat = _Chat()

    async def execute(self, query, variables):  # no Mythic rows are needed by these cases
        raise AssertionError(f"unexpected Mythic query {query}")

    def cards(self) -> list[dict]:
        return [item["metadata"]["input_requested"] for item in self.chat.emissions
                if (item.get("metadata") or {}).get("special_type") == "input_requested"]


def _controller_request(request_id, prompt="", card=None, decision="accept", response=""):
    value = build_chat_request(prompt, channel_id=CONTROLLER_CHANNEL, operation_id=1, request_id=request_id,
                               config=CONTROLLER_CONFIG)
    if card is not None:
        value.InputResponse = driver.input_response(decision, card, response=response)
    return value


async def _process_death(process: _ControllerProcess) -> None:
    for model in process.models:
        conn = getattr(getattr(model, "memory", None), "conn", None)
        if conn is not None:
            await conn.close()
    service_module._CHANNEL_TURN_LOCKS.clear()
    await chat_session.remove_session(str(CONTROLLER_CHANNEL))


@pytest.fixture
def controller_world(monkeypatch):
    from tests.test_bloodhound_ingest_contract import FakeIngestTool, install_bloodhound

    install_bloodhound(monkeypatch, FakeIngestTool())  # Autonomous Solve requires a connected BloodHound
    monkeypatch.delenv("SAGE_AUTONOMOUS_CONTROLLER", raising=False)
    monkeypatch.delenv("SAGE_CONTROLLER_HITL", raising=False)
    world = _World()
    monkeypatch.setattr(cap, "actions_from_state", world.frontier)
    asyncio.run(chat_session.remove_session(str(CONTROLLER_CHANNEL)))
    yield world

    async def close():
        await chat_session.remove_session(str(CONTROLLER_CHANNEL))
        for process in _CONTROLLER_PROCESSES:
            for model in process.models:
                conn = getattr(getattr(model, "memory", None), "conn", None)
                if conn is not None:
                    try:
                        await conn.close()
                    except Exception:
                        pass

    asyncio.run(close())
    _CONTROLLER_PROCESSES.clear()
    service_module._CHANNEL_TURN_LOCKS.clear()


def _card_target(card: dict) -> str:
    return card["data"]["actions"][0]["arguments"]["action"]["target"]


def test_controller_card_accepted_after_a_restart_runs_its_saved_move_once(controller_world):
    world = controller_world

    async def scenario():
        first = _ControllerProcess(world)
        await first.chat.chat(_controller_request(1, OBJECTIVE))
        assert [_card_target(card) for card in first.cards()] == ["first"] and world.effects == []
        card = first.cards()[0]
        await _process_death(first)

        second = _ControllerProcess(world)
        await second.chat.chat(_controller_request(1, card=card))
        # A duplicate delivery of the same decision can never act again.
        await second.chat.chat(_controller_request(1, card=card))
        return card, second

    card, second = asyncio.run(scenario())
    assert [effect["target"] for effect in world.effects] == ["first"]
    assert world.effects[0]["args"] == card["data"]["actions"][0]["arguments"]
    # The move ran from the saved proposal without a new policy decision for it.
    assert len(world.policy_inputs) == 2  # the first selection, then only the successor's
    assert [_card_target(c) for c in second.cards() if c.get("status") in (None, "", "pending")] == ["second"]


def test_controller_reject_denies_the_move_and_its_equivalents_but_not_another_move(controller_world):
    world = controller_world

    async def scenario():
        process = _ControllerProcess(world)
        await process.chat.chat(_controller_request(1, OBJECTIVE))
        card = process.cards()[0]
        await process.chat.chat(_controller_request(1, card=card, decision="reject"))
        return process

    process = asyncio.run(scenario())
    assert world.effects == []
    proposed = [_card_target(card) for card in process.cards() if card.get("status") in (None, "", "pending")]
    assert proposed == ["first", "second"]
    # The policy was never offered the rejected move again.
    assert [c["target"] for c in world.policy_inputs[-1]["candidates"]] == ["second"]


def test_controller_respond_delivers_guidance_and_any_new_proposal_needs_a_fresh_card(controller_world):
    world = controller_world
    steer = "Not now. Reconsider: propose the first check again with fresh approval."

    async def scenario():
        process = _ControllerProcess(world)
        await process.chat.chat(_controller_request(1, OBJECTIVE))
        original = process.cards()[0]
        await process.chat.chat(_controller_request(1, card=original, decision="respond", response=steer))
        # The original card can never approve the re-proposal.
        await process.chat.chat(_controller_request(1, card=original))
        return process, original

    process, original = asyncio.run(scenario())
    assert world.effects == []
    assert world.policy_inputs[-1]["operator_steering"] == steer
    proposed = [card for card in process.cards() if card.get("status") in (None, "", "pending")]
    assert [_card_target(card) for card in proposed] == ["first", "first"]
    assert proposed[1]["data"]["sage_approval_context"]["approval_id"] != original["data"]["sage_approval_context"][
        "approval_id"]


class _CollectionWorld(_World):
    """A supported Apollo foothold whose forest has no verified graph: the controller's only move is collection."""

    def __init__(self):
        super().__init__()
        self.state = es.EngagementState(objective=OBJECTIVE, footholds=[
            es.Foothold(callback_id="7", agent="apollo", host="castelblack", forest="north.lab.test",
                        identity="north\\\\operator", alive=True, integrity="medium", source="offline-fixture",
                        timestamp=""),
        ])
        self.actions = []


def test_controller_collection_accepted_after_a_restart_passes_the_real_collection_claim_once(monkeypatch):
    """The live check's move: one approved collection resumes after a restart through the real collection-claim
    check. Tasking stops at the BloodHound ingest probe (stand-in: not ready), so no Mythic task is issued."""
    from ai import bloodhound_config
    from tests.test_bloodhound_ingest_contract import FakeIngestTool, install_bloodhound

    install_bloodhound(monkeypatch, FakeIngestTool())
    world = _CollectionWorld()
    monkeypatch.setattr(cap, "actions_from_state", world.frontier)
    began: list[dict] = []
    original_begin = MythicTools._begin_private_collection_transaction

    def begin(self, root_args, **kwargs):
        blocker = original_begin(self, root_args, **kwargs)
        began.append({"root": dict(root_args), "blocker": blocker})
        return blocker

    async def not_ready(*_args, **_kwargs):
        return bloodhound_config.IngestContract(ready=False, kind="offline", reason="offline stand-in")

    monkeypatch.setattr(MythicTools, "_begin_private_collection_transaction", begin)
    monkeypatch.setattr(bloodhound_config, "probe_ingest_contract", not_ready)
    asyncio.run(chat_session.remove_session(str(CONTROLLER_CHANNEL)))

    async def scenario():
        first = _ControllerProcess(world)
        await first.chat.chat(_controller_request(1, OBJECTIVE))
        cards = [c for c in first.cards() if c.get("status") in (None, "", "pending")]
        assert [c["data"]["tool_name"] for c in cards] == ["collect_graph"] and began == []
        await _process_death(first)
        second = _ControllerProcess(world)
        await second.chat.chat(_controller_request(1, card=cards[0]))
        await second.chat.chat(_controller_request(1, card=cards[0]))  # duplicate delivery
        return cards[0], second

    try:
        card, second = asyncio.run(scenario())
    finally:
        async def close():
            await chat_session.remove_session(str(CONTROLLER_CHANNEL))
            for process in _CONTROLLER_PROCESSES:
                for model in process.models:
                    conn = getattr(getattr(model, "memory", None), "conn", None)
                    if conn is not None:
                        await conn.close()
        asyncio.run(close())
        _CONTROLLER_PROCESSES.clear()
        service_module._CHANNEL_TURN_LOCKS.clear()

    saved = card["data"]["actions"][0]["arguments"]
    assert len(began) == 1, began
    assert began[0]["blocker"] == ""
    assert {key: began[0]["root"][key] for key in ("callback_id", "scope_domain", "collection_key")} == {
        key: saved[key] for key in ("callback_id", "scope_domain", "collection_key")}


def test_every_guarded_tool_is_gated_by_the_one_approval_middleware_and_cards_name_only_guarded_tools():
    """No guarded tool keeps a private decision policy: in supervised mode each is interrupted by the one approval
    middleware with only approve/reject, and the controller's cards name only guarded tools."""
    from langchain.agents.middleware import HumanInTheLoopMiddleware

    from ai.langgraph.mythic_tools import GUARDED_TOOLS
    from sage_chat.hitl import _guarded_tool_names

    model = SimpleNamespace(mode="supervised", _get_base_chat_model=lambda: None,
                            _skill_activation_middleware=lambda agent_name: None)
    middleware = model_module.Model._context_middleware(model, agent_name="Mythic_Operator")
    [hitl] = [m for m in middleware if isinstance(m, HumanInTheLoopMiddleware)]
    assert set(hitl.interrupt_on) == set(GUARDED_TOOLS) == _guarded_tool_names()
    assert {tuple(config["allowed_decisions"]) for config in hitl.interrupt_on.values()} == {("approve", "reject")}
    controller = model_module.Model.__new__(model_module.Model)
    capability = controller._controller_hitl_capability_request({"name": "x"}, {"callback_id": "1"}, "")
    collection = controller._controller_hitl_collection_request(
        model_module._ControllerCollectionRequest(foothold=SimpleNamespace(callback_id="1")), "")
    assert {capability["tool"], collection["tool"]} <= set(GUARDED_TOOLS)


def test_pick_one_unselected_and_respond_are_redirected_never_executed():
    """#257's pick-one case and Respond count as not executed, from the recorded decision or, without one, from the
    approval middleware's own rejection envelope. A bare Reject still counts rejected; an accepted call executed."""
    from ai.langgraph import step_bounds as sb
    from sage_chat.hitl import ApprovalDecision

    pick_one = ApprovalDecision(kind="accept", approval_id="a", action_digest="d", selection_mode="exact_one",
                                action_ids=("chosen", "other"), approved_action_ids=("chosen",))
    assert (pick_one.outcome_for("chosen"), pick_one.outcome_for("other")) == ("accepted", "not_selected")
    assert pick_one.denied_action_ids == ()

    def result(call_id, reason, name=ISSUE):
        return ToolMessage(content=f"User rejected the tool call for `{name}` with reason: {reason}", name=name,
                           tool_call_id=call_id, status="error")

    ran = ToolMessage(content="output", name=ISSUE, tool_call_id="ran")
    messages = [ran, result("other", "[Not selected] chose another"), result("steer", "[Operator steering] no"),
                result("denied", "[DENIED by operator] issue_task_and_waitfor_task_output was not executed.")]
    guarded = frozenset({ISSUE})
    recorded = sb.step_activity(messages, guarded, {"ran": "accepted", "other": "not_selected",
                                                    "steer": "redirected", "denied": "rejected"})
    fallback = sb.step_activity(messages, guarded)
    for activity in (recorded, fallback):
        assert (activity.executed, activity.rejected, len(activity.redirected)) == (1, 1, 2)
