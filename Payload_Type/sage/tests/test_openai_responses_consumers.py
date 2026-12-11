"""Sage's model-output consumers accept Responses-shaped messages and reject near-matches.

Messages are produced by the installed adapter's own Responses normalizer from Responses JSON (synthetic
bodies in the shape the 2026-11-20 real-provider probe recorded: reasoning with encrypted content, function
calls with ``call_`` ids, text with ``annotations``/``id``). History is re-serialized by the adapter's own
``_construct_responses_api_input`` with ``store=False``, exactly as a Sage Responses request does.
"""

from __future__ import annotations

import json

import httpx
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import (
    _construct_lc_result_from_responses_api,
    _construct_responses_api_input,
)
from openai.types.responses import Response

from ai.langgraph import model as model_module
from ai.langgraph.model import Model, _sanitize_model_messages, _tool_call_envelope_error


def _response(output: list[dict]) -> AIMessage:
    body = {"id": "resp_offline", "object": "response", "created_at": 0, "model": "gpt-6-cyber",
            "status": "completed", "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "output": output,
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0, "cache_write_tokens_details": {"ttl_12h_tokens": 0, "ttl_30m_tokens": 0}},
                      "output_tokens_details": {"reasoning_tokens": 1}}}
    result = _construct_lc_result_from_responses_api(Response.model_validate(body), output_version="responses/v1")
    return result.generations[0].message


REASONING = {"id": "rs_1", "type": "reasoning", "summary": [], "encrypted_content": "opaque-1"}


def _call(call_id: str, args: dict, name: str = "list_callbacks") -> dict:
    return {"id": f"fc_{call_id}", "type": "function_call", "status": "completed", "name": name,
            "arguments": json.dumps(args), "call_id": call_id}


