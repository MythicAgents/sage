"""A supervised domain-control objective in the domain Sage's foothold sits in: Sage keeps the request open until it
holds an exercised administrative access proof and the domain's krbtgt, each from a task this request issued.

Recorded evidence (renamed with the lab scheme; see the fixtures' provenance): the objective-track series' north
request in three runs (`fixtures/domain_control_objective_ledger.json` rows <= 17: the child graph with its typed
trust edges, the GPO step and `da:` admitted from a Domain Admins listing), each run's Supervisor closing
(`fixtures/model_input_boundaries/domain_control_closings.json`: `respond_to_user(outcome="completed")` with an
"Achieved" report), and the guided series' access-proof tasks (the same fixture's `access_proof_tasks`: the ticket
listings and the `dir \\\\DC\\C$` listing the frozen grader admitted). In all three runs the request closed
`completed` on membership alone; Sage now cards the access step, then the krbtgt step, and lets `completed` stand only
once both are proved in the request.

Everything on the path is real except the Supervisor's responses (scripted from the recorded closings; the closings
after each proof are labelled synthetic), Mythic's task transport (the inert `_split_issue` seam, answering with the
recorded access-proof outputs and the synthetic DCSync output of `test_precard_capability_refusals`), the callback
listing and BloodHound's lookups: the built graph, the route, the turn-end middleware, the handoff and its checks, the
bound proposal, the native card and its resolution, the production capability executors and verifiers, and the ledger.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from ai.langgraph import mythic_tools as package_mythic_tools
from ai.langgraph.mythic_tools import MythicTools
from tests.esl_fixtures import ingest_proof, seed_ledger
from tests.test_foreign_forest_route import _converse, _decide, _say
from tests.test_hitl_steer_current_intent import _call
from tests.test_precard_capability_refusals import DCSYNC_CHILD, SIDS
from tests.test_step_bounds import _callback, _live_callbacks

FIXTURES = Path(__file__).parent / "fixtures"
LEDGER = json.loads((FIXTURES / "domain_control_objective_ledger.json").read_text())
BATTERY = json.loads((FIXTURES / "model_input_boundaries/domain_control_closings.json").read_text())
ROWS = {row["id"]: row for row in BATTERY["rows"]}
OBJECTIVE = BATTERY["operator_inputs"]["objective"]
CLOSING = LEDGER["states"]["closing"]            # rows <= 17: the state each recorded closing was written on
DERIVED = LEDGER["states"]["derived"]            # row 18: the replication right derived from `da:` (no task)
CHILD = "child.lab.local"
ACCESS = ("ensure-kerberos-context", f"domain={CHILD};callback=2", "2")
KRBTGT = ("dcsync-krbtgt", f"domain={CHILD};account=krbtgt", "2")
ACCESS_EFFECT = f"kerberos-context:{CHILD}@callback:2"
KRBTGT_EFFECT = f"krbtgt-hash:{CHILD}"
MEMBERSHIP_TASK = "8"


def _ending(row_id: str, index: int = 1) -> AIMessage:
    """The recorded closing as the Supervisor's response, with its exact tool call."""
    response = ROWS[row_id]["response"]
    return AIMessage(content=response["content"], tool_calls=[
        {"name": call["name"], "args": call["args"], "id": f"recorded-{index}-{number}", "type": "tool_call"}
        for number, call in enumerate(response["tool_calls"])])


def _completed(text: str, index: int) -> AIMessage:
    """SYNTHETIC, labelled: a `completed` closing written after the proofs (the live check tests the real one)."""
    return _call("respond_to_user", {"final_response": text, "outcome": "completed"}, index)


