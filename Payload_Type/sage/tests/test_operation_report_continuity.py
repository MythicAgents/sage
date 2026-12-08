"""Exact operation continuity through native paired collection and retained report."""

import asyncio
import base64
import json
import operator
from types import SimpleNamespace
from typing import Annotated, TypedDict
from unittest.mock import AsyncMock
from uuid import uuid4

import aiosqlite
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import StateGraph, START, END
from mythic_container.ChatBase import ChatSlashCommandInvocation

from ai.langgraph.model import Model, MessageCaptureCallback
from ai.langgraph.mythic_tools import MythicTools
from sage_chat.headless import HeadlessSageChat, build_chat_request
from sage_chat.operation_memory import OperationMemoryStore
from sage_chat.operation_memory_runtime import OperationMemoryRuntime
from sage_chat.report_identity import MARKER_ABSENT, lifetime_evidence, operation_uuid
from sage_chat.report_observations import (
    admit_observations, retained_observations, withdraw_source,
)


UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


def _mythic_identity(monkeypatch, lifetime):
    """Mythic's GraphQL identity answers for operation 7 (synthetic rows in Mythic 4.0.15's shape); ``lifetime[0]``
    is the operation's current UUID. No engagement marker exists."""
    import sage_chat.report_identity as identity

    async def execute(client, query, variables=None):
        assert client is not None and variables == {"op": 7}, variables
        answer = {"whoami": {"status": "success", "active": True, "deleted": False, "current_operation_id": 7},
                  "operation": [{"id": 7, "uuid": lifetime[0]}]}
        if "SageOperationLifetime" in query:
            answer["operationeventlog"] = []
        return answer

    monkeypatch.setattr(identity.mythic, "execute_custom_query", execute)


def _record(task_id=701, identity="LAB\\analyst", request_id="chat:4:request:1"):
    return {"request_id": request_id, "task_id": task_id,
        "origin": "historical_or_external", "response_text_excerpts": [identity],
        "partial_snapshot": True, "truncated": False, "scoped_content_omitted": False,
        "callback_display_id": 7, "stored_command_name": "whoami",
        "task_timestamp": "2026-10-01T00:00:00Z", "response_timestamps": ["2026-10-01T00:00:01Z"],
        "response_sources": [{"response_id": task_id + 1000,
            "response_timestamp": "2026-10-01T00:00:01Z", "excerpt_sha256": "0" * 64}]}


def _paired(request_id="chat:4:request:1"):
    call = AIMessage(content="FORGED ACCESS CLAIM", tool_calls=[{
        "name": "get_all_task_output_by_task_id", "args": {"task_id": 701},
        "id": "read-701", "type": "tool_call"}])
    tool = ToolMessage(name="get_all_task_output_by_task_id", tool_call_id="read-701",
        content=json.dumps({"provenance": {"task_id": 701,
            "current_request_id": request_id, "origin": "historical_or_external"},
            "task_output": [{"id": 1701, "timestamp": "2026-10-01T00:00:01Z",
            "response_text": "LAB\\analyst", "task": {"id": 901, "operation_id": 7,
                    "display_id": 701, "command_name": "whoami",
                    "timestamp": "2026-10-01T00:00:00Z",
                    "callback": {"display_id": 7}}}]}),
        additional_kwargs={"_task_output_collection_request_id": request_id})
    return call, tool


def _report_reads(values, *, request_id="chat:4:request:1", task_ids=None):
    messages = []
    for index, value in enumerate(values):
        call, tool = _paired(request_id)
        task_id = task_ids[index] if task_ids is not None else 701
        call_id = f"read-{index}"
        call.tool_calls[0]["id"] = call_id
        call.tool_calls[0]["args"]["task_id"] = task_id
        tool.tool_call_id = call_id
        payload = json.loads(tool.content)
        payload["provenance"]["task_id"] = task_id
        payload["task_output"][0]["id"] = 1701 + index
        payload["task_output"][0]["response_text"] = value
        payload["task_output"][0]["task"]["display_id"] = task_id
        payload["task_output"][0]["task"]["id"] = 901 + task_id
        tool.content = json.dumps(payload)
        messages.extend((call, tool))
    return messages


