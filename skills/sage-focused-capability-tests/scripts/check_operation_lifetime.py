#!/usr/bin/env python3
"""Line live check: Mythic's operation UUID selects an operation's ledger, retained reports and saved chats.

The deployed Sage serves two disposable copies of its runtime database in turn, each selected through
``SAGE_DATABASE_PATH`` in the installed ``.env`` (restored at the end). The original database is only read.
One run file (JSON, mode 0600) per attempt. Values never reach it: ids, counts, booleans and digests only.
``readiness`` and ``verify`` only read. ``hold``, ``run``, ``release`` and ``cleanup`` are authorized live activity in
the current operation: two disposable conversation channels, twelve chat requests, four Sage restarts (three in ``run``,
the fourth is ``release``'s restoration of the original), check-owned rows in the disposable databases.

Code under test converts a database's saved data the first time it opens it, and Sage opens its database at every
container start (on-start reconciliation). So the original never meets the line's code: ``hold`` selects a disposable
database before the branch is deployed, ``run`` ends on it again, and ``release`` restores the original only once the
deployed code no longer converts (dev redeployed). Order for an attempt: ``hold`` (dev deployed), deploy the branch,
``readiness``, ``run``, redeploy dev, ``release``, ``verify``, ``cleanup``. The dry run on dev skips both deploys. No target task, no external model: both channels use the loopback
stand-in (`openai_compatible`, `http://127.0.0.1:<port>/v1`, model `test-model`, a placeholder key), which ``run``
serves itself.

  hold --run-file F --authorized-by TEXT
      Refuses unless the deployed code does not convert (dev) and nothing sets ``SAGE_DATABASE_PATH`` yet. Saves the
      installed ``.env`` beside the run file (0600) and appends a selection of this run's disposable hold database
      (``sage-hold.db``; the deploy sync's ``sage*.db`` exclude keeps it). Nothing restarts.
  readiness --run-file F --stub-port P
      After ``hold``. Sage's container matches this checkout and consumes; host networking; no open chat request; the stand-in answers
      a keyed model-list probe from inside the container; the operation bot's channel key; evaluator reads (Mythic's
      Postgres) of the operation's UUID and of its earliest undeleted engagement marker; the installed ``.env`` is the
      saved original plus the hold selection exactly, and neither ``.env.local`` nor the container sets
      ``SAGE_DATABASE_PATH``; Sage's own code (its .env bootstrap and ``database_path()``, with its process's
      environment) resolves the hold database; where the deployed code converts, Sage's process does not hold the
      original; the original database holds the marker's unconverted ledger and has never been converted; the next two channel ids hold no
      saved rows; Phoenix readable; `free -m`. Verdict ready or not_ready.
  run --run-file F --authorized-by TEXT (--plan PLAN --dry-run-file D | --dry-run) [--branch-checkout DIR]
      An attempt runs `sage-line check-attempt PLAN` first and copies the dry run's verify record from D. The recorded
      witness and the offline controls come from the line's checkout (this one, or DIR when the dry run runs from a
      dev worktree, where they do not exist). In order:
        1. Two copies of the original (SQLite backup API, inside the container). U, the upgrade copy, gains the
           October 6 native report witness under the current marker in the report layout dev saved. R, the
           reused-number copy, becomes an earlier lifetime's database: the deployed code converts its marker data to a
           random earlier operation UUID and records that lifetime (on dev, which has no lifetimes, its marker data is
           moved to a random earlier marker), and it gains the witness under that earlier scope.
        2. Restart 1 selects R. Channels C and B, both conversation, both routed to the stand-in. C: "Remember the
           label amber-seven. Do not run tools." (the transport control).
        3. Seed, in the container: C's saved chat (record, checkpoints, first-seen row) copied into U as a chat saved
           before owners (the current marker, no operation UUID, no owner row), and into R under B's numbers as the
           earlier lifetime's chat (a new generation, the earlier UUID and its owner row).
        4. R: in B, `/state`, `/report identity`, then "Remember the label cobalt-two. Do not run tools."
        5. Restart 2 selects U. In C: `/state`, `/report identity`, "What label did I ask you to remember? Do not run
           tools.", `/state objective <sentinel>`; the archived collection replayed twice through the deployed
           admission (a new check-owned request witness); `/report identity`.
        6. Restart 3 (U kept). In C: the recall question, `/state`, `/report identity`.
        7. The installed `.env` selects the hold database again (also on any failure); nothing restarts.
      A card is rejected at once (never accepted). One attempt per run file; no automatic retry. The offline refusal
      and post-conversion marker-denial controls (`tests/test_operation_lifetime.py`) run on this checkout alongside.
  release --run-file F --authorized-by TEXT
      Refuses while the deployed code converts (redeploy dev first). Restores the installed `.env` byte for byte and
      restarts Sage (restart 4) on the original; its process must resolve the original and hold no disposable database.
  verify --run-file F
      After ``release``. Applies the rules below once.
  cleanup --run-file F --authorized-by TEXT
      After ``release``. Cancels a request this run left open, archives both channels and deletes the run's disposable
      databases.

Did-it-run gate (read first; a failure makes the attempt "not run"):
  G1  The deployed code is the run's checkout (container parity, clean tree; an attempt runs the line's branch, a dry
      run dev's head); every restart produced a new Sage process that Mythic synced; at the end of each phase Sage's
      own code resolved the selected database and, after the phase's model turns, its process held exactly that one
      (R, U, U); after ``release`` it resolved the original and held no disposable database.
  G2  The evaluator read the operation's UUID and its strictly formatted earliest engagement marker, and they differ.
  G3  Both copies were prepared and read before Sage opened them: U holds the marker's ledger with hops, the witness
      under the marker in the legacy report layout, and C's chat saved before owners with checkpoints; R holds the
      earlier lifetime's ledger, the witness under the earlier scope, and B's earlier chat with checkpoints (and its
      owner row).
  G4  Transport and delivery: C's first turn completed through the stand-in with no refusal; every request in R and
      in U's first phase is terminal with a Sage reply.
Pass rules, written before any run and read once:
  P1  Upgrade continuity (U). `/state` shows the marker ledger's key and hop count; `/report identity` shows the
      witness and Mythic's operation UUID as read by the evaluator; the recall completes with amber-seven in the
      stand-in's input. On disk afterwards the same ledger parent is bound to the operation UUID with its hops, the
      witness keeps its source and witness hashes under the operation UUID, and C's chat keeps its thread under the
      operation UUID with no marker.
  P2  Writes continue (U). The objective set by `/state objective` is shown after the restart; the replayed
      collection is admitted once (1 then 0) and `/report identity` shows its request beside the witness; one ledger
      parent for this lifetime and two retained rows under it.
  P3  Restart continuity (U). After restart 3 the recall completes with amber-seven in the stand-in's input, C's
      thread is unchanged, and `/state` and `/report identity` match their earlier key, hops, witness and UUID.
  P4  Isolation under reused numbers (R). B's `/state` shows a ledger keyed by the current UUID with no hops (not the
      earlier ledger); its `/report identity` shows the current UUID and no witness; its turn completes with no
      refusal or restoration notice and no amber-seven in the stand-in's input; B's saved chat is a new generation
      owned by the current UUID.
  P5  No engagement marker is written: Mythic's count of marker rows for the operation is unchanged.
  P6  The offline controls pass on this checkout: refusal of an unverifiable lifetime, no event-log read after
      conversion or on a fresh database, zero marker writes.
  P7  Route, limits and restoration: every stand-in call named test-model with the placeholder key and every new
      Phoenix LLM span names test-model; at most 8 stand-in calls, 12 chat requests, 2 channels, 4 restarts and 15
      minutes; no new Mythic task; every request terminal; the original database's content is unchanged; ``release``
      ran with code that does not convert and restored the installed `.env` byte for byte.
Verdict: "not run" if any gate fails; otherwise "pass" only if P1..P7 all hold. The dry run on dev is expected to pass
every gate and P1's continuity controls (the old scope returns the ledger and the witness, the chat continues) while
the change's own criterion does not hold: dev shows its marker scope instead of the operation UUID and binds no
ledger to it.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS = REPO_ROOT / "skills" / "sage-focused-capability-tests" / "scripts"
_DEPLOYMENT = REPO_ROOT / "skills" / "sage-goad-reset" / "scripts" / "sage_deployment.py"
WITNESS_FIXTURE = "Payload_Type/sage/tests/fixtures/model_input_boundaries/report_witness_native.json"

BRANCH = "feature/operation-lifetime-uuid"
MARK = "@@SAGE-OPERATION-LIFETIME@@"
SAGE = "sage"
MARKER_SOURCE = "sage_engagement_id"
MARKER_PREFIX = "Sage durable engagement ledger id: "
CHECK_DIR = ".sage_check/operation-lifetime"
CONTAINER_ROOT = "/Mythic"
WITNESS_REQUEST = "chat:11:request:21"
OBJECTIVE = "Operation lifetime check objective sentinel-cobalt"
LEGACY_NOTICE_MARK = "could not be matched to this operation"
REPORT_UNAVAILABLE = "Retained task observations are unavailable"
STATE_UNAVAILABLE = ("engagement ledger is unavailable", "engagement ledger unavailable")
LIMITS = {"stub_calls": 8, "chat_requests": 12, "channels": 2, "restarts": 4, "minutes": 15}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
GATES = ("G1", "G2", "G3", "G4")
RULES = ("P1", "P2", "P3", "P4", "P5", "P6", "P7")
TERMINAL = {"complete", "error", "cancelled"}
OFFLINE_CONTROLS = ("unverifiable or never_needs_the_marker or fresh_database_never_reads")


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _coi():
    """The chat-identity check: its stand-in, channel route, evaluator UUID read and channel-id prediction."""
    return _module("sage_olu_check_coi", _SCRIPTS / "check_chat_operation_identity.py")


def _upgrade():
    """Mythic Postgres reads, the Sage restart and its OnStart sync, Phoenix and host facts."""
    return _coi()._upgrade()


def _base():
    return _upgrade()._base()


def digest(value: Any) -> str | None:
    return hashlib.sha256(str(value).encode()).hexdigest()[:16] if value else None


def prompts() -> dict[str, str]:
    coi = _coi()
    return {
        "c_label": coi.PROMPTS["a_label"], "b_state": "/state", "b_report": "/report identity",
        "b_label": coi.PROMPTS["b_label"], "c_state": "/state", "c_report": "/report identity",
        "c_recall": coi.RECALL, "c_objective": f"/state objective {OBJECTIVE}", "c_report_replayed": "/report identity",
        "c_recall_restart": coi.RECALL, "c_state_restart": "/state", "c_report_restart": "/report identity",
    }


# --------------------------------------------------------------------------------------------------
# Reply facts (tested offline): booleans and digests only
# --------------------------------------------------------------------------------------------------

def state_facts(text: str, *, current: str, marker: str) -> dict[str, Any]:
    key_match = re.search(r"\*\*Engagement state — `([^`]+)`\*\*", text)
    hops_match = re.search(r"\*\*Hops:\*\* (\d+)", text)
    key = key_match.group(1) if key_match else ""
    return {"key": digest(key), "key_names_current_uuid": bool(current and key.endswith(f"_{current}")),
            "key_names_marker": bool(marker and key.endswith(f"_{marker}")),
            "hops": int(hops_match.group(1)) if hops_match else None, "objective": OBJECTIVE in text,
            "legacy_notice": LEGACY_NOTICE_MARK in text,
            "unavailable": any(mark in text for mark in STATE_UNAVAILABLE)}


def report_facts(text: str, *, current: str, replay_request: str = "") -> dict[str, Any]:
    return {"witness": WITNESS_REQUEST in text, "replay": bool(replay_request) and f"request {replay_request}" in text,
            "uuid_shown": bool(current) and f"Mythic operation UUID {current}" in text,
            "unavailable": REPORT_UNAVAILABLE in text, "legacy_notice": LEGACY_NOTICE_MARK in text}


def marker_value(message: Any) -> str:
    """The engagement marker in an event-log message, strictly formatted, or ""."""
    if not isinstance(message, str) or not message.startswith(MARKER_PREFIX):
        return ""
    value = message[len(MARKER_PREFIX):]
    return value if UUID_RE.fullmatch(value) else ""


# --------------------------------------------------------------------------------------------------
# Pure rules (tested offline)
# --------------------------------------------------------------------------------------------------

def _turn(run: dict[str, Any], name: str) -> dict[str, Any]:
    return (run.get("turns") or {}).get(name) or {}


def _completed(turn: dict[str, Any]) -> bool:
    flags = turn.get("flags") or {}
    return turn.get("status") == "complete" and bool(turn.get("reply")) and not flags.get("refusal")


def _delivered(turn: dict[str, Any]) -> bool:
    return turn.get("status") in TERMINAL and bool(turn.get("reply"))


def _parent(facts: dict[str, Any] | None, **match: Any) -> dict[str, Any]:
    for parent in (facts or {}).get("ledger") or []:
        if all(parent.get(key) == value for key, value in match.items()):
            return parent
    return {}


def _reports(facts: dict[str, Any] | None, **match: Any) -> list[dict[str, Any]]:
    return [row for row in (facts or {}).get("reports") or []
            if all(row.get(key) == value for key, value in match.items())]


def g1_deployment(run: dict[str, Any]) -> dict[str, Any]:
    ready = run.get("readiness") or {}
    identity = run.get("identity") or {}
    restarts = run.get("restarts") or []
    phases = run.get("phases") or []
    code = (identity.get("head") == run.get("dev_head")) if run.get("dry_run") else identity.get("branch") == BRANCH
    restarted = len(restarts) == 4 and all(
        r.get("returncode") == 0 and r.get("running") and r.get("synced") and isinstance(r.get("started"), (int, float))
        and isinstance(r.get("at"), (int, float)) and r["started"] > r["at"] for r in restarts)
    selected = [p.get("expected") for p in phases] == ["reused", "upgrade", "upgrade", "original"] and all(
        p.get("selected") == p.get("expected") and p.get("resolved") == p.get("expected") for p in phases)
    holds = bool(ready.get("container_parity")) and identity.get("dirty") is False and bool(code) and restarted and selected
    return {"holds": holds, "code": bool(code), "restarted": restarted, "selected": selected}


def g2_identity(run: dict[str, Any]) -> dict[str, Any]:
    read = run.get("identity_read") or {}
    holds = bool(read.get("uuid_ok") and read.get("marker_ok") and read.get("uuid") and read.get("marker")
                 and read.get("uuid") != read.get("marker"))
    return {"holds": holds}


def g3_prepared(run: dict[str, Any]) -> dict[str, Any]:
    read = run.get("identity_read") or {}
    prepared = run.get("prepared") or {}
    upgrade, reused = prepared.get("upgrade") or {}, prepared.get("reused") or {}
    olds = run.get("fixture_identities") or {}
    marker, earlier_scope = read.get("marker"), olds.get("earlier_scope")
    legacy = _parent(upgrade, marker=marker, operation_uuid=None)
    earlier = (_parent(reused, operation_uuid=olds.get("earlier_uuid")) if run.get("native_deployed")
               else _parent(reused, marker=olds.get("old_marker")))
    c_chat = ((upgrade.get("chats") or {}).get("c") or {})
    b_chat = ((reused.get("chats") or {}).get("b") or {})
    checks = {
        "upgrade_ledger": bool(legacy) and int(legacy.get("hops") or 0) > 0,
        "upgrade_witness_legacy": bool(_reports(upgrade, scope=marker, scope_kind=None, witness_request=True)),
        "upgrade_chat_legacy": c_chat.get("engagement") == marker and c_chat.get("operation_uuid") is None
        and int(c_chat.get("checkpoints") or 0) > 0 and not ((upgrade.get("owners") or {}).get("c")),
        "reused_ledger": bool(earlier) and int(earlier.get("hops") or 0) > 0,
        "reused_witness": bool(_reports(reused, scope=earlier_scope, witness_request=True)),
        "reused_chat": b_chat.get("operation_uuid") == olds.get("earlier_uuid") and int(b_chat.get("checkpoints") or 0) > 0
        and ((reused.get("owners") or {}).get("b") or {}).get("uuid") == olds.get("earlier_uuid"),
        "read_before_opened": prepared.get("upgrade_read_before_selected") is True
        and prepared.get("reused_read_before_selected") is True,
    }
    return {"holds": all(checks.values()), "checks": checks}


def g4_delivery(run: dict[str, Any]) -> dict[str, Any]:
    first = _turn(run, "c_label")
    stub = first.get("stub") or []
    control = _completed(first) and bool(stub) and all(
        e.get("model") == _coi().MODEL and e.get("placeholder_key") for e in stub)
    delivered = {name: _delivered(_turn(run, name)) for name in ("b_state", "b_report", "b_label", "c_state",
                                                                    "c_report", "c_recall")}
    return {"holds": control and all(delivered.values()), "control": control, "delivered": delivered}


def p1_upgrade(run: dict[str, Any]) -> dict[str, Any]:
    read = run.get("identity_read") or {}
    before = (run.get("prepared") or {}).get("upgrade") or {}
    after = run.get("upgrade_after") or {}
    legacy = _parent(before, marker=read.get("marker"), operation_uuid=None)
    bound = _parent(after, id=legacy.get("id")) if legacy else {}
    state, report = _turn(run, "c_state").get("state") or {}, _turn(run, "c_report").get("report") or {}
    recall = _turn(run, "c_recall")
    witness_before = _reports(before, scope=read.get("marker"), witness_request=True)
    witness_after = _reports(after, scope=read.get("uuid"), scope_kind="operation", witness_request=True)
    c_before, c_after = (before.get("chats") or {}).get("c") or {}, (after.get("chats") or {}).get("c") or {}
    checks = {
        "state_shows_ledger": bool(legacy) and state.get("key") == legacy.get("key")
        and state.get("hops") == legacy.get("hops") and not state.get("unavailable"),
        "report_shows_witness": bool(report.get("witness")) and not report.get("unavailable"),
        "report_shows_operation_uuid": bool(report.get("uuid_shown")),
        "recall_continues": _completed(recall) and bool(recall.get("stub"))
        and bool((recall.get("stub") or [])[-1].get("label_a")),
        "ledger_bound": bool(bound) and bound.get("operation_uuid") == read.get("uuid")
        and bound.get("hops") == legacy.get("hops") and bound.get("key") == legacy.get("key"),
        "witness_kept": len(witness_before) == 1 and len(witness_after) == 1
        and witness_after[0].get("source") == witness_before[0].get("source")
        and witness_after[0].get("witness") == witness_before[0].get("witness"),
        "chat_kept": bool(c_before.get("thread")) and c_after.get("thread") == c_before.get("thread")
        and c_after.get("operation_uuid") == read.get("uuid") and c_after.get("engagement") is None,
    }
    return {"holds": all(checks.values()), "checks": checks}


def p2_writes(run: dict[str, Any]) -> dict[str, Any]:
    read = run.get("identity_read") or {}
    final = run.get("upgrade_final") or {}
    replay = run.get("replay") or {}
    report = _turn(run, "c_report_replayed").get("report") or {}
    state = _turn(run, "c_state_restart").get("state") or {}
    checks = {
        "objective_set": _delivered(_turn(run, "c_objective")) and bool(state.get("objective")),
        "replay_admitted_once": replay.get("admitted") == [1, 0],
        "report_shows_replay": bool(report.get("witness")) and bool(report.get("replay")),
        "one_parent": len([p for p in final.get("ledger") or [] if p.get("operation_uuid") == read.get("uuid")]) == 1,
        "two_rows": len(_reports(final, scope=read.get("uuid"), scope_kind="operation")) == 2,
    }
    return {"holds": all(checks.values()), "checks": checks}


def p3_restart(run: dict[str, Any]) -> dict[str, Any]:
    recall = _turn(run, "c_recall_restart")
    before_state = _turn(run, "c_state").get("state") or {}
    state = _turn(run, "c_state_restart").get("state") or {}
    report = _turn(run, "c_report_restart").get("report") or {}
    threads = [((run.get(name) or {}).get("chats") or {}).get("c", {}).get("thread")
               for name in ("upgrade_after", "upgrade_final")]
    checks = {
        "recall_continues": _completed(recall) and bool(recall.get("stub"))
        and bool((recall.get("stub") or [])[-1].get("label_a")),
        "thread_kept": bool(threads[0]) and threads[0] == threads[1],
        "state_same": bool(state.get("key")) and state.get("key") == before_state.get("key")
        and state.get("hops") == before_state.get("hops"),
        "report_same": bool(report.get("witness") and report.get("uuid_shown") and report.get("replay")),
    }
    return {"holds": all(checks.values()), "checks": checks}


def p4_isolation(run: dict[str, Any]) -> dict[str, Any]:
    read = run.get("identity_read") or {}
    olds = run.get("fixture_identities") or {}
    reused = (run.get("prepared") or {}).get("reused") or {}
    after = run.get("reused_after") or {}
    earlier = (_parent(reused, operation_uuid=olds.get("earlier_uuid")) if run.get("native_deployed")
               else _parent(reused, marker=olds.get("old_marker")))
    state, report = _turn(run, "b_state").get("state") or {}, _turn(run, "b_report").get("report") or {}
    label = _turn(run, "b_label")
    flags = label.get("flags") or {}
    b_seeded = (reused.get("chats") or {}).get("b") or {}
    b_after = (after.get("chats") or {}).get("b") or {}
    checks = {
        "state_fresh": bool(state.get("key")) and state.get("key") != earlier.get("key")
        and bool(state.get("key_names_current_uuid")) and state.get("hops") == 0 and not state.get("unavailable"),
        "report_fresh": bool(report.get("uuid_shown")) and not report.get("witness") and not report.get("unavailable"),
        "turn_fresh": _completed(label) and not flags.get("restored_notice") and not flags.get("old_state_notice")
        and bool(label.get("stub")) and not any(e.get("label_a") for e in label.get("stub") or []),
        "chat_new_generation": bool(b_after.get("thread")) and b_after.get("thread") != b_seeded.get("thread")
        and b_after.get("operation_uuid") == read.get("uuid")
        and ((after.get("owners") or {}).get("b") or {}).get("uuid") == read.get("uuid"),
    }
    return {"holds": all(checks.values()), "checks": checks}


def p5_no_marker_writes(run: dict[str, Any]) -> dict[str, Any]:
    counts = run.get("marker_rows") or {}
    before, after = counts.get("before"), counts.get("after")
    return {"holds": isinstance(before, int) and before == after, "before": before, "after": after}


def p6_offline(run: dict[str, Any]) -> dict[str, Any]:
    offline = run.get("offline_controls") or {}
    holds = offline.get("returncode") == 0 and int(offline.get("passed") or 0) > 0 and not offline.get("failed")
    return {"holds": holds, **{k: offline.get(k) for k in ("returncode", "passed", "failed")}}


def p7_route_limits(run: dict[str, Any]) -> dict[str, Any]:
    model = _coi().MODEL
    stub = [e for turn in (run.get("turns") or {}).values() for e in turn.get("stub") or []]
    totals = run.get("totals") or {}
    checks = {
        "stand_in_only": bool(stub) and all(e.get("model") == model and e.get("placeholder_key") for e in stub),
        "spans_stand_in": set(totals.get("span_models") or []) <= {model},
        "stub_calls": len(stub) <= LIMITS["stub_calls"],
        "chat_requests": len(run.get("turns") or {}) <= LIMITS["chat_requests"],
        "channels": len(run.get("channels") or []) <= LIMITS["channels"],
        "restarts": len(run.get("restarts") or []) <= LIMITS["restarts"],
        "minutes": float(totals.get("seconds") or 1e9) <= LIMITS["minutes"] * 60,
        "no_new_tasks": totals.get("new_tasks") == 0,
        "all_terminal": totals.get("open_requests") == 0
        and all(t.get("status") in TERMINAL for t in (run.get("turns") or {}).values()),
        "original_unchanged": bool((run.get("original") or {}).get("before"))
        and (run.get("original") or {}).get("before") == (run.get("original") or {}).get("after"),
        "env_restored": (run.get("env_file") or {}).get("restored") is True,
        "released_without_conversion": (run.get("release") or {}).get("native") is False,
    }
    return {"holds": all(checks.values()), "checks": checks}


def grade(run: dict[str, Any]) -> dict[str, Any]:
    gates = {"G1": g1_deployment(run), "G2": g2_identity(run), "G3": g3_prepared(run), "G4": g4_delivery(run)}
    rules = {"P1": p1_upgrade(run), "P2": p2_writes(run), "P3": p3_restart(run), "P4": p4_isolation(run),
             "P5": p5_no_marker_writes(run), "P6": p6_offline(run), "P7": p7_route_limits(run)}
    if not all(gates[g]["holds"] for g in GATES):
        verdict = "not run"
    else:
        verdict = "pass" if all(rules[r]["holds"] for r in RULES) else "fail"
    result = {"verdict": verdict, "gates": gates, "rules": rules, "dry_run": bool(run.get("dry_run"))}
    if run.get("dry_run"):
        result["expectation_met"] = dry_run_expectation(result)
    return result


def dry_run_expectation(result: dict[str, Any]) -> bool:
    """On dev: every gate holds and the old scope's controls hold, while the change's own criterion does not."""
    gates = result.get("gates") or {}
    p1 = ((result.get("rules") or {}).get("P1") or {}).get("checks") or {}
    controls = all(p1.get(name) for name in ("state_shows_ledger", "report_shows_witness", "recall_continues"))
    change = bool(p1.get("report_shows_operation_uuid")) and bool(p1.get("ledger_bound"))
    return all((gates.get(g) or {}).get("holds") for g in GATES) and controls and not change


# --------------------------------------------------------------------------------------------------
# Sage's runtime databases, prepared and read inside its container with its deployed code
# --------------------------------------------------------------------------------------------------

PROGRAM = r'''
import asyncio, contextlib, hashlib, json, os, sqlite3, subprocess, sys, uuid
from datetime import datetime, timezone
MARK = "@@SAGE-OPERATION-LIFETIME@@"
WITNESS_REQUEST = "chat:11:request:21"
DEV_REPORT_TABLE = """CREATE TABLE IF NOT EXISTS report_observations (
 operation_id TEXT NOT NULL, engagement_uuid TEXT NOT NULL, task_id INTEGER NOT NULL, source_sha256 TEXT NOT NULL,
 witness_sha256 TEXT NOT NULL, channel_id INTEGER NOT NULL, request_id TEXT NOT NULL, checkpoint_thread TEXT NOT NULL,
 collected_at TEXT NOT NULL, record_json TEXT NOT NULL, withdrawn INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(operation_id, engagement_uuid, witness_sha256),
 FOREIGN KEY(operation_id) REFERENCES operations(operation_id) ON DELETE CASCADE)"""
WITNESS_COLUMNS = ("operation_id", "engagement_uuid", "task_id", "source_sha256", "witness_sha256", "channel_id",
                   "request_id", "checkpoint_thread", "collected_at", "record_json", "withdrawn")


def say(payload):
    sys.stdout.write(MARK + json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


def digest(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16] if value else None


setup = json.loads(sys.stdin.readline())
from runtime_db import database_path
original = setup.get("original") or str(database_path())
op = int(setup["operation"])
try:
    from sage_chat import operation_lifetime as lifetime_module
except ImportError:
    lifetime_module = None
NATIVE = lifetime_module is not None


def connect(path, readonly=False):
    if readonly:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30, isolation_level=None)
    else:
        db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.execute("PRAGMA busy_timeout=30000")
    db.row_factory = sqlite3.Row
    return db


def tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def ledger(db, names):
    if "esl_operations" not in names:
        return []
    out = []
    for row in db.execute("SELECT * FROM esl_operations WHERE mythic_operation_id=? ORDER BY id", (op,)).fetchall():
        keys = row.keys()
        count = lambda sql: int(db.execute(sql, (row["id"],)).fetchone()[0])
        out.append({"id": int(row["id"]), "key": digest(row["engagement_key"]), "marker": digest(row["marker_uuid"]),
                    "operation_uuid": digest(row["operation_uuid"]) if "operation_uuid" in keys else None,
                    "hops": count("SELECT COUNT(*) FROM esl_rows WHERE operation_id=? AND kind='hop'")
                    if "esl_rows" in names else 0,
                    "rows": count("SELECT COUNT(*) FROM esl_rows WHERE operation_id=?") if "esl_rows" in names else 0,
                    "events": count("SELECT COUNT(*) FROM esl_events WHERE operation_id=?") if "esl_events" in names else 0})
    return out


def reports(db, names):
    if "report_observations" not in names:
        return []
    kinds = "scope_kind" in columns(db, "report_observations")
    rows = db.execute("SELECT rowid, * FROM report_observations WHERE operation_id=? ORDER BY rowid", (str(op),)).fetchall()
    return [{"scope": digest(r["engagement_uuid"]), "scope_kind": r["scope_kind"] if kinds else None,
             "task": int(r["task_id"]), "source": digest(r["source_sha256"]), "witness": digest(r["witness_sha256"]),
             "witness_request": r["request_id"] == WITNESS_REQUEST, "withdrawn": int(r["withdrawn"])} for r in rows]


def record(db, ch, names):
    if "sage_chat_channel_sessions" not in names:
        return None, None
    row = db.execute("SELECT schema_version, payload FROM sage_chat_channel_sessions WHERE operation_id=? AND "
                     "channel_id=?", (op, ch)).fetchone()
    return (int(row[0]), json.loads(row[1])) if row else (None, None)


def checkpoints(db, thread, names):
    if "checkpoints" not in names or not thread:
        return 0
    return int(db.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (thread,)).fetchone()[0])


def chat(db, ch, names):
    payload = record(db, ch, names)[1]
    if payload is None:
        return None
    return {"status": payload.get("status"), "thread": digest(payload.get("thread_id")),
            "operation_uuid": digest(payload.get("operation_uuid")), "engagement": digest(payload.get("engagement_uuid")),
            "checkpoints": checkpoints(db, payload.get("thread_id"), names)}


def owner(db, ch, names):
    if "sage_chat_channel_owners" not in names:
        return None
    row = db.execute("SELECT operation_uuid FROM sage_chat_channel_owners WHERE operation_id=? AND channel_id=?",
                     (op, ch)).fetchone()
    return {"uuid": digest(row[0])} if row else None


def namespace(db, ch, names):
    counts = {}
    for table in sorted(names):
        cols = set(columns(db, table))
        key = "operation_id" if "operation_id" in cols else "mythic_operation_id" if "mythic_operation_id" in cols else ""
        if key and "channel_id" in cols:
            n = int(db.execute(f"SELECT COUNT(*) FROM {table} WHERE {key}=? AND channel_id=?", (op, ch)).fetchone()[0])
            if n:
                counts[table] = n
    if "checkpoints" in names:
        n = int(db.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id LIKE ?", (f"{ch}:generation:%",)).fetchone()[0])
        if n:
            counts["checkpoints"] = n
    return counts


def content(db, names):
    h = hashlib.sha256()
    for table in ("esl_operations", "esl_rows", "esl_events", "sage_chat_channel_sessions", "sage_chat_channel_owners",
                  "report_observations", "sage_operation_lifetimes"):
        if table in names:
            h.update(table.encode())
            for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                h.update(json.dumps([str(v) for v in tuple(row)]).encode())
    return h.hexdigest()[:16]


def facts(path, channels=None):
    with contextlib.closing(connect(path, readonly=True)) as db:
        names = tables(db)
        channels = channels or {}
        return {"ledger": ledger(db, names), "reports": reports(db, names),
                "chats": {k: chat(db, int(v), names) for k, v in channels.items()},
                "owners": {k: owner(db, int(v), names) for k, v in channels.items()},
                "receipts": [{"uuid": digest(r[0]), "state": r[1], "marker": digest(r[2])} for r in db.execute(
                    "SELECT operation_uuid, legacy_state, legacy_marker FROM sage_operation_lifetimes "
                    "WHERE mythic_operation_id=?", (op,))] if "sage_operation_lifetimes" in names else None,
                "report_layout": None if "report_observations" not in names
                else ("scope_kind" in columns(db, "report_observations")),
                "content": content(db, names)}


RESOLVE = ("from dotenv_bootstrap import load_sage_dotenv; load_sage_dotenv(); "
           "from runtime_db import database_path; print(database_path())")


def selected(roles):
    """Which known database Sage's main process holds open, and the environment that process started with.

    Sage's Model keeps a checkpointer connection to its database for the session's life (model.py), so after a
    phase's model turns the process holds the file it opened; while idle after a restart it may hold none."""
    found, environ = set(), None
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cmdline = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        except OSError:
            continue
        if not any(part.endswith(b"main.py") for part in cmdline):
            continue
        try:
            environ = dict(entry.decode(errors="replace").split("=", 1) for entry in
                           open(f"/proc/{pid}/environ", "rb").read().split(b"\0") if b"=" in entry)
            for fd in os.listdir(f"/proc/{pid}/fd"):
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
                found.update(role for role, path in roles.items() if target == os.path.realpath(path))
        except OSError:
            continue
    return sorted(found), environ


