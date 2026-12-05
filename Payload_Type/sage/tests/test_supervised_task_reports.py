"""A supervised task's native card and saved tool event report the task Sage issued, by Mythic's requested command.

The recorded failure (supervised goal run 3, channel 5, request 7): the operator approved a `dcsync`, which Mythic ran
as task 17. Apollo's create_tasking renamed the task to `execute_pe`. Sage's task-state reader joined the task by its
mutable `command_name`, read it as unknown, and both the native card ("Tool `dcsync` failed.") and the saved tool event
(phase `error`) reported a failure for a task Mythic recorded as completed with success.

Recorded input: fixtures/model_input_boundaries/supervised_task_reports.json (provenance inside). Each row replays the
recorded task fields through the real issue path, task-state reader, execution event, card owner, request ledger,
native card serializer and decision-record writer. Only Mythic's GraphQL transport and the chat's send are stand-ins.
The negative controls change exactly one field of an otherwise passing row; those rows are synthetic, labelled below.

Run: .venv/bin/python -m pytest -q Payload_Type/sage/tests/test_supervised_task_reports.py
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ai.langgraph import mythic_tools
from ai.langgraph.decision_record import TEST_OVERRIDE_ENV, seal_request_decision_record
from ai.langgraph.model import Model
from ai.langgraph.mythic_tools import MythicTools, _task_issuance_receipt_context
from ai.langgraph.request_events import RequestEventLedger
from sage_chat.headless import build_chat_request
from sage_chat.streaming import ChatStreamEmitter

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures/model_input_boundaries/supervised_task_reports.json").read_text()
)
ROWS = {row["id"]: row for row in FIXTURE["rows"]}
CONTROL = ROWS["run3_task1_unchanged_name"]
INCIDENT = ROWS["run3_task17_dcsync_recorded_as_execute_pe"]
REQUEST = "chat:5:request:7"
SYNTHETIC_OUTPUT = "[*] synthetic task output for one principal\n[*] Process exited"


class _Chat:
    """Mythic chat's send: records what the native serializer produced."""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_response(self, request, *, response_key, content, status, complete, metadata):
        self.sent.append({"response_key": response_key, "content": content, "status": status,
                          "complete": complete, "metadata": copy.deepcopy(metadata)})


def _model(chat: _Chat) -> Model:
    model = object.__new__(Model)
    model._request_event_ledger = RequestEventLedger(REQUEST)
    model._response_emitter = ChatStreamEmitter(chat, build_chat_request("approved task", channel_id=5, request_id=7))
    model._active_delegations = {}
    # The request the card and saved event belong to (the ledger binds to the request contract's id).
    model._request_contract = SimpleNamespace(request_id=REQUEST, lane="supervised_workflow", digest="digest-one")
    return model


def _task_row(recorded: dict) -> dict:
    """Mythic's GraphQL row for the recorded task: its own fields plus the requested-command relation."""
    return {
        "display_id": recorded["display_id"],
        "completed": recorded["completed"],
        "status": recorded["status"],
        "command_name": recorded["command_name"],
        "command": {"cmd": recorded["requested"]},
        "callback": {"display_id": recorded["callback_display_id"]},
    }


async def _replay(recorded: dict, issued: dict, *, rows: list | None = None):
    chat = _Chat()
    model = _model(chat)
    tools = MythicTools(agent_task_id="supervised-task-report")
    tools.client = object()
    tools._request_contract = SimpleNamespace(lane="supervised_workflow", request_id=REQUEST, digest="digest-one")
    tools._active_approval_claim = {"request_id": REQUEST, "request_contract_digest": "digest-one",
                                    "approval_id": "approval-one"}
    tools._callback_tasking_liveness_blocker = AsyncMock(return_value="")
    tools.set_execution_observer(model._emit_execution_event)
    served = [_task_row(recorded)] if rows is None else rows

    async def query(_client, text, variables=None, **_kwargs):
        if "supervisedTaskState" in text:
            assert variables == {"id": recorded["display_id"]}
            return {"task": copy.deepcopy(served)}
        return {"task": []}

    token = _task_issuance_receipt_context.set({})
    try:
        with patch.multiple(
            mythic_tools.mythic,
            issue_task=AsyncMock(return_value={"display_id": recorded["display_id"]}),
            waitfor_for_task_output=AsyncMock(return_value=SYNTHETIC_OUTPUT),
            execute_custom_query=query,
        ), patch.object(tools, "_turn_authority_issue_blocker", return_value=""), \
             patch.object(tools, "_bind_contract_task_issue_parameters", return_value=""):
            await tools.issue_task_and_waitfor_task_output(
                issued["command"], issued["parameters"], recorded["callback_display_id"], timeout=1,
            )
    finally:
        _task_issuance_receipt_context.reset(token)
    return SimpleNamespace(chat=chat, model=model, tools=tools)


def _terminal_card(run, recorded: dict) -> dict:
    tool_call_id = f"mythic-task:{recorded['callback_display_id']}:{recorded['display_id']}"
    terminals = [sent for sent in run.chat.sent
                 if sent["metadata"].get("special_type") == "tool_use"
                 and sent["metadata"]["tool_use"].get("tool_call_id") == tool_call_id
                 and sent["complete"]]
    assert len(terminals) == 1, run.chat.sent
    return terminals[0]


