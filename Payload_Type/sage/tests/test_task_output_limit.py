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
