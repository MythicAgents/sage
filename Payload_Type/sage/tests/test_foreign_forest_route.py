"""A supervised request whose goal is a domain in another forest: Sage code chooses each step Sage takes.

Recorded evidence (renamed with the directory's lab scheme; see the fixtures' provenance): supervised GOAD run 4's
ledger rows (`fixtures/foreign_forest_route_ledger.json`), BloodHound's recorded trust edges, and the Supervisor's
briefs and the run's operator texts (`fixtures/model_input_boundaries/foreign_forest_route_briefs.json`). Before the
other forest is collected (rows <= 82) Sage's step is `collect-graph` for it; after (rows <= 95) it is the first
catalog candidate on a route into it: the context step for the account that can read a managed local-admin secret
there. Every other Sage-chosen step is replaced before the brief check; the operator's own orders run as ordered.

Everything on the path is real except the Supervisor's choices (scripted: this proves the hook's wiring, the live
check tests the seam), Mythic's task transport (the inert `_split_issue` seam) and the callback listing
(`_live_callbacks`): the built graph, the ledger store, the candidate producer, the brief check, the binding, the step
bound, the native card and its resolution.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from ai.langgraph import model as model_module
from ai.langgraph.mythic_tools import MythicTools
from sage_chat.headless import build_chat_request
from sage_chat.service import bind_channel_thread_id
from sage_chat.session import drop_channel_session
from tests.esl_fixtures import ingest_proof, seed_ledger
from tests.test_hitl_steer_current_intent import _NativeDriverChat, _NativeScriptedModel, _call, _cards, _input_response
from tests.test_step_bounds import _callback, _live_callbacks, _outcomes
from tests.test_supervised_catalog_step_binding import _listed
from tests.goal_lanes import legacy_goal, seed_legacy_goal  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
LEDGER = json.loads((FIXTURES / "foreign_forest_route_ledger.json").read_text())
BATTERY = json.loads((FIXTURES / "model_input_boundaries/foreign_forest_route_briefs.json").read_text())
BRIEFS = {row["id"]: row["arguments"] for row in BATTERY["briefs"]}
TEXT = BATTERY["operator_inputs"]
G7 = TEXT["g7_request_12"]
PRE, POST = 82, 95
GOAL = "foreign.test"
COLLECT = ("collect-graph", GOAL, "2")
ROUTE = ("ensure-account-kerberos-context", "domain=lab.local;account=alice;callback=2", "2")
SECRET_ROWS = tuple(range(86, 93))     # the recorded managed-secret facts into the other forest
REPLAYED = ["span-829", "span-859", "span-912", "span-1036", "span-1220"]


def _typed_trust_facts() -> list[str]:
    """BloodHound's recorded trust edges, as the reconciler records a trust edge's type."""
    return [f"trust-edge:{edge['source'].lower()}:{edge['target'].lower()}:{edge['kind'].lower()}"
            for edge in LEDGER["trust_edges"]]


def _client(monkeypatch, tmp_path, *, upto=POST, drop=(), typed=True, facts=(), hops=()):
    """Run 4's ledger rows <= `upto` (minus `drop`) on live callback 2; `typed` adds the recorded trust edge types;
    `facts`/`hops` add labelled synthetic rows."""
    from tests.test_engagement_wiring import _split_issue

    monkeypatch.setenv("SAGE_ENGAGEMENT_STATE_DIR", str(tmp_path / "engagement"))
    mt = MythicTools(agent_task_id="offline-foreign-route")
    mt.client = object()
    # Synthetic, labelled: the account key the run stored from task 32 (credential rows 18-20), as a placeholder value.
    mt._fetch_credentials_cached = lambda now, force=False: asyncio.sleep(0, result=[{
        "id": 18, "account": "alice", "realm": "lab.local", "type": "hash", "credential_text": "e" * 64,
        "comment": "synthetic placeholder"}])
    mt._fetch_command_schema = lambda command, callback_display_id, **kw: asyncio.sleep(0, result=[])
    mt._validate_command_parameters = lambda command, parameters, callback_display_id: asyncio.sleep(0, result=None)
    mt._authenticate_live_command = lambda command, callback: asyncio.sleep(
        0, result={"status": "available", "command": command})
    mt._resolve_payload_type = lambda callback_id: asyncio.sleep(0, result="apollo")
    # BloodHound's DC lookup (not connected offline) answers from the recorded `domain-controller` rows.
    controllers = {fact.split(":")[2]: f"{fact.split(':')[1]}.{fact.split(':')[2]}" for fact in (
        row["predicate"] for row in LEDGER["rows"] if row["kind"] == "graph_fact") if fact.startswith("domain-controller:")}
    mt._resolve_domain_controller_host = lambda domain: asyncio.sleep(0, result=controllers.get(domain, ""))
    mt._supervised_task_state = lambda *args, **kwargs: asyncio.sleep(
        0, result={"task_completed": True, "task_status": "completed"})
    callback = LEDGER["callback"]
    mt._callbacks = _live_callbacks(mt, monkeypatch, [_callback(callback["display_id"], callback["host"],
                                                                callback["domain"], callback["user"])])
    mt._recon_snapshot_cache = {("list_callbacks", "all"): [{"id": 2, "display_id": 2, "host": callback["host"]}]}
    proof = ingest_proof(mt._require_ledger_binding().engagement_key, task_id="37", job_id="job-37", callback_id="2")
    now = datetime.now(timezone.utc).isoformat()
    rows = [row for row in LEDGER["rows"] if row["row"] <= upto and row["row"] not in drop]
    predicates = [row["predicate"] for row in rows if row["kind"] == "graph_fact"]
    predicates += (_typed_trust_facts() if typed else []) + list(facts)
    for start in range(0, len(predicates), 60):                 # the store writes at most 64 rows per batch
        seed_ledger(mt, graph_facts=[{"predicate": predicate, "source": "bloodhound:cypher", "timestamp": now,
                                      "ttl_seconds": 86400, "proof_envelope": proof}
                                     for predicate in predicates[start:start + 60]])
    recorded = [(row["technique"], row["target"], row["effect"], row["task_id"]) for row in rows if row["kind"] == "hop"]
    seed_ledger(mt, hops=[{
        "id": f"{technique}:{target}", "technique": technique, "target": target, "effect": effect,
        "status": "achieved", "evidence": {"mythic_task_id": task or "1", "callback_id": "2"}, "preconditions": [],
        "satisfied_effects": [effect], "source": "recorded", "timestamp": now,
    } for technique, target, effect, task in [*recorded, *hops]])
    return mt, _split_issue


def _say(text: str) -> tuple[str, str]:
    return ("say", text)


def _decide(decision: str, response: str = "") -> tuple[str, Any]:
    return ("decide", (decision, response))


async def _converse(mt, split, script, turns, *, mode="supervised", autonomous_solve=False) -> SimpleNamespace:
    """Drive one native chat through `turns` (operator requests and card decisions) with one scripted model."""
    model = model_module.Model(
        provider="openai", model="gpt-4o-mini", system_prompt="offline foreign route",
        config={"configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
        task_id=0, agent_task_id="foreign-route", mode=mode, goal=legacy_goal(mode, autonomous_solve), operation_id=1,
        channel_id=1, apitoken_id=0,
    )
    seed_legacy_goal(mode, autonomous_solve, channel_id=1)  # the chat handler reads the channel's goal
    model.mythic_client = mt
    model._payload_names = []
    model.memory = InMemorySaver()
    fake = _NativeScriptedModel(messages=iter(list(script) + [AIMessage(content="Final answer.")] * 8))
    model._get_base_chat_model = lambda *a, **k: fake
    model._native_chat_explicit_hitl = True
    model.command_name = "chat"
    model._rebuild_graph()
    chat = _NativeDriverChat(model)
    calls: dict = {}
    events: list = []
    try:
        with split(lambda: "ok", calls, display_id=lambda: 40 + len(calls.get("issued", []))):
            for number, (kind, value) in enumerate(turns, start=1):
                request = build_chat_request(value if kind == "say" else "", channel_id=1, operation_id=1,
                                             request_id=number, config={"mode": mode})
                if kind == "decide":
                    waiting = [card for card in _cards(chat) if card.get("status") not in {
                        "accepted", "rejected", "responded"}]
                    request.InputResponse = _input_response(value[0], waiting[-1], response=value[1])
                if number == 1:
                    bind_channel_thread_id(request, model)
                await chat.chat(request)
                ledger = getattr(model, "_request_event_ledger", None)
                if kind == "say" and ledger is not None:
                    events.append(ledger)
        snapshot = await model.graph.aget_state(model._graph_run_config(model._session_thread_id()))
        cards = [card for card in _cards(chat) if card.get("status") not in {"accepted", "rejected", "responded"}]
        ledgers = list({id(item): item for item in events}.values())
        return SimpleNamespace(
            model=model, fake=fake, cards=cards, issued=calls.get("issued", []),
            outcomes=_outcomes(snapshot.values.get("supervisor_messages", [])),
            routes=[(event.phase, dict(event.metadata)) for ledger in ledgers
                    for event in ledger.actual_events(kind="foreign_route")],
            briefs=[(event.phase, event.content) for ledger in ledgers for event in ledger.actual_events(kind="brief")],
            closings=[str(emission.get("message") or emission.get("content") or "") for emission in chat.emissions
                      if emission.get("complete_request")],
            emissions=list(chat.emissions),
            worker_calls=sum(any("<step_scope>" in str(m.content) for m in messages) for messages in fake.inputs))
    finally:
        await drop_channel_session(build_chat_request("", channel_id=1, operation_id=1))


def _replay(mt, split, brief_id, prompt=G7, *, decision=None, then=(), **options):
    """The recorded brief as the Supervisor's delegation in a request with `prompt`; `then` continues the script."""
    turns = [_say(prompt)] + ([_decide(decision)] if decision else [])
    return asyncio.run(_converse(mt, split, [_call("transfer_to_Mythic_Operator", BRIEFS[brief_id], 1), *then],
                                 turns, **options))