@pytest.mark.parametrize("values", [
    ["LAB\\analyst", "LAB\\other"],
    ["LAB\\analyst"] * 8 + ["LAB\\other"],
    ["LAB\\analyst", "LAB\\other", "LAB\\analyst"],
])
def test_native_report_later_conflicting_read_suppresses_fact(tmp_path, values):
    from ai.langgraph.assisted_reporting import render_identity_report

    async def run():
        model = Model.__new__(Model)
        model.channel_id = 4
        model.operation_id = 7
        model.mode = "conversation"
        records = model.native_report_collection(
            {"mythic_operator_messages": _report_reads(values)}, "chat:4:request:1")
        assert records and any(record.get("source_metadata_conflict") for record in records)
        store = OperationMemoryStore(tmp_path / "sage.db")
        await admit_observations(store, 7, UUID_A, channel_id=4,
            request_id="chat:4:request:1", checkpoint_thread="4:generation:a",
            records=records)
        retained, _, _ = await retained_observations(store, 7, UUID_A)
        report = render_identity_report(retained)
        assert "LAB&#92;analyst" not in report
        assert "LAB&#92;other" not in report
        await store.close()
    asyncio.run(run())


def test_native_report_identical_rereads_stay_nonambiguous():
    model = Model.__new__(Model)
    model.channel_id = 4
    model.operation_id = 7
    model.mode = "conversation"
    records = model.native_report_collection(
        {"mythic_operator_messages": _report_reads(["LAB\\analyst"] * 9)},
        "chat:4:request:1")
    assert len(records) == 1
    assert not records[0].get("source_metadata_conflict")


def test_native_report_eight_task_cap_preserves_late_conflict():
    model = Model.__new__(Model)
    model.channel_id = 4
    model.operation_id = 7
    model.mode = "conversation"
    records = model.native_report_collection({"mythic_operator_messages": _report_reads(
        ["LAB\\analyst"] * 9 + ["LAB\\other"],
        task_ids=list(range(701, 710)) + [701],
    )}, "chat:4:request:1")
    assert len(records) == 8
    assert {row["task_id"] for row in records} == set(range(701, 709))
    assert next(row for row in records if row["task_id"] == 701)["source_metadata_conflict"]


def test_native_report_later_foreign_and_unbound_reads_do_not_challenge_source():
    model = Model.__new__(Model)
    model.channel_id = 4
    model.operation_id = 7
    model.mode = "conversation"
    messages = _report_reads(["LAB\\analyst", "LAB\\other", "LAB\\other"])
    foreign = json.loads(messages[3].content)
    foreign["task_output"][0]["task"]["operation_id"] = 8
    messages[3].content = json.dumps(foreign)
    messages[5].additional_kwargs.clear()
    records = model.native_report_collection(
        {"mythic_operator_messages": messages}, "chat:4:request:1")
    assert len(records) == 1
    assert records[0]["response_text_excerpts"] == ["LAB\\analyst"]
    assert not records[0].get("source_metadata_conflict")


def test_native_report_conflict_challenges_prior_request_fact(tmp_path):
    from ai.langgraph.assisted_reporting import render_identity_report

    async def run():
        model = Model.__new__(Model)
        model.channel_id = 4
        model.operation_id = 7
        model.mode = "conversation"
        store = OperationMemoryStore(tmp_path / "sage.db")
        first = model.native_report_collection({"mythic_operator_messages":
            _report_reads(["LAB\\analyst"])}, "chat:4:request:1")
        await admit_observations(store, 7, UUID_A, channel_id=4,
            request_id="chat:4:request:1", checkpoint_thread="4:generation:a",
            records=first)
        later = model.native_report_collection({"mythic_operator_messages":
            _report_reads(["LAB\\analyst", "LAB\\other"],
                          request_id="chat:4:request:2")}, "chat:4:request:2")
        assert later[0]["source_metadata_conflict"]
        await admit_observations(store, 7, UUID_A, channel_id=4,
            request_id="chat:4:request:2", checkpoint_thread="4:generation:a",
            records=later)
        retained, _, _ = await retained_observations(store, 7, UUID_A)
        assert retained[0]["revision_ambiguity"]
        assert "LAB&#92;analyst" not in render_identity_report(retained)
        await store.close()
    asyncio.run(run())


