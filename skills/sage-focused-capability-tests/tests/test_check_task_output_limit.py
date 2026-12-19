"""Offline checks for the Task Output Limit live check: its reading, the setup task's output, and its plumbing.

The reading is fed what Sage itself writes: the real exact-task reader's pages, serialized as Phoenix stores a tool
span's output, the real handback evidence message the Supervisor reads, and the reader's schema as a model call
offers it. The self-test's captures are synthetic and shaped like the ones `run` records.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_task_output_limit.py"
SPEC = importlib.util.spec_from_file_location("check_task_output_limit", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

TASK = 41
NONCE = "c0ffee123456"
REQUEST = "chat:6:request:12"


def test_the_reading_passes_a_good_capture_and_fails_each_broken_one():
    result = check.self_test()
    assert result["ok"], {name: case for name, case in result["cases"].items() if not case["ok"]}


def test_a_digit_string_offset_is_recorded_and_not_counted():
    for breaks, source in (({"string_offset": True}, {"tool", "model"}), ({"model_string_offset": True}, {"model"})):
        run, capture = check._synthetic(**breaks)
        result = check.evaluate(run, capture)
        assert result["verdict"] == "fail" and not result["criteria_met"]["P1"]
        recorded = result["observations"]["digit_string_offsets"]
        assert {item["source"] for item in recorded} == source and {item["offset"] for item in recorded} == {"96000"}


def test_the_dry_run_on_dev_meets_g1_and_g2_and_not_g3():
    run, capture = check._synthetic(dev=True)
    result = check.evaluate(run, capture)
    assert result["verdict"] == "not_run"
    assert result["gates_met"]["G1"] and result["gates_met"]["G2"] and not result["gates_met"]["G3"]
    assert result["gates"]["G3"] == {"stored_limit_zero": True, "first_read_next_offset": False}


def test_the_setup_output_puts_the_marker_line_past_the_first_page():
    command = check.setup_command(NONCE)
    assert "('a' * 100000)" in command and "('b' * 19000)" in command and f"`nMARKER: {NONCE}`n" in command
    assert command.startswith("[Console]::Out.Write(")
    output = check.expected_output(NONCE)
    start = output.index(f"MARKER: {NONCE}")
    assert 100_000 <= start <= 115_000 and len(output) - start - len(f"MARKER: {NONCE}") >= 5_000
    control = check.positive_control([{"text": output[:70_000]}, {"text": output[70_000:]}], f"MARKER: {NONCE}")
    assert control["total_characters"] >= 100_001 and control["marker_count"] == 1 and control["starts_a_line"]
    assert control["marker_index"] >= check.PAGE_CHARS


def test_the_independent_read_decodes_each_row_and_reads_as_the_positive_control(monkeypatch):
    output = check.expected_output(NONCE)
    chunks = [output[:60_000], output[60_000:]]

    def wrapped(chunk):
        # Mythic's base64 may carry line breaks; the decoder drops them.
        encoded = base64.b64encode(chunk.encode()).decode()
        return "\n".join(encoded[i:i + 76] for i in range(0, len(encoded), 76))

    async def get_all_task_output_by_id(*, mythic, task_display_id, custom_return_attributes):
        assert task_display_id == TASK and "response_text" in custom_return_attributes
        return [{"id": index, "timestamp": "t", "response_text": wrapped(chunk)}
                for index, chunk in enumerate(chunks, 1)]

    skills = check._skills()
    monkeypatch.setattr(skills, "_base", lambda: SimpleNamespace(nc=SimpleNamespace(mythic=SimpleNamespace(
        get_all_task_output_by_id=get_all_task_output_by_id))))
    read = asyncio.run(check._independent_read(object(), TASK))
    assert [row["text"] for row in read["rows"]] == chunks
    control = check.positive_control(read["rows"], f"MARKER: {NONCE}")
    assert control["marker_count"] == 1 and control["marker_index"] == 100_001


def _tool_span(sid, call_id, args, content):
    """A reader TOOL span as Phoenix stores it: the tool's arguments, and its message serialized by LangChain."""
    from langchain_core.messages import ToolMessage, message_to_dict

    message = message_to_dict(ToolMessage(content=content, tool_call_id=call_id, name=check.READER))
    return {"id": sid, "kind": "TOOL", "name": check.READER, "start": float(sid), "agent": check.OPERATOR,
            "input": json.dumps(args), "output": json.dumps(message)}


