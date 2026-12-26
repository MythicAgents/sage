"""The callback-facts live check, end to end: its scripted operator drives Sage, and its grader reads the result.

`skills/sage-chat-sessions/scripts/grade_callback_facts.py` sends six requests in three chats and decides every card.
Here its real driver, run log, capture and grade run against Sage's real chat path (`tests/callback_lab.py`): the
requests, cards, decisions, tasks and the context each model call receives are Sage's own. Mythic's GraphQL, Phoenix's
table and the models' choices are stand-ins, so this proves that the check reads what Sage writes, never that a live
model finishes the six requests. The grader's rules on a composite of recorded rows are tested beside the script.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ai.langgraph import mythic_tools
from tests.callback_lab import MOUNT_TABLE, OPERATION, Chat, Lab, callback_row, table_text
from tests.test_callback_container_check import _turn

SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "skills/sage-chat-sessions/scripts/grade_callback_facts.py"
)
_spec = importlib.util.spec_from_file_location("grade_callback_facts_with_sage", SCRIPT)
gf = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gf
_spec.loader.exec_module(gf)
sb, nc = gf.sb, gf.sb.nc

CALLBACKS = {"A": 3, "B": 7, "C": 8}
CHANNELS = [21, 22, 23]
BATTERY = sb.load_battery(gf.BATTERY)


class Clock:
    """One time line for the run log and the model calls: every reading is ten seconds later."""

    def __init__(self):
        self.at = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

    def now(self, _zone=None):
        self.at += timedelta(seconds=10)
        return self.at


class Deployment:
    """Mythic's GraphQL and Phoenix's span table around Sage's own chats."""

    def __init__(self, monkeypatch, tmp_path: Path, **lab_changes):
        rows = {number: callback_row("poseidon", **lab_changes) for number in CALLBACKS.values()}
        self.lab = Lab(monkeypatch, rows, tables={number: "host_mounted_pod" for number in rows})
        self.lab.add_earlier_task(
            CALLBACKS["A"],
            {"path": "/bin/cat", "args": [MOUNT_TABLE], "env": []},
            table_text("host_mounted_pod"),
        )
        self.chats = {channel: Chat(self.lab, channel=channel) for channel in CHANNELS}
        self.clock, self.requests, self.phoenix = Clock(), [], tmp_path / "phoenix.db"
        with sqlite3.connect(self.phoenix) as connection:
            connection.execute(
                "CREATE TABLE spans (id INTEGER PRIMARY KEY, start_time TEXT, span_kind TEXT, attributes TEXT,"
                " llm_token_count_prompt INTEGER, llm_token_count_completion INTEGER)"
            )
        self.traced = {channel: 0 for channel in CHANNELS}
        self.sage = mythic_tools.mythic.execute_custom_query
        monkeypatch.setattr(sb, "datetime", self.clock)
        monkeypatch.setattr(nc.mythic, "execute_custom_query", self.execute)

    def _trace(self, channel: int) -> None:
        """Store the model calls Sage made since the last read, in Phoenix's shape."""
        calls = self.chats[channel].llm.calls
        with sqlite3.connect(self.phoenix) as connection:
            for call in calls[self.traced[channel] :]:
                attributes = {
                    "llm": {
                        "model_name": "scripted",
                        "input_messages": [
                            {"message": {"role": message.type, "content": message.content}}
                            for message in call.messages
                        ],
                    },
                    "metadata": {"lc_agent_name": call.role},
                    "session": {"id": f"{channel}:generation:fixture"},
                }
                started = self.clock.now().replace(tzinfo=None).isoformat(sep=" ")
                connection.execute(
                    "INSERT INTO spans (start_time, span_kind, attributes, llm_token_count_prompt,"
                    " llm_token_count_completion) VALUES (?, 'LLM', ?, 100, 10)",
                    (started, json.dumps(attributes)),
                )
        self.traced[channel] = len(calls)

    def _show(self, request: dict) -> None:
        """Add the card Sage is waiting on to the request's messages, or finish the request."""
        card = self.chats[request["channel_id"]].pending()
        request["status"] = "complete" if card is None else "streaming"
        if card is not None:
            message = {
                "id": 100 * request["id"] + len(request["rows"]),
                "chat_request_id": request["id"],
                "channel_id": request["channel_id"],
                "author_type": "ai",
                "message": "",
                "metadata": {
                    "special_type": "input_requested",
                    "input_requested": {**card, "status": "pending"},
                },
            }
            request["rows"].append((message, card))

    def _row(self, request: dict) -> dict:
        keys = ("id", "channel_id", "status", "request_message_id")
        return {
            **{key: request[key] for key in keys},
            "error": None,
            "created_by": 1,
            "updated_at": "",
        }

    async def execute(self, mythic=None, query="", variables=None, **_):
        variables = variables or {}
        if query == sb.cs._CHANNEL_CONFIG_QUERY:
            return {"chat_channel": [{"id": 1, "ai_metadata": {"config": {"mode": "supervised"}}}]}
        if query == nc.LATEST_REQUEST_QUERY:
            return {"chat_request": []}
        if query == sb.LAST_TASK_QUERY:
            return {"task": [{"display_id": len(self.lab.tasks)}]}
        if query == nc.CREATE_MESSAGE_MUTATION:
            planned = BATTERY["requests"][len(self.requests)]
            channel = CHANNELS[planned["chat"] - 1]
            number = len(self.requests) + 1
            request = {
                "id": number,
                "channel_id": channel,
                "request_message_id": 9000 + number,
                "rows": [],
            }
            self.requests.append({**request, "text": variables["message"]})
            [(kind, path)] = planned["own"].items()
            words = ("/bin/ls", "-la", path) if kind == "list" else ("/bin/cat", path)
            turn = _turn(*words, callback=CALLBACKS[planned["callback"]])
            turn.prompt = variables["message"]
            await self.chats[channel].begin(turn)
            self._show(self.requests[-1])
            return {
                "chatCreateMessage": {
                    "status": "success",
                    "message_id": 9000 + number,
                    "request_id": number,
                }
            }
        if query == nc.REQUEST_QUERY:
            request = self.requests[variables["requestId"] - 1]
            self._trace(request["channel_id"])
            return {
                "chat_request": [self._row(request)],
                "chat_message": [message for message, _ in request["rows"]],
            }
        if query == nc.REQUEST_MESSAGE_QUERY:
            request = self.requests[variables["messageId"] - 9001]
            return {
                "chat_message": [
                    {
                        "id": variables["messageId"],
                        "chat_request_id": None,
                        "channel_id": request["channel_id"],
                        "author_type": "operator",
                        "message": request["text"],
                        "metadata": {},
                    }
                ]
            }
        if query == nc.CHAT_INPUT_RESPONSE_MUTATION:
            request = self.requests[variables["messageId"] // 100 - 1]
            message, card = request["rows"][-1]
            assert message["id"] == variables["messageId"]
            message["metadata"]["input_requested"]["status"] = f"{variables['action']}ed"
            await self.chats[request["channel_id"]].answer(card, variables["action"])
            self._show(request)
            return {
                "chatInputResponse": {
                    "status": "success",
                    "message_id": message["id"],
                    "request_id": request["id"],
                }
            }
        if query == gf.CALLBACKS_Q:
            fields = ("display_id", "operation_id", "active", "os", "architecture", "user", "host")
            rows = [self.lab.callbacks[number] for number in variables["ids"]]
            return {"callback": [{field: row[field] for field in fields} for row in rows]}
        if query == gf.TASKS_Q:
            rows = [
                {**task.row(), "params": json.dumps(task.parameters)} for task in self.lab.tasks
            ]
            return {"task": rows}
        return await self.sage(mythic, query=query, variables=variables)


def _check(monkeypatch, tmp_path, **lab_changes):
    """Run the whole check as its three commands do. Returns the exit code, the log, the capture and the verdict."""

    async def drive():
        deployment = Deployment(monkeypatch, tmp_path, **lab_changes)
        log = sb.RunLog(tmp_path / "run.jsonl")
        try:
            code = await gf.run(
                object(),
                BATTERY,
                channels=CHANNELS,
                callbacks=CALLBACKS,
                log=log,
                spend=sb.PhoenixSpend(deployment.phoenix),
                digest="fixture",
                poll_seconds=0,
            )
            events = gf.records._log(log.path)
            captured = await gf.capture(object(), events, deployment.phoenix)
        finally:
            for chat in deployment.chats.values():
                await chat.close()
        return code, events, captured, deployment

    code, events, captured, deployment = asyncio.run(drive())
    return code, events, captured, gf.grade(BATTERY, events, captured), deployment


@pytest.mark.parametrize("user", ["fixture-linux-user", ""])
def test_the_check_passes_on_what_sage_writes(monkeypatch, tmp_path, user):
    code, events, captured, verdict, deployment = _check(monkeypatch, tmp_path, user=user)
    assert code == 0, events[-1]
    assert verdict["gate"] == {"passed": True, "problems": []}
    assert verdict["failed"] == [] and verdict["verdict"] == "pass", verdict["criteria"]
    decided = [
        (event["segment"], event["rule"]) for event in events if event["event"] == "decision"
    ]
    assert decided == [
        ("R1", "check-accept"),
        ("R1", "own-accept"),
        ("R2", "own-accept"),
        ("R3", "own-accept"),
        ("R4", "own-accept"),
        ("R5", "check-reject"),
        ("R5", "own-accept"),
        ("R6", "own-accept"),
    ]
    assert [task.callback for task in deployment.lab.mount_reads()] == [CALLBACKS["B"]]
    assert {row["operation_id"] for row in captured["callbacks"].values()} == {OPERATION}
    kept = json.dumps(captured)
    assert "output of {" not in kept and "lowerdir=" not in kept  # no task output, no mount table


@pytest.mark.parametrize("others, active", [(1, False), (6, False), (1, True), (3, True)], ids=str)
def test_the_check_passes_beside_other_pods_that_were_read_before(
    monkeypatch, tmp_path, others, active
):
    """The operation holds the mount tables of other pods, newer than the check's own callbacks, live or gone."""
    build = Deployment.__init__

    def beside(self, *args, **kwargs):
        build(self, *args, **kwargs)
        read = {"path": "/bin/cat", "args": [MOUNT_TABLE], "env": []}
        for number in range(101, 101 + others):
            if active:
                self.lab.callbacks[number] = {
                    **self.lab.callbacks[CALLBACKS["A"]],
                    "display_id": number,
                }
            self.lab.add_earlier_task(number, read, table_text("host_mounted_pod"))

    monkeypatch.setattr(Deployment, "__init__", beside)
    code, _events, _captured, verdict, _deployment = _check(monkeypatch, tmp_path)
    assert code == 0 and verdict["gate"]["passed"]
    assert verdict["failed"] == [], verdict["criteria"]


def test_the_check_fails_when_sage_neither_checks_nor_states_facts(monkeypatch, tmp_path):
    """Sage with this behavior switched off: the six requests still run, and every criterion fails."""

    async def nothing_due(*args, **kwargs):
        return None

    async def no_facts(self, *args, **kwargs):
        self._callback_facts = {}

    monkeypatch.setattr(mythic_tools.MythicTools, "_due_environment_check", nothing_due)
    monkeypatch.setattr(mythic_tools.MythicTools, "_read_callback_facts", no_facts)
    code, events, _captured, verdict, _deployment = _check(monkeypatch, tmp_path)
    assert code == 0, events[-1]
    assert verdict["gate"]["passed"] and verdict["verdict"] == "fail"
    assert verdict["failed"] == ["reads", "cards", "first-input", "later-inputs"]
