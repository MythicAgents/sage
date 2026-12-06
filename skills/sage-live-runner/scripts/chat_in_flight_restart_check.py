#!/usr/bin/env python3
"""Line live check: a message sent while Sage restarts is answered once, without a restart notice.

One attempt on the deployed Sage container, in two new conversation channels C1 and C2 whose model and endpoint are
the route file's and which carry no credential. The operator's live authorization covers two container restarts
(`docker kill sage`, then `docker start sage`, no rebuild); no Mythic task is created and no callback is needed.

  readiness  Read-only. The pre-card check's plumbing (sage-line check-attempt unless --dry-run, container parity with
             the checkout this script runs from, a consuming Sage container, no open request, Phoenix, the route's
             installed credential and a keyed GET /models probe, this line's offline tests) plus the baselines:
             Mythic's newest chat request, chat message and event-log ids, and Phoenix's newest span.
  run        Once; a started attempt never re-runs.
             1. Phase probe: kill and start the container while polling Mythic's container record every 100 ms. The
                record's flip to stopped is one of Mythic's 10 s status polls; Sage's on-start event-log row gives
                the start-to-sync time.
             2. Create C1 and C2.
             3. Send R_B in C2 RB_LEAD s before a predicted Mythic poll. Kill the container as soon as Sage has
                received R_B (C2's channel metadata changed: a turn publishes it before its first model call), but
                not before KILL_AFTER_POLL s after that poll, so R_B is still `pending` with no Sage row (a turn's
                first model call returns before it posts anything) and Mythic keeps showing Sage running for most
                of the next 10 s. A receipt later than KILL_LATEST_AFTER_POLL s after the poll stops the run.
             4. Start the container at once. RA_AFTER_KILL s after the kill (--ra-offset), send R_A in C1, so Sage
                syncs while Mythic is still retrying R_A's delivery.
             5. Wait for R_A and R_B to end, then watch both until WATCH_AFTER_ONSTART s after Sage's on-start row
                (covers Sage's 75 s delivery window).
             6. Send the follow-up `/mode` in C1 and in C2 (no model call; Mythic refuses any prompt in a channel
                with an open request) and wait for each to end.
             7. Capture Mythic's request and message rows, the event log, Phoenix's spans (start time and channel
                session) and any on-start lines the container printed into the run file.
             Budgets: 2 restarts, 6 requests, 10 model calls, 100k tokens, 20 minutes.
  verify     Reads the capture once, from the run file alone.

Did-it-run gate (read first; any failure is "not run"):
  G1  readiness was ready (or ready apart from the attempt gate, for --dry-run).
  G2  The in-flight condition: R_A was created after the kill and was not yet being served at the reconciliation.
      R_A was created at least SEEN_MARGIN s before Sage's on-start row (Sage writes it after the reconciliation,
      so the reconciliation's read found R_A open); Mythic did not mark R_A `error`; R_A's turn started (C1's
      earliest Phoenix span, by its `<C1>:` session) at least DELIVERY_MARGIN s after the on-start row, so Mythic
      delivered R_A after the reconciliation; and a Sage row for R_A other than a restoration row came after it.
      (The reconciliation's own log lines are INFO on the SDK's `mythic` logger, which the container's
      `DEBUG_LEVEL=warning` hides; they are kept as an observation when printed.)
  G3  The orphan condition: Sage had received R_B before the kill (C2's metadata changed), and at the kill R_B was
      `pending` with no Sage row.
  G4  Positive control: after the start, Mythic's event log has Sage's on-start response (source `sage_on_start`).

Pass rule:
  P1  R_A has no `restoration:<R_A>:*` row through the end of the watch.
  P2  R_A ends `complete` with exactly one Sage row whose status is `complete`.
  P3  The follow-up in C1 is accepted and ends `complete`.
  P4  R_B has exactly one `restoration:<R_B>:closed` row, created no later than STARTUP_CLOSE_SECONDS after Sage's
      on-start row (the startup close, not the 75 s hold), and no other Sage row through the watch.
  P5  The follow-up in C2 is accepted and ends `complete`.
Observations: R_A's delay from creation to Sage's first row and to its turn start, the offset used, the
start-to-sync time, the kill's place in Mythic's poll cycle, any reconciliation and re-check lines, model calls and
tokens. Sage's log lines and spans show when the code under test ran; apart from G2 they never decide the result.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
REPO_ROOT = _SCRIPTS.parents[2]
_PRECARD = REPO_ROOT / "skills" / "sage-focused-capability-tests" / "scripts" / "check_precard_capability_refusals.py"
_SESSIONS = REPO_ROOT / "skills" / "sage-chat-sessions" / "scripts" / "chat_sessions.py"

SCHEMA = "in-flight-request-restart-attempt-v2"
OFFLINE_TESTS = ("tests/test_in_flight_request_restart.py", "tests/test_chat_session_restoration.py")
DRY_RUN_OFFLINE_TESTS = ("tests/test_chat_session_restoration.py",)  # the base has no in-flight tests
CAPS = {"wall_seconds": 1200, "restarts": 2, "requests": 6, "provider_calls": 10, "total_tokens": 100_000}
R_B_TEXT = "In three sentences, explain what a Mythic callback is."
R_A_TEXT = "Reply with the single word READY."
FOLLOW_UP = "/mode"
POLL_SECONDS = 10.0  # Mythic's container-status poll (CHECK_CONTAINER_STATUS_DELAY)
RB_LEAD = 1.5  # R_B is sent this long before the poll its kill follows
KILL_AFTER_POLL = 0.3
KILL_LATEST_AFTER_POLL = 3.0  # R_A at kill + RA_AFTER_KILL must still precede the next poll
RA_AFTER_KILL = 6.0
WATCH_AFTER_ONSTART = 120.0
STARTUP_CLOSE_SECONDS = 5.0
SKEW_SECONDS = 2.0
SEEN_MARGIN = 2.0
DELIVERY_MARGIN = 1.0
RECEIVED_SECONDS = 180.0
CONTAINER_SECONDS = 240.0
REQUEST_SECONDS = 300.0
ONSTART_SOURCE = "sage_on_start"
RECONCILE_LINE = re.compile(r"On-start reconciliation: operation (\d+) channel (\d+) request (\d+): (.+?)\s*$")
RECHECK_LINE = re.compile(r"On-start re-check: operation (\d+) channel (\d+) request (\d+): (.+?)\s*$")
CHANNEL_SECRET_KEYS = ("API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

REQUESTS_QUERY = """
query InFlightRequests($ids: [Int!]!) {
  chat_request(where: {id: {_in: $ids}}, order_by: {id: asc}) {
    id channel_id status error created_at completed_at request_message { message }
  }
}
"""
MESSAGES_QUERY = """
query InFlightMessages($ids: [Int!]!) {
  chat_message(where: {chat_request_id: {_in: $ids}}, order_by: {id: asc}) {
    id chat_request_id author_type chat_response_key status created_at
  }
}
"""
ONSTART_QUERY = """
query InFlightOnStart($after: Int!) {
  operationeventlog(where: {source: {_eq: "sage_on_start"}, id: {_gt: $after}}, order_by: {id: asc}) {
    id operation_id timestamp level warning
  }
}
"""
MAX_IDS_QUERY = """
query InFlightBaselines {
  chat_request(order_by: {id: desc}, limit: 1) { id }
  chat_message(order_by: {id: desc}, limit: 1) { id }
  operationeventlog(order_by: {id: desc}, limit: 1) { id }
}
"""
CHANNEL_QUERY = "query InFlightChannel($id: Int!) { chat_channel_by_pk(id: $id) { id ai_metadata } }"


class _Stop(Exception):
    """The attempt stops here; the reason is recorded."""


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _precard(dry_run: bool = False):
    module = _module("sage_in_flight_precard", _PRECARD)
    module.OFFLINE_TESTS = DRY_RUN_OFFLINE_TESTS if dry_run else OFFLINE_TESTS
    return module


def _sessions():
    return _module("sage_in_flight_sessions", _SESSIONS)


def _nc():
    return _precard()._base().nc


def _json(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else (value if value is not None else {})
    except ValueError:
        return {}


def _when(value: Any) -> float:
    """Mythic's timestamps are UTC without a zone."""
    if not value:
        return 0.0
    parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text()) if path.exists() else {}


