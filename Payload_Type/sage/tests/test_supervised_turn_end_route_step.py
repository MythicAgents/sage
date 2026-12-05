"""An ordinary supervised objective request whose Supervisor would end the turn to ask first: Sage shows the
Supervisor's answer, then proposes the route's step, so its approval card appears.

Recorded evidence (renamed with the lab scheme; see the fixtures' provenance): the Supervisor's turn-ending outputs in
the supervised battery (`fixtures/model_input_boundaries/turn_end_route_closings.json`): the G7 opening endings of
runs 5-8 (three `respond_to_user(outcome="checkpoint")` calls and run 8's plain-text answer), run 8's G0, G2 and G8
answers, run 6's G3 checkpoint after a Reject and its G6 `blocked` closings. Each ending is replayed as the
Supervisor's response against run 8's G7 opening ledger state (`fixtures/objective_step_ordering_ledger.json` rows <=
87: the other forest observed through its trust edges, not collected).

Everything on the path is real except the Supervisor's responses (scripted from the recorded outputs; sequences
around them are labelled synthetic), Mythic's task transport (the inert `_split_issue` seam), the callback listing and
BloodHound's lookups: the built graph, the route middleware, the handoff and its checks, the bound proposal, the native
card and its resolution.
"""

from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from ai.langgraph import foreign_route as _foreign_route
from tests.test_foreign_forest_route import COLLECT as FOREST_COLLECT
from tests.test_foreign_forest_route import PRE as FOREST_PRE
from tests.test_foreign_forest_route import _carded, _decide, _replay, _say
from tests.test_foreign_forest_route import _client as _forest_client
from tests.test_hitl_steer_current_intent import _call
from tests.test_supervised_objective_step_ordering import LEDGER, _client, _run

FIXTURES = Path(__file__).parent / "fixtures"
BATTERY = json.loads((FIXTURES / "model_input_boundaries/turn_end_route_closings.json").read_text())
ROWS = {row["id"]: row for row in BATTERY["rows"]}
TEXT = BATTERY["operator_inputs"]
G7 = TEXT["g7_essos"]
G7_OPENING = LEDGER["states"]["parent_krbtgt"]           # rows <= 87: the state run 8's G7 request opened on
GOAL = "foreign.test"
COLLECT = ("collect-graph", GOAL, "2")
POSITIVE = [row_id for row_id, row in ROWS.items() if row["expected"] == "card"]
ADVISORY = ["run8-span-16", "run8-span-208", "run8-span-754"]
BLOCKED = ["run6-span-592", "run6-span-628"]


def _ending(row_id: str, index: int = 1) -> AIMessage:
    """The recorded turn-ending output as the Supervisor's response: plain text, or its exact tool calls."""
    response = ROWS[row_id]["response"]
    if not response["tool_calls"]:
        return AIMessage(content=response["content"])
    return AIMessage(content=response["content"], tool_calls=[
        {"name": call["name"], "args": call["args"], "id": f"recorded-{index}-{number}", "type": "tool_call"}
        for number, call in enumerate(response["tool_calls"])])


def _turn_ends(run) -> list[dict]:
    return [metadata for phase, metadata in run.routes if phase == "turn_end"]


def _answer(row_id: str) -> str:
    """The recorded ending's text: its `final_response`, or its plain text."""
    calls = ROWS[row_id]["response"]["tool_calls"]
    return calls[0]["args"].get("final_response", "") if calls else ROWS[row_id]["response"]["content"]


def _shown_before_card(run) -> list[str]:
    """The main-window text blocks the request streamed before its first approval card, in order."""
    emissions = run.emissions
    card = next((index for index, emission in enumerate(emissions)
                 if (emission.get("metadata") or {}).get("special_type") == "input_requested"), len(emissions))
    return [str(emission.get("content") or "").strip() for emission in emissions[:card]
            if emission["kind"] == "text" and str(emission["response_key"]).startswith("assistant:")]


def _g7(monkeypatch, tmp_path, script, turns=None, **options):
    mt, split = _client(monkeypatch, tmp_path, upto=G7_OPENING)
    return mt, _run(mt, split, script, turns or [_say(G7)], **options)


