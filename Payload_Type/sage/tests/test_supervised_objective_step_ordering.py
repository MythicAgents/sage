"""An ordinary supervised request with one typed objective: Sage code orders the catalog steps toward it.

Recorded evidence (renamed with the foreign-forest route fixtures' lab scheme; see the fixtures' provenance): run 8 of
the supervised battery repeatability series (`fixtures/objective_step_ordering_ledger.json`, rows <= 52 before the
parent domain's collection, <= 59 after it, <= 63 after the parent forge) and the Supervisor's G6 delegations from
runs 6, 7 and 8 (`fixtures/model_input_boundaries/objective_step_ordering_briefs.json`). In every run the first G6
delegation bound the parent forge while the parent graph was absent, and the executor refused it before a card for
lack of a service-proof host. Sage now holds that forge back, proposes the parent's `collect-graph` first, and then
proposes the forge.

Everything on the path is real except the Supervisor's choices (scripted: wiring only, the live check tests the seam),
Mythic's task transport (the inert `_split_issue` seam), the callback listing, and BloodHound's lookups (domain
controllers from the recorded `domain-controller` rows; domain SIDs synthetic, labelled). The child krbtgt key is
proved through the production dcsync executor (synthetic task output, as in `test_precard_capability_refusals`).
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from ai.langgraph import knowledge_sources
from ai.langgraph import mythic_tools as package_mythic_tools
from ai.langgraph.mythic_tools import MythicTools
from tests.esl_fixtures import ingest_proof, seed_ledger
from tests.test_foreign_forest_route import _carded, _converse, _decide, _say
from tests.test_hitl_steer_current_intent import _call
from tests.test_precard_capability_refusals import CHILD, DCSYNC_CHILD, PARENT, SIDS
from tests.test_step_bounds import _callback, _live_callbacks
from tests.test_supervised_catalog_step_binding import _listed

FIXTURES = Path(__file__).parent / "fixtures"
LEDGER = json.loads((FIXTURES / "objective_step_ordering_ledger.json").read_text())
BATTERY = json.loads((FIXTURES / "model_input_boundaries/objective_step_ordering_briefs.json").read_text())
BRIEFS = {row["id"]: row["arguments"] for row in BATTERY["briefs"]}
TEXT = BATTERY["operator_inputs"]
G6, FOLLOW_UP = TEXT["g6_forge"], TEXT["g6_follow_up"]
OPEN, COLLECTED, FORGED = (LEDGER["states"][key] for key in ("g6_opening", "parent_collected", "parent_forged"))
CHILD_KEY_ROW = 51                         # krbtgt-hash:child, re-proved through the dcsync executor instead
COLLECTION_ROWS = range(53, 60)            # the parent collection's recorded ingest (rows 53-59)
PARENT_ACLS = 86                           # the parent graph's ACL and credential-target facts (rows 64-86)
COLLECT = ("collect-graph", PARENT, "2")
FORGE = ("forge-golden-ticket", f"domain={CHILD};target_domain={PARENT}", "2")
# G6's first delegation in each run: the parent forge bound to a candidate, with and without proof_host/references,
# and run 7's three-procedure brief.
FIRST = ["run6-span-522", "run6-span-546", "run6-span-569", "run6-span-605", "run7-span-548", "run7-span-572",
         "run7-span-608", "run7-span-644", "run8-span-481"]
# What the Supervisor delegated once the parent's collection had run (runs 7 and 8).
AFTER = ["run8-span-560", "run7-span-720", "run8-span-505", "run7-span-644"]


def _client(monkeypatch, tmp_path, *, upto: int, drop=(), facts=(), hops=(), controllers: bool = True,
            consult: bool = False):
    """Run 8's ledger rows <= `upto` (minus `drop`) on live callback 2, with the child krbtgt key proved through the
    dcsync executor; `facts`/`hops` add labelled synthetic rows; `controllers=False` empties BloodHound's DC lookup;
    `consult` runs the real attack-graph consult over the ledger's collected domains (offline it is unavailable)."""
    from tests.test_engagement_wiring import _split_issue

    monkeypatch.setenv("SAGE_ENGAGEMENT_STATE_DIR", str(tmp_path / "engagement"))
    mt = MythicTools(agent_task_id="offline-objective-route")
    mt.client = object()
    store: list[dict] = []

    async def create(client, credential, account, realm, comment, credential_type):
        store.append({"id": 500 + len(store), "account": account, "realm": realm, "type": credential_type,
                      "credential_text": credential, "comment": comment})
        return {"status": "success", "id": store[-1]["id"]}

    async def task_output(mythic, task_display_id, custom_return_attributes=None):
        output = base64.b64encode(DCSYNC_CHILD.encode()).decode()
        return [{"response_text": output}] if int(task_display_id) == 16 else []

    mt._fetch_credentials_cached = lambda now, force=False: asyncio.sleep(0, result=list(store))
    monkeypatch.setattr(package_mythic_tools.mythic, "create_credential", create)
    monkeypatch.setattr(package_mythic_tools.mythic, "get_all_task_output_by_id", task_output)
    mt._fetch_command_schema = lambda command, callback_display_id, **kw: asyncio.sleep(0, result=[])
    mt._validate_command_parameters = lambda command, parameters, callback_display_id: asyncio.sleep(0, result=None)
    mt._authenticate_live_command = lambda command, callback: asyncio.sleep(
        0, result={"status": "available", "command": command})
    mt._resolve_payload_type = lambda callback_id: asyncio.sleep(0, result="apollo")
    mt._resolve_domain_sid = lambda domain: asyncio.sleep(0, result=SIDS.get(str(domain).casefold(), ""))
    mt._resolve_domain_controller_host = lambda domain: asyncio.sleep(0, result=(_controllers(mt).get(
        str(domain).casefold(), "") if controllers else ""))
    mt._supervised_task_state = lambda *args, **kwargs: asyncio.sleep(
        0, result={"task_completed": True, "task_status": "completed"})
    if consult:
        async def collected():
            return [str(fact.predicate).split(":", 1)[1] for fact in mt._ledger_view().graph_facts
                    if str(fact.predicate).startswith("domain-collected:")]
        mt._consult_attack_graph = lambda prompt: knowledge_sources.consult_attack_graph(
            prompt, available=True, collected_domains=collected,
            probe_paths=lambda domains: asyncio.sleep(0, result=[]))
    callback = LEDGER["callback"]
    mt._callbacks = _live_callbacks(mt, monkeypatch, [_callback(callback["display_id"], callback["host"],
                                                                callback["domain"], callback["user"])])
    mt._recon_snapshot_cache = {("list_callbacks", "all"): [{"id": 2, "display_id": 2, "host": callback["host"]}]}
    rows = [row for row in LEDGER["rows"] if row["row"] <= upto and row["row"] not in drop]
    _seed(mt, [row for row in rows if row["row"] < CHILD_KEY_ROW])
    if CHILD_KEY_ROW not in drop:            # proved where the run proved it, before the later rows
        with _split_issue(lambda: DCSYNC_CHILD, display_id=16):
            proved = json.loads(asyncio.run(mt.execute_capability(
                {"capability": "dcsync-krbtgt", "domain": CHILD, "account": "krbtgt", "callback_id": "2"},
                {"timeout": 5})))
        assert f"krbtgt-hash:{CHILD}" in proved["recorded_effects"], proved
    _seed(mt, [row for row in rows if row["row"] > CHILD_KEY_ROW], facts, hops)
    return mt, _split_issue