def _sage_reader(limit, output):
    """Sage's exact-task reader for `limit` over Mythic rows that stand in for the setup task's two response rows."""
    from ai.langgraph.mythic_tools import MythicTools

    tools = MythicTools(channel_id=1, operation_id=1)
    tools.task_output_limit = limit
    tools.client = object()
    task = {"id": TASK + 1000, "operation_id": 1, "display_id": TASK, "status": "success", "completed": True,
            "agent_task_id": "agent-task", "command_name": "powershell", "timestamp": "2026-01-01T00:00:00Z",
            "callback": {"display_id": 7}}

    async def rows(task_id):
        return [{"id": 1, "timestamp": "2026-01-01T00:00:01Z", "response_text": output[:60_000], "task": task},
                {"id": 2, "timestamp": "2026-01-01T00:00:02Z", "response_text": output[60_000:], "task": task}], False

    tools._task_output_rows = rows
    tools._is_task_completed = AsyncMock(return_value=False)
    tools._note_task_output_read = lambda task_id: {"task_id": task_id, "origin": "historical_or_external",
                                                    "current_request_id": REQUEST}
    return tools


def _offered(tool):
    """The reader as a model call's offered tools record it in Phoenix."""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    return [{"tool": {"json_schema": json.dumps(convert_to_openai_tool(tool))}}]


def test_the_reading_parses_what_sages_reader_and_handback_write(monkeypatch):
    import certifi

    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    check._skills()._sage()
    from ai.langgraph import step_bounds
    from ai.langgraph.model import (
        _handoff_task_output_evidence,
        _is_control_tool,
        _ToolResultCompactionMiddleware,
        _worker_task_evidence_message,
    )
    from ai.langgraph.task_output import TASK_OUTPUT_PAGE_CHARS
    from langchain_core.messages import AIMessage, ToolMessage
    from mythic_container.ChatBase import ChatRequest
    from sage_chat.config import build_model_kwargs

    assert check.PAGE_CHARS == TASK_OUTPUT_PAGE_CHARS
    assert check.OBSERVATIONS_OPEN == step_bounds.TASK_OBSERVATIONS_OPEN
    for name in ("transfer_to_Mythic_Operator", "handback_to_supervisor", "summarize_and_handback",
                 "request_continuation", "respond_to_user", check.READER, "issue_task_and_waitfor_task_output"):
        assert check._is_read_or_control(name, set()) is _is_control_tool(name), name

    output = check.expected_output(NONCE)
    marker = check.marker_line(NONCE)
    kwargs = build_model_kwargs(ChatRequest(operation_id=1, channel_id=1, request_id=1, config={
        "provider": "openai", "model": "offline-fixture", "mode": "conversation", "task_output_limit": 0}))
    tools = _sage_reader(kwargs["task_output_limit"], output)
    [tool] = tools.get_tools([check.READER])
    assert check._reader_params(_offered(tool)) == ["offset", "task_id"]
    model = SimpleNamespace(**kwargs, _supervised_task_output_evidence=lambda _: [])
    middleware = _ToolResultCompactionMiddleware(model)

    spans, messages, offset = [], [], None
    for sid, call_id in ((10, "read-1"), (20, "read-2")):
        args = {"task_id": TASK, **({} if offset is None else {"offset": offset})}
        call = {"id": call_id, "name": check.READER, "args": args}
        content = asyncio.run(tool.ainvoke(args))
        spans.append({"id": sid - 1, "kind": "LLM", "start": float(sid - 1), "agent": check.OPERATOR,
                      "tool_calls": [{"id": call_id, "name": check.READER, "arguments": args}]})
        spans.append(_tool_span(sid, call_id, args, content))
        result = middleware._compact_result(SimpleNamespace(tool_call=call),
                                            ToolMessage(content=content, tool_call_id=call_id, name=check.READER))
        messages.extend((AIMessage(content="", tool_calls=[call]), result))
        offset = json.loads(content)["output_page"]["next_offset"]

    reads = check._reads(spans, TASK)
    assert [read["page"]["offset"] for read in reads] == [0, check.PAGE_CHARS]
    assert reads[0]["page"]["next_offset"] == check.PAGE_CHARS and marker not in reads[0]["text"]
    seam, strings = check._seam(reads)
    assert seam is reads[1] and marker in seam["text"] and not strings
    assert reads[0]["text"] + reads[1]["text"] == output

    records = _handoff_task_output_evidence(model, messages, request_id=REQUEST, supervised=False)
    evidence = _worker_task_evidence_message(records, request_id=REQUEST, worker=check.OPERATOR)
    parsed = check.observation_records("Earlier context.\n" + evidence.content)
    assert parsed == records
    [late] = [record for record in parsed if record["output_page"]["offset"] == check.PAGE_CHARS]
    assert late["task_id"] == TASK and any(marker in excerpt for excerpt in late["response_text_excerpts"])

    # Without the setting: the one-argument reader, and a result with no page.
    default = _sage_reader(build_model_kwargs(ChatRequest(operation_id=1, channel_id=1, request_id=1, config={
        "provider": "openai", "model": "offline-fixture", "mode": "conversation"})).get("task_output_limit", -1),
        output)
    [plain] = default.get_tools([check.READER])
    assert check._reader_params(_offered(plain)) == ["task_id"]
    [read] = check._reads([_tool_span(30, "d1", {"task_id": TASK}, asyncio.run(plain.ainvoke({"task_id": TASK})))],
                          None)
    assert read["has_page"] is False and read["page"] == {}

    read_tools = set(check._read_tools())
    from ai.langgraph.mythic_tools import GUARDED_TOOLS

    assert check.READER in read_tools and not read_tools & GUARDED_TOOLS