def test_native_report_late_conflict_after_shared_excerpt_budget(tmp_path):
    from ai.langgraph.assisted_reporting import render_identity_report

    async def run():
        model = Model.__new__(Model)
        model.channel_id = 4
        model.operation_id = 7
        model.mode = "conversation"
        messages = _report_reads(
            ["LAB\\analyst"] + ["X" * 4096] * 3 + ["LAB\\other"],
            task_ids=[701, 702, 703, 704, 701])
        records = model.native_report_collection(
            {"mythic_operator_messages": messages}, "chat:4:request:1")
        assert sum(len(text) for row in records
                   for text in row["response_text_excerpts"]) == 12000
        assert next(row for row in records if row["task_id"] == 701)["source_metadata_conflict"]
        store = OperationMemoryStore(tmp_path / "sage.db")
        await admit_observations(store, 7, UUID_A, channel_id=4,
            request_id="chat:4:request:1", checkpoint_thread="4:generation:a",
            records=records)
        retained, _, _ = await retained_observations(store, 7, UUID_A)
        assert "LAB&#92;analyst" not in render_identity_report(retained).split(
            "### Bounded task output excerpts")[0]
        await store.close()
    asyncio.run(run())


def test_native_report_late_conflict_across_worker_channels():
    model = Model.__new__(Model)
    model.channel_id = 4
    model.operation_id = 7
    model.mode = "conversation"
    first = _report_reads(["LAB\\analyst"])
    later = _report_reads(["LAB\\other"])
    records = model.native_report_collection({
        "mythic_operator_messages": first,
        "generalist_messages": later,
    }, "chat:4:request:1")
    assert len(records) == 1
    assert records[0]["source_metadata_conflict"]


def test_report_store_dedup_revisions_withdrawal_and_scope(tmp_path):
    async def run():
        store = OperationMemoryStore(tmp_path / "sage.db")
        first = _record()
        assert await admit_observations(store, 7, UUID_A, channel_id=4,
            request_id="chat:4:request:1", checkpoint_thread="4:generation:a",
            records=[first]) == 1
        repeat = {**first, "request_id": "chat:5:request:2", "origin": "prior_sage_request"}
        assert await admit_observations(store, 7, UUID_A, channel_id=5,
            request_id="chat:5:request:2", checkpoint_thread="5:generation:b",
            records=[repeat]) == 1
        rows, omitted, cap = await retained_observations(store, 7, UUID_A)
        assert len(rows) == 1 and omitted == 0 and not cap
        assert len(rows[0]["collection_witnesses"]) == 2
        assert rows[0]["response_sources"][0]["response_id"] == 1701
        assert (await retained_observations(store, 7, UUID_B))[0] == []
        assert (await retained_observations(store, 8, UUID_A))[0] == []
        changed = {**first, "request_id": "chat:6:request:3",
                   "response_text_excerpts": ["LAB\\other"]}
        await admit_observations(store, 7, UUID_A, channel_id=6,
            request_id="chat:6:request:3", checkpoint_thread="6:generation:c",
            records=[changed])
        rows, _, _ = await retained_observations(store, 7, UUID_A)
        assert rows[0]["source_metadata_conflict"] and rows[0]["revision_ambiguity"]
        source_hash = rows[0]["source_revision_sha256"]
        assert await withdraw_source(store, 7, UUID_A, 701, source_hash) == 3
        assert (await retained_observations(store, 7, UUID_A))[0] == []
        assert await admit_observations(store, 7, UUID_A, channel_id=5,
            request_id="chat:5:request:4", checkpoint_thread="5:generation:b",
            records=[{**repeat, "request_id": "chat:5:request:4"}]) == 0
        await store.wipe_operation(7)
        assert (await retained_observations(store, 7, UUID_A))[0] == []
        await store.close()
    asyncio.run(run())


