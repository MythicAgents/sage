#!/usr/bin/env python3
"""Native check: Sage classifies a task by its Mythic completion handler's state, not by the task's status text.

Steps share one run file (JSON, mode 0600). ``readiness`` and ``verify`` only read. ``prepare``, ``run`` and
``cleanup`` are authorized live activity in the current operation: one Sage chat channel, Apollo's container stopped
and started once, and at most two ``reissueTaskHandler`` calls on one finished task. No inference, no target task,
never ``reissueTask``. No password, token, response text or credential value reaches the run file or the output.

  prepare --run-file F --authorized-by TEXT
      Creates one Sage conversation channel backed by the bot's existing channel key (Sage's own credential).
  readiness --run-file F [--task T] [--control C]
      Selects T (a finished task in this operation whose task-stage handler finished, agent status success, with
      output and at least one credential among the operation's 200 newest) and C (a finished success task without
      any handler, with output); checks container parity with the checkout, no open chat request, no handler in
      flight anywhere in the operation, Apollo running, the channel, and that the probe logs in and loads Sage.
  run --run-file F --authorized-by TEXT [--dry-run]
      P0 baseline; P1 stop Apollo, reissueTaskHandler(T), measure in flight; P2 wait for Mythic's dispatch failure,
      measure; P3 start Apollo, reissueTaskHandler(T), wait for it to finish, measure. One attempt per run file.
  verify --run-file F
      Applies the rules below once.
  cleanup --run-file F --authorized-by TEXT
      Archives the channel. Starts Apollo if a run left it stopped.

Measurement. One probe process in the deployed ``sage`` container imports Sage's installed code and logs in as the
operator (password on stdin). Each phase it runs, for T and C, the readers r1..r8 (see READERS) and prints only
classes and booleans. In P1 the check also sends ``/state reconcile <T>`` (no ``apply``) in the channel, so Sage's
own request reads T with Sage's own token. Every phase is bracketed by an evaluator read of Mythic's Postgres
(read-only): T's and C's flags, status, response count and the counts of Mythic's own handler lines for T.

Did-it-run gate, per phase, on both bracket reads (a failure makes the attempt "not run"):
  P0, P3  T: handler function set, started and completed, status success, output. C: no handler, completed,
          status success, output.
  P1      T: started, not completed, one more ``started`` line than terminal lines, status still success.
  P2      T: started, not completed, terminal lines = ``started`` lines, failure lines grew since P1, status success.
  every   C as in P0, and C's readers give the P0 column (positive control). The probe reported for both tasks.
  P1      the ``/state reconcile`` request completed and its reply has a line for T.
Pass rules, written before any run and read once (EXPECTED): every reader gives the phase's value for T; in P1 the
reply's line for T is ``- <T>: not added, task not terminal.``. Run: at most two reissues, Apollo stopped at most
180 s, 600 s wall, zero new Phoenix LLM spans, zero new tasks, no automatic retry.
Verdict: "not run" if any gate or control failed; otherwise "pass" only if every criterion holds. The dry run on
``dev`` is expected to pass its gates and P0/P3, and fail P1 and P2.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("sage_openai_check_for_handler_state", _HERE / "check_openai_responses.py")
cor = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cor
_spec.loader.exec_module(cor)  # type: ignore[union-attr]
nc = cor.nc
REPO_ROOT = cor.REPO_ROOT

PHOENIX_DB = Path.home() / "dev/mythic/InstalledServices/sage/.phoenix/phoenix.db"
SAGE_CONTAINER = "sage"
APOLLO_CONTAINER = "apollo"
POSTGRES_CONTAINER = "mythic_postgres"
PHASES = ("P0", "P1", "P2", "P3")
READERS = ("r1", "r2", "r3", "r4", "r5", "r6", "r7", "r8")
CEILINGS = {"reissues": 2, "apollo_stopped_seconds": 180, "seconds": 600, "llm_spans": 0, "new_tasks": 0}
CHANGED_FILES = (
    "Payload_Type/sage/ai/langgraph/task_evidence.py",
    "Payload_Type/sage/ai/langgraph/mythic_tools.py",
    "Payload_Type/sage/ai/langgraph/state_reconcile.py",
    "Payload_Type/sage/ai/langgraph/task_reconciler.py",
    "Payload_Type/sage/ai/langgraph/step_bounds.py",
    "Payload_Type/sage/ai/langgraph/model.py",
)
MARK = "@@SAGE-HANDLER-CHECK@@"
CREDENTIAL_WINDOW = 200

# What each reader gives for a finished, in-flight and failed handler (amended plan, "Readers measured").
FINISHED = {"r1": {"class": "terminal_success", "settling": False}, "r2": {"classes": ["terminal_success"]},
            "r3": {"terminal": True, "cursor": "evaluate", "class": "terminal_success"},
            "r4": {"class": "terminal_success"}, "r5": {"state": "resolved", "outcome": "completed"},
            "r6": {"cacheable": True}, "r7": {"proved": True}, "r8": {"succeeded": True}}
IN_FLIGHT = {"r1": {"class": "unknown", "settling": True}, "r2": {"classes": ["unknown"]},
             "r3": {"terminal": False, "cursor": "held", "class": "unknown"},
             "r4": {"class": "unknown"}, "r5": {"state": "settling"},
             "r6": {"cacheable": False}, "r7": {"proved": False}, "r8": {"succeeded": False}}
FAILED = {"r1": {"class": "postprocessing_error_with_output", "settling": False},
          "r2": {"classes": ["postprocessing_error_with_output"]},
          "r3": {"terminal": True, "cursor": "evaluate", "class": "postprocessing_error_with_output"},
          "r4": {"class": "postprocessing_error_with_output"},
          "r5": {"state": "resolved", "outcome": "completed_with_agent_error"},
          "r6": {"cacheable": False}, "r7": {"proved": False}, "r8": {"succeeded": False}}
EXPECTED = {"P0": FINISHED, "P1": IN_FLIGHT, "P2": FAILED, "P3": FINISHED}
CONTROL = {key: value for key, value in FINISHED.items() if key != "r2"}  # C has no credentials

REISSUE_HANDLER = """
mutation SageHandlerCheckReissue($id: Int!) { reissueTaskHandler(task_display_id: $id) { status error } }
"""
PAYLOADTYPE_QUERY = """
query SageHandlerCheckApollo { payloadtype(where: {name: {_eq: "apollo"}}) { name container_running } }
"""
CHANNEL_QUERY = """
query SageHandlerCheckChannel($id: Int!) {
  chat_channel_by_pk(id: $id) { id created_by apitokens_id locked archived chat_model operation_id }
}
"""
KEYS_QUERY = """
query SageHandlerCheckKeys($operationId: Int!) {
  apitokens(where: {operation_id: {_eq: $operationId}}) { id name operator_id operation_id scopes token_type active deleted }
}
"""
CREATE_CHANNEL = """
mutation SageHandlerCheckChannelCreate($name: String!, $containerId: Int!, $tokenId: Int!, $metadata: jsonb) {
  chatCreateChannel(name: $name, description: "Sage completion-handler check", channel_type: "ai",
                    chat_container_id: $containerId, chat_model: "Sage", locked: false, ai_metadata: $metadata,
                    apitokens_id: $tokenId) { status error id channel_id }
}
"""
ARCHIVE_CHANNEL = """
mutation SageHandlerCheckArchive($channelId: Int!) { chatUpdateChannel(channel_id: $channelId, archived: true) { status error } }
"""
CHANNEL_KEY_SCOPES = {"apitoken.write", "chat-ai.write"}


# --------------------------------------------------------------------------------------------------
# Pure logic (tested offline)
# --------------------------------------------------------------------------------------------------

_LINE = re.compile(r"\[Mythic task completion: (?P<fn>[^;\]\n]*); task (?P<id>\d+)\] ")
_FAILURE_STARTS = ("failed:", "dispatch failed:", "incomplete after server restart")
_RETRY = "; retry the handler."


def handler_lines(text: Any, function: str, ids: set[int]) -> list[tuple[str, str]]:
    """Mythic's own task-stage lines for this task and function, as (kind, line). Kind: started|finished|failed.

    Independent of Sage's parser (this is the evaluator). Text after the line on the same output is the handler's own
    and is dropped; a line naming another function or task id is not this task's.
    """
    text = text if isinstance(text, str) else ""
    matches = list(_LINE.finditer(text))
    out = []
    for index, match in enumerate(matches):
        if match.group("fn") != function or int(match.group("id")) not in ids:
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        segment = text[match.end():end]
        if segment.startswith("started"):
            out.append(("started", match.group(0) + "started"))
        elif segment.startswith("finished"):
            out.append(("finished", match.group(0) + "finished"))
        elif segment.startswith(_FAILURE_STARTS) and _RETRY in segment:
            line = segment[:segment.index(_RETRY) + len(_RETRY)]
            out.append(("failed", (match.group(0) + line)[:300]))
    return out


def bracket(row: dict[str, Any] | None) -> dict[str, Any]:
    """One evaluator read of a task row, redacted: flags, ids, status, output count and Mythic's own lines for it."""
    row = row or {}
    function = str(row.get("fn") or "")
    ids = {int(row[key]) for key in ("id", "display_id") if type(row.get(key)) is int}
    lines = {"stdout": handler_lines(row.get("stdout"), function, ids) if function else [],
             "stderr": handler_lines(row.get("stderr"), function, ids) if function else []}
    every = lines["stdout"] + lines["stderr"]
    counts = {kind: sum(1 for k, _ in every if k == kind) for kind in ("started", "finished", "failed")}
    return {
        "present": bool(row),
        "display_id": row.get("display_id"), "id": row.get("id"),
        "status": str(row.get("status") or "")[:80], "completed": row.get("completed"),
        "function": function, "started": row.get("started"), "done": row.get("done"),
        "other_stages": bool(row.get("sfn") or row.get("gfn")),
        "responses": int(row.get("responses") or 0),
        "counts": counts,
        "lines": {key: [line for _, line in value] for key, value in lines.items()},
    }