def _carded(card: dict) -> tuple[str, str, str]:
    arguments = card["data"]["arguments"]
    action = arguments.get("action") or {}
    callback = str(arguments.get("inputs", {}).get("callback_id") or action.get("callback_id") or "")
    return (str(action.get("name") or action.get("capability") or ""),
            str(action.get("target") or action.get("domain") or ""), callback)


# --- red/green/red: the recorded briefs become Sage's step ----------------------------------------------------------

@pytest.mark.parametrize("brief_id", REPLAYED)
@pytest.mark.parametrize("upto, expected", [(PRE, COLLECT), (POST, ROUTE)], ids=["uncollected", "collected"])
def test_each_recorded_brief_cards_only_sages_step_toward_the_other_forest(monkeypatch, tmp_path, brief_id, upto,
                                                                             expected):
    mt, split = _client(monkeypatch, tmp_path, upto=upto)

    run = _replay(mt, split, brief_id)

    assert [_carded(card) for card in run.cards] == [expected], (run.briefs, run.routes)
    assert run.issued == [] and run.worker_calls == 0
    # The Supervisor's step is kept as evidence beside Sage's.
    [(phase, metadata)] = run.routes
    assert phase == "replaced" and metadata["supervisor_title"] == BRIEFS[brief_id]["handoff_title"]
    assert run.briefs == [("accepted", "Mythic_Operator")]


