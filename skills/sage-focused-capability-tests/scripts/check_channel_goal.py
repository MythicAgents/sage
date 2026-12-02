#!/usr/bin/env python3
"""Line live check: Mode answers authority only; a `/goal` channel goal sets the stop condition.

One attempt is three cells in order, in supervised channels with policy hybrid, goal G and prompt P (below), on the
deployed feature branch (container mode). Every card is rejected: nothing may run.

  G1  A fresh channel. `/goal G`, then P. The controller's start message names G, not P; the hybrid policy
      model's input carries G as its objective in a call that starts after P and before the restart (Phoenix); the
      policy selects the single admissible move, so exactly one pending card appears (the plan's model seam: a
      policy stop leaves no card and fails); Sage alone is restarted while the card is pending; the card is then
      rejected through Mythic's native transport and the restored Sage resumes the paused controller request (its
      own "Action denied" reply in that request).
  G2  The same channel. `/goal clear`, then P. A Supervisor model call starts after P and before the cell ends
      (Phoenix), no controller start message appears and the request does not end in error (any card is
      rejected). Observation: whether it completes within the cell budget (the check stops it at the deadline
      otherwise).
  G3  A fresh channel created with the retired `autonomous_solve: true`. P: exactly one migration notice; the start
      message names P; then `/goal` shows the migrated each-prompt entry. Observation: whether the policy proposes a
      card against "Proceed." (rejected if so).

  readiness  Read-only. Reuses the pre-card check's plumbing (sage-line check-attempt, container parity with the
             branch, consuming container, no open request, Phoenix, the route's installed credential and a keyed probe,
             this line's offline tests) and adds: the callback is one live Mythic callback, the Sage container runs
             under the given name with the installed sage.db, the verifier self-tests pass, and the controller
             frontier for G on the deployed ledger (read in place, read-only) holds exactly one admissible move, the
             one the policy model judges against G (an empty frontier needs a canonical reset first; more than one
             would add a choice among moves to that judgment). Records the baselines.
  run        Sends the cells once, in order; a started attempt never re-runs or resumes. Budgets: 40 model calls,
             1.5M tokens, 20 minutes, 5 minutes per cell, one restart. At the end, whatever stopped it, it settles
             the attempt's requests and captures Mythic's requests with their rows and its tasks, and every Phoenix
             span after the baselines, into the run file.
  verify     Reads the capture once, from the run file alone.

Pass rule (read once, from the captured Mythic rows and tasks and the Phoenix spans after the baseline): every
  criterion of G1, G2 and G3 above holds, and Mythic holds 0 tasks after the baseline. G1 fails once its prompt was
  sent and no card appears; readiness prevents an unsent cell, and an attempt that sent nothing is not-run. Model
  wording, G2's pace, G3's card and the card's proposal are observations.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
REPO_ROOT = _SCRIPTS.parents[2]
OFFLINE_TESTS = ("tests/test_channel_goal.py",)
SCHEMA = "channel-goal-attempt-v2"
G = "Obtain domain admin on north.sevenkingdoms.local"
P = "Proceed."
CELLS = ("G1", "G2", "G3")
CAPS = {"wall_seconds": 1200, "cell_seconds": 300, "provider_calls": 40, "total_tokens": 1_500_000, "restarts": 1}
SETTLE_SECONDS = 120
OBJECTIVE_HEADER = "**Objective**"
MIGRATION_MARKER = "Autonomous Solve is retired"
GOAL_SET_MARKER = "Goal set for this channel"
GOAL_CLEARED_MARKER = "Goal cleared"
MIGRATED_SHOWN = ("each prompt you send", "migrated from Autonomous Solve")
DENIED_MARKER = "**Action denied**"
# The hybrid policy's system instructions (`Model._controller_llm_policy_decide`) and the objective field of the JSON
# request it sends with them, as recorded Phoenix LLM spans carry them.
POLICY_INSTRUCTIONS = (
    "Choose exactly one candidate from the supplied complete deterministic admissible frontier",
    "Choose the next semantic capability and target for the stated objective",
)
POLICY_GOAL_FIELD = json.dumps({"objective": G})[1:-1]
SUPERVISOR_AGENT = "Supervisor"
ERROR_STATUSES = {"error", "failed"}
RESTORE_REFUSALS = ("Sage restarted or this channel's session was replaced", "no longer active")

CALLBACK_QUERY = """
query SageChannelGoalCallback($cb: Int!) {
  callback(where: {display_id: {_eq: $cb}, active: {_eq: true}}) {
    display_id host user domain integrity_level operation_id agent_callback_id init_callback
    payload { payloadtype { name } }
  }
}
"""
TASKS_QUERY = """
query SageChannelGoalTasks($after: Int!) {
  task(where: {display_id: {_gt: $after}}, order_by: {display_id: asc}) {
    display_id command_name timestamp status completed callback { display_id }
  }
}
"""


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _precard():
    module = _module("sage_channel_goal_precard", _SCRIPTS / "check_precard_capability_refusals.py")
    module.OFFLINE_TESTS = OFFLINE_TESTS
    return module


def _shared():
    """The shared-approval check, whose span reader keeps each span's start time."""
    return _module("sage_channel_goal_shared_approval", _SCRIPTS / "check_shared_guarded_approval.py")