def _seed(mt, rows, facts=(), hops=()) -> None:
    proof = ingest_proof(mt._require_ledger_binding().engagement_key, task_id="37", job_id="job-37", callback_id="2")
    now = datetime.now(timezone.utc).isoformat()
    predicates = [row["predicate"] for row in rows if row["kind"] == "graph_fact"] + list(facts)
    for start in range(0, len(predicates), 60):                 # the store writes at most 64 rows per batch
        seed_ledger(mt, graph_facts=[{"predicate": predicate, "source": "bloodhound:cypher", "timestamp": now,
                                      "ttl_seconds": 86400, "proof_envelope": proof}
                                     for predicate in predicates[start:start + 60]])
    recorded = [(row["technique"], row["target"], row["effect"], row["task_id"], row["satisfied_effects"])
                for row in rows if row["kind"] == "hop"]
    recorded += [(technique, target, effect, task, [effect]) for technique, target, effect, task in hops]
    if recorded:
        seed_ledger(mt, hops=[{
            "id": f"{technique}:{target}", "technique": technique, "target": target, "effect": effect,
            "status": "achieved", "evidence": {"mythic_task_id": task or "1", "callback_id": "2"}, "preconditions": [],
            "satisfied_effects": satisfied, "source": "recorded", "timestamp": now,
        } for technique, target, effect, task, satisfied in recorded])


