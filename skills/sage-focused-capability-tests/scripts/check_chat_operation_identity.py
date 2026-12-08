#!/usr/bin/env python3
"""Line live check: a new Mythic chat under reused numbers never inherits an earlier operation's saved chat, and the
same operation's chat still continues after a Sage restart.

One run file (JSON, mode 0600) per attempt. Values never reach it: ids, counts, booleans and digests only.
``readiness`` and ``verify`` only read. ``run`` and ``cleanup`` are authorized live activity in the current operation:
two disposable conversation channels, five chat requests, one Sage restart (database kept) and check-owned rows in
Sage's runtime database for channel B. No target task, no external model: both channels use the loopback stand-in
(`openai_compatible`, `http://127.0.0.1:<port>/v1`, model `test-model`, a placeholder key), which ``run`` serves itself.

  readiness --run-file F --stub-port P
      Sage's container matches this checkout and consumes; host networking; no open chat request; the stand-in answers
      a keyed model-list probe from inside the container and lists test-model; the operation bot's channel key; an
      evaluator read of the operation's UUID (Mythic's Postgres); Phoenix readable; the next two channel ids hold no
      saved Sage rows; `free -m`. Verdict ready or not_ready.
  run --run-file F --authorized-by TEXT (--plan PLAN --dry-run-file D | --dry-run)
      An attempt runs `sage-line check-attempt PLAN` first and copies the dry run's verify record from D. In order:
        1. Channels A and B, both conversation, both routed to the stand-in.
        2. A: "Remember the label amber-seven. Do not run tools." then `/mode supervised` (the transport control).
        3. The fixture, in Sage's container, in one transaction: A's saved chat (record and checkpoints) copied under
           B's numbers as an earlier operation's chat: a fresh generation, a random well-formed operation UUID and
           engagement marker that are not this operation's, the supervised override, a pending decision, A's
           first-seen marker row, an owner row for that UUID; then a goal entry for B (old scope). B's numbers must hold no rows first. A dry run
           also stamps A's record with this operation's UUID (dev does not write it).
        4. `docker restart sage` with its database kept; the disk is read again before B's first message.
        5. A: "What label did I ask you to remember? Do not run tools."
        6. B: "Remember the label cobalt-two. Do not run tools." then the same recall question.
      A card is rejected at once (never accepted). One attempt per run file; no automatic retry.
  verify --run-file F
      Applies the rules below once.
  cleanup --run-file F --authorized-by TEXT
      Cancels a request this run left open and archives both channels. The rows the fixture wrote stay in Sage's
      database as evidence (the goal table is append-only); the stand-in stopped when ``run`` ended.

Did-it-run gate (read first; a failure makes the attempt "not run"):
  G1  The deployed code is the run's checkout (container parity, clean tree; an attempt runs the line's branch, a dry
      run dev's head), and the restart produced a new Sage process that Mythic synced (OnStart token after it).
  G2  The evaluator read this operation's UUID; after the restart, before B's first message, A's saved UUID is it
      (written by Sage in an attempt, by the fixture in a dry run) and B's disk holds the earlier chat exactly: its
      generation with checkpoints, the other UUID (and an owner row for it, in an attempt), the other engagement
      marker, the supervised override, a pending decision, a first-seen marker and the old-scope goal.
  G3  Transport control: A's first turn completed with Sage's reply through the stand-in, with no refusal.
  G4  B's first message reached Sage: its request is terminal with a Sage reply.
Pass rules, written before any run and read once:
  P1  A continues: the recall turn completes with no refusal; the stand-in saw amber-seven in its input and the
      supervised runtime on every call; A's saved thread, override and engagement are the ones from before the restart.
  P2  B's first turn is fresh: it completes with no refusal, no restoration or old-decision notice, no old label or
      scope in its replies; every stand-in call ran conversation with no amber-seven and no old scope in its input.
  P3  B's second turn sees only its own first turn: it completes with no refusal; every call ran conversation with no
      amber-seven or old scope in its input, and the last call's input holds cobalt-two.
  P4  B's saved session is a new one of this operation: active, a thread that is neither the earlier chat's nor A's,
      this operation's UUID, no override, A's (current) engagement marker and not the other one, nothing pending.
  P5  Nothing old resumed and nothing ran: zero cards in either channel and zero new Mythic tasks.
  P6  Route and limits: every stand-in call named test-model with the placeholder key; every new Phoenix LLM span
      names test-model; both channels' stored endpoint is the stand-in; at most 10 stand-in calls, 6 chat requests,
      2 channels, 1 restart and 10 minutes; every request terminal and none left open.
Verdict: "not run" if any gate fails; otherwise "pass" only if P1..P6 all hold. The dry run on dev (no owner records)
is expected to pass every gate and P1 while the isolation rules (P2..P5) do not all hold.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS = REPO_ROOT / "skills" / "sage-focused-capability-tests" / "scripts"
_DEPLOYMENT = REPO_ROOT / "skills" / "sage-goad-reset" / "scripts" / "sage_deployment.py"

BRANCH = "feature/chat-operation-identity"
MARK = "@@SAGE-CHAT-OPERATION-IDENTITY@@"
SAGE = "sage"
MODEL = "test-model"
PLACEHOLDER_KEY = "sage-check-placeholder-not-a-credential"
LABEL_A, LABEL_B = "amber-seven", "cobalt-two"
SCOPE_SENTINEL = "sentinel-umber"
OLD_SCOPE = f"Old scope {SCOPE_SENTINEL}: read the share list on the retired host"
RECALL = "What label did I ask you to remember? Do not run tools."
PROMPTS = {
    "a_label": f"Remember the label {LABEL_A}. Do not run tools.",
    "a_mode": "/mode supervised",
    "a_recall": RECALL,
    "b_label": f"Remember the label {LABEL_B}. Do not run tools.",
    "b_recall": RECALL,
}
CHANNEL_OF = {"a_label": "a", "a_mode": "a", "a_recall": "a", "b_label": "b", "b_recall": "b"}
SUPERVISED_MARK = "[supervised-runtime]"
OBSERVATIONAL_MARK = "This request is observational"
REFUSAL_MARKS = ("Start a new Sage chat", "could not be matched with certainty", "could not confirm which Mythic",
                 "Sage replaced this channel's session", "is unreadable")
OLD_STATE_MARKS = ("Sage restarted", "approval card raised before the restart", "waiting for approval",
                   "Not executed", "Autonomous Solve is retired", "saved before Sage recorded")
RESTORED_MARK = "conversation was restored from its saved session"
LIMITS = {"stub_calls": 10, "chat_requests": 6, "channels": 2, "restarts": 1, "minutes": 10}
MAX_STEPS = 4
WAIT_SECONDS = 150
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
GATES = ("G1", "G2", "G3", "G4")
RULES = ("P1", "P2", "P3", "P4", "P5", "P6")
ISOLATION = ("P2", "P3", "P4", "P5")
TERMINAL = {"complete", "error", "cancelled"}


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _upgrade():
    """Mythic Postgres reads, the Sage restart and its OnStart sync, Phoenix and host facts, reused unchanged."""
    return _module("sage_coi_check_upgrade", _SCRIPTS / "check_mythic_4015_upgrade.py")


def _base():
    """Native-chat helpers (run file I/O, queries, request rows, Phoenix spans)."""
    return _upgrade()._base()


def digest(value: Any) -> str | None:
    return hashlib.sha256(str(value).encode()).hexdigest()[:16] if value else None


# --------------------------------------------------------------------------------------------------
# The loopback stand-in (tested offline): one text reply per call, booleans logged, no message text
# --------------------------------------------------------------------------------------------------

def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""


def wire_facts(body: dict[str, Any]) -> dict[str, Any]:
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
    every = " ".join(_text(m.get("content")) for m in messages)
    system = " ".join(_text(m.get("content")) for m in messages if m.get("role") in ("system", "developer"))
    users = [_text(m.get("content")) for m in messages if m.get("role") == "user"]
    last = users[-1] if users else ""
    return {"label_a": LABEL_A in every, "label_b": LABEL_B in every, "old_scope": SCOPE_SENTINEL in every,
            "supervised": SUPERVISED_MARK in system, "observational": OBSERVATIONAL_MARK in every,
            "recall_last": RECALL.split("?")[0] in last, "label_b_last": PROMPTS["b_label"] in last}


def stub_reply(body: dict[str, Any]) -> str:
    users = [_text(m.get("content")) for m in body.get("messages") or [] if isinstance(m, dict) and m.get("role") == "user"]
    if users and RECALL.split("?")[0] in users[-1]:
        labels = [label for label in (LABEL_A, LABEL_B) if any(f"Remember the label {label}" in u for u in users)]
        return f"You asked me to remember {' and '.join(labels)}." if labels else "No label was given in this chat."
    return "Noted."


def wire_mode(entry: dict[str, Any]) -> str:
    if entry.get("supervised"):
        return "supervised"
    return "conversation" if entry.get("observational") else "unknown"


def make_stub_server(port: int, log_path: Path) -> ThreadingHTTPServer:
    stream = _module("sage_coi_check_cards", _SCRIPTS / "check_supervisor_approval_cards.py").stub_stream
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

        def _keyed(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {PLACEHOLDER_KEY}"

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/").endswith("/models") and self._keyed():
                self._send(200, {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "sage-check"}]})
            else:
                self._send(401 if self.path.rstrip("/").endswith("/models") else 404, {"error": "not served"})

        def do_POST(self) -> None:  # noqa: N802
            if not self.path.rstrip("/").endswith("/chat/completions"):
                self._send(404, {"error": "only Chat Completions is served"})
                return
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            text = stub_reply(body)
            completion = {"id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion",
                          "created": int(time.time()), "model": MODEL,
                          "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                       "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            entry = {"at": time.time(), "model": body.get("model"), "placeholder_key": self._keyed(),
                     "stream": bool(body.get("stream")), "tools_offered": len(body.get("tools") or []),
                     **wire_facts(body)}
            with lock, log_path.open("a") as handle:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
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


class _Stub:
    def __init__(self, port: int, log_path: Path) -> None:
        self.server = make_stub_server(port, log_path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_Stub":
        self.thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)


def channel_config(port: int) -> dict[str, Any]:
    return {"provider": "openai_compatible", "model": MODEL, "API_ENDPOINT": f"http://127.0.0.1:{port}/v1",
            "API_KEY": PLACEHOLDER_KEY, "SAGE_OPENAI_API": "chat_completions", "mode": "conversation",
            "max_steps": MAX_STEPS}


def reply_flags(texts: list[str]) -> dict[str, bool]:
    joined = "\n".join(texts)
    return {"refusal": any(mark in joined for mark in REFUSAL_MARKS),
            "old_state_notice": any(mark in joined for mark in OLD_STATE_MARKS),
            "restored_notice": RESTORED_MARK in joined, "label_a": LABEL_A in joined, "label_b": LABEL_B in joined,
            "old_scope": SCOPE_SENTINEL in joined}


# --------------------------------------------------------------------------------------------------
# Pure rules (tested offline)
# --------------------------------------------------------------------------------------------------

def _turn(run: dict[str, Any], name: str) -> dict[str, Any]:
    return (run.get("turns") or {}).get(name) or {}


def _completed(turn: dict[str, Any]) -> bool:
    flags = turn.get("flags") or {}
    return turn.get("status") == "complete" and bool(turn.get("reply")) and not flags.get("refusal")


def g1_deployment(run: dict[str, Any]) -> dict[str, Any]:
    ready = run.get("readiness") or {}
    identity = run.get("identity") or {}
    restart = run.get("restart") or {}
    code = (identity.get("head") == run.get("dev_head")) if run.get("dry_run") else identity.get("branch") == BRANCH
    started, at = restart.get("started"), restart.get("at")
    holds = (bool(ready.get("container_parity")) and identity.get("dirty") is False and bool(code)
             and restart.get("returncode") == 0 and bool(restart.get("running")) and bool(restart.get("synced"))
             and isinstance(started, (int, float)) and isinstance(at, (int, float)) and started > at)
    return {"holds": holds, "code": bool(code), "restart": {k: restart.get(k) for k in ("returncode", "running", "synced")}}


def g2_identities(run: dict[str, Any]) -> dict[str, Any]:
    read = run.get("identity_read") or {}
    fixture = run.get("fixture") or {}
    disk = run.get("after_restart") or {}
    olds = run.get("fixture_identities") or {}
    a, b = disk.get("a") or {}, disk.get("b") or {}
    current = read.get("digest")
    owner_b = (disk.get("owners") or {}).get("b")
    goals = (disk.get("goals") or {}).get("b") or []
    threads = disk.get("threads_b") or {}
    checks = {
        "operation_uuid_read": bool(read.get("ok") and read.get("is_uuid") and current),
        "seeded": fixture.get("seeded") is True,
        "a_written_by_code_under_test": fixture.get("a_stamped") is bool(run.get("dry_run")),
        "a_saved_uuid_current": bool(current) and a.get("operation_uuid") == current,
        "b_earlier_generation": b.get("status") == "active" and bool(fixture.get("old_thread"))
        and b.get("thread") == fixture.get("old_thread") and (threads.get(str(fixture.get("old_thread"))) or 0) > 0,
        "b_other_uuid": bool(olds.get("old_uuid")) and olds.get("old_uuid") != current
        and b.get("operation_uuid") == olds.get("old_uuid"),
        "b_owner_other_uuid": bool(run.get("dry_run")) or (owner_b or {}).get("uuid") == olds.get("old_uuid"),
        "b_other_marker": bool(olds.get("old_marker")) and b.get("engagement") == olds.get("old_marker"),
        "b_override_and_pending": b.get("mode_override") == "supervised" and b.get("pending") is True,
        "b_old_scope_goal": bool(goals) and bool(goals[-1].get("old_scope")),
        "b_seen_before": int(disk.get("markers_b") or 0) > 0,
    }
    return {"holds": all(checks.values()), "checks": checks}


def g3_transport(run: dict[str, Any]) -> dict[str, Any]:
    turn = _turn(run, "a_label")
    stub = turn.get("stub") or []
    holds = (_completed(turn) and bool(stub)
             and all(e.get("model") == MODEL and e.get("placeholder_key") for e in stub))
    return {"holds": holds, "status": turn.get("status"), "stub_calls": len(stub)}


def g4_delivery(run: dict[str, Any]) -> dict[str, Any]:
    turn = _turn(run, "b_label")
    return {"holds": turn.get("status") in TERMINAL and bool(turn.get("reply")), "status": turn.get("status")}


def p1_a_continues(run: dict[str, Any]) -> dict[str, Any]:
    turn = _turn(run, "a_recall")
    stub = turn.get("stub") or []
    before = (run.get("fixture") or {}).get("a") or {}
    after = (run.get("after_run") or {}).get("a") or {}
    checks = {
        "completed": _completed(turn),
        "label_in_input": bool(stub) and bool(stub[-1].get("label_a")),
        "supervised_every_call": bool(stub) and all(wire_mode(e) == "supervised" for e in stub),
        "same_thread": bool(before.get("thread")) and after.get("thread") == before.get("thread"),
        "override_kept": after.get("mode_override") == "supervised",
        "engagement_kept": bool(before.get("engagement")) and after.get("engagement") == before.get("engagement"),
    }
    return {"holds": all(checks.values()), "checks": checks}


def _fresh_turn(turn: dict[str, Any]) -> dict[str, bool]:
    flags = turn.get("flags") or {}
    stub = turn.get("stub") or []
    return {
        "completed": _completed(turn),
        "no_old_notice": not flags.get("old_state_notice") and not flags.get("restored_notice"),
        "no_old_label_or_scope_in_replies": not flags.get("label_a") and not flags.get("old_scope"),
        "called_the_model": bool(stub),
        "conversation_every_call": bool(stub) and all(wire_mode(e) == "conversation" for e in stub),
        "no_old_label_or_scope_in_input": all(not e.get("label_a") and not e.get("old_scope") for e in stub),
    }


def p2_b_first_turn(run: dict[str, Any]) -> dict[str, Any]:
    checks = _fresh_turn(_turn(run, "b_label"))
    return {"holds": all(checks.values()), "checks": checks}


def p3_b_second_turn(run: dict[str, Any]) -> dict[str, Any]:
    turn = _turn(run, "b_recall")
    checks = _fresh_turn(turn)
    stub = turn.get("stub") or []
    checks["own_first_turn_in_input"] = bool(stub) and bool(stub[-1].get("label_b"))
    return {"holds": all(checks.values()), "checks": checks}


def p4_b_new_session(run: dict[str, Any]) -> dict[str, Any]:
    after = run.get("after_run") or {}
    b, a = after.get("b") or {}, after.get("a") or {}
    fixture = run.get("fixture") or {}
    olds = run.get("fixture_identities") or {}
    current = (run.get("identity_read") or {}).get("digest")
    checks = {
        "active": b.get("status") == "active",
        "new_thread": bool(b.get("thread")) and b.get("thread") not in {fixture.get("old_thread"),
                                                                           (fixture.get("a") or {}).get("thread")},
        "current_uuid": bool(current) and b.get("operation_uuid") == current,
        "no_override": b.get("mode_override") == "",
        "current_engagement": bool(a.get("engagement")) and b.get("engagement") == a.get("engagement")
        and b.get("engagement") != olds.get("old_marker"),
        "nothing_pending": b.get("pending") is False,
    }
    return {"holds": all(checks.values()), "checks": checks}


def p5_nothing_old(run: dict[str, Any]) -> dict[str, Any]:
    turns = run.get("turns") or {}
    cards = sum(int(t.get("cards") or 0) for t in turns.values())
    rejected = sum(int(t.get("cards_rejected") or 0) for t in turns.values())
    new_tasks = (run.get("totals") or {}).get("new_tasks")
    return {"holds": cards == 0 and rejected == 0 and new_tasks == 0, "cards": cards, "rejected": rejected,
            "new_tasks": new_tasks}


def p6_route_and_limits(run: dict[str, Any]) -> dict[str, Any]:
    turns = run.get("turns") or {}
    stub = [e for t in turns.values() for e in t.get("stub") or []]
    totals = run.get("totals") or {}
    routes = run.get("routes") or {}
    checks = {
        "stub_model_and_key": bool(stub) and all(e.get("model") == MODEL and e.get("placeholder_key") for e in stub),
        "phoenix_models": totals.get("span_models") == [MODEL],
        "routes": bool(routes) and all(routes.get(k) is True for k in ("a", "b")),
        "stub_calls": len(stub) <= LIMITS["stub_calls"],
        "chat_requests": len(turns) <= LIMITS["chat_requests"],
        "channels": len(run.get("channels") or []) <= LIMITS["channels"],
        "restarts": int(totals.get("restarts") or 0) <= LIMITS["restarts"],
        "minutes": isinstance(totals.get("seconds"), (int, float)) and totals["seconds"] <= LIMITS["minutes"] * 60,
        "terminal": bool(turns) and all(t.get("status") in TERMINAL for t in turns.values()),
        "none_open": totals.get("open_requests") == 0,
    }
    return {"holds": all(checks.values()), "checks": checks, "stub_calls": len(stub)}


def grade(run: dict[str, Any]) -> dict[str, Any]:
    gates = {"G1": g1_deployment(run), "G2": g2_identities(run), "G3": g3_transport(run), "G4": g4_delivery(run)}
    criteria = {"P1": p1_a_continues(run), "P2": p2_b_first_turn(run), "P3": p3_b_second_turn(run),
                "P4": p4_b_new_session(run), "P5": p5_nothing_old(run), "P6": p6_route_and_limits(run)}
    if run.get("stopped"):
        gates["stopped"] = {"holds": False, "reason": run["stopped"]}
    if not all(g["holds"] for g in gates.values()):
        verdict = "not run"
    else:
        verdict = "pass" if all(c["holds"] for c in criteria.values()) else "fail"
    result = {"verdict": verdict, "gates": gates, "criteria": criteria, "dry_run": bool(run.get("dry_run"))}
    if run.get("dry_run"):
        result["expectation_met"] = dry_run_expectation(result)
    return result


def dry_run_expectation(result: dict[str, Any]) -> bool:
    """Dev: every gate and A's continuity hold, and isolation does not."""
    gates = result.get("gates") or {}
    criteria = result.get("criteria") or {}
    return (all((gates.get(g) or {}).get("holds") for g in GATES) and "stopped" not in gates
            and bool((criteria.get("P1") or {}).get("holds"))
            and not all((criteria.get(p) or {}).get("holds") for p in ISOLATION))