def _text(text: str, **extra) -> dict:
    return {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": [], **extra}]}


def _wire_items(messages) -> list[dict]:
    return _construct_responses_api_input(messages, store=False)


# --------------------------------------------------------------------------------------------------
# History sanitizer: a stripped call leaves no function_call (or its reasoning) for the provider
# --------------------------------------------------------------------------------------------------

def test_orphan_responses_call_is_removed_from_the_replayed_input():
    orphan = _response([REASONING, _call("call_x", {})])
    history = [HumanMessage("first"), orphan, HumanMessage("second")]
    cleaned, changed = _sanitize_model_messages(history)
    assert changed
    items = _wire_items(cleaned)
    assert not [item for item in items if item.get("type") in {"function_call", "reasoning"}], items
    assert [item.get("role") for item in items if item.get("type") == "message"][:1] == ["user"]


def test_valid_responses_call_and_result_are_kept_unchanged():
    call = _response([REASONING, _call("call_x", {})])
    history = [HumanMessage("first"), call, ToolMessage(content="[]", tool_call_id="call_x")]
    cleaned, changed = _sanitize_model_messages(history)
    assert not changed and cleaned[1] is call
    types = [item.get("type") for item in _wire_items(cleaned)]
    assert types == ["message", "reasoning", "function_call", "function_call_output"]


def test_reasoning_followed_by_text_survives_a_stripped_call_in_another_message():
    answered = _response([REASONING, _text("done")])
    orphan = _response([_call("call_y", {})])
    cleaned, _ = _sanitize_model_messages([HumanMessage("a"), answered, HumanMessage("b"), orphan,
                                           HumanMessage("c")])
    types = [item.get("type") for item in _wire_items(cleaned)]
    assert types.count("reasoning") == 1 and "function_call" not in types


# --------------------------------------------------------------------------------------------------
# Tool-call envelope: Responses function_call blocks must agree with the normalized calls
# --------------------------------------------------------------------------------------------------

def test_matching_function_call_block_is_a_valid_envelope():
    message = _response([REASONING, _call("call_a", {}), _call("call_b", {"limit": 1}, "list_callbacks")])
    assert [call["id"] for call in message.tool_calls] == ["call_a", "call_b"]
    assert _tool_call_envelope_error(message) == ""


@pytest.mark.parametrize("mutate", ["args", "name", "call_id", "extra_block", "bad_json"])
def test_divergent_function_call_block_is_an_invalid_envelope(mutate):
    message = _response([_call("call_a", {"limit": 1})])
    content = [dict(block) for block in message.content]
    if mutate == "args":
        content[0]["arguments"] = json.dumps({"limit": 2})
    elif mutate == "name":
        content[0]["name"] = "issue_task_and_waitfor_task_output"
    elif mutate == "call_id":
        content[0]["call_id"] = "call_other"
    elif mutate == "extra_block":
        content.append(dict(content[0], call_id="call_unlisted", id="fc_unlisted"))
    else:
        content[0]["arguments"] = "{\"limit\": "
    forged = message.model_copy(update={"content": content})
    assert _tool_call_envelope_error(forged)


def test_fragmented_streamed_arguments_only_become_a_call_when_complete():
    """Adapter stream path: argument deltas aggregate into one call; a partial chunk is never executable."""
    events = [
        {"type": "response.created", "sequence_number": 0, "response": {
            "id": "resp_s", "object": "response", "created_at": 0, "model": "gpt-6-cyber", "status": "in_progress",
            "output": [], "parallel_tool_calls": True, "tool_choice": "auto", "tools": []}},
        {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": {
            "id": "fc_s", "type": "function_call", "status": "in_progress", "name": "list_callbacks",
            "arguments": "", "call_id": "call_s"}},
        *[{"type": "response.function_call_arguments.delta", "sequence_number": 2 + i, "output_index": 0,
           "item_id": "fc_s", "delta": piece} for i, piece in enumerate(['{"lim', 'it": ', '1}'])],
        {"type": "response.function_call_arguments.done", "sequence_number": 5, "output_index": 0,
         "item_id": "fc_s", "arguments": '{"limit": 1}', "name": "list_callbacks"},
        {"type": "response.output_item.done", "sequence_number": 6, "output_index": 0, "item": {
            "id": "fc_s", "type": "function_call", "status": "completed", "name": "list_callbacks",
            "arguments": '{"limit": 1}', "call_id": "call_s"}},
        {"type": "response.completed", "sequence_number": 7, "response": {
            "id": "resp_s", "object": "response", "created_at": 0, "model": "gpt-6-cyber", "status": "completed",
            "output": [{"id": "fc_s", "type": "function_call", "status": "completed", "name": "list_callbacks",
                        "arguments": '{"limit": 1}', "call_id": "call_s"}],
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0, "cache_write_tokens_details": {"ttl_12h_tokens": 0, "ttl_30m_tokens": 0}},
                      "output_tokens_details": {"reasoning_tokens": 0}}}},
    ]
    sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    transport = httpx.MockTransport(lambda _r: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=sse.encode()))
    llm = ChatOpenAI(model="gpt-6-cyber", api_key="offline", base_url="https://provider.invalid/v1",
                     use_responses_api=True, output_version="responses/v1", store=False, max_retries=0,
                     http_client=httpx.Client(transport=transport))
    chunks = list(llm.stream("Use list_callbacks."))
    partial = None
    for chunk in chunks:
        partial = chunk if partial is None else partial + chunk
        if partial.tool_call_chunks and partial.tool_call_chunks[0].get("args") == '{"lim':
            assert _tool_call_envelope_error(AIMessage(content=partial.content, tool_calls=partial.tool_calls,
                                                       invalid_tool_calls=partial.invalid_tool_calls))
    assert isinstance(partial, AIMessageChunk)
    whole = AIMessage(content=partial.content, tool_calls=partial.tool_calls,
                      invalid_tool_calls=partial.invalid_tool_calls)
    assert [(c["name"], c["args"], c["id"]) for c in whole.tool_calls] == [("list_callbacks", {"limit": 1}, "call_s")]
    assert _tool_call_envelope_error(whole) == ""


# --------------------------------------------------------------------------------------------------
# Strict one-label parsers (supervised semantic routing, continuation intent)
# --------------------------------------------------------------------------------------------------

PARSERS = [
    (Model._parse_supervised_semantic_intent, "action", "action"),
    (Model._parse_continuation_intent_response, "CONTINUE", "CONTINUE"),
]


