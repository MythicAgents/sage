"""A supervised task deferral stops blocking the request once Mythic shows its task finished.

The recorded failure: in a supervised goal channel, an approved `dcsync` ran as Mythic task 17. Apollo re-tasked it
as `execute_pe`, so the issue path's task-state reader could not match the row to the requested command, read the
task as unknown, and left a deferral receipt. The task had finished (`completed: true`, `status: success`) and its
output was verified, yet the next approved action's task was refused: "this turn already deferred task 17".

The reader now matches the task by the command Mythic recorded it as requested for, so a finished renamed task no
longer defers (tests/test_supervised_task_reports.py). A deferral still arises when the issue-time read finds the
task unfinished. These tests therefore serve the first task-state read of each task as `processing`, as Mythic does
when the output wait returns before the task completes; later reads serve the task's own record. That first read is
synthetic; the release behaviour under test is unchanged.

The retained evidence is task 17's own row (display ID, completed, status, recorded and requested command). These
tests rebuild that row in a stubbed Mythic GraphQL transport, the only stub on the path; every Sage check runs for
real, from the task-state reader that writes the receipt to the issue path and the pre-card check that consume it.
Output text, parameters and the callback's payload fields are synthetic (the retained row has none of them; the real
output holds secret material and stays out of fixtures).

Run: .venv/bin/python -m pytest -q Payload_Type/sage/tests/test_resolved_task_deferral.py
"""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ai.langgraph import mythic_tools
from ai.langgraph.mythic_tools import MythicTools, _task_issuance_receipt_context
from ai.langgraph.task_evidence import MYTHIC_COMPLETION_FUNCTION_RUNNING

REQUEST = "chat:5:request:7"
CALLBACK = 2
SYNTHETIC_OUTPUT = "[*] synthetic replication output for one principal\n[*] Process exited"
BLOCK = "BLOCKED: this turn already deferred"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    # The reconciliation re-reads a settling or row-less task a few times; the window is not under test.
    monkeypatch.setattr(mythic_tools, "_DEFERRED_RECONCILE_RETRY_DELAYS", (0.0, 0.0, 0.0), raising=False)


class _MythicStore:
    """Mythic's task records and output rows for one Apollo callback, served through the GraphQL transport."""

    def __init__(self):
        self.tasks: dict[int, dict] = {}
        self.next_id = 17
        self.issued: list[tuple[int, str]] = []
        self.reads_fail = False
        # Tasks whose issue-time state read has not happened yet; that read sees the task still running.
        self.unread_state: set[int] = set()

    async def issue_task(self, mythic, command_name, parameters, callback_display_id, **kwargs):
        task_id = self.next_id
        self.next_id += 1
        # Apollo re-tasks dcsync as execute_pe; Mythic's command_name then names the re-tasked command (task 17).
        recorded = "execute_pe" if command_name == "dcsync" else command_name
        self.tasks[task_id] = {"command_name": recorded, "requested": command_name, "completed": True,
                               "status": "success", "output": SYNTHETIC_OUTPUT}
        self.unread_state.add(task_id)
        self.issued.append((task_id, command_name))
        return {"display_id": task_id}

    async def waitfor(self, mythic, task_display_id, timeout=None):
        return self.tasks[task_display_id]["output"]

    async def query(self, *args, **kwargs):
        if self.reads_fail:
            raise RuntimeError("transport down")
        variables = kwargs.get("variables") or {}
        task_id = variables.get("id", variables.get("display_id"))
        task = self.tasks.get(task_id)
        if task is None:
            return {"task": []}
        completed, status = task["completed"], task["status"]
        if "supervisedTaskState" in str(args[1] if len(args) > 1 else kwargs.get("query", "")) \
                and task_id in self.unread_state:
            self.unread_state.discard(task_id)
            completed, status = False, "processing"
        return {"task": [{
            "display_id": task_id, "completed": completed, "status": status,
            "command_name": task["command_name"], "command": {"cmd": task["requested"]},
            "params": "{}", "original_params": "{}", "display_params": "",
            "callback": {"display_id": CALLBACK, "payload": {"payloadtype": {"name": "apollo"}}},
        }]}

    async def output_rows(self, **kwargs):
        if self.reads_fail:
            raise RuntimeError("transport down")
        task_id = kwargs["task_display_id"]
        task = self.tasks[task_id]
        return [{
            "id": 100 + task_id, "timestamp": "2026-12-05T06:16:06Z",
            "response_text": base64.b64encode(task["output"].encode()).decode(),
            "task": {"id": task_id, "operation_id": 1, "display_id": task_id, "status": task["status"],
                     "completed": task["completed"], "agent_task_id": f"a-{task_id}",
                     "command_name": task["command_name"], "timestamp": "2026-12-05T06:16:06Z",
                     "callback": {"display_id": CALLBACK}},
        }]