def _success(status: Any) -> bool:
    return str(status or "").strip().casefold() in {"success", "completed"}


def gate_t(phase: str, read: dict[str, Any], previous_failures: int | None = None) -> dict[str, bool]:
    counts = read.get("counts") or {}
    terminal = int(counts.get("finished", 0)) + int(counts.get("failed", 0))
    common = {"present": read.get("present") is True, "function": bool(read.get("function")),
              "status_success": _success(read.get("status")), "completed": read.get("completed") is True,
              "output": int(read.get("responses") or 0) > 0}
    if phase in ("P0", "P3"):
        return {**common, "started": read.get("started") is True, "handler_completed": read.get("done") is True}
    if phase == "P1":
        return {**common, "started": read.get("started") is True, "handler_not_completed": read.get("done") is False,
                "one_attempt_open": int(counts.get("started", 0)) == terminal + 1}
    gate = {**common, "started": read.get("started") is True, "handler_not_completed": read.get("done") is False,
            "attempts_closed": int(counts.get("started", 0)) == terminal and terminal > 0,
            "last_attempt_failed": int(counts.get("failed", 0)) >= 1}
    if previous_failures is not None:
        gate["failure_added"] = int(counts.get("failed", 0)) > previous_failures
    return gate


def gate_c(read: dict[str, Any]) -> dict[str, bool]:
    return {"present": read.get("present") is True, "no_handler": not read.get("function")
            and not read.get("other_stages"), "completed": read.get("completed") is True,
            "status_success": _success(read.get("status")), "output": int(read.get("responses") or 0) > 0}