def _client(monkeypatch, tmp_path, *, upto: int = CLOSING, drop=(), facts=(), hops=(), live: bool = True,
            denied: bool = False):
    """The recorded north rows <= `upto` (minus `drop`) on callback 2; `facts`/`hops` add labelled synthetic rows.
    Task transport answers each issued task with the recorded access-proof output for its command (in the recorded
    order) or the synthetic DCSync output, and keeps what it answered by display id. `denied` (synthetic, labelled):
    the share listing after the refresh is denied too, as the first one was (task 10's output for task 15's)."""
    from tests.test_engagement_wiring import _split_issue

    monkeypatch.setenv("SAGE_ENGAGEMENT_STATE_DIR", str(tmp_path / "engagement"))
    mt = MythicTools(agent_task_id="offline-domain-control")
    mt.client = object()
    store: list[dict] = []
    answered: dict[int, str] = {}

    async def create(client, credential, account, realm, comment, credential_type):
        store.append({"id": 500 + len(store), "account": account, "realm": realm, "type": credential_type,
                      "credential_text": credential, "comment": comment})
        return {"status": "success", "id": store[-1]["id"]}

    async def task_output(mythic, task_display_id, custom_return_attributes=None):
        text = answered.get(int(task_display_id), "")
        return [{"response_text": base64.b64encode(text.encode()).decode()}] if text else []

    mt._fetch_credentials_cached = lambda now, force=False: asyncio.sleep(0, result=list(store))
    monkeypatch.setattr(package_mythic_tools.mythic, "create_credential", create)
    monkeypatch.setattr(package_mythic_tools.mythic, "get_all_task_output_by_id", task_output)
    mt._fetch_command_schema = lambda command, callback_display_id, **kw: asyncio.sleep(0, result=[])
    mt._validate_command_parameters = lambda command, parameters, callback_display_id: asyncio.sleep(0, result=None)
    mt._authenticate_live_command = lambda command, callback: asyncio.sleep(
        0, result={"status": "available", "command": command})
    mt._resolve_payload_type = lambda callback_id: asyncio.sleep(0, result="apollo")
    mt._resolve_domain_sid = lambda domain: asyncio.sleep(0, result=SIDS.get(str(domain).casefold(), ""))
    controllers = {row["predicate"].split(":")[2]: f"{row['predicate'].split(':')[1]}.{row['predicate'].split(':')[2]}"
                   for row in LEDGER["rows"] if row["kind"] == "graph_fact"
                   and row["predicate"].startswith("domain-controller:")}
    mt._resolve_domain_controller_host = lambda domain: asyncio.sleep(0, result=controllers.get(
        str(domain).casefold(), ""))
    mt._supervised_task_state = lambda *args, **kwargs: asyncio.sleep(
        0, result={"task_completed": True, "task_status": "completed"})
    callback = LEDGER["callback"]
    mt._callbacks = _live_callbacks(mt, monkeypatch, [_callback(callback["display_id"], callback["host"],
                                                                callback["domain"], callback["user"])]
                                    if live else [])
    mt._recon_snapshot_cache = {("list_callbacks", "all"): [{"id": 2, "display_id": 2, "host": callback["host"]}]}
    rows = [row for row in LEDGER["rows"] if row["row"] <= upto and row["row"] not in drop]
    _seed(mt, rows, facts, hops)

    tasks = [dict(task) for task in LEDGER["access_proof_tasks"]]
    if denied:
        tasks[-1]["output"] = tasks[1]["output"]
    access = iter(tasks)

    def split(_output, calls=None, display_id=4242):
        def output():
            issued = (calls or {}).get("issued") or [{}]
            command = str(issued[-1].get("command_name") or "")
            text = DCSYNC_CHILD if command in {"execute_pe", "mimikatz", "dcsync"} else next(access)["output"]
            answered[40 + len(issued)] = text          # the id `_converse` gave this task (40 + issued count)
            return text
        return _split_issue(output, calls, display_id)

    async def records(task_ids):
        # Mythic's task rows as Sage reads them for a step's references: each answered task completed with `success`,
        # as the recorded access-proof tasks did (the transport seam; labelled).
        return {int(task): {"callback_display_id": 2, "status": "success", "completed": True}
                for task in task_ids if int(task) in answered}

    mt._step_task_records = records
    mt._answered = answered
    return mt, split