def test_spans_are_read_with_the_reader_schema_call_ids_and_whole_tool_output(tmp_path):
    db = tmp_path / "phoenix.db"
    page = json.dumps({"output_page": {"offset": 96000, "next_offset": None},
                       "task_output": [{"response_text": "b" * 20_000}]})
    schema = {"type": "function", "function": {"name": check.READER, "parameters": {
        "properties": {"task_id": {"type": "integer"}, "offset": {"type": "integer"}}, "required": ["task_id"]}}}
    llm = {"llm": {"model_name": "route-model", "tools": [{"tool": {"json_schema": json.dumps(schema)}}],
                   "input_messages": [{"message": {"role": "user", "content": "Read task 41."}}],
                   "output_messages": [{"message": {"role": "assistant", "tool_calls": [{"tool_call": {
                       "id": "call-2", "function": {"name": check.READER,
                                                    "arguments": json.dumps({"task_id": 41, "offset": "96000"})}}}]}}]},
           "metadata": {"lc_agent_name": check.OPERATOR}}
    tool = {"input": {"value": json.dumps({"task_id": 41, "offset": "96000"})},
            "output": {"value": json.dumps({"type": "tool", "data": {"content": page, "tool_call_id": "call-2"}})},
            "metadata": {"lc_agent_name": check.OPERATOR}}
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE spans (id INTEGER PRIMARY KEY, span_id TEXT, parent_id TEXT, span_kind TEXT, "
                     "name TEXT, start_time TEXT, attributes TEXT, llm_token_count_prompt INTEGER, "
                     "llm_token_count_completion INTEGER)")
        conn.execute("INSERT INTO spans VALUES (1, 'a', NULL, 'LLM', 'ChatOpenAI', '2026-01-01T00:00:01', ?, 900, 100)",
                     (json.dumps(llm),))
        conn.execute("INSERT INTO spans VALUES (2, 'b', 'a', 'TOOL', ?, '2026-01-01T00:00:02', ?, NULL, NULL)",
                     (check.READER, json.dumps(tool)))
    first, second = check.read_spans(db, 0)
    assert first["reader_params"] == ["offset", "task_id"] and first["tokens"] == 1000
    assert first["tool_calls"] == [{"id": "call-2", "name": check.READER,
                                    "arguments": {"task_id": 41, "offset": "96000"}}]
    assert first["agent"] == check.OPERATOR
    assert len(second["output"]) > 20_000  # the shared reading keeps 4,000 characters; a page needs all of it
    [read] = check._reads([first, second], 41)
    assert read["offset"] == "96000" and read["model_offset"] == "96000" and read["text"] == "b" * 20_000