def test_completed_collection_cross_chat_restart_and_a_new_operation_lifetime(tmp_path, monkeypatch):
    async def run():
        import ai.langgraph.mythic_tools as mythic_tools
        lifetime = [UUID_A]

        async def login(self):
            self.client = object()

        _mythic_identity(monkeypatch, lifetime)
        monkeypatch.setattr(mythic_tools.MythicTools, "login", login)
        call, tool = _paired()
        model = Model.__new__(Model)
        model.channel_id = 4
        model.operation_id = 7
        model.mode = "conversation"
        model._thread_id_override = "4:generation:a"
        model._report_operation_uuid_at_turn = UUID_A
        model._operation_uuid = UUID_A
        model.mythic_client = SimpleNamespace(client=object())
        model.graph = SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(
            values={"mythic_operator_messages": [call, tool],
                    "supervisor_messages": [AIMessage(content="FORGED NARRATIVE")]})))
        model._graph_run_config = lambda thread: {"configurable": {"thread_id": thread}}
        model._session_thread_id = lambda: "4:generation:a"
        chat_a = HeadlessSageChat()
        chat_a._operation_memory_runtime = OperationMemoryRuntime(tmp_path / "sage.db")
        request_a = build_chat_request("", operation_id=7, channel_id=4, request_id=1)
        await chat_a._retain_report_collection(request_a, model)
        assert model.graph.aget_state.await_count == 1
        await chat_a._operation_memory_runtime.store.close()

        chat_b = HeadlessSageChat()
        chat_b._operation_memory_runtime = OperationMemoryRuntime(tmp_path / "sage.db")
        request_b = build_chat_request("", operation_id=7, channel_id=5, request_id=2)
        report = await chat_b.handle_identity_report(request_b, None)
        assert "LAB&#92;analyst" in report and "channel 4" in report
        assert "request chat:4:request:1" in report and "response IDs 1701" in report
        assert "Authentication or access to a target | unknown" in report
        lifetime[0] = UUID_B  # Mythic was reset: the same numbers name a new operation lifetime
        assert "unavailable" in await chat_b.handle_identity_report(request_b, model)
        assert "LAB&#92;analyst" not in await chat_b.handle_identity_report(request_b, None)
        await chat_b._operation_memory_runtime.store.close()
    asyncio.run(run())


def test_collection_rejects_untagged_unpaired_and_failed_tool():
    call, tool = _paired()
    model = Model.__new__(Model)
    model.channel_id = 4
    model.operation_id = 7
    model.mode = "conversation"
    assert len(model.native_report_collection({"mythic_operator_messages": [call, tool]},
                                              "chat:4:request:1")) == 1
    tool.additional_kwargs.clear()
    assert model.native_report_collection({"mythic_operator_messages": [call, tool]},
                                          "chat:4:request:1") == []
    tool.additional_kwargs["_task_output_collection_request_id"] = "chat:4:request:1"
    tool.status = "error"
    assert model.native_report_collection({"mythic_operator_messages": [call, tool]},
                                          "chat:4:request:1") == []


def test_collection_rejects_cross_operation_and_missing_task_operation():
    call, tool = _paired()
    model = Model.__new__(Model)
    model.channel_id = 4
    model.operation_id = 7
    model.mode = "conversation"
    payload = json.loads(tool.content)
    payload["task_output"][0]["task"]["operation_id"] = 8
    tool.content = json.dumps(payload)
    assert model.native_report_collection({"mythic_operator_messages": [call, tool]},
                                          "chat:4:request:1") == []
    del payload["task_output"][0]["task"]["operation_id"]
    tool.content = json.dumps(payload)
    assert model.native_report_collection({"mythic_operator_messages": [call, tool]},
                                          "chat:4:request:1") == []


