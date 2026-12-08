#!/usr/bin/env python3
"""Line live check: Mythic 4.0.15, installed in place over the lab's 4.0.12, keeps its data and runs Sage unchanged.

One run file (JSON, mode 0600) per attempt. Values never reach it: names, counts, ids, digests and classes only.
``baseline``, ``readiness`` and ``verify`` only read. ``run`` and ``cleanup`` are authorized live activity in the
current operation. Stages, in order:

  baseline --run-file F --callback N
      Read-only, on the deployed 4.0.12 before the upgrade. B: an evaluator read of Mythic's Postgres (server version,
      applied migrations, the operation, the ids of operations, callbacks, tasks, credentials, payloads and chat
      channels, every API token's id, type and active flag, each payload's build-parameter instance count); through
      Sage's installed code in the deployed container, Apollo's command catalog on callback N as Sage builds it and
      the class Sage's task reader gives T0 (the newest finished task with output and no handler, on N if N has
      one); the Sage Watcher's connect and scan-read class; the shared readiness report's status per item.
  stub --port P --log L
      Serves the loopback stand-in model (`test-model`) until stopped; one JSONL line per request, no message text.
  readiness --run-file F --stub-port P --stub-log L
      Read-only. B present; Sage's container in parity with this checkout and consuming; no open chat request; host
      networking; the stand-in answers from inside the container and lists test-model; `whoami` loaded on N; the
      operation bot's channel key; Phoenix readable; callback N checked in within 10 minutes; B holds a classified
      T0, a catalog, a connected Watcher and a readiness report; `free -m` and `df /` recorded. Verdict ready or
      not_ready.
  run --run-file F --authorized-by TEXT (--plan PLAN --dry-run-file D | --dry-run)
      An attempt runs `sage-line check-attempt PLAN` first and copies the dry run's verify record from D. In order:
      the after read (as B, plus the GraphQL image's identity and Sage's OnStart sync) and the readiness report,
      both before any fixture; the probe (catalog, T0's class, Watcher, and the operation's uuid read with a
      temporary operation-bot key that has the bot channel key's scopes, deleted at the end); P4 (a fresh
      conversation channel, `/model`, `docker restart sage`, a new OnStart sync, `/model`); the uuid read again; P5 (a
      fresh supervised channel whose endpoint is the stand-in: "Run whoami on callback N.", the one card accepted
      with the native helper). One attempt per run file; no automatic retry.
  verify --run-file F [--frozen 285=RUNFILE --frozen 286=RUNFILE]
      Applies the rules below once. P7 reads the frozen checks' own run files.
  cleanup --run-file F --authorized-by TEXT
      Archives this run's channels, deletes a temporary key left behind, cancels a request this run left open.

Did-it-run gate (read first; a failure makes the attempt "not run"):
  G1  B was taken on the deployed 4.0.12 (server version 4.0.12, last migration 003003028) before the run; an
      attempt also carries a dry-run record that met the dry run's expectation.
  G2  The server reports 4.0.15 and Mythic's migration record holds 003003029; the running mythic_graphql is not
      the rc8 image and serves the target commit's public_operation.yaml (its engine version and base digest are
      recorded).
  G3  Sage's consuming-container row is running, and Mythic minted Sage's OnStart token after mythic_server started.
  G4  Positive control: callback N checked in after mythic_server started, and T0 reads with B's class.
Pass rules, written before any run and read once:
  P1  Every id B holds for operations, callbacks, tasks, credentials, payloads and chat channels is still present.
      Among the API tokens B holds of a type Mythic does not expire at start (user, api, chat), the active set equals
      B's. Each payload's build-parameter instance count equals B's. The operation's id and name are unchanged.
  P2  Sage's GraphQL client with the operation bot's key reads the operation's `uuid`; it is a UUID and reads the
      same after the Sage restart.
  P3  Apollo's loaded commands on N, with each parameter's name, type, group and required flag as Sage builds them,
      equal B's (order-insensitive); every difference is listed.
  P4  `/model` completes with Sage's reply; Sage's container restarts and Mythic records a new OnStart sync; a second
      `/model` in the same channel completes with Sage's reply.
  P5  Exactly one approval card, for issue_task_and_waitfor_task_output running whoami, accepted with the native
      helper; exactly one new Mythic task, whoami on N, completed with output and no subtasks; the task's lifecycle
      card stores that output (task_result_readers.transport_holds); Sage's task reader classifies the task
      terminal_success; the request completes; every new LLM span names test-model and every stand-in request carried
      the placeholder key.
  P6  The Watcher's connect, grant check and scan reads succeed in the container, and the class equals B's.
  P7  check_completion_handler_state.py and check_sender_model_setting.py, run after the upgrade with their own run
      files, each read `pass`. (The dry run's P7 is their recorded 4.0.12 passes.)
  P8  The shared readiness report gives each item the status it gave in B.
Run limits: no external model request; one new Mythic task; 90 minutes; one attempt per run file.
Verdict: "not run" if any gate fails; otherwise "pass" only if P1..P8 all hold. The dry run on 4.0.12 is expected to
pass G1, G3, G4, P1, P3, P4, P5, P6 and P8, and fail G2 and P2.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS = REPO_ROOT / "skills" / "sage-focused-capability-tests" / "scripts"
_DEPLOYMENT = REPO_ROOT / "skills" / "sage-goad-reset" / "scripts" / "sage_deployment.py"
_BOOTSTRAP = REPO_ROOT / "skills" / "sage-callback-bootstrap" / "scripts" / "bootstrap_payloads.py"

BASE_VERSION, TARGET_VERSION = "4.0.12", "4.0.15"
BASE_MIGRATION, TARGET_MIGRATION = "003003028_3.3.28.sql", "003003029_3.3.29.sql"
TARGET_COMMIT = "fbc0e4bb"
RC8_GRAPHQL = "ghcr.io/its-a-feature/mythic_graphql:v4.0.0rc8"
OPERATION_METADATA = "hasura-docker/metadata/databases/default/tables/public_operation.yaml"
CONTAINER_METADATA = "/metadata/databases/default/tables/public_operation.yaml"
PERSISTENT_TOKEN_TYPES = ("user", "api", "chat")  # rabbitmq/initialize.go:195-208 expires every other type at start
ID_TABLES = ("operation", "callback", "task", "credential", "payload", "chat_channel")
SAGE, SERVER, GRAPHQL, POSTGRES = "sage", "mythic_server", "mythic_graphql", "mythic_postgres"
MARK = "@@SAGE-MYTHIC-4015@@"
MODEL = "test-model"
PLACEHOLDER_KEY = "sage-check-placeholder-not-a-credential"
TASK_TOOL = "issue_task_and_waitfor_task_output"
TASK_COMMAND = "whoami"
PROMPT = "Run whoami on callback {callback}."
WORKER_CLOSING = "The whoami task finished."
CLOSING = "whoami ran on the callback; its output is on the task card."
DEFAULT_CLOSING = "Nothing more to do."
MAX_STEPS = 8
LIMITS = {"minutes": 90, "new_tasks": 1, "external_model_calls": 0}
CHANNEL_KEY_SCOPES = {"apitoken.write", "chat-ai.write"}
TEMP_KEY_NAME = "Sage Mythic 4.0.15 check (temporary)"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
GATES = ("G1", "G2", "G3", "G4")
RULES = ("P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8")
DRY_RUN_PASSES = ("G1", "G3", "G4", "P1", "P3", "P4", "P5", "P6", "P8")
DRY_RUN_FAILS = ("G2", "P2")
FROZEN = {"285": "check_completion_handler_state.py", "286": "check_sender_model_setting.py"}


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _base():
    """Native-chat, Mythic and Phoenix helpers (run file I/O, queries, spans)."""
    return _module("sage_4015_check_base", _SCRIPTS / "check_openai_responses.py")


def _rc11():
    """The rc11 check's in-container Watcher connect probe, reused unchanged."""
    return _module("sage_4015_check_rc11", _SCRIPTS / "check_mythic_container_rc11.py")