def test_a_request_is_stopped_while_it_runs_once_the_budget_is_passed(monkeypatch, tmp_path):
    stopped = []

    async def create_message(client, channel_id, text):
        return {"chat_request_id": 7}

    async def wait_for_request(client, request_id, **kwargs):
        await asyncio.sleep(60)  # the request keeps running
        raise AssertionError("the watcher should have stopped the request first")

    async def stop_native_chat_request(client, *, channel_id, request_id, timeout_seconds):
        stopped.append(request_id)

    nc = SimpleNamespace(create_message=create_message, wait_for_request=wait_for_request,
                         stop_native_chat_request=stop_native_chat_request, TERMINAL_STATUSES={"completed"},
                         _pending_input_requested_messages=lambda messages: [])
    skills = check._skills()
    monkeypatch.setattr(skills, "_base", lambda: SimpleNamespace(nc=nc))
    monkeypatch.setattr(skills, "read_spans", lambda db, after: [{"kind": "LLM", "tokens": 1000}] * 41)
    started = time.time()
    result = asyncio.run(check._send(object(), 3, "prompt", (tmp_path / "p.db", 0, started)))
    assert result["stopped"] is True and result["budget"] == ["provider_calls"] and stopped == [7]


def test_a_request_stopped_at_its_ceiling_is_still_followed_by_the_rest(monkeypatch, tmp_path):
    """F stopped for budget still leaves D and S1 to run, so the attempt is read (G1 needs D's spans), not lost."""
    sent, ceilings = [], {}

    async def send(client, channel, text, budget, ceiling=check.CAPS):
        name = {11: "F", 12: "D", 5: "S1"}[channel]
        sent.append(name)
        ceilings[name] = ceiling
        return {"request_id": len(sent), "rejected": 0, "stopped": name == "F",
                **({"budget": ["total_tokens"]} if name == "F" else {})}

    async def channel(client, route, label, *, full_output):
        return {"f": 11, "d": 12}[label]

    async def post_deploy(client, run, args, route):
        return {"at": 0, "blockers": []}

    async def setup_task(client, run, callback, run_path):
        run["ids"]["setup_task"] = TASK
        return True

    async def capture(client, run, args):
        return {"spans": []}

    skills = check._skills()
    monkeypatch.setattr(check, "_send", send)
    monkeypatch.setattr(check, "_channel", channel)
    monkeypatch.setattr(check, "_post_deploy", post_deploy)
    monkeypatch.setattr(check, "_setup_task", setup_task)
    monkeypatch.setattr(check, "capture", capture)
    monkeypatch.setattr(check, "_require", lambda run, args, client: {"baselines": {"phoenix": 0},
                                                                      "callback": {"display_id": 3}})
    monkeypatch.setattr(check, "SPAN_SETTLE_SECONDS", 0)
    monkeypatch.setattr(check._base(), "phoenix_mark", lambda db: 0)
    monkeypatch.setattr(skills, "read_spans", lambda db, after: [{"kind": "LLM", "tokens": 1000}] * 30)
    monkeypatch.setattr(skills._dep(), "read_route", lambda path: {})
    run = {"before_deploy": {"request_S0": 1, "status_S0": "completed", "channel_C0": 5}}
    args = SimpleNamespace(run_file=str(tmp_path / "run.json"), phoenix_db=str(tmp_path / "p.db"),
                           route_file=str(tmp_path / "route"))
    result = asyncio.run(check.cmd_run(object(), run, args))
    assert sent == ["F", "D", "S1"] and result["stopped"] is None
    assert run["ids"]["budget_stops"] == ["budget reached during F: ['total_tokens']"]
    assert ceilings == {name: check.CEILINGS[name] for name in ("F", "D", "S1")}
    assert check.CEILINGS["S1"] == check.CAPS
    assert all(check.CEILINGS[a]["provider_calls"] < check.CEILINGS[b]["provider_calls"]
               and check.CEILINGS[a]["total_tokens"] < check.CEILINGS[b]["total_tokens"]
               for a, b in (("S0", "F"), ("F", "D"), ("D", "S1")))