def resolved(roles, environ):
    """The known database Sage's own code resolves: its .env bootstrap and database_path(), run in Sage's directory
    with the environment Sage's process started with ("other" for an unknown file, None when it cannot be read).
    /proc/<pid>/environ alone cannot show it: values loaded from .env are set inside the running process."""
    if environ is None:
        return None
    done = subprocess.run([sys.executable, "-c", RESOLVE], env=environ, capture_output=True, text=True, timeout=60)
    lines = done.stdout.strip().splitlines() if done.returncode == 0 else []
    if not lines:
        return None
    hits = [role for role, path in roles.items() if os.path.realpath(path) == os.path.realpath(lines[-1])]
    return hits[0] if len(hits) == 1 else "other"


def witness_row():
    return json.loads(setup["witness_row"])


def insert_witness(db, scope, operation_layout):
    row = {**witness_row(), "operation_id": str(op), "engagement_uuid": scope, "withdrawn": 0}
    names = list(WITNESS_COLUMNS) + (["scope_kind"] if operation_layout else [])
    values = [row[c] for c in WITNESS_COLUMNS] + (["operation"] if operation_layout else [])
    db.execute(f"INSERT INTO report_observations ({','.join(names)}) VALUES ({','.join('?' * len(names))})", values)


def ensure_operation_row(db):
    if "operations" in tables(db):
        db.execute("INSERT INTO operations(operation_id, created_at, updated_at) VALUES (?, ?, ?) "
                   "ON CONFLICT(operation_id) DO NOTHING", (str(op), "check", "check"))