def compare(measured: dict[str, Any] | None, expected: dict[str, dict[str, Any]]) -> dict[str, bool]:
    """Per reader: every expected key holds in the probe's report for that reader."""
    measured = measured or {}
    out = {}
    for reader, want in expected.items():
        got = measured.get(reader)
        out[reader] = isinstance(got, dict) and "error" not in got and all(got.get(k) == v for k, v in want.items())
    return out


def reconcile_line(reply: str, task_id: int) -> str:
    prefix = f"- {task_id}:"
    return next((line.strip() for line in str(reply or "").splitlines() if line.strip().startswith(prefix)), "")


def grade_phase(phase: str, record: dict[str, Any], previous_failures: int | None = None) -> dict[str, Any]:
    brackets = record.get("brackets") or []
    gates: dict[str, bool] = {}
    for index, pair in enumerate(brackets):
        for key, ok in gate_t(phase, pair.get("T") or {}, previous_failures).items():
            gates[f"T.{key}.{index}"] = ok
        for key, ok in gate_c(pair.get("C") or {}).items():
            gates[f"C.{key}.{index}"] = ok
    gates["two_bracket_reads"] = len(brackets) == 2
    measured = record.get("measured") or {}
    gates["probe_reported"] = isinstance(measured.get("T"), dict) and isinstance(measured.get("C"), dict)
    control = compare(measured.get("C"), CONTROL)
    gates.update({f"C.control.{reader}": ok for reader, ok in control.items()})
    criteria = compare(measured.get("T"), EXPECTED[phase])
    if phase == "P1":
        chat = record.get("reconcile") or {}
        line = reconcile_line(chat.get("reply", ""), int(record.get("task_id") or 0))
        gates["reconcile_completed"] = chat.get("status") == "complete"
        gates["reconcile_names_T"] = bool(line)
        criteria["reconcile_refuses_in_flight"] = line == f"- {record.get('task_id')}: not added, task not terminal."
    return {"gate": all(gates.values()), "gates": gates, "criteria": criteria}


def grade_run(run: dict[str, Any]) -> dict[str, Any]:
    phases = run.get("phases") or {}
    graded: dict[str, Any] = {}
    previous_failures = None
    for phase in PHASES:
        record = phases.get(phase)
        if record is None:
            graded[phase] = {"gate": False, "gates": {"ran": False}, "criteria": {}}
            continue
        graded[phase] = grade_phase(phase, record, previous_failures if phase == "P2" else None)
        if phase == "P1":
            last = (record.get("brackets") or [{}])[-1].get("T") or {}
            previous_failures = int((last.get("counts") or {}).get("failed", 0))
    totals = run.get("totals") or {}
    ceilings = {key: isinstance(totals.get(key), (int, float)) and totals[key] <= limit
                for key, limit in CEILINGS.items()}
    ceilings["no_stop"] = not run.get("stopped")
    ran = all(item["gate"] for item in graded.values())
    passed = ran and all(ceilings.values()) and all(all(item["criteria"].values()) for item in graded.values())
    verdict = "pass" if passed else ("fail" if ran else "not run")
    return {"verdict": verdict, "phases": graded, "ceilings": ceilings, "dry_run": bool(run.get("dry_run"))}


# --------------------------------------------------------------------------------------------------
# Evaluator read (Mythic's Postgres, read-only)
# --------------------------------------------------------------------------------------------------