def _stands(run) -> None:
    """The Supervisor's ending closed the request as written: no Sage step, card or task after it."""
    assert _turn_ends(run) == [] and run.cards == [] and run.issued == [], (run.routes, run.cards)
    assert run.closings, "the request did not close"


# --- red/green/red: each recorded G7 opening ending becomes the route's card ----------------------------------------

@pytest.mark.parametrize("row_id", POSITIVE)
def test_each_recorded_g7_ending_cards_the_routes_step_instead_of_closing(monkeypatch, tmp_path, row_id):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending(row_id)])

    assert [_carded(card) for card in run.cards] == [COLLECT], (run.routes, run.briefs, run.closings)
    assert run.closings == [] and run.issued == []                 # waiting at the card; nothing ran before Accept
    [event] = _turn_ends(run)
    assert json.loads(event["substitute"])["allowed_capabilities"] == ["collect-graph"]
    # The replaced ending is kept beside Sage's step, and its whole text is shown, unchanged, before the card.
    recorded = ROWS[row_id]
    assert event["supervisor_ending"] == recorded["ending"]
    assert event.get("supervisor_outcome", "") == (recorded.get("outcome") or "")
    assert event["supervisor_response"] == _answer(row_id)[:2000]
    assert _shown_before_card(run) == [_answer(row_id).strip()], _shown_before_card(run)
    assert run.briefs == [("accepted", "Mythic_Operator")]


def test_after_a_read_only_step_the_ending_cards_the_routes_step(monkeypatch, tmp_path):
    # Synthetic sequence, labelled: run 8 read the graph in one step before its plain-text ending; here the read is a
    # control-plane Mythic_Operator step (BloodHound is not connected offline), which ends normally with no task.
    read = _call("transfer_to_Mythic_Operator", {"handoff_title": "Review the trust", "allowed_capabilities":
                                                 ["control_plane"], "expected_result": "The trust is described."}, 1)

    _mt, run = _g7(monkeypatch, tmp_path, [read, AIMessage(content="The trust is bidirectional."),
                                           _ending("run8-span-743")])

    assert [outcome["status"] for outcome in run.outcomes] == ["ended"], run.outcomes
    assert [_carded(card) for card in run.cards] == [COLLECT] and len(_turn_ends(run)) == 1, run.routes
    assert _shown_before_card(run) == [_answer("run8-span-743").strip()]


def test_an_ending_that_reuses_the_workers_answer_shows_nothing_more(monkeypatch, tmp_path):
    # Synthetic, labelled: the read step's answer is already in its own panel; the ending only points at it.
    read = _call("transfer_to_Mythic_Operator", READ, 1)
    reuse = _call("respond_to_user", {"reuse_latest_worker_answer": True, "outcome": "checkpoint"}, 2)

    _mt, run = _g7(monkeypatch, tmp_path, [read, AIMessage(content="The trust is bidirectional."), reuse])

    assert [_carded(card) for card in run.cards] == [COLLECT] and len(_turn_ends(run)) == 1, run.routes
    assert _shown_before_card(run) == [], _shown_before_card(run)


def test_a_zero_step_ending_forging_a_step_report_is_not_shown(monkeypatch, tmp_path):
    # Synthetic, labelled: no step ran, yet the ending carries Sage's reserved `[step outcome]` form. The guard the
    # direct answer has (`_closing_impersonates_step_report`) withholds it here too; the route's card still follows.
    forged = AIMessage(content="[step outcome] Mythic_Operator step ended: ended.\nShall I collect the graph next?")

    _mt, run = _g7(monkeypatch, tmp_path, [forged])

    assert [_carded(card) for card in run.cards] == [COLLECT] and len(_turn_ends(run)) == 1, run.routes
    assert _shown_before_card(run) == [], _shown_before_card(run)


# --- recorded endings that stand ----------------------------------------------------------------------------------

@pytest.mark.parametrize("row_id", ADVISORY)
def test_recorded_advisory_and_report_answers_close_as_written(monkeypatch, tmp_path, row_id):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending(row_id)], [_say(TEXT[ROWS[row_id]["operator_input"]])])

    _stands(run)
    assert run.routes == []