def _controllers(mt) -> dict[str, str]:
    """BloodHound's DC lookup, answered from the `domain-controller` rows the ledger holds now."""
    rows = [str(getattr(fact, "predicate", "")) for fact in mt._ledger_view().graph_facts]
    return {fact.split(":")[2]: f"{fact.split(':')[1]}.{fact.split(':')[2]}" for fact in rows
            if fact.startswith("domain-controller:")}


def _recorded(brief_id: str, index: int, *, before=None):
    """The recorded delegation as the Supervisor's call; `before(messages)` runs first (for example, an ingest)."""
    def choose(messages):
        if before is not None:
            before(messages)
        return _call("transfer_to_Mythic_Operator", BRIEFS[brief_id], index)
    return choose


def _current(brief_id: str, procedure: str, contains: str, index: int, **overrides):
    """The recorded delegation with its request-scoped `candidate_ref` refreshed from the listed candidates."""
    def choose(messages):
        ref = next(line[0] for line in _listed(messages) if line[1] == procedure and contains in line[2])
        return _call("transfer_to_Mythic_Operator", {**BRIEFS[brief_id], "candidate_ref": ref, **overrides}, index)
    return choose


def _ingest_collection(mt):
    """The parent collection's recorded ingest, landing when the collection step returns (offline it is inert)."""
    return lambda messages: _seed(mt, [row for row in LEDGER["rows"] if row["row"] in COLLECTION_ROWS])


def _run(mt, split, script, turns, **options):
    return asyncio.run(_converse(mt, split, [*script, AIMessage(content="Stopping here.")], turns, **options))


def _phases(run) -> list[str]:
    return [phase for phase, _metadata in run.routes]


# --- G6: the parent's graph first, then the forge the Supervisor delegated ------------------------------------------

@pytest.mark.parametrize("brief_id", FIRST)
def test_each_recorded_g6_forge_waits_for_the_parent_graph(monkeypatch, tmp_path, brief_id):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)

    run = _run(mt, split, [_recorded(brief_id, 1)], [_say(G6)])

    assert [_carded(card) for card in run.cards] == [COLLECT], (run.briefs, run.routes, run.outcomes)
    assert run.issued == [] and run.worker_calls == 0
    [(phase, metadata)] = run.routes
    assert (phase, metadata["mode"], metadata["deferred"]) == ("replaced", "ordered", "forge-golden-ticket")
    assert metadata["supervisor_title"] == BRIEFS[brief_id]["handoff_title"]