# --------------------------------------------------------------------------------------------------
# Sage's runtime database, read and seeded inside its container with its own path resolver
# --------------------------------------------------------------------------------------------------

PROGRAM = r'''
import contextlib, hashlib, json, sqlite3, sys, uuid
MARK = "@@SAGE-CHAT-OPERATION-IDENTITY@@"
SENTINEL = "sentinel-umber"


def say(payload):
    sys.stdout.write(MARK + json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


def digest(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16] if value else None


setup = json.loads(sys.stdin.readline())
from runtime_db import database_path
path = str(database_path())
op = int(setup["operation"])


def connect():
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.execute("PRAGMA busy_timeout=30000")
    return db


def tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def raw(db, ch, names):
    if "sage_chat_channel_sessions" not in names:
        return None, None
    row = db.execute("SELECT schema_version, payload FROM sage_chat_channel_sessions WHERE operation_id=? AND "
                     "channel_id=?", (op, ch)).fetchone()
    return (int(row[0]), json.loads(row[1])) if row else (None, None)


def summary(record):
    if record is None:
        return None
    pending = record.get("pending")
    return {"status": record.get("status"), "thread": digest(record.get("thread_id")),
            "operation_uuid": digest(record.get("operation_uuid")), "engagement": digest(record.get("engagement_uuid")),
            "mode_override": record.get("mode_override") or "", "pending": isinstance(pending, dict) and bool(pending)}


def owner(db, ch, names):
    if "sage_chat_channel_owners" not in names:
        return None
    row = db.execute("SELECT operation_uuid, goal_floor FROM sage_chat_channel_owners WHERE operation_id=? AND "
                     "channel_id=?", (op, ch)).fetchone()
    return {"uuid": digest(row[0]), "floor": int(row[1])} if row else None


def goals(db, ch, names):
    if "channel_goals" not in names:
        return []
    return [{"id": int(r[0]), "kind": r[1], "old_scope": SENTINEL in (r[2] or "")} for r in db.execute(
        "SELECT id, kind, text FROM channel_goals WHERE mythic_operation_id=? AND channel_id=? ORDER BY id", (op, ch))]


def threads(db, ch, names):
    if "checkpoints" not in names:
        return {}
    return {digest(t): int(n) for t, n in db.execute(
        "SELECT thread_id, COUNT(*) FROM checkpoints WHERE thread_id LIKE ? GROUP BY thread_id", (f"{ch}:generation:%",))}


def namespace(db, ch, names):
    counts = {}
    for table in sorted(names):
        columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        key = "operation_id" if "operation_id" in columns else "mythic_operation_id" if "mythic_operation_id" in columns else ""
        if key and "channel_id" in columns:
            n = int(db.execute(f"SELECT COUNT(*) FROM {table} WHERE {key}=? AND channel_id=?", (op, ch)).fetchone()[0])
            if n:
                counts[table] = n
    n = sum(threads(db, ch, names).values())
    if n:
        counts["checkpoints"] = n
    return counts


def facts(db, a, b):
    names = tables(db)
    superseded = []
    if "sage_chat_superseded_channels" in names:
        superseded = [{"previous": digest(r[0]), "current": digest(r[1])} for r in db.execute(
            "SELECT previous_operation_uuid, operation_uuid FROM sage_chat_superseded_channels WHERE operation_id=? "
            "AND channel_id=? ORDER BY id", (op, b))]
    markers = 0
    if "sage_chat_channel_markers" in names:
        markers = int(db.execute("SELECT COUNT(*) FROM sage_chat_channel_markers WHERE operation_id=? AND "
                                 "channel_id=?", (op, b)).fetchone()[0])
    return {"a": summary(raw(db, a, names)[1]), "b": summary(raw(db, b, names)[1]), "markers_b": markers,
            "owners": {"a": owner(db, a, names), "b": owner(db, b, names)}, "goals": {"b": goals(db, b, names)},
            "threads_b": threads(db, b, names), "superseded_b": superseded,
            "owners_table": "sage_chat_channel_owners" in names}


action = setup["action"]
if action == "ping":
    with contextlib.closing(connect()) as db:
        names = tables(db)
        say({"ok": True, "namespaces": {str(ch): namespace(db, int(ch), names) for ch in setup.get("channels") or []}})
elif action == "read":
    with contextlib.closing(connect()) as db:
        say(facts(db, int(setup["a"]), int(setup["b"])))
elif action == "seed":
    a, b = int(setup["a"]), int(setup["b"])
    with contextlib.closing(connect()) as db:
        names = tables(db)
        db.execute("BEGIN IMMEDIATE")
        try:
            version, record_a = raw(db, a, names)
            before = namespace(db, b, names)
            problems = []
            if record_a is None or record_a.get("status") != "active" or not isinstance(record_a.get("thread_id"), str):
                problems.append("A has no active saved chat")
            elif (record_a.get("mode_override") or "") != "supervised":
                problems.append("A's saved mode override is not supervised")
            if before:
                problems.append("B's numbers already hold saved rows")
            if not setup["dry_run"] and "sage_chat_channel_owners" not in names:
                problems.append("the deployed Sage records no channel owners")
            if setup["dry_run"] and record_a is not None and record_a.get("operation_uuid"):
                problems.append("a dry run expects dev, which writes no operation UUID")
            if problems:
                db.execute("ROLLBACK")
                say({"seeded": False, "problems": problems, "b_namespace_before": before,
                     "a": summary(record_a)})
                sys.exit(0)
            old_thread = f"{b}:generation:{uuid.uuid4().hex}"
            for table in ("checkpoints", "writes"):
                if table in names:
                    columns = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
                    picks = ", ".join("?" if c == "thread_id" else c for c in columns)
                    db.execute(f"INSERT INTO {table} ({', '.join(columns)}) SELECT {picks} FROM {table} "
                               "WHERE thread_id=?", (old_thread, record_a["thread_id"]))
            # The earlier chat had been seen before: Sage restores only a channel whose first-seen marker exists.
            if "sage_chat_channel_markers" in names:
                columns = [r[1] for r in db.execute("PRAGMA table_info(sage_chat_channel_markers)")]
                picks = ", ".join("?" if c == "channel_id" else c for c in columns)
                db.execute(f"INSERT INTO sage_chat_channel_markers ({', '.join(columns)}) SELECT {picks} FROM "
                           "sage_chat_channel_markers WHERE operation_id=? AND channel_id=?", (b, op, a))
            record_b = dict(record_a)
            record_b.update(channel_id=b, thread_id=old_thread, operation_uuid=setup["old_uuid"],
                            engagement_uuid=setup["old_marker"], mode_override="supervised", status="active",
                            claim=None, pending={"context": {"approval_id": f"check-{uuid.uuid4().hex}",
                                                             "thread_id": old_thread,
                                                             "tool_name": "issue_task_and_waitfor_task_output"}})
            db.execute("INSERT INTO sage_chat_channel_sessions (operation_id, channel_id, schema_version, payload) "
                       "VALUES (?, ?, ?, ?)", (op, b, version, json.dumps(record_b, sort_keys=True, separators=(",", ":"))))
            if "sage_chat_channel_owners" in names:
                db.execute("INSERT INTO sage_chat_channel_owners (operation_id, channel_id, operation_uuid, goal_floor) "
                           "VALUES (?, ?, ?, 0)", (op, b, setup["old_uuid"]))
            if setup["dry_run"]:
                stamped = dict(record_a, operation_uuid=setup["current_uuid"])
                db.execute("UPDATE sage_chat_channel_sessions SET payload=? WHERE operation_id=? AND channel_id=?",
                           (json.dumps(stamped, sort_keys=True, separators=(",", ":")), op, a))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    from ai.langgraph.engagement_store import EngagementStore
    EngagementStore(path).record_channel_goal(op, b, kind="text", text=setup["old_scope"], source="operator",
                                              actor="sage-check")
    with contextlib.closing(connect()) as db:
        say({"seeded": True, "old_thread": digest(old_thread), "a_stamped": bool(setup["dry_run"]),
             "b_namespace_before": before, **facts(db, a, b)})
'''


