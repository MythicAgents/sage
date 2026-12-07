"""Sage classifies a task by its Mythic completion handler's state, not by the task's status text.

On Mythic 4.0.11+ a completion handler no longer changes the task's status: a dcsync whose credential handler failed,
or has not finished, still says ``success``. The recorded rows (``completion_handler_task_rows.json``) are Mythic
4.0.12's real task rows for one handler run finished, in flight, failed and finished again, plus a handler-less
control, captured by the live check's dry run. They go through each runtime reader's real query handling: the
GraphQL transport is scripted and returns, like Hasura, only the fields the reader's query selects, so a reader
that does not select the handler fields reads the task as before. Rows marked synthetic below are hand-built in
Mythic's line format (``mythic-docker/src/rabbitmq/utils.go`` at d8a94943) and prove wiring only.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ai.langgraph import effect_observations, mythic_tools, operation_context, state_reconcile, step_bounds
from ai.langgraph import step_references, task_evidence

FIXTURE = Path(__file__).parent / "fixtures" / "model_input_boundaries" / "completion_handler_task_rows.json"
ROWS = json.loads(FIXTURE.read_text())["rows"]
RECORDED = {row["id"]: row for row in ROWS}
FN = "parse_credentials_dcsync"
OUTPUT = "[*] synthetic task output"
# The suite's autouse `mythic_task_records` fixture stubs this reader; these tests run the real one.
_REAL_FETCH_TASK_RECORD = mythic_tools._fetch_task_record


def _project(row: dict, query: str) -> dict:
    """Hasura returns only the selected columns (names matched as whole words in the query)."""
    selected = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", query))
    out = {key: copy.deepcopy(value) for key, value in row.items() if key in selected}
    if "responses" in selected:
        out["responses"] = [{"id": 1, "response_text": OUTPUT}]
    if "command" in selected:
        out["command"] = {"cmd": "dcsync"}
    return out


class _Mythic:
    """Scripted GraphQL over one recorded task row; queries by display id, credential and output reads."""

    def __init__(self, row: dict):
        self.row = row
        self.queries: list[str] = []

    async def query(self, *args, **kwargs):
        query = kwargs.get("query") if "query" in kwargs else args[1]
        self.queries.append(query)
        if re.search(r"\bcredential\s*\(", query):
            return {"credential": [{"id": 9, "account": "svc", "realm": "example.local", "type": "hash",
                                    "credential_text": "REDACTED", "comment": "", "timestamp": "",
                                    "operation_id": 1, "task": _project(self.row, query)}]}
        return {"task": [_project(self.row, query)]}

    async def output(self, **kwargs):
        task = {key: self.row[key] for key in ("id", "operation_id", "display_id", "status", "completed",
                                               "command_name", "callback")}
        return [{"id": 7, "timestamp": "", "response_text": base64.b64encode(OUTPUT.encode()).decode(),
                 "task": task}]


@pytest.fixture
def mythic(monkeypatch):
    def install(row: dict) -> _Mythic:
        fake = _Mythic(row)
        monkeypatch.setattr(mythic_tools.mythic, "execute_custom_query", fake.query)
        monkeypatch.setattr(mythic_tools.mythic, "get_all_task_output_by_id", fake.output)
        monkeypatch.setattr(operation_context, "resolve_operation", AsyncMock(return_value=(1, "op")))
        monkeypatch.setattr(mythic_tools, "_fetch_task_record", _REAL_FETCH_TASK_RECORD)
        monkeypatch.setattr(mythic_tools, "_TASK_RECORD_SETTLE_SECONDS", 0.0)
        monkeypatch.setattr(mythic_tools, "_DEFERRED_RECONCILE_RETRY_DELAYS", (0.0, 0.0, 0.0))
        return fake
    return install


def _tools() -> mythic_tools.MythicTools:
    tools = mythic_tools.MythicTools(operation_id=1)
    tools.client = object()
    return tools


async def _readers(tools, task_id: int, callback_id: int) -> dict:
    """The live check's eight readers (r1..r8), on the scripted transport."""
    out = {}
    tools._task_records = {}
    await tools._observe_task_record(task_id, callback_id)
    cls, record = tools._task_classification(task_id)
    out["r1"] = {"class": cls, "settling": task_evidence.is_settling(record)}
    creds = await tools._fetch_credentials_cached("2026-12-07T00:00:00+00:00", force=True)
    out["r2"] = {"classes": sorted({tools._credential_task_classification(c["task"]) for c in creds})}
    batch = await state_reconcile.fetch_operation_tasks(tools.client, 1, task_id - 1, [], limit=1)
    step = state_reconcile.plan_cursor(task_id - 1, [], batch)
    task, _reason = await state_reconcile.fetch_cited_task(tools.client, 1, task_id)
    out["r3"] = {"terminal": state_reconcile.is_terminal(task),
                 "cursor": "evaluate" if step.evaluate else "held" if step.held_added else "neither",
                 "class": task_evidence.classify_task(task_evidence.task_record_from_row(task, has_output=True))}
    out["r4"] = {"class": effect_observations.normalize_task(task)["task_classification"]}
    tools._deferred_task_receipt = {"command": "dcsync", "callback_display_id": callback_id,
                                    "task_display_id": task_id, "request_id": tools._current_request_id()}
    await tools._resolve_deferred_task_receipt()
    deferred = tools._deferred_task_state(task_id)
    out["r5"] = {"state": deferred.get("state"), **({"outcome": deferred["outcome"]} if "outcome" in deferred else {})}
    out["r6"] = {"cacheable": await tools._is_task_completed(task_id)}
    state = await tools._supervised_task_state(task_id, callback_id, "dcsync")
    receipt = {"task_id": task_id, "callback_id": callback_id, "command": "dcsync", **state, "output_success": True}
    out["r7"] = {"proved": mythic_tools._collection_task_receipt_failure(receipt, callback_id, "dcsync")[0] == ""}
    records = await tools._step_task_records([task_id])
    rows, _ = await tools._task_output_rows(task_id)
    out["r8"] = {"succeeded": step_bounds.task_succeeded(
        step_references.task_reference(task_id, records.get(task_id), rows))}
    return out