def _save(path: Path, run: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(run, indent=2, sort_keys=True, default=str) + "\n")
    os.chmod(path, 0o600)


async def _query(client: Any, query: str, **variables: Any) -> dict[str, Any]:
    return await _precard()._base()._query(client, query, **variables)


# ---------------------------------------------------------------- evaluation (reads the run file only)

def _rows(capture: dict[str, Any], request_id: Any) -> list[dict[str, Any]]:
    return [row for row in capture.get("messages") or [] if row.get("chat_request_id") == request_id]


def _sage_rows(capture: dict[str, Any], request_id: Any) -> list[dict[str, Any]]:
    return [row for row in _rows(capture, request_id) if row.get("author_type") == "ai"]


def _restoration_rows(capture: dict[str, Any], request_id: Any) -> list[dict[str, Any]]:
    prefix = f"restoration:{request_id}:"
    return [row for row in _sage_rows(capture, request_id) if str(row.get("chat_response_key") or "").startswith(prefix)]


def _request(capture: dict[str, Any], request_id: Any) -> dict[str, Any]:
    return next((row for row in capture.get("requests") or [] if row.get("id") == request_id), {})


def _onstart_at(capture: dict[str, Any], started_at: float) -> float:
    times = [_when(row.get("timestamp")) for row in capture.get("onstart") or []]
    times = [t for t in times if t >= started_at - SKEW_SECONDS]
    return min(times) if times else 0.0