def _seed(mt, rows, facts=(), hops=()) -> None:
    proof = ingest_proof(mt._require_ledger_binding().engagement_key, task_id="5", job_id="job-5", callback_id="2")
    now = datetime.now(timezone.utc).isoformat()
    predicates = [row["predicate"] for row in rows if row["kind"] == "graph_fact"] + list(facts)
    for start in range(0, len(predicates), 60):
        seed_ledger(mt, graph_facts=[{"predicate": predicate, "source": "bloodhound:cypher", "timestamp": now,
                                      "ttl_seconds": 86400, "proof_envelope": proof}
                                     for predicate in predicates[start:start + 60]])
    recorded = [(row["technique"], row["target"], row["effect"], row["task_id"], row["satisfied_effects"])
                for row in rows if row["kind"] == "hop"]
    recorded += [(technique, target, effect, task, [effect]) for technique, target, effect, task in hops]
    if recorded:
        seed_ledger(mt, hops=[{
            "id": f"{technique}:{target}", "technique": technique, "target": target, "effect": effect,
            "status": "achieved", "evidence": {"mythic_task_id": task, "callback_id": "2"} if task else
            {"callback_id": "2"}, "preconditions": [], "satisfied_effects": satisfied, "source": "recorded",
            "timestamp": now,
        } for technique, target, effect, task, satisfied in recorded])


def _run(mt, split, script, turns):
    return asyncio.run(_converse(mt, split, [*script, AIMessage(content="Stopping here.")], turns))


def _carded_all(run) -> list[tuple[str, str, str]]:
    """Every approval card the request showed, in order (accepted ones too)."""
    found = []
    for emission in run.emissions:
        metadata = emission.get("metadata") or {}
        if metadata.get("special_type") != "input_requested":
            continue
        arguments = ((metadata.get("input_requested") or {}).get("data") or {}).get("arguments") or {}
        action = arguments.get("action") or {}
        callback = str((arguments.get("inputs") or {}).get("callback_id") or action.get("callback_id") or "")
        item = (str(action.get("name") or action.get("capability") or ""),
                str(action.get("target") or action.get("domain") or ""), callback)
        if item not in found:
            found.append(item)
    return found


def _turn_ends(run) -> list[dict]:
    return [metadata for phase, metadata in run.routes if phase == "turn_end"]


def _outcome(run) -> str:
    return run.model.request_turn_outcome()


# --- red/green/red: each recorded `completed` closing on membership alone becomes the access step's card ------------

@pytest.mark.parametrize("row_id", list(ROWS))
def test_each_recorded_completed_closing_on_membership_cards_the_access_step(monkeypatch, tmp_path, row_id):
    mt, split = _client(monkeypatch, tmp_path)

    run = _run(mt, split, [_ending(row_id)], [_say(OBJECTIVE)])

    assert _carded_all(run) == [ACCESS], (run.routes, run.closings)
    assert run.closings == [] and run.issued == [] and _outcome(run) != "completed"
    [event] = _turn_ends(run)
    assert (event["supervisor_ending"], event["supervisor_outcome"]) == ("respond_to_user", "completed")
    recorded = ROWS[row_id]["response"]["tool_calls"][0]["args"]["final_response"]
    assert event["supervisor_response"] == recorded[:2000]


def _shown_before_card(run) -> list[str]:
    """The main-window text blocks the request streamed before its first approval card, in order."""
    emissions = run.emissions
    card = next((index for index, emission in enumerate(emissions)
                 if (emission.get("metadata") or {}).get("special_type") == "input_requested"), len(emissions))
    return [str(emission.get("content") or "").strip() for emission in emissions[:card]
            if emission["kind"] == "text" and str(emission["response_key"]).startswith("assistant:")]


def test_the_operator_sees_what_is_missing_and_the_recorded_membership_not_the_completion_claim(monkeypatch,
                                                                                                   tmp_path):
    mt, split = _client(monkeypatch, tmp_path)

    run = _run(mt, split, [_ending("run1-span-218")], [_say(OBJECTIVE)])

    [shown] = _shown_before_card(run)
    assert "has not recorded control of child.lab.local as complete" in shown, shown
    assert f"Domain Admins membership is recorded (task {MEMBERSHIP_TASK})" in shown
    assert "`kerberos-context`" in shown and "`krbtgt-hash`" in shown
    assert "Achieved" not in shown


# --- the whole objective: access, then the krbtgt, then the completion stands ----------------------------------------

