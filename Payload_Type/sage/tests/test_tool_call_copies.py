"""Every copy of a tool call stays in step when Sage removes, defers or rewrites calls.

One call can live in four copies: the normalized ``tool_calls`` list, the raw ``additional_kwargs`` copy, a
``tool_use``/``tool_call`` content block, and an OpenAI Responses ``function_call`` item (identity ``call_id``,
usually after a ``reasoning`` item). Sage edits calls at the step bound, the one-at-a-time rule, turn authority,
task preparation and the final call; each case drives one of those editors and reads what replays.

Evidence, labelled:
* Recorded: ``provider_wire_round_trips`` r01 (a Responses reasoning item followed by one function_call) and r17
  (a Chat Completions supervised whoami call). No recorded Responses reply carries parallel calls.
* Constructed: multi-call Responses replies in the adapter's own shape (``openai_responses_harness.call_item``),
  r01's reasoning item kept, parsed by the installed adapter. The batch shape is the model's choice, so it is built
  without a model.
* Synthetic: stored native-only history (r01 with its normalized list cleared), the request-contract denial in the
  turn-authority cases, tool results, and every control (the same message with its ``function_call`` items removed,
  reasoning kept).
* Real: the step-bound, turn-authority and approval middleware, the graph, the history sanitizer and the installed
  adapter's request serializer with ``store=False``.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ai.langgraph import model as model_module
from ai.langgraph import step_bounds as sb
from ai.langgraph.model import _sanitize_model_messages, _tool_call_envelope_error
from tests import test_task_preparation_repair as repair
from tests.openai_responses_harness import call_item, text_item
from tests.test_openai_responses_consumers import (
    ISSUE, PROPOSED, R01, R01_CALL, R01_REASONING, R17, TRANSFER, _assert_ran, _issue_messages, _native_calls,
    _proposal, _replayed, _response, _strict, _supervised_proposal, _wire_items,
)
from tests.test_precard_capability_refusals import CHILD_FORGE, _child_forge_client
from tests.test_step_bounds import (  # noqa: F401
    READ_BRIEF, _GroundRecord, _ground_middleware, _handoff, _outcomes, _probe_step, _run_probe, _wrap, probe,
)

PROBE = "baseline_probe_step"
SIBLING = call_item(ISSUE, {"command": "getprivs", "parameters": "", "callback_display_id": 2}, "call_sibling")


def _drop_native_calls(message: AIMessage) -> None:
    """The normalized-only control: the same message without its function_call items, reasoning kept."""
    message.content[:] = [b for b in message.content if not (isinstance(b, dict) and b.get("type") == "function_call")]


def _control(message: AIMessage) -> AIMessage:
    copied = copy.deepcopy(message)
    _drop_native_calls(copied)
    return copied


def _as_tool_use(message: AIMessage) -> None:
    """Synthetic Anthropic-style arm: the same calls as ``tool_use`` blocks, reasoning and text kept as text only."""
    message.content[:] = [
        *[b for b in message.content if isinstance(b, dict) and b.get("type") == "text"],
        *[{"type": "tool_use", "id": c["id"], "name": c["name"], "input": dict(c["args"])} for c in message.tool_calls],
    ]


def _arm(message: AIMessage, arm: str) -> AIMessage:
    """``responses`` (as parsed), ``control`` (normalized only, reasoning kept) or ``tool_use`` (Anthropic-style)."""
    if arm == "control":
        return _control(message)
    if arm == "tool_use":
        copied = copy.deepcopy(message)
        _as_tool_use(copied)
        return copied
    return message


def _paired_history(messages: list) -> None:
    """Provider-neutral pairing after the sanitizer: every kept call id has exactly one result, in every copy."""
    cleaned, _ = _sanitize_model_messages(list(messages))
    pending: Counter = Counter()
    for message in cleaned:
        if isinstance(message, AIMessage):
            assert not pending, pending
            assert _tool_call_envelope_error(message, require_normalized=False) == ""
            pending = Counter(model_module._tool_call_ids_from_ai_message(message))
        elif isinstance(message, ToolMessage):
            pending[message.tool_call_id] -= 1
            assert pending[message.tool_call_id] >= 0
            pending = +pending
    assert not pending, pending


def _assert_paired(items: list[dict]) -> None:
    """Invariant: each function_call has exactly one function_call_output under its call_id, and vice versa."""
    calls = Counter(i["call_id"] for i in items if i.get("type") == "function_call")
    outputs = Counter(i["call_id"] for i in items if i.get("type") == "function_call_output")
    assert all(count == 1 for count in calls.values()), calls
    assert calls == outputs, (calls, outputs)


def _replay(messages: list) -> list[dict]:
    """What the next Responses request carries for this history: the sanitizer, then the installed serializer."""
    cleaned, _ = _sanitize_model_messages(list(messages))
    items = _wire_items(cleaned)
    _assert_paired(items)
    return items


def _call_ids(items: list[dict]) -> list[str]:
    return [i["call_id"] for i in items if i.get("type") == "function_call"]


def _texts(items: list[dict]) -> list[str]:
    return [str(part.get("text") or "") for i in items if i.get("type") == "message"
            for part in (i.get("content") if isinstance(i.get("content"), list) else [])]


def _native_ids(message: AIMessage) -> list[str]:
    return [b["call_id"] for b in _native_calls(message)]


# --------------------------------------------------------------------------------------------------
# A. Read limit: an oversized parallel batch runs only its free call slots, in every copy
# --------------------------------------------------------------------------------------------------

def _batch(steps: list[int]) -> AIMessage:
    """Recorded r01 reasoning plus constructed function_call items for each probe step, parsed by the adapter."""
    return _response([R01_REASONING, *[call_item(PROBE, {"step": step}, f"probe_{step}") for step in steps]])


def _read_limit_run(probe, batch: AIMessage) -> dict:
    script = [_handoff(READ_BRIEF, "h1"), _probe_step(0), batch, _wrap(), AIMessage(content="final")]
    return _run_probe(script, probe, sb.StepBounds(tool_calls=3))


def _batch_message(channel: list) -> AIMessage:
    return next(m for m in channel if isinstance(m, AIMessage) and isinstance(m.content, list)
                and any(isinstance(b, dict) and b.get("type") == "reasoning" for b in m.content))


def _before_batch(items: list[dict]) -> list[dict]:
    return items[:next(index for index, item in enumerate(items) if item.get("type") == "reasoning")]


@pytest.mark.parametrize("arm", ["control", "tool_use"])
def test_a_control_and_anthropic_arms_run_the_free_slots_and_pair_them(probe, arm):
    run = _read_limit_run(probe, _arm(_batch([1, 2, 3, 4]), arm))
    assert sorted(probe["calls"]) == [0, 1, 2] and len(probe["calls"]) == 3
    [outcome] = _outcomes(run["supervisor_messages"])
    assert (outcome["tool_calls"], outcome["calls_blocked"], outcome["wrap_up"]) == (3, 2, "answered")
    channel = run["mythic_operator_messages"]
    _paired_history(channel)
    if arm == "control":
        assert _call_ids(_replay(channel)) == ["probe_0", "probe_1", "probe_2"]


def test_a_responses_batch_runs_only_the_free_slots_and_replays_only_those_calls(probe):
    batch = _batch([1, 2, 3, 4])
    assert _tool_call_envelope_error(batch) == "" and _native_ids(batch) == [f"probe_{i}" for i in (1, 2, 3, 4)]
    run = _read_limit_run(probe, batch)

    assert sorted(probe["calls"]) == [0, 1, 2] and len(probe["calls"]) == 3
    [outcome] = _outcomes(run["supervisor_messages"])
    assert (outcome["tool_calls"], outcome["calls_blocked"], outcome["wrap_up"]) == (3, 2, "answered")

    channel = run["mythic_operator_messages"]
    stored = _batch_message(channel)
    assert [c["id"] for c in stored.tool_calls] == _native_ids(stored) == ["probe_1", "probe_2"]
    assert stored.content[0]["type"] == "reasoning"
    assert stored.content[0]["encrypted_content"] == R01_REASONING["encrypted_content"]
    assert _tool_call_envelope_error(stored) == ""

    items = _replay(channel)
    ids = _call_ids(items)
    assert ids.count("probe_1") == 1 and ids.count("probe_2") == 1
    assert not {"probe_3", "probe_4"} & set(ids)
    assert not [i for i in items if i.get("call_id") in {"probe_3", "probe_4"}]
    reasoning = next(index for index, item in enumerate(items) if item.get("type") == "reasoning")
    first = next(index for index, item in enumerate(items) if item.get("call_id") == "probe_1")
    assert items[reasoning]["encrypted_content"] == R01_REASONING["encrypted_content"] and reasoning < first

    probe["calls"] = []
    control = _read_limit_run(probe, _control(_batch([1, 2, 3, 4])))
    assert _before_batch(items) == _before_batch(_replay(control["mythic_operator_messages"]))


def test_a_divergent_copy_among_the_withheld_calls_still_blocks_the_whole_batch(probe):
    """Must survive: a divergent incoming envelope is refused before any execution, even when the step bound would
    have withheld exactly the divergent call (synthetic near-match, applied after the adapter's own parse)."""
    batch = _batch([1, 2, 3, 4])
    native = next(b for b in batch.content if isinstance(b, dict) and b.get("call_id") == "probe_4")
    native["arguments"] = json.dumps({"step": 5})
    assert _tool_call_envelope_error(batch)
    run = _run_probe([_handoff(READ_BRIEF, "h1"), _probe_step(0), batch, *[AIMessage(content="final")] * 4],
                     probe, sb.StepBounds(tool_calls=3))
    assert probe["calls"] == [0]
    [stored] = [m for m in run["mythic_operator_messages"] if isinstance(m, AIMessage)
                and "invalid provider tool-call batch" in model_module._message_content_as_text(m.content)]
    assert stored.tool_calls == [] and _native_ids(stored) == []
    _replay(run["mythic_operator_messages"])


# --------------------------------------------------------------------------------------------------
# B. Stored native-only history: a paired call replays with its output; an unpaired one does not replay
# --------------------------------------------------------------------------------------------------

def _stored_native_only() -> AIMessage:
    """Recorded r01, parsed by the adapter, with its normalized list cleared (synthetic: stored native-only)."""
    message = _response(R01["body"]["output"])
    return message.model_copy(update={"tool_calls": []})


def test_b_gate_a_stored_native_only_message_is_a_valid_history_envelope():
    message = _stored_native_only()
    assert message.tool_calls == [] and _native_ids(message) == [R01_CALL["call_id"]]
    assert _tool_call_envelope_error(message, require_normalized=False) == ""


def test_b_i_a_stored_native_only_call_replays_once_with_its_output_and_reasoning():
    message = _stored_native_only()
    items = _replay([HumanMessage("first"), message,
                     ToolMessage(content="[]", tool_call_id=R01_CALL["call_id"], name="list_callbacks")])
    calls, outputs = (_replayed({"input": items}, R01_CALL["call_id"]))
    assert len(calls) == 1 and len(outputs) == 1
    assert items[items.index(calls[0]) - 1].get("type") == "reasoning"


def test_b_ii_an_unpaired_stored_native_only_call_is_removed_with_its_reasoning():
    message = _stored_native_only()
    message.content.append({"type": "text", "text": "Listing callbacks."})
    items = _replay([HumanMessage("first"), message, HumanMessage("second")])
    assert not [i for i in items if i.get("type") in {"function_call", "reasoning"}], items
    assert "Listing callbacks." in _texts(items)


def test_b_iii_a_result_whose_call_is_absent_is_dropped():
    items = _replay([HumanMessage("first"), AIMessage(content="No call here."),
                     ToolMessage(content="[]", tool_call_id=R01_CALL["call_id"], name="list_callbacks")])
    assert not [i for i in items if i.get("type") == "function_call_output"]


# --------------------------------------------------------------------------------------------------
# C. One-at-a-time sibling: the carded call and its decision replay consistently on Accept and Reject
# --------------------------------------------------------------------------------------------------

def _sibling_gate(run) -> None:
    _assert_ran(run)
    assert len(run.cards) == 1 and run.cards[0]["data"]["arguments"]["command"] == "whoami", run.emissions
    queued = [m for m in run.pending if isinstance(m, ToolMessage) and m.tool_call_id == "call_sibling"]
    assert queued and all(str(m.content).startswith("[Queued]") for m in queued)


def _assert_whoami_alone_in_every_copy(run) -> None:
    pending = _issue_messages(run.pending)
    assert pending
    for message in pending:
        assert [c["id"] for c in message.tool_calls] == _native_ids(message) == [R01_CALL["call_id"]]
        assert _tool_call_envelope_error(message) == ""


def _assert_next_worker_request_pairs_whoami(run, output_text: str | None) -> None:
    body = run.wire.worker_requests[run.proposal_requests]
    items = body["input"]
    _assert_paired(items)
    calls, outputs = _replayed(body, R01_CALL["call_id"])
    assert len(calls) == 1 and len(outputs) == 1, items
    assert calls[0]["id"] == R01_CALL["id"]
    assert model_module._type_exact_json_equal(_strict(calls[0]["arguments"]), run.prepared[0])
    assert items[items.index(calls[0]) - 1].get("encrypted_content") == R01_REASONING["encrypted_content"]
    assert _replayed(body, "call_sibling")[0] == []
    if output_text is not None:
        assert output_text in str(outputs[0]["output"])


@pytest.mark.parametrize("decision, effects", [("reject", 0), ("accept", 1)])
def test_c_a_deferred_sibling_leaves_the_carded_call_consistent(monkeypatch, decision, effects):
    run = _supervised_proposal(monkeypatch, worker=[_proposal(SIBLING)], decision=decision,
                               channel=3040 + effects)
    _sibling_gate(run)
    _assert_whoami_alone_in_every_copy(run)
    assert len(run.effects) == effects and all(e["command"] == "whoami" for e in run.effects)
    _assert_next_worker_request_pairs_whoami(run, "offline effect" if effects else None)


@pytest.mark.parametrize("decision, effects", [("reject", 0), ("accept", 1)])
def test_c_the_anthropic_style_sibling_arm_keeps_its_pairing(monkeypatch, decision, effects):
    run = _supervised_proposal(monkeypatch, worker=[_proposal(SIBLING)], mutate=_as_tool_use, decision=decision,
                               channel=3044 + effects)
    assert run.preparer_inputs == [PROPOSED] and len(run.cards) == 1
    assert len(run.effects) == effects
    for message in _issue_messages(run.pending):
        assert [c["id"] for c in message.tool_calls] == [R01_CALL["call_id"]]
        assert _tool_call_envelope_error(message) == ""
    body = run.wire.worker_requests[run.proposal_requests]
    _assert_paired(body["input"])
    calls, outputs = _replayed(body, R01_CALL["call_id"])
    assert len(calls) == 1 and len(outputs) == 1
    assert _replayed(body, "call_sibling") == ([], [])


def _r17_with_sibling() -> dict:
    body = copy.deepcopy(R17["body"])
    message = body["choices"][1]["message"]
    message["tool_calls"].append({"index": 1, "id": "call_sibling", "type": "function", "function": {
        "name": ISSUE, "arguments": json.dumps({"command": "getprivs", "parameters": "", "callback_display_id": 2})}})
    return body


@pytest.mark.parametrize("decision, effects", [("reject", 0), ("accept", 1)])
def test_c_the_chat_completions_sibling_arm_keeps_its_pairing(monkeypatch, decision, effects):
    run = _supervised_proposal(monkeypatch, api="chat_completions", worker=[_r17_with_sibling()],
                               decision=decision, channel=3042 + effects)
    assert run.preparer_inputs == [PROPOSED] and len(run.cards) == 1
    assert len(run.effects) == effects
    body = run.wire.worker_requests[run.proposal_requests]
    whoami = R17["body"]["choices"][1]["message"]["tool_calls"][0]["id"]
    calls = [c["id"] for m in body["messages"] if m.get("role") == "assistant" for c in m.get("tool_calls") or []]
    results = [m["tool_call_id"] for m in body["messages"] if m.get("role") == "tool"]
    assert calls.count(whoami) == 1 and results.count(whoami) == 1
    assert "call_sibling" not in calls and "call_sibling" not in results


# --------------------------------------------------------------------------------------------------
# D. Turn authority: kept calls replay with their results; a fully denied message replays no call
# --------------------------------------------------------------------------------------------------

DENIAL = "stand-in request-contract block"


def _authority(monkeypatch, agent: str, message: AIMessage, *, deny: frozenset[str] = frozenset()):
    """The real turn-authority rewrite over one adapter-parsed message, with a stand-in contract denial (labelled)."""
    model = repair._model(repair._client())
    monkeypatch.setattr(model, "_request_contract_block_reason",
                        lambda name, _args: DENIAL if name in deny else "", raising=False)
    middleware = model_module._TurnAuthorityToolMiddleware(model, agent_name=agent)
    middleware._after_model_update({"messages": [HumanMessage("Do it."), message]})
    return message


def _with_results(message: AIMessage) -> list:
    """The history as the graph leaves it: the edited message, then one result per kept call."""
    return [HumanMessage("Do it."), message,
            *[ToolMessage(content=f"result of {c['name']}", tool_call_id=c["id"], name=c["name"])
              for c in message.tool_calls]]


def _d1() -> AIMessage:
    return _response([R01_REASONING, call_item("transfer_to_Mythic_Operator", TRANSFER, "call_transfer"),
                      call_item("list_callbacks", {}, "call_list")])


def _d2() -> AIMessage:
    return _response([R01_REASONING, call_item("list_callbacks", {}, "call_list"),
                      call_item(ISSUE, PROPOSED, "call_guarded")])


def _d3() -> AIMessage:
    return _response([R01_REASONING, call_item(ISSUE, PROPOSED, "call_guarded")])


@pytest.mark.parametrize("arm", ["control", "tool_use", "responses"])
def test_d1_control_arbitration_replays_the_transfer_with_its_output(monkeypatch, arm):
    message = _arm(_d1(), arm)
    _authority(monkeypatch, "Supervisor", message)
    items = _replay(_with_results(message))
    assert _call_ids(items) == ["call_transfer"]
    assert not [i for i in items if i.get("call_id") == "call_list"]


@pytest.mark.parametrize("arm", ["control", "tool_use", "responses"])
def test_d2_a_partial_denial_replays_the_kept_read_and_says_why(monkeypatch, arm):
    message = _arm(_d2(), arm)
    _authority(monkeypatch, "Mythic_Operator", message, deny=frozenset({ISSUE}))
    assert [c["id"] for c in message.tool_calls] == ["call_list"]
    items = _replay(_with_results(message))
    assert _call_ids(items) == ["call_list"]
    assert not [i for i in items if i.get("call_id") == "call_guarded"]
    denial = next(index for index, item in enumerate(items) if item.get("type") == "message"
                  and isinstance(item.get("content"), list)
                  and any(DENIAL in str(part.get("text")) for part in item["content"]))
    if arm == "responses":
        assert denial < next(index for index, item in enumerate(items) if item.get("call_id") == "call_list")


@pytest.mark.parametrize("arm", ["control", "tool_use", "responses"])
def test_d3_a_fully_denied_message_replays_no_call_and_no_reasoning(monkeypatch, arm):
    message = _arm(_d3(), arm)
    _authority(monkeypatch, "Mythic_Operator", message, deny=frozenset({ISSUE}))
    assert message.tool_calls == []
    items = _replay(_with_results(message))
    assert not [i for i in items if i.get("type") == "function_call"], items
    assert any(DENIAL in text for text in _texts(items))
    if arm == "responses":  # the control keeps its reasoning by construction; this arm must not replay it
        assert not [i for i in items if i.get("type") == "reasoning"], items


# --------------------------------------------------------------------------------------------------
# E. Assembled arbitration: the Supervisor's next request is the normalized-only control's
# --------------------------------------------------------------------------------------------------

def _projection(items: list[dict]) -> list[tuple]:
    return [(i.get("type"), i.get("role"), i.get("call_id"), i.get("name"), i.get("arguments"),
             tuple(str(part.get("text")) for part in i["content"]) if isinstance(i.get("content"), list) else None)
            for i in items]


def test_e_assembled_arbitration_matches_its_control(monkeypatch):
    extra = (call_item("list_callbacks", {}, "call_list"),)
    runs = {native: _supervised_proposal(monkeypatch, supervisor_extra=extra, channel=3050 + native,
                                         supervisor_mutate=None if native else _drop_native_calls)
            for native in (False, True)}
    requests = {}
    for native, run in runs.items():
        assert run.wire.worker_requests, "the worker step never ran"
        assert run.reads == []
        supervisor = [body for body in run.wire.sent if ISSUE not in {
            t.get("name") for t in body.get("tools") or []}]
        assert len(supervisor) >= 2
        _assert_paired(supervisor[1]["input"])
        requests[native] = _projection(supervisor[1]["input"])
    assert requests[True] == requests[False]


# --------------------------------------------------------------------------------------------------
# G. Capability grounding: grounded arguments reach every copy; an unplannable call leaves every copy
# --------------------------------------------------------------------------------------------------
#
# Real: the step bound's `_ground_and_limit_capability` with MythicTools grounding on the synthetic child-forest
# forge state of `test_precard_capability_refusals`, then `_TurnAuthorityToolMiddleware.aafter_model` on the partial
# supervised Model. The forge is plannable when `proof_unc` is given, and refused before its card otherwise.

PLANNABLE = {"proof_unc": "\\\\dc01.lab.local\\C$"}


def _capability_message(arm: str, inputs: dict, *, sibling: bool = True) -> AIMessage:
    items = [call_item("execute_capability", {"action": dict(CHILD_FORGE), "inputs": dict(inputs)}, "c1")]
    if sibling:
        items.append(call_item("list_callbacks", {}, "c2"))
    return _arm(_response([R01_REASONING, *items]), arm)


def _ground_then_authorize(monkeypatch, tmp_path, message: AIMessage, *, repick_budget: bool = False):
    client, _ = _child_forge_client(monkeypatch, tmp_path)
    _ground_middleware.record = _GroundRecord()
    asyncio.run(_ground_middleware(client)._ground_and_limit_capability(SimpleNamespace(state={"messages": []}),
                                                                        message))
    grounded = copy.deepcopy(message)
    model = repair._model(client)
    if repick_budget:  # stand-ins: the request-scoped repair budget has room
        model._supervised_repair_retry_request_id = lambda: "inert-request"
        model._claim_unsupported_verb_repair_retry = lambda request_id, kind="": True
    middleware = model_module._TurnAuthorityToolMiddleware(model, agent_name="Mythic_Operator")
    update = asyncio.run(middleware.aafter_model({"messages": [HumanMessage("Do it."), message]}, None)) or {}
    return grounded, update


@pytest.mark.parametrize("arm", ["control", "tool_use", "responses"])
def test_g_a_grounded_plannable_capability_reaches_its_card_in_every_copy(monkeypatch, tmp_path, arm):
    message = _capability_message(arm, PLANNABLE)
    grounded, _ = _ground_then_authorize(monkeypatch, tmp_path, message)
    proposed = {"action": dict(CHILD_FORGE), "inputs": dict(PLANNABLE)}
    assert grounded.tool_calls[0]["args"] != proposed  # did it run: grounding bound inputs
    assert [c["id"] for c in message.tool_calls] == ["c1", "c2"]
    assert _tool_call_envelope_error(message) == ""
    assert "invalid provider tool-call batch" not in model_module._message_content_as_text(message.content)
    if arm == "responses":
        assert _native_ids(message) == ["c1", "c2"]
        native = next(b for b in _native_calls(message) if b["call_id"] == "c1")
        assert model_module._type_exact_json_equal(_strict(native["arguments"]), message.tool_calls[0]["args"])
        assert native["id"] == "fc_c1" and message.content[0]["type"] == "reasoning"
    _replay(_with_results(message))


@pytest.mark.parametrize("arm", ["control", "tool_use", "responses"])
def test_g_an_unplannable_capability_leaves_every_copy_and_its_sibling_read_survives(monkeypatch, tmp_path, arm):
    message = _capability_message(arm, {})
    _ground_then_authorize(monkeypatch, tmp_path, message)
    assert _ground_middleware.record.pending_refusal  # did it run: grounding refused the forge before its card
    assert [c["id"] for c in message.tool_calls] == ["c2"]
    assert _tool_call_envelope_error(message) == ""
    text = model_module._message_content_as_text(message.content)
    assert "[step-boundary]" in text and "invalid provider tool-call batch" not in text
    if arm == "responses":
        assert _native_ids(message) == ["c2"] and message.content[0]["type"] == "reasoning"
    items = _replay(_with_results(message))
    assert _call_ids(items) == ["c2"]


@pytest.mark.parametrize("arm", ["control", "tool_use", "responses"])
def test_g_a_lone_unplannable_capability_gets_its_re_pick(monkeypatch, tmp_path, arm):
    message = _capability_message(arm, {}, sibling=False)
    _, update = _ground_then_authorize(monkeypatch, tmp_path, message, repick_budget=True)
    assert _ground_middleware.record.pending_refusal
    assert update.get("jump_to") == "model"
    assert message.tool_calls == [] and _native_ids(message) == []
    assert "[step-boundary]" in model_module._message_content_as_text(message.content)
    items = _replay(_with_results(message))
    assert not [i for i in items if i.get("type") == "function_call"]
    if arm == "responses":  # the control keeps its reasoning by construction; this arm must not replay it
        assert not [i for i in items if i.get("type") == "reasoning"]


# --------------------------------------------------------------------------------------------------
# F. The owner, and the hygiene rule that keeps every call editor on it
# --------------------------------------------------------------------------------------------------

def _shapes() -> dict[str, AIMessage]:
    two = [{"name": "list_callbacks", "args": {}, "id": "call_a", "type": "tool_call"},
           {"name": "list_callbacks", "args": {"limit": 1}, "id": "call_b", "type": "tool_call"}]
    raw = [{"id": c["id"], "type": "function",
            "function": {"name": c["name"], "arguments": json.dumps(c["args"])}} for c in two]
    return {
        "normalized": AIMessage(content="Reading.", tool_calls=copy.deepcopy(two)),
        "raw": AIMessage(content="Reading.", tool_calls=copy.deepcopy(two), additional_kwargs={"tool_calls": raw}),
        "tool_use": AIMessage(content=[{"type": "text", "text": "Reading."}, *[
            {"type": "tool_use", "id": c["id"], "name": c["name"], "input": dict(c["args"])} for c in two]],
            tool_calls=copy.deepcopy(two)),
        "function_call": _response([R01_REASONING, text_item("Reading."),
                                    call_item("list_callbacks", {}, "call_a"),
                                    call_item("list_callbacks", {"limit": 1}, "call_b")]),
    }


def _every_copy_ids(message: AIMessage) -> set[str]:
    ids = {c["id"] for c in message.tool_calls}
    ids |= {c.get("id") for c in message.additional_kwargs.get("tool_calls") or []}
    if isinstance(message.content, list):
        ids |= {b.get("call_id") or b.get("id") or b.get("tool_use_id") for b in message.content
                if isinstance(b, dict) and b.get("type") in {"tool_use", "tool_call", "function_call"}}
    return ids


@pytest.mark.parametrize("shape", sorted(_shapes()))
def test_f_keeping_some_calls_edits_every_copy(shape):
    message = _shapes()[shape]
    assert _tool_call_envelope_error(message) == ""
    kept_block = next((copy.deepcopy(b) for b in (message.content if isinstance(message.content, list) else [])
                       if isinstance(b, dict) and (b.get("call_id") or b.get("id")) == "call_a"), None)
    model_module._keep_tool_calls(message, {"call_a"}, "[note] call_b not run")
    assert _tool_call_envelope_error(message) == ""
    assert _every_copy_ids(message) == {"call_a"}
    assert "[note] call_b not run" in model_module._message_content_as_text(message.content)
    if kept_block is not None:
        assert kept_block in message.content  # byte-identical
    if isinstance(message.content, list):  # the note comes before the calls, the order providers emit
        note_at = next(i for i, b in enumerate(message.content) if b.get("text") == "[note] call_b not run")
        assert note_at < next(i for i, b in enumerate(message.content)
                              if b.get("type") in {"tool_use", "function_call"})
    if shape == "function_call":
        assert message.content[0]["type"] == "reasoning" and message.content[-1]["type"] == "function_call"


@pytest.mark.parametrize("shape", sorted(_shapes()))
def test_f_keeping_no_call_removes_every_copy_and_the_reasoning(shape):
    message = _shapes()[shape]
    model_module._keep_tool_calls(message, set())
    assert _tool_call_envelope_error(message) == ""
    assert _every_copy_ids(message) == set() and message.tool_calls == []
    assert "Reading." in model_module._message_content_as_text(message.content)
    if isinstance(message.content, list):
        assert not [b for b in message.content if isinstance(b, dict) and b.get("type") == "reasoning"]


@pytest.mark.parametrize("shape", sorted(_shapes()))
def test_f_rewriting_arguments_keeps_one_consistent_call(shape):
    message = _shapes()[shape]
    model_module._rewrite_tool_call_args(message, "call_b", {"limit": 2})
    assert _tool_call_envelope_error(message) == ""
    assert [c["args"] for c in message.tool_calls] == [{}, {"limit": 2}]
    # The tool_use copy goes whole (a copy missing one call would diverge); serializers rebuild it.
    assert not [b for b in (message.content if isinstance(message.content, list) else [])
                if isinstance(b, dict) and b.get("type") in {"tool_use", "tool_call"}]
    assert "tool_calls" not in message.additional_kwargs
    native = [b for b in _native_calls(message) if b["call_id"] == "call_b"]
    if shape == "function_call":
        assert len(native) == 1 and json.loads(native[0]["arguments"]) == {"limit": 2}
        assert native[0]["id"] == "fc_call_b"


_RUNTIME = Path(__file__).resolve().parents[1]


def _mixed_call_type_literals(source: str, *, owner: str = "_PROVIDER_CONTENT_CALL_TYPES") -> list[int]:
    """Lines of set, tuple or list literals naming both ``tool_use`` and ``tool_call``, outside the owner's constant."""
    tree = ast.parse(source)
    allowed: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == owner for t in node.targets):
            allowed |= {id(child) for child in ast.walk(node.value)}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Set, ast.Tuple, ast.List)) and id(node) not in allowed:
            values = {e.value for e in node.elts if isinstance(e, ast.Constant)}
            if {"tool_use", "tool_call"} <= values:
                found.append(node.lineno)
    return found


def test_f_no_runtime_code_filters_call_blocks_outside_the_owner():
    offenders = {
        str(path.relative_to(_RUNTIME)): lines
        for path in sorted(_RUNTIME.rglob("*.py"))
        if "tests" not in path.relative_to(_RUNTIME).parts
        and (lines := _mixed_call_type_literals(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}


@pytest.mark.parametrize("literal", [
    'x in {"tool_use", "tool_call"}',
    'str(t).casefold() in {"tool_use", "tool_call"}',
    'x in ("tool_call", "tool_use", "function_call")',
    'x in ["tool_use", "tool_call"]',
])
def test_f_the_hygiene_rule_catches_a_restored_filter(literal):
    source = f'_PROVIDER_CONTENT_CALL_TYPES = frozenset({{"tool_use", "tool_call", "function_call"}})\n{literal}\n'
    assert _mixed_call_type_literals(source) == [2]