def _sql(statement: str) -> list[dict[str, Any]]:
    command = ["docker", "exec", "-i", POSTGRES_CONTAINER, "sh", "-c",
               'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -v ON_ERROR_STOP=1']
    done = subprocess.run(command, input=f"BEGIN READ ONLY;\n{statement}\nCOMMIT;\n", capture_output=True, text=True,
                          timeout=30)
    if done.returncode != 0:
        raise RuntimeError(f"evaluator read failed ({done.returncode})")
    return [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]


_ROW = ("id, display_id, operation_id, callback_id, status, completed, completed_callback_function AS fn, "
        "completed_callback_function_started AS started, completed_callback_function_completed AS done, "
        "subtask_callback_function AS sfn, group_callback_function AS gfn, stdout, stderr, "
        "(SELECT count(*) FROM response r WHERE r.task_id = t.id) AS responses")


def evaluator_read(operation_id: int, task_ids: dict[str, int]) -> dict[str, Any]:
    ids = ",".join(str(int(v)) for v in task_ids.values())
    rows = _sql(f"SELECT row_to_json(x) FROM (SELECT {_ROW} FROM task t WHERE t.operation_id = {int(operation_id)} "
                f"AND t.display_id IN ({ids})) x;")
    by_id = {row.get("display_id"): row for row in rows}
    return {label: bracket(by_id.get(int(task_id))) for label, task_id in task_ids.items()}


def handlers_in_flight(operation_id: int) -> int:
    rows = _sql("SELECT row_to_json(x) FROM (SELECT count(*) AS n FROM task WHERE operation_id = "
                f"{int(operation_id)} AND completed AND ((completed_callback_function_started AND NOT "
                "completed_callback_function_completed) OR (subtask_callback_function_started AND NOT "
                "subtask_callback_function_completed) OR (group_callback_function_started AND NOT "
                "group_callback_function_completed))) x;")
    return int(rows[0]["n"]) if rows else -1


def candidate_tasks(operation_id: int) -> dict[str, list[dict[str, Any]]]:
    op = int(operation_id)
    handler = _sql(
        "SELECT row_to_json(x) FROM (SELECT t.display_id, t.callback_id, t.completed_callback_function AS fn, "
        "(SELECT count(*) FROM credential c WHERE c.task_id = t.id AND NOT c.deleted AND c.id IN (SELECT id FROM "
        f"credential WHERE operation_id = {op} AND NOT deleted ORDER BY id DESC LIMIT {CREDENTIAL_WINDOW})) AS creds "
        f"FROM task t WHERE t.operation_id = {op} AND t.completed AND t.completed_callback_function <> '' "
        "AND t.completed_callback_function_started AND t.completed_callback_function_completed "
        "AND t.subtask_callback_function = '' AND t.group_callback_function = '' "
        "AND lower(t.status) IN ('success', 'completed') AND EXISTS (SELECT 1 FROM response r WHERE r.task_id = t.id) "
        "ORDER BY t.display_id DESC) x;")
    plain = _sql(
        "SELECT row_to_json(x) FROM (SELECT t.display_id, t.callback_id FROM task t WHERE t.operation_id = "
        f"{op} AND t.completed AND t.completed_callback_function = '' AND t.subtask_callback_function = '' "
        "AND t.group_callback_function = '' AND t.parent_task_id IS NULL AND lower(t.status) IN ('success', 'completed') "
        "AND EXISTS (SELECT 1 FROM response r WHERE r.task_id = t.id) ORDER BY t.display_id DESC LIMIT 20) x;")
    return {"handler": handler, "plain": plain}


# --------------------------------------------------------------------------------------------------
# The probe: Sage's installed readers in the deployed container
# --------------------------------------------------------------------------------------------------

