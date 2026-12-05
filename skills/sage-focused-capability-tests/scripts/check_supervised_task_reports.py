#!/usr/bin/env python3
"""Check: a supervised task's native card and saved tool event report the task by the command it was requested for.

A payload may rename a task while Mythic creates it (Apollo records a requested `dcsync` as `execute_pe`). The claim is
that the rename cannot change what Sage reports for that task: the native card and the saved tool event match the
task's own Mythic completion and status, and a task that cannot be identified cannot supply a success.

The trigger is a stored task row, so the check needs no model, no target task and no reset. It replays a retained
request's recorded task rows through the Sage code under test, in isolation, and reads what that code wrote.

  cases --source RUN_DIR --request-record NAME --incident-task N --control-task N --out CASES
      Read-only. Loads the run's slim Mythic task export (RUN_DIR/records.json) and the request's sealed decision
      record (RUN_DIR/NAME.jsonl, checked against RUN_DIR/NAME.seal.json). Writes the incident and the control as
      recorded (display ID, callback, requested and recorded command, completed, status, saved terminal phase), plus
      one-field variants of the incident, each labelled synthetic. Issued parameters and task output are synthetic.
  replay --cases CASES --target container|local [--container NAME] [--sage-root PATH] --out RESULTS
      Runs one replay program in the target's Python against the target's Sage code. container: `docker exec` into
      the deployed Sage container (cwd /Mythic), after `sage_deployment.py --mode container parity` reports ready.
      local: this repo's .venv Python with cwd PATH/Payload_Type/sage (a checkout or scratch worktree).
      Isolation: Mythic's GraphQL (the task-state and task-record queries), task creation and output wait are served
      from each case's row; the chat's send is captured; Sage's database, state, observation and trajectory paths
      point at a fresh temp dir, under an explicit isolated engagement namespace. The pre-issue turn-authority and
      contract-binding checks are stood in (they decided before the recorded task existed); the engagement gate,
      issue path, task-state reader, execution event, card owner, request ledger, card serializer and decision-record
      writer run as deployed. The program makes no Mythic, target, model or network call, and writes nothing outside
      its temp dir.
  verify --cases CASES --results RESULTS --expect-ref REF
      Applies the gate and the pass rules below once and prints the verdict with each criterion.

Did-it-run gate (read before the pass rules; a failed gate is `not_run`, never a failed attempt):
  G1 Source: the seal verifies; the incident was recorded with requested != recorded command, completed, success,
     and a saved terminal event; the control was recorded with requested == recorded command, completed, success,
     and a saved terminal phase `completed`, on the same callback and request.
  G2 Code identity and isolation: the replay imported the reporting files (mythic_tools.py, model.py, streaming.py,
     decision_record.py) whose SHA-256 equal REF's; for the container target, parity also reported ready; every
     case sealed its own request record inside the replay's temp dir.
  G3 Positive control: the control case's card is `completed`, its saved terminal phase is `completed`, and it left
     no deferral.

Pass rules (the change's own effect; all must hold):
  P1 Incident: card status `completed` with no failed-tool sentence, saved terminal phase `completed`, no deferral,
     and the reader's observed recorded command equals the source's recorded command.
  P2 Completed with error (synthetic): card `error`, saved phase `error`, no deferral.
  P3 Unfinished (synthetic): card `error`, saved phase `error`, a deferral receipt `pending` with status `processing`.
  P4 Identity controls (synthetic; each changes one field of the incident row): another task, another callback,
     another requested command under a displayed name equal to the request, a missing requested-command relation,
     duplicate rows. Each: card `error`, saved phase `error`, deferral receipt `unknown`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOYMENT = REPO_ROOT / "skills" / "sage-goad-reset" / "scripts" / "sage_deployment.py"
REPORTING_FILES = (
    "ai/langgraph/mythic_tools.py",
    "ai/langgraph/model.py",
    "sage_chat/streaming.py",
    "ai/langgraph/decision_record.py",
)
SYNTHETIC_OUTPUT = "[*] synthetic task output\n[*] Process exited"
SYNTHETIC_PARAMETERS = {
    "dcsync": {"Domain": "domain.example", "User": "EXAMPLE\\account", "DC": "dc01.domain.example"},
}
RESULT_MARKER = "TASK_REPORT_REPLAY_RESULTS="


# --- cases ------------------------------------------------------------------------------------------------------------


def _sealed_events(run_dir: Path, name: str) -> list[dict]:
    record = run_dir / f"{name}.jsonl"
    seal = json.loads((run_dir / f"{name}.seal.json").read_text())
    digest = hashlib.sha256(record.read_bytes()).hexdigest()
    if digest != seal.get("record_sha256"):
        raise SystemExit(f"seal mismatch for {record.name}")
    return [json.loads(line)["event"] for line in record.read_text().splitlines() if line.strip()]


def _saved_terminal(events: list[dict], callback: int, task: int) -> str:
    call_id = f"mythic-task:{callback}:{task}"
    phases = [event["phase"] for event in events
              if event.get("kind") == "tool" and (event.get("metadata") or {}).get("tool_call_id") == call_id]
    terminals = [phase for phase in phases if phase != "started"]
    return terminals[-1] if terminals else ""


def _callback_of(events: list[dict], task: int) -> int | None:
    for event in events:
        call_id = str((event.get("metadata") or {}).get("tool_call_id") or "")
        parts = call_id.split(":")
        if event.get("kind") == "tool" and len(parts) == 3 and parts[0] == "mythic-task" and parts[2] == str(task):
            return int(parts[1])
    return None


def _recorded(records: dict, events: list[dict], task: int) -> dict:
    rows = [row for row in records.get("tasks", []) if row.get("display_id") == task]
    if len(rows) != 1:
        raise SystemExit(f"task {task}: expected one exported row, found {len(rows)}")
    row = rows[0]
    callback = _callback_of(events, task)
    return {
        "display_id": task,
        "callback_display_id": callback,
        "requested": row.get("requested"),
        "command_name": row.get("command_name"),
        "completed": row.get("completed"),
        "status": row.get("status"),
        "saved_terminal_phase": _saved_terminal(events, callback, task) if callback is not None else "",
    }


def _row(recorded: dict, **changes) -> dict:
    row = {
        "display_id": recorded["display_id"],
        "completed": recorded["completed"],
        "status": recorded["status"],
        "command_name": recorded["command_name"],
        "command": {"cmd": recorded["requested"]},
        "callback": {"display_id": recorded["callback_display_id"]},
    }
    row.update(changes)
    return row


def build_cases(run_dir: Path, request_record: str, incident_task: int, control_task: int) -> dict:
    records = json.loads((run_dir / "records.json").read_text())
    events = _sealed_events(run_dir, request_record)
    incident = _recorded(records, events, incident_task)
    control = _recorded(records, events, control_task)

    def case(case_id: str, recorded: dict, rows: list, *, synthetic: str = "") -> dict:
        command = recorded["requested"]
        return {"id": case_id, "recorded": recorded, "rows": rows, "synthetic": synthetic,
                "issued": {"command": command, "parameters": SYNTHETIC_PARAMETERS.get(command, "")}}

    other = "whoami" if incident["requested"] != "whoami" else "hostname"
    return {
        "source": {"run_dir": str(run_dir), "request_record": request_record, "seal_verified": True},
        "cases": [
            case("control", control, [_row(control)]),
            case("incident", incident, [_row(incident)]),
            case("completed_error", incident, [_row(incident, status="error")], synthetic="status error"),
            case("unfinished", incident, [_row(incident, completed=False, status="processing")],
                 synthetic="completed false, status processing"),
            case("other_task", incident, [_row(incident, display_id=incident["display_id"] + 1)],
                 synthetic="row for another task"),
            case("other_callback", incident,
                 [_row(incident, callback={"display_id": incident["callback_display_id"] + 1})],
                 synthetic="row on another callback"),
            case("other_requested_command", incident,
                 [_row(incident, command={"cmd": other}, command_name=incident["requested"])],
                 synthetic="requested for another command; displayed name equals the request"),
            case("missing_relation", incident, [_row(incident, command=None)],
                 synthetic="no requested-command relation"),
            case("duplicate_rows", incident, [_row(incident), _row(incident)], synthetic="two rows"),
        ],
    }


# --- replay -----------------------------------------------------------------------------------------------------------

# Runs inside the target's Python, cwd = the Sage package root. Reads the cases on stdin; prints one result line.
REPLAY_PROGRAM = r'''
import asyncio, copy, hashlib, json, os, sys, tempfile
scratch = tempfile.mkdtemp(prefix="task-report-replay-")
os.environ["SAGE_DATABASE_PATH"] = os.path.join(scratch, "sage.db")
os.environ["SAGE_ENGAGEMENT_STATE_DIR"] = os.path.join(scratch, "state")
# The supported offline binding for a session without a Mythic operation: an explicit isolated namespace.
os.environ["SAGE_ENGAGEMENT_ID"] = "task-report-replay-isolated"
os.environ["SAGE_EVAL_OBSERVATIONS_DIR"] = os.path.join(scratch, "observations")
os.environ["SAGE_TRAJECTORY_STORE"] = os.path.join(scratch, "trajectory", "transitions.jsonl")
sys.path.insert(0, os.getcwd())
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from ai.langgraph import mythic_tools, model as model_module, decision_record
from ai.langgraph.mythic_tools import MythicTools, _task_issuance_receipt_context
from ai.langgraph.request_events import RequestEventLedger
from sage_chat import streaming
from sage_chat.headless import build_chat_request

FILES = {"ai/langgraph/mythic_tools.py": mythic_tools.__file__, "ai/langgraph/model.py": model_module.__file__,
         "sage_chat/streaming.py": streaming.__file__, "ai/langgraph/decision_record.py": decision_record.__file__}
payload = json.loads(sys.stdin.read())
OUTPUT = payload["output"]

class Chat:
    def __init__(self):
        self.sent = []
    async def send_response(self, request, *, response_key, content, status, complete, metadata):
        self.sent.append({"content": content, "complete": complete, "metadata": copy.deepcopy(metadata)})

async def replay(case, index):
    recorded = case["recorded"]
    request_id = f"chat:900:request:{index}"
    chat = Chat()
    model = object.__new__(model_module.Model)
    model._request_event_ledger = RequestEventLedger(request_id)
    model._response_emitter = streaming.ChatStreamEmitter(chat, build_chat_request("replay", channel_id=900,
                                                                                     request_id=index))
    model._active_delegations = {}
    model._request_contract = SimpleNamespace(request_id=request_id, lane="supervised_workflow", digest="replay")
    tools = MythicTools(agent_task_id="task-report-replay")
    tools.client = object()
    tools._request_contract = SimpleNamespace(lane="supervised_workflow", request_id=request_id, digest="replay")
    tools._active_approval_claim = {"request_id": request_id, "request_contract_digest": "replay",
                                    "approval_id": "replay-approval"}
    tools._callback_tasking_liveness_blocker = AsyncMock(return_value="")
    tools.set_execution_observer(model._emit_execution_event)
    served = case["rows"]

    async def query(_client, text, variables=None, **_kwargs):
        if "supervisedTaskState" in str(text):
            return {"task": copy.deepcopy(served)}
        if "SageTaskRecord" in str(text) and len(served) == 1 and isinstance(served[0], dict):
            row = served[0]
            return {"task": [{"display_id": row.get("display_id"), "operation_id": 1,
                              "completed": row.get("completed"), "status": row.get("status"),
                              "status_timestamp_processing": "replay", "status_timestamp_processed": "replay",
                              "callback": row.get("callback"), "responses": [{"id": 1}]}]}
        return {"task": []}

    receipt = {}
    token = _task_issuance_receipt_context.set(receipt)
    try:
        with patch.multiple(mythic_tools.mythic,
                            issue_task=AsyncMock(return_value={"display_id": recorded["display_id"]}),
                            waitfor_for_task_output=AsyncMock(return_value=OUTPUT),
                            execute_custom_query=query), \
             patch.object(tools, "_turn_authority_issue_blocker", return_value=""), \
             patch.object(tools, "_bind_contract_task_issue_parameters", return_value=""):
            issued = await tools.issue_task_and_waitfor_task_output(
                case["issued"]["command"], case["issued"]["parameters"], recorded["callback_display_id"], timeout=1)
    finally:
        _task_issuance_receipt_context.reset(token)
    call_id = f"mythic-task:{recorded['callback_display_id']}:{recorded['display_id']}"
    cards = [sent for sent in chat.sent if sent["complete"]
             and (sent["metadata"].get("tool_use") or {}).get("tool_call_id") == call_id]
    os.environ["SAGE_DECISION_RECORD_ALLOW_TEST"] = "1"
    path = decision_record.seal_request_decision_record(model._request_event_ledger)
    phases = []
    if path:
        for line in open(path, encoding="utf-8"):
            event = json.loads(line)["event"]
            if event.get("kind") == "tool" and (event.get("metadata") or {}).get("tool_call_id") == call_id:
                phases.append(event["phase"])
    deferral = tools._deferred_task_receipt
    return {
        "id": case["id"],
        "issue_result_head": str(issued)[:160],
        "cards": [{"status": card["metadata"]["tool_use"].get("status"),
                   "tool_name": card["metadata"]["tool_use"].get("tool_name"),
                   "failed_sentence": "failed." in card["content"]} for card in cards],
        "saved_phases": phases,
        "saved_record_under_scratch": bool(path) and os.path.realpath(path).startswith(os.path.realpath(scratch)),
        "saved_record_request": model._request_event_ledger.request_id,
        "deferral": None if not deferral else {"observation_status": deferral.get("observation_status"),
                                               "task_status": deferral.get("task_status", "")},
        "task_state": {key: receipt.get(key) for key in ("task_completed", "task_status", "task_command_name")},
    }

async def main():
    results = [await replay(case, index) for index, case in enumerate(payload["cases"], start=1)]
    hashes = {name: hashlib.sha256(open(path, "rb").read()).hexdigest() for name, path in FILES.items()}
    print("TASK_REPORT_REPLAY_RESULTS=" + json.dumps({"code": hashes, "scratch": scratch, "results": results}))

asyncio.run(main())
'''


def _container_parity() -> dict:
    proc = subprocess.run([str(REPO_ROOT / ".venv/bin/python"), str(_DEPLOYMENT), "--mode", "container", "parity"],
                          capture_output=True, text=True, timeout=300)
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        payload = {}
    return {"returncode": proc.returncode, "ready": bool(payload.get("ready")), "blockers": payload.get("blockers")}


def run_replay(cases: dict, target: str, *, container: str, sage_root: Path | None) -> dict:
    stdin = json.dumps({"cases": cases["cases"], "output": SYNTHETIC_OUTPUT})
    parity = None
    if target == "container":
        parity = _container_parity()
        if not parity["ready"]:
            return {"target": target, "parity": parity, "ran": False}
        command = ["docker", "exec", "-i", "-w", "/Mythic", container, "python3", "-c", REPLAY_PROGRAM]
        cwd = None
    else:
        root = (sage_root or REPO_ROOT) / "Payload_Type" / "sage"
        command = [str(REPO_ROOT / ".venv/bin/python"), "-c", REPLAY_PROGRAM]
        cwd = str(root)
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST")}
    proc = subprocess.run(command, input=stdin, capture_output=True, text=True, cwd=cwd, env=env, timeout=300)
    lines = [line for line in proc.stdout.splitlines() if line.startswith(RESULT_MARKER)]
    replay = json.loads(lines[-1][len(RESULT_MARKER):]) if lines else None
    return {"target": target, "parity": parity, "ran": replay is not None, "returncode": proc.returncode,
            "stderr_tail": proc.stderr[-2000:] if replay is None else "", **(replay or {})}


# --- verify -----------------------------------------------------------------------------------------------------------


def _ref_hashes(ref: str) -> dict:
    hashes = {}
    for name in REPORTING_FILES:
        blob = subprocess.run(["git", "-C", str(REPO_ROOT), "show", f"{ref}:Payload_Type/sage/{name}"],
                              capture_output=True, check=True).stdout
        hashes[name] = hashlib.sha256(blob).hexdigest()
    return hashes


def _terminal(result: dict) -> tuple[str, str]:
    cards = result.get("cards") or []
    phases = result.get("saved_phases") or []
    card = cards[0]["status"] if len(cards) == 1 else f"cards={len(cards)}"
    saved = phases[-1] if len(phases) == 2 and phases[0] == "started" else f"phases={phases}"
    return card, saved


def verify(cases: dict, results: dict, expect_ref: str) -> dict:
    by_case = {case["id"]: case for case in cases["cases"]}
    by_result = {result["id"]: result for result in results.get("results", [])}
    incident, control = by_case["incident"]["recorded"], by_case["control"]["recorded"]
    gate = {
        "G1_source": bool(
            cases["source"].get("seal_verified")
            and incident["requested"] != incident["command_name"]
            and incident["completed"] is True and incident["status"] == "success"
            and incident["saved_terminal_phase"] != ""
            and control["requested"] == control["command_name"]
            and control["completed"] is True and control["status"] == "success"
            and control["saved_terminal_phase"] == "completed"
            and control["callback_display_id"] == incident["callback_display_id"] is not None
        ),
        "G2_code_identity": bool(
            results.get("ran")
            and results.get("code") == _ref_hashes(expect_ref)
            and (results.get("target") != "container" or (results.get("parity") or {}).get("ready"))
            and all(result.get("saved_record_under_scratch") for result in by_result.values())
            and len({result.get("saved_record_request") for result in by_result.values()}) == len(by_result)
            and "request:unbound" not in {result.get("saved_record_request") for result in by_result.values()}
        ),
    }
    control_result = by_result.get("control") or {}
    gate["G3_positive_control"] = bool(
        _terminal(control_result) == ("completed", "completed") and control_result.get("deferral") is None
    )
    criteria: dict[str, Any] = {}
    observed = {case_id: {"card": _terminal(result)[0], "saved": _terminal(result)[1],
                          "deferral": result.get("deferral"), "task_state": result.get("task_state")}
                for case_id, result in by_result.items()}
    result = by_result.get("incident") or {}
    cards = result.get("cards") or []
    criteria["P1_incident"] = bool(
        _terminal(result) == ("completed", "completed")
        and len(cards) == 1 and not cards[0]["failed_sentence"]
        and result.get("deferral") is None
        and (result.get("task_state") or {}).get("task_command_name") == incident["command_name"]
    )
    result = by_result.get("completed_error") or {}
    criteria["P2_completed_error"] = bool(_terminal(result) == ("error", "error") and result.get("deferral") is None)
    result = by_result.get("unfinished") or {}
    criteria["P3_unfinished"] = bool(
        _terminal(result) == ("error", "error")
        and (result.get("deferral") or {}) == {"observation_status": "pending", "task_status": "processing"}
    )
    identity = ("other_task", "other_callback", "other_requested_command", "missing_relation", "duplicate_rows")
    criteria["P4_identity_controls"] = {
        case_id: bool(
            _terminal(by_result.get(case_id) or {}) == ("error", "error")
            and ((by_result.get(case_id) or {}).get("deferral") or {}).get("observation_status") == "unknown"
        )
        for case_id in identity
    }
    gate_ok = all(gate.values())
    passed = (criteria["P1_incident"] and criteria["P2_completed_error"] and criteria["P3_unfinished"]
              and all(criteria["P4_identity_controls"].values()))
    verdict = "not_run" if not gate_ok else ("pass" if passed else "fail")
    return {"verdict": verdict, "gate": gate, "criteria": criteria, "observed": observed,
            "target": results.get("target"), "expect_ref": expect_ref}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    cases_p = sub.add_parser("cases")
    cases_p.add_argument("--source", type=Path, required=True)
    cases_p.add_argument("--request-record", required=True)
    cases_p.add_argument("--incident-task", type=int, required=True)
    cases_p.add_argument("--control-task", type=int, required=True)
    cases_p.add_argument("--out", type=Path, required=True)
    replay_p = sub.add_parser("replay")
    replay_p.add_argument("--cases", type=Path, required=True)
    replay_p.add_argument("--target", choices=("container", "local"), required=True)
    replay_p.add_argument("--container", default="sage")
    replay_p.add_argument("--sage-root", type=Path)
    replay_p.add_argument("--out", type=Path, required=True)
    verify_p = sub.add_parser("verify")
    verify_p.add_argument("--cases", type=Path, required=True)
    verify_p.add_argument("--results", type=Path, required=True)
    verify_p.add_argument("--expect-ref", required=True)
    args = parser.parse_args(argv)

    if args.command == "cases":
        payload = build_cases(args.source, args.request_record, args.incident_task, args.control_task)
        args.out.write_text(json.dumps(payload, indent=2) + "\n")
        print(json.dumps({"cases": len(payload["cases"]), "out": str(args.out)}))
        return 0
    if args.command == "replay":
        cases = json.loads(args.cases.read_text())
        results = run_replay(cases, args.target, container=args.container, sage_root=args.sage_root)
        args.out.write_text(json.dumps(results, indent=2) + "\n")
        print(json.dumps({"ran": results["ran"], "target": results["target"], "out": str(args.out)}))
        return 0 if results["ran"] else 1
    report = verify(json.loads(args.cases.read_text()), json.loads(args.results.read_text()), args.expect_ref)
    print(json.dumps(report, indent=2))
    return 0 if report["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