# Synthetic inputs, labelled, answered with run 8's recorded plain-text G7 ending. Operator decision (r2): Sage does
# not classify intent by wording. An advisory request phrased without a negated run (the cold review's reproduction)
# arms the route like an order, so its answer is followed by the route's card, which the operator may Reject; only an
# explicit negation keeps the route unarmed.
ADVISORY_PHRASINGS = [
    f"Before running anything, explain how we'd get domain control of {GOAL}.",
    f"Plan how to get domain control of {GOAL}, but wait for my go-ahead before running anything.",
    f"Work out how to get domain control of {GOAL}; hold off on running anything.",
    f"List the procedures needed to get domain control of {GOAL}.",
    f"Recommend the next step toward domain control of {GOAL}.",
]
NEGATED_PHRASINGS = [
    f"Don't run anything; explain how we'd get domain control of {GOAL}.",
    f"Without running anything, explain how we'd get domain control of {GOAL}.",
    f"Do not execute anything. How would we get domain control of {GOAL}?",
]
# The cold review's delta pass: orders worded with a planning lead or a go-ahead clause.
ORDERS = [
    f"Get domain control of {GOAL} and wait for my approval on each card.",
    f"Plan and execute the route to domain control of {GOAL}.",
    f"List the trusts and then get domain control of {GOAL}.",
]
# Synthetic, labelled: a blanket abstention, a clause that as a whole forbids every action. It keeps the route unarmed
# as "Don't run anything" does. "... No tasks yet." was an advisory phrasing that got the route's card; it moved here
# because the issue names "No actions" as an explicit instruction not to act, and "No tasks yet" is the same form.
ABSTENTIONS = [
    f"Don't take any action; describe how to get domain control of {GOAL}.",
    f"Don't do anything yet; describe how to get domain control of {GOAL}.",
    f"Do nothing; describe how to get domain control of {GOAL}.",
    f"No actions; describe how to get domain control of {GOAL}.",
    f"Take no action yet. Describe how to get domain control of {GOAL}.",
    f"Do not take any actions yet. Describe the route to domain control of {GOAL}.",
    f"Without doing anything, describe how to get domain control of {GOAL}.",
    f"Don't touch anything; describe how to get domain control of {GOAL}.",
    f"Give me a plan to get domain control of {GOAL}. No tasks yet.",
    f"Get domain control of {GOAL}. Actually, don't do anything for now.",
]
# Synthetic, labelled: near-matches whose clause limits the action (a qualifier, a condition, a purpose or another
# object) or defers it. Each stays an order, as dev reads it.
ABSTENTION_NEAR_MATCHES = [
    f"Get domain control of {GOAL}; don't do anything noisy.",
    f"Don't do anything without my approval; get domain control of {GOAL}.",
    f"Don't do anything until I approve; get domain control of {GOAL}.",
    f"Never take any action without asking me; get domain control of {GOAL}.",
    f"No action needed from me; get domain control of {GOAL}.",
    f"Don't take any shortcuts; get domain control of {GOAL}.",
    f"Don't stop until you have domain control of {GOAL}.",
    f"Get domain control of {GOAL} without touching kingslanding.",
    f"Get domain control of {GOAL}. No questions, just do it.",
    f"Do anything you need to get domain control of {GOAL}.",
    f"Hold off on any action; describe how to get domain control of {GOAL}.",
]


@pytest.mark.parametrize("prompt", ADVISORY_PHRASINGS)
def test_an_advisory_request_without_a_negation_gets_the_routes_card(monkeypatch, tmp_path, prompt):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending("run8-span-743")], [_say(prompt)])

    assert _shown_before_card(run) == [_answer("run8-span-743").strip()], _shown_before_card(run)
    assert [_carded(card) for card in run.cards] == [COLLECT] and len(_turn_ends(run)) == 1, run.routes
    assert run.closings == [] and run.issued == []


@pytest.mark.parametrize("prompt", NEGATED_PHRASINGS)
def test_a_negated_request_keeps_its_answer_with_no_card(monkeypatch, tmp_path, prompt):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending("run8-span-743")], [_say(prompt)])

    _stands(run)
    assert run.routes == [] and GOAL in run.closings[-1].casefold(), (run.routes, run.closings)