@pytest.mark.parametrize(("parse", "label", "expected"), PARSERS)
def test_responses_label_with_reasoning_is_accepted(parse, label, expected):
    assert parse(_response([REASONING, _text(label)])) == expected
    assert parse(_response([_text(label)])) == expected
    assert parse(AIMessage(content=label)) == expected


@pytest.mark.parametrize(("parse", "label", "expected"), PARSERS)
def test_responses_near_matches_are_still_rejected(parse, label, expected):
    two_texts = _response([_text(label), {**_text(label), "id": "msg_2"}])
    with_annotation = _response([_text(label)])
    with_annotation = with_annotation.model_copy(update={"content": [
        {**with_annotation.content[0], "annotations": [{"type": "url_citation", "url": "https://x.invalid"}]}]})
    unknown_key = _response([_text(label)])
    unknown_key = unknown_key.model_copy(update={"content": [{**unknown_key.content[0], "extra": True}]})
    with_call = _response([_text(label), _call("call_z", {})])
    for value in (two_texts, with_annotation, unknown_key, with_call, _response([REASONING])):
        assert parse(value) == "", value.content


# --------------------------------------------------------------------------------------------------
# Plain-text consumers of direct base-model calls never publish block lists
# --------------------------------------------------------------------------------------------------

class _OneReply:
    def __init__(self, message):
        self.message = message
        self.calls = 0

    async def ainvoke(self, *_args, **_kwargs):
        self.calls += 1
        return self.message


def test_per_agent_summary_publishes_text_never_the_block_list():
    import asyncio

    sage = Model.__new__(Model)
    sage.state = {"supervisor_messages": [HumanMessage("status?"), AIMessage(content="One callback.")]}
    sage.llm = _OneReply(_response([REASONING, _text("Supervisor listed one callback.")]))
    summary = asyncio.run(sage._generate_per_agent_summaries())
    assert sage.llm.calls == 1
    assert summary == "**Supervisor:**\nSupervisor listed one callback."
    assert "opaque-1" not in summary and "encrypted_content" not in summary


def test_text_extraction_skips_a_reasoning_item_that_carries_string_content():
    content = [{"type": "reasoning", "id": "rs_2", "content": "hidden chain", "encrypted_content": "opaque-2"},
               {"type": "text", "text": "Visible answer.", "annotations": [], "id": "msg_2"}]
    assert model_module._message_content_as_text(content) == "Visible answer."


# --------------------------------------------------------------------------------------------------
# Supervised task preparation: the prepared call reaches its card and replays as one consistent call
# --------------------------------------------------------------------------------------------------
#
# Evidence, labelled:
# * Recorded: ``provider_wire_round_trips`` r01 (a Responses reasoning item followed by a function_call) and r17
#   (a Chat Completions supervised ``issue_task_and_waitfor_task_output`` whoami call).
# * Constructed from them: r01's body with r17's tool name and arguments in its function_call item, keeping r01's
#   reasoning item, item id and call_id. No provider capture of this exact combination exists.
# * Synthetic: the Supervisor's transfer, the closing texts, every near-match mutation (applied to the adapter's
#   parsed message, labelled per case), the Anthropic-style form and the refusing schema.
# * Real: HeadlessSageChat, Model, graph, model factory, installed ChatOpenAI and SDK, the task preparer, both
#   envelope checks, the HITL middleware and card, the history sanitizer and the adapter's request serializer.
#   Stand-ins: the provider transport, Mythic task issuance, and the preparer's live-command and schema reads.

import asyncio  # noqa: E402
import copy  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

import langchain.chat_models  # noqa: E402
import langchain_openai.chat_models.base as adapter  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

import sage_chat.service as chat_service  # noqa: E402
from ai.langgraph.mythic_tools import MythicTools  # noqa: E402
from sage_chat.headless import build_chat_request  # noqa: E402
from sage_chat.service import bind_channel_thread_id  # noqa: E402
from sage_chat.session import drop_channel_session  # noqa: E402
from tests import provider_wire_replay as replay  # noqa: E402
from tests import test_task_preparation_repair as repair  # noqa: E402
from tests.openai_responses_harness import call_item, input_texts, responses_body, text_item  # noqa: E402
from tests.test_gateway_split_choices import _checkpointed_messages  # noqa: E402
from tests.test_hitl_steer_current_intent import _NativeDriverChat, _cards, _input_response  # noqa: E402

