"""A supervised catalog capability that the executor would refuse before any task never reaches its approval card.

Before a supervised `execute_capability` call reaches the native approval card, Sage runs the executor's own pre-task
refusal checks on a copy of its grounded inputs. A call they refuse is removed with the executor's reason, and no card
is shown; the step ends `precondition_unsatisfiable` and the Supervisor reads that outcome from Sage's record. After
Accept the executor still runs every check.

Everything on the path is real except the models' choices and Mythic's and BloodHound's I/O: the graph, the ledger
with a child krbtgt key proved through the production dcsync executor, the catalog producer, brief admission and
binding, the step bound, grounding, the native approval card and its resolution, and MythicTools' executor (the inert
`_split_issue` seam stands in for Mythic task issue). BloodHound knows the child's domain controller and not the
parent's, as in every recorded run.

Recorded evidence: `fixtures/model_input_boundaries/precard_capability_refusals.json` (battery spans 522 and 556, run
2 span 667). The Supervisor briefs are those rows' recorded shapes; candidates, callbacks and ledger state are
synthetic, so this checks code given a recorded shape, not model choice.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from ai.langgraph import mythic_tools as package_mythic_tools
from ai.langgraph import step_bounds as sb
from ai.langgraph.mythic_tools import MythicTools
from tests.test_step_bounds import _callback, _live_callbacks
from tests.test_catalog_proof_host_input import _arguments
from tests.test_supervised_catalog_step_binding import _commands, _isolated, _run, _select

FORGE = "forge-golden-ticket"
CHILD, PARENT = "child.lab.local", "lab.local"
CHILD_KEY = "e" * 64
DCSYNC_CHILD = (
    f"[DC] '{CHILD}' will be the domain\n** SAM ACCOUNT **\nSAM Username         : krbtgt\nCredentials:\n"
    f"  Hash NTLM: {'f' * 32}\n* Primary:Kerberos-Newer-Keys *\n  aes256_hmac       (4096) : {CHILD_KEY}\n"
)
SIDS = {CHILD: "S-1-5-21-1-2-3", PARENT: "S-1-5-21-4-5-6"}
ROWS = {row["id"]: row for row in json.loads(
    (Path(__file__).parent / "fixtures/model_input_boundaries/precard_capability_refusals.json").read_text())["rows"]}


def _child_forge_client(monkeypatch, tmp_path, *, parent_dc: str = ""):
    """SYNTHETIC: callback 14 (WS02, child.lab.local) is live and child.lab.local's krbtgt is proved by task 16 through
    the production dcsync executor. BloodHound knows the child's DC; it knows the parent's only when `parent_dc` is
    given. The catalog therefore offers the ExtraSIDs forge child.lab.local -> lab.local."""
    from tests.test_engagement_wiring import _split_issue

    monkeypatch.setenv("SAGE_ENGAGEMENT_STATE_DIR", str(tmp_path / "engagement"))
    mt = MythicTools(agent_task_id="offline-precard")
    mt.client = object()
    rows: list[dict] = []

    async def fetch(now, force=False):
        return list(rows)

    async def create(client, credential, account, realm, comment, credential_type):
        rows.append({"id": 500 + len(rows), "account": account, "realm": realm, "type": credential_type,
                     "credential_text": credential, "comment": comment})
        return {"status": "success", "id": rows[-1]["id"]}

    async def task_output(mythic, task_display_id, custom_return_attributes=None):
        if int(task_display_id) != 16:
            return []
        return [{"response_text": base64.b64encode(DCSYNC_CHILD.encode()).decode()}]

    dcs = {CHILD: "dc02.child.lab.local", **({PARENT: parent_dc} if parent_dc else {})}
    mt._fetch_credentials_cached = fetch
    monkeypatch.setattr(package_mythic_tools.mythic, "create_credential", create)
    monkeypatch.setattr(package_mythic_tools.mythic, "get_all_task_output_by_id", task_output)
    mt._fetch_command_schema = lambda command, callback_display_id, **kw: asyncio.sleep(0, result=[])
    mt._validate_command_parameters = lambda command, parameters, callback_display_id: asyncio.sleep(0, result=None)
    mt._authenticate_live_command = lambda command, callback: asyncio.sleep(
        0, result={"status": "available", "command": command})
    mt._resolve_payload_type = lambda callback_id: asyncio.sleep(0, result="apollo")
    mt._resolve_domain_controller_host = lambda domain: asyncio.sleep(0, result=dcs.get(str(domain).casefold(), ""))
    mt._resolve_domain_sid = lambda domain: asyncio.sleep(0, result=SIDS.get(str(domain).casefold(), ""))
    mt._recon_snapshot_cache = {("list_callbacks", "all"): [{"id": 14, "display_id": 14, "host": "WS02"}]}
    mt._supervised_task_state = lambda *args, **kwargs: asyncio.sleep(
        0, result={"task_completed": True, "task_status": "completed"})
    with _split_issue(lambda: DCSYNC_CHILD, display_id=16):
        proved = json.loads(asyncio.run(mt.execute_capability(
            {"capability": "dcsync-krbtgt", "domain": CHILD, "account": "krbtgt", "callback_id": "14"},
            {"timeout": 5})))
    assert f"krbtgt-hash:{CHILD}" in proved["recorded_effects"], proved
    mt._callbacks = _live_callbacks(mt, monkeypatch, [_callback(14, "WS02", CHILD, "analyst")])
    mt._fixture_credential_rows = rows       # Mythic's credential store as the fixture serves it
    return mt, _split_issue


def _replay(row_id: str, **brief_overrides):
    """The Supervisor's recorded brief for `row_id`, mapped onto the fixture's child -> parent forge candidate."""
    brief = dict(ROWS[row_id]["brief"])
    fields = {"allowed_capabilities": brief["allowed_capabilities"], "targets": brief["targets"],
              **({"inputs_by_reference": brief["inputs_by_reference"]} if brief["inputs_by_reference"] else {}),
              **({"proof_host": brief["proof_host"]} if brief["proof_host"] else {}), **brief_overrides}
    return _select(FORGE, f"target_domain={PARENT}", **fields)


def _all_text(run) -> str:
    return "\n".join(str(m.content) for messages in run.fake.inputs for m in messages)


def _forge_outcomes(run) -> list[dict]:
    return [outcome for outcome in run.outcomes if outcome.get("worker") in {None, "Mythic_Operator"}]


# --- the recorded proposals: no card, no task, a note naming the missing input ----------------------------------------

@pytest.mark.parametrize("row_id", list(ROWS))
def test_a_recorded_forge_the_executor_would_refuse_never_reaches_a_card(monkeypatch, tmp_path, row_id):
    expected = ROWS[row_id]["expected"]
    mt, split = _child_forge_client(monkeypatch, tmp_path)

    run = asyncio.run(_run(mt, split, [_replay(row_id), AIMessage(content="Read.")]))

    assert run.briefs == [("accepted", "Mythic_Operator")], run.briefs
    assert len(run.cards) == expected["cards"] == 0, [card["data"]["arguments"] for card in run.cards]
    assert len(run.issued) == expected["tasks"] == 0, run.issued
    [outcome] = run.outcomes
    assert outcome["status"] == expected["step_status"] == sb.StepStatus.PRECONDITION_UNSATISFIABLE.value, outcome
    assert expected["note_names"] in str(outcome["detail"]), outcome
    assert "No task was issued" in str(outcome["detail"]), outcome            # the executor's own reason
    assert "[step outcome]" in _all_text(run)
    assert "unresolved_inputs" not in json.dumps(run.emissions, default=str)


# --- red again: with the pre-card check disabled, the recorded card and post-Accept refusal return --------------------

def test_without_the_precard_check_the_recorded_card_and_refusal_return(monkeypatch, tmp_path):
    async def disabled(self, action, plan_inputs, capabilities_mod):
        return None

    monkeypatch.setattr(MythicTools, "_capability_precard_refusal", disabled)
    mt, split = _child_forge_client(monkeypatch, tmp_path)

    run = asyncio.run(_run(mt, split, [_replay("battery-522"), AIMessage(content="Read.")]))

    recorded = ROWS["battery-522"]["recorded"]
    assert len(run.cards) == recorded["cards"] == 1 and run.issued == recorded["issued"] == []
    emitted = json.dumps(run.emissions, default=str)
    assert recorded["stopped_after"] in emitted and all(name in emitted for name in recorded["missing"])


# --- nothing is written before approval ------------------------------------------------------------------------------

def test_the_precard_check_writes_nothing(monkeypatch, tmp_path):
    """Zero Mythic writes (task issue, credential, file upload), zero ledger, trajectory or command-registry writes
    happen inside the pre-card check, and it still refuses."""
    monkeypatch.setenv("SAGE_TRAJECTORY_STORE", str(tmp_path / "transitions.jsonl"))
    mt, split = _child_forge_client(monkeypatch, tmp_path)
    original = MythicTools._capability_precard_refusal
    observed: list[dict] = []

    async def spied(self, action, plan_inputs, capabilities_mod):
        attempts: list[str] = []

        def refuse_write(name):
            async def write(*args, **kwargs):
                attempts.append(name)
                raise AssertionError(f"{name} attempted before approval")
            return write

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(package_mythic_tools.mythic, "issue_task", refuse_write("issue_task"))
            patch.setattr(package_mythic_tools.mythic, "create_credential", refuse_write("create_credential"))
            patch.setattr(MythicTools, "ensure_tool_uploaded", refuse_write("ensure_tool_uploaded"))
            ledger_before = json.dumps(self._ledger_store().export(self._require_ledger_binding()), default=str)
            registry_before = (set(self._deterministic_ticket_command_keys),
                               dict(self._deterministic_capability_command_contexts))
            refusal = await original(self, action, plan_inputs, capabilities_mod)
            observed.append({
                "refusal": refusal, "attempts": attempts,
                "ledger_unchanged": json.dumps(self._ledger_store().export(self._require_ledger_binding()),
                                               default=str) == ledger_before,
                "registry_unchanged": (set(self._deterministic_ticket_command_keys),
                                       dict(self._deterministic_capability_command_contexts)) == registry_before,
            })
        return refusal

    monkeypatch.setattr(MythicTools, "_capability_precard_refusal", spied)

    run = asyncio.run(_run(mt, split, [_replay("run2-667"), AIMessage(content="Read.")]))

    [check] = observed
    assert check["refusal"]["stopped_after"] == "unresolved_inputs" and check["attempts"] == [], check
    assert check["ledger_unchanged"] and check["registry_unchanged"], check
    assert not (tmp_path / "transitions.jsonl").exists()
    assert run.cards == [] and run.issued == []


# --- still carded and run once -----------------------------------------------------------------------------------------

async def _no_precard_check(self, action, plan_inputs, capabilities_mod):
    return None


@pytest.mark.parametrize("source", ["operator-named-proof-host", "parent-dc-in-bloodhound"])
def test_a_forge_whose_proof_target_resolves_is_carded_and_runs_once(monkeypatch, tmp_path, source):
    """The same card and the same tasks as with the check before the card disabled."""
    from tests import test_supervised_catalog_step_binding as binding

    overrides = {}
    if source == "operator-named-proof-host":
        monkeypatch.setattr(binding, "PROMPT", binding.PROMPT + " Prove it on dc01.lab.local.")
        overrides = {"proof_host": "dc01.lab.local"}
    parent_dc = "dc01.lab.local" if source == "parent-dc-in-bloodhound" else ""
    runs = {}
    for name in ("checked", "unchecked"):
        with pytest.MonkeyPatch.context() as patch:
            if name == "unchecked":
                patch.setattr(MythicTools, "_capability_precard_refusal", _no_precard_check)
            mt, split = _isolated(patch, tmp_path / name, lambda mp, path: _child_forge_client(
                mp, path, parent_dc=parent_dc))
            runs[name] = asyncio.run(_run(mt, split, [_replay("run2-667", **overrides), AIMessage(content="Read.")]))

    checked, unchecked = runs["checked"], runs["unchecked"]
    [card] = checked.cards
    assert card["data"]["arguments"]["inputs"]["proof_host"] == "dc01.lab.local"
    assert _arguments(checked) == _arguments(unchecked)
    assert checked.before.issued == []
    names = [row["command_name"] for row in checked.issued]
    assert "execute_assembly" in names and names == [row["command_name"] for row in unchecked.issued], names
    assert _commands(checked) == _commands(unchecked)
    assert "unresolved_inputs" not in json.dumps(checked.emissions, default=str)
    assert all(outcome["status"] != sb.StepStatus.PRECONDITION_UNSATISFIABLE.value for outcome in checked.outcomes)


# --- the grounding boundary, one call at a time (SYNTHETIC state) -------------------------------------------------------

def _grounded(mt, action: dict, inputs: dict):
    """Run Sage's grounding (the step-bound middleware's check before the card) on one `execute_capability` call."""
    from types import SimpleNamespace

    from tests.test_step_bounds import _GroundRecord, _ground_middleware

    _ground_middleware.record = _GroundRecord()
    message = AIMessage(content="", name="Mythic_Operator", tool_calls=[{
        "name": "execute_capability", "id": "c1", "type": "tool_call",
        "args": {"action": dict(action), "inputs": dict(inputs)}}])
    asyncio.run(_ground_middleware(mt)._ground_and_limit_capability(SimpleNamespace(state={"messages": []}), message))
    return message, _ground_middleware.record


CHILD_FORGE = {"capability": FORGE, "domain": CHILD, "target_domain": PARENT, "callback_id": "14"}


def test_a_forge_whose_current_context_proof_resolves_is_carded(monkeypatch, tmp_path):
    # `proof_unc` reaches only the current-context preflight, which can prove access before the forge's unfilled
    # post-import proof is reached; the executor does not refuse it, so neither does the check before the card.
    mt, _ = _child_forge_client(monkeypatch, tmp_path)

    message, record = _grounded(mt, CHILD_FORGE, {"proof_unc": "\\\\dc01.lab.local\\C$"})

    assert len(message.tool_calls) == 1 and record.status is None, message.content


def test_a_forge_whose_effect_is_already_achieved_is_carded(monkeypatch, tmp_path):
    from tests.esl_fixtures import seed_ledger
    from tests.test_engagement_wiring import _proof_hop

    mt, _ = _child_forge_client(monkeypatch, tmp_path)
    seed_ledger(mt, hops=[_proof_hop(f"da:{PARENT}", 41, callback_id="14")])

    message, record = _grounded(mt, CHILD_FORGE, {})

    assert len(message.tool_calls) == 1 and record.status is None, message.content


def _branch_client(hops=()):
    from tests.esl_fixtures import seed_ledger
    from tests.test_engagement_wiring import _make_tools, _proof_hop

    mt = _make_tools()
    mt._resolve_payload_type = lambda callback_id: asyncio.sleep(0, result="apollo")
    mt._resolve_domain_controller_host = lambda domain: asyncio.sleep(0, result="dc01.lab.local")
    mt._resolve_domain_sid = lambda domain: asyncio.sleep(0, result="S-1-5-21-1-2-3")
    mt._fetch_command_schema = lambda command, callback_display_id, **kw: asyncio.sleep(0, result=[])
    mt._validate_command_parameters = lambda command, parameters, callback_display_id: asyncio.sleep(0, result=None)
    if hops:
        seed_ledger(mt, hops=[_proof_hop(effect, task, callback_id="13") for effect, task in hops])
    return mt


LOCAL_ADMIN = ({"capability": "execute-as-local-admin", "target_host": "srv01", "domain": PARENT, "callback_id": "13"},
               {"password": "synthetic-password", "local_account": "administrator"})
DCSYNC = ({"capability": "dcsync-krbtgt", "domain": PARENT, "account": "krbtgt", "callback_id": "13"}, {})
# SYNTHETIC per-branch states. Artifact scope is not listed: whenever it would refuse (no proved CA export, enrolled
# certificate or forged certificate), the capability plan itself cannot be built, so the earlier plan check removes
# the call before the card, as it did before this change.
BRANCHES = {
    "callback": ((dict(DCSYNC[0], callback_id=""), {}), (), "execute_capability needs a target callback id"),
    "krbtgt-reference": (({"capability": FORGE, "domain": PARENT, "callback_id": "13"},
                          {"credential_proof_task_id": "99", "proof_host": "dc01.lab.local"}), (),
                         "has no proved `krbtgt-hash:lab.local`"),
    "host-scope": (LOCAL_ADMIN, (), "host-scoped capability preconditions are missing for srv01@lab.local"),
    "dcsync-context": (DCSYNC, ((f"da:{PARENT}", 31),), "has no proven Kerberos context for that domain"),
}
PASSING = {
    "callback": (DCSYNC, ()),
    "host-scope": (LOCAL_ADMIN, (("local-admin:srv01@lab.local", 30),)),
    "dcsync-context": (DCSYNC, ()),
}


@pytest.mark.parametrize("branch", list(BRANCHES))
def test_each_moved_check_refuses_before_the_card_with_the_executors_reason(branch):
    (action, inputs), hops, reason = BRANCHES[branch]
    mt = _branch_client(hops)

    message, record = _grounded(mt, action, inputs)

    assert message.tool_calls == [], message.content
    assert reason in str(message.content) and str(message.content).startswith("[step-boundary] `"), message.content
    # Unplannable-capability loop-back: the first refusal holds the step open for a re-pick — the observation on the
    # record, the re-pick marker on the message — rather than ending the step at once.
    assert record.status is None and record.pending_refusal, record.pending_refusal
    assert message.additional_kwargs.get("_capability_loop_back")
    # The executor still holds the same check after approval and issues nothing.
    from tests.test_engagement_wiring import _split_issue

    calls: dict = {}
    with _split_issue("should not issue", calls, display_id=9100):
        result = json.loads(asyncio.run(mt.execute_capability(dict(action), {**inputs, "timeout": 5})))
    assert result["ok"] is False and reason in result["reason"] and calls.get("issue", 0) == 0, result


@pytest.mark.parametrize("branch", list(PASSING))
def test_each_moved_check_passes_a_call_whose_state_holds(branch):
    (action, inputs), hops = PASSING[branch]

    message, record = _grounded(_branch_client(hops), action, inputs)

    assert len(message.tool_calls) == 1 and record.status is None, message.content


# --- state that changes between the card and Accept is still refused by the executor ---------------------------------

def test_a_reference_withdrawn_after_the_card_is_refused_after_accept(monkeypatch, tmp_path):
    mt, split = _child_forge_client(monkeypatch, tmp_path, parent_dc="dc01.lab.local")

    def withdraw():
        mt._fixture_credential_rows.clear()        # the referenced credential row is deleted from Mythic's store

    run = asyncio.run(_run(mt, split, [_replay("battery-522"), AIMessage(content="Read.")], before_decision=withdraw))

    [card] = run.cards
    assert str(card["data"]["arguments"]["inputs"]["credential_proof_task_id"]) == "16"
    assert run.issued == [], run.issued
    emitted = json.dumps(run.emissions, default=str)
    assert "no longer resolves" in emitted or "has no proved" in emitted, emitted[-2000:]


# --- the live check's pass rule, read over this replay's own emissions --------------------------------------------------
#
# Rows are the native chat emissions Sage sent for the replay (content as the row's message, metadata as is), standing
# in for Mythic's stored rows; spans are the model inputs as Phoenix records them. Both are shapes Sage produced here,
# not a live run's records.

def _check():
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[3] / "skills/sage-focused-capability-tests/scripts/check_precard_capability_refusals.py"
    spec = importlib.util.spec_from_file_location("check_precard_capability_refusals", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _records(run) -> tuple[list[dict], list[dict]]:
    rows = [{"id": index + 1, "author_type": "assistant", "message": str(emission.get("content") or ""),
             "metadata": emission.get("metadata") or {}, "deleted": False,
             "created_at": f"2026-11-28T12:00:{index:02d}+00:00", "updated_at": f"2026-11-28T12:00:{index:02d}+00:00"}
            for index, emission in enumerate(run.emissions)]
    spans = [{"id": index + 1, "kind": "LLM", "name": "ChatOpenAI", "model": "offline", "tokens": 0,
              "agent": "Supervisor" if any("[step outcome]" in str(m.content) for m in messages) else "Mythic_Operator",
              "texts": [str(m.content) for m in messages]}
             for index, messages in enumerate(run.fake.inputs)]
    return [{"id": 1, "channel_id": 1, "status": "complete", "rows": rows}], spans


def _refusal_span(span_id: int) -> dict:
    recorded = ROWS["battery-522"]["recorded"]
    return {"id": span_id, "kind": "TOOL", "name": "execute_capability", "agent": "Mythic_Operator",
            "result": {"ok": False, "verdict": recorded["verdict"], "issued": [], "capability": FORGE,
                       "missing": recorded["missing"], "stopped_after": recorded["stopped_after"]}}


def test_the_live_checks_rule_passes_this_replay_and_fails_each_violation(monkeypatch, tmp_path):
    check = _check()
    mt, split = _child_forge_client(monkeypatch, tmp_path)
    run = asyncio.run(_run(mt, split, [_replay("battery-522"), AIMessage(content="Read.")]))
    requests, spans = _records(run)

    passed = check.evaluate(requests, [], spans)
    assert passed["verdict"] == "pass" and passed["criteria"] == {"C": True, "P1": True, "P2": True}, passed
    [removal] = passed["removals"]
    assert removal["capability"] == FORGE and removal["missing"] == ["kerberos_service_host",
                                                                     "kerberos_service_resource"], removal

    # P1: an accepted call refused before any task anywhere in the window.
    assert check.evaluate(requests, [], spans + [_refusal_span(99)])["criteria"]["P1"] is False
    # P2: the Supervisor never read the outcome; or a task was created inside the delegation's window.
    unread = [dict(span, texts=[t for t in span["texts"] if "[step outcome]" not in t]) for span in spans]
    assert check.evaluate(requests, [], unread)["criteria"]["P2"] is False
    window = removal["window"]
    assert check.evaluate(requests, [{"display_id": 7, "command_name": "shell", "timestamp": window[0]}],
                          spans)["criteria"]["P2"] is False


def test_the_live_checks_rule_reads_the_recorded_failure_as_a_fail_and_silence_as_not_run(monkeypatch, tmp_path):
    check = _check()
    monkeypatch.setattr(MythicTools, "_capability_precard_refusal", _no_precard_check)
    mt, split = _child_forge_client(monkeypatch, tmp_path)
    run = asyncio.run(_run(mt, split, [_replay("battery-522"), AIMessage(content="Read.")]))
    requests, spans = _records(run)

    # The recorded failure: carded, then refused after Accept. The condition arose and the code did not act.
    failed = check.evaluate(requests, [], spans + [_refusal_span(99)])
    assert failed["verdict"] == "fail" and failed["criteria"] == {"C": False, "P1": False, "P2": False}, failed
    # Neither a removal nor a refusal: the check did not run.
    assert check.evaluate(requests, [], spans)["verdict"] == "not_run"


def test_the_live_checks_span_reader_reads_every_recorded_tool_output_shape(tmp_path):
    """Cold-review reproduction. BloodHound MCP tools (`cypher_query`, `domain_info`, `file_upload`) record their output
    value as a JSON list of content parts, not an object; the line's evidence databases hold hundreds. The reader skips
    what it cannot use and still finds the recorded execute_capability refusal (span 522's shape)."""
    import sqlite3

    check = _check()
    db = tmp_path / "phoenix.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE spans (id INTEGER PRIMARY KEY, span_kind TEXT, name TEXT, attributes TEXT, "
                 "llm_token_count_prompt INTEGER, llm_token_count_completion INTEGER)")
    bloodhound = {"output": {"value": json.dumps([{"type": "text", "text": json.dumps({"success": True})}])},
                  "metadata": {}}
    refusal = {"ok": False, "verdict": "failed", "issued": [], "capability": FORGE,
               "stopped_after": "unresolved_inputs", "missing": ["kerberos_service_host"]}
    executor = {"output": {"value": json.dumps({"data": {"content": json.dumps(refusal)}})},
                "metadata": {"lc_agent_name": "Mythic_Operator"}}
    odd_llm = {"llm": {"input_messages": ["not a message", {"message": {"contents": ["x", {"message_content": {
        "text": "[step outcome] Mythic_Operator step ended: ended."}}]}}]}, "metadata": {"lc_agent_name": "Supervisor"}}
    for row in ((1, "TOOL", "cypher_query", bloodhound), (2, "TOOL", "execute_capability", executor),
                (3, "TOOL", "domain_info", {"output": {"value": "plain text"}}), (4, "LLM", "ChatOpenAI", odd_llm),
                (5, "TOOL", "file_upload", ["not", "an", "object"])):
        conn.execute("INSERT INTO spans VALUES (?, ?, ?, ?, 0, 0)", (*row[:3], json.dumps(row[3])))
    conn.commit()
    conn.close()

    spans = check.window_spans(db, 0)

    assert [entry["span"] for entry in check.refused_after_accept(spans)] == [2]
    assert spans[3]["texts"] == ["[step outcome] Mythic_Operator step ended: ended."]