def _readers():
    return _module("sage_4015_check_readers", _SCRIPTS / "task_result_readers.py")


# --------------------------------------------------------------------------------------------------
# Pure rules (tested offline)
# --------------------------------------------------------------------------------------------------

def token_universe(tokens: list[list[Any]]) -> dict[int, bool]:
    """B's persistent tokens: id -> active, for the types Mythic does not expire at start."""
    return {int(row[0]): bool(row[2]) for row in tokens or [] if row[1] in PERSISTENT_TOKEN_TYPES}


def p1_data_kept(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    missing = {table: sorted(set(before["ids"].get(table) or []) - set(after["ids"].get(table) or []))
               for table in ID_TABLES}
    universe = token_universe(before.get("tokens") or [])
    now = {int(row[0]): bool(row[2]) for row in after.get("tokens") or []}
    was_active = {i for i, active in universe.items() if active}
    is_active = {i for i in universe if now.get(i) is True}
    bpi_before, bpi_after = before.get("bpi") or {}, after.get("bpi") or {}
    bpi_changed = sorted(p for p, n in bpi_before.items() if bpi_after.get(p) != n)
    detail = {"missing": {t: ids[:20] for t, ids in missing.items() if ids},
              "missing_counts": {t: len(ids) for t, ids in missing.items() if ids},
              "tokens_deactivated": sorted(was_active - is_active), "tokens_reactivated": sorted(is_active - was_active),
              "persistent_tokens": len(universe), "new_tokens": len(set(now) - {int(r[0]) for r in before["tokens"]}),
              "bpi_changed": bpi_changed[:20], "operation_same": before.get("operation") == after.get("operation")}
    holds = (not any(missing.values()) and was_active == is_active and not bpi_changed and detail["operation_same"]
             and bool(before.get("operation")))
    return {"holds": holds, "detail": detail}


def p2_uuid(first: dict[str, Any] | None, second: dict[str, Any] | None) -> dict[str, Any]:
    first, second = first or {}, second or {}
    holds = bool(first.get("ok") and first.get("is_uuid") and second.get("ok")
                 and first.get("digest") and first.get("digest") == second.get("digest"))
    return {"holds": holds, "detail": {"first": first, "second": second}}


def catalog_rows(catalog: dict[str, Any]) -> set[tuple]:
    rows = set()
    for command, entry in (catalog or {}).items():
        params = entry.get("parameters") if isinstance(entry, dict) else None
        if not params:
            rows.add((command, None, None, None, None))
        for p in params or []:
            rows.add((command, p.get("group"), p.get("name"), p.get("type"), bool(p.get("required"))))
    return rows


def p3_catalog(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
    if not before or not after or before.get("error") or after.get("error"):
        return {"holds": False, "detail": {"error": (before or {}).get("error") or (after or {}).get("error")
                                           or "catalog not read"}}
    b, a = catalog_rows(before.get("commands") or {}), catalog_rows(after.get("commands") or {})
    def show(rows: set[tuple]) -> list[list[Any]]:
        return [list(r) for r in sorted(rows, key=lambda r: tuple("" if x is None else str(x) for x in r))][:40]
    holds = bool(b) and a == b
    return {"holds": holds, "detail": {"commands": len(before.get("commands") or {}), "rows": len(b),
                                       "only_before": show(b - a), "only_after": show(a - b)}}


def p4_restart(record: dict[str, Any] | None) -> dict[str, Any]:
    r = record or {}
    first, second, restart = r.get("first") or {}, r.get("second") or {}, r.get("restart") or {}
    holds = bool(first.get("status") == "complete" and first.get("reply")
                 and restart.get("returncode") == 0 and restart.get("synced") and restart.get("running")
                 and second.get("status") == "complete" and second.get("reply"))
    return {"holds": holds, "detail": {"first": first, "restart": restart, "second": second}}


def p5_supervised(record: dict[str, Any] | None, callback: int) -> dict[str, Any]:
    r = record or {}
    card = r.get("card") or {}
    tasks = r.get("tasks") or []
    task = tasks[0] if len(tasks) == 1 else {}
    holds = bool(
        r.get("cards_seen") == 1 and card.get("tool_name") == TASK_TOOL and card.get("command") == TASK_COMMAND
        and r.get("accepted") is True and len(tasks) == 1 and task.get("command") == TASK_COMMAND
        and task.get("callback") == callback and task.get("completed") is True and task.get("responses", 0) > 0
        and task.get("subtasks") == 0 and (r.get("transport") or {}).get("holds") is True
        and r.get("task_class") == "terminal_success" and r.get("request_status") == "complete"
        and r.get("endpoint_is_stub") is True and r.get("span_models") == [MODEL] and r.get("stub_requests", 0) > 0
        and r.get("stub_placeholder_key_all") is True)
    return {"holds": holds, "detail": {k: r.get(k) for k in (
        "cards_seen", "card", "accepted", "request_status", "task_class", "endpoint_is_stub", "span_models",
        "stub_requests", "stub_placeholder_key_all", "stopped")} | {"tasks": tasks,
                                                                     "transport": (r.get("transport") or {}).get("holds"),
                                                                     "transport_reasons": (r.get("transport") or {}).get("reasons")}}


def watcher_class(report: dict[str, Any] | None) -> dict[str, Any]:
    report = report or {}
    return {"connected": report.get("connected") is True,
            "effective_equals_closure": report.get("effective_equals_closure") is True,
            "reads": {name: (value or {}).get("ok") is True for name, value in sorted((report.get("reads") or {}).items())},
            "error": report.get("error")}


def p6_watcher(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
    b, a = watcher_class(before), watcher_class(after)
    succeeded = a["connected"] and a["effective_equals_closure"] and bool(a["reads"]) and all(a["reads"].values())
    return {"holds": bool(succeeded and a == b), "detail": {"before": b, "after": a}}


def frozen_entry(data: dict[str, Any], path: Path) -> dict[str, Any]:
    """What P7 reads from a frozen check's own run file: its verdict, whether its own grader marked the run a dry
    run (a partial case set or a run labelled one), and when it started."""
    verify = data.get("verify") or {}
    return {"verdict": verify.get("verdict"), "dry_run": verify.get("dry_run"), "started_at": data.get("started_at"),
            "file": str(path.resolve())}


def p7_frozen(frozen: dict[str, dict[str, Any]], server_started: float | None) -> dict[str, Any]:
    detail = {}
    for name in FROZEN:
        entry = frozen.get(name) or {}
        detail[name] = {"verdict": entry.get("verdict"), "dry_run": entry.get("dry_run"),
                        "started_at": entry.get("started_at"),
                        "after_upgrade": bool(server_started and (entry.get("started_at") or 0) > server_started)}
    holds = all(d["verdict"] == "pass" and d["dry_run"] is False and d["after_upgrade"] for d in detail.values())
    return {"holds": holds, "detail": detail}


def p8_readiness(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
    b, a = (before or {}).get("items") or {}, (after or {}).get("items") or {}
    changed = sorted(k for k in set(b) | set(a) if b.get(k) != a.get(k))
    return {"holds": bool(b) and not changed, "detail": {"before": b, "after": a, "changed": changed}}


CALLBACK_FRESH_SECONDS = 600


def baseline_blockers(run: dict[str, Any], state: dict[str, Any]) -> list[str]:
    """What in B, or in callback N now, would make the attempt not run or fail on the lab rather than on Mythic."""
    b = run.get("baseline") or {}
    probe_b = b.get("probe") or {}
    t0 = (probe_b.get("t0") or {}).get("id")
    t0_class = ((probe_b.get("classes") or {}).get(str(t0)) or {}).get("class")
    watcher = watcher_class(b.get("watcher"))
    callback = state.get("callback") or {}
    age = (state.get("now") or 0) - (callback.get("last_checkin") or 0)
    blockers = []
    if not (callback.get("active") and age <= CALLBACK_FRESH_SECONDS):
        blockers.append(f"callback {run.get('callback')} has not checked in within {CALLBACK_FRESH_SECONDS} s (G4)")
    if not (t0 and t0_class):
        blockers.append("B holds no classified T0 on the callback (G4)")
    if not (probe_b.get("catalog") or {}).get("commands"):
        blockers.append("B holds no command catalog (P3)")
    if not (watcher["connected"] and watcher["effective_equals_closure"] and watcher["reads"]
            and all(watcher["reads"].values())):
        blockers.append(f"the Watcher did not connect in B ({watcher['error'] or 'reads failed'}) (P6)")
    if not (b.get("readiness") or {}).get("items"):
        blockers.append("B holds no readiness report (P8)")
    return blockers


def g1_baseline(run: dict[str, Any]) -> dict[str, Any]:
    b = run.get("baseline") or {}
    state = b.get("state") or {}
    on_base = state.get("version") == BASE_VERSION and (state.get("migrations") or [None])[-1] == BASE_MIGRATION
    before_run = bool(b.get("at") and run.get("started_at") and b["at"] < run["started_at"])
    record = run.get("dry_run_record") or {}
    dry_ok = True if run.get("dry_run") else bool(record.get("expectation_met"))
    return {"holds": bool(on_base and before_run and dry_ok),
            "detail": {"baseline_version": state.get("version"), "baseline_last_migration": (state.get("migrations") or [None])[-1],
                       "before_run": before_run, "dry_run": bool(run.get("dry_run")),
                       "dry_run_record": record or None}}


def g2_upgraded(after: dict[str, Any]) -> dict[str, Any]:
    state, graphql = after.get("state") or {}, after.get("graphql") or {}
    holds = bool(state.get("version") == TARGET_VERSION and TARGET_MIGRATION in (state.get("migrations") or [])
                 and graphql.get("image") and graphql.get("image") != RC8_GRAPHQL
                 and graphql.get("metadata_matches_target") is True)
    return {"holds": holds, "detail": {"version": state.get("version"),
                                       "last_migration": (state.get("migrations") or [None])[-1], "graphql": graphql}}


def g3_synced(after: dict[str, Any]) -> dict[str, Any]:
    state = after.get("state") or {}
    sage = state.get("sage_container") or {}
    started = after.get("server_started")
    on_start = state.get("sage_on_start")
    holds = bool(sage.get("running") is True and started and on_start and on_start > started)
    return {"holds": holds, "detail": {"running": sage.get("running"), "server_started": started,
                                       "sage_on_start": on_start}}


def g4_control(run: dict[str, Any]) -> dict[str, Any]:
    b, a = run.get("baseline") or {}, run.get("after") or {}
    callback = (a.get("state") or {}).get("callback") or {}
    started = a.get("server_started")
    checked_in = bool(started and (callback.get("last_checkin") or 0) > started)
    t0 = (b.get("probe") or {}).get("t0") or {}
    before_class = ((b.get("probe") or {}).get("classes") or {}).get(str(t0.get("id")))
    after_class = ((run.get("probe") or {}).get("classes") or {}).get(str(t0.get("id")))
    same = bool(before_class and before_class.get("class") and before_class == after_class)
    return {"holds": checked_in and same, "detail": {"checked_in_after_start": checked_in, "t0": t0.get("id"),
                                                     "before": before_class, "after": after_class}}


def grade(run: dict[str, Any], frozen: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    b, a = run.get("baseline") or {}, run.get("after") or {}
    callback = int(run.get("callback") or b.get("callback") or 0)
    gates = {"G1": g1_baseline(run), "G2": g2_upgraded(a), "G3": g3_synced(a), "G4": g4_control(run)}
    uuids = run.get("uuid") or {}
    rules = {
        "P1": p1_data_kept(b.get("state") or {"ids": {}}, a.get("state") or {"ids": {}}) if a.get("state")
        else {"holds": False, "detail": "no after read"},
        "P2": p2_uuid(uuids.get("first"), uuids.get("second")),
        "P3": p3_catalog((b.get("probe") or {}).get("catalog"), (run.get("probe") or {}).get("catalog")),
        "P4": p4_restart(run.get("p4")),
        "P5": p5_supervised(run.get("p5"), callback),
        "P6": p6_watcher(b.get("watcher"), run.get("watcher")),
        "P7": ({"holds": None, "detail": "the dry run's P7 is the frozen checks' recorded 4.0.12 passes"}
               if run.get("dry_run") else p7_frozen(frozen or {}, a.get("server_started"))),
        "P8": p8_readiness(b.get("readiness"), a.get("readiness")),
    }
    limits = run.get("totals") or {}
    if run.get("dry_run"):
        verdict = "dry run"
    elif not all(g["holds"] for g in gates.values()):
        verdict = "not run"
    else:
        verdict = "pass" if all(r["holds"] for r in rules.values()) else "fail"
    result = {"verdict": verdict, "gates": {k: v["holds"] for k, v in gates.items()},
              "criteria": {k: v["holds"] for k, v in rules.items()},
              "detail": {**{k: v["detail"] for k, v in gates.items()}, **{k: v["detail"] for k, v in rules.items()}},
              "limits": limits, "stopped": run.get("stopped")}
    if run.get("dry_run"):
        result["expectation_met"] = dry_run_expectation(result)
    return result


def dry_run_expectation(result: dict[str, Any]) -> bool:
    values = {**result.get("gates", {}), **result.get("criteria", {})}
    return all(values.get(k) is True for k in DRY_RUN_PASSES) and all(values.get(k) is False for k in DRY_RUN_FAILS)


# --------------------------------------------------------------------------------------------------
# The stand-in model (OpenAI Chat Completions, deterministic, no message text logged)
# --------------------------------------------------------------------------------------------------

def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""


def task_brief(callback: int, host: str) -> dict[str, Any]:
    """The Mythic_Operator step: the shape run_offline_human_led_case.py's TASK_BRIEF drives to a card offline."""
    return {"handoff_title": "Run whoami", "handoff_instruction": PROMPT.format(callback=callback),
            "callback_display_id": callback, "targets": [host], "allowed_tools": [TASK_TOOL],
            "command": TASK_COMMAND, "expected_result": "The callback's whoami output."}


def stub_decision(body: dict[str, Any], callback: int, host: str) -> dict[str, Any]:
    """One reply from the request alone: a single tool call, or a closing."""
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
    tools = {str((t.get("function") or {}).get("name") or "") for t in body.get("tools") or [] if isinstance(t, dict)}
    asked = " ".join(_text(m.get("content")) for m in messages if m.get("role") == "user")
    called: dict[str, str] = {}
    for message in messages:
        for call in message.get("tool_calls") or []:
            called[str(call.get("id") or "")] = str((call.get("function") or {}).get("name") or "")
    answered = {called.get(str(m.get("tool_call_id") or ""), "") for m in messages if m.get("role") == "tool"}

    def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"kind": "tool", "name": name, "arguments": arguments}

    if PROMPT.format(callback=callback) not in asked:
        return {"kind": "text", "text": DEFAULT_CLOSING}
    if TASK_TOOL in tools:  # the Mythic_Operator step
        if TASK_TOOL not in answered:
            return tool(TASK_TOOL, {"command": TASK_COMMAND, "parameters": "", "callback_display_id": callback})
        if "handback_to_supervisor" in tools and "handback_to_supervisor" not in answered:
            return tool("handback_to_supervisor", {"reason": "The task ran.", "summary": WORKER_CLOSING,
                                                   "outcome": "complete", "next_owner": ""})
        return {"kind": "text", "text": WORKER_CLOSING}
    if "[step outcome]" in asked:
        if "respond_to_user" in tools and "respond_to_user" not in answered:
            return tool("respond_to_user", {"final_response": CLOSING, "outcome": "completed"})
        return {"kind": "text", "text": CLOSING}
    if "transfer_to_Mythic_Operator" in tools and "transfer_to_Mythic_Operator" not in answered:
        return tool("transfer_to_Mythic_Operator", task_brief(callback, host))
    return {"kind": "text", "text": DEFAULT_CLOSING}


def stub_completion(body: dict[str, Any], callback: int, host: str) -> dict[str, Any]:
    decision = stub_decision(body, callback, host)
    message: dict[str, Any] = {"role": "assistant", "content": None}
    if decision["kind"] == "tool":
        message["tool_calls"] = [{"id": f"call_{uuid.uuid4().hex[:12]}", "type": "function",
                                  "function": {"name": decision["name"], "arguments": json.dumps(decision["arguments"])}}]
        finish = "tool_calls"
    else:
        message["content"] = decision["text"]
        finish = "stop"
    return {"id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion", "created": int(time.time()),
            "model": MODEL, "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def make_stub_server(port: int, log_path: Path | None, callback: int, host: str) -> ThreadingHTTPServer:
    stream = _module("sage_4015_check_cards", _SCRIPTS / "check_supervisor_approval_cards.py").stub_stream
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def _send(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/").endswith("/models"):
                self._send(200, {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "sage-check"}]})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self.path.rstrip("/").endswith("/chat/completions"):
                self._send(404, {"error": "only Chat Completions is served"})
                return
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            completion = stub_completion(body, callback, host)
            calls = completion["choices"][0]["message"].get("tool_calls") or []
            record = {"at": time.time(), "model": body.get("model"), "stream": bool(body.get("stream")),
                      "placeholder_key": self.headers.get("Authorization") == f"Bearer {PLACEHOLDER_KEY}",
                      "tools_offered": len(body.get("tools") or []),
                      "reply": calls[0]["function"]["name"] if calls else "text"}
            if log_path is not None:
                with lock, log_path.open("a") as handle:
                    handle.write(json.dumps(record) + "\n")
            if not body.get("stream"):
                self._send(200, completion)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in stream(completion, bool((body.get("stream_options") or {}).get("include_usage"))):
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def stub_channel_config(port: int) -> dict[str, Any]:
    return {"provider": "openai_compatible", "model": MODEL, "API_ENDPOINT": f"http://127.0.0.1:{port}/v1",
            "API_KEY": PLACEHOLDER_KEY, "SAGE_OPENAI_API": "chat_completions", "mode": "supervised",
            "max_steps": MAX_STEPS}


# --------------------------------------------------------------------------------------------------
# Evaluator reads (Mythic's Postgres, read-only) and host facts
# --------------------------------------------------------------------------------------------------

def _sql(statement: str) -> list[dict[str, Any]]:
    command = ["docker", "exec", "-i", POSTGRES, "sh", "-c",
               'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -v ON_ERROR_STOP=1']
    done = subprocess.run(command, input=f"BEGIN READ ONLY;\n{statement}\nCOMMIT;\n", capture_output=True, text=True,
                          timeout=120)
    if done.returncode != 0:
        raise RuntimeError(f"evaluator read failed ({done.returncode})")
    return [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]


def _ids(table: str) -> str:
    return f"(SELECT coalesce(json_agg(id ORDER BY id), '[]') FROM {table})"


def mythic_state(operation_id: int, callback: int) -> dict[str, Any]:
    op, cb = int(operation_id), int(callback)
    ids = ", ".join(f"'{table}', {_ids(table)}" for table in ID_TABLES)
    rows = _sql(
        "SELECT json_build_object("
        "'version', (SELECT setting->>'version' FROM global_setting WHERE name = 'server_config'), "
        "'migrations', (SELECT json_agg(id ORDER BY id) FROM mythic_server_migration_tracking), "
        f"'operation', (SELECT json_build_object('id', id, 'name', name) FROM operation WHERE id = {op}), "
        f"'ids', json_build_object({ids}), "
        "'tokens', (SELECT coalesce(json_agg(json_build_array(id, token_type, active) ORDER BY id), '[]') FROM apitokens), "
        "'bpi', (SELECT coalesce(json_object_agg(payload_id, n), '{}') FROM (SELECT payload_id, count(*) AS n "
        "FROM buildparameterinstance GROUP BY payload_id) x), "
        "'callback', (SELECT json_build_object('display_id', display_id, 'active', active, "
        f"'last_checkin', extract(epoch FROM last_checkin)) FROM callback WHERE display_id = {cb} AND operation_id = {op}), "
        "'sage_container', (SELECT json_build_object('running', container_running) FROM consuming_container "
        "WHERE name = 'sage'), "
        "'sage_on_start', (SELECT extract(epoch FROM max(creation_time)) FROM apitokens WHERE token_type = 'on_start' "
        "AND name LIKE '\"sage\"''s OnStart%'), "
        "'now', extract(epoch FROM now()));")
    if len(rows) != 1:
        raise RuntimeError("evaluator read returned no state")
    return rows[0]


def t0_candidate(operation_id: int, callback: int) -> int | None:
    """T0: the newest finished task in the operation with output and no handler, on callback N when N has one."""
    rows = _sql(
        "SELECT row_to_json(x) FROM (SELECT t.display_id FROM task t JOIN callback c ON c.id = t.callback_id "
        f"WHERE t.operation_id = {int(operation_id)} AND t.completed "
        "AND t.completed_callback_function = '' AND t.subtask_callback_function = '' AND t.group_callback_function = '' "
        "AND t.parent_task_id IS NULL AND lower(t.status) IN ('success', 'completed') "
        "AND EXISTS (SELECT 1 FROM response r WHERE r.task_id = t.id) "
        f"ORDER BY (c.display_id = {int(callback)}) DESC, t.display_id DESC LIMIT 1) x;")
    return int(rows[0]["display_id"]) if rows else None


def sage_on_start_after(epoch: float) -> bool:
    rows = _sql("SELECT row_to_json(x) FROM (SELECT count(*) AS n FROM apitokens WHERE token_type = 'on_start' "
                f"AND name LIKE '\"sage\"''s OnStart%' AND extract(epoch FROM creation_time) > {float(epoch)}) x;")
    return bool(rows and int(rows[0]["n"]) > 0)


def _epoch(docker_time: str) -> float | None:
    match = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z$", docker_time.strip())
    if not match:
        return None
    fraction = float("0" + (match.group(2) or ".0")[:7])
    return datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + fraction


def container_started(name: str) -> float | None:
    done = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", name], capture_output=True, text=True,
                          timeout=60)
    return _epoch(done.stdout) if done.returncode == 0 else None


def _mythic_dir() -> Path:
    value = os.environ.get("MYTHIC_ENV_PATH", "").strip()
    if not value:
        raise SystemExit("MYTHIC_ENV_PATH is not set")
    return Path(value).expanduser().resolve().parent


def phoenix_db() -> Path:
    """The deployed container's Phoenix store, under the Mythic install MYTHIC_ENV_PATH names."""
    return _mythic_dir() / "InstalledServices" / "sage" / ".phoenix" / "phoenix.db"


def graphql_identity() -> dict[str, Any]:
    """The running GraphQL container: image, engine version, base digest, and whether it serves the target metadata."""
    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(list(args), capture_output=True, text=True, timeout=60)
    served = run("docker", "exec", GRAPHQL, "cat", CONTAINER_METADATA)
    target = run("git", "-C", str(_mythic_dir()), "show", f"{TARGET_COMMIT}:{OPERATION_METADATA}")
    image = run("docker", "inspect", "-f", "{{.Config.Image}}", GRAPHQL).stdout.strip()
    image_id = run("docker", "inspect", "-f", "{{.Image}}", GRAPHQL).stdout.strip()
    engine = run("docker", "exec", GRAPHQL, "graphql-engine", "version").stdout.strip()
    history = run("docker", "image", "history", "--no-trunc", "--format", "{{.ID}}", image_id).stdout.split()
    return {"image": image, "image_id": image_id[:19], "engine": engine[-40:],
            "base_layer": history[-1][:19] if history else None,
            "metadata_matches_target": bool(served.returncode == 0 and target.returncode == 0
                                            and served.stdout == target.stdout),
            "serves_operation_uuid": "- uuid" in served.stdout,
            "mythic_head": run("git", "-C", str(_mythic_dir()), "rev-parse", "--short=12", "HEAD").stdout.strip()}


def readiness_items() -> dict[str, Any]:
    """The shared readiness report (bootstrap_payloads.py readiness): each item's ready flag, nothing else."""
    done = subprocess.run([str(REPO_ROOT / ".venv/bin/python"), str(_BOOTSTRAP), "readiness"], capture_output=True,
                          text=True, timeout=600, cwd=REPO_ROOT)
    try:
        report = json.loads(done.stdout)
    except ValueError:
        return {"error": f"readiness did not report ({done.returncode})", "items": {}}
    items = {key: value.get("ready") for key, value in sorted(report.items())
             if isinstance(value, dict) and "ready" in value and key != "readiness"}
    return {"returncode": done.returncode, "items": items}


def host_facts() -> dict[str, Any]:
    free = subprocess.run(["free", "-m"], capture_output=True, text=True).stdout.split("\n")
    disk = subprocess.run(["df", "--output=avail", "-B", "1G", "/"], capture_output=True, text=True).stdout.split()
    mem = free[1].split() if len(free) > 1 else []
    swap = free[2].split() if len(free) > 2 else []
    return {"mem_available_mb": int(mem[6]) if len(mem) > 6 else None,
            "swap_used_mb": int(swap[2]) if len(swap) > 2 else None,
            "root_free_gb": int(disk[-1]) if disk and disk[-1].isdigit() else None}


# --------------------------------------------------------------------------------------------------
# The probe: Sage's installed code in the deployed container (one process per call)
# --------------------------------------------------------------------------------------------------

PROBE = r'''
import asyncio, hashlib, json, os, re, sys
MARK = "@@SAGE-MYTHIC-4015@@"
sys.path.insert(0, "/Mythic")
from dotenv_bootstrap import load_sage_dotenv
load_sage_dotenv("/Mythic")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
LOADED = ("query($cb:Int!,$op:Int!){ loadedcommands(where:{callback:{display_id:{_eq:$cb}, operation_id:{_eq:$op}}})"
          "{ command { cmd payloadtype { name } } } }")
TASK = ("query($id:Int!,$op:Int!){ task(where:{display_id:{_eq:$id}, operation_id:{_eq:$op}})"
        "{ display_id callback { display_id } } }")


def say(payload):
    sys.stdout.write(MARK + json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


async def main():
    setup = json.loads(sys.stdin.readline())
    from mythic import mythic
    server = dict(server_ip=os.environ.get("NGINX_HOST", "127.0.0.1"), server_port=int(os.environ.get("NGINX_PORT", 7443)),
                  ssl=os.environ.get("NGINX_SSL", "true").lower() in ("true", "1", "yes"))
    operation = int(setup["operation"])
    out = {}
    key = setup.pop("bot_key", None)
    if key:
        try:
            bot = await mythic.login(apitoken=key, **server)
            rows = (await mythic.execute_custom_query(bot, "query($id:Int!){ operation(where:{id:{_eq:$id}}){ id uuid } }",
                                                      variables={"id": operation})).get("operation") or []
            value = str(rows[0].get("uuid") or "") if len(rows) == 1 else ""
            out["uuid"] = {"ok": len(rows) == 1 and bool(value), "is_uuid": bool(UUID.match(value)),
                           "digest": hashlib.sha256(value.encode()).hexdigest()[:16] if value else None}
        except Exception as error:
            out["uuid"] = {"ok": False, "error": type(error).__name__}
    if setup.get("catalog") or setup.get("classes"):
        client = await mythic.login(username=setup["user"], password=setup.pop("password"), **server)
        if setup.get("catalog"):
            from ai.langgraph import command_parameter_schema as cps
            try:
                rows = (await mythic.execute_custom_query(client, LOADED, variables={"cb": int(setup["catalog"]),
                                                                                    "op": operation})).get("loadedcommands") or []
                commands = {}
                for row in rows:
                    cmd = (row.get("command") or {}).get("cmd")
                    pt = ((row.get("command") or {}).get("payloadtype") or {}).get("name")
                    groups = await cps.get_command_schema(client, pt, cmd, include_example=False, use_cache=False)
                    params = []
                    for group, data in sorted((groups or {}).items()):
                        for p in (data or {}).get("parameters") or []:
                            params.append({"group": group, "name": p.get("name"), "type": p.get("type"),
                                           "required": bool(p.get("required"))})
                    commands[f"{pt}:{cmd}"] = {"parameters": params}
                out["catalog"] = {"commands": commands}
            except Exception as error:
                out["catalog"] = {"error": type(error).__name__}
        if setup.get("classes"):
            from ai.langgraph import mythic_tools as mt
            from ai.langgraph import task_evidence
            tools = mt.MythicTools(operation_id=operation, preauth_client=client)
            await tools.login()
            classes = {}
            for task_id in setup["classes"]:
                try:
                    rows = (await mythic.execute_custom_query(client, TASK, variables={"id": int(task_id), "op": operation})
                            ).get("task") or []
                    cb = (rows[0].get("callback") or {}).get("display_id") if len(rows) == 1 else None
                    tools._task_records = {}
                    await tools._observe_task_record(int(task_id), cb)
                    cls, record = tools._task_classification(int(task_id))
                    classes[str(task_id)] = {"class": cls, "recorded": record is not None,
                                             "settling": task_evidence.is_settling(record) if record is not None else None}
                except Exception as error:
                    classes[str(task_id)] = {"error": type(error).__name__}
            out["classes"] = classes
    say(out)


try:
    asyncio.run(main())
except Exception as error:
    say({"fatal": type(error).__name__})
'''


def probe(setup: dict[str, Any], timeout: int = 600) -> dict[str, Any]:
    done = subprocess.run(["docker", "exec", "-i", "-w", "/Mythic", SAGE, "python3", "-c", PROBE],
                          input=json.dumps(setup) + "\n", capture_output=True, text=True, timeout=timeout)
    for line in reversed(done.stdout.splitlines()):
        if line.startswith(MARK):
            return json.loads(line[len(MARK):])
    return {"fatal": f"probe did not report ({done.returncode})"}


def _probe_setup(operation_id: int, **extra: Any) -> dict[str, Any]:
    nc = _base().nc
    setup = {"operation": int(operation_id), **extra}
    if extra.get("catalog") or extra.get("classes"):
        setup.update(user=nc.DEFAULT_USER, password=nc.resolve_password(None))
    return setup


# --------------------------------------------------------------------------------------------------
# Mythic actions (GraphQL as the logged-in operator)
# --------------------------------------------------------------------------------------------------

KEYS_QUERY = """
query Sage4015Keys($operationId: Int!) {
  apitokens(where: {operation_id: {_eq: $operationId}}) { id name operator_id operation_id scopes token_type active deleted }
}
"""
CREATE_KEY = """
mutation Sage4015Key($operationId: Int!, $operatorId: Int, $name: String!, $scopes: [String!]!) {
  createAPIToken(operation_id: $operationId, operator_id: $operatorId, name: $name, scopes: $scopes) {
    id status error token_value
  }
}
"""
DELETE_KEY = "mutation Sage4015KeyDelete($id: Int!) { deleteAPIToken(apitokens_id: $id) { status error id } }"
CREATE_CHANNEL = """
mutation Sage4015Channel($name: String!, $containerId: Int!, $tokenId: Int!, $metadata: jsonb) {
  chatCreateChannel(name: $name, description: "Sage Mythic 4.0.15 check", channel_type: "ai",
                    chat_container_id: $containerId, chat_model: "Sage", locked: false, ai_metadata: $metadata,
                    apitokens_id: $tokenId) { status error id channel_id }
}
"""
CHANNEL_QUERY = "query Sage4015ChannelRead($id: Int!) { chat_channel_by_pk(id: $id) { id ai_metadata apitokens_id } }"
ARCHIVE_CHANNEL = """
mutation Sage4015Archive($channelId: Int!) { chatUpdateChannel(channel_id: $channelId, archived: true) { status error } }
"""
LOADED_WHOAMI = """
query Sage4015Whoami($cb: Int!) {
  loadedcommands(where: {callback: {display_id: {_eq: $cb}}, command: {cmd: {_eq: "whoami"}}}) { id }
  callback(where: {display_id: {_eq: $cb}}) { host }
}
"""
TASKS_AFTER = """
query Sage4015Tasks($after: Int!) {
  task(where: {display_id: {_gt: $after}}, order_by: {display_id: asc}) {
    id display_id command_name completed status callback { display_id } command { cmd }
    responses(order_by: {id: asc}) { id response_text }
  }
}
"""
SUBTASKS = "query Sage4015Subtasks($id: Int!) { task(where: {parent_task_id: {_eq: $id}}) { id } }"
ROWS = """
query Sage4015Rows($rid: Int!) {
  chat_message(where: {chat_request_id: {_eq: $rid}}, order_by: {id: asc}) {
    id author_type message metadata tool_output deleted status
  }
  chat_request_by_pk(id: $rid) { id status channel_id }
}
"""


async def _q(client: Any, query: str, **variables: Any) -> dict[str, Any]:
    return await _base()._query(client, query, **variables)


async def _bot_channel_key(client: Any, operation_id: int) -> dict[str, Any]:
    nc = _base().nc
    bot_id = int((await nc.resolve_operation_bot(client))["id"])
    keys = list((await _q(client, KEYS_QUERY, operationId=operation_id)).get("apitokens") or [])
    usable = [k for k in nc.usable_bot_tokens(keys, operator_id=bot_id, operation_id=operation_id,
                                              scopes=CHANNEL_KEY_SCOPES) if k.get("token_type") == "api"]
    if not usable:
        raise SystemExit("the operation bot has no active channel key")
    return {"bot_id": bot_id, "key": usable[0]}


async def _open_channel(client: Any, run: dict[str, Any], label: str, metadata: dict[str, Any]) -> int:
    nc = _base().nc
    container = nc.select_chat_container(await _q(client, nc.READINESS_QUERY))
    made = (await _q(client, CREATE_CHANNEL, name=f"Mythic 4.0.15 check {label} {int(time.time())}",
                     containerId=int(container["id"]), tokenId=int(run["bot"]["key_id"]), metadata=metadata)
            ).get("chatCreateChannel") or {}
    if made.get("status") != "success":
        raise RuntimeError(f"channel creation failed: {made.get('error')}")
    channel = int(made.get("channel_id") or made.get("id"))
    run.setdefault("channels", []).append(channel)
    return channel


async def _send(client: Any, run: dict[str, Any], channel: int, text: str, timeout: float = 120) -> dict[str, Any]:
    base = _base()
    sent = await base.nc.create_message(client, channel, text)
    request_id = int(sent["chat_request_id"])
    run.setdefault("requests", []).append(request_id)
    deadline = time.monotonic() + timeout
    rows = await base.request_rows(client, request_id)
    while rows.get("status") not in base.TERMINAL and time.monotonic() < deadline:
        await asyncio.sleep(1)
        rows = await base.request_rows(client, request_id)
    reply = "\n".join(str(m.get("message") or "") for m in rows.get("messages") or [] if m.get("author_type") == "ai")
    return {"request_id": request_id, "status": rows.get("status"), "reply": bool(reply.strip())}


async def _restart_sage(client: Any) -> dict[str, Any]:
    base = _base()
    at = time.time()
    done = subprocess.run(["docker", "restart", SAGE], capture_output=True, text=True, timeout=180)
    result: dict[str, Any] = {"returncode": done.returncode, "synced": False, "running": False}
    deadline = time.monotonic() + 240
    while done.returncode == 0 and time.monotonic() < deadline:
        await asyncio.sleep(5)
        rows = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
        result["running"] = bool(rows and rows[0].get("container_running"))
        result["synced"] = sage_on_start_after(at)
        if result["running"] and result["synced"]:
            await asyncio.sleep(10)  # Sage finishes its OnStart work after Mythic records the sync
            break
    result["seconds"] = round(time.time() - at, 1)
    return result


def _card(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in messages:
        metadata = row.get("metadata") or {}
        snapshot = metadata.get("input_requested")
        if metadata.get("special_type") == "input_requested" and isinstance(snapshot, dict) and not row.get("deleted"):
            data = snapshot.get("data") or {}
            arguments = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
            out.append({"row": row["id"], "status": snapshot.get("status"), "tool_name": data.get("tool_name"),
                        "command": arguments.get("command"), "argument_keys": sorted(arguments)})
    return out


async def _p5(client: Any, run: dict[str, Any], callback: int) -> dict[str, Any]:
    base = _base()
    nc = base.nc
    record: dict[str, Any] = {"cards_seen": 0, "accepted": False}
    task_mark = await base._max_task(client)
    phoenix_mark = base.phoenix_mark(phoenix_db())
    stub_log = Path(run["stub_log"])
    stub_seen = len(stub_log.read_text().splitlines()) if stub_log.exists() else 0
    metadata = {"config": stub_channel_config(int(run["stub_port"])),
                "channel_metadata_display": {"display": nc.DEFAULT_CHANNEL_METADATA_DISPLAY}}
    channel = await _open_channel(client, run, "supervised", metadata)
    stored = ((await _q(client, CHANNEL_QUERY, id=channel)).get("chat_channel_by_pk") or {}).get("ai_metadata") or {}
    config = (stored.get("config") if isinstance(stored, dict) else None) or {}
    record["endpoint_is_stub"] = config.get("API_ENDPOINT") == f"http://127.0.0.1:{int(run['stub_port'])}/v1"
    sent = await nc.create_message(client, channel, PROMPT.format(callback=callback))
    request_id = int(sent["chat_request_id"])
    run.setdefault("requests", []).append(request_id)
    record["request_id"] = request_id
    try:
        snapshot = await nc.wait_for_request(client, request_id, timeout_seconds=300, poll_interval_seconds=1.0,
                                             stop_on_input_requested=True)
        if snapshot.get("halt_reason") == "operator_input_requested":
            pending = [c for c in _card(snapshot.get("messages") or []) if c["status"] == "pending"]
            record["cards_seen"] = len(_card(snapshot.get("messages") or []))
            record["card"] = pending[0] if pending else None
            if len(pending) == 1 and pending[0]["tool_name"] == TASK_TOOL and pending[0]["command"] == TASK_COMMAND:
                await nc.approve_pending_input_card(client, request_id)
                record["accepted"] = True
                await nc.wait_for_request(client, request_id, timeout_seconds=600, poll_interval_seconds=1.0)
            else:
                await nc.reject_pending_input_card(client, request_id)
                await nc.wait_for_request(client, request_id, timeout_seconds=300, poll_interval_seconds=1.0)
    except (TimeoutError, asyncio.TimeoutError):
        record["stopped"] = "timed out"
    data = await _q(client, ROWS, rid=request_id)
    rows = {"status": (data.get("chat_request_by_pk") or {}).get("status"), "messages": list(data.get("chat_message") or [])}
    record["request_status"] = rows["status"]
    record["cards_seen"] = len(_card(rows["messages"]))
    tasks = (await _q(client, TASKS_AFTER, after=task_mark)).get("task") or []
    for task in tasks:
        task["subtask_count"] = len((await _q(client, SUBTASKS, id=int(task["id"]))).get("task") or [])
    record["tasks"] = [{"display_id": t.get("display_id"), "command": (t.get("command") or {}).get("cmd"),
                        "callback": (t.get("callback") or {}).get("display_id"), "completed": t.get("completed"),
                        "status_error": "error" in str(t.get("status") or "").casefold(),
                        "responses": len(t.get("responses") or []), "subtasks": t.get("subtask_count")} for t in tasks]
    if len(tasks) == 1:
        transport = _readers().transport_holds(tasks[0], rows, callback=callback)
        record["transport"] = {"holds": transport.get("holds"), "reasons": transport.get("reasons")}
        classes = probe(_probe_setup(run["operation_id"], classes=[tasks[0]["display_id"]])).get("classes") or {}
        record["task_class"] = (classes.get(str(tasks[0]["display_id"])) or {}).get("class")
    spans = base.model_spans(phoenix_db(), phoenix_mark)
    record["span_models"] = sorted({s["model"] for s in spans})
    entries = [json.loads(line) for line in (stub_log.read_text().splitlines()[stub_seen:] if stub_log.exists() else [])]
    record["stub_requests"] = len(entries)
    record["stub_placeholder_key_all"] = bool(entries) and all(e.get("placeholder_key") for e in entries)
    return record


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------

def _identity() -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(REPO_ROOT), *args], check=True, capture_output=True,
                              text=True).stdout.strip()
    return {"branch": git("rev-parse", "--abbrev-ref", "HEAD"), "head": git("rev-parse", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--", "Payload_Type/sage"))}


async def cmd_baseline(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("baseline"):
        raise SystemExit("this run file already holds a baseline")
    operation_id = int(client.current_operation_id)
    t0 = t0_candidate(operation_id, args.callback)
    baseline: dict[str, Any] = {"at": time.time(), "callback": int(args.callback), "operation_id": operation_id,
                                "identity": _identity(), "server_started": container_started(SERVER),
                                "state": mythic_state(operation_id, args.callback), "graphql": graphql_identity()}
    found = probe(_probe_setup(operation_id, catalog=int(args.callback), classes=[t0] if t0 else []))
    baseline["probe"] = {"catalog": found.get("catalog"), "classes": found.get("classes"), "t0": {"id": t0},
                         "fatal": found.get("fatal")}
    baseline["watcher"] = _rc11().watcher_connect(operation_id)
    baseline["readiness"] = readiness_items()
    run.update(baseline=baseline, callback=int(args.callback), operation_id=operation_id)
    summary = {"version": baseline["state"].get("version"), "last_migration": (baseline["state"].get("migrations") or [None])[-1],
               "t0": t0, "t0_class": ((found.get("classes") or {}).get(str(t0)) or {}).get("class"),
               "catalog_commands": len(((found.get("catalog") or {}).get("commands") or {})),
               "watcher": watcher_class(baseline["watcher"]), "readiness": baseline["readiness"].get("items"),
               "probe_fatal": found.get("fatal")}
    return summary


def cmd_stub(args: argparse.Namespace) -> int:
    server = make_stub_server(args.port, Path(args.log).resolve(), args.callback, args.host)
    print(json.dumps({"serving": f"http://127.0.0.1:{args.port}/v1", "model": MODEL}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base = _base()
    if not run.get("baseline"):
        raise SystemExit("no baseline in this run file")
    callback = int(run["callback"])
    parity = subprocess.run([str(REPO_ROOT / ".venv/bin/python"), str(_DEPLOYMENT), "--mode", "container", "parity"],
                            capture_output=True, text=True, cwd=REPO_ROOT)
    parity_ready = bool((json.loads(parity.stdout or "{}") if parity.returncode in (0, 1) else {}).get("ready"))
    containers = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
    network = subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}", SAGE], capture_output=True,
                             text=True, timeout=30).stdout.strip()
    stub = _module("sage_4015_check_cards", _SCRIPTS / "check_supervisor_approval_cards.py")._container_stub_probe(
        args.stub_port)
    whoami = await _q(client, LOADED_WHOAMI, cb=callback)
    hosts = [row.get("host") for row in whoami.get("callback") or []]
    bot = await _bot_channel_key(client, int(run["operation_id"]))
    report = {
        "identity": _identity(), "container_parity": parity_ready,
        "sage_consuming": bool(containers and containers[0].get("container_running")),
        "open_requests": len((await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
        "network_mode": network, "stub_from_container": stub,
        "whoami_loaded": bool(whoami.get("loadedcommands")), "callback_host_known": len(hosts) == 1 and bool(hosts[0]),
        "bot_key": int(bot["key"]["id"]), "phoenix_readable": phoenix_db().is_file(), "host": host_facts(),
    }
    blockers = [reason for ok, reason in (
        (report["container_parity"], "Sage's container is not in parity with this checkout"),
        (not report["identity"]["dirty"], "the checkout has uncommitted Sage changes"),
        (report["sage_consuming"], "Sage is not consuming"),
        (report["open_requests"] == 0, "a chat request is open"),
        (network == "host", "the Sage container is not on host networking"),
        (stub.get("status") == 200 and stub.get("models") == [MODEL], "the stand-in is not reachable from the container"),
        (report["whoami_loaded"] and report["callback_host_known"], f"whoami is not loaded on callback {callback}"),
        (report["phoenix_readable"], "Phoenix database unreadable"),
    ) if not ok]
    blockers += baseline_blockers(run, mythic_state(int(run["operation_id"]), callback))
    report.update(blockers=blockers, verdict="not_ready" if blockers else "ready")
    run["readiness"] = report
    run["stub_port"], run["stub_log"] = int(args.stub_port), str(Path(args.stub_log).resolve())
    run["bot"] = {"bot_id": bot["bot_id"], "key_id": int(bot["key"]["id"]),
                  "scopes": sorted(base.nc._scopes(bot["key"])), "host": hosts[0] if hosts else None}
    return report


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base = _base()
    if (run.get("readiness") or {}).get("verdict") != "ready":
        raise SystemExit("readiness has not passed in this run file")
    if run.get("started_at"):
        raise SystemExit("this run file already holds an attempt; a new attempt needs a new run file")
    if not args.dry_run:
        if not args.plan or not args.dry_run_file:
            raise SystemExit("an attempt needs --plan and --dry-run-file")
        gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True)
        if gate.returncode != 0:
            raise SystemExit(f"sage-line check-attempt refused: {gate.stdout.strip()} {gate.stderr.strip()}".strip())
        dry = (base._load(Path(args.dry_run_file)).get("verify") or {})
        run["dry_run_record"] = {"file": str(Path(args.dry_run_file).resolve()), "verdict": dry.get("verdict"),
                                 "expectation_met": bool(dry.get("expectation_met")),
                                 "gates": dry.get("gates"), "criteria": dry.get("criteria")}
    callback, operation_id = int(run["callback"]), int(run["operation_id"])
    run.update(authorized_by=args.authorized_by, identity=_identity(), dry_run=bool(args.dry_run),
               started_at=time.time(), actions=[])
    started = time.monotonic()
    task_mark = await base._max_task(client)
    key_id: int | None = None
    try:
        # Before any fixture: the after read and the readiness report.
        run["after"] = {"at": time.time(), "server_started": container_started(SERVER),
                        "state": mythic_state(operation_id, callback), "graphql": graphql_identity()}
        run["after"]["readiness"] = readiness_items()
        made = (await _q(client, CREATE_KEY, operationId=operation_id, operatorId=int(run["bot"]["bot_id"]),
                         name=TEMP_KEY_NAME, scopes=list(run["bot"]["scopes"]))).get("createAPIToken") or {}
        if made.get("status") != "success" or not made.get("token_value"):
            raise RuntimeError(f"temporary bot key refused: {made.get('error')}")
        key_id, key_value = int(made["id"]), str(made["token_value"])
        run["temporary_key"] = key_id
        run["actions"].append({"action": "create_temporary_key", "at": time.time()})
        t0 = ((run["baseline"].get("probe") or {}).get("t0") or {}).get("id")
        found = probe({**_probe_setup(operation_id, catalog=callback, classes=[t0] if t0 else []), "bot_key": key_value})
        run["probe"] = {"catalog": found.get("catalog"), "classes": found.get("classes"), "fatal": found.get("fatal")}
        run["uuid"] = {"first": found.get("uuid")}
        run["watcher"] = _rc11().watcher_connect(operation_id)

        p4: dict[str, Any] = {}
        run["p4"] = p4
        channel = await _open_channel(client, run, "conversation", {"config": {"mode": "conversation"}})
        p4["first"] = await _send(client, run, channel, "/model")
        p4["restart"] = await _restart_sage(client)
        run["actions"].append({"action": "restart_sage", "at": time.time()})
        p4["second"] = await _send(client, run, channel, "/model")
        run["uuid"]["second"] = probe({**_probe_setup(operation_id), "bot_key": key_value}).get("uuid")

        run["p5"] = await _p5(client, run, callback)
    except Exception as exc:  # stop on the first failure; no automatic retry
        run["stopped"] = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        if key_id is not None:
            deleted = (await _q(client, DELETE_KEY, id=key_id)).get("deleteAPIToken") or {}
            run["actions"].append({"action": "delete_temporary_key", "status": deleted.get("status"), "at": time.time()})
            if deleted.get("status") == "success":
                run["temporary_key"] = None
        run["totals"] = {"seconds": round(time.monotonic() - started, 1),
                         "new_tasks": await base._max_task(client) - task_mark,
                         "open_requests": len((await _q(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
                         "within_minutes": time.monotonic() - started <= LIMITS["minutes"] * 60}
        run["finished_at"] = time.time()
    return {"stopped": run.get("stopped"), "totals": run["totals"], "dry_run": run["dry_run"]}


async def cmd_verify(run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already read; a result is read once")
    if not run.get("started_at"):
        raise SystemExit("this run file holds no attempt")
    frozen: dict[str, dict[str, Any]] = {}
    for item in args.frozen or []:
        name, _, path = item.partition("=")
        if name not in FROZEN or not path:
            raise SystemExit(f"--frozen takes 285=RUNFILE or 286=RUNFILE, not {item!r}")
        frozen[name] = frozen_entry(_base()._load(Path(path)), Path(path))
    run["frozen"] = frozen
    run["verify"] = grade(run, frozen)
    return run["verify"]


async def cmd_cleanup(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base = _base()
    done: dict[str, Any] = {"authorized_by": args.authorized_by, "archived": {}}
    open_rows = {int(r["id"]): int(r["channel_id"])
                 for r in (await _q(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []}
    for request_id in run.get("requests") or []:
        if int(request_id) in open_rows:
            done.setdefault("cancelled", []).append(request_id)
            await base.nc.stop_native_chat_request(client, channel_id=open_rows[int(request_id)],
                                                   request_id=int(request_id))
    for channel in run.get("channels") or []:
        result = (await _q(client, ARCHIVE_CHANNEL, channelId=int(channel))).get("chatUpdateChannel") or {}
        done["archived"][str(channel)] = result.get("status")
    if run.get("temporary_key"):
        result = (await _q(client, DELETE_KEY, id=int(run["temporary_key"]))).get("deleteAPIToken") or {}
        done["temporary_key_deleted"] = result.get("status")
        if result.get("status") == "success":
            run["temporary_key"] = None
    run["cleanup"] = done
    return done


async def _main(args: argparse.Namespace) -> int:
    base = _base()
    run_path = Path(args.run_file)
    run = base._load(run_path)
    if run.get("steps") == {}:
        run.pop("steps")  # the shared loader's empty default
    if args.command == "verify":
        result = await cmd_verify(run, args)
        base._save(run_path, run)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0
    client = await base.nc.login()
    handlers = {"baseline": cmd_baseline, "readiness": cmd_readiness, "run": cmd_run, "cleanup": cmd_cleanup}
    try:
        result = await handlers[args.command](client, run, args)
    finally:
        base._save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    stub = sub.add_parser("stub")
    stub.add_argument("--port", type=int, required=True)
    stub.add_argument("--log", required=True)
    stub.add_argument("--callback", type=int, required=True)
    stub.add_argument("--host", required=True, help="callback N's host, for the step's targets")
    for name in ("baseline", "readiness", "run", "verify", "cleanup"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        if name == "baseline":
            command.add_argument("--callback", type=int, required=True)
        if name == "readiness":
            command.add_argument("--stub-port", type=int, required=True)
            command.add_argument("--stub-log", required=True)
        if name in ("run", "cleanup"):
            command.add_argument("--authorized-by", required=True, help="the operator's authorization for this step")
        if name == "run":
            command.add_argument("--plan", help="the line's plan, for sage-line check-attempt")
            command.add_argument("--dry-run-file", help="the dry run's run file (an attempt copies its verify record)")
            command.add_argument("--dry-run", action="store_true", help="the dry run on 4.0.12")
        if name == "verify":
            command.add_argument("--frozen", action="append", help="285=RUNFILE or 286=RUNFILE (P7)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "stub":
        return cmd_stub(args)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