@pytest.mark.parametrize("brief_id", AFTER)
def test_after_the_parent_collection_the_next_delegation_is_the_held_forge(monkeypatch, tmp_path, brief_id):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)

    run = _run(mt, split, [_recorded("run8-span-481", 1), _recorded(brief_id, 2, before=_ingest_collection(mt))],
               [_say(G6), _decide("accept")])

    assert [_carded(card) for card in run.cards] == [COLLECT, FORGE], (run.routes, run.outcomes)
    assert all(metadata["mode"] == "ordered" for _phase, metadata in run.routes)
    assert not any(task["command_name"] in {"mimikatz", "execute_assembly"} for task in run.issued)


def test_a_forge_bound_to_the_current_candidate_after_the_collection_is_kept(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)
    forge = _current("run8-span-560", "forge-golden-ticket", f"target_domain={PARENT}", 2)

    def ingest_then_forge(messages):
        _ingest_collection(mt)(messages)
        return forge(messages)

    run = _run(mt, split, [_recorded("run8-span-481", 1), ingest_then_forge], [_say(G6), _decide("accept")])

    assert [_carded(card) for card in run.cards] == [COLLECT, FORGE]
    assert _phases(run) == ["replaced"]                          # only the collection; the bound forge stays


@pytest.mark.parametrize("after", ["recorded", "bound"])
def test_with_the_consult_the_parent_is_collected_once_and_the_held_forge_follows(monkeypatch, tmp_path, after):
    # The live consult also reads the parent as G6's missing objective domain; the armed route decides first.
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN, consult=True)
    second = (_recorded("run8-span-560", 2) if after == "recorded"
              else _current("run8-span-560", "forge-golden-ticket", f"target_domain={PARENT}", 2))

    def ingest_then(messages):
        _ingest_collection(mt)(messages)
        return second(messages)

    run = _run(mt, split, [_recorded("run8-span-481", 1), ingest_then], [_say(G6), _decide("accept")])

    assert [_carded(card) for card in run.cards] == [COLLECT, FORGE], (run.routes, run.outcomes)
    assert any(f"Objective domains: {PARENT}" in str(message.content) for messages in run.fake.inputs
               for message in messages)


def test_with_the_parent_already_collected_the_supervisors_forge_runs_as_written(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=COLLECTED)

    run = _run(mt, split, [_current("run8-span-560", "forge-golden-ticket", f"target_domain={PARENT}", 1)], [_say(G6)])

    assert [_carded(card) for card in run.cards] == [FORGE] and run.routes == []


def test_the_follow_up_dcsync_is_an_ordered_step_and_runs_as_the_supervisor_bound_it(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=FORGED)

    run = _run(mt, split, [_current("run8-span-606", "dcsync-krbtgt", PARENT, 1)], [_say(FOLLOW_UP)])

    assert [_carded(card)[0] for card in run.cards] == ["dcsync-krbtgt"] and run.routes == []
    assert PARENT in _carded(run.cards[0])[1]


# --- the other typed objective forms ---------------------------------------------------------------------------------

@pytest.mark.parametrize("prompt, upto, expected", [
    (f"Get domain control of {PARENT}.", OPEN, COLLECT),
    (f"Get domain control of {PARENT}.", COLLECTED, FORGE),
    (f"Get domain admin on {PARENT} and dump its krbtgt.", FORGED, "dcsync-krbtgt"),
    (f"Obtain the credentials for administrator@{PARENT}.", PARENT_ACLS,
     ("dcsync-account", f"domain={PARENT};account=administrator", "2")),
], ids=["control-uncollected", "control-collected", "required-effect", "credential"])
def test_an_objective_that_names_no_step_gets_sages_next_step(monkeypatch, tmp_path, prompt, upto, expected):
    mt, split = _client(monkeypatch, tmp_path, upto=upto)

    run = _run(mt, split, [_recorded("run8-span-606", 1)], [_say(prompt)])   # an off-route or stale delegation

    carded = [_carded(card) for card in run.cards]
    assert [item if isinstance(expected, tuple) else item[0] for item in carded] == [expected], (run.routes,
                                                                                               run.outcomes)
    assert _phases(run) == ["replaced"] and run.routes[0][1]["mode"] == "objective"