PROBE = r'''
import asyncio, json, os, sys
from datetime import datetime, timezone
MARK = "@@SAGE-HANDLER-CHECK@@"
sys.path.insert(0, "/Mythic")
from dotenv_bootstrap import load_sage_dotenv
load_sage_dotenv("/Mythic")


def say(payload):
    sys.stdout.write(MARK + json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


async def guard(coro):
    try:
        return await coro
    except Exception as error:
        return {"error": type(error).__name__}


async def main():
    setup = json.loads(sys.stdin.readline())
    from mythic import mythic
    from ai.langgraph import mythic_tools as mt
    from ai.langgraph import (effect_observations, operation_context, state_reconcile, step_bounds,
                              step_references, task_evidence)
    client = await mythic.login(server_ip=os.environ.get("NGINX_HOST", "127.0.0.1"),
                                server_port=int(os.environ.get("NGINX_PORT", 7443)),
                                ssl=os.environ.get("NGINX_SSL", "true").lower() in ("true", "1", "yes"),
                                username=setup["user"], password=setup["password"])
    setup.pop("password", None)
    operation = (await operation_context.resolve_operation(client))[0]
    tools = mt.MythicTools(operation_id=operation, preauth_client=client)
    await tools.login()
    tasks = {}
    for label, task_id in setup["tasks"].items():
        rows = (await mythic.execute_custom_query(client, "query($id:Int!){ task(where:{display_id:{_eq:$id}, "
                "operation_id:{_eq:%d}}){ display_id command { cmd } callback { display_id } } }" % int(operation),
                variables={"id": int(task_id)})).get("task") or []
        row = rows[0] if len(rows) == 1 else {}
        tasks[label] = {"id": int(task_id), "cmd": ((row.get("command") or {}).get("cmd")),
                        "cb": ((row.get("callback") or {}).get("display_id"))}

    async def r1(t):
        tools._task_records = {}
        await tools._observe_task_record(t["id"], t["cb"])
        cls, record = tools._task_classification(t["id"])
        return {"class": cls, "settling": task_evidence.is_settling(record) if record is not None else None,
                "recorded": record is not None}

    async def r2(t):
        now = datetime.now(timezone.utc).isoformat()
        creds = await tools._fetch_credentials_cached(now, force=True)
        mine = [c for c in creds or [] if isinstance(c, dict) and (c.get("task") or {}).get("display_id") == t["id"]]
        return {"count": len(mine), "classes": sorted({tools._credential_task_classification(c["task"]) for c in mine})}

    async def r3(t):
        batch = await state_reconcile.fetch_operation_tasks(client, operation, t["id"] - 1, [], limit=1)
        step = state_reconcile.plan_cursor(t["id"] - 1, [], batch)
        cursor = ("evaluate" if any(x.get("display_id") == t["id"] for x in step.evaluate)
                  else "held" if t["id"] in step.held_added else "neither")
        task, reason = await state_reconcile.fetch_cited_task(client, operation, t["id"])
        rows, _ = await tools._task_output_rows(t["id"])
        has_output = any(str((r or {}).get("response_text") or "").strip() for r in rows or [] if isinstance(r, dict))
        record = task_evidence.task_record_from_row(task, has_output=has_output)
        return {"terminal": bool(task) and state_reconcile.is_terminal(task), "cursor": cursor,
                "class": task_evidence.classify_task(record), "reason": reason}

    async def r4(t):
        task, _ = await state_reconcile.fetch_cited_task(client, operation, t["id"])
        return {"class": effect_observations.normalize_task(task).get("task_classification")}

    async def r5(t):
        tools._resolved_deferred_tasks = {}
        tools._deferred_task_observation = None
        tools._deferred_task_receipt = {"command": t["cmd"], "callback_display_id": t["cb"],
                                        "task_display_id": t["id"], "request_id": tools._current_request_id(),
                                        "observation_status": "unknown", "parameters_text": "", "task_status": ""}
        try:
            await tools._resolve_deferred_task_receipt()
            state = tools._deferred_task_state(t["id"])
        finally:
            tools._deferred_task_receipt = None
            tools._deferred_task_observation = None
        return {"state": state.get("state"), "outcome": state.get("outcome")}

    async def r6(t):
        return {"cacheable": await tools._is_task_completed(t["id"])}

    async def r7(t):
        state = await tools._supervised_task_state(t["id"], t["cb"], t["cmd"])
        receipt = {"task_id": t["id"], "callback_id": t["cb"], "command": t["cmd"], **state, "output_success": True}
        status, _detail = mt._collection_task_receipt_failure(receipt, t["cb"], t["cmd"])
        return {"proved": status == "", "status": status, "observed": state.get("task_completed") is not None}

    async def r8(t):
        records = await tools._step_task_records([t["id"]])
        rows, _ = await tools._task_output_rows(t["id"])
        reference = step_references.task_reference(t["id"], records.get(t["id"]), rows)
        return {"succeeded": step_bounds.task_succeeded(reference), "read": reference.get("read")}

    readers = {"r1": r1, "r2": r2, "r3": r3, "r4": r4, "r5": r5, "r6": r6, "r7": r7, "r8": r8}
    say({"ready": True, "tasks": {k: {"cmd": bool(v["cmd"]), "cb": v["cb"] is not None} for k, v in tasks.items()}})
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line or line.strip() == "quit":
            break
        report = {}
        for label, t in tasks.items():
            report[label] = {name: await guard(fn(t)) for name, fn in readers.items()}
        say({"measured": report})


try:
    asyncio.run(main())
except Exception as error:
    say({"fatal": type(error).__name__})
'''