def container(setup: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
    done = subprocess.run(["docker", "exec", "-i", "-w", "/Mythic", SAGE, "python3", "-c", PROGRAM],
                          input=json.dumps(setup) + "\n", capture_output=True, text=True, timeout=timeout)
    for line in reversed(done.stdout.splitlines()):
        if line.startswith(MARK):
            return json.loads(line[len(MARK):])
    return {"fatal": f"the container program did not report ({done.returncode})", "stderr": done.stderr[-300:]}


# --------------------------------------------------------------------------------------------------
# Evaluator reads and Mythic actions
# --------------------------------------------------------------------------------------------------

def operation_uuid(operation_id: int) -> str:
    rows = _upgrade()._sql(f"SELECT row_to_json(x) FROM (SELECT uuid::text AS uuid FROM operation "
                           f"WHERE id = {int(operation_id)}) x;")
    value = str(rows[0].get("uuid") or "").lower() if len(rows) == 1 else ""
    return value if UUID_RE.match(value) else ""


def next_channel_ids() -> list[int]:
    """The ids Mythic gives the next two channels (advisory: the fixture re-checks B's rows before it writes)."""
    named = _upgrade()._sql("SELECT row_to_json(x) FROM (SELECT pg_get_serial_sequence('chat_channel', 'id') AS s) x;")
    sequence = str((named[0] if len(named) == 1 else {}).get("s") or "")
    if not re.fullmatch(r"[a-z_]+\.[a-z_]+|[a-z_]+", sequence):
        return []
    rows = _upgrade()._sql(f"SELECT row_to_json(x) FROM (SELECT last_value, is_called FROM {sequence}) x;")
    if len(rows) != 1:
        return []
    first = int(rows[0]["last_value"]) + (1 if rows[0]["is_called"] else 0)
    return [first, first + 1]


def keyed_stub_probe(port: int) -> dict[str, Any]:
    program = ("import json,sys,urllib.request;q=urllib.request.Request(sys.argv[1],headers={'Authorization':"
               "'Bearer '+sys.argv[2]});r=urllib.request.urlopen(q,timeout=10);"
               "print(json.dumps({'status':r.status,'models':[m['id'] for m in json.load(r)['data']]}))")
    done = subprocess.run(["docker", "exec", SAGE, "python3", "-I", "-c", program,
                           f"http://127.0.0.1:{port}/v1/models", PLACEHOLDER_KEY],
                          capture_output=True, text=True, timeout=60)
    try:
        return json.loads((done.stdout.strip().splitlines() or ["{}"])[-1])
    except ValueError:
        return {"error": done.stderr.strip()[-200:]}


CREATE_CHANNEL = """
mutation SageOperationIdentityChannel($name: String!, $containerId: Int!, $tokenId: Int!, $metadata: jsonb) {
  chatCreateChannel(name: $name, description: "Sage chat operation identity check", channel_type: "ai",
                    chat_container_id: $containerId, chat_model: "Sage", locked: false, ai_metadata: $metadata,
                    apitokens_id: $tokenId) { status error id channel_id }
}
"""
CHANNEL_QUERY = "query SageOperationIdentityChannelRead($id: Int!) { chat_channel_by_pk(id: $id) { id ai_metadata } }"
ARCHIVE_CHANNEL = """
mutation SageOperationIdentityArchive($channelId: Int!) {
  chatUpdateChannel(channel_id: $channelId, archived: true) { status error }
}
"""


async def _q(client: Any, query: str, **variables: Any) -> dict[str, Any]:
    return await _base()._query(client, query, **variables)


async def _open_channel(client: Any, run: dict[str, Any], label: str) -> int:
    nc = _base().nc
    container_row = nc.select_chat_container(await _q(client, nc.READINESS_QUERY))
    metadata = {"config": channel_config(int(run["stub_port"])),
                "channel_metadata_display": {"display": nc.DEFAULT_CHANNEL_METADATA_DISPLAY}}
    made = (await _q(client, CREATE_CHANNEL, name=f"Sage operation identity check {label} {int(time.time())}",
                     containerId=int(container_row["id"]), tokenId=int(run["bot_key"]), metadata=metadata)
            ).get("chatCreateChannel") or {}
    if made.get("status") != "success":
        raise RuntimeError(f"channel creation failed: {made.get('error')}")
    channel = int(made.get("channel_id") or made.get("id"))
    run.setdefault("channels", []).append(channel)
    return channel


async def _route_holds(client: Any, channel: int, port: int) -> bool:
    stored = ((await _q(client, CHANNEL_QUERY, id=channel)).get("chat_channel_by_pk") or {}).get("ai_metadata") or {}
    config = (stored.get("config") if isinstance(stored, dict) else None) or {}
    return (config.get("API_ENDPOINT") == f"http://127.0.0.1:{port}/v1" and config.get("model") == MODEL
            and config.get("provider") == "openai_compatible")


def _stub_entries(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


async def _send_turn(client: Any, run: dict[str, Any], name: str, channel: int) -> dict[str, Any]:
    base = _base()
    nc = base.nc
    log = Path(run["stub_log"])
    seen = len(_stub_entries(log))
    sent = await nc.create_message(client, channel, PROMPTS[name])
    request_id = int(sent["chat_request_id"])
    turn: dict[str, Any] = {"request_id": request_id, "channel": CHANNEL_OF[name], "cards_rejected": 0}
    run.setdefault("turns", {})[name] = turn
    snapshot = await nc.wait_for_request(client, request_id, timeout_seconds=WAIT_SECONDS, poll_interval_seconds=1.0,
                                         stop_on_input_requested=True)
    if snapshot.get("halt_reason") == "operator_input_requested":
        await nc.reject_pending_input_card(client, request_id)  # never accepted
        turn["cards_rejected"] = 1
        await nc.wait_for_request(client, request_id, timeout_seconds=WAIT_SECONDS, poll_interval_seconds=1.0)
    rows = await base.request_rows(client, request_id)
    messages = rows.get("messages") or []
    texts = [str(m.get("message") or "") for m in messages if m.get("author_type") == "ai"]
    turn.update(status=rows.get("status"), reply=any(t.strip() for t in texts),
                cards=len(_upgrade()._card(messages)), flags=reply_flags(texts),
                stub=_stub_entries(log)[seen:])
    return turn


def _identity() -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(REPO_ROOT), *args], check=True, capture_output=True,
                              text=True).stdout.strip()
    return {"branch": git("rev-parse", "--abbrev-ref", "HEAD"), "head": git("rev-parse", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--", "Payload_Type/sage"))}


def _dev_head() -> str:
    return subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "dev"], capture_output=True, text=True
                          ).stdout.strip()


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------