_WIRE_ROWS = {row["id"][:3]: row for row in json.loads(
    (Path(__file__).parent / "fixtures/model_input_boundaries/provider_wire_round_trips.json")
    .read_text(encoding="utf-8"))["rows"]}
R01, R17 = _WIRE_ROWS["r01"], _WIRE_ROWS["r17"]
ISSUE = "issue_task_and_waitfor_task_output"
R17_CALL = R17["body"]["choices"][1]["message"]["tool_calls"][0]
R01_CALL = next(item for item in R01["body"]["output"] if item["type"] == "function_call")
R01_REASONING = next(item for item in R01["body"]["output"] if item["type"] == "reasoning")
PROPOSED = json.loads(R17_CALL["function"]["arguments"])
ENDPOINT = "https://provider.invalid/v1"
TRANSFER = {"handoff_title": "Run whoami", "handoff_instruction": "Run whoami on callback 2.",
            "callback_display_id": 2, "targets": ["WORKSTATION-A"], "expected_result": "The callback's identity.",
            "allowed_capabilities": None, "allowed_tools": [ISSUE], "command": "whoami",
            "inputs_by_reference": None, "candidate_ref": "", "proof_host": ""}
REFUSING_SCHEMA = [{"name": "target", "cli_name": "target", "type": "String", "choices": [],
                    "parameter_group_name": "Default", "required": True}]
PREPARATION_NOTE = "[task preparation] Approval was not requested"


def _proposal(*extra_calls: dict, arguments: str = R17_CALL["function"]["arguments"]) -> dict:
    """Recorded r01 carrying recorded r17's call (constructed; see the labels above)."""
    body = copy.deepcopy(R01["body"])
    item = next(i for i in body["output"] if i["type"] == "function_call")
    item["name"], item["arguments"] = R17_CALL["function"]["name"], arguments
    body["output"].extend(extra_calls)
    return body


def _completion(model: str, message: dict) -> dict:
    return {"id": "chatcmpl-offline", "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", **message},
                         "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


class _Wire:
    """The provider: answers by which agent is asking, and records every request body."""

    def __init__(self, api: str, worker: list[dict], supervisor_extra: tuple[dict, ...] = ()):
        self.api, self.worker = api, list(worker)
        self.supervisor_extra = supervisor_extra  # synthetic Responses items added to the transfer reply
        self.model = (R01 if api == "responses" else R17)["model"]
        self.sent: list[dict] = []
        self.worker_requests: list[dict] = []
        self.supervisor_turns = 0

    def handle(self, request):
        body = json.loads(request.content)
        self.sent.append(body)
        names = {t.get("name") or (t.get("function") or {}).get("name") for t in body.get("tools") or []}
        if ISSUE in names:
            self.worker_requests.append(body)
            reply = self.worker.pop(0) if self.worker else self._text("Not run.")
        elif "transfer_to_Mythic_Operator" in names and not self.supervisor_turns:
            self.supervisor_turns += 1
            reply = self._transfer()
        else:
            reply = self._text("The step ended.")
        return httpx.Response(200, json=reply)

    def _text(self, text: str) -> dict:
        if self.api == "responses":
            return responses_body(self.model, [text_item(text)], len(self.sent))
        return _completion(self.model, {"content": text})

    def _transfer(self) -> dict:
        if self.api == "responses":
            return responses_body(self.model, [call_item("transfer_to_Mythic_Operator", TRANSFER, "call_transfer"),
                                               *self.supervisor_extra], len(self.sent))
        return _completion(self.model, {"content": None, "tool_calls": [{
            "id": "call_transfer", "type": "function",
            "function": {"name": "transfer_to_Mythic_Operator", "arguments": json.dumps(TRANSFER)}}]})