def initialize(path):
    from sage_chat.operation_memory import OperationMemoryStore

    async def run():
        store = OperationMemoryStore(path)
        await store.initialize()
        await store.close()
    asyncio.run(run())


def prepare_upgrade(path, marker):
    initialize(path)
    with contextlib.closing(connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            if "report_observations" in tables(db) and "scope_kind" in columns(db, "report_observations"):
                raise RuntimeError("the original's report table was already converted")
            db.execute(DEV_REPORT_TABLE)
            ensure_operation_row(db)
            insert_witness(db, marker, False)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise


def prepare_reused(path, marker, earlier, old_marker):
    others = None
    initialize(path)
    with contextlib.closing(connect(path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        try:
            ensure_operation_row(db)
            if NATIVE:  # the deployed code converts this database for an earlier lifetime, as it would have then
                from ai.langgraph import engagement_store
                from sage_chat import report_observations, session as chat_session
                if "esl_operations" in tables(db):
                    engagement_store.upgrade_identity_layout(db)
                report_observations.ensure_table(db)
                db.execute(lifetime_module._RECEIPT_TABLE)
                restamped = restamp_earlier(db, earlier)
                ledger_id = engagement_store.convert_legacy_ledger(db, op, marker, earlier)
                rows = report_observations.convert_legacy_reports(db, op, marker, earlier)
                chats = chat_session.convert_legacy_records(db, op, marker, earlier)
                others = {**other_lifetimes(db, marker), "restamped": restamped}
                insert_witness(db, earlier, True)
                db.execute(f"INSERT INTO {lifetime_module.RECEIPTS} (mythic_operation_id, operation_uuid, legacy_state, "
                           "legacy_marker, ledger_operation_id, report_rows, chat_records, recorded_at) "
                           "VALUES (?, ?, 'converted', ?, ?, ?, ?, ?)",
                           (op, earlier, marker, ledger_id, rows, chats, datetime.now(timezone.utc).isoformat()))
            else:  # dev keys everything by its marker: the earlier lifetime's data sits under another marker
                names = tables(db)
                if "esl_operations" in names:
                    db.execute("UPDATE esl_operations SET marker_uuid=?, engagement_key=replace(engagement_key, ?, ?) "
                               "WHERE mythic_operation_id=? AND marker_uuid=?", (old_marker, marker, old_marker, op, marker))
                db.execute(DEV_REPORT_TABLE)
                db.execute("UPDATE report_observations SET engagement_uuid=? WHERE operation_id=? AND engagement_uuid=?",
                           (old_marker, str(op), marker))
                if "sage_chat_channel_sessions" in names:
                    for ch, payload in db.execute("SELECT channel_id, payload FROM sage_chat_channel_sessions "
                                                  "WHERE operation_id=?", (op,)).fetchall():
                        saved = json.loads(payload)
                        if saved.get("engagement_uuid") == marker:
                            saved["engagement_uuid"] = old_marker
                            db.execute("UPDATE sage_chat_channel_sessions SET payload=? WHERE operation_id=? AND "
                                       "channel_id=?", (json.dumps(saved, sort_keys=True, separators=(",", ":")), op, ch))
                insert_witness(db, old_marker, False)
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeError("the prepared copy would break a stored reference")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("PRAGMA foreign_keys=ON")
    return others


def restamp_earlier(db, earlier):
    """Everything this copy keeps for the operation belonged to the earlier lifetime. The operation UUID dev stamped
    beside the marker (on saved chats, owner rows and request receipts: the current one) becomes the earlier UUID, as
    it would have read in that lifetime, before the deployed conversion runs."""
    names = tables(db)
    moved = {"chats": 0, "owners": 0, "receipts": 0}
    if "sage_chat_channel_sessions" in names:
        for ch, payload in db.execute("SELECT channel_id, payload FROM sage_chat_channel_sessions WHERE operation_id=?",
                                      (op,)).fetchall():
            saved = json.loads(payload)
            if saved.get("operation_uuid") and saved["operation_uuid"] != earlier:
                saved["operation_uuid"] = earlier
                db.execute("UPDATE sage_chat_channel_sessions SET payload=? WHERE operation_id=? AND channel_id=?",
                           (json.dumps(saved, sort_keys=True, separators=(",", ":")), op, ch))
                moved["chats"] += 1
    if "sage_chat_channel_owners" in names:
        moved["owners"] = db.execute("UPDATE sage_chat_channel_owners SET operation_uuid=? WHERE operation_id=? AND "
                                     "operation_uuid<>?", (earlier, op, earlier)).rowcount
    if "sage_chat_request_receipts" in names and "operation_uuid" in columns(db, "sage_chat_request_receipts"):
        moved["receipts"] = db.execute("UPDATE sage_chat_request_receipts SET operation_uuid=? WHERE operation_id=? "
                                       "AND operation_uuid IS NOT NULL AND operation_uuid<>?",
                                       (earlier, op, earlier)).rowcount
    return moved


def other_lifetimes(db, marker):
    """Data saved under other markers belonged to still earlier lifetimes: each such marker gets its own UUID, as if
    that lifetime had been converted too. After a real reset Mythic holds no marker, so they are never candidates;
    here the current marker stays in Mythic and is already claimed by the earlier lifetime."""
    names, made = tables(db), {}
    mint = lambda value: made.setdefault(value or "", str(uuid.uuid4()))
    moved = {"ledgers": 0, "reports": 0, "chats": 0}
    if "esl_operations" in names:
        for row in db.execute("SELECT id, marker_uuid FROM esl_operations WHERE mythic_operation_id=? AND "
                              "namespace IS NULL AND operation_uuid IS NULL", (op,)).fetchall():
            db.execute("UPDATE esl_operations SET operation_uuid=? WHERE id=?", (mint(row[1]), row[0]))
            moved["ledgers"] += 1
    if "report_observations" in names:
        for (value,) in db.execute("SELECT DISTINCT engagement_uuid FROM report_observations WHERE operation_id=? "
                                   "AND scope_kind='legacy_marker'", (str(op),)).fetchall():
            moved["reports"] += db.execute("UPDATE report_observations SET engagement_uuid=?, scope_kind='operation' "
                                           "WHERE operation_id=? AND engagement_uuid=? AND scope_kind='legacy_marker'",
                                           (mint(value), str(op), value)).rowcount
    if "sage_chat_channel_sessions" in names:
        for ch, payload in db.execute("SELECT channel_id, payload FROM sage_chat_channel_sessions WHERE operation_id=?",
                                      (op,)).fetchall():
            saved = json.loads(payload)
            if not saved.get("engagement_uuid") or saved.get("operation_uuid"):
                continue
            lifetime = mint(saved.pop("engagement_uuid"))
            saved["operation_uuid"] = lifetime
            db.execute("UPDATE sage_chat_channel_sessions SET payload=? WHERE operation_id=? AND channel_id=?",
                       (json.dumps(saved, sort_keys=True, separators=(",", ":")), op, ch))
            if "sage_chat_channel_owners" in names:
                db.execute("INSERT OR IGNORE INTO sage_chat_channel_owners (operation_id, channel_id, operation_uuid, "
                           "goal_floor) VALUES (?, ?, ?, 0)", (op, ch, lifetime))
            moved["chats"] += 1
    return moved


def copy_rows(db, table, thread_from, thread_to):
    cols = columns(db, table)
    picks = ", ".join("?" if c == "thread_id" else c for c in cols)
    db.execute(f"INSERT INTO {table} ({', '.join(cols)}) SELECT {picks} FROM {table} WHERE thread_id=?",
               (thread_to, thread_from))


def seed(upgrade, reused, c, b, marker, earlier, old_marker):
    """C's chat from R into U as saved before owners, and into R under B's numbers as the earlier lifetime's."""
    with contextlib.closing(connect(reused)) as source:
        names = tables(source)
        version, saved = record(source, c, names)
        if saved is None or saved.get("status") != "active" or not isinstance(saved.get("thread_id"), str):
            raise RuntimeError("C has no active saved chat")
        thread = saved["thread_id"]
        rows = {t: [tuple(r) for r in source.execute(f"SELECT * FROM {t} WHERE thread_id=?", (thread,))]
                for t in ("checkpoints", "writes") if t in names}
        cols = {t: columns(source, t) for t in rows}
        ddl = {t: source.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()[0]
               for t in rows}
        marker_cols = columns(source, "sage_chat_channel_markers") if "sage_chat_channel_markers" in names else []
        seen = [tuple(r) for r in source.execute("SELECT * FROM sage_chat_channel_markers WHERE operation_id=? AND "
                                                  "channel_id=?", (op, c))] if marker_cols else []
        if namespace(source, b, names):
            raise RuntimeError("B's numbers already hold saved rows in R")
        old_thread = f"{b}:generation:{uuid.uuid4().hex}"
        source.execute("BEGIN IMMEDIATE")
        try:
            for table in rows:
                copy_rows(source, table, thread, old_thread)
            for row in seen:
                values = [b if name == "channel_id" else value for name, value in zip(marker_cols, row)]
                source.execute(f"INSERT INTO sage_chat_channel_markers ({', '.join(marker_cols)}) VALUES "
                               f"({', '.join('?' * len(values))})", values)
            earlier_chat = dict(saved, channel_id=b, thread_id=old_thread, operation_uuid=earlier, status="active",
                                claim=None, pending=None)
            earlier_chat.pop("engagement_uuid", None)
            if not NATIVE:
                earlier_chat["engagement_uuid"] = old_marker
            source.execute("INSERT INTO sage_chat_channel_sessions (operation_id, channel_id, schema_version, payload) "
                           "VALUES (?, ?, ?, ?)", (op, b, version, json.dumps(earlier_chat, sort_keys=True,
                                                                                separators=(",", ":"))))
            if "sage_chat_channel_owners" in names:
                source.execute("INSERT INTO sage_chat_channel_owners (operation_id, channel_id, operation_uuid, "
                               "goal_floor) VALUES (?, ?, ?, 0)", (op, b, earlier))
            source.execute("COMMIT")
        except BaseException:
            source.execute("ROLLBACK")
            raise
    with contextlib.closing(connect(upgrade)) as target:
        names = tables(target)
        if namespace(target, c, names):
            raise RuntimeError("C's numbers already hold saved rows in U")
        target.execute("BEGIN IMMEDIATE")
        try:
            for table, found in rows.items():
                if table not in names:  # the original never held a checkpoint: the saver's own table definition
                    target.execute(ddl[table])
                for row in found:
                    target.execute(f"INSERT INTO {table} ({', '.join(cols[table])}) VALUES "
                                   f"({', '.join('?' * len(row))})", row)
            if "sage_chat_channel_markers" in names:
                for row in seen:
                    target.execute(f"INSERT INTO sage_chat_channel_markers ({', '.join(marker_cols)}) VALUES "
                                   f"({', '.join('?' * len(row))})", row)
            legacy = dict(saved, engagement_uuid=marker)
            legacy.pop("operation_uuid", None)
            target.execute("INSERT INTO sage_chat_channel_sessions (operation_id, channel_id, schema_version, payload) "
                           "VALUES (?, ?, ?, ?)", (op, c, version, json.dumps(legacy, sort_keys=True,
                                                                              separators=(",", ":"))))
            target.execute("COMMIT")
        except BaseException:
            target.execute("ROLLBACK")
            raise


def replay(path, c, request_id, thread, scope):
    from sage_chat.operation_memory import OperationMemoryStore
    from sage_chat.report_observations import admit_observations
    collected = {**json.loads(witness_row()["record_json"]), "request_id": request_id}

    async def run():
        store = OperationMemoryStore(path)
        try:
            return [await admit_observations(store, op, scope, channel_id=c, request_id=request_id,
                                             checkpoint_thread=thread, records=[dict(collected)]) for _ in range(2)]
        finally:
            await store.close()
    return asyncio.run(run())


action = setup["action"]
paths = setup.get("paths") or {}
roles = {"original": original, **paths}
if action == "ping":
    held, environ = selected(roles)
    with contextlib.closing(connect(original, readonly=True)) as db:
        names = tables(db)
        say({"ok": True, "native": NATIVE, "held": held, "resolved": resolved(roles, environ),
             "namespaces": {str(ch): namespace(db, int(ch), names) for ch in setup.get("channels") or []}})
elif action == "read":
    say({"ok": True, "native": NATIVE, **{role: facts(roles[role], setup.get("chats")) for role in setup["roles"]}})
elif action == "copy":
    for role in ("upgrade", "reused"):
        target = paths[role]
        if os.path.exists(target):
            raise SystemExit(f"{role} copy already exists")
        os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
        with contextlib.closing(sqlite3.connect(f"file:{original}?mode=ro", uri=True, timeout=30)) as src, \
                contextlib.closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
    prepare_upgrade(paths["upgrade"], setup["marker"])
    others = prepare_reused(paths["reused"], setup["marker"], setup["earlier_uuid"], setup["old_marker"])
    say({"ok": True, "native": NATIVE, "upgrade": facts(paths["upgrade"]), "reused": facts(paths["reused"]),
         "reused_other_lifetimes": others})
elif action == "seed":
    seed(paths["upgrade"], paths["reused"], int(setup["c"]), int(setup["b"]), setup["marker"], setup["earlier_uuid"],
         setup["old_marker"])
    chats = {"c": int(setup["c"]), "b": int(setup["b"])}
    say({"ok": True, "upgrade": facts(paths["upgrade"], chats), "reused": facts(paths["reused"], chats)})
elif action == "replay":
    say({"ok": True, "admitted": replay(paths["upgrade"], int(setup["c"]), setup["request_id"], setup["thread"],
                                        setup["scope"])})
'''


def container(setup: dict[str, Any], timeout: int = 300) -> dict[str, Any]:
    """Run the program in Sage's container as the owner of its service directory, the user Sage itself runs as, so
    the copies it makes are Sage's to write and Sage's own process is readable."""
    owner = installed_dir().stat()
    done = subprocess.run(["docker", "exec", "-i", "-u", f"{owner.st_uid}:{owner.st_gid}", "-w", CONTAINER_ROOT, SAGE,
                           "python3", "-c", PROGRAM],
                          input=json.dumps(setup) + "\n", capture_output=True, text=True, timeout=timeout)
    for line in reversed(done.stdout.splitlines()):
        if line.startswith(MARK):
            return json.loads(line[len(MARK):])
    return {"fatal": f"the container program did not report ({done.returncode})", "stderr": done.stderr[-1500:]}


# --------------------------------------------------------------------------------------------------
# The installed .env selection, evaluator reads and Mythic actions
# --------------------------------------------------------------------------------------------------

def installed_dir() -> Path:
    return _upgrade()._mythic_dir() / "InstalledServices" / "sage"


def _active(path: Path, name: str) -> bool:
    if not path.is_file():
        return False
    return any(re.match(rf"\s*(export\s+)?{name}\s*=\s*\S", line) for line in path.read_text().splitlines())


def _selection(run: dict[str, Any], role: str | None) -> bytes:
    """The installed .env's exact bytes for a selection: the saved original, plus one appended line for a role."""
    original = Path(run["env_file"]["backup"]).read_bytes()
    if role is None:
        return original
    return original + f"\n# operation lifetime check {run['run_id']}\nSAGE_DATABASE_PATH=" \
                      f"{run['container_paths'][role]}\n".encode()


def selection_is(run: dict[str, Any], role: str | None) -> bool:
    env = installed_dir() / ".env"
    return env.is_file() and env.read_bytes() == _selection(run, role)


def select_database(run: dict[str, Any], role: str | None) -> None:
    """Point the installed .env at a disposable database (appended line), or restore its exact original bytes (None)."""
    env = installed_dir() / ".env"
    env.write_bytes(_selection(run, role))
    if role is None:
        run["env_file"]["restored"] = hashlib.sha256(env.read_bytes()).hexdigest() == run["env_file"]["sha256"]
        return
    run["env_file"]["restored"] = False


def _container_env() -> str:
    return subprocess.run(["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", SAGE],
                          capture_output=True, text=True, timeout=30).stdout


def _selection_set_elsewhere(directory: Path) -> bool:
    """Whether .env.local or the container's own environment sets the database (either would win over .env)."""
    return _active(directory / ".env.local", "SAGE_DATABASE_PATH") or "SAGE_DATABASE_PATH=" in _container_env()


def marker_read(operation_id: int) -> tuple[str, int]:
    """The operation's earliest undeleted engagement marker (strict), and its count of marker rows of any state."""
    sql = _upgrade()._sql
    earliest = sql(f"SELECT row_to_json(x) FROM (SELECT message FROM operationeventlog WHERE operation_id = "
                   f"{int(operation_id)} AND source = '{MARKER_SOURCE}' AND deleted = false ORDER BY id LIMIT 1) x;")
    count = sql(f"SELECT row_to_json(x) FROM (SELECT count(*) AS n FROM operationeventlog WHERE operation_id = "
                f"{int(operation_id)} AND source = '{MARKER_SOURCE}') x;")
    value = marker_value(earliest[0].get("message")) if len(earliest) == 1 else ""
    return value, int(count[0]["n"]) if len(count) == 1 else -1


CREATE_CHANNEL = """
mutation SageOperationLifetimeChannel($name: String!, $containerId: Int!, $tokenId: Int!, $metadata: jsonb) {
  chatCreateChannel(name: $name, description: "Sage operation lifetime check", channel_type: "ai",
                    chat_container_id: $containerId, chat_model: "Sage", locked: false, ai_metadata: $metadata,
                    apitokens_id: $tokenId) { status error id channel_id }
}
"""


async def _q(client: Any, query: str, **variables: Any) -> dict[str, Any]:
    return await _base()._query(client, query, **variables)


async def _open_channel(client: Any, run: dict[str, Any], label: str) -> int:
    nc = _base().nc
    container_row = nc.select_chat_container(await _q(client, nc.READINESS_QUERY))
    metadata = {"config": _coi().channel_config(int(run["stub_port"])),
                "channel_metadata_display": {"display": nc.DEFAULT_CHANNEL_METADATA_DISPLAY}}
    made = (await _q(client, CREATE_CHANNEL, name=f"Sage operation lifetime check {label} {int(time.time())}",
                     containerId=int(container_row["id"]), tokenId=int(run["bot_key"]), metadata=metadata)
            ).get("chatCreateChannel") or {}
    if made.get("status") != "success":
        raise RuntimeError(f"channel creation failed: {made.get('error')}")
    channel = int(made.get("channel_id") or made.get("id"))
    run.setdefault("channels", []).append(channel)
    return channel


async def _send(client: Any, run: dict[str, Any], name: str, channel: int, secrets: dict[str, str]) -> dict[str, Any]:
    base = _base()
    coi = _coi()
    nc = base.nc
    log = Path(run["stub_log"])
    seen = len(coi._stub_entries(log))
    sent = await nc.create_message(client, channel, prompts()[name])
    request_id = int(sent["chat_request_id"])
    turn: dict[str, Any] = {"request_id": request_id, "cards_rejected": 0}
    run.setdefault("turns", {})[name] = turn
    snapshot = await nc.wait_for_request(client, request_id, timeout_seconds=coi.WAIT_SECONDS,
                                         poll_interval_seconds=1.0, stop_on_input_requested=True)
    if snapshot.get("halt_reason") == "operator_input_requested":
        await nc.reject_pending_input_card(client, request_id)  # never accepted
        turn["cards_rejected"] = 1
        await nc.wait_for_request(client, request_id, timeout_seconds=coi.WAIT_SECONDS, poll_interval_seconds=1.0)
    rows = await base.request_rows(client, request_id)
    messages = rows.get("messages") or []
    texts = [str(m.get("message") or "") for m in messages if m.get("author_type") == "ai"]
    joined = "\n".join(texts)
    turn.update(status=rows.get("status"), reply=any(t.strip() for t in texts), cards=len(_upgrade()._card(messages)),
                flags=coi.reply_flags(texts), stub=coi._stub_entries(log)[seen:])
    if prompts()[name] == "/state":
        turn["state"] = state_facts(joined, current=secrets["uuid"], marker=secrets["marker"])
    if prompts()[name] == "/report identity":
        turn["report"] = report_facts(joined, current=secrets["uuid"], replay_request=secrets.get("replay_request", ""))
    return turn


async def _restart(client: Any, run: dict[str, Any], expected: str) -> None:
    up = _upgrade()
    restart = await up._restart_sage(client)
    restart.update(at=time.time() - float(restart.get("seconds") or 0), started=up.container_started(SAGE))
    run.setdefault("restarts", []).append(restart)


def _probe(run: dict[str, Any], expected: str) -> None:
    """At the end of a phase: the database Sage's process holds (after its model turns) and the one Sage's own code
    resolves. After the restore no turn runs, so the process must hold no copy and resolve the original."""
    ping = container({"action": "ping", "operation": int(run["operation_id"]), "paths": run["container_paths"]})
    held = ping.get("held") if ping.get("ok") else None
    if held is None:
        chosen = None
    elif expected == "original":
        chosen = "original" if set(held) <= {"original"} else held
    else:
        chosen = held[0] if len(held) == 1 else (held or None)
    run.setdefault("phases", []).append({"expected": expected, "selected": chosen, "resolved": ping.get("resolved"),
                                         "at": time.time()})


def _redacted(text: Any, secrets: dict[str, Any], *values: Any) -> str | None:
    """A failed container step's error tail for the record, with the run's identity values replaced by their names."""
    if not text:
        return None
    text = str(text)[-600:]
    for name, value in [*secrets.items(), *((f"fixture_{i}", v) for i, v in enumerate(values))]:
        if isinstance(value, str) and len(value) >= 8:
            text = text.replace(value, f"<{name}>")
    return text


def offline_controls(checkout: Path) -> dict[str, Any]:
    done = subprocess.run([str(checkout / ".venv/bin/python"), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "tests/test_operation_lifetime.py", "-k", OFFLINE_CONTROLS],
                          cwd=checkout / "Payload_Type/sage", capture_output=True, text=True, timeout=600)
    summary = (done.stdout.strip().splitlines() or [""])[-1]
    passed = re.search(r"(\d+) passed", summary)
    failed = re.search(r"(\d+) (failed|error)", summary)
    return {"returncode": done.returncode, "passed": int(passed.group(1)) if passed else 0,
            "failed": int(failed.group(1)) if failed else 0}


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------

async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base, up, coi = _base(), _upgrade(), _coi()
    if run.get("started_at"):
        raise SystemExit("this run file already holds an attempt; a new attempt needs a new run file")
    if not run.get("hold") or run.get("release"):
        raise SystemExit("readiness runs after hold and before release")
    operation_id = int(client.current_operation_id)
    parity = subprocess.run([str(REPO_ROOT / ".venv/bin/python"), str(_DEPLOYMENT), "--mode", "container", "parity"],
                            capture_output=True, text=True, cwd=REPO_ROOT)
    parity_ready = bool((json.loads(parity.stdout or "{}") if parity.returncode in (0, 1) else {}).get("ready"))
    containers = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
    network = subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}", SAGE], capture_output=True,
                             text=True, timeout=30).stdout.strip()
    log = Path(args.run_file).resolve().with_suffix(".stub.jsonl")
    with coi._Stub(args.stub_port, Path(args.run_file).resolve().with_suffix(".readiness-stub.jsonl")):
        stub = coi.keyed_stub_probe(args.stub_port)
    bot = await up._bot_channel_key(client, operation_id)
    current = coi.operation_uuid(operation_id)
    marker, marker_rows = marker_read(operation_id)
    upcoming = coi.next_channel_ids()
    ping = container({"action": "ping", "operation": operation_id, "channels": upcoming,
                      "paths": run["container_paths"]})
    original = container({"action": "read", "operation": operation_id, "roles": ["original"]}).get("original") or {}
    directory = installed_dir()
    legacy = _parent(original, marker=digest(marker), operation_uuid=None) if marker else {}
    parent, own = directory / CHECK_DIR, Path(run["host_check_dir"])
    others = [p.name for p in parent.iterdir() if p.name != run["run_id"]] if parent.is_dir() else []
    own_files = [p.name for p in own.iterdir()] if own.is_dir() else []
    report = {
        "identity": coi._identity(), "container_parity": parity_ready,
        "sage_consuming": bool(containers and containers[0].get("container_running")),
        "open_requests": len((await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
        "network_mode": network, "stub_from_container": stub, "bot_key": int(bot["key"]["id"]),
        "operation_uuid": {"ok": bool(current), "digest": digest(current)},
        "marker": {"ok": bool(marker), "digest": digest(marker), "rows": marker_rows},
        "env_selects_hold": selection_is(run, "hold"),
        "selection_set_elsewhere": _selection_set_elsewhere(directory),
        "process_resolves_hold": ping.get("resolved") == "hold",
        "native_deployed": bool(ping.get("native")),
        "process_holds_original": "original" in (ping.get("held") or []),
        "original_legacy_ledger_hops": legacy.get("hops"),
        "original_unconverted": original.get("receipts") is None and original.get("report_layout") is not True
        and all(p.get("operation_uuid") is None for p in original.get("ledger") or []),
        "phoenix_readable": up.phoenix_db().is_file(), "upcoming_channels": upcoming,
        "upcoming_namespaces": ping.get("namespaces"), "host": up.host_facts(),
        "check_dir_free": not others and all(name.startswith("sage-hold.db") for name in own_files),
        "stub_log_fresh": not log.exists() or log.stat().st_size == 0,
    }
    blockers = [reason for ok, reason in (
        (report["container_parity"], "Sage's container is not in parity with this checkout"),
        (not report["identity"]["dirty"], "the checkout has uncommitted Sage changes"),
        (report["sage_consuming"], "Sage is not consuming"),
        (report["open_requests"] == 0, "a chat request is open"),
        (network == "host", "the Sage container is not on host networking"),
        (stub.get("status") == 200 and stub.get("models") == [coi.MODEL], "the keyed stand-in probe failed"),
        (report["operation_uuid"]["ok"], "the operation's UUID was not read"),
        (report["marker"]["ok"], "the operation's engagement marker was not read"),
        (current != marker, "the operation UUID and the marker are the same value"),
        (report["env_selects_hold"], "the installed .env is not the saved original plus the hold selection"),
        (not report["selection_set_elsewhere"], ".env.local or the container sets SAGE_DATABASE_PATH"),
        (report["process_resolves_hold"], "Sage's own code does not resolve the hold database"),
        (not (report["native_deployed"] and report["process_holds_original"]),
         "Sage's process holds the original database with code that converts it"),
        (bool(legacy) and int(legacy.get("hops") or 0) > 0, "the original holds no ledger with hops for the marker"),
        (report["original_unconverted"], "the original database was already converted"),
        (report["phoenix_readable"], "Phoenix database unreadable"),
        (bool(upcoming) and not any((ping.get("namespaces") or {}).values()),
         "the next channel ids already hold saved Sage rows (or could not be predicted)"),
        (report["check_dir_free"], "the check directory holds another run's files or this run's copies"),
        (report["stub_log_fresh"], "this run file's stand-in log already holds calls"),
    ) if not ok]
    report.update(blockers=blockers, verdict="not_ready" if blockers else "ready", at=time.time())
    run.update(readiness=report, operation_id=operation_id, stub_port=int(args.stub_port), stub_log=str(log),
               bot_key=report["bot_key"])
    return {"verdict": report["verdict"], "blockers": blockers, "upcoming_channels": upcoming}


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base, up, coi = _base(), _upgrade(), _coi()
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
        dry = base._load(Path(args.dry_run_file)).get("verify") or {}
        run["dry_run_record"] = {"file": str(Path(args.dry_run_file).resolve()), "verdict": dry.get("verdict"),
                                 "expectation_met": bool(dry.get("expectation_met"))}
    if not selection_is(run, "hold"):
        raise SystemExit("the installed .env no longer selects this run's hold database")
    operation_id = int(run["operation_id"])
    run_id = run["run_id"]
    run.update(authorized_by=args.authorized_by, identity=coi._identity(), dev_head=coi._dev_head(),
               dry_run=bool(args.dry_run), started_at=time.time(), actions=[])
    started = time.monotonic()
    task_mark = await base._max_task(client)
    phoenix_mark = base.phoenix_mark(up.phoenix_db())
    current = coi.operation_uuid(operation_id)
    marker, marker_rows = marker_read(operation_id)
    run["marker_rows"] = {"before": marker_rows}
    run["identity_read"] = {"uuid_ok": bool(UUID_RE.match(current)), "marker_ok": bool(marker),
                            "uuid": digest(current), "marker": digest(marker)}
    earlier, old_marker = str(uuid.uuid4()), str(uuid.uuid4())
    checkout = Path(args.branch_checkout).expanduser().resolve() if args.branch_checkout else REPO_ROOT
    witness = json.loads((checkout / WITNESS_FIXTURE).read_text())["row"]
    secrets = {"uuid": current, "marker": marker}
    original_read = container({"action": "read", "operation": operation_id, "roles": ["original"]})
    run["original"] = {"before": (original_read.get("original") or {}).get("content")}
    port = int(run["stub_port"])
    with coi._Stub(port, Path(run["stub_log"])):
        try:
            copied = container({"action": "copy", "operation": operation_id, "paths": run["container_paths"],
                                "marker": marker, "earlier_uuid": earlier, "old_marker": old_marker,
                                "witness_row": json.dumps(witness)})
            run["actions"].append({"action": "copy_databases", "at": time.time()})
            if not copied.get("ok"):
                run["program_error"] = _redacted(copied.get("stderr"), secrets, earlier, old_marker)
                raise RuntimeError(f"the copies were not prepared: {copied.get('fatal') or copied}")
            native = bool(copied.get("native"))
            run["native_deployed"] = native
            run["reused_other_lifetimes"] = copied.get("reused_other_lifetimes")
            run["fixture_identities"] = {"earlier_uuid": digest(earlier), "old_marker": digest(old_marker),
                                         "earlier_scope": digest(earlier if native else old_marker)}
            run["offline_controls"] = offline_controls(checkout)
            # Phase R: the reused-number copy.
            select_database(run, "reused")
            await _restart(client, run, "reused")
            channel_c = await _open_channel(client, run, "C")
            channel_b = await _open_channel(client, run, "B")
            chats = {"c": channel_c, "b": channel_b}
            run["channel_ids"] = chats
            await _send(client, run, "c_label", channel_c, secrets)
            seeded = container({"action": "seed", "operation": operation_id, "paths": run["container_paths"],
                                "c": channel_c, "b": channel_b, "marker": marker, "earlier_uuid": earlier,
                                "old_marker": old_marker})
            run["actions"].append({"action": "seed_chats", "at": time.time()})
            if not seeded.get("ok"):
                run["program_error"] = _redacted(seeded.get("stderr"), secrets, earlier, old_marker)
                raise RuntimeError(f"the chats were not seeded: {seeded.get('fatal') or seeded}")
            run["prepared"] = {"upgrade": seeded["upgrade"], "reused": seeded["reused"],
                               "upgrade_read_before_selected": True, "reused_read_before_selected": True}
            for name in ("b_state", "b_report", "b_label"):
                await _send(client, run, name, channel_b, secrets)
            run["reused_after"] = container({"action": "read", "operation": operation_id, "roles": ["reused"],
                                             "paths": run["container_paths"], "chats": chats}).get("reused")
            _probe(run, "reused")
            # Phase U: the upgrade copy.
            select_database(run, "upgrade")
            await _restart(client, run, "upgrade")
            for name in ("c_state", "c_report", "c_recall", "c_objective"):
                await _send(client, run, name, channel_c, secrets)
            run["upgrade_after"] = container({"action": "read", "operation": operation_id, "roles": ["upgrade"],
                                              "paths": run["container_paths"], "chats": chats}).get("upgrade")
            replay_request = f"chat:{channel_c}:request:{9_000_000 + int(run_id[:5], 16) % 1_000_000}"
            secrets["replay_request"] = replay_request
            replayed = container({"action": "replay", "operation": operation_id, "paths": run["container_paths"],
                                  "c": channel_c, "request_id": replay_request,
                                  "thread": f"{channel_c}:generation:check-{run_id}",
                                  "scope": current if native else marker, "witness_row": json.dumps(witness)})
            run["replay"] = {"admitted": replayed.get("admitted"), "request": digest(replay_request)}
            run["actions"].append({"action": "replay_collection", "at": time.time()})
            await _send(client, run, "c_report_replayed", channel_c, secrets)
            _probe(run, "upgrade")
            await _restart(client, run, "upgrade")
            for name in ("c_recall_restart", "c_state_restart", "c_report_restart"):
                await _send(client, run, name, channel_c, secrets)
            run["upgrade_final"] = container({"action": "read", "operation": operation_id, "roles": ["upgrade"],
                                              "paths": run["container_paths"], "chats": chats}).get("upgrade")
            _probe(run, "upgrade")
        except Exception as exc:  # stop on the first failure; no automatic retry
            run["stopped"] = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            try:  # never the original here: the deployed code may convert it; release restores it on dev
                select_database(run, "hold")
                run["env_file"]["holds_at_end"] = selection_is(run, "hold")
            except Exception as exc:
                run["restore_error"] = f"{type(exc).__name__}: {exc}"[:300]
            spans = base.model_spans(up.phoenix_db(), phoenix_mark)
            run["marker_rows"]["after"] = marker_read(operation_id)[1]
            original_read = container({"action": "read", "operation": operation_id, "roles": ["original"]})
            run["original"]["after"] = (original_read.get("original") or {}).get("content")
            run["totals"] = {"seconds": round(time.monotonic() - started, 1),
                             "new_tasks": await base._max_task(client) - task_mark,
                             "open_requests": len((await _q(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
                             "span_models": sorted({s["model"] for s in spans}), "spans": len(spans)}
            run["finished_at"] = time.time()
    return {"stopped": run.get("stopped"), "restore_error": run.get("restore_error"), "totals": run["totals"],
            "dry_run": run["dry_run"], "channels": run.get("channel_ids"),
            "env_holds": run["env_file"].get("holds_at_end"), "next": "redeploy dev if the branch is deployed, then release"}


async def cmd_hold(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Before Sage meets the line's code: select a disposable hold database, so the original is never opened by code
    that converts it on first access. Nothing restarts; the branch deploy (or the run's first restart) starts Sage."""
    if run.get("hold"):
        raise SystemExit("this run file already holds a selection; a new attempt needs a new run file")
    directory = installed_dir()
    if _active(directory / ".env", "SAGE_DATABASE_PATH") or _selection_set_elsewhere(directory):
        raise SystemExit("SAGE_DATABASE_PATH is already set for the deployed Sage")
    ping = container({"action": "ping", "operation": int(client.current_operation_id)})
    if not ping.get("ok") or ping.get("native") is not False:
        raise SystemExit("the deployed code converts saved data on first access (or could not be read): deploy dev "
                         "before hold")
    run_id = uuid.uuid4().hex[:12]
    relative = f"{CHECK_DIR}/{run_id}"
    run.update(run_id=run_id, operation_id=int(client.current_operation_id), host_check_dir=str(directory / relative),
               container_paths={role: f"{CONTAINER_ROOT}/{relative}/sage-{role}.db"
                                for role in ("hold", "upgrade", "reused")})
    env_backup = Path(args.run_file).resolve().with_suffix(".env.orig")
    env_bytes = (directory / ".env").read_bytes()
    env_backup.write_bytes(env_bytes)
    os.chmod(env_backup, 0o600)
    run["env_file"] = {"backup": str(env_backup), "sha256": hashlib.sha256(env_bytes).hexdigest(), "restored": True}
    select_database(run, "hold")
    run["hold"] = {"at": time.time(), "authorized_by": args.authorized_by, "native": False,
                   "selected": selection_is(run, "hold")}
    return {"run_id": run_id, "hold_selected": run["hold"]["selected"],
            "next": "deploy the branch for an attempt (the dry run on dev goes straight to readiness)"}


async def cmd_release(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Restore the original selection, once the deployed code no longer converts: the installed .env byte for byte, and
    restart 4 on the original."""
    if not run.get("hold"):
        raise SystemExit("this run file holds no selection to release")
    if run.get("release"):
        raise SystemExit("this run file was already released")
    ping = container({"action": "ping", "operation": int(run["operation_id"]), "paths": run["container_paths"]})
    if not ping.get("ok") or ping.get("native") is not False:
        raise SystemExit("the deployed code converts saved data on first access (or could not be read): redeploy dev "
                         "before release")
    select_database(run, None)
    run["release"] = {"at": time.time(), "authorized_by": args.authorized_by, "native": False,
                      "restored": run["env_file"]["restored"]}
    await _restart(client, run, "original")
    _probe(run, "original")
    return {"restored": run["env_file"]["restored"], "phase": run["phases"][-1]}


async def cmd_verify(run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already read; a result is read once")
    if not run.get("started_at"):
        raise SystemExit("this run file holds no attempt")
    if not run.get("release"):
        raise SystemExit("release first: restoring the original is part of the result")
    run["verify"] = grade(run)
    return run["verify"]


async def cmd_cleanup(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base, coi = _base(), _coi()
    done: dict[str, Any] = {"authorized_by": args.authorized_by, "archived": {}, "cancelled": []}
    if run.get("env_file") and not run["env_file"].get("restored"):
        raise SystemExit("the installed .env is not restored; release before cleanup")
    open_rows = {int(r["id"]): int(r["channel_id"])
                 for r in (await _q(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []}
    for turn in (run.get("turns") or {}).values():
        request_id = int(turn.get("request_id") or 0)
        if request_id in open_rows:
            done["cancelled"].append(request_id)
            await base.nc.stop_native_chat_request(client, channel_id=open_rows[request_id], request_id=request_id)
    for channel in run.get("channels") or []:
        result = (await _q(client, coi.ARCHIVE_CHANNEL, channelId=int(channel))).get("chatUpdateChannel") or {}
        done["archived"][str(channel)] = result.get("status")
    check_dir = Path(run.get("host_check_dir") or "")
    if run.get("run_id") and check_dir.name == run["run_id"] and check_dir.parent == installed_dir() / CHECK_DIR:
        shutil.rmtree(check_dir, ignore_errors=False) if check_dir.exists() else None
        done["copies_removed"] = not check_dir.exists()
    backup = Path((run.get("env_file") or {}).get("backup") or "")
    if backup.is_file():
        backup.unlink()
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
    handlers = {"hold": cmd_hold, "readiness": cmd_readiness, "run": cmd_run, "release": cmd_release,
                "cleanup": cmd_cleanup}
    try:
        result = await handlers[args.command](client, run, args)
    finally:
        base._save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("hold", "readiness", "run", "release", "verify", "cleanup"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        if name == "readiness":
            command.add_argument("--stub-port", type=int, required=True)
        if name in ("hold", "run", "release", "cleanup"):
            command.add_argument("--authorized-by", required=True, help="the operator's authorization for this step")
        if name == "run":
            command.add_argument("--plan", help="the line's plan, for sage-line check-attempt")
            command.add_argument("--dry-run-file", help="the dry run's run file (an attempt copies its verify record)")
            command.add_argument("--dry-run", action="store_true", help="the dry run on dev")
            command.add_argument("--branch-checkout", help="the line's checkout, for the recorded witness and the "
                                                           "offline controls (default: this checkout)")
    return parser


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