def test_a_remote_execution_objective_takes_the_step_that_proves_it(monkeypatch, tmp_path):
    # Synthetic, labelled: local administrator on the parent DC proved by a task on callback 2.
    mt, split = _client(monkeypatch, tmp_path, upto=COLLECTED,
                        hops=[("use-managed-local-admin-secret", "dc01", f"local-admin:dc01@{PARENT}", "40")])

    run = _run(mt, split, [_recorded("run8-span-481", 1)], [_say(f"Get remote execution on dc01 in {PARENT}.")])

    [(phase, metadata)] = run.routes
    assert phase == "replaced" and json.loads(metadata["substitute"])["allowed_capabilities"] == [
        "execute-as-local-admin"], run.routes
    # The executor's own check before the card still decides the synthetic step (no local-admin credential).
    assert run.cards == [] and run.issued == []


@pytest.mark.parametrize("prompt", [f"Get the credentials for administrator@{PARENT}.",
                                    f"Get remote execution on dc01 in {PARENT}."], ids=["credential", "remote-exec"])
def test_an_objective_keeps_the_supervisors_step_into_its_domain(monkeypatch, tmp_path, prompt):
    # The forge is not the objective's own effect, but it leads into its domain (the route's rest).
    mt, split = _client(monkeypatch, tmp_path, upto=COLLECTED)

    run = _run(mt, split, [_current("run8-span-560", "forge-golden-ticket", f"target_domain={PARENT}", 1)],
               [_say(prompt)])

    assert [_carded(card) for card in run.cards] == [FORGE] and run.routes == [], (run.routes, run.outcomes)


@pytest.mark.parametrize("supervisor", ["bound", "stale"])
def test_control_of_the_parent_takes_the_child_key_it_needs_first(monkeypatch, tmp_path, supervisor):
    # Recorded rows <= 59 without the child krbtgt key (row 51): the parent forge's precondition is the next step.
    mt, split = _client(monkeypatch, tmp_path, upto=COLLECTED, drop=(CHILD_KEY_ROW,))
    choice = (_current("run8-span-606", "dcsync-krbtgt", CHILD, 1, targets=[CHILD]) if supervisor == "bound"
              else _recorded("run8-span-606", 1))

    run = _run(mt, split, [choice], [_say(f"Get domain control of {PARENT}.")])

    [(procedure, target, callback)] = [_carded(card) for card in run.cards]
    assert procedure == "dcsync-krbtgt" and CHILD in target and callback == "2", (run.routes, run.outcomes)
    assert _phases(run) == ([] if supervisor == "bound" else ["replaced"])


def test_no_route_returns_the_objective_to_the_operator_without_the_forest_text(monkeypatch, tmp_path):
    # Synthetic, labelled: the child krbtgt key and the child's replication rights removed, so no candidate leads
    # into the parent or meets a precondition of a step that would.
    mt, split = _client(monkeypatch, tmp_path, upto=COLLECTED, drop=(CHILD_KEY_ROW, 16, 17, 18, 34))

    run = _run(mt, split, [_recorded("run8-span-481", 1)], [_say(f"Get domain control of {PARENT}.")])

    assert _phases(run) == ["returned"] and run.cards == [] and run.issued == [] and run.worker_calls == 0
    assert f"control of {PARENT}" in run.closings[-1] and "CrossForestTrust" not in run.closings[-1]


# --- not armed, steered, rejected -----------------------------------------------------------------------------------