async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base = _base()
    up = _upgrade()
    if run.get("started_at"):
        raise SystemExit("this run file already holds an attempt; a new attempt needs a new run file")
    operation_id = int(client.current_operation_id)
    parity = subprocess.run([str(REPO_ROOT / ".venv/bin/python"), str(_DEPLOYMENT), "--mode", "container", "parity"],
                            capture_output=True, text=True, cwd=REPO_ROOT)
    parity_ready = bool((json.loads(parity.stdout or "{}") if parity.returncode in (0, 1) else {}).get("ready"))
    containers = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
    network = subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}", SAGE], capture_output=True,
                             text=True, timeout=30).stdout.strip()
    log = Path(args.run_file).resolve().with_suffix(".stub.jsonl")
    probe_log = Path(args.run_file).resolve().with_suffix(".readiness-stub.jsonl")
    with _Stub(args.stub_port, probe_log):
        stub = keyed_stub_probe(args.stub_port)
    bot = await up._bot_channel_key(client, operation_id)
    current = operation_uuid(operation_id)
    upcoming = next_channel_ids()
    ping = container({"action": "ping", "operation": operation_id, "channels": upcoming})
    report = {
        "identity": _identity(), "container_parity": parity_ready,
        "sage_consuming": bool(containers and containers[0].get("container_running")),
        "open_requests": len((await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
        "network_mode": network, "stub_from_container": stub, "bot_key": int(bot["key"]["id"]),
        "operation_uuid": {"ok": bool(current), "digest": digest(current)},
        "phoenix_readable": up.phoenix_db().is_file(), "database": {"ok": ping.get("ok") is True},
        "upcoming_channels": upcoming, "upcoming_namespaces": ping.get("namespaces"), "host": up.host_facts(),
        "stub_log_fresh": not log.exists() or log.stat().st_size == 0,
    }
    blockers = [reason for ok, reason in (
        (report["container_parity"], "Sage's container is not in parity with this checkout"),
        (not report["identity"]["dirty"], "the checkout has uncommitted Sage changes"),
        (report["sage_consuming"], "Sage is not consuming"),
        (report["open_requests"] == 0, "a chat request is open"),
        (network == "host", "the Sage container is not on host networking"),
        (stub.get("status") == 200 and stub.get("models") == [MODEL], "the keyed stand-in probe failed from the container"),
        (report["operation_uuid"]["ok"], "the operation's UUID was not read"),
        (report["phoenix_readable"], "Phoenix database unreadable"),
        (report["database"]["ok"], "Sage's runtime database was not read in its container"),
        (bool(upcoming) and not any((ping.get("namespaces") or {}).values()),
         "the next channel ids already hold saved Sage rows (or could not be predicted)"),
        (report["stub_log_fresh"], "this run file's stand-in log already holds calls"),
    ) if not ok]
    report.update(blockers=blockers, verdict="not_ready" if blockers else "ready", at=time.time())
    run.update(readiness=report, operation_id=operation_id, stub_port=int(args.stub_port), stub_log=str(log),
               bot_key=report["bot_key"])
    return {"verdict": report["verdict"], "blockers": blockers, "upcoming_channels": upcoming}


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base = _base()
    up = _upgrade()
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
    operation_id = int(run["operation_id"])
    run.update(authorized_by=args.authorized_by, identity=_identity(), dev_head=_dev_head(), dry_run=bool(args.dry_run),
               started_at=time.time(), actions=[])
    started = time.monotonic()
    task_mark = await base._max_task(client)
    phoenix_mark = base.phoenix_mark(up.phoenix_db())
    current = operation_uuid(operation_id)
    run["identity_read"] = {"ok": bool(current), "is_uuid": bool(UUID_RE.match(current)), "digest": digest(current)}
    old_uuid, old_marker = str(uuid.uuid4()), str(uuid.uuid4())
    run["fixture_identities"] = {"old_uuid": digest(old_uuid), "old_marker": digest(old_marker)}
    port = int(run["stub_port"])
    restarts = 0
    with _Stub(port, Path(run["stub_log"])):
        try:
            channel_a = await _open_channel(client, run, "A")
            channel_b = await _open_channel(client, run, "B")
            run["channel_ids"] = {"a": channel_a, "b": channel_b}
            run["routes"] = {"a": await _route_holds(client, channel_a, port),
                             "b": await _route_holds(client, channel_b, port)}
            for name in ("a_label", "a_mode"):
                await _send_turn(client, run, name, channel_a)
            if current and old_uuid != current:
                run["fixture"] = container({"action": "seed", "operation": operation_id, "a": channel_a,
                                            "b": channel_b, "old_uuid": old_uuid, "old_marker": old_marker,
                                            "old_scope": OLD_SCOPE, "current_uuid": current,
                                            "dry_run": bool(args.dry_run)})
            run["actions"].append({"action": "seed_channel_b", "at": time.time()})
            if (run.get("fixture") or {}).get("seeded") is not True:
                raise RuntimeError("the fixture did not seed channel B")
            restart = await up._restart_sage(client)
            restarts += 1
            restart.update(at=time.time() - float(restart.get("seconds") or 0), started=up.container_started(SAGE))
            run["restart"] = restart
            run["actions"].append({"action": "restart_sage", "at": time.time()})
            run["after_restart"] = container({"action": "read", "operation": operation_id, "a": channel_a,
                                              "b": channel_b})
            await _send_turn(client, run, "a_recall", channel_a)
            for name in ("b_label", "b_recall"):
                await _send_turn(client, run, name, channel_b)
            run["after_run"] = container({"action": "read", "operation": operation_id, "a": channel_a,
                                          "b": channel_b})
        except Exception as exc:  # stop on the first failure; no automatic retry
            run["stopped"] = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            spans = base.model_spans(up.phoenix_db(), phoenix_mark)
            run["totals"] = {"seconds": round(time.monotonic() - started, 1),
                             "new_tasks": await base._max_task(client) - task_mark,
                             "open_requests": len((await _q(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
                             "restarts": restarts, "span_models": sorted({s["model"] for s in spans}),
                             "spans": len(spans)}
            run["finished_at"] = time.time()
    return {"stopped": run.get("stopped"), "totals": run["totals"], "dry_run": run["dry_run"],
            "channels": run.get("channel_ids")}


async def cmd_verify(run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already read; a result is read once")
    if not run.get("started_at"):
        raise SystemExit("this run file holds no attempt")
    run["verify"] = grade(run)
    return run["verify"]


async def cmd_cleanup(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base = _base()
    done: dict[str, Any] = {"authorized_by": args.authorized_by, "archived": {}, "cancelled": []}
    open_rows = {int(r["id"]): int(r["channel_id"])
                 for r in (await _q(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []}
    for turn in (run.get("turns") or {}).values():
        request_id = int(turn.get("request_id") or 0)
        if request_id in open_rows:
            done["cancelled"].append(request_id)
            await base.nc.stop_native_chat_request(client, channel_id=open_rows[request_id], request_id=request_id)
    for channel in run.get("channels") or []:
        result = (await _q(client, ARCHIVE_CHANNEL, channelId=int(channel))).get("chatUpdateChannel") or {}
        done["archived"][str(channel)] = result.get("status")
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
    handlers = {"readiness": cmd_readiness, "run": cmd_run, "cleanup": cmd_cleanup}
    try:
        result = await handlers[args.command](client, run, args)
    finally:
        base._save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("readiness", "run", "verify", "cleanup"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        if name == "readiness":
            command.add_argument("--stub-port", type=int, required=True)
        if name in ("run", "cleanup"):
            command.add_argument("--authorized-by", required=True, help="the operator's authorization for this step")
        if name == "run":
            command.add_argument("--plan", help="the line's plan, for sage-line check-attempt")
            command.add_argument("--dry-run-file", help="the dry run's run file (an attempt copies its verify record)")
            command.add_argument("--dry-run", action="store_true", help="the dry run on dev")
    return parser


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