class Probe:
    """One long-lived probe in the Sage container; nothing but its marked lines is read back."""

    def __init__(self, user: str, password: str, tasks: dict[str, int]):
        self.proc = subprocess.Popen(["docker", "exec", "-i", "-w", "/Mythic", SAGE_CONTAINER, "python3", "-c", PROBE],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, bufsize=1)
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"user": user, "password": password, "tasks": tasks}) + "\n")
        self.proc.stdin.flush()

    def _next(self, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        assert self.proc.stdout is not None
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                return {"fatal": "probe exited"}
            if line.startswith(MARK):
                return json.loads(line[len(MARK):])
        return {"fatal": "probe timed out"}

    def ready(self, timeout: float = 120) -> dict[str, Any]:
        return self._next(timeout)

    def measure(self, timeout: float = 60) -> dict[str, Any]:
        assert self.proc.stdin is not None
        self.proc.stdin.write("measure\n")
        self.proc.stdin.flush()
        reply = self._next(timeout)
        return reply.get("measured") if isinstance(reply.get("measured"), dict) else {"fatal": reply.get("fatal")}

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.write("quit\n")
                self.proc.stdin.flush()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


# --------------------------------------------------------------------------------------------------
# Live steps
# --------------------------------------------------------------------------------------------------

def _identity() -> dict[str, Any]:
    import hashlib

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(REPO_ROOT), *args], check=True, capture_output=True,
                              text=True).stdout.strip()
    return {"branch": git("rev-parse", "--abbrev-ref", "HEAD"), "head": git("rev-parse", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--", "Payload_Type/sage")),
            "files": {path: hashlib.sha256((REPO_ROOT / path).read_bytes()).hexdigest() for path in CHANGED_FILES}}


async def _q(client: Any, query: str, **variables: Any) -> dict[str, Any]:
    return await cor._query(client, query, **variables)


def _docker(*args: str) -> int:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120).returncode


def _container_running(name: str) -> bool:
    done = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name], capture_output=True, text=True)
    return done.stdout.strip() == "true"


async def _apollo_online(client: Any) -> bool:
    rows = (await _q(client, PAYLOADTYPE_QUERY)).get("payloadtype") or []
    return any(row.get("container_running") is True for row in rows)


async def _reissue(client: Any, run: dict[str, Any], task_id: int) -> dict[str, Any]:
    run["totals"]["reissues"] = int(run["totals"].get("reissues", 0)) + 1
    if run["totals"]["reissues"] > CEILINGS["reissues"]:
        raise RuntimeError("reissue ceiling reached")
    return (await _q(client, REISSUE_HANDLER, id=int(task_id))).get("reissueTaskHandler") or {}


async def _send(client: Any, channel_id: int, text: str) -> dict[str, Any]:
    sent = await nc.create_message(client, channel_id, text)
    request_id = int(sent["chat_request_id"])
    deadline = time.monotonic() + 60
    rows = await cor.request_rows(client, request_id)
    while rows.get("status") not in cor.TERMINAL and time.monotonic() < deadline:
        await asyncio.sleep(1)
        rows = await cor.request_rows(client, request_id)
    reply = "\n".join(str(m.get("message") or "") for m in rows.get("messages") or [] if m.get("author_type") == "ai")
    return {"request_id": request_id, "status": rows.get("status"), "reply": reply}