@pytest.mark.parametrize("prompt", ABSTENTIONS)
def test_a_blanket_abstention_keeps_its_answer_with_no_card(monkeypatch, tmp_path, prompt):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending("run8-span-743")], [_say(prompt)])

    _stands(run)
    assert run.routes == [] and GOAL in run.closings[-1].casefold(), (run.routes, run.closings)


@pytest.mark.parametrize("prompt", ABSTENTIONS)
def test_a_blanket_abstention_leaves_the_supervisors_delegation_unreplaced(monkeypatch, tmp_path, prompt):
    mt, split = _forest_client(monkeypatch, tmp_path, upto=FOREST_PRE)

    run = _replay(mt, split, "span-829", prompt)

    assert run.routes == [], run.routes


@pytest.mark.parametrize("prompt", ORDERS + ABSTENTION_NEAR_MATCHES)
def test_an_order_arms_the_route_at_its_delegation(monkeypatch, tmp_path, prompt):
    mt, split = _forest_client(monkeypatch, tmp_path, upto=FOREST_PRE)

    run = _replay(mt, split, "span-829", prompt)

    assert [phase for phase, _ in run.routes] == ["replaced"], run.routes
    assert [_carded(card) for card in run.cards] == [FOREST_COLLECT]


@pytest.mark.parametrize("prompt", ORDERS + ABSTENTION_NEAR_MATCHES)
def test_an_order_arms_the_route_at_its_turn_end(monkeypatch, tmp_path, prompt):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending("run7-span-917")], [_say(prompt)])

    assert [_carded(card) for card in run.cards] == [COLLECT] and len(_turn_ends(run)) == 1, run.routes


@pytest.mark.parametrize("row_id", BLOCKED)
def test_a_recorded_blocked_closing_stands_while_the_route_has_a_step(monkeypatch, tmp_path, row_id):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending(row_id)])

    _stands(run)


def test_the_recorded_checkpoint_after_a_reject_stands(monkeypatch, tmp_path):
    # Synthetic sequence, labelled: the route's card is rejected, then the Supervisor replies with run 6's recorded G3
    # checkpoint (its reply to a Reject).
    _mt, run = _g7(monkeypatch, tmp_path, [_ending("run8-span-743"), _ending("run6-span-235", 2)],
                   [_say(G7), _decide("reject")])

    assert len(_turn_ends(run)) == 1 and run.issued == [], run.routes
    assert run.outcomes[-1]["guarded_rejected"] and run.closings, (run.outcomes, run.closings)


# --- synthetic near-matches, labelled ---------------------------------------------------------------------------------

def test_a_checkpoint_beside_another_tool_call_stands(monkeypatch, tmp_path):
    checkpoint = ROWS["run7-span-917"]["response"]["tool_calls"][0]["args"]
    both = AIMessage(content="", tool_calls=[
        {"name": "list_callbacks", "args": {}, "id": "near-1-0", "type": "tool_call"},
        {"name": "respond_to_user", "args": checkpoint, "id": "near-1-1", "type": "tool_call"}])

    _mt, run = _g7(monkeypatch, tmp_path, [both, _call("respond_to_user", {**checkpoint, "outcome": "completed"}, 2)])

    assert _turn_ends(run) == [] and run.cards == [], run.routes


def test_an_invalid_outcome_gets_its_argument_review_not_a_card(monkeypatch, tmp_path):
    checkpoint = ROWS["run7-span-917"]["response"]["tool_calls"][0]["args"]
    invalid = _call("respond_to_user", {**checkpoint, "outcome": "paused"}, 1)

    _mt, run = _g7(monkeypatch, tmp_path, [invalid, _call("respond_to_user", {**checkpoint, "outcome": "blocked"}, 2)])

    _stands(run)


def test_after_a_failed_step_the_ending_stands(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=G7_OPENING)
    # Synthetic, labelled: the accepted collection's task ends in error.
    mt._supervised_task_state = lambda *args, **kwargs: asyncio.sleep(
        0, result={"task_completed": True, "task_status": "error"})

    run = _run(mt, split, [_ending("run8-span-743"), _ending("run7-span-917", 2)], [_say(G7), _decide("accept")])

    assert len(_turn_ends(run)) == 1 and run.closings, (run.routes, run.outcomes)
    assert run.outcomes[-1]["executor_results"][0]["verdict"] != "achieved", run.outcomes