def _turn_start(capture: dict[str, Any], channel: Any, after: float) -> float:
    """The start of the channel's earliest Phoenix span at or after ``after`` (its turn's start)."""
    prefix = f"{channel}:"
    starts = [_when(span.get("start")) for span in capture.get("spans") or []
              if str(span.get("session") or "").startswith(prefix)]
    starts = [start for start in starts if start >= after - SKEW_SECONDS]
    return min(starts) if starts else 0.0


def evaluate(run: dict[str, Any], capture: dict[str, Any]) -> dict[str, Any]:
    attempt = run.get("run") or {}
    ra, rb = (attempt.get("r_a") or {}).get("request_id"), (attempt.get("r_b") or {}).get("request_id")
    f1, f2 = (attempt.get("f1") or {}).get("request_id"), (attempt.get("f2") or {}).get("request_id")
    kill_at, start_at = float(attempt.get("kill_at") or 0), float(attempt.get("start_at") or 0)
    onstart = _onstart_at(capture, start_at) if start_at else 0.0
    ra_row, rb_row = _request(capture, ra), _request(capture, rb)
    ra_created = _when(ra_row.get("created_at"))
    turn = _turn_start(capture, attempt.get("c1"), ra_created)
    ra_sage = [row for row in _sage_rows(capture, ra) if row not in _restoration_rows(capture, ra)]
    rb_closed = _restoration_rows(capture, rb)
    rb_other = [row for row in _sage_rows(capture, rb) if row not in rb_closed]
    at_kill = attempt.get("r_b_at_kill") or {}
    readiness = run.get("readiness") or {}

    gate = {
        "G1": readiness.get("verdict") == "ready_for_live" or bool(
            run.get("dry_run") and readiness.get("blockers") == ["sage-line check-attempt refused"]),
        "G2": bool(ra and kill_at and onstart and ra_created >= kill_at - SKEW_SECONDS
                   and ra_created <= onstart - SEEN_MARGIN and ra_row.get("status") != "error"
                   and turn and turn >= onstart + DELIVERY_MARGIN
                   and any(_when(row.get("created_at")) > onstart for row in ra_sage)),
        "G3": bool(rb and attempt.get("r_b_received_at") and float(attempt["r_b_received_at"]) <= kill_at
                   and at_kill.get("status") == "pending" and at_kill.get("sage_rows") == 0),
        "G4": bool(onstart),
    }
    complete_rows = [row for row in _sage_rows(capture, ra) if row.get("status") == "complete"]
    passes = {
        "P1": bool(ra) and not _restoration_rows(capture, ra),
        "P2": ra_row.get("status") == "complete" and len(complete_rows) == 1,
        "P3": bool(f1) and _request(capture, f1).get("status") == "complete",
        "P4": (len(rb_closed) == 1 and rb_closed[0].get("chat_response_key") == f"restoration:{rb}:closed"
               and bool(onstart) and _when(rb_closed[0].get("created_at")) <= onstart + STARTUP_CLOSE_SECONDS
               and not rb_other),
        "P5": bool(f2) and _request(capture, f2).get("status") == "complete",
    }
    if not all(gate.values()):
        verdict = "not run"
    else:
        verdict = "pass" if all(passes.values()) else "fail"
    first_ra = min((_when(row.get("created_at")) for row in ra_sage), default=0.0)
    llm = [span for span in capture.get("spans") or [] if span.get("kind") == "LLM"]
    return {
        "verdict": verdict, "gate": gate, "pass": passes,
        "observations": {
            "r_a_delay_seconds": round(first_ra - ra_created, 2) if first_ra and ra_row else None,
            "r_a_turn_after_onstart_seconds": round(turn - onstart, 2) if turn and onstart else None,
            "kill_after_poll_seconds": attempt.get("kill_after_poll"),
            "r_a_offset_after_kill": attempt.get("ra_offset"),
            "start_to_onstart_seconds": round(onstart - start_at, 2) if onstart and start_at else None,
            "probe_start_to_onstart_seconds": (attempt.get("probe") or {}).get("start_to_onstart_seconds"),
            "r_a_sage_rows": [(row.get("chat_response_key"), row.get("status")) for row in _sage_rows(capture, ra)],
            "r_b_sage_rows": [(row.get("chat_response_key"), row.get("status")) for row in _sage_rows(capture, rb)],
            "reconciliation": capture.get("reconcile"), "recheck": capture.get("recheck"),
            "provider_calls": len(llm), "total_tokens": sum(int(span.get("tokens") or 0) for span in llm),
            "stopped": attempt.get("stopped"),
        },
    }