def _supervised_proposal(monkeypatch, *, api: str = "responses", worker: list[dict] | None = None,
                         mutate=None, schema=None, decision: str = "reject", channel: int = 302,
                         supervisor_extra: tuple[dict, ...] = (), supervisor_mutate=None):
    """One ordinary supervised step on the real graph; the card, if any, is answered once through the native handler.

    ``supervisor_extra`` adds items to the Supervisor's transfer reply; ``supervisor_mutate`` edits the adapter's
    parse of that reply, as ``mutate`` does for the worker's proposal (both synthetic)."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    row = R01 if api == "responses" else R17
    wire = _Wire(api, worker if worker is not None else
                 [_proposal() if api == "responses" else R17["body"]], supervisor_extra)
    original_factory = langchain.chat_models.init_chat_model
    monkeypatch.setattr(model_module, "init_chat_model", lambda **kwargs: original_factory(
        **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(wire.handle)),
        http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(wire.handle))))
    incoming: list[AIMessage] = []
    original_parse = adapter._construct_lc_result_from_responses_api

    def parse(*args, **kwargs):
        result = original_parse(*args, **kwargs)
        message = result.generations[0].message
        if any(call["name"] == ISSUE for call in message.tool_calls):
            incoming.append(copy.deepcopy(message))
            if mutate is not None:
                mutate(message)  # synthetic near-match, applied after the adapter's own parse
        elif supervisor_mutate is not None and any(
                call["name"] == "transfer_to_Mythic_Operator" for call in message.tool_calls):
            supervisor_mutate(message)
        return result

    monkeypatch.setattr(adapter, "_construct_lc_result_from_responses_api", parse)
    effects: list[dict] = []
    reads: list[str] = []
    preparer_inputs: list[dict] = []
    prepared: list[dict] = []

    @tool
    async def issue_task_and_waitfor_task_output(command: str, parameters: str | dict, callback_display_id: int) -> str:
        """Issue one callback task and wait for its output."""
        effects.append({"command": command, "parameters": parameters, "callback_display_id": callback_display_id})
        return "offline effect"

    @tool
    async def list_callbacks() -> str:
        """List the operation's callbacks (offline rows)."""
        reads.append("list_callbacks")
        return json.dumps([{"display_id": 2, "host": "WORKSTATION-A"}])

    async def run():
        model = Model(provider="openai", model=row["model"], system_prompt="offline prepared approval",
                      config={"configurable": replay.configurable(row, "default", endpoint=ENDPOINT)},
                      task_id=0, agent_task_id="prepared-approval", mode="supervised", operation_id=1,
                      channel_id=channel, apitoken_id=0)
        preparer = MythicTools(agent_task_id="offline-prepared-approval")
        preparer.client = object()

        async def live_command(command, callback):
            return {"status": "available", "command": command}

        async def known_schema(command, callback):
            return copy.deepcopy(schema) if schema is not None else []

        preparer._authenticate_live_command = live_command
        preparer._fetch_command_schema = known_schema

        async def prepare(args):
            preparer_inputs.append(copy.deepcopy(args))
            result = await preparer._prepare_supervised_issue_action(args)
            prepared.append(copy.deepcopy(result))
            return result

        sink = MagicMock()
        sink._prepare_supervised_issue_action = prepare
        offered = (issue_task_and_waitfor_task_output, *((list_callbacks,) if supervisor_extra else ()))
        sink.get_tools.side_effect = lambda names: [t for t in offered if t.name in names]
        sink._recon_snapshot_cache = {("list_callbacks", "all"): [{"id": 2, "host": "WORKSTATION-A"}]}
        model.mythic_client = sink
        model._payload_names = []
        model.memory = InMemorySaver()
        model._native_chat_explicit_hitl = True
        model.command_name = "chat"
        model._rebuild_graph()
        chat = _NativeDriverChat(model)
        first = build_chat_request("Run whoami on callback 2.", channel_id=channel, operation_id=1, request_id=1,
                                   config={"mode": "supervised"})
        bind_channel_thread_id(first, model)
        try:
            await chat.chat(first)
            cards = _cards(chat)
            snapshot = await model.graph.aget_state(model._graph_run_config(model._session_thread_id()),
                                                    subgraphs=True)
            pending = _checkpointed_messages(snapshot)
            proposal_requests = len(wire.worker_requests)
            if cards:
                second = build_chat_request("", channel_id=channel, operation_id=1, request_id=2,
                                            config={"mode": "supervised"})
                second.InputResponse = _input_response(decision, cards[0])
                await chat.chat(second)
            return SimpleNamespace(cards=cards, pending=pending, proposal_requests=proposal_requests,
                                   emissions=[str(e.get("content") or "") for e in chat.emissions])
        finally:
            await drop_channel_session(build_chat_request("", channel_id=channel, operation_id=1))

    try:
        outcome = asyncio.run(run())
    finally:
        chat_service._CHANNEL_TURN_LOCKS.clear()
    return SimpleNamespace(**vars(outcome), wire=wire, effects=effects, reads=reads, incoming=incoming,
                           preparer_inputs=preparer_inputs, prepared=prepared)