def _tools(request_id: str = REQUEST) -> MythicTools:
    tools = MythicTools(agent_task_id="resolved-deferral")
    tools.client = object()
    tools._request_contract = SimpleNamespace(
        lane="supervised_workflow", request_id=request_id, digest="digest-one",
    )
    tools._callback_tasking_liveness_blocker = AsyncMock(return_value="")
    return tools


def _transport(store: _MythicStore):
    return patch.multiple(
        mythic_tools.mythic,
        issue_task=store.issue_task,
        waitfor_for_task_output=store.waitfor,
        execute_custom_query=store.query,
        get_all_task_output_by_id=store.output_rows,
    )


async def _issue(tools: MythicTools, command: str, parameters) -> str:
    """One task through the real issue path, bound to an issuance receipt as production callers bind it."""
    token = _task_issuance_receipt_context.set({})
    try:
        with patch.object(tools, "_turn_authority_issue_blocker", return_value=""), \
             patch.object(tools, "_bind_contract_task_issue_parameters", return_value=""):
            return await tools.issue_task_and_waitfor_task_output(command, parameters, CALLBACK, timeout=1)
    finally:
        _task_issuance_receipt_context.reset(token)


_DCSYNC = {"Domain": "north.example.local", "User": "NORTH\\krbtgt", "DC": "DC01.NORTH.EXAMPLE.LOCAL"}


def _defer_task_17(store: _MythicStore, tools: MythicTools) -> None:
    """The recorded condition: task 17 finished, yet the issue path left a deferral receipt for it."""
    asyncio.run(_issue(tools, "dcsync", _DCSYNC))
    receipt = tools._deferred_task_receipt
    assert receipt and receipt["task_display_id"] == 17, receipt
    assert receipt["request_id"] == REQUEST
    assert store.issued == [(17, "dcsync")]


# --- the recorded failure: a finished task's receipt must stop blocking --------------------------------------------


def test_next_task_issues_once_mythic_shows_the_deferred_task_finished():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        result = asyncio.run(_issue(tools, "whoami", ""))
    assert not result.startswith(BLOCK), result
    assert store.issued == [(17, "dcsync"), (18, "whoami")]
    assert tools._deferred_task_receipt is None or tools._deferred_task_receipt["task_display_id"] == 18


def test_precard_check_no_longer_refuses_once_the_deferred_task_finished():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        refusal = asyncio.run(tools._raw_task_precard_refusal(
            {"command": "whoami", "parameters": "", "callback_display_id": CALLBACK}))
    assert not str(refusal or "").startswith(BLOCK), refusal
    assert store.issued == [(17, "dcsync")]


def test_recorded_failure_releases_the_cap_and_keeps_its_failure():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        store.tasks[17].update(status="error", output="[-] synthetic access denied")
        result = asyncio.run(_issue(tools, "whoami", ""))
        state = tools._deferred_task_state(17)
    assert not result.startswith(BLOCK), result
    assert store.issued[-1] == (18, "whoami")
    assert state["state"] == "resolved" and state["outcome"] == "failed" and state["status"] == "error"