def _synthetic(**changes: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """A passing run and capture (synthetic), with ``changes`` applied by name."""
    kill, start = 1000.0, 1000.5

    def at(seconds: float) -> str:
        return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).replace(tzinfo=None).isoformat()

    run = {"dry_run": False, "readiness": {"verdict": "ready_for_live", "blockers": []},
           "run": {"kill_at": kill, "start_at": start, "ra_offset": 6.0, "r_b_received_at": kill - 5,
                   "r_b_at_kill": {"status": "pending", "sage_rows": 0},
                   "r_a": {"request_id": 2}, "r_b": {"request_id": 1}, "f1": {"request_id": 3},
                   "f2": {"request_id": 4}, "c1": 7, "c2": 8}}
    capture = {
        "requests": [{"id": 1, "status": "complete", "created_at": at(kill - 8)},
                     {"id": 2, "status": "complete", "created_at": at(kill + 6)},
                     {"id": 3, "status": "complete", "created_at": at(start + 150)},
                     {"id": 4, "status": "complete", "created_at": at(start + 151)}],
        "messages": [{"id": 10, "chat_request_id": 1, "author_type": "ai", "chat_response_key": "restoration:1:closed",
                      "status": "complete", "created_at": at(start + 19.9)},
                     {"id": 11, "chat_request_id": 2, "author_type": "ai", "chat_response_key": "assistant:2:1",
                      "status": "complete", "created_at": at(start + 30)}],
        "onstart": [{"id": 5, "timestamp": at(start + 20)}],
        "reconcile": [{"request": 1, "outcome": "closed: no card"},
                      {"request": 2, "outcome": "held: pending with no receipt; re-checked after Mythic's delivery window"}],
        "recheck": [{"request": 2, "outcome": "left alone: no longer open"}],
        "spans": [{"id": 1, "kind": "CHAIN", "start": at(kill - 6), "session": "8:generation:b", "tokens": 0},
                  {"id": 2, "kind": "CHAIN", "start": at(start + 26), "session": "7:generation:a", "tokens": 0},
                  {"id": 3, "kind": "LLM", "start": at(start + 26.1), "session": "7:generation:a", "tokens": 900}],
    }
    for name, value in changes.items():
        if name == "dev":  # the base: R_A also gets the restart notice at startup
            capture["messages"].append({"id": 9, "chat_request_id": 2, "author_type": "ai",
                                        "chat_response_key": "restoration:2:closed", "status": "complete",
                                        "created_at": at(start + 19.9)})
            capture["reconcile"][1]["outcome"] = "closed: no card"
        elif name == "ra_served_early":  # delivered before the reconciliation read it
            capture["spans"][1]["start"] = capture["spans"][2]["start"] = at(start + 19.5)
        elif name == "ra_created_after_onstart":
            capture["requests"][1]["created_at"] = at(start + 21)
        elif name == "rb_streaming_at_kill":  # dry run 1: R_B's delegation card had reached Mythic
            run["run"]["r_b_at_kill"] = {"status": "streaming", "sage_rows": 1}
        elif name == "rb_finished_before_kill":
            run["run"]["r_b_at_kill"] = {"status": "complete", "sage_rows": 1}
        elif name == "no_onstart":
            capture["onstart"] = []
        elif name == "rb_closed_by_hold":
            capture["messages"][0]["created_at"] = at(start + 95)
        elif name == "ra_failed":
            capture["requests"][1]["status"] = "error"
        elif name == "f1_refused":
            run["run"]["f1"] = {"error": "AI chat request is still in progress"}
    return run, capture