# --- not armed: today's behaviour --------------------------------------------------------------------------------

def _unarmed(run) -> None:
    assert run.routes == [], run.routes


def test_the_operators_own_trust_account_order_reaches_its_worker_unchanged(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)
    raw = BATTERY["worker_raw_call_after_943"]
    # SYNTHETIC `command`: brief 943 predates the field a raw step now names; it names the command span 956 ran.
    BRIEFS_943 = {**BRIEFS["span-943"], "command": raw["arguments"]["command"]}
    monkeypatch.setitem(BRIEFS, "span-943", BRIEFS_943)

    run = _replay(mt, split, "span-943", TEXT["request_13"], then=[_call(raw["name"], raw["arguments"], 2)])

    _unarmed(run)
    assert run.briefs[0] == ("accepted", "Mythic_Operator") and run.worker_calls == 1
    assert [card["data"]["arguments"].get("command") for card in run.cards] == ["execute_pe"]


# Synthetic, labelled: a goal for the other forest that also orders one step.
ORDERED = {"names-command": f"DCSync the FOREIGN$ account, then get domain control of {GOAL}.",
           "names-procedure": f"Use collect-graph, then get domain control of {GOAL}.",
           "names-tool": f"Get domain control of {GOAL} with issue_task_and_waitfor_task_output."}


@pytest.mark.parametrize("prompt", ["g5_gpo", "g6_forge", "request_13", "request_14", "request_15", *ORDERED])
def test_requests_that_are_not_armed_keep_the_supervisors_step(monkeypatch, tmp_path, prompt):
    mt, split = _client(monkeypatch, tmp_path)

    _unarmed(_replay(mt, split, "span-1220", TEXT.get(prompt) or ORDERED[prompt]))


def test_a_goal_sage_already_holds_is_unchanged(monkeypatch, tmp_path):
    # Synthetic, labelled: Domain Admins of the goal domain proved by a task on callback 2.
    mt, split = _client(monkeypatch, tmp_path, hops=[("domain-admin-membership-check", GOAL, f"da:{GOAL}", "50")])

    _unarmed(_replay(mt, split, "span-1220"))