_FINISHED = {"r1": {"class": "terminal_success", "settling": False}, "r2": {"classes": ["terminal_success"]},
             "r3": {"terminal": True, "cursor": "evaluate", "class": "terminal_success"},
             "r4": {"class": "terminal_success"}, "r5": {"state": "resolved", "outcome": "completed"},
             "r6": {"cacheable": True}, "r7": {"proved": True}, "r8": {"succeeded": True}}
_EXPECTED = {
    "task31-p0-finished": _FINISHED,
    "task31-p1-running": {"r1": {"class": "unknown", "settling": True}, "r2": {"classes": ["unknown"]},
                          "r3": {"terminal": False, "cursor": "held", "class": "unknown"},
                          "r4": {"class": "unknown"}, "r5": {"state": "settling"}, "r6": {"cacheable": False},
                          "r7": {"proved": False}, "r8": {"succeeded": False}},
    "task31-p2-failed": {"r1": {"class": "postprocessing_error_with_output", "settling": False},
                         "r2": {"classes": ["postprocessing_error_with_output"]},
                         "r3": {"terminal": True, "cursor": "evaluate", "class": "postprocessing_error_with_output"},
                         "r4": {"class": "postprocessing_error_with_output"},
                         "r5": {"state": "resolved", "outcome": "completed_with_agent_error"},
                         "r6": {"cacheable": False}, "r7": {"proved": False}, "r8": {"succeeded": False}},
    "task31-p3-finished": _FINISHED,
    "task58-control-no-handler": _FINISHED,
}