def self_test() -> dict[str, Any]:
    cases = {
        "pass": ({}, "pass", {}),
        "dev": ({"dev": True}, "fail", {"P1": False, "P2": False}),
        "ra_served_early": ({"ra_served_early": True}, "not run", {}),
        "ra_created_after_onstart": ({"ra_created_after_onstart": True}, "not run", {}),
        "rb_streaming_at_kill": ({"rb_streaming_at_kill": True}, "not run", {}),
        "rb_finished_before_kill": ({"rb_finished_before_kill": True}, "not run", {}),
        "no_onstart": ({"no_onstart": True}, "not run", {}),
        "rb_closed_by_hold": ({"rb_closed_by_hold": True}, "fail", {"P4": False}),
        "ra_failed": ({"ra_failed": True}, "not run", {}),
        "f1_refused": ({"f1_refused": True}, "fail", {"P3": False}),
    }
    results = {}
    for name, (changes, verdict, failing) in cases.items():
        result = evaluate(*_synthetic(**changes))
        wrong = [key for key, ok in result["pass"].items() if ok == (key in failing)]
        results[name] = {"ok": result["verdict"] == verdict and (verdict == "not run" or not wrong),
                         "verdict": result["verdict"]}
    return {"ok": all(case["ok"] for case in results.values()), "cases": results}


# ---------------------------------------------------------------- live steps

def _docker(*args: str) -> dict[str, Any]:
    completed = subprocess.run(["docker", *args], capture_output=True, text=True)
    return {"command": "docker " + " ".join(args), "returncode": completed.returncode}


async def _running(client: Any) -> bool:
    rows = (await _query(client, _nc().READINESS_QUERY)).get("consuming_container") or []
    return bool(rows and rows[0].get("container_running"))


async def _wait_running(client: Any, wanted: bool, timeout: float, interval: float = 0.1) -> float | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await _running(client) == wanted:
            return time.time()
        await asyncio.sleep(interval)
    return None


async def _wait_onstart(client: Any, after: int, start_at: float) -> float:
    deadline = time.monotonic() + CONTAINER_SECONDS
    while time.monotonic() < deadline:
        rows = (await _query(client, ONSTART_QUERY, after=after)).get("operationeventlog") or []
        times = [_when(row.get("timestamp")) for row in rows if _when(row.get("timestamp")) >= start_at - SKEW_SECONDS]
        if times:
            return min(times)
        await asyncio.sleep(0.5)
    raise _Stop("Sage's on-start response never reached Mythic's event log")


def _count_restart(record: dict[str, Any]) -> None:
    record["restarts"] = int(record.get("restarts", 0)) + 1
    if record["restarts"] > CAPS["restarts"]:
        raise _Stop("restart budget exhausted")


def _check_wall(record: dict[str, Any]) -> None:
    if time.time() - float(record["started_at"]) > CAPS["wall_seconds"]:
        raise _Stop("wall-time budget exhausted")


async def _phase_probe(client: Any, record: dict[str, Any], baselines: dict[str, Any]) -> dict[str, Any]:
    _count_restart(record)
    probe: dict[str, Any] = {"kill": _docker("kill", "sage"), "kill_at": time.time()}
    probe["down_at"] = await _wait_running(client, False, 30)
    probe["start"] = _docker("start", "sage")
    probe["start_at"] = time.time()
    probe["up_at"] = await _wait_running(client, True, CONTAINER_SECONDS, interval=0.5)
    onstart = await _wait_onstart(client, int(baselines["eventlog"]), probe["start_at"])
    probe["start_to_onstart_seconds"] = round(onstart - probe["start_at"], 2)
    if not probe["down_at"] or not probe["up_at"]:
        raise _Stop("Mythic never recorded the container stopping and running again in the phase probe")
    record["probe"] = probe
    return probe