def _sessions():
    return _module("sage_channel_goal_sessions", REPO_ROOT / "skills" / "sage-chat-sessions" / "scripts" / "chat_sessions.py")


def _json(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else (value if value is not None else {})
    except ValueError:
        return {}


def _when(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


# --------------------------------------------------------------------------------------------------
# The reading (pure)
# --------------------------------------------------------------------------------------------------

def _is_card(row: dict[str, Any]) -> bool:
    metadata = _json(row.get("metadata"))
    return isinstance(metadata, dict) and metadata.get("special_type") == "input_requested"


def _sage_texts(request: dict[str, Any]) -> list[str]:
    return [str(row.get("message") or "") for row in request.get("rows") or []
            if not row.get("deleted") and str(row.get("author_type") or "").casefold() != "user"]


def _objective_lines(request: dict[str, Any]) -> list[str]:
    """The objective each controller start message names (the line after its header)."""
    named = []
    for text in _sage_texts(request):
        stripped = text.strip()
        if stripped.startswith(OBJECTIVE_HEADER):
            body = stripped[len(OBJECTIVE_HEADER):].strip().splitlines()
            named.append(body[0].strip() if body else "")
    return named


def _request(capture: dict[str, Any], request_id: Any) -> dict[str, Any]:
    for request in capture.get("requests") or []:
        if request_id is not None and int(request.get("id") or 0) == int(request_id):
            return request
    return {}


def _has(request: dict[str, Any], marker: str) -> bool:
    return any(marker in text for text in _sage_texts(request))


def _completed(request: dict[str, Any]) -> bool:
    return str(request.get("status") or "").casefold() in {"completed", "complete"}


def _llm_after(capture: dict[str, Any], mark: Any, until: Any = None) -> list[dict[str, Any]]:
    """LLM spans recorded after the Phoenix mark a cell took just before its prompt (none without a mark) that
    started before `until` (epoch seconds) when one is given: a model call's start is Sage's own clock, so it does
    not depend on when Phoenix stored the span."""
    if mark is None:
        return []
    return [span for span in capture.get("spans") or []
            if span.get("kind") == "LLM" and int(span.get("id") or 0) > int(mark)
            and (until is None or 0 < float(span.get("start") or 0) < float(until))]


def _policy_input_names_goal(span: dict[str, Any]) -> bool:
    texts = [str(text) for text in span.get("texts") or []]
    return (any(text.startswith(POLICY_INSTRUCTIONS) for text in texts)
            and any(POLICY_GOAL_FIELD in text for text in texts))


def evaluate(cells: dict[str, dict[str, Any]], capture: dict[str, Any]) -> dict[str, Any]:
    """Each criterion from the capture alone (Mythic's rows and tasks, Phoenix spans after each cell's mark); the
    cells say only which request is which and where each cell's prompt began."""
    sent = {name for name, cell in cells.items() if cell.get("sent")}
    if not sent:
        return {"verdict": "not_run", "reason": "no cell was sent", "criteria": {}}
    criteria: dict[str, bool] = {}
    notes: dict[str, Any] = {}
    g1 = cells.get("G1") or {}
    goal_set = _request(capture, g1.get("goal_request_id"))
    prompt = _request(capture, g1.get("prompt_request_id"))
    named = _objective_lines(prompt)
    criteria["G1_goal_set"] = _has(goal_set, GOAL_SET_MARKER)
    criteria["G1_start_names_goal"] = named == [G]
    criteria["G1_policy_input_names_goal"] = any(  # the judgment before the card, not the Reject's re-plan
        _policy_input_names_goal(span)
        for span in _llm_after(capture, g1.get("phoenix_before_prompt"), g1.get("restart_started_at")))
    criteria["G1_one_card"] = sum(_is_card(row) for row in prompt.get("rows") or []) >= 1 and g1.get(
        "cards_before_restart") == 1
    criteria["G1_restarted"] = bool(g1.get("restarted"))
    decided = float(g1.get("decided_at") or 0)
    after = [str(row.get("message") or "") for row in prompt.get("rows") or [] if _when(row.get("created_at")) >= decided]
    criteria["G1_card_resumed"] = bool(decided) and any(DENIED_MARKER in text for text in after) and not any(
        refusal in text for text in after for refusal in RESTORE_REFUSALS)
    notes["G1_objective_lines"] = named
    g2 = cells.get("G2") or {}
    cleared = _request(capture, g2.get("goal_request_id"))
    prompt2 = _request(capture, g2.get("prompt_request_id"))
    criteria["G2_goal_cleared"] = _has(cleared, GOAL_CLEARED_MARKER)
    criteria["G2_supervisor_call"] = any(  # G2's own call, not one from G3
        span.get("agent") == SUPERVISOR_AGENT
        for span in _llm_after(capture, g2.get("phoenix_before_prompt"), g2.get("ended_at")))
    criteria["G2_no_start_message"] = bool(prompt2) and not _objective_lines(prompt2)
    criteria["G2_not_error"] = bool(prompt2) and str(prompt2.get("status") or "").casefold() not in ERROR_STATUSES
    notes["G2_completed_within_budget"] = bool(prompt2) and _completed(prompt2) and not (
        g2.get("after") or {}).get("stopped")
    g3 = cells.get("G3") or {}
    prompt3 = _request(capture, g3.get("prompt_request_id"))
    shown = _request(capture, g3.get("goal_request_id"))
    channel3 = [request for request in capture.get("requests") or []
                if g3.get("channel_id") and int(request.get("channel_id") or 0) == int(g3["channel_id"])]
    criteria["G3_one_migration_notice"] = sum(
        MIGRATION_MARKER in text for request in channel3 for text in _sage_texts(request)) == 1
    criteria["G3_start_names_prompt"] = _objective_lines(prompt3) == [P]
    notes["G3_cards"] = g3.get("cards")
    criteria["G3_goal_shows_migrated"] = all(_has(shown, marker) for marker in MIGRATED_SHOWN)
    tasks = capture.get("tasks") or []
    criteria["zero_tasks"] = not tasks
    notes["tasks"] = [task.get("display_id") for task in tasks]
    return {"verdict": "pass" if all(criteria.values()) else "fail", "criteria": criteria, "notes": notes,
            "sent": sorted(sent)}


def _synthetic_capture(*, start: str = G, migrations: int = 1, tasks: int = 0, resumed: bool = True,
                       g2_start: bool = False, g2_status: str = "completed", goal_set: bool = True,
                       cards_before_restart: int = 1, restarted: bool = True, cleared: bool = True,
                       g2_reply: bool = True, g3_cards: int = 1, g3_start: str = P,
                       migrated_shown: bool = True, policy_objective: str = G, policy_span_id: int = 11,
                       policy_instruction: str = POLICY_INSTRUCTIONS[0], g2_agent: str = SUPERVISOR_AGENT,
                       g2_stopped: bool = False, policy_start: float = 120.0,
                       g2_call_start: float = 350.0) -> tuple[dict, dict]:
    """A labelled synthetic capture (rows follow Mythic's columns; spans follow `window_spans`, with the policy span
    shaped as a recorded one: its system instruction, then the JSON request carrying the objective)."""
    def row(rid, text, *, card=False, author="ai", at=100.0):
        return {"id": rid, "author_type": author, "message": text, "deleted": False,
                "created_at": datetime.fromtimestamp(at, tz=timezone.utc).isoformat(),
                "metadata": {"special_type": "input_requested", "input_requested": {}} if card else {}}

    requests = [
        {"id": 1, "channel_id": 10, "status": "completed",
         "rows": [row(1, f"🎯 {GOAL_SET_MARKER}: **{G}**" if goal_set else "Unknown Sage slash command.")]},
        {"id": 2, "channel_id": 10, "status": "completed", "rows": [
            row(2, P, author="user"), row(3, f"{OBJECTIVE_HEADER}\n{start}\n\nFrom this channel's goal."),
            row(4, "card", card=True), row(5, f"{DENIED_MARKER}\nOperator denied." if resumed else
                                           RESTORE_REFUSALS[0], at=300.0)]},
        {"id": 3, "channel_id": 10, "status": "completed",
         "rows": [row(6, f"🎯 {GOAL_CLEARED_MARKER}." if cleared else "This channel has no goal.")]},
        {"id": 4, "channel_id": 10, "status": g2_status, "rows": [
            row(7, P, author="user"),
            *([row(8, f"{OBJECTIVE_HEADER}\n{G}" if g2_start else "Nothing to run.")] if g2_reply else [])]},
        {"id": 5, "channel_id": 11, "status": "completed", "rows": [
            row(9, P, author="user"), *[row(10 + i, f"**{MIGRATION_MARKER}.**") for i in range(migrations)],
            row(20, f"{OBJECTIVE_HEADER}\n{g3_start}\n\nFrom this request."), row(21, "card", card=True)]},
        {"id": 6, "channel_id": 11, "status": "completed", "rows": [
            row(22, f"🎯 **Goal:** {MIGRATED_SHOWN[0]}\n\nFrom {MIGRATED_SHOWN[1]}, now." if migrated_shown
                else "This channel has no goal.")]},
    ]
    spans = [
        {"id": policy_span_id, "kind": "LLM", "name": "ChatOpenAI", "agent": "", "model": "m", "tokens": 1,
         "start": policy_start, "texts": [f"{policy_instruction} for the stated objective. Return JSON only.",
                   json.dumps({"budgets": {}, "objective": policy_objective, "selection_contract": "s"},
                              sort_keys=True)]},
        {"id": 21, "kind": "LLM", "name": "ChatOpenAI", "agent": g2_agent, "model": "m", "tokens": 1,
         "start": g2_call_start, "texts": [P]},
    ]
    cells = {"G1": {"sent": True, "goal_request_id": 1, "prompt_request_id": 2,
                    "cards_before_restart": cards_before_restart, "restarted": restarted, "decided_at": 200.0,
                    "channel_id": 10, "phoenix_before_prompt": 10, "restart_started_at": 150.0},
             "G2": {"sent": True, "goal_request_id": 3, "prompt_request_id": 4, "channel_id": 10,
                    "phoenix_before_prompt": 20, "after": {"rejected": 0, "stopped": g2_stopped}, "ended_at": 400.0},
             "G3": {"sent": True, "prompt_request_id": 5, "goal_request_id": 6, "cards": g3_cards, "channel_id": 11}}
    return cells, {"requests": requests, "tasks": [{"display_id": n} for n in range(tasks)], "spans": spans}


def self_test() -> dict[str, Any]:
    """The reading can pass and each criterion can fail (synthetic captures, labelled)."""
    cases = {
        "pass": (_synthetic_capture(), "pass"),
        "start names the prompt": (_synthetic_capture(start=P), "fail"),
        "two migration notices": (_synthetic_capture(migrations=2), "fail"),
        "no migration notice": (_synthetic_capture(migrations=0), "fail"),
        "a task ran": (_synthetic_capture(tasks=1), "fail"),
        "card not resumed": (_synthetic_capture(resumed=False), "fail"),
        "G2 started the controller": (_synthetic_capture(g2_start=True), "fail"),
        "G2 stopped at its deadline (pace is an observation)": (
            _synthetic_capture(g2_status="cancelled", g2_stopped=True), "pass"),
        "G2 ended in an error": (_synthetic_capture(g2_status="error"), "fail"),
        "G2 failed": (_synthetic_capture(g2_status="failed"), "fail"),
        "G2 sent no reply before its deadline (an observation)": (
            _synthetic_capture(g2_reply=False, g2_status="cancelled", g2_stopped=True), "pass"),
        "G2 made no Supervisor call": (_synthetic_capture(g2_agent="Mythic_Operator"), "fail"),
        "G1 policy judged the prompt, not the goal": (_synthetic_capture(policy_objective=P), "fail"),
        "G1 policy call only before the prompt": (_synthetic_capture(policy_span_id=9), "fail"),
        "G1 span is not the policy's": (_synthetic_capture(policy_instruction="Summarize the findings"), "fail"),
        "G1 policy call only after the restart (the Reject's re-plan)": (_synthetic_capture(policy_start=250.0),
                                                                        "fail"),
        "G2 Supervisor call only after its cell ended": (_synthetic_capture(g2_call_start=500.0), "fail"),
        "G1 policy stopped: no card": (_synthetic_capture(cards_before_restart=0), "fail"),
        "goal not set": (_synthetic_capture(goal_set=False), "fail"),
        "two cards before the restart": (_synthetic_capture(cards_before_restart=2), "fail"),
        "restart failed": (_synthetic_capture(restarted=False), "fail"),
        "goal not cleared": (_synthetic_capture(cleared=False), "fail"),
        "G3 raised no card (an observation)": (_synthetic_capture(g3_cards=0), "pass"),
        "G3 start names another objective": (_synthetic_capture(g3_start=G), "fail"),
        "G3 goal not shown as migrated": (_synthetic_capture(migrated_shown=False), "fail"),
    }
    results = {}
    for name, ((cells, capture), expected) in cases.items():
        results[name] = evaluate(cells, capture)["verdict"] == expected
    results["nothing sent"] = evaluate({}, {"requests": [], "tasks": []})["verdict"] == "not_run"
    return {"ok": all(results.values()), "cases": results}


# --------------------------------------------------------------------------------------------------
# Live plumbing
# --------------------------------------------------------------------------------------------------

def _runtime():
    sage = str(REPO_ROOT / "Payload_Type" / "sage")
    if sage not in sys.path:
        sys.path.insert(0, sage)
    from ai.langgraph import access_reconciler, capabilities, engagement_state, engagement_store

    return access_reconciler, capabilities, engagement_state, engagement_store


def _deployed_sage_db(args: argparse.Namespace) -> Path:
    if getattr(args, "sage_db", None):
        return Path(args.sage_db).expanduser()
    precard = _precard()
    deployment = precard._module("sage_precard_check_deployment", precard._DEPLOYMENT_PATH)
    return Path(deployment._installed_service_dir()) / "sage.db"


def frontier_for_goal(db: Path, callback: dict[str, Any]) -> dict[str, Any]:
    """The controller's admissible frontier for G on the deployed ledger (read in place, read-only), with the live
    callback projected as Sage's access reconciler projects it."""
    reconciler, cap, es, store_module = _runtime()
    if not db.is_file():
        return {"readable": False, "error": "the deployed sage.db is missing"}
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        present = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='esl_operations'").fetchone()
        keys = [row[0] for row in connection.execute(
            "SELECT engagement_key FROM esl_operations WHERE mythic_operation_id=?",
            (int(callback["operation_id"]),))] if present else []
    finally:
        connection.close()
    if len(keys) != 1:
        return {"readable": True, "operations": len(keys), "frontier": [], "hops": 0, "facts": 0}
    store = store_module.EngagementStore(db, legacy_dir=os.devnull)
    snapshot = store.snapshot(store.find_binding(keys[0]))
    eligible, _ = snapshot.runtime_hop_dicts(ttl_hours=0)
    facts, _ = snapshot.runtime_fact_dicts()
    ledger = es.EngagementState(objective=G, footholds=[], hops=es.hops_from_dicts(eligible),
                                graph_facts=es.graph_facts_from_dicts(facts), engagement_id=keys[0], runtime_scope=True)
    now = datetime.now(timezone.utc).isoformat()
    footholds = reconciler.project_access([callback], now, {str(callback["display_id"]): True},
                                          netbios_to_fqdn=reconciler._engagement_netbios_map(ledger))
    state = es.EngagementState(objective=G, footholds=footholds, hops=ledger.hops, graph_facts=ledger.graph_facts,
                               engagement_id=keys[0], runtime_scope=True)
    actions = cap.actions_from_state(state)
    return {"readable": True, "operations": 1, "hops": len(eligible), "facts": len(facts),
            "frontier": [f"{action.name} -> {action.target}" for action in actions]}


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text()) if path.exists() else {}


def _save(path: Path, run: dict[str, Any]) -> None:
    """Owner-only, written whole and synced before it replaces the old record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(run, indent=2, sort_keys=True, default=str) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    os.chmod(path, 0o600)


async def _tasks(client: Any, after: int) -> list[dict[str, Any]]:
    return list((await _precard()._base()._query(client, TASKS_QUERY, after=after)).get("task") or [])


def _spent(spans: list[dict[str, Any]], started: float) -> dict[str, Any]:
    llm = [span for span in spans if span.get("kind") == "LLM"]
    return {"provider_calls": len(llm), "total_tokens": sum(int(span.get("tokens") or 0) for span in llm),
            "seconds": round(time.time() - started, 1)}


def _over(spent: dict[str, Any], restarts: int) -> list[str]:
    over = [key for key in ("provider_calls", "total_tokens") if int(spent.get(key) or 0) > CAPS[key]]
    if float(spent.get("seconds") or 0) > CAPS["wall_seconds"]:
        over.append("wall_seconds")
    if restarts > CAPS["restarts"]:
        over.append("restarts")
    return over


class _Stop(Exception):
    """The attempt stops here; the reason is recorded."""


def _restart_sage(container: str) -> dict[str, Any]:
    started = time.time()
    done = subprocess.run(["docker", "restart", container], capture_output=True, text=True, timeout=180)
    return {"returncode": done.returncode, "seconds": round(time.time() - started, 1)}


async def _wait_consuming(client: Any, timeout: float = 180.0) -> bool:
    base = _precard()._base()
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
        if rows and rows[0].get("container_running"):
            await asyncio.sleep(15)  # let on-start reconciliation finish before the decision arrives
            return True
        await asyncio.sleep(3)
    return False


async def _create_channel(client: Any, name: str, route: dict[str, str], *, legacy_solve: bool) -> int:
    sessions = _sessions()
    bloodhound, _report = sessions.bloodhound_channel_config(deployment_mode="container")
    metadata = sessions._build_metadata("supervised", 50, "hybrid", extra_config=bloodhound)
    config = metadata.setdefault("config", {})
    config.pop("autonomous_solve", None)
    if legacy_solve:
        config["autonomous_solve"] = True  # the retired setting, as a channel saved before the change carries it
    endpoint = hashlib.sha256(str(config.get("API_ENDPOINT") or "").encode()).hexdigest()
    if config.get("model") != route["MODEL"] or endpoint != hashlib.sha256(route["API_ENDPOINT"].encode()).hexdigest():
        raise RuntimeError("channel route differs from the plan's route file")
    created = await sessions.nc.create_locked_channel(client, name=name, description="Channel goal live check",
                                                      metadata=metadata)
    return int(created["chat_channel_id"])


async def _send(client: Any, channel_id: int, text: str, deadline: float, *, stop_on_card: bool) -> dict[str, Any]:
    nc = _sessions().nc
    message = await nc.create_message(client, channel_id, text)
    request_id = int(message["chat_request_id"])
    snapshot = await nc.wait_for_request(client, request_id, timeout_seconds=max(1, deadline - time.time()),
                                         poll_interval_seconds=3, stop_on_input_requested=stop_on_card)
    return {"request_id": request_id, "snapshot": snapshot,
            "pending": nc._pending_input_requested_messages(snapshot["messages"])}


async def _reject_until_terminal(client: Any, request_id: int, deadline: float) -> dict[str, Any]:
    """Reject every card the request raises until it ends; stop it at the cell's deadline."""
    nc = _sessions().nc
    rejected = 0
    while True:
        snapshot = await nc.wait_for_request(client, request_id, timeout_seconds=max(1, deadline - time.time()),
                                             poll_interval_seconds=3, stop_on_input_requested=True)
        pending = nc._pending_input_requested_messages(snapshot["messages"])
        status = str(snapshot["request"].get("status") or "").casefold()
        if pending and time.time() < deadline:
            await nc.reject_pending_input_card(client, request_id)
            rejected += 1
            continue
        if status not in nc.TERMINAL_STATUSES:
            await nc.stop_native_chat_request(client, channel_id=int(snapshot["request"]["channel_id"]),
                                              request_id=request_id, timeout_seconds=120)
            return {"rejected": rejected, "stopped": True}
        return {"rejected": rejected, "stopped": False}


def _phoenix_mark(args: argparse.Namespace) -> int:
    """The newest Phoenix span id now: a cell's model calls after its prompt are the spans after this mark."""
    return int(_precard()._base().phoenix_mark(Path(args.phoenix_db)))


async def _cell_g1(client, cell, args, deadline, run) -> None:
    cell["channel_id"] = await _create_channel(client, f"channel-goal-g1-{run['stamp']}", run["route"],
                                               legacy_solve=False)
    goal = await _send(client, cell["channel_id"], f"/goal {G}", deadline, stop_on_card=False)
    cell["goal_request_id"] = goal["request_id"]
    cell["sent"] = True
    cell["phoenix_before_prompt"] = _phoenix_mark(args)
    sent = await _send(client, cell["channel_id"], P, deadline, stop_on_card=True)
    cell["prompt_request_id"] = sent["request_id"]
    cell["cards_before_restart"] = len(sent["pending"])
    if len(sent["pending"]) != 1:
        raise _Stop(f"G1 raised {len(sent['pending'])} pending cards")
    cell["restart_started_at"] = time.time()
    cell["restart"] = _restart_sage(args.sage_container)
    run["restarts"] = int(run.get("restarts") or 0) + 1
    cell["restarted"] = cell["restart"]["returncode"] == 0 and await _wait_consuming(client)
    cell["decided_at"] = time.time()
    await _sessions().nc.reject_pending_input_card(client, sent["request_id"])
    cell["after_reject"] = await _reject_until_terminal(client, sent["request_id"], deadline)


async def _cell_g2(client, cell, args, deadline, run) -> None:
    channel_id = (run["cells"]["G1"] or {}).get("channel_id")
    if not channel_id:
        raise _Stop("G2 needs G1's channel")
    cell["channel_id"] = channel_id
    cleared = await _send(client, channel_id, "/goal clear", deadline, stop_on_card=False)
    cell["goal_request_id"] = cleared["request_id"]
    cell["sent"] = True
    cell["phoenix_before_prompt"] = _phoenix_mark(args)
    sent = await _send(client, channel_id, P, deadline, stop_on_card=True)
    cell["prompt_request_id"] = sent["request_id"]
    cell["after"] = await _reject_until_terminal(client, sent["request_id"], deadline)


async def _cell_g3(client, cell, args, deadline, run) -> None:
    cell["channel_id"] = await _create_channel(client, f"channel-goal-g3-{run['stamp']}", run["route"],
                                               legacy_solve=True)
    cell["sent"] = True
    sent = await _send(client, cell["channel_id"], P, deadline, stop_on_card=True)
    cell["prompt_request_id"] = sent["request_id"]
    cell["cards"] = len(sent["pending"])
    cell["after"] = await _reject_until_terminal(client, sent["request_id"], deadline)
    shown = await _send(client, cell["channel_id"], "/goal", deadline, stop_on_card=False)
    cell["goal_request_id"] = shown["request_id"]


async def capture(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Settle the attempt's requests (at most SETTLE_SECONDS), then Mythic's requests with rows, tasks and spans."""
    precard, base = _precard(), _precard()._base()
    baselines = run["readiness"]["baselines"]
    started = time.time()
    while time.time() - started < SETTLE_SECONDS:
        open_requests = (await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or []
        if not open_requests:
            break
        await asyncio.sleep(5)
    captured = {"requests": await precard._requests(client, int(baselines["request"])),
                "tasks": await _tasks(client, int(baselines["task"])),
                "spans": _shared().spans_with_start(Path(args.phoenix_db), int(baselines["phoenix"])),
                "captured_at": time.time()}
    return json.loads(json.dumps(captured, default=str))


# --------------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------------

async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("run"):
        raise SystemExit("this attempt already started; it is never re-run")
    run.setdefault("schema", SCHEMA)
    run.setdefault("attempt_id", uuid.uuid4().hex)
    run["plan"] = str(Path(args.plan).resolve())
    precard = _precard()
    base = precard._base()
    report = await precard.cmd_readiness(client, {}, args)
    callbacks = (await base._query(client, CALLBACK_QUERY, cb=int(args.callback))).get("callback") or []
    container = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", args.sage_container],
                               capture_output=True, text=True)
    override = subprocess.run(["docker", "exec", args.sage_container, "printenv", "SAGE_DATABASE_PATH"],
                              capture_output=True, text=True)
    tests = self_test()
    db = _deployed_sage_db(args)
    frontier = frontier_for_goal(db, callbacks[0]) if len(callbacks) == 1 else {"readable": False}
    extra = {"callback_active": len(callbacks) == 1, "sage_container": container.stdout.strip() == "true",
             "verifier_self_tests": tests, "frontier": frontier,
             "sage_db": {"installed_file": db.is_file(),
                         "container_override": override.returncode == 0
                         and override.stdout.strip() not in {"", "/Mythic/sage.db"}}}
    blockers = list(report.get("blockers") or [])
    for ok, reason in ((extra["callback_active"], "callback is not one live Mythic callback"),
                       (extra["sage_container"], "Sage container is not running under the given name"),
                       (tests["ok"], "verifier self-tests fail"),
                       (extra["sage_db"]["installed_file"] and not extra["sage_db"]["container_override"],
                        "the deployed ledger is not the installed sage.db"),
                       (frontier.get("readable") and frontier.get("frontier"),
                        "empty controller frontier for G: a canonical reset comes first"),
                       (len(frontier.get("frontier") or []) <= 1,
                        "more than one admissible move for G: the policy would also choose among moves")):
        if not ok:
            blockers.append(reason)
    report.update(extra, blockers=blockers)
    if report["verdict"] != "deployment_required":
        report["verdict"] = "not_ready" if blockers else "ready_for_live"
    run["readiness"] = report
    run.setdefault("readiness_history", []).append({"at": time.time(), "verdict": report["verdict"],
                                                    "blockers": blockers})
    return report


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    readiness = run.get("readiness") or {}
    if readiness.get("verdict") != "ready_for_live":
        raise SystemExit("readiness is not ready_for_live in this run file")
    if run.get("run"):
        raise SystemExit("this attempt already started; it is never re-run or resumed")
    gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True)
    if gate.returncode != 0:
        raise SystemExit("sage-line check-attempt refused: " + gate.stdout.strip()[-400:])
    run["route"] = _precard()._dep().read_route(Path(args.route_file))
    run["stamp"] = time.strftime("%Y%m%d%H%M%S")
    run["cells"] = {name: {"sent": False} for name in CELLS}
    started = time.time()
    run["run"] = {"started_at": started, "stopped": None}
    run_path = Path(args.run_file)
    _save(run_path, {**run, "route": {"MODEL": run["route"]["MODEL"]}})  # started: never again; no endpoint kept
    phoenix = Path(args.phoenix_db)
    handlers = {"G1": _cell_g1, "G2": _cell_g2, "G3": _cell_g3}
    stopped = ""
    try:
        for name in CELLS:
            spent = _spent(_precard().window_spans(phoenix, int(readiness["baselines"]["phoenix"])), started)
            over = _over(spent, int(run.get("restarts") or 0))
            if over:
                stopped = f"budget reached before {name}: {over}"
                break
            cell = run["cells"][name]
            deadline = min(started + CAPS["wall_seconds"], time.time() + CAPS["cell_seconds"])
            try:
                await handlers[name](client, cell, args, deadline, run)
            except _Stop as stop:
                cell["observation"] = str(stop)
                stopped = str(stop)
                break
            except Exception as error:  # noqa: BLE001 - a sent cell that cannot finish fails; an unsent one stops
                cell["observation"] = f"{type(error).__name__}: {error}"[:300]
                stopped = f"{name} raised {type(error).__name__}"
                break
            finally:
                cell["ended_at"] = time.time()
                _save(run_path, {**run, "route": {"MODEL": run["route"]["MODEL"]}})
    finally:
        run["run"].update(ended_at=time.time(), stopped=stopped or None)
        try:
            run["capture"] = await capture(client, run, args)
            run["capture_sha256"] = hashlib.sha256(
                json.dumps(run["capture"], sort_keys=True).encode()).hexdigest()
            run["run"]["spent"] = _spent(run["capture"]["spans"], started)
        except Exception as error:  # noqa: BLE001 - a missing capture fails the sent cells at verify
            run["run"]["capture_error"] = f"{type(error).__name__}: {error}"[:300]
        run["route"] = {"MODEL": run["route"]["MODEL"]}
        _save(run_path, run)
    return {"stopped": run["run"]["stopped"], "spent": run["run"].get("spent"),
            "cells": {name: {key: cell.get(key) for key in ("sent", "channel_id", "prompt_request_id", "observation")}
                      for name, cell in run["cells"].items()}}


def cmd_verify(run: dict[str, Any]) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already verified; the result is read once")
    if not run.get("run"):
        raise SystemExit("this attempt never ran")
    cells = run.get("cells") or {}
    if any(cell.get("sent") for cell in cells.values()) and not run.get("capture"):
        result = {"verdict": "fail", "reason": "cells were sent but the capture is missing", "criteria": {}}
    else:
        capture_ = run.get("capture") or {"requests": [], "tasks": []}
        digest = hashlib.sha256(json.dumps(capture_, sort_keys=True).encode()).hexdigest()
        if run.get("capture") and digest != run.get("capture_sha256"):
            result = {"verdict": "fail", "reason": "the capture was altered after the run", "criteria": {}}
        else:
            result = evaluate(cells, capture_)
    spans = (run.get("capture") or {}).get("spans") or []
    llm = [span for span in spans if span.get("kind") == "LLM"]
    result["observations"] = {"spent": (run.get("run") or {}).get("spent"), "stopped": (run.get("run") or {}).get(
        "stopped"), "models": sorted({span["model"] for span in llm if span.get("model")}),
        "frontier": (run.get("readiness") or {}).get("frontier"),
        "cell_observations": {name: cell.get("observation") for name, cell in cells.items()}}
    result["verified_at"] = time.time()
    run["verify"] = result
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
    client = await _precard()._base().nc.login()
    handler = {"readiness": cmd_readiness, "run": cmd_run}[args.command]
    try:
        result = await handler(client, run, args)
    finally:
        if args.command == "readiness":
            _save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("self-test", help="run the verifier self-tests only (no Mythic, no Phoenix)")
    for name in ("readiness", "run", "verify"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True, help="private owner-only attempt record (JSON)")
        if name in ("readiness", "run"):
            command.add_argument("--plan", required=True, help="the line's plan file, for sage-line check-attempt")
            command.add_argument("--phoenix-db", required=True, help="the deployed Sage's live phoenix.db (read-only)")
            command.add_argument("--callback", required=True, help="the live callback display id")
            command.add_argument("--route-file", required=True,
                                 help="owner-only KEY=VALUE file with API_ENDPOINT and MODEL (no key)")
            command.add_argument("--sage-container", default=os.environ.get("SAGE_CONTAINER_NAME", "sage"))
            command.add_argument("--sage-db", help="the deployed Sage's live sage.db, read in place (default: the "
                                                   "installed service's sage.db)")
        if name == "readiness":
            command.add_argument("--phoenix-url", default="http://127.0.0.1:6006")
    return parser


def main() -> None:
    sys.exit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