def _issue_messages(messages) -> list[AIMessage]:
    return [m for m in messages if isinstance(m, AIMessage) and any(c["name"] == ISSUE for c in m.tool_calls)]


def _native_calls(message: AIMessage) -> list[dict]:
    return [b for b in message.content if isinstance(b, dict) and b.get("type") == "function_call"] \
        if isinstance(message.content, list) else []


def _strict(arguments: str) -> dict:
    decoded, error = model_module._strict_provider_argument_object(arguments)
    assert not error, error
    return decoded


def _replayed(body: dict, call_id: str) -> tuple[list[dict], list[dict]]:
    items = body.get("input", [])
    return ([i for i in items if i.get("type") == "function_call" and i.get("call_id") == call_id],
            [i for i in items if i.get("type") == "function_call_output" and i.get("call_id") == call_id])


def _assert_ran(run) -> None:
    """Did-it-run gate: the untouched incoming copies agreed and preparation changed the selected arguments."""
    assert run.incoming, "the worker's proposal never reached the adapter"
    assert model_module._tool_call_envelope_error(run.incoming[0]) == ""
    assert run.preparer_inputs == [PROPOSED]
    assert len(run.prepared) == 1 and run.prepared[0] != PROPOSED


def test_control_a_prepared_normalized_only_call_reaches_its_card_and_a_paired_rejection(monkeypatch):
    """Positive control: the same proposal without its native function_call item (reasoning kept)."""
    def drop_native_call(message):
        message.content[:] = [b for b in message.content if b.get("type") != "function_call"]

    run = _supervised_proposal(monkeypatch, mutate=drop_native_call, channel=3021)
    _assert_ran(run)
    assert len(run.cards) == 1 and run.effects == []
    calls, outputs = _replayed(run.wire.worker_requests[run.proposal_requests], R01_CALL["call_id"])
    assert len(calls) == 1 and len(outputs) == 1
    assert model_module._type_exact_json_equal(_strict(calls[0]["arguments"]), run.prepared[0])


def test_a_prepared_responses_call_reaches_its_card_and_replays_the_same_action_after_reject(monkeypatch):
    run = _supervised_proposal(monkeypatch, channel=3022)
    _assert_ran(run)
    prepared = run.prepared[0]

    # One card, showing the preparer's own return.
    assert len(run.cards) == 1, run.emissions
    data = run.cards[0]["data"]
    assert data["tool_name"] == ISSUE
    assert model_module._type_exact_json_equal(data["arguments"], prepared)

    # The pending checkpoint: normalized call and native item describe the same prepared action.
    pending = _issue_messages(run.pending)
    assert pending
    incoming_types = [b["type"] for b in run.incoming[0].content]
    for message in pending:
        [call] = message.tool_calls
        [native] = _native_calls(message)
        assert (call["id"], call["name"]) == (native["call_id"], native["name"]) == (R01_CALL["call_id"], ISSUE)
        assert model_module._type_exact_json_equal(call["args"], prepared)
        assert model_module._type_exact_json_equal(_strict(native["arguments"]), prepared)
        assert (native["id"], native["status"]) == (R01_CALL["id"], R01_CALL["status"])
        assert [b["type"] for b in message.content] == incoming_types
        assert message.content[0] == run.incoming[0].content[0]  # the companion reasoning item, unchanged
        assert model_module._tool_call_envelope_error(message) == ""

    # Reject: the next worker request replays that call once, paired with its rejection, and nothing ran.
    assert run.effects == []
    body = run.wire.worker_requests[run.proposal_requests]
    calls, outputs = _replayed(body, R01_CALL["call_id"])
    assert len(calls) == 1 and len(outputs) == 1
    assert calls[0]["name"] == ISSUE and calls[0]["id"] == R01_CALL["id"]
    assert model_module._type_exact_json_equal(_strict(calls[0]["arguments"]), prepared)
    items = body["input"]
    position = items.index(calls[0])
    assert items[position - 1].get("type") == "reasoning"
    assert items[position - 1].get("encrypted_content") == R01_REASONING["encrypted_content"]


