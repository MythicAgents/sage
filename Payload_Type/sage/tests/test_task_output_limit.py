"""Task Output Limit through the real exact-task reader, its compaction and the Supervisor's handback.

Task rows stand in for Mythic's API response (the reader's own row fetch is replaced); everything after it is
Sage's production code. Tests that script the model prove Sage's handling of those tool calls, not that a live
model pages: the live check covers that.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage, ToolMessage
from mythic_container.ChatBase import ChatRequest
import pytest

from ai.langgraph.model import _handoff_task_output_evidence, _ToolResultCompactionMiddleware
from ai.langgraph.mythic_tools import MythicTools
from sage_chat.config import build_model_kwargs


TOOL = "get_all_task_output_by_task_id"
REQUEST = "chat:1:request:1"


def _request(config):
    return ChatRequest(
        operation_id=1, channel_id=1, request_id=1,
        config={"provider": "openai", "model": "offline-fixture", **config},
    )


def _reader(limit, outputs):
    """The real reader for `limit`, over task rows that stand in for Mythic's response."""
    tools = MythicTools(channel_id=1, operation_id=1)
    tools.task_output_limit = limit
    tools.client = object()

    async def rows(task_id):
        return [{"id": task_id, "response_text": outputs[task_id]}], False

    tools._task_output_rows = rows
    tools._is_task_completed = AsyncMock(return_value=False)
    tools._note_task_output_read = lambda task_id: {
        "task_id": task_id, "origin": "historical_or_external", "current_request_id": REQUEST,
    }
    return tools


def _read_and_hand_back(limit, outputs, *, mode, reads=None):
    """Read each (task, offset) through the real tool and compaction, then build the handback evidence."""
    config = {"mode": mode, **({} if limit is None else {"task_output_limit": limit})}
    kwargs = build_model_kwargs(_request(config))
    model = SimpleNamespace(**kwargs, _supervised_task_output_evidence=lambda _: [])
    tools = _reader(kwargs.get("task_output_limit", -1), outputs)
    middleware = _ToolResultCompactionMiddleware(model)
    [tool] = tools.get_tools([TOOL])
    messages, payloads = [], []
    for task_id, offset in reads or [(task_id, 0) for task_id in outputs]:
        args = {"task_id": task_id, **({"offset": offset} if offset else {})}
        call = {"id": f"read-{task_id}-{offset}", "name": TOOL, "args": args}
        output = asyncio.run(tool.ainvoke(args))
        result = middleware._compact_result(
            SimpleNamespace(tool_call=call), ToolMessage(content=output, tool_call_id=call["id"], name=TOOL))
        payloads.append(json.loads(result.content))
        messages.extend((AIMessage(content="", tool_calls=[call]), result))
    records = _handoff_task_output_evidence(
        model, messages, request_id=REQUEST, supervised=mode == "supervised")
    return tools, payloads, records


def _carried(records):
    return sum(len(excerpt) for record in records for excerpt in record["response_text_excerpts"])


@pytest.mark.parametrize("mode,limit,expected_total", [
    # The handback's total is never below the mode's default total (12,000 in conversation and auto, 32,000 in
    # supervised); a larger per-task limit raises it to twice that limit.
    ("supervised", 6000, 32000),
    ("supervised", 20000, 40000),
    ("conversation", 6000, 12000),
    ("conversation", 20000, 40000),
    ("auto", 6000, 12000),
])
def test_a_custom_limit_never_lowers_the_modes_handback_total(mode, limit, expected_total):
    outputs = {task_id: f"task-{task_id}:" + "x" * (limit + 500) for task_id in range(101, 109)}
    _, _, records = _read_and_hand_back(limit, outputs, mode=mode)
    assert all(len(record["response_text_excerpts"][0]) <= limit for record in records)
    assert _carried(records) == expected_total
    assert records[-1]["truncated"] is True


# ── The setting as Mythic's channel dialog sends it ─────────────────────────────────────────────────────────

INVALID = ("Task Output Limit must be -1 (default), 0 (full output, in pages) or a whole number from 1 to 96,000 "
           "characters.")


# The shapes the deployed Mythic (4.0.16) sends, read from its dialog and dispatch code: the dialog sends any
# integer typed as a JSON integer (6000.0 arrives as 6000), a non-integer as a float, and nothing at all when
# the field is blank, the channel was made through the API, or it was saved before the setting existed.
@pytest.mark.parametrize("config,expected", [
    ({}, None),
    ({"task_output_limit": -1}, None),
    ({"task_output_limit": 0}, 0),
    ({"task_output_limit": 1}, 1),
    ({"task_output_limit": 6000}, 6000),
    ({"task_output_limit": 96000}, 96000),
])
def test_every_valid_value_mythic_sends_parses(config, expected):
    kwargs = build_model_kwargs(_request(config))
    assert kwargs.get("task_output_limit") == expected
    if expected is None:
        # The default adds nothing, so an existing channel's settings (and saved session) are unchanged.
        assert "task_output_limit" not in kwargs
        assert kwargs == build_model_kwargs(_request({}))


@pytest.mark.parametrize("value", [6000.5, 96001, -2, "6000 characters"])
def test_an_invalid_value_names_the_setting_and_its_range(value):
    with pytest.raises(ValueError) as raised:
        build_model_kwargs(_request({"task_output_limit": value}))
    assert str(raised.value) == INVALID


# ── What the operator sees, through the real chat handler (provider replies are synthetic) ─────────────────