# --- unresolved deferrals keep the cap on both paths, with no new task ---------------------------------------------


def _both_paths_blocked(store: _MythicStore, tools: MythicTools) -> None:
    refusal = asyncio.run(tools._raw_task_precard_refusal(
        {"command": "whoami", "parameters": "", "callback_display_id": CALLBACK}))
    assert str(refusal or "").startswith(BLOCK), refusal
    issued_before = list(store.issued)
    result = asyncio.run(_issue(tools, "whoami", ""))
    assert result.startswith(BLOCK), result
    assert store.issued == issued_before, "a task issued while the deferral was unresolved"


def test_task_still_running_keeps_the_cap():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        store.tasks[17].update(completed=False, status="processing")
        _both_paths_blocked(store, tools)
        assert tools._deferred_task_state(17)["state"] == "outstanding"


def test_completion_function_still_settling_keeps_the_cap():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        store.tasks[17].update(status=MYTHIC_COMPLETION_FUNCTION_RUNNING)
        _both_paths_blocked(store, tools)
        assert tools._deferred_task_state(17)["state"] == "settling"


def test_unreadable_task_record_keeps_the_cap():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        store.reads_fail = True
        _both_paths_blocked(store, tools)
        assert tools._deferred_task_state(17)["state"] == "outstanding"


def test_receipt_without_a_task_id_keeps_the_cap():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        tools._deferred_task_receipt = {**tools._deferred_task_receipt, "task_display_id": None}
        _both_paths_blocked(store, tools)


def test_receipt_of_another_request_keeps_the_cap():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        tools._deferred_task_receipt = {**tools._deferred_task_receipt, "request_id": "chat:5:request:6"}
        _both_paths_blocked(store, tools)


# --- the inert check: one task's reported state, before and after its terminal result -------------------------------


def test_reported_state_moves_from_outstanding_to_resolved_for_the_same_task():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        store.tasks[17].update(completed=False, status="processing")
        asyncio.run(tools._resolve_deferred_task_receipt())
        before = tools._deferred_task_state(17)
        store.tasks[17].update(completed=True, status="success")
        asyncio.run(tools._resolve_deferred_task_receipt())
        after = tools._deferred_task_state(17)
        other = tools._deferred_task_state(18)
    assert before["state"] == "outstanding" and before["task_display_id"] == 17
    assert after == {"task_display_id": 17, "state": "resolved", "outcome": "completed", "status": "success",
                     "command": "dcsync", "callback_display_id": CALLBACK}
    assert other["state"] == "unknown"
    assert store.issued == [(17, "dcsync")], "observing a task's state issued a task"


def test_a_new_operator_turn_clears_the_reported_state_too():
    store, tools = _MythicStore(), _tools()
    with _transport(store):
        _defer_task_17(store, tools)
        asyncio.run(tools._resolve_deferred_task_receipt())
    assert tools._deferred_task_state(17)["state"] == "resolved"
    tools.set_turn_authority(SimpleNamespace(turn_id="turn-2"))
    assert tools._deferred_task_state(17)["state"] == "unknown"


def test_release_is_logged_at_the_deployed_level_naming_the_task(caplog):
    """The deployed container logs at warning; the release line must reach that log with the task id and outcome."""
    import logging

    store, tools = _MythicStore(), _tools()
    with _transport(store), caplog.at_level(logging.WARNING):
        _defer_task_17(store, tools)
        caplog.clear()
        asyncio.run(_issue(tools, "whoami", ""))
    released = [r for r in caplog.records if "no longer blocks this request" in r.getMessage()]
    assert len(released) == 1 and released[0].levelno >= logging.WARNING, [r.getMessage() for r in caplog.records]
    assert "Deferred task 17 ('dcsync') finished as completed" in released[0].getMessage()