@pytest.mark.parametrize("argument", ["", "identity"])
def test_actual_task_producer_callback_checkpoint_to_native_report(tmp_path, monkeypatch, argument):
    async def run():
        import ai.langgraph.mythic_tools as tools_module
        request_id = "chat:4:request:1"
        query_count = []

        async def upstream(*args, **kwargs):
            query_count.append(kwargs.get("task_display_id"))
            return [{"id": 1701, "timestamp": "2026-10-01T00:00:01Z",
                "response_text": base64.b64encode(b"LAB\\analyst").decode(),
                "task": {"id": 901, "operation_id": 7, "display_id": 701, "agent_task_id": "agent-task",
                    "command_name": "whoami", "timestamp": "2026-10-01T00:00:00Z",
                    "callback": {"display_id": 7}}}]

        async def login(self):
            self.client = object()

        monkeypatch.setattr(tools_module.mythic, "get_all_task_output_by_id", upstream)
        _mythic_identity(monkeypatch, [UUID_A])
        monkeypatch.setattr(MythicTools, "login", login)
        tools = MythicTools(operation_id=7, channel_id=4, preauth_client=object())
        await tools.login()
        tools._request_contract = SimpleNamespace(request_id=request_id)
        tools._is_task_completed = AsyncMock(return_value=False)
        result = await tools.get_all_task_output_by_task_id(701)
        assert query_count == [701]
        assert json.loads(result)["task_output"][0]["response_text"] == "LAB\\analyst"
        callback = MessageCaptureCallback("Mythic_Operator", observation_request_id=request_id)
        callback._tool_call_to_name["read-701"] = "get_all_task_output_by_task_id"
        call = AIMessage(content="CLAIM: access proven", tool_calls=[{
            "name": "get_all_task_output_by_task_id", "args": {"task_id": 701},
            "id": "read-701", "type": "tool_call"}])
        await callback.on_tool_end(ToolMessage(name="get_all_task_output_by_task_id",
            tool_call_id="read-701", content=result), run_id=uuid4())
        tagged = callback.captured_messages[0]
        assert tagged.additional_kwargs["_task_output_collection_request_id"] == request_id

        class State(TypedDict):
            mythic_operator_messages: Annotated[list, operator.add]

        builder = StateGraph(State)
        builder.add_node("collect", lambda _: {"mythic_operator_messages": [call, tagged]})
        builder.add_edge(START, "collect")
        builder.add_edge("collect", END)
        connection = aiosqlite.connect(tmp_path / "sage.db")
        saver = AsyncSqliteSaver(connection)
        graph = builder.compile(checkpointer=saver)
        config = {"configurable": {"thread_id": "4:generation:a"}}
        try:
            await graph.ainvoke({"mythic_operator_messages": []}, config)
            model = Model.__new__(Model)
            model.channel_id = 4
            model.operation_id = 7
            model.mode = "conversation"
            model._thread_id_override = "4:generation:a"
            model._report_operation_uuid_at_turn = UUID_A
            model._operation_uuid = UUID_A
            model.mythic_client = SimpleNamespace(client=object())
            model.graph = graph
            model._graph_run_config = lambda thread: {"configurable": {"thread_id": thread}}
            model._session_thread_id = lambda: "4:generation:a"
            chat_a = HeadlessSageChat()
            chat_a._operation_memory_runtime = OperationMemoryRuntime(tmp_path / "sage.db")
            request_a = build_chat_request("", operation_id=7, channel_id=4, request_id=1)
            await chat_a._retain_report_collection(request_a, model)
            await chat_a._operation_memory_runtime.store.close()
            chat_b = HeadlessSageChat()
            chat_b._operation_memory_runtime = OperationMemoryRuntime(tmp_path / "sage.db")
            request_b = build_chat_request("", operation_id=7, channel_id=5, request_id=2)
            request_b.SlashCommand = ChatSlashCommandInvocation(name="report", argument=argument)
            await chat_b.chat(request_b)
            assert len(chat_b.terminal_emissions) == 1
            report = chat_b.terminal_emissions[0]["content"]
            assert "LAB&#92;analyst" in report
            assert "channel 4" in report and "response IDs 1701" in report
            assert "Authentication or access to a target | unknown" in report
            assert query_count == [701]
            await chat_b._operation_memory_runtime.store.close()
        finally:
            await saver.conn.close()
    asyncio.run(run())


def test_identity_reads_are_exact_authenticated_and_write_nothing(monkeypatch):
    async def run():
        import sage_chat.report_identity as identity
        seen = []

        async def execute(client, query, variables=None):
            seen.append((query, variables))
            answer = {"whoami": {"status": "success", "active": True, "deleted": False,
                                 "current_operation_id": client["operation_id"]},
                      "operation": [{"id": 7, "uuid": UUID_A}]}
            if "SageOperationLifetime" in query:
                answer["operationeventlog"] = []
            return answer

        async def no_writes(*args, **kwargs):
            raise AssertionError("an identity read wrote to Mythic")

        monkeypatch.setattr(identity.mythic, "execute_custom_query", execute)
        monkeypatch.setattr(identity.mythic, "send_event_log_message", no_writes)
        bound, elsewhere = {"operation_id": 7}, {"operation_id": 8}
        assert await asyncio.gather(operation_uuid(bound, 7), operation_uuid(bound, 7)) == [UUID_A, UUID_A]
        assert await lifetime_evidence(bound, 7) == (UUID_A, MARKER_ABSENT, None)
        assert await operation_uuid(elsewhere, 7) is None
        assert (await lifetime_evidence(elsewhere, 7))[0] is None
        assert all(item[1] == {"op": 7} and "whoami" in item[0] for item in seen)
    asyncio.run(run())
