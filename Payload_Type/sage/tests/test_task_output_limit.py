"""Task Output Limit through the real exact-task reader, its compaction and the Supervisor's handback.

Task rows stand in for Mythic's API response (the reader's own row fetch is replaced); everything after it is
Sage's production code. Tests that script the model prove Sage's handling of those tool calls, not that a live
model pages: the live check covers that.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ai.langgraph.model import _handoff_task_output_evidence, _ToolResultCompactionMiddleware
from ai.langgraph.mythic_tools import MythicTools
from ai.langgraph.task_output import TASK_OUTPUT_PAGE_CHARS
from langchain_core.messages import AIMessage, ToolMessage
from mythic_container.ChatBase import ChatRequest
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
        # The decoded shape of the reader's Mythic query: one response row with its task's identity.
        return [{"id": task_id * 10, "timestamp": "2026-01-01T00:00:01Z", "response_text": outputs[task_id],
                 "task": {"id": task_id + 1000, "operation_id": 1, "display_id": task_id, "status": "success",
                          "completed": True, "agent_task_id": f"agent-task-{task_id}", "command_name": "shell",
                          "timestamp": "2026-01-01T00:00:00Z", "callback": {"display_id": 7}}}], False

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


# ── A failure phrase in a successful task's output, through the real reader ──────────────────────────────────
# The reader clamps a repeated read of a task whose output looks like a failure, to stop a model refilling its
# context with a failed task. A successful listing can carry such a phrase as data; full-output mode must still
# serve the next page, and a repeat of the same read must still be clamped.
PHRASE_TASK = 31
PHRASE_MARKER = "MARKER: past-the-error"
PHRASE_OUTPUT = ("a" * 50_000 + "\nUnexpected error while reading one entry\n" + "a" * 50_000 + "\n" + PHRASE_MARKER
                 + "\n" + "b" * 10_000)


def _phrase_read(tools, offset=0):
    return json.loads(asyncio.run(tools._read_task_output(PHRASE_TASK, offset=offset)))


def test_full_mode_serves_the_next_page_of_a_task_whose_output_has_a_failure_phrase():
    tools = _reader(0, {PHRASE_TASK: PHRASE_OUTPUT})
    first = _phrase_read(tools)
    assert first["output_page"]["next_offset"] == TASK_OUTPUT_PAGE_CHARS
    second = _phrase_read(tools, first["output_page"]["next_offset"])
    assert second["output_page"]["offset"] == TASK_OUTPUT_PAGE_CHARS
    assert PHRASE_MARKER in second["task_output"][0]["response_text"]


@pytest.mark.parametrize("limit,offset", [(0, 0), (0, TASK_OUTPUT_PAGE_CHARS), (6000, 0), (-1, 0)])
def test_a_repeated_read_of_the_same_page_is_still_clamped(limit, offset):
    tools = _reader(limit, {PHRASE_TASK: PHRASE_OUTPUT})
    _phrase_read(tools, offset)
    repeated = _phrase_read(tools, offset)
    assert str(repeated["task_output"]).startswith(f"STOP RE-READING — task {PHRASE_TASK} FAILED")


# ── What the operator sees, through the real chat handler (provider replies are synthetic) ─────────────────

from sage_chat import service as chat_service  # noqa: E402
from sage_chat import session as chat_session  # noqa: E402
from sage_chat.session import load_channel_session_record  # noqa: E402
from tests.openai_responses_harness import (  # noqa: E402
    CHANNEL,
    CYBER_RESPONSES,
    OPERATION,
    Process,
    ProviderWire,
    install_wire,
    request,
    route_config,
    text_item,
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


# ── Both handback paths to the Supervisor, through the real graph (the model is scripted: wiring only) ──────

from unittest.mock import MagicMock  # noqa: E402

from ai.langgraph.model import Model  # noqa: E402
from ai.langgraph.request_contract import build_request_contract  # noqa: E402
from langchain_core.messages import HumanMessage  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from tests.test_scripted_handoff import _handoff_call, _ScriptedModel, drive_request  # noqa: E402

TASK = 29
RECURSION_LIMIT = 40  # two reads and a handback through the real middleware stack
MARKER = "MARKER: 7f3c-late-page"
# 120,000 characters with the marker past the first 96,000-character page and 5,000 characters after it.
LONG_OUTPUT = "a" * 100_000 + MARKER + "\n" + "b" * (120_000 - 100_001 - len(MARKER))


def _read(offset=None):
    args = {"task_id": TASK, **({} if offset is None else {"offset": offset})}
    return AIMessage(content="", tool_calls=[{
        "name": TOOL, "args": args, "id": f"read-{TASK}-{offset or 0}", "type": "tool_call"}])


def _handback_tool_call():
    return AIMessage(content="", tool_calls=[{
        "name": "handback_to_supervisor", "args": {
            "reason": "Task output reviewed", "summary": "Task 29's output was read.",
            "outcome": "complete", "next_owner": "",
        }, "id": "handback-1", "type": "tool_call"}])


def _graph_run(mode, limit, output, reads, *, via_tool):
    """One request: the Supervisor hands to the Mythic Operator, which reads task 29 and returns.

    `via_tool` returns through the Operator's `handback_to_supervisor` tool; otherwise through its plain final
    answer (the worker-return copy). Returns the Model, the request's final state and the reader tools offered.
    """
    worker_return = _handback_tool_call() if via_tool else AIMessage(content="Task 29's output was read.")
    script = [_handoff_call(), *[_read(offset) for offset in reads], worker_return, AIMessage(content="Done.")]
    offered = []

    async def emit(_text):
        return True

    async def run():
        kwargs = build_model_kwargs(_request({"mode": mode, **({} if limit is None else
                                                               {"task_output_limit": limit})}))
        model = Model(
            provider="openai", model="gpt-4o-mini", system_prompt="task output limit graph test",
            config={"configurable": {"api_key": "sk-not-a-real-key", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
            task_id=0, agent_task_id="task-output-limit", mode=mode, channel_id=1, response_emitter=emit,
            **({"task_output_limit": kwargs["task_output_limit"]} if "task_output_limit" in kwargs else {}),
        )
        reader = _reader(model.task_output_limit, {TASK: output})
        mythic = MagicMock()
        mythic.get_payload_names = AsyncMock(return_value=[])
        mythic._engagement_hops, mythic._engagement_graph_facts = [], []
        mythic._ledger_view = lambda: SimpleNamespace(hops=[], graph_facts=[], corrected_hops=[], snapshot=None)

        def get_tools(names):
            tools = reader.get_tools([name for name in names if name == TOOL])
            offered.extend(tools)
            return tools

        mythic.get_tools.side_effect = get_tools
        model.mythic_client = mythic
        model._payload_names = []
        model.memory = InMemorySaver()
        model._get_base_chat_model = lambda *a, **k: _ScriptedModel(messages=iter(script))
        model.install_request_contract(build_request_contract(
            request_id=REQUEST, channel_id="1", operation_id="operation-1", mode=mode, goal=None))
        model._rebuild_graph()
        operator = HumanMessage(content="Read the complete output of task 29.",
                                additional_kwargs={"_request_id": REQUEST, "_operator_input": True})
        model.state["messages"] = [operator]
        model.state["supervisor_messages"].append(operator)
        config = model._graph_run_config("task-output-limit-thread")
        config["recursion_limit"] = RECURSION_LIMIT
        return model, await drive_request(model, model.state, config)

    model, values = asyncio.run(run())
    return model, values, offered


def _supervisor_evidence(values):
    [message] = [m for m in values["supervisor_messages"]
                 if isinstance(m, AIMessage) and m.additional_kwargs.get("_worker_task_evidence")]
    assert message.name == "Mythic_Operator"
    return json.loads(message.content.splitlines()[-2])


def _operator_reads(values):
    return [json.loads(m.content) for m in values["mythic_operator_messages"]
            if isinstance(m, ToolMessage) and m.name == TOOL]


PATHS = pytest.mark.parametrize("via_tool", [False, True], ids=["worker-return", "handback-tool"])
LANES = pytest.mark.parametrize("mode", ["conversation", "supervised"])


@PATHS
@LANES
def test_default_keeps_todays_reader_and_handback(mode, via_tool):
    output = "row\n" + "x" * 9996  # under the reader's 24,000-character compaction
    _, values, offered = _graph_run(mode, None, output, [None], via_tool=via_tool)
    assert {tool.name: set(tool.args) for tool in offered} == {TOOL: {"task_id"}}
    [read] = _operator_reads(values)
    assert set(read) == {"provenance", "task_output"}
    [record] = _supervisor_evidence(values)
    expected = output[:4096] if mode == "conversation" else output
    assert record["response_text_excerpts"] == [expected]
    assert record["truncated"] is (mode == "conversation")
    assert "output_page" not in record


@PATHS
@LANES
def test_a_custom_limit_bounds_the_operators_read_and_the_handback(mode, via_tool):
    output = "row\n" + "x" * 9996
    _, values, offered = _graph_run(mode, 6000, output, [None], via_tool=via_tool)
    assert {tool.name: set(tool.args) for tool in offered} == {TOOL: {"task_id"}}
    [read] = _operator_reads(values)
    assert read["output_page"]["characters_returned"] == 6000 and read["output_page"]["next_offset"] is None
    [record] = _supervisor_evidence(values)
    assert record["response_text_excerpts"] == [output[:6000]]
    assert record["truncated"] is True


@PATHS
@LANES
def test_full_mode_pages_reach_the_supervisor_with_the_late_marker(mode, via_tool):
    _, values, offered = _graph_run(mode, 0, LONG_OUTPUT, [None, TASK_OUTPUT_PAGE_CHARS], via_tool=via_tool)
    assert {tool.name: set(tool.args) for tool in offered} == {TOOL: {"task_id", "offset"}}
    first, second = _operator_reads(values)
    assert first["output_page"]["next_offset"] == TASK_OUTPUT_PAGE_CHARS
    assert MARKER not in json.dumps(first) and MARKER in second["task_output"][0]["response_text"]
    records = _supervisor_evidence(values)
    assert [record["output_page"]["offset"] for record in records] == [0, TASK_OUTPUT_PAGE_CHARS]
    assert "".join(excerpt for record in records for excerpt in record["response_text_excerpts"]) == LONG_OUTPUT
    assert any(MARKER in excerpt for excerpt in records[1]["response_text_excerpts"])


def test_full_mode_read_past_the_end_hands_back_nothing_for_it():
    _, values, _ = _graph_run("conversation", 0, LONG_OUTPUT, [None, 200_000], via_tool=False)
    _, past_end = _operator_reads(values)
    assert past_end["task_output"] == [] and past_end["output_page"]["characters_returned"] == 0
    assert [record["output_page"]["offset"] for record in _supervisor_evidence(values)] == [0]


# ── Report collection keeps a task's first page only ─────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["conversation", "supervised"])
def test_report_collection_retains_only_the_first_page(mode):
    model, values, _ = _graph_run(mode, 0, LONG_OUTPUT, [None, TASK_OUTPUT_PAGE_CHARS], via_tool=False)
    # The capture callback tags each read with the request's collection identity during a native turn; this
    # graph run has no native turn, so the tags are applied here exactly as that callback applies them.
    for message in values["mythic_operator_messages"]:
        if isinstance(message, ToolMessage) and message.name == TOOL:
            message.additional_kwargs["_task_output_collection_request_id"] = REQUEST
    model.operation_id = 1
    [record] = model.native_report_collection(values, REQUEST)
    assert record["task_id"] == TASK and record["output_page"]["offset"] == 0
    # A continuation page is the same source read further, not a contradicting re-read.
    assert "source_metadata_conflict" not in record
    assert all(MARKER not in excerpt for excerpt in record["response_text_excerpts"])
