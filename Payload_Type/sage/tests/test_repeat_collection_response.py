"""An explicit collection request in a supervised goal channel gets the collection card even when its domain is covered.

Drives the real native chat handler, the real Model and its real controller kernel (the shared approval harness of
`test_shared_guarded_approval.py`). Stand-ins: a scripted policy model that always stops (wiring only), the observed
foothold list, and, in the restart case, only the Mythic and BloodHound transport under the real `MythicTools` task,
registration, gate and ingest path. The coverage row is synthetic (a verified collection written through the ledger's
own mutation API); no recorded operator-requested card exists, so these tests prove wiring, not model choice.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest
from langchain_core.messages import AIMessage

from ai.langgraph import access_reconciler
from ai.langgraph import capabilities as cap
from ai.langgraph import engagement_state as es
from ai.langgraph.mythic_tools import MythicTools
from sage_chat import channel_goal
from sage_chat import session as chat_session
from sage_chat import service as service_module
from sage_chat.headless import build_chat_request
from tests import test_shared_guarded_approval as native
from tests.esl_fixtures import ingest_proof, seed_ledger
from tests.test_chat_session_restoration import _close_processes  # noqa: F401 - autouse: closes each process
from tests.test_private_collection_transaction import install_offline_collection_transport
from tests.test_shared_guarded_approval import (  # noqa: F401 - the real-controller harness and its fixture
    CONTROLLER_CHANNEL,
    _ControllerProcess,
    _process_death,
    controller_world,
    driver,
)

OPERATION = 1
DOMAIN = "corp.test"
GOAL = f"Find a path to domain admin in {DOMAIN}."
REQUEST = f"Collect BloodHound data for {DOMAIN} through callback 7."
FIXED = {"mode": "supervised", "policy_mode": "hybrid"}
EACH_PROMPT = native.CONTROLLER_CONFIG  # the retired Autonomous Solve setting migrates to an each-prompt goal


def _foothold(callback_id: str = "7") -> es.Foothold:
    return es.Foothold(callback_id=callback_id, agent="apollo", host="workstation", forest=DOMAIN,
                       identity="corp\\operator", alive=True, integrity="medium", source="offline-fixture",
                       timestamp="")


def _collection_hop(state: es.EngagementState, scope: str, engagement_key: str, task_id: str) -> dict:
    """A verified collection of DOMAIN as `_record_graph_built` writes one, with its BloodHound ingest proof
    (synthetic task and job ids; the ledger assigns the permanent number)."""
    key = es.collection_target_key(state, state.footholds[0], scope)
    return {
        "id": f"collect-graph:{key}", "technique": "collect-graph", "target": key, "effect": f"graph-built:{key}",
        "status": "achieved", "satisfied_effects": [f"graph-built:{key}"], "preconditions": [],
        "source": "offline-fixture", "timestamp": datetime.now(timezone.utc).isoformat(),
        "evidence": {"source": "ingest_collection", "provenance": "run", "graph_verified": True,
                     "collecting_callback_id": "7", "collection_scope_domain": scope, "covered_domains": [DOMAIN]},
        "proof_envelope": ingest_proof(engagement_key, task_id=task_id, job_id=f"job-{task_id}", callback_id="7"),
    }


@pytest.fixture
def covered(controller_world, monkeypatch):
    """One live Apollo foothold on callback 7 whose domain already holds a verified collection (#15), an inert
    capability on the frontier, and a policy model that always stops."""
    world = controller_world
    world.state = es.EngagementState(objective=GOAL, footholds=[_foothold()])
    world.actions = [cap.CapabilityAction(name="offline-check", target="first", effects=["checked:first"],
                                          intent={"callback_id": "7"})]

    def stop(messages):
        world.policy_inputs.append(json.loads(messages[-1].content))
        return AIMessage(content=json.dumps({"disposition": "stop", "rationale": "offline stop"}))

    monkeypatch.setattr(native, "_select_steered", lambda _world: stop)
    # History: a baseline collection, then an earlier collection of the domain itself (the key this request uses).
    world.seed_scopes = [("", "11"), (DOMAIN, "15")]
    return world


def _process(world, *, seed=True) -> _ControllerProcess:
    """A Sage process whose Mythic client is set up as `Model._initialize_model` sets it (collection runner)."""
    process = _ControllerProcess(world)
    initialize = process.chat._initialize_model

    async def init(model):
        await initialize(model)
        model.mythic_client.set_collection_runner(model._run_collection_capability)
        if seed and not getattr(world, "seeded", False):
            client = model.mythic_client
            facts = [{**fact, "proof_envelope": ingest_proof(client._require_ledger_binding().engagement_key,
                                                              task_id="15", job_id="fixture-15", callback_id="7")}
                     for fact in getattr(world, "seed_facts", [])]
            key = client._require_ledger_binding().engagement_key
            hops = [_collection_hop(world.state, scope, key, task) for scope, task in world.seed_scopes]
            seed_ledger(client, hops=hops, graph_facts=facts)
            world.collection_number = max(
                (hop.number for hop in client._ledger_view().hops if hop.technique == "collect-graph"), default=None)
            world.seeded = True

    process.chat._initialize_model = init
    return process


def _request(request_id, prompt="", config=FIXED, card=None, decision="accept"):
    value = build_chat_request(prompt, channel_id=CONTROLLER_CHANNEL, operation_id=OPERATION,
                               request_id=request_id, config=config)
    if card is not None:
        value.InputResponse = driver.input_response(decision, card)
    return value


def _fixed_goal() -> None:
    from tests.goal_lanes import bind_current_lifetime

    bind_current_lifetime(OPERATION, CONTROLLER_CHANNEL)  # the goal belongs to the channel's current lifetime
    channel_goal.goal_store().record_channel_goal(OPERATION, CONTROLLER_CHANNEL, kind="text", text=GOAL,
                                                  source="operator")


def _pending(process) -> list[dict]:
    return [card for card in process.cards() if card.get("status") in (None, "", "pending")]


def _collection_cards(process) -> list[dict]:
    return [card for card in _pending(process) if card["data"]["tool_name"] == "collect_graph"]


def _args(card) -> dict:
    return card["data"]["actions"][0]["arguments"]


def _terminal(process) -> str:
    return str(process.chat.terminal_emissions[-1]["content"])


@pytest.mark.parametrize("config", [FIXED, EACH_PROMPT], ids=["fixed-goal", "each-prompt-goal"])
def test_a_grammar_request_for_a_collected_domain_gets_one_operator_card_without_a_policy_call(covered, config):
    world = covered
    if config is FIXED:
        _fixed_goal()

    async def scenario():
        process = _process(world)
        await process.chat.chat(_request(1, "Proceed.", config))
        calls_after_first = len(world.policy_inputs)
        first = (len(process.chat.terminal_emissions), len(_collection_cards(process)))
        await process.chat.chat(_request(2, REQUEST, config))
        return process, calls_after_first, first

    process, calls_after_first, first = asyncio.run(scenario())
    assert first == (1, 0)  # a neutral message with coverage ends without a collection card
    cards = _collection_cards(process)
    assert len(cards) == 1, [card["data"]["tool_name"] for card in _pending(process)]
    args = _args(cards[0])
    assert (args["callback_id"], args["scope_domain"], args["reason"]) == ("7", DOMAIN, "operator-request")
    assert f"collection #{world.collection_number}" in args["support"]
    assert len(world.policy_inputs) == calls_after_first  # no policy model call chose the operator's card
    assert world.effects == []


def test_reject_runs_nothing_and_the_same_words_in_the_next_request_get_a_fresh_card(covered):
    world = covered
    _fixed_goal()

    async def scenario():
        process = _process(world)
        await process.chat.chat(_request(1, REQUEST))
        first = _collection_cards(process)
        assert len(first) == 1
        await process.chat.chat(_request(1, card=first[0], decision="reject"))
        after_reject = [card["data"]["tool_name"] for card in process.cards()]
        await process.chat.chat(_request(2, REQUEST))
        return process, first[0], after_reject

    process, first, after_reject = asyncio.run(scenario())
    assert after_reject.count("collect_graph") == 1  # not re-proposed in the rejected request
    assert world.effects == []
    fresh = _collection_cards(process)[-1]
    assert fresh["data"]["sage_approval_context"]["approval_id"] != first["data"]["sage_approval_context"][
        "approval_id"]
    assert fresh["data"]["sage_approval_context"]["request_id"] != first["data"]["sage_approval_context"][
        "request_id"]


@pytest.mark.parametrize("prompt", [
    "Collect it again.",
    f"Collect BloodHound data for {DOMAIN} again. Then stop.",
    f"Do not collect BloodHound data for {DOMAIN}.",
    "Collect BloodHound data for da.",
])
def test_out_of_grammar_repeats_get_no_card_and_a_closing_that_names_the_collection(covered, prompt):
    world = covered
    world.actions = []
    _fixed_goal()

    async def scenario():
        process = _process(world)
        await process.chat.chat(_request(1, prompt))
        return process

    process = asyncio.run(scenario())
    assert not _collection_cards(process)
    text = _terminal(process)
    assert "halted_no_action" in text
    assert DOMAIN in text and f"collection #{world.collection_number}" in text
    assert f"Collect BloodHound data for {DOMAIN}." in text


def test_two_active_callbacks_and_none_named_get_no_card_and_the_reason(covered):
    world = covered
    world.state.footholds.append(_foothold("8"))
    world.actions = []
    _fixed_goal()

    async def scenario():
        process = _process(world)
        await process.chat.chat(_request(1, f"Collect BloodHound data for {DOMAIN}."))
        return process

    process = asyncio.run(scenario())
    assert not _collection_cards(process)
    assert "2 active callbacks are observed and none is bound" in _terminal(process)


def test_a_fact_only_coverage_row_still_gets_the_collection_card_it_got_before(covered, monkeypatch):
    """Must survive: coverage held only as a `domain-collected` fact keeps today's collection card."""
    world = covered
    world.actions = []
    world.seed_scopes = []
    world.seed_facts = [{"predicate": f"domain-collected:{DOMAIN}", "source": "offline-test",
                         "timestamp": datetime.now(timezone.utc).isoformat(), "ttl_seconds": 600}]
    _fixed_goal()

    def select_first(messages):
        request = json.loads(messages[-1].content)
        world.policy_inputs.append(request)
        return AIMessage(content=json.dumps({"disposition": "select", "rationale": "offline selection",
                                             "candidate_id": request["candidates"][0]["candidate_id"]}))

    monkeypatch.setattr(native, "_select_steered", lambda _world: select_first)

    async def scenario():
        process = _process(world)
        await process.chat.chat(_request(1, "Proceed."))
        return process

    process = asyncio.run(scenario())
    cards = _collection_cards(process)
    assert len(cards) == 1 and _args(cards[0])["reason"] != "operator-request", _terminal(process)


def test_accept_after_a_restart_collects_once_through_the_real_gate(covered, monkeypatch, tmp_path):
    """Accept after a process restart re-derives the same operator card and runs one fresh collection through the
    real issue-time gate; only the Mythic and BloodHound transport is replaced. A duplicate delivery runs nothing."""
    world = covered
    world.actions = []
    _fixed_goal()
    began: list[dict] = []
    original_begin = MythicTools._begin_private_collection_transaction

    def begin(self, root_args, **kwargs):
        blocker = original_begin(self, root_args, **kwargs)
        began.append({"root": dict(root_args), "blocker": blocker})
        return blocker

    monkeypatch.setattr(MythicTools, "_begin_private_collection_transaction", begin)
    transport: dict = {}

    def wire(process):
        initialize = process.chat._initialize_model

        async def init(model):
            await initialize(model)
            client = model.mythic_client
            client.client = object()

            async def footholds(*_args, **_kwargs):
                return list(world.state.footholds)

            monkeypatch.setattr(access_reconciler, "reconcile_access", footholds)
            adapter = {  # Apollo's collection profile is empty: these are the defaults the collector uses
                "collection_identity_command": "whoami", "collection_ticket_command": "ticket_cache_list",
                "dotnet_runner_command": "execute_assembly", "dotnet_tool_param": "assembly_name",
                "dotnet_args_param": "assembly_arguments", "collection_ls_command": "ls",
                "collection_download_command": "download",
            }
            transport["t"] = install_offline_collection_transport(monkeypatch, tmp_path, client, adapter,
                                                                  collected_domains=(DOMAIN,))

        process.chat._initialize_model = init
        return process

    async def scenario():
        first = wire(_process(world))
        await first.chat.chat(_request(1, REQUEST))
        cards = _collection_cards(first)
        assert len(cards) == 1 and began == []
        await _process_death(first)
        second = wire(_process(world))
        await second.chat.chat(_request(1, card=cards[0]))
        await second.chat.chat(_request(1, card=cards[0]))  # duplicate delivery
        return cards[0]

    try:
        card = asyncio.run(scenario())
    finally:
        async def close():
            await chat_session.remove_session(str(CONTROLLER_CHANNEL))
        asyncio.run(close())
        service_module._CHANNEL_TURN_LOCKS.clear()

    saved = _args(card)
    tasks = [task["command_name"] for task in transport["t"].tasks]
    assert "graph already built" not in json.dumps(tasks)
    assert len(began) == 1 and began[0]["blocker"] == "", began
    assert {key: began[0]["root"][key] for key in ("callback_id", "scope_domain", "reason")} == {
        key: saved[key] for key in ("callback_id", "scope_domain", "reason")}
    assert tasks == ["whoami", "ticket_cache_list", "execute_assembly", "ls", "download"], tasks


def _goal_model(mode: str):
    """A Model holding one request whose opening operator input is REQUEST (native chat, a fixed channel goal)."""
    from langchain_core.messages import HumanMessage

    from ai.langgraph.request_contract import GoalKind, RequestGoal
    from tests.test_channel_goal import _contract, _install, _model

    model = _model(mode)
    contract = _contract(mode, RequestGoal(goal_id="7", kind=GoalKind.TEXT, text=GOAL) if mode != "auto" else None)
    _install(model, contract)
    model.state["_request_id"] = contract.request_id
    model.state["_request_lane"] = contract.lane.value
    model.state["supervisor_messages"].append(HumanMessage(content=REQUEST, additional_kwargs={
        "_request_id": contract.request_id, "_operator_input": True, "_operator_input_revision": 0}))
    model.begin_visibility_turn(f"chat:{CONTROLLER_CHANNEL}:request:1", operator_prompt=REQUEST,
                                native_request_id="1", logical_request_id=contract.request_id)
    return model


def test_auto_never_arms_the_operator_collection_and_supervised_parses_it_once():
    assert _goal_model("auto")._controller_operator_collection_plan() is None
    plan = _goal_model("supervised")._controller_operator_collection_plan()
    assert (plan["domain"], plan["callback_id"], plan["used"]) == (DOMAIN, "7", False)


def test_a_saved_operator_collection_returns_only_for_its_own_request_and_recorded_input():
    from ai.langgraph.request_events import RequestEventLedger

    model = _goal_model("supervised")
    model._controller_operator_collection_plan()
    saved = model._saved_controller_operator_collection()
    # A restarted process: the ledger comes back from its export (operator input as a digest), the plan is gone.
    model._request_event_ledger = RequestEventLedger.from_export(model._request_event_ledger.export_state())
    model._controller_operator_collection = None
    model._restore_controller_operator_collection(saved)
    assert model._controller_operator_collection == saved
    model._restore_controller_operator_collection({**saved, "input_digest": "sha256:" + "0" * 64})
    assert model._controller_operator_collection is None
    model._restore_controller_operator_collection({**saved, "request_id": "another-request"})
    assert model._controller_operator_collection is None
    with pytest.raises(ValueError):
        model._restore_controller_operator_collection({**saved, "used": "no"})