def _reencode(message):  # accepted equivalent: whitespace and key order
    native = _native_calls(message)[0]
    native["arguments"] = json.dumps(dict(reversed(list(json.loads(native["arguments"]).items()))), indent=2)


def _set_native(key, value):
    def mutate(message):
        _native_calls(message)[0][key] = value
    return mutate


def _type_change(message):  # normalized 2 → 1, native true: equal in Python, not as JSON
    message.tool_calls[0]["args"]["callback_display_id"] = 1
    native = _native_calls(message)[0]
    native["arguments"] = json.dumps({**json.loads(native["arguments"]), "callback_display_id": True})


def _invalid_normalized(message):
    message.invalid_tool_calls.append({"type": "invalid_tool_call", "name": ISSUE, "args": "{",
                                       "id": "call_invalid", "error": "partial"})


def _other_copy(message):
    message.additional_kwargs["tool_calls"] = [{"id": R01_CALL["call_id"], "type": "function", "function": {
        "name": ISSUE, "arguments": json.dumps({**PROPOSED, "command": "getprivs"})}}]


NEAR_MATCHES = {
    "call_id": _set_native("call_id", "call_other"),
    "name": _set_native("name", "download_tool"),
    "type": _type_change,
    "duplicate_key": _set_native("arguments", '{"command": "whoami", "command": "whoami", "parameters": {}, '
                                              '"callback_display_id": 2}'),
    "partial_json": _set_native("arguments", '{"command": "whoami", "parameters": '),
    "invalid_normalized": _invalid_normalized,
    "other_copy": _other_copy,
}


def test_an_equivalent_native_encoding_is_accepted_and_prepared(monkeypatch):
    run = _supervised_proposal(monkeypatch, mutate=_reencode, channel=3023)
    assert len(run.prepared) == 1 and len(run.cards) == 1 and run.effects == []


@pytest.mark.parametrize("case", sorted(NEAR_MATCHES))
def test_a_divergent_or_malformed_envelope_is_rejected_before_preparation(monkeypatch, case):
    run = _supervised_proposal(monkeypatch, mutate=NEAR_MATCHES[case], channel=3024)
    assert run.incoming, "the worker's proposal never reached the adapter"
    assert run.preparer_inputs == [] and run.cards == [] and run.effects == []
    assert any("invalid provider tool-call batch" in text for text in run.emissions), run.emissions


def test_chat_completions_prepared_call_still_reaches_its_card_and_a_paired_rejection(monkeypatch):
    run = _supervised_proposal(monkeypatch, api="chat_completions", channel=3025)
    assert run.preparer_inputs == [PROPOSED] and run.prepared[0] != PROPOSED
    assert len(run.cards) == 1 and run.effects == []
    assert model_module._type_exact_json_equal(run.cards[0]["data"]["arguments"], run.prepared[0])
    body = run.wire.worker_requests[run.proposal_requests]
    calls = [c for m in body["messages"] if m.get("role") == "assistant" for c in m.get("tool_calls") or []
             if c["id"] == R17_CALL["id"]]
    results = [m for m in body["messages"] if m.get("role") == "tool" and m.get("tool_call_id") == R17_CALL["id"]]
    assert len(calls) == 1 and len(results) == 1
    assert model_module._type_exact_json_equal(_strict(calls[0]["function"]["arguments"]), run.prepared[0])