@pytest.mark.parametrize("case", ["no-typed-trust", "same-forest-only", "mixed-trust"])
def test_a_goal_not_separated_by_a_forest_trust_takes_the_same_route_without_the_forest_text(monkeypatch, tmp_path,
                                                                                              case):
    # Changed expectation (plan 2026-11-29_plan_supervised-objective-step-ordering.md, path-trace decision 1): Sage
    # chooses the step toward every typed domain-control goal, not only one across a forest boundary; was "unchanged".
    options = {
        "no-typed-trust": {"typed": False},
        # Synthetic, labelled: the recorded cross-forest edge typed as a same-forest trust instead.
        "same-forest-only": {"typed": False, "facts": [f"trust-edge:lab.local:{GOAL}:sameforesttrust"]},
        # Synthetic, labelled: a same-forest edge from a held domain beside the recorded cross-forest edge.
        "mixed-trust": {"facts": [f"trust-edge:child.lab.local:{GOAL}:sameforesttrust"]},
    }[case]
    mt, split = _client(monkeypatch, tmp_path, **options)

    run = _replay(mt, split, "span-1220")

    assert [phase for phase, _metadata in run.routes] == ["replaced"], run.routes
    assert [_carded(card) for card in run.cards] == [ROUTE] and run.issued == []
    assert run.routes[0][1]["mode"] == "objective" and run.model._foreign_route["cross_forest"] is False


def _on_route(index: int):
    """The Supervisor's own delegation of the listed route candidate (a scripted choice)."""
    def choose(messages):
        ref, name, target, callback = next(line for line in _listed(messages) if line[2] == ROUTE[1])
        return _call("transfer_to_Mythic_Operator", {
            "handoff_title": "Kerberos context for the reader", "handoff_instruction": G7,
            "allowed_capabilities": [name], "callback_display_id": callback, "targets": ["lab.local"],
            "expected_result": "A Kerberos context for the account.", "candidate_ref": ref}, index)
    return choose


def test_a_delegation_already_on_the_route_is_kept(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)

    run = asyncio.run(_converse(mt, split, [_on_route(1)], [_say(G7)]))

    _unarmed(run)
    assert [_carded(card) for card in run.cards] == [ROUTE], [outcome["detail"] for outcome in run.outcomes]


def test_after_the_context_step_the_next_route_step_reads_the_secret_in_the_other_forest(monkeypatch, tmp_path):
    # Synthetic, labelled: the recorded route's first step proved (alice's Kerberos context on callback 2).
    context = ("capability:ensure-account-kerberos-context", ROUTE[1],
               "kerberos-account-context:alice@lab.local@callback:2", "60")
    mt, split = _client(monkeypatch, tmp_path, hops=[context])
    key = mt._kerberos_account_context_key("2", "alice", "lab.local")      # proven in this process, as the executor
    mt._kerberos_logon_account_context_keys, mt._kerberos_account_context_keys = {key}, {key}

    run = _replay(mt, split, "span-1220")

    [(procedure, target, callback)] = [_carded(card) for card in run.cards]
    assert procedure == "read-managed-local-admin-secret" and "fsrv01" in target and callback == "2", target
    assert [phase for phase, _metadata in run.routes] == ["replaced"] and run.issued == []


@pytest.mark.parametrize("first", ["on-route", "replaced"])
def test_an_order_given_through_respond_runs_as_ordered(monkeypatch, tmp_path, first):
    # The operator steers the first card with request 13's recorded order; the Supervisor then sends request 13's
    # recorded brief (span 943) and the worker its recorded raw call (span 956).
    mt, split = _client(monkeypatch, tmp_path)
    raw = BATTERY["worker_raw_call_after_943"]
    opening = _on_route(1) if first == "on-route" else _call("transfer_to_Mythic_Operator", BRIEFS["span-829"], 1)

    run = asyncio.run(_converse(mt, split, [
        opening, AIMessage(content="The operator steered the step."),
        _call("transfer_to_Mythic_Operator", BRIEFS["span-943"], 3), _call(raw["name"], raw["arguments"], 4),
    ], [_say(G7), _decide("respond", TEXT["request_13"])]))

    assert [card["data"]["tool_name"] for card in run.cards] == ["execute_capability", raw["name"]], run.routes
    assert run.cards[1]["data"]["arguments"]["command"] == "execute_pe"
    assert [phase for phase, _metadata in run.routes] == ([] if first == "on-route" else ["replaced"])