from sage_chat import service as chat_service  # noqa: E402
from sage_chat import session as chat_session  # noqa: E402
from sage_chat.session import load_channel_session_record  # noqa: E402
from tests.openai_responses_harness import (  # noqa: E402
    CHANNEL, CYBER_RESPONSES, OPERATION, Process, ProviderWire, install_wire, request, route_config, text_item,
)

def _route(**extra):
    return route_config(**CYBER_RESPONSES, **extra)


ANSWER = "An API endpoint is the URL a client calls to reach one service operation."
_PROCESSES: list[Process] = []


@pytest.fixture
def chat_process():
    asyncio.run(chat_session.remove_session(str(CHANNEL)))

    def make() -> Process:
        process = Process()
        _PROCESSES.append(process)
        return process

    yield make

    async def close():
        await chat_session.remove_session(str(CHANNEL))
        for process in _PROCESSES:
            await process.close()

    asyncio.run(close())
    _PROCESSES.clear()
    chat_service._CHANNEL_TURN_LOCKS.clear()


def _terminal(chat, since=0):
    [terminal] = [e for e in chat.emissions[since:] if e in chat.terminal_emissions]
    return terminal


def test_an_invalid_first_value_is_the_requests_error_and_is_corrected_in_place(monkeypatch, chat_process):
    wire = ProviderWire([[text_item(ANSWER, 1)]])
    install_wire(monkeypatch, wire)

    async def scenario():
        process = chat_process()
        await process.chat.chat(request("What is an API endpoint?", 1, _route(task_output_limit=6000.5)))
        failed = _terminal(process.chat)
        after_failure = await load_channel_session_record(OPERATION, CHANNEL)
        mark = len(process.chat.emissions)
        await process.chat.chat(request("What is an API endpoint?", 2, _route(task_output_limit=6000)))
        return process, failed, after_failure, mark

    process, failed, after_failure, mark = asyncio.run(scenario())
    assert failed["kind"] == "error" and failed["error"] == INVALID
    assert after_failure is None  # nothing was saved for the channel
    assert _terminal(process.chat, mark)["kind"] == "complete"
    assert len(wire.requests) == 1  # the invalid request made no provider call
    assert process.models[-1].task_output_limit == 6000


def test_an_invalid_value_leaves_an_existing_conversation_as_it_was(monkeypatch, chat_process):
    wire = ProviderWire([[text_item(ANSWER, 1)], [text_item(ANSWER, 2)]])
    install_wire(monkeypatch, wire)

    async def scenario():
        process = chat_process()
        await process.chat.chat(request("What is an API endpoint?", 1, _route()))
        before = await load_channel_session_record(OPERATION, CHANNEL)
        mark = len(process.chat.emissions)
        await process.chat.chat(request("And again?", 2, _route(task_output_limit=96001)))
        failed = _terminal(process.chat, mark)
        after_failure = await load_channel_session_record(OPERATION, CHANNEL)
        mark = len(process.chat.emissions)
        await process.chat.chat(request("And again?", 3, _route()))
        return process, before, failed, after_failure, mark, await load_channel_session_record(OPERATION, CHANNEL)

    process, before, failed, after_failure, mark, after = asyncio.run(scenario())
    assert failed["kind"] == "error" and failed["error"] == INVALID
    assert after_failure == before
    assert _terminal(process.chat, mark)["kind"] == "complete"
    assert after["thread_id"] == before["thread_id"]
    assert len(process.models) == 1


def test_a_channel_from_before_the_setting_keeps_its_session_when_the_dialog_saves_the_default(
        monkeypatch, chat_process):
    """Mythic never adds the new key to a stored channel; saving its Edit dialog later writes -1."""
    wire = ProviderWire([[text_item(ANSWER, 1)], [text_item(ANSWER, 2)]])
    install_wire(monkeypatch, wire)

    async def scenario():
        process = chat_process()
        await process.chat.chat(request("What is an API endpoint?", 1, _route()))
        before = await load_channel_session_record(OPERATION, CHANNEL)
        mark = len(process.chat.emissions)
        await process.chat.chat(request("And again?", 2, _route(task_output_limit=-1)))
        return process, before, mark, await load_channel_session_record(OPERATION, CHANNEL)

    process, before, mark, after = asyncio.run(scenario())
    assert _terminal(process.chat, mark)["kind"] == "complete"
    assert after["thread_id"] == before["thread_id"]
    assert after["config_signature"] == before["config_signature"]
    assert len(process.models) == 1


@pytest.mark.parametrize("changed", [{"task_output_limit": 6000}, {"max_steps": 50}])
def test_changing_the_limit_replaces_the_session_as_changing_max_steps_does(monkeypatch, chat_process, changed):
    wire = ProviderWire([[text_item(ANSWER, 1)], [text_item(ANSWER, 2)]])
    install_wire(monkeypatch, wire)

    async def scenario():
        process = chat_process()
        await process.chat.chat(request("What is an API endpoint?", 1, _route()))
        mark = len(process.chat.emissions)
        await process.chat.chat(request("And again?", 2, _route(**changed)))
        return process, mark, await load_channel_session_record(OPERATION, CHANNEL)

    process, mark, record = asyncio.run(scenario())
    replaced = _terminal(process.chat, mark)
    assert "Sage replaced this channel's session" in str(replaced.get("content") or "")
    assert "Start a new Sage chat" in str(replaced.get("content") or "")
    assert record["status"] == "retired"