def test_an_anthropic_style_tool_use_proposal_still_reaches_its_card(monkeypatch):
    def as_tool_use(message):  # synthetic: the same call as an Anthropic-style tool_use block
        call = message.tool_calls[0]
        message.content[:] = [{"type": "text", "text": "Running whoami."},
                              {"type": "tool_use", "id": call["id"], "name": call["name"], "input": dict(call["args"])}]

    run = _supervised_proposal(monkeypatch, mutate=as_tool_use, channel=3026)
    assert run.preparer_inputs == [PROPOSED]
    assert len(run.cards) == 1 and run.effects == []
    assert model_module._type_exact_json_equal(run.cards[0]["data"]["arguments"], run.prepared[0])
    for message in _issue_messages(run.pending):
        assert model_module._type_exact_json_equal(message.tool_calls[0]["args"], run.prepared[0])
        assert not [b for b in message.content if isinstance(b, dict) and b.get("type") == "tool_use"]


def test_a_refused_responses_proposal_returns_to_the_worker_without_its_call(monkeypatch):
    # Synthetic: a parameter the refusing schema does not accept (schema checks need non-empty parameters).
    refused = {**PROPOSED, "parameters": {"Arguments": "/all"}}
    run = _supervised_proposal(monkeypatch, worker=[_proposal(arguments=json.dumps(refused))],
                               schema=REFUSING_SCHEMA, channel=3027)
    assert run.preparer_inputs == [refused] and run.prepared == []
    assert run.cards == [] and run.effects == []
    # Repair retry: the worker is asked again, and the refused call and its reasoning are not replayed.
    assert len(run.wire.worker_requests) == 2
    retry = run.wire.worker_requests[1]
    assert _replayed(retry, R01_CALL["call_id"]) == ([], [])
    assert not [i for i in retry["input"] if i.get("id") == R01_REASONING["id"]]
    assert any(PREPARATION_NOTE in text for text in input_texts(retry))


def test_a_refused_responses_proposal_is_retried_only_within_the_repair_budget():
    client = repair._client()
    model = repair._model(client)
    middleware = model_module._TurnAuthorityToolMiddleware(model, agent_name="Mythic_Operator")
    args = {"command": "execute_assembly", "callback_display_id": 2, "parameters": {"Arguments": "kerberoast"}}
    for attempt in range(model_module._UNSUPPORTED_VERB_REPAIR_BUDGET + 1):
        message = _response([REASONING, _call(f"call_{attempt}", args, ISSUE)])
        assert _tool_call_envelope_error(message) == ""
        update = asyncio.run(middleware.aafter_model({"messages": [message]}, None)) or {}
        assert (update.get("jump_to") == "model") is (attempt < model_module._UNSUPPORTED_VERB_REPAIR_BUDGET)
        assert message.tool_calls == []
        assert "missing required param(s)" in model_module._message_content_as_text(message.content)
        cleaned, _ = _sanitize_model_messages([HumanMessage("Run it."), message])
        assert not [i for i in _wire_items(cleaned) if i.get("type") in {"function_call", "reasoning"}]
    client._issue_mythic_task.assert_not_awaited()


def test_a_sibling_guarded_call_still_waits_while_the_first_reaches_its_card(monkeypatch):
    sibling = call_item(ISSUE, {"command": "getprivs", "parameters": "", "callback_display_id": 2}, "call_sibling")
    run = _supervised_proposal(monkeypatch, worker=[_proposal(sibling)], channel=3028)
    assert run.preparer_inputs == [PROPOSED]
    assert len(run.cards) == 1 and run.effects == []
    assert run.cards[0]["data"]["arguments"]["command"] == "whoami"
    queued = [str(m.content) for m in run.pending if isinstance(m, ToolMessage) and m.tool_call_id == "call_sibling"]
    assert queued and all(text.startswith("[Queued]") for text in queued)