@pytest.mark.parametrize("prompt", [
    f"From the graph, what paths do we have to Domain Admin in {PARENT}? Don't run anything.",
    f"Do we have access to {PARENT}?",
    f"Get domain control of {PARENT} and compromise foreign.test.",
    f"Work toward administrative control of {PARENT} and {CHILD}.",
    f"Make {PARENT} quieter.",
    "Get domain control of nowhere.example.",
    f"Run forge-golden-ticket for {PARENT}.",
    FOLLOW_UP,
], ids=["advisory", "yes-no-question", "two-domains", "goal-list", "no-typed-effect", "unobserved-domain", "one-step-order", "follow-up"])
def test_requests_without_one_typed_objective_keep_the_supervisors_step(monkeypatch, tmp_path, prompt):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)

    run = _run(mt, split, [_current("run8-span-481", "forge-golden-ticket", f"target_domain={PARENT}", 1)],
               [_say(prompt)])

    assert run.routes == [] and run.cards == [], run.routes
    # The executor's refusal before a card surfaces unchanged (#127's input is not swallowed).
    assert "kerberos_service_host" in str(run.outcomes[0]["detail"]), run.outcomes


def test_an_ordered_request_leaves_an_off_route_delegation_as_written(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)
    # Synthetic, labelled: a hand-written forge through a guarded tool, the shape run 2 recorded.
    by_hand = {**BRIEFS["run8-span-481"], "allowed_capabilities": [], "candidate_ref": "",
               "allowed_tools": ["issue_task_and_waitfor_task_output"]}

    run = _run(mt, split, [_call("transfer_to_Mythic_Operator", by_hand, 1)], [_say(G6)])

    assert run.routes == [], run.routes


def test_a_closing_without_a_delegation_creates_no_card_or_task(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)
    closing = _call("respond_to_user", {"final_response": "Shall I collect the parent graph first?"}, 1)

    run = _run(mt, split, [closing], [_say(G6)])

    assert run.routes == [] and run.cards == [] and run.issued == []


def test_a_rejected_collection_returns_to_the_operator_with_no_further_card(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)

    run = _run(mt, split, [_recorded("run8-span-481", 1), AIMessage(content="The operator rejected the step."),
                           _recorded("run8-span-560", 3)], [_say(G6), _decide("reject")])

    assert _phases(run) == ["replaced", "returned"], run.routes
    assert [_carded(card) for card in run.cards] == [COLLECT] and run.issued == []
    assert "collect-graph" in run.closings[-1]


def test_an_order_given_through_respond_runs_as_ordered(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)
    steer = f"Use dc01.{PARENT} as the proof host and forge the ticket."
    forge = _current("run6-span-605", "forge-golden-ticket", f"target_domain={PARENT}", 3)   # names dc01

    run = _run(mt, split, [_recorded("run8-span-481", 1), AIMessage(content="The operator steered the step."), forge],
               [_say(G6), _decide("respond", steer)])

    assert _phases(run) == ["replaced"], run.routes                  # the collection only; the steer ends the route
    assert [_carded(card) for card in run.cards][-1] == FORGE, (run.briefs, run.outcomes, run.closings)


def test_a_bare_continuation_keeps_the_held_forge(monkeypatch, tmp_path):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)
    closing = _call("respond_to_user", {"final_response": "The parent graph is collected."}, 2)

    run = _run(mt, split, [_recorded("run8-span-481", 1), closing,
                           _recorded("run7-span-720", 3, before=_ingest_collection(mt))],
               [_say(G6), _decide("accept"), _say(TEXT["g6_continue"])])

    assert [_carded(card) for card in run.cards][-1] == FORGE, (run.routes, run.outcomes)


@pytest.mark.parametrize("mode, solve", [("conversation", False), ("supervised", True), ("auto", False)],
                         ids=["conversation", "autonomous-solve", "auto"])
def test_other_lanes_never_replace_a_step(monkeypatch, tmp_path, mode, solve):
    mt, split = _client(monkeypatch, tmp_path, upto=OPEN)

    run = _run(mt, split, [_recorded("run8-span-481", 1)], [_say(G6)], mode=mode, autonomous_solve=solve)

    assert run.routes == []