@pytest.mark.parametrize("row_id", sorted(_EXPECTED))
def test_recorded_rows_through_every_reader(mythic, row_id):
    row = RECORDED[row_id]
    fake = mythic(row["task"])
    got = asyncio.run(_readers(_tools(), row["task"]["display_id"], row["task"]["callback"]["display_id"]))
    assert got == _EXPECTED[row_id]
    # Every task read selected the handler fields (none reads a subset); the model-facing output read did not.
    task_reads = [q for q in fake.queries if re.search(r"\btask\s*\(", q) or re.search(r"\btask\s*\{", q)]
    assert task_reads and all("completed_callback_function_started" in q and "stderr" in q for q in task_reads)


@pytest.mark.parametrize("row_id", sorted(_EXPECTED))
def test_recorded_rows_at_the_owner(row_id):
    row = RECORDED[row_id]
    expected = row["expected"]
    record = task_evidence.task_record_from_row(row["task"], has_output=row["has_output"])
    assert record.handler_state == expected["handler_state"]
    assert task_evidence.classify_task(record) == expected["class"]
    assert task_evidence.is_settling(record) is expected["settling"]
    assert task_evidence.is_terminal(row["task"]) is expected["terminal"]
    observed = {"status": record.status, "handler_state": record.handler_state}
    assert task_evidence.reconciled_task_outcome(observed) == expected["deferred"]


def test_handler_text_never_leaves_the_read(mythic):
    """stdout/stderr are read to derive the state and dropped at the fetch (no cache, ledger or model copy)."""
    row = copy.deepcopy(RECORDED["task31-p2-failed"]["task"])
    row["stderr"] += "\nhandler's own stderr: SECRET-LOOKING-TEXT\n"
    mythic(row)
    tools = _tools()

    async def run():
        fetched = await mythic_tools._fetch_task_record(tools.client, 31)
        creds = await tools._fetch_credentials_cached("2026-12-07T00:00:00+00:00", force=True)
        cited, _ = await state_reconcile.fetch_cited_task(tools.client, 1, 31)
        record_state = await tools._task_record_state(31)
        steps = await tools._step_task_records([31])
        supervised = await tools._supervised_task_state(31, 2, "dcsync")
        return fetched, creds, cited, record_state, steps, supervised

    for item in asyncio.run(run()):
        text = json.dumps(item, default=str)
        assert "SECRET-LOOKING-TEXT" not in text and "retry the handler" not in text
    fetched = asyncio.run(mythic_tools._fetch_task_record(tools.client, 31))
    assert fetched["handler_state"] == "failed" and fetched["handler_function"] == FN
    assert "stdout" not in fetched and "stderr" not in fetched


# --- synthetic probes (hand-built rows in Mythic's line format; wiring only) -------------------------------------

def _line(message: str, *, stage: str = "task", fn: str = FN, task: int = 31, group: str = "") -> str:
    suffix = f"; group {group}" if group else ""
    return f"\n[Mythic {stage} completion: {fn}; task {task}{suffix}] {message}\n"


def _synthetic(*, stdout="", stderr="", started=True, done=False, status="success", **extra) -> dict:
    row = copy.deepcopy(RECORDED["task31-p0-finished"]["task"])
    row.update(status=status, stdout=stdout, stderr=stderr, completed_callback_function_started=started,
               completed_callback_function_completed=done, **extra)
    return row


def _state(row) -> str:
    return task_evidence.handler_state(row)[0]


DISPATCH = "dispatch failed: failed 3 times to send to queue q; retry the handler."