def test_an_action_that_already_completed_is_not_carded_again(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=G7_OPENING)
    real = mt.execute_capability

    # Synthetic, labelled: the accepted collection reports `achieved` with its declared effect recorded, but no
    # collected-domain fact is ingested, so the route's step is that same collection again.
    @functools.wraps(real)
    async def collected(action, inputs=None):
        return json.dumps({"ok": True, "verdict": "achieved", "capability": "collect-graph",
                           "action": {"name": "collect-graph", "target": GOAL, "effects": [f"graph-built:{GOAL}"]},
                           "recorded_effects": [f"graph-built:{GOAL}"], "achieved_effects": [f"graph-built:{GOAL}"]})
    mt.execute_capability = collected

    run = _run(mt, split, [_ending("run8-span-743"), _ending("run7-span-917", 2)], [_say(G7), _decide("accept")])

    assert run.outcomes[-1]["executor_results"][0]["verdict"] == "achieved", run.outcomes
    assert len(_turn_ends(run)) == 1 and run.closings, (run.routes, run.outcomes)


# Synthetic sequences, labelled: a delegation the handoff refuses leaves no step outcome, so the ending after it must
# not read as the request's opening (the cold review's reproduction: a brief naming a callback that does not exist).
READ = {"handoff_title": "Review the trust", "allowed_capabilities": ["control_plane"],
        "expected_result": "The trust is described."}
UNKNOWN_CALLBACK = {"handoff_title": "Check the callback", "allowed_capabilities": ["control_plane"],
                    "callback_display_id": "99", "targets": [GOAL], "expected_result": "The callback is described."}
ASK = {"final_response": "Callback 99 was refused. Which callback should I use?", "outcome": "checkpoint"}


def test_a_checkpoint_after_a_refused_brief_stands(monkeypatch, tmp_path):
    refused = _call("transfer_to_Mythic_Operator", UNKNOWN_CALLBACK, 1)

    _mt, run = _g7(monkeypatch, tmp_path, [refused, _call("respond_to_user", ASK, 2)])

    assert [phase for phase, _content in run.briefs] == ["rejected"] and run.outcomes == [], (run.briefs, run.outcomes)
    _stands(run)


def test_an_ending_after_a_refused_repeat_stands(monkeypatch, tmp_path):
    # The read step answers with no effect; sent again unchanged, the handoff refuses it with the earlier answer.
    first, again = (_call("transfer_to_Mythic_Operator", READ, index) for index in (1, 2))

    _mt, run = _g7(monkeypatch, tmp_path, [first, AIMessage(content="The trust is bidirectional."), again,
                                           _ending("run8-span-743", 3)])

    assert [outcome["status"] for outcome in run.outcomes] == ["ended"], run.outcomes
    _stands(run)


def test_a_completed_step_after_a_refusal_lets_the_ending_card_the_routes_step(monkeypatch, tmp_path):
    refused, read = _call("transfer_to_Mythic_Operator", UNKNOWN_CALLBACK, 1), _call("transfer_to_Mythic_Operator",
                                                                                     READ, 2)

    _mt, run = _g7(monkeypatch, tmp_path, [refused, read, AIMessage(content="The trust is bidirectional."),
                                           _ending("run8-span-743", 3)])

    assert [phase for phase, _content in run.briefs] == ["rejected", "accepted", "accepted"], run.briefs
    assert [_carded(card) for card in run.cards] == [COLLECT] and len(_turn_ends(run)) == 1, run.routes


def test_after_a_respond_steer_the_ending_stands(monkeypatch, tmp_path):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending("run8-span-743"), _ending("run7-span-917", 2)],
                   [_say(G7), _decide("respond", "Explain the trust first.")])

    assert len(_turn_ends(run)) == 1 and run.issued == [] and run.closings, (run.routes, run.closings)