async def _create_channel(client: Any, name: str, route: dict[str, str]) -> int:
    """A conversation channel whose model and endpoint are the route file's and which carries no credential."""
    sessions = _sessions()
    saved = {key: os.environ.get(key) for key in ("model", "API_ENDPOINT")}
    os.environ.update(model=route["MODEL"], API_ENDPOINT=route["API_ENDPOINT"])
    try:
        metadata = sessions._build_metadata("conversation", 50, None)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    config = metadata.setdefault("config", {})
    for key in CHANNEL_SECRET_KEYS:
        config.pop(key, None)
    if config.get("model") != route["MODEL"] or config.get("API_ENDPOINT") != route["API_ENDPOINT"]:
        raise _Stop("the channel's route differs from the route file")
    created = await sessions.nc.create_locked_channel(client, name=name, description="In-flight restart live check",
                                                      metadata=metadata)
    channel = int(created["chat_channel_id"])
    stored = _json(((await _query(client, CHANNEL_QUERY, id=channel)).get("chat_channel_by_pk") or {})
                   .get("ai_metadata"))
    stored_config = stored.get("config") if isinstance(stored, dict) and isinstance(stored.get("config"), dict) else {}
    if any(stored_config.get(key) for key in CHANNEL_SECRET_KEYS):
        raise _Stop("the stored channel config carries a credential")
    if stored_config.get("mode") != "conversation":
        raise _Stop("the stored channel config is not conversation")
    return channel


async def _metadata(client: Any, channel: int) -> str:
    row = (await _query(client, CHANNEL_QUERY, id=channel)).get("chat_channel_by_pk") or {}
    return json.dumps(_json(row.get("ai_metadata")), sort_keys=True)


async def _send(client: Any, record: dict[str, Any], name: str, channel: int, text: str) -> dict[str, Any]:
    record["requests_sent"] = int(record.get("requests_sent", 0)) + 1
    if record["requests_sent"] > CAPS["requests"]:
        raise _Stop("request budget exhausted")
    entry: dict[str, Any] = {"channel_id": channel, "text": text, "sent_at": time.time()}
    record[name] = entry
    try:
        message = await _nc().create_message(client, channel, text)
        entry["request_id"] = int(message["chat_request_id"])
    except Exception as error:  # noqa: BLE001 - Mythic refusing the prompt is a recorded outcome
        entry["error"] = f"{type(error).__name__}: {error}"[:300]
    return entry


async def _request_state(client: Any, request_id: int) -> dict[str, Any]:
    rows = (await _query(client, REQUESTS_QUERY, ids=[request_id])).get("chat_request") or []
    messages = (await _query(client, MESSAGES_QUERY, ids=[request_id])).get("chat_message") or []
    return {"status": (rows[0] if rows else {}).get("status"), "created_at": (rows[0] if rows else {}).get("created_at"),
            "sage_rows": len([row for row in messages if row.get("author_type") == "ai"])}


async def _wait_terminal(client: Any, request_id: int | None, timeout: float) -> str | None:
    if not request_id:
        return None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = (await _request_state(client, request_id)).get("status")
        if status in {"complete", "error", "cancelled"}:
            return status
        await asyncio.sleep(1.0)
    return "timeout"