def _saved_terminal_phase(run, recorded: dict, state_dir: Path, monkeypatch) -> str:
    """Seal the request's decision record as production does and read the saved tool event back from disk."""
    monkeypatch.setenv("SAGE_ENGAGEMENT_STATE_DIR", str(state_dir))
    monkeypatch.setenv(TEST_OVERRIDE_ENV, "1")
    record_path = seal_request_decision_record(run.model._request_event_ledger)
    assert record_path is not None
    assert Path(record_path).parent.parent == state_dir, record_path
    assert Path(record_path).name == "chat_5_request_7.jsonl", record_path
    tool_call_id = f"mythic-task:{recorded['callback_display_id']}:{recorded['display_id']}"
    phases = [
        row["event"]["phase"]
        for row in map(json.loads, Path(record_path).read_text().splitlines())
        if row["event"].get("kind") == "tool"
        and row["event"].get("metadata", {}).get("tool_call_id") == tool_call_id
    ]
    assert phases[0] == "started" and len(phases) == 2, phases
    return phases[-1]


def test_fixture_rows_carry_the_recorded_condition():
    """Did-it-run gate inputs: a translated completed success and an unchanged-name success, both recorded."""
    control, incident = CONTROL["recorded"], INCIDENT["recorded"]
    assert control["requested"] == control["command_name"] and control["saved_event_phase"] == "completed"
    assert incident["requested"] != incident["command_name"] and incident["saved_event_phase"] == "error"
    for recorded in (control, incident):
        assert recorded["completed"] is True and recorded["status"] == "success"
        assert recorded["callback_display_id"] == 2
    assert INCIDENT["recorded"]["card_text_tail"] == "Tool `dcsync` failed."


@pytest.mark.parametrize("row", [CONTROL, INCIDENT], ids=lambda row: row["id"])
def test_recorded_task_state_is_read_by_its_requested_command(row):
    recorded = row["recorded"]
    tools = MythicTools(agent_task_id="supervised-task-report")
    tools.client = object()
    query = AsyncMock(return_value={"task": [_task_row(recorded)]})
    with patch.object(mythic_tools.mythic, "execute_custom_query", query):
        state = asyncio.run(tools._supervised_task_state(
            recorded["display_id"], recorded["callback_display_id"], row["issued"]["command"]))
    assert state == row["expected"]["task_state"]


@pytest.mark.parametrize("row", [CONTROL, INCIDENT], ids=lambda row: row["id"])
def test_recorded_task_reports_its_own_outcome_on_card_and_saved_event(row, tmp_path, monkeypatch):
    recorded, expected = row["recorded"], row["expected"]
    run = asyncio.run(_replay(recorded, row["issued"]))

    card = _terminal_card(run, recorded)
    assert card["metadata"]["tool_use"]["status"] == expected["card_status"], card
    assert card["metadata"]["tool_use"]["tool_name"] == row["issued"]["command"]
    assert "failed." not in card["content"], card["content"]
    assert _saved_terminal_phase(run, recorded, tmp_path, monkeypatch) == expected["saved_event_phase"]
    assert run.tools._deferred_task_receipt is None


# --- negative controls: each changes one field of the incident row (synthetic) -------------------------------------


def _incident_with(**changes) -> dict:
    return {**INCIDENT["recorded"], **changes}


@pytest.mark.parametrize("rows,label", [
    ([{**_task_row(INCIDENT["recorded"]), "command": {"cmd": "mimikatz"}, "command_name": "dcsync"}],
     "wrong requested command, displayed name equal to the request"),
    ([{**_task_row(INCIDENT["recorded"]), "command": None}], "missing requested-command relation"),
    ([{**_task_row(INCIDENT["recorded"]), "callback": {"display_id": 3}}], "another callback"),
    ([{**_task_row(INCIDENT["recorded"]), "display_id": 18}], "another task"),
    ([_task_row(INCIDENT["recorded"])] * 2, "duplicate rows"),
])
def test_unidentified_task_cannot_supply_success(rows, label, tmp_path, monkeypatch):
    recorded = INCIDENT["recorded"]
    run = asyncio.run(_replay(recorded, INCIDENT["issued"], rows=rows))
    assert _terminal_card(run, recorded)["metadata"]["tool_use"]["status"] == "error", label
    assert _saved_terminal_phase(run, recorded, tmp_path, monkeypatch) == "error", label
    assert run.tools._deferred_task_receipt["observation_status"] == "unknown", label


def test_completed_error_stays_an_error(tmp_path, monkeypatch):
    recorded = _incident_with(status="error")
    run = asyncio.run(_replay(recorded, INCIDENT["issued"]))
    assert _terminal_card(run, recorded)["metadata"]["tool_use"]["status"] == "error"
    assert _saved_terminal_phase(run, recorded, tmp_path, monkeypatch) == "error"
    assert run.tools._deferred_task_receipt is None


def test_unfinished_task_is_reported_pending_not_successful(tmp_path, monkeypatch):
    recorded = _incident_with(completed=False, status="processing")
    run = asyncio.run(_replay(recorded, INCIDENT["issued"]))
    assert _terminal_card(run, recorded)["metadata"]["tool_use"]["status"] == "error"
    assert _saved_terminal_phase(run, recorded, tmp_path, monkeypatch) == "error"
    receipt = run.tools._deferred_task_receipt
    assert receipt["observation_status"] == "pending" and receipt["task_status"] == "processing"