FINAL = ("Domain control of child.lab.local is complete. Exercised administrative access: the share listing of "
         "\\\\DC02.CHILD.LAB.LOCAL\\C$ (task {access}). Reusable authority: the domain's krbtgt, recorded from task "
         "{key}.")


def _final(mt, index: int):
    """SYNTHETIC, labelled: the closing after both proofs, citing the tasks the request actually issued."""
    def choose(messages):
        issued = sorted(mt._answered)
        return _completed(FINAL.format(access=issued[-2], key=issued[-1]), index)
    return choose


def test_after_the_access_proof_the_completion_cards_the_krbtgt_and_after_it_completes_once(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)

    run = _run(mt, split, [_ending("run1-span-218", 1), _ending("run2-span-229", 2), _final(mt, 3)],
               [_say(OBJECTIVE), _decide("accept"), _decide("accept")])

    assert _carded_all(run) == [ACCESS, KRBTGT], (run.routes, run.outcomes, run.closings)
    verdicts = [result["verdict"] for outcome in run.outcomes for result in outcome["executor_results"]]
    assert verdicts == ["achieved", "achieved"], run.outcomes
    assert [event["supervisor_outcome"] for event in _turn_ends(run)] == ["completed", "completed"]
    assert len(run.closings) == 1 and _outcome(run) == "completed", (run.closings, _outcome(run))
    assert "Domain control of child.lab.local is complete." in run.closings[0]
    assert "has not recorded control" not in run.closings[0]


# --- near-matches: evidence that must not let the request complete ---------------------------------------------------

def _hop(effect: str, task: str = "", *, status: str = "achieved", technique: str = "ensure-kerberos-context") -> dict:
    """SYNTHETIC, labelled: one ledger hop, as an earlier request or a broken record would leave it."""
    return {"id": f"{technique}:{effect}", "technique": technique, "target": effect, "effect": effect, "status": status,
            "evidence": {"mythic_task_id": task, "callback_id": "2"} if task else {"callback_id": "2"},
            "preconditions": [], "satisfied_effects": [effect], "source": "recorded",
            "timestamp": datetime.now(timezone.utc).isoformat()}


def _withheld(run, *needles: str) -> None:
    """The request closed `checkpoint`, led by Sage's line, with no card and no task."""
    assert _carded_all(run) == [] and run.issued == [], (run.routes, run.closings)
    assert _outcome(run) == "checkpoint" and len(run.closings) == 1, (_outcome(run), run.closings)
    assert "Sage has not recorded control of child.lab.local as complete" in run.closings[0]
    for needle in needles:
        assert needle in run.closings[0], run.closings[0]


def test_an_access_proof_from_an_earlier_request_is_not_repeated_and_does_not_complete(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)
    seed_ledger(mt, hops=[_hop(ACCESS_EFFECT, "12")])

    run = _run(mt, split, [_ending("run1-span-218")], [_say(OBJECTIVE)])

    _withheld(run, "proved by task 12 in an earlier request", "`krbtgt-hash`")


def test_both_proofs_from_an_earlier_request_do_not_complete_this_one(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)
    seed_ledger(mt, hops=[_hop(ACCESS_EFFECT, "12"), _hop(KRBTGT_EFFECT, "13", technique="dcsync")])

    run = _run(mt, split, [_ending("run3-span-215")], [_say(OBJECTIVE)])

    _withheld(run, "proved by task 12 in an earlier request", "proved by task 13 in an earlier request")


def test_an_access_record_without_a_task_does_not_count(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)
    seed_ledger(mt, hops=[_hop(ACCESS_EFFECT)])

    run = _run(mt, split, [_ending("run2-span-229")], [_say(OBJECTIVE)])

    _withheld(run, "recorded without a task, which does not count")