async def _attempt(client: Any, run: dict[str, Any], record: dict[str, Any], route: dict[str, str],
                   ra_offset: float) -> None:
    baselines = run["readiness"]["baselines"]
    probe = await _phase_probe(client, record, baselines)
    poll_at = float(probe["down_at"])  # one of Mythic's status polls (within the 100 ms poll)
    c1 = await _create_channel(client, f"In-flight restart C1 {record['attempt_id'][:8]}", route)
    c2 = await _create_channel(client, f"In-flight restart C2 {record['attempt_id'][:8]}", route)
    record.update(c1=c1, c2=c2)
    _check_wall(record)

    # R_B: sent RB_LEAD s before a predicted Mythic poll; killed on receipt, while its first model call is in flight.
    polls = int((time.time() + 1.0 + RB_LEAD - poll_at) // POLL_SECONDS) + 1
    target_poll = poll_at + polls * POLL_SECONDS
    record["target_poll_at"] = target_poll
    await asyncio.sleep(max(0.0, target_poll - RB_LEAD - time.time()))
    before = await _metadata(client, c2)
    rb = await _send(client, record, "r_b", c2, R_B_TEXT)
    if not rb.get("request_id"):
        raise _Stop("Mythic refused R_B")
    deadline = time.monotonic() + RECEIVED_SECONDS
    while time.monotonic() < deadline and await _metadata(client, c2) == before:
        await asyncio.sleep(0.1)
    if await _metadata(client, c2) == before:
        raise _Stop("Sage never started R_B's turn")
    record["r_b_received_at"] = time.time()
    if record["r_b_received_at"] > target_poll + KILL_LATEST_AFTER_POLL:
        raise _Stop("Sage received R_B too late in Mythic's poll cycle for R_A to follow the kill")
    await asyncio.sleep(max(0.0, target_poll + KILL_AFTER_POLL - time.time()))
    _count_restart(record)
    record["kill"] = _docker("kill", "sage")
    record["kill_at"] = time.time()
    record["kill_after_poll"] = round(record["kill_at"] - target_poll, 2)
    record["r_b_at_kill"] = await _request_state(client, rb["request_id"])  # all the dead process sent
    record["start"] = _docker("start", "sage")
    record["start_at"] = time.time()
    skew = _when(record["r_b_at_kill"].get("created_at")) - rb["sent_at"]
    record["clock_skew_seconds"] = round(skew, 3)
    if abs(skew) > SKEW_SECONDS:
        raise _Stop("Mythic's clock differs from this host's by more than SKEW_SECONDS")

    # R_A: created while Mythic still shows Sage running; its delivery is retried until Sage binds its queue.
    record["ra_offset"] = ra_offset
    await asyncio.sleep(max(0.0, record["kill_at"] + ra_offset - time.time()))
    ra = await _send(client, record, "r_a", c1, R_A_TEXT)
    record["down_at"] = await _wait_running(client, False, POLL_SECONDS + 5)
    onstart = await _wait_onstart(client, int(baselines["eventlog"]), record["start_at"])
    record["onstart_at"] = onstart
    record["r_a_end"] = await _wait_terminal(client, ra.get("request_id"), REQUEST_SECONDS)
    record["r_b_end"] = await _wait_terminal(client, rb["request_id"], REQUEST_SECONDS)
    await asyncio.sleep(max(0.0, onstart + WATCH_AFTER_ONSTART - time.time()))
    _check_wall(record)

    for name, channel in (("f1", c1), ("f2", c2)):
        follow = await _send(client, record, name, channel, FOLLOW_UP)
        follow["end"] = await _wait_terminal(client, follow.get("request_id"), REQUEST_SECONDS)


def _log_lines(since: float) -> dict[str, list[dict[str, Any]]]:
    stamp = dt.datetime.fromtimestamp(since - 5, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    completed = subprocess.run(["docker", "logs", "--since", stamp, "sage"], capture_output=True, text=True)
    lines: dict[str, list[dict[str, Any]]] = {"reconcile": [], "recheck": []}
    for text in (completed.stdout + "\n" + completed.stderr).splitlines():
        for name, pattern in (("reconcile", RECONCILE_LINE), ("recheck", RECHECK_LINE)):
            match = pattern.search(text)
            if match:
                lines[name].append({"operation": int(match[1]), "channel": int(match[2]),
                                    "request": int(match[3]), "outcome": match[4]})
    return lines


def _spans(db: Path, after: int) -> list[dict[str, Any]]:
    """Phoenix's spans after the baseline: start time (UTC), kind, LLM tokens and the channel session."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT id, span_kind, start_time, attributes, COALESCE(llm_token_count_prompt, 0)"
            " + COALESCE(llm_token_count_completion, 0) FROM spans WHERE id > ? ORDER BY id", (after,)).fetchall()
    finally:
        conn.close()
    spans = []
    for span_id, kind, start, attributes, tokens in rows:
        parsed = _json(attributes)
        session = parsed.get("session") if isinstance(parsed, dict) else None
        session_id = session.get("id") if isinstance(session, dict) else None
        spans.append({"id": span_id, "kind": kind, "start": str(start), "tokens": int(tokens or 0),
                      "session": session_id if isinstance(session_id, str) else None})
    return spans


async def _capture(client: Any, run: dict[str, Any], record: dict[str, Any], phoenix_db: Path) -> dict[str, Any]:
    baselines = run["readiness"]["baselines"]
    ids = [entry["request_id"] for name in ("r_a", "r_b", "f1", "f2")
           if (entry := record.get(name)) and entry.get("request_id")]
    capture: dict[str, Any] = {
        "requests": (await _query(client, REQUESTS_QUERY, ids=ids)).get("chat_request") or [] if ids else [],
        "messages": (await _query(client, MESSAGES_QUERY, ids=ids)).get("chat_message") or [] if ids else [],
        "onstart": (await _query(client, ONSTART_QUERY, after=int(baselines["eventlog"]))).get("operationeventlog")
        or [],
    }
    # Only the attempt's restart counts for the reconciliation lines; the probe's startup had no open request.
    capture.update(_log_lines(float(record.get("start_at") or record["started_at"])))
    try:
        capture["spans"] = _spans(phoenix_db, int(baselines["phoenix"]))
    except Exception as error:  # noqa: BLE001 - recorded; G2 then reads no turn start
        capture["spans"], capture["spans_error"] = [], f"{type(error).__name__}"
    for row in capture["requests"]:
        message = (row.pop("request_message", None) or {}).get("message")
        row["request_text_matches"] = message in (R_A_TEXT, R_B_TEXT, FOLLOW_UP)
    return capture


# ---------------------------------------------------------------- commands

async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("run"):
        raise SystemExit("this attempt already started; it is never re-run")
    run.setdefault("schema", SCHEMA)
    run.setdefault("attempt_id", uuid.uuid4().hex)
    run.update(plan=str(Path(args.plan).resolve()), dry_run=bool(args.dry_run))
    report = await _precard(args.dry_run).cmd_readiness(client, {}, args)
    ids = await _query(client, MAX_IDS_QUERY)
    report["baselines"].update(
        message=int(((ids.get("chat_message") or [{}])[0]).get("id") or 0),
        eventlog=int(((ids.get("operationeventlog") or [{}])[0]).get("id") or 0))
    tests = self_test()
    report["verifier_self_tests"] = tests
    blockers = list(report.get("blockers") or [])
    if not tests["ok"]:
        blockers.append("verifier self-tests fail")
    report["blockers"] = blockers
    if report["verdict"] != "deployment_required":
        report["verdict"] = "not_ready" if blockers else "ready_for_live"
    run["readiness"] = report
    run.setdefault("readiness_history", []).append({"at": time.time(), "verdict": report["verdict"],
                                                    "blockers": blockers})
    return report


def _ready(run: dict[str, Any]) -> bool:
    readiness = run.get("readiness") or {}
    if readiness.get("verdict") == "ready_for_live":
        return True
    return bool(run.get("dry_run") and readiness.get("verdict") == "not_ready"
                and readiness.get("blockers") == ["sage-line check-attempt refused"])


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace, run_path: Path) -> dict[str, Any]:
    if run.get("run"):
        raise SystemExit("this attempt already started; it is never re-run")
    if not _ready(run):
        raise SystemExit("readiness is not ready in this run file")
    route = _precard()._dep().read_route(Path(args.route_file))
    record: dict[str, Any] = {"started_at": time.time(), "attempt_id": run["attempt_id"]}
    run["run"] = record
    _save(run_path, run)  # a started attempt is on disk before anything live happens
    try:
        await _attempt(client, run, record, route, float(args.ra_offset))
    except _Stop as stop:
        record["stopped"] = str(stop)
    finally:
        record["ended_at"] = time.time()
        run["capture"] = await _capture(client, run, record, Path(args.phoenix_db))
        _save(run_path, run)
    return {"stopped": record.get("stopped"), "requests": {name: record.get(name) for name in ("r_a", "r_b", "f1", "f2")},
            "elapsed_seconds": round(record["ended_at"] - record["started_at"], 1)}


def cmd_verify(run: dict[str, Any]) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already verified; the result is read once")
    if "capture" not in run:
        raise SystemExit("no capture in this run file")
    result = evaluate(run, run["capture"])
    run["verify"] = {"at": time.time(), **result}
    return result


async def _main(args: argparse.Namespace) -> int:
    if args.command == "self-test":
        result = self_test()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    run_path = Path(args.run_file)
    run = _load(run_path)
    if args.command == "verify":
        result = cmd_verify(run)
        _save(run_path, run)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0
    client = await _nc().login()
    if args.command == "readiness":
        try:
            result = await cmd_readiness(client, run, args)
        finally:
            _save(run_path, run)
    else:
        result = await cmd_run(client, run, args, run_path)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("self-test", help="run the verifier self-tests only (no Mythic, no Docker)")
    for name in ("readiness", "run", "verify"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True, help="private owner-only attempt record (JSON)")
        if name in ("readiness", "run"):
            command.add_argument("--plan", required=True, help="the line's plan file, for sage-line check-attempt")
            command.add_argument("--phoenix-db", required=True, help="the deployed Sage's live phoenix.db (read-only)")
            command.add_argument("--route-file", required=True,
                                 help="owner-only KEY=VALUE file with API_ENDPOINT and MODEL (no key)")
        if name == "readiness":
            command.add_argument("--phoenix-url", default="http://127.0.0.1:6006")
            command.add_argument("--dry-run", action="store_true",
                                 help="the dry run on the base: no attempt, so sage-line check-attempt may refuse")
        if name == "run":
            command.add_argument("--ra-offset", type=float, default=RA_AFTER_KILL,
                                 help="seconds after the kill to send R_A (recorded; tuned by the dry run)")
    return parser


def main() -> None:
    sys.exit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