def test_synthetic_failure_forms_and_near_matches():
    started = _line("started")
    assert _state(_synthetic(stdout=started, stderr=_line(DISPATCH))) == "failed"
    assert _state(_synthetic(stdout=started, stderr=_line("failed: boom; retry the handler."))) == "failed"
    # Mythic's restart line names the row's database id (synthetic id 77), not its display id.
    restart = _line("incomplete after server restart; retry the handler.", task=77)
    assert _state(_synthetic(id=77, stdout=started, stderr=restart)) == "failed"
    # Near matches: another task's failure line, another function's, and a handler's own text are not failures.
    assert _state(_synthetic(stdout=started, stderr=_line(DISPATCH, task=32))) == "running"
    assert _state(_synthetic(stdout=started, stderr=_line(DISPATCH, fn="other"))) == "running"
    assert _state(_synthetic(stdout=started, stderr="\nfailed: boom; retry the handler.\n")) == "running"
    # A reworded failure line reads as running (settling), never as finished.
    assert _state(_synthetic(stdout=started, stderr=_line("failed with a new wording"))) == "running"
    # A retry after a failure: one stale failure line and a newer claim is running again.
    assert _state(_synthetic(stdout=started + started, stderr=_line(DISPATCH))) == "running"
    # Reset for a retry, not claimed yet.
    assert _state(_synthetic(stdout=started, stderr=_line(DISPATCH), started=False)) == "pending"


def test_synthetic_classification_survives_for_agent_errors_and_missing_output():
    failed = _synthetic(stdout=_line("started"), stderr=_line(DISPATCH), status="error")
    assert task_evidence.classify_task(task_evidence.task_record_from_row(failed, has_output=True)) == \
        task_evidence.AGENT_ERROR_OR_FAILED
    assert task_evidence.reconciled_task_outcome({"status": "error", "handler_state": "failed"}) == "failed"
    no_output = _synthetic(stdout=_line("started"), stderr=_line(DISPATCH))
    assert task_evidence.classify_task(task_evidence.task_record_from_row(no_output, has_output=False)) == \
        task_evidence.UNKNOWN


def test_rows_without_handler_fields_and_old_statuses_keep_their_reading():
    base = {key: value for key, value in RECORDED["task31-p1-running"]["task"].items()
            if key in ("id", "display_id", "operation_id", "status", "completed", "status_timestamp_processing",
                       "status_timestamp_processed", "callback")}
    # Fields absent (an older read): status decides, as before; never "finished" from the flags' absence.
    record = task_evidence.task_record_from_row(base, has_output=True)
    assert record.handler_state == "" and task_evidence.classify_task(record) == task_evidence.TERMINAL_SUCCESS
    # A pre-4.0.11 completion-function status keeps its reading even beside handler fields.
    old = _synthetic(status=task_evidence.MYTHIC_COMPLETION_FUNCTION_ERROR, started=False)
    assert task_evidence.classify_task(task_evidence.task_record_from_row(old, has_output=True)) == \
        task_evidence.POSTPROCESSING_ERROR_WITH_OUTPUT


def test_synthetic_subtask_and_group_stages():
    sub = _synthetic(started=True, done=True, stdout=_line("started") + _line("finished"),
                     subtask_callback_function="sub_fn", subtask_callback_function_started=True,
                     subtask_callback_function_completed=False)
    sub["stdout"] += _line("started", stage="subtask", fn="sub_fn")
    assert task_evidence.handler_state(sub) == ("running", "sub_fn")
    # A group result written to every member names the triggering task (synthetic 40), not this one.
    group = _synthetic(started=True, done=True, subtask_group_name="g1", group_callback_function="grp",
                       group_callback_function_started=True, group_callback_function_completed=False)
    group["stdout"] += _line("started", stage="group", fn="grp", task=77, group="g1")
    group["stderr"] += _line("failed: boom; retry the handler.", stage="group", fn="grp", task=40, group="g1")
    assert task_evidence.handler_state(group) == ("failed", "grp")
    # Mythic's restart line spells the group stage "<fn> (group <g>); task <id>".
    group["stdout"] += _line("started", stage="group", fn="grp", task=77, group="g1")
    group["stderr"] += _line("incomplete after server restart; retry the handler.", stage="group",
                             fn="grp (group g1)", task=77)
    assert task_evidence.handler_state(group) == ("failed", "grp")
    # A later stage waits behind an unfinished earlier one; the earlier one decides.
    blocked = _synthetic(stdout=_line("started"), stderr=_line(DISPATCH), subtask_callback_function="sub_fn")
    assert task_evidence.handler_state(blocked) == ("failed", FN)