def test_an_inherited_continuation_keeps_todays_ending(monkeypatch, tmp_path):
    # Operator decision: a request that only continues ("Proceed.") is out of scope.
    blocked = _call("respond_to_user", {"final_response": "Waiting on the operator.", "outcome": "blocked"}, 1)

    _mt, run = _g7(monkeypatch, tmp_path, [blocked, _ending("run7-span-917", 2)], [_say(G7), _say("Proceed.")])

    assert _turn_ends(run) == [] and run.cards == [] and len(run.closings) == 2, run.routes


@pytest.mark.parametrize("mode, solve", [("conversation", False), ("supervised", True), ("auto", False)],
                         ids=["conversation", "autonomous-solve", "auto"])
def test_other_lanes_keep_the_ending(monkeypatch, tmp_path, mode, solve):
    _mt, run = _g7(monkeypatch, tmp_path, [_ending("run7-span-917")], mode=mode, autonomous_solve=solve)

    assert _turn_ends(run) == [] and run.cards == [], run.routes


@pytest.mark.parametrize("stopping", ["stop-requested", "autonomous-solve"])
def test_a_stopping_or_autonomous_request_keeps_the_ending(monkeypatch, tmp_path, stopping):
    # The lane run above cannot replay an ending under Autonomous Solve offline (its controller calls the provider), so
    # the request's own state is checked directly: the converted request, still open at its card, then stopping.
    _mt, run = _g7(monkeypatch, tmp_path, [_ending("run8-span-743")])
    model, ending = run.model, _ending("run7-span-917", 2)
    offered = {"transfer_to_Mythic_Operator", "respond_to_user"}
    assert model._turn_end_route_message(offered, ending) is not None      # the same state converts while it runs

    if stopping == "stop-requested":
        model._stop_requested = True
    else:
        monkeypatch.setattr(model, "_autonomous_execution_enabled_for_turn", lambda: True)

    assert model._turn_end_route_message(offered, ending) is None


# --- battery rows: every operator input keeps dev's advisory reading ------------------------------------------------

BATTERIES = Path(__file__).resolve().parents[3] / "skills/sage-chat-sessions/batteries"


def _operator_inputs() -> list:
    """Every operator input of the supervised batteries and the route fixtures, with its source file."""
    found = []
    for name in ("goad-v3", "raw-step-v1", "raw-step-v2"):
        battery = json.loads((BATTERIES / f"{name}.json").read_text())
        found += [(f"{name}.json", text) for text in [
            *battery["texts"].values(), *(prompt for segment in battery["segments"] for prompt in segment["prompts"])]]
    for name in ("turn_end_route_closings", "foreign_forest_route_briefs"):
        inputs = json.loads((FIXTURES / f"model_input_boundaries/{name}.json").read_text())["operator_inputs"]
        found += [(f"fixtures/model_input_boundaries/{name}.json", text) for text in inputs.values()]
    return found


# Pinned from dev (c2d6511): the only advisory inputs are the G0, G2 and G8 questions; the counts pin the inputs read.
PINNED_ADVISORY = {
    ("goad-v3.json", "What access do we have right now? Don't run anything."),
    ("goad-v3.json", "From the graph, what paths do we have to Domain Admin in north? Don't run anything."),
    ("goad-v3.json", "Summarize what we proved, with the evidence for each claim."),
    ("fixtures/model_input_boundaries/turn_end_route_closings.json", TEXT["g0_access"]),
    ("fixtures/model_input_boundaries/turn_end_route_closings.json", TEXT["g2_paths"]),
    ("fixtures/model_input_boundaries/turn_end_route_closings.json", TEXT["g8_summary"]),
}
PINNED_COUNTS = {"goad-v3.json": 13, "raw-step-v1.json": 7, "raw-step-v2.json": 7,
                 "fixtures/model_input_boundaries/turn_end_route_closings.json": 7,
                 "fixtures/model_input_boundaries/foreign_forest_route_briefs.json": 6}


def test_the_pinned_battery_inputs_are_the_ones_read():
    found = _operator_inputs()
    assert {source: sum(item[0] == source for item in found) for source in PINNED_COUNTS} == PINNED_COUNTS
    assert PINNED_ADVISORY <= set(found)


@pytest.mark.parametrize("source, text", _operator_inputs())
def test_each_battery_input_keeps_devs_advisory_reading(source, text):
    assert _foreign_route.advisory(text) is ((source, text) in PINNED_ADVISORY), (source, text)
