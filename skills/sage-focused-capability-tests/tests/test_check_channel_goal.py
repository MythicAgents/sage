"""Offline checks for the channel-goal live check: its reading, and that it reads the strings Sage really emits."""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_channel_goal.py"
SPEC = importlib.util.spec_from_file_location("check_channel_goal", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

SAGE = Path(__file__).resolve().parents[3] / "Payload_Type" / "sage"
if str(SAGE) not in sys.path:
    sys.path.insert(0, str(SAGE))


def test_the_reading_can_pass_and_each_criterion_can_fail():
    result = check.self_test()
    assert result["ok"], result["cases"]


def test_the_check_reads_the_markers_sage_emits(tmp_path, monkeypatch):
    from mythic_container.ChatBase import ChatRequest

    from ai.langgraph import model as model_module
    from sage_chat import channel_goal, session

    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    request = ChatRequest(container_name="sage", operation_id=1, channel_id=5, request_id=1, model="Sage",
                          prompt="", config={"mode": "supervised", "autonomous_solve": "true"}, secrets={})
    assert check.MIGRATION_MARKER in channel_goal.MIGRATION_NOTICE
    assert check.GOAL_SET_MARKER in channel_goal.handle_goal_command(request, check.G)
    assert check.GOAL_CLEARED_MARKER in channel_goal.handle_goal_command(request, "clear")
    other = ChatRequest(container_name="sage", operation_id=1, channel_id=6, request_id=2, model="Sage",
                        prompt="", config={"mode": "supervised", "autonomous_solve": "true"}, secrets={})
    assert channel_goal.migrate_legacy_autonomous_solve(other) is True
    shown = channel_goal.handle_goal_command(other, "")
    assert all(marker in shown for marker in check.MIGRATED_SHOWN)
    start = inspect.getsource(model_module.Model._stream_controller_objective_start)
    assert check.OBJECTIVE_HEADER.replace("*", "\\*") in start.replace("*", "\\*")
    assert check.DENIED_MARKER in inspect.getsource(model_module.Model)


def test_a_ledger_without_the_operation_reads_as_an_empty_frontier(tmp_path):
    from ai.langgraph.engagement_store import EngagementStore

    db = tmp_path / "sage.db"
    EngagementStore(db, legacy_dir=str(tmp_path / "legacy")).record_channel_goal(1, 1, kind="cleared",
                                                                                source="operator")
    reading = check.frontier_for_goal(db, {"display_id": 2, "operation_id": 1, "host": "HOST", "user": "u",
                                           "domain": "D", "integrity_level": 2})
    assert reading["readable"] and reading["frontier"] == []


def test_the_check_finds_the_policy_call_as_phoenix_records_it(tmp_path):
    """The policy model's input as Sage sends it (the real `_controller_llm_policy_decide`, with a stand-in chat model
    that records its messages), stored in a Phoenix spans row laid out as a recorded hybrid-policy span (compact
    attribute JSON, no agent name, system then user message), read back by the real span reader."""
    import asyncio
    import json
    import sqlite3

    from langchain_core.messages import AIMessage

    from ai.langgraph.model import Model

    sent: list = []

    class _Recorder:
        async def ainvoke(self, messages):
            sent.append(messages)
            return AIMessage(content='{"disposition": "stop", "rationale": "offline"}')

    async def decide():
        model = Model(provider="openai", model="gpt-4o-mini", system_prompt="offline check case",
                      config={"configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
                      task_id=0, agent_task_id="", mode="supervised", goal=check.G, operation_id=1, channel_id=7)
        model.llm = _Recorder()
        for contract in ("hybrid-full-frontier-v2", "hybrid-v1"):
            await model._controller_llm_policy_decide({"objective": check.G, "selection_contract": contract,
                                                       "candidates": []})

    asyncio.run(decide())
    assert len(sent) == 2
    db = tmp_path / "phoenix.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE spans (id INTEGER PRIMARY KEY, span_kind TEXT, name TEXT, attributes TEXT, "
                           "llm_token_count_prompt INTEGER, llm_token_count_completion INTEGER, start_time TEXT)")
        for span_id, messages in enumerate(sent, start=11):
            attributes = {"metadata": {"thread_id": "7:generation:offline", "ls_provider": "openai"},
                          "llm": {"model_name": "m", "input_messages": [
                              {"message": {"role": "system" if index == 0 else "user", "content": message.content}}
                              for index, message in enumerate(messages)]}}
            connection.execute("INSERT INTO spans VALUES (?, 'LLM', 'ChatOpenAI', ?, 1, 1, ?)",
                               (span_id, json.dumps(attributes, separators=(",", ":")),
                                f"2026-12-02 05:05:0{span_id - 10}.828813"))  # Phoenix's stored form (UTC)
    spans = check._shared().spans_with_start(db, 0)  # the capture's reader
    assert [check._policy_input_names_goal(span) for span in spans] == [True, True]
    assert check._llm_after({"spans": spans}, 11) == spans[1:] and check._llm_after({"spans": spans}, None) == []
    restart = spans[1]["start"]  # a restart between the two calls bounds the window to the first
    assert check._llm_after({"spans": spans}, 0, restart) == spans[:1]