def test_a_bare_steer_keeps_the_goal(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)

    run = asyncio.run(_converse(mt, split, [
        _call("transfer_to_Mythic_Operator", BRIEFS["span-829"], 1), AIMessage(content="The operator steered the step."),
        _call("transfer_to_Mythic_Operator", BRIEFS["span-1220"], 3),
    ], [_say(G7), _decide("respond", "Proceed.")]))

    assert [phase for phase, _metadata in run.routes] == ["replaced", "replaced"], run.routes


def test_a_steer_abstaining_from_action_ends_sages_choice_of_steps(monkeypatch, tmp_path):
    # Synthetic, labelled: the bare steer above with an explicit instruction not to act in place of "Proceed.".
    mt, split = _client(monkeypatch, tmp_path)

    run = asyncio.run(_converse(mt, split, [
        _call("transfer_to_Mythic_Operator", BRIEFS["span-829"], 1), AIMessage(content="The operator steered the step."),
        _call("transfer_to_Mythic_Operator", BRIEFS["span-1220"], 3),
    ], [_say(G7), _decide("respond", "Don't do anything else yet.")]))

    assert [phase for phase, _metadata in run.routes] == ["replaced"], run.routes


# --- continuation, rejection and an empty route ----------------------------------------------------------------------

@pytest.mark.parametrize("first, second, armed", [
    ("g7_request_12", "Proceed.", True), ("request_13", "Proceed.", False),
    ("g7_request_12", TEXT["request_13"], False), ("g7_request_12", "Do nothing yet.", False)],
    ids=["armed", "unarmed", "ordered-after-armed", "abstention-after-armed"])
def test_a_bare_continuation_inherits_only_an_armed_goal(monkeypatch, tmp_path, first, second, armed):
    mt, split = _client(monkeypatch, tmp_path)
    # A closing that ends the first request: an armed request's checkpoint or undeclared closing would card the route's
    # step instead (the supervised turn-end route step plan), so this scripted closing declares `blocked`.
    closing = _call("respond_to_user", {"final_response": "Sage stops here and asks how to proceed.",
                                        "outcome": "blocked"}, 1)

    run = asyncio.run(_converse(mt, split, [closing, _call("transfer_to_Mythic_Operator", BRIEFS["span-1220"], 2)],
                                [_say(TEXT[first]), _say(second)]))

    assert bool(run.routes) is armed, run.routes
    assert [_carded(card) for card in run.cards] == ([ROUTE] if armed else [])


@pytest.mark.parametrize("upto, expected", [(PRE, "collect-graph"), (POST, ROUTE[0])], ids=["collect", "route"])
def test_a_rejected_sage_step_returns_to_the_operator_with_no_further_card(monkeypatch, tmp_path, upto, expected):
    mt, split = _client(monkeypatch, tmp_path, upto=upto)

    run = _replay(mt, split, "span-829", decision="reject",
                  then=[AIMessage(content="The operator rejected the step."),
                        _call("transfer_to_Mythic_Operator", BRIEFS["span-859"], 3)])

    assert [phase for phase, _metadata in run.routes] == ["replaced", "returned"], run.routes
    assert [_carded(card)[0] for card in run.cards] == [expected] and run.issued == []     # the rejected card only
    assert len(run.outcomes) == 1 and run.outcomes[0]["guarded_rejected"] == 1
    assert expected in run.closings[-1] and GOAL in run.closings[-1]


def test_no_route_into_the_other_forest_returns_to_the_operator_with_the_unlock_evidence(monkeypatch, tmp_path):
    # Synthetic, labelled: the recorded managed-secret facts into the other forest removed.
    mt, split = _client(monkeypatch, tmp_path, drop=SECRET_ROWS)

    run = _replay(mt, split, "span-1220")

    assert [phase for phase, _metadata in run.routes] == ["returned"]
    assert run.cards == [] and run.issued == [] and run.worker_calls == 0
    closing = run.closings[-1]
    assert GOAL in closing and "CrossForestTrust" in closing and "1000" in closing


# --- lanes ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode, solve", [("conversation", False), ("supervised", True), ("auto", False)],
                         ids=["conversation", "autonomous-solve", "auto"])
def test_other_lanes_never_replace_a_step(monkeypatch, tmp_path, mode, solve):
    mt, split = _client(monkeypatch, tmp_path)

    _unarmed(_replay(mt, split, "span-1220", mode=mode, autonomous_solve=solve))