async def _wait_for(predicate, timeout: float, every: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(every)
    return False


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------

async def cmd_prepare(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("fixture"):
        raise SystemExit("this run file already holds a fixture")
    operation_id = int(client.current_operation_id)
    bot_id = int((await nc.resolve_operation_bot(client))["id"])
    keys = list((await _q(client, KEYS_QUERY, operationId=operation_id)).get("apitokens") or [])
    bot_keys = [k for k in nc.usable_bot_tokens(keys, operator_id=bot_id, operation_id=operation_id,
                                                scopes=CHANNEL_KEY_SCOPES) if k.get("token_type") == "api"]
    if not bot_keys:
        raise SystemExit("the bot has no active normal channel key in this operation")
    container = nc.select_chat_container(await _q(client, nc.READINESS_QUERY))
    metadata = {"config": {"mode": "conversation"}, "channel_metadata_display": {"display": "expanded; max=15"}}
    made = (await _q(client, CREATE_CHANNEL, name=f"Completion handler check {int(time.time())}",
                     containerId=int(container["id"]), tokenId=int(bot_keys[0]["id"]), metadata=metadata)
            ).get("chatCreateChannel") or {}
    if made.get("status") != "success":
        raise SystemExit(f"channel creation failed: {made.get('error')}")
    run["fixture"] = {"authorized_by": args.authorized_by, "prepared_at": time.time(), "operation_id": operation_id,
                      "bot_id": bot_id, "bot_key_id": int(bot_keys[0]["id"]),
                      "channel": int(made.get("channel_id") or made.get("id"))}
    return run["fixture"]


def _select(candidates: dict[str, list[dict[str, Any]]], task: int | None, control: int | None) -> tuple[Any, Any]:
    handler = [row for row in candidates["handler"] if int(row.get("creds") or 0) > 0]
    t = next((row for row in handler if task is None or row["display_id"] == task), None)
    plain = candidates["plain"]
    same = [row for row in plain if t is not None and row.get("callback_id") == t.get("callback_id")]
    c = next((row for row in (same or plain) if control is None or row["display_id"] == control), None)
    if control is not None and c is None:
        c = next((row for row in plain if row["display_id"] == control), None)
    return t, c


async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    fixture = run.get("fixture") or {}
    if not fixture:
        raise SystemExit("no fixture in this run file; run prepare first")
    operation_id = int(fixture["operation_id"])
    t, c = _select(candidate_tasks(operation_id), args.task, args.control)
    deployment = subprocess.run([str(REPO_ROOT / ".venv/bin/python"),
                                 str(REPO_ROOT / "skills/sage-goad-reset/scripts/sage_deployment.py"),
                                 "--mode", "container", "parity"], capture_output=True, text=True, cwd=REPO_ROOT)
    parity = json.loads(deployment.stdout or "{}") if deployment.returncode in (0, 1) else {}
    channel = (await _q(client, CHANNEL_QUERY, id=int(fixture["channel"]))).get("chat_channel_by_pk") or {}
    report: dict[str, Any] = {
        "identity": _identity(),
        "container_parity": bool(parity.get("ready")),
        "open_requests": len((await _q(client, cor.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
        "handlers_in_flight": handlers_in_flight(operation_id),
        "apollo_container": _container_running(APOLLO_CONTAINER),
        "apollo_online": await _apollo_online(client),
        "phoenix_readable": PHOENIX_DB.is_file(),
        "task": t and {"display_id": t["display_id"], "function": t["fn"], "credentials_in_window": t["creds"]},
        "control": c and {"display_id": c["display_id"]},
        "channel": {"id": channel.get("id"), "key_is_bot": channel.get("apitokens_id") == fixture["bot_key_id"],
                    "unlocked": channel.get("locked") is False, "archived": bool(channel.get("archived")),
                    "profile": channel.get("chat_model")},
    }
    probe_ready: dict[str, Any] = {}
    if t and c:
        probe = Probe(nc.DEFAULT_USER, nc.resolve_password(None), {"T": t["display_id"], "C": c["display_id"]})
        try:
            probe_ready = probe.ready()
        finally:
            probe.close()
    report["probe"] = {"ready": probe_ready.get("ready") is True, "tasks": probe_ready.get("tasks"),
                       "fatal": probe_ready.get("fatal")}
    tasks_ok = all((probe_ready.get("tasks") or {}).get(k, {}).get("cmd") and
                   (probe_ready.get("tasks") or {}).get(k, {}).get("cb") for k in ("T", "C"))
    report["ready"] = bool(
        report["container_parity"] and not report["identity"]["dirty"] and report["open_requests"] == 0
        and report["handlers_in_flight"] == 0 and report["apollo_container"] and report["apollo_online"]
        and report["phoenix_readable"] and t and c and report["probe"]["ready"] and tasks_ok
        and report["channel"]["key_is_bot"] and report["channel"]["unlocked"] and not report["channel"]["archived"]
        and report["channel"]["profile"] == "Sage"
    )
    run["readiness"] = report
    return report


async def _phase(probe: Probe, run: dict[str, Any], name: str, ids: dict[str, int], operation_id: int,
                 chat: Any = None) -> dict[str, Any]:
    record: dict[str, Any] = {"task_id": ids["T"], "brackets": [], "started_at": time.time()}
    run["phases"][name] = record
    record["brackets"].append(evaluator_read(operation_id, ids))
    if chat is not None:
        measured, reconcile = await asyncio.gather(asyncio.to_thread(probe.measure), chat())
        record["reconcile"] = {"request_id": reconcile["request_id"], "status": reconcile["status"],
                               "reply": reconcile_line(reconcile["reply"], ids["T"])}
    else:
        measured = await asyncio.to_thread(probe.measure)
    record["measured"] = measured
    record["brackets"].append(evaluator_read(operation_id, ids))
    record["seconds"] = round(time.time() - record["started_at"], 1)
    return record


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    readiness = run.get("readiness") or {}
    if not readiness.get("ready"):
        raise SystemExit("readiness has not passed in this run file")
    if run.get("phases"):
        raise SystemExit("this run file already holds an attempt; a new attempt needs a new run file")
    fixture = run["fixture"]
    operation_id = int(fixture["operation_id"])
    ids = {"T": int(readiness["task"]["display_id"]), "C": int(readiness["control"]["display_id"])}
    run.update(authorized_by=args.authorized_by, identity=_identity(), dry_run=bool(args.dry_run),
               started_at=time.time(), phases={}, totals={"reissues": 0}, actions=[])
    started = time.monotonic()
    phoenix_start, task_start = cor.phoenix_mark(PHOENIX_DB), await cor._max_task(client)
    probe = Probe(nc.DEFAULT_USER, nc.resolve_password(None), ids)
    stopped_at: float | None = None
    stopped_total = 0.0
    try:
        ready = probe.ready()
        if ready.get("ready") is not True:
            raise RuntimeError(f"probe not ready ({ready.get('fatal')})")
        await _phase(probe, run, "P0", ids, operation_id)

        if _docker("stop", APOLLO_CONTAINER) != 0 or _container_running(APOLLO_CONTAINER):
            raise RuntimeError("Apollo's container did not stop")
        stopped_at = time.monotonic()
        run["actions"].append({"action": "stop_apollo", "at": time.time()})
        reissue = await _reissue(client, run, ids["T"])
        run["actions"].append({"action": "reissue_handler", "phase": "P1", "status": reissue.get("status"),
                               "error": str(reissue.get("error") or "")[:200], "at": time.time()})
        if reissue.get("status") != "success":
            raise RuntimeError("reissueTaskHandler refused in P1")

        async def claimed() -> bool:
            return evaluator_read(operation_id, {"T": ids["T"]})["T"].get("started") is True
        if not await _wait_for(claimed, 10, every=0.5):
            raise RuntimeError("Mythic did not claim the handler within 10 s")
        await _phase(probe, run, "P1", ids, operation_id,
                     chat=lambda: _send(client, int(fixture["channel"]), f"/state reconcile {ids['T']}"))

        async def failed() -> bool:
            read = evaluator_read(operation_id, {"T": ids["T"]})["T"]
            counts = read["counts"]
            return (read.get("done") is False and counts["failed"] >= 1
                    and counts["started"] == counts["finished"] + counts["failed"])
        if not await _wait_for(failed, 120, every=3.0):
            raise RuntimeError("Mythic did not record the dispatch failure within 120 s")
        await _phase(probe, run, "P2", ids, operation_id)

        if _docker("start", APOLLO_CONTAINER) != 0:
            raise RuntimeError("Apollo's container did not start")
        stopped_total += time.monotonic() - stopped_at
        stopped_at = None
        run["actions"].append({"action": "start_apollo", "at": time.time()})

        async def online() -> bool:
            return _container_running(APOLLO_CONTAINER) and await _apollo_online(client)
        if not await _wait_for(online, 90):
            raise RuntimeError("Mythic did not show Apollo online within 90 s")
        await asyncio.sleep(5)  # Apollo's consumer queues are declared shortly after the container reports in
        reissue = await _reissue(client, run, ids["T"])
        run["actions"].append({"action": "reissue_handler", "phase": "P3", "status": reissue.get("status"),
                               "error": str(reissue.get("error") or "")[:200], "at": time.time()})
        if reissue.get("status") != "success":
            raise RuntimeError("reissueTaskHandler refused in P3")

        async def finished() -> bool:
            return evaluator_read(operation_id, {"T": ids["T"]})["T"].get("done") is True
        if not await _wait_for(finished, 60):
            raise RuntimeError("the handler did not finish within 60 s")
        await _phase(probe, run, "P3", ids, operation_id)
    except Exception as exc:  # stop on the first failure; no automatic retry
        run["stopped"] = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        probe.close()
        if stopped_at is not None:
            if _docker("start", APOLLO_CONTAINER) == 0:
                run["actions"].append({"action": "start_apollo_after_stop", "at": time.time()})
            stopped_total += time.monotonic() - stopped_at
        run["totals"].update(
            seconds=round(time.monotonic() - started, 1),
            apollo_stopped_seconds=round(stopped_total, 1),
            llm_spans=len(cor.model_spans(PHOENIX_DB, phoenix_start)),
            new_tasks=await cor._max_task(client) - task_start,
            open_requests=len((await _q(client, cor.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
            apollo_running=_container_running(APOLLO_CONTAINER),
        )
        run["finished_at"] = time.time()
    return {"phases": sorted(run["phases"]), "totals": run["totals"], "stopped": run.get("stopped")}


async def cmd_verify(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already read; a result is read once")
    run["verify"] = grade_run(run)
    return run["verify"]


async def cmd_cleanup(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    done: dict[str, Any] = {"authorized_by": args.authorized_by}
    channel = (run.get("fixture") or {}).get("channel")
    if channel:
        done["archived"] = (await _q(client, ARCHIVE_CHANNEL, channelId=int(channel))).get("chatUpdateChannel")
    if not _container_running(APOLLO_CONTAINER):
        done["apollo_started"] = _docker("start", APOLLO_CONTAINER) == 0
    run["cleanup"] = done
    return done


async def _main(args: argparse.Namespace) -> int:
    run_path = Path(args.run_file)
    run = cor._load(run_path)
    if run.get("steps") == {}:
        run.pop("steps")  # the shared loader's empty default
    if args.command == "verify":
        result = await cmd_verify(None, run, args)
        cor._save(run_path, run)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0
    client = await nc.login()
    handlers = {"prepare": cmd_prepare, "readiness": cmd_readiness, "run": cmd_run, "cleanup": cmd_cleanup}
    try:
        result = await handlers[args.command](client, run, args)
    finally:
        cor._save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "readiness", "run", "verify", "cleanup"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        if name in {"prepare", "run", "cleanup"}:
            command.add_argument("--authorized-by", required=True, help="the operator's authorization for this step")
        if name == "readiness":
            command.add_argument("--task", type=int, default=None, help="T's display id (default: newest candidate)")
            command.add_argument("--control", type=int, default=None, help="C's display id (default: newest on T's callback)")
        if name == "run":
            command.add_argument("--dry-run", action="store_true", help="label this attempt a dry run")
    return parser


def main() -> None:
    sys.exit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