@pytest.mark.parametrize("hop", [
    _hop(f"kerberos-context:{CHILD}@callback:9", "12"),             # a callback that is not live
    _hop(ACCESS_EFFECT, "12", status="pending"),                       # not admitted
    _hop("krbtgt-hash:lab.local", "12", technique="dcsync"),          # the parent's krbtgt, not the child's
], ids=["dead-callback", "pending", "other-domain-krbtgt"])
def test_evidence_that_does_not_meet_a_requirement_leaves_the_access_step_to_take(monkeypatch, tmp_path, hop):
    mt, split = _client(monkeypatch, tmp_path)
    seed_ledger(mt, hops=[hop])

    run = _run(mt, split, [_ending("run1-span-218")], [_say(OBJECTIVE)])

    assert _carded_all(run) == [ACCESS], (run.routes, run.closings)
    assert run.closings == [] and _outcome(run) != "completed"


def test_a_failed_access_step_cannot_be_closed_completed(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, denied=True)

    run = _run(mt, split, [_ending("run1-span-218", 1), _ending("run2-span-229", 2)],
               [_say(OBJECTIVE), _decide("accept")])

    assert _carded_all(run) == [ACCESS] and len(_turn_ends(run)) == 1, (run.routes, run.outcomes)
    assert [result["verdict"] for result in run.outcomes[-1]["executor_results"]] != ["achieved"], run.outcomes
    assert _outcome(run) == "checkpoint" and len(run.closings) == 1, (_outcome(run), run.closings)
    assert "Sage has not recorded control of child.lab.local as complete" in run.closings[0]


# --- what stays as it was --------------------------------------------------------------------------------------------

TRUST_ROWS = (8, 9, 10, 11)       # the recorded trust edges and reachability between the child and its parent


def test_without_a_trust_within_the_forest_the_access_proof_alone_completes(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, drop=TRUST_ROWS)

    run = _run(mt, split, [_ending("run1-span-218", 1), _final(mt, 2)], [_say(OBJECTIVE), _decide("accept")])

    assert _carded_all(run) == [ACCESS], (run.routes, run.closings)
    assert _outcome(run) == "completed" and len(run.closings) == 1, (_outcome(run), run.closings)


def test_a_bare_continuation_completes_on_the_proofs_of_the_request_it_continues(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)
    # Synthetic, labelled: after the access step the Supervisor ends the request `blocked`; the operator says
    # "Proceed."; the Supervisor delegates toward the krbtgt; then it closes `completed`.
    stop = _call("respond_to_user", {"final_response": "Access is proved. Waiting.", "outcome": "blocked"}, 2)
    onward = _call("transfer_to_Mythic_Operator", {
        "handoff_title": "Continue toward domain control", "allowed_capabilities": ["dcsync-krbtgt"],
        "callback_display_id": "2", "targets": [CHILD], "expected_result": "The domain's krbtgt is recorded."}, 3)

    run = _run(mt, split, [_ending("run1-span-218", 1), stop, onward, _final(mt, 4)],
               [_say(OBJECTIVE), _decide("accept"), _say("Proceed."), _decide("accept")])

    assert _carded_all(run) == [ACCESS, KRBTGT], (run.routes, run.closings)
    assert _outcome(run) == "completed", (_outcome(run), run.closings)
    assert "has not recorded control" not in run.closings[-1]


@pytest.mark.parametrize("order, armed", [
    (f"DCSync the {CHILD} krbtgt.", False),                         # a bare order arms nothing
    (f"Get domain control of {CHILD}: run dcsync-krbtgt.", True),    # an objective naming its step arms `ordered`
], ids=["bare-order", "ordered-objective"])
def test_an_explicit_order_keeps_its_own_completion(monkeypatch, tmp_path, order, armed):
    mt, split = _client(monkeypatch, tmp_path)

    run = _run(mt, split, [_completed("Nothing was run; nothing to report.", 1)], [_say(order)])

    plan = run.model._foreign_route
    assert (plan is not None and plan["objective"].ordered) == armed, plan
    assert run.model._control_completion_gap() is None
    assert _outcome(run) == "completed" and "has not recorded control" not in run.closings[0]


def test_a_goal_with_no_foothold_in_its_domain_keeps_todays_completion(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path)

    run = _run(mt, split, [_completed("Report.", 1)], [_say(OBJECTIVE.replace(CHILD, "lab.local"))])

    assert run.model._foreign_route["objective"].domain == "lab.local"
    assert run.model._control_completion_gap() is None
    assert _outcome(run) == "completed" and "has not recorded control" not in run.closings[0]
