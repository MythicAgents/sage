"""Exercise channel configuration through the exact-task reader and handoff."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage, ToolMessage
from mythic_container.ChatBase import ChatRequest
import pytest

from ai.langgraph.model import _handoff_task_output_evidence, _ToolResultCompactionMiddleware
from ai.langgraph.mythic_tools import MythicTools
from ai.langgraph.task_output import TASK_OUTPUT_PAGE_CHARS
from sage_chat.config import build_model_kwargs
from sage_chat.models import SAGE_MODELS


TOOL = "get_all_task_output_by_task_id"
REQUEST = "chat:1:request:1"


def request(config):
    return ChatRequest(
        operation_id=1, channel_id=1, request_id=1,
        config={"provider": "openai", "model": "offline-fixture", **config},
    )


def test_gui_declares_limit_for_sage_and_preserves_existing_channel_defaults():
    sage, watcher = SAGE_MODELS
    option = next(item for item in sage.Metadata.ConfigurationOptions if item.Name == "task_output_limit")
    assert option.DefaultValue == -1
    assert "4,096 in Conversation and Autonomous" in option.Description
    assert "24,000 in Supervised" in option.Description
    assert not any(item.Name == option.Name for item in watcher.Metadata.ConfigurationOptions)
    assert "task_output_limit" not in build_model_kwargs(request({}))
    assert "task_output_limit" not in build_model_kwargs(request({"task_output_limit": -1}))
    with pytest.raises(ValueError, match="Task output limit"):
        build_model_kwargs(request({"task_output_limit": -2}))


def read_and_hand_back(limit, text, offsets=(0,), supervised=False):
    config = {"task_output_limit": limit, "mode": "supervised" if supervised else "conversation"}
    kwargs = build_model_kwargs(request(config))
    model = SimpleNamespace(**kwargs, _supervised_task_output_evidence=lambda _: [])
    tools = MythicTools(channel_id=1, operation_id=1)
    tools.task_output_limit = kwargs.get("task_output_limit", -1)
    tools.client = object()
    tools._task_output_rows = AsyncMock(return_value=([{"id": 1, "response_text": text}], False))
    tools._is_task_completed = AsyncMock(return_value=False)
    tools._note_task_output_read = lambda task_id: {
        "task_id": task_id, "origin": "historical_or_external", "current_request_id": REQUEST,
    }
    middleware = _ToolResultCompactionMiddleware(model)
    tool = tools.get_tools([TOOL])[0]
    assert ("offset" in tool.args) is (limit == 0)
    messages, payloads = [], []
    for offset in offsets:
        args = {"task_id": 29, **({"offset": offset} if limit == 0 else {})}
        call = {"id": f"read-{offset}", "name": TOOL, "args": args}
        output = asyncio.run(tool.ainvoke(args))
        result = middleware._compact_result(
            SimpleNamespace(tool_call=call),
            ToolMessage(content=output, tool_call_id=call["id"], name=TOOL),
        )
        payloads.append(json.loads(result.content))
        messages.extend((AIMessage(content="", tool_calls=[call]), result))
    return payloads, _handoff_task_output_evidence(model, messages, request_id=REQUEST, supervised=supervised)


@pytest.mark.parametrize("supervised", [True, False])
def test_custom_limit_keeps_late_evidence_and_marks_omitted_output(supervised):
    text = "x" * 5700 + "late-evidence" + "y" * 500
    payloads, records = read_and_hand_back(6000, text, supervised=supervised)
    assert payloads[0]["output_page"]["next_offset"] is None
    assert records[0]["truncated"] is True
    assert records[0]["response_text_excerpts"] == [text[:6000]]


def test_full_mode_preserves_large_results_and_authenticates_continuation_pages():
    text = "x" * TASK_OUTPUT_PAGE_CHARS + "visible on the next page"
    payloads, records = read_and_hand_back(0, text, offsets=(0, TASK_OUTPUT_PAGE_CHARS))
    assert payloads[0]["output_page"]["next_offset"] == TASK_OUTPUT_PAGE_CHARS
    assert payloads[1]["output_page"]["next_offset"] is None
    assert [record["output_page"]["offset"] for record in records] == [0, TASK_OUTPUT_PAGE_CHARS]
    assert "".join(excerpt for record in records for excerpt in record["response_text_excerpts"]) == text


def test_unconfigured_conversation_keeps_the_existing_handoff_limit():
    text = "x" * 6500
    payloads, records = read_and_hand_back(-1, text)
    assert "output_page" not in payloads[0]
    assert records[0]["response_text_excerpts"] == [text[:4096]]
    assert records[0]["truncated"] is True
