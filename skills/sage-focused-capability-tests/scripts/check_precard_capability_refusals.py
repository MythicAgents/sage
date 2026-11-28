#!/usr/bin/env python3
"""Live check: a supervised catalog capability the executor would refuse never reaches its approval card.

This line's live check is a clean supervised GOAD run (its own protocol, unchanged; the condition arises in G6) with
this branch deployed in the Sage container. This script does not drive that run; it fixes the window before it and
reads the result once after it. One run file (JSON, owner-only) carries both stages.

  readiness --run-file F --route-file R --phoenix-db P --plan PLAN [--phoenix-url U]
      Read-only, immediately before the run. `sage-line check-attempt PLAN` must pass; deployment parity with this
      branch (container mode); Sage consuming; no open chat requests; Phoenix readable and healthy; this line's
      offline tests pass; every query `verify` makes parses against this Mythic. The route credential, by name and
      status only: exactly one active provider block in the installed .env.local, a keyed verified-TLS GET /models
      from inside the container that lists the route's model, no shadowing API_KEY user secret. Records the window's
      baselines: the newest chat request id, the newest Mythic task and the newest Phoenix span. Verdict:
      ready_for_live, deployment_required or not_ready. Re-running replaces the baselines.
  verify --run-file F --phoenix-db P
      Applies the pass rule below once to every chat request after the readiness baseline, reading Mythic's rows and
      Phoenix in place. Also records, as route evidence, whether any run channel sets API_KEY (by name only) and the
      models Phoenix saw.

Pass rule (frozen with the plan's live check; read once):
  C   The condition arose: at least one execute_capability proposal was removed before its card, shown by a Mythic
      chat row of a delegation whose text carries Sage's pre-card note ("[step-boundary] `<capability>` was not
      offered for approval"). With no such removal and no refusal after Accept (P1's rows), the check did not run:
      verdict not_run, and the line cannot land.
  P1  Across the whole window, zero accepted execute_capability calls end in a pre-task refusal: no Phoenix
      execute_capability TOOL span whose result has ok false, issued [] and verdict failed or blocked.
  P2  For each removal: no execute_capability approval card in that delegation; no Mythic task created between that
      delegation's first row and its last row; and a later Supervisor model call reads a `[step outcome]` line that
      carries the note and names every input the note names as missing.
Observations, not pass criteria: whether G6 reaches M8 and M9, what the Supervisor does after a removal,
re-proposals, model calls, tokens and wall time.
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS = REPO_ROOT / "skills" / "sage-focused-capability-tests" / "scripts"
_DEPLOYMENT_PATH = REPO_ROOT / "skills" / "sage-goad-reset" / "scripts" / "sage_deployment.py"

OFFLINE_TESTS = ("tests/test_precard_capability_refusals.py",)
NOTE_MARKER = re.compile(r"\[step-boundary\] `([^`]+)` was not offered for approval")
OUTCOME_MARKER = "[step outcome]"
MAX_REQUEST_QUERY = "query SagePrecardMaxRequest { chat_request(order_by: {id: desc}, limit: 1) { id } }"
REQUESTS_QUERY = """
query SagePrecardRequests($after: Int!) {
  chat_request(where: {id: {_gt: $after}}, order_by: {id: asc}) { id channel_id status }
}
"""
ROWS_QUERY = """
query SagePrecardRows($rid: Int!) {
  chat_message(where: {chat_request_id: {_eq: $rid}}, order_by: {id: asc}) {
    id author_type message metadata deleted created_at updated_at
  }
}
"""
TASKS_QUERY = """
query SagePrecardTasks($after: Int!) {
  task(where: {display_id: {_gt: $after}}, order_by: {display_id: asc}) { display_id command_name timestamp }
}
"""
CHANNEL_QUERY = "query SagePrecardChannel($id: Int!) { chat_channel_by_pk(id: $id) { id ai_metadata } }"


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _base():
    """Native-chat, Mythic and Phoenix helpers of the OpenAI Responses check."""
    return _module("sage_precard_check_base", _SCRIPTS / "check_openai_responses.py")


def _dep():
    """Route, credential and Phoenix health helpers of the dependency-advisories check."""
    return _module("sage_precard_check_dependency", _SCRIPTS / "check_dependency_advisories.py")


def _reasoning():
    return _module("sage_precard_check_reasoning", _SCRIPTS / "check_reasoning_tools.py")


def _json(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else (value or {})
    except ValueError:
        return {}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _when(value: Any) -> datetime | None:
    text = str(value or "").strip().replace("Z", "+00:00")
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------------------------------
# Phoenix (read-only, in place)
# --------------------------------------------------------------------------------------------------

def window_spans(db: Path, after: int) -> list[dict[str, Any]]:
    """Every LLM and TOOL span after `after`: agent, model, tokens, input texts (LLM), name and result (TOOL)."""
    with _base()._phoenix(db) as conn:
        rows = conn.execute(
            "SELECT id, span_kind, name, attributes, COALESCE(llm_token_count_prompt, 0), "
            "COALESCE(llm_token_count_completion, 0) FROM spans WHERE id > ? AND span_kind IN ('LLM', 'TOOL') "
            "ORDER BY id", (after,)).fetchall()
    spans = []
    for span_id, kind, name, attributes, prompt, completion in rows:
        attrs = _mapping(_json(attributes))
        entry = {"id": span_id, "kind": kind, "name": name,
                 "agent": str(_mapping(attrs.get("metadata")).get("lc_agent_name") or "")}
        if kind == "LLM":
            llm = _mapping(attrs.get("llm"))
            texts = []
            for item in llm.get("input_messages") or []:
                message = _mapping(_mapping(item).get("message"))
                if isinstance(message.get("content"), str):
                    texts.append(message["content"])
                for part in message.get("contents") or []:
                    text = _mapping(_mapping(part).get("message_content")).get("text")
                    if isinstance(text, str):
                        texts.append(text)
            entry.update(model=str(llm.get("model_name") or ""), tokens=int(prompt) + int(completion), texts=texts)
        else:
            # Tool outputs are not all objects: BloodHound MCP tools record a list of content parts, for example.
            data = _mapping(_mapping(_json(_mapping(attrs.get("output")).get("value"))).get("data"))
            entry.update(result=_json(data.get("content")))
        spans.append(entry)
    return spans


# --------------------------------------------------------------------------------------------------
# Pass rule (pure)
# --------------------------------------------------------------------------------------------------

def _row_text(row: dict[str, Any]) -> str:
    return f"{row.get('message') or ''}\n{json.dumps(row.get('metadata') or {}, default=str)}"


def _note(row: dict[str, Any]) -> str:
    """Sage's pre-card note as the row carries it (message text first, then any metadata string), or ''."""
    for text in (str(row.get("message") or ""), *_strings(row.get("metadata"))):
        match = NOTE_MARKER.search(text)
        if match:
            return text[match.start():].strip()
    return ""


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def missing_inputs(note: str) -> list[str]:
    """The inputs a pre-card note names as missing: `<name>` (no service-proof target ...), `<name>`: no input ...,
    and a trailing "Missing: a, b." list."""
    names = re.findall(r"`([^`]+)` \(no service-proof target", note) + re.findall(r"`([^`]+)`: no input", note)
    listed = re.search(r"Missing: ([^.]+)\.", note)
    if listed:
        names += [item.strip() for item in listed.group(1).split(",") if item.strip()]
    return sorted(set(names))


def removals(requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per delegation whose rows carry a pre-card note."""
    found: dict[tuple[int, str], dict[str, Any]] = {}
    for request in requests:
        rows = [row for row in request["rows"] if not row.get("deleted")]
        for row in rows:
            note = _note(row)
            if not note:
                continue
            delegation = str((row.get("metadata") or {}).get("delegation_id") or "")
            key = (int(request["id"]), delegation)
            entry = found.setdefault(key, {"request_id": request["id"], "delegation_id": delegation,
                                           "capability": NOTE_MARKER.search(note).group(1), "note": note,
                                           "missing": missing_inputs(note), "rows": []})
            entry["rows"].append(row["id"])
        for (request_id, delegation), entry in found.items():
            if request_id != int(request["id"]):
                continue
            mine = [row for row in rows if delegation and (row.get("metadata") or {}).get("delegation_id") == delegation]
            mine = mine or [row for row in rows if row["id"] in entry["rows"]]
            moments = [m for row in mine for m in (_when(row.get("created_at")), _when(row.get("updated_at"))) if m]
            entry["window"] = [min(moments).isoformat(), max(moments).isoformat()] if moments else []
            entry["cards"] = [row["id"] for row in mine if _is_capability_card(row)]
    return list(found.values())


def _is_capability_card(row: dict[str, Any]) -> bool:
    metadata = row.get("metadata") or {}
    snapshot = metadata.get("input_requested")
    return (metadata.get("special_type") == "input_requested" and isinstance(snapshot, dict)
            and (snapshot.get("data") or {}).get("tool_name") == "execute_capability")


def refused_after_accept(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for span in spans:
        result = span.get("result") if span["kind"] == "TOOL" and span["name"] == "execute_capability" else None
        if (isinstance(result, dict) and result.get("ok") is False and result.get("issued") == []
                and str(result.get("verdict") or "") in {"failed", "blocked"}):
            out.append({"span": span["id"], "capability": result.get("capability"), "verdict": result.get("verdict"),
                        "stopped_after": result.get("stopped_after"), "missing": result.get("missing")})
    return out


def evaluate(requests: list[dict[str, Any]], tasks: list[dict[str, Any]],
             spans: list[dict[str, Any]]) -> dict[str, Any]:
    removed = removals(requests)
    refused = refused_after_accept(spans)
    outcomes = [text for span in spans if span["kind"] == "LLM" and span["agent"] == "Supervisor"
                for text in span.get("texts") or [] if OUTCOME_MARKER in text]
    for entry in removed:
        start, end = (_when(entry["window"][0]), _when(entry["window"][1])) if entry.get("window") else (None, None)
        entry["tasks_in_window"] = [task["display_id"] for task in tasks
                                    if start and end and (moment := _when(task.get("timestamp")))
                                    and start <= moment <= end]
        core = entry["note"].removeprefix("[step-boundary] ")[:160]      # the outcome carries the bare note
        entry["outcome_read"] = any(core in text and all(name in text for name in entry["missing"])
                                    for text in outcomes)
        entry["passes"] = bool(entry.get("window") and not entry["cards"] and not entry["tasks_in_window"]
                               and entry["missing"] and entry["outcome_read"])
    if not removed and not refused:
        return {"verdict": "not_run", "reason": "no proposal was removed before its card and none was refused "
                "after Accept", "criteria": {}, "removals": [], "refused_after_accept": []}
    criteria = {"C": bool(removed), "P1": not refused, "P2": bool(removed) and all(e["passes"] for e in removed)}
    return {"verdict": "pass" if all(criteria.values()) else "fail", "criteria": criteria, "removals": removed,
            "refused_after_accept": refused}


# --------------------------------------------------------------------------------------------------
# Mythic
# --------------------------------------------------------------------------------------------------

async def _requests(client: Any, after: int) -> list[dict[str, Any]]:
    base = _base()
    out = []
    for request in (await base._query(client, REQUESTS_QUERY, after=after)).get("chat_request") or []:
        rows = (await base._query(client, ROWS_QUERY, rid=int(request["id"]))).get("chat_message") or []
        out.append({**request, "rows": [{**row, "metadata": _mapping(_json(row.get("metadata")))} for row in rows]})
    return out


async def _channel_route(client: Any, channel_ids: set[int]) -> list[dict[str, Any]]:
    out = []
    for channel_id in sorted(channel_ids):
        metadata = _json(((await _base()._query(client, CHANNEL_QUERY, id=channel_id)).get("chat_channel_by_pk")
                          or {}).get("ai_metadata"))
        config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
        out.append({"channel_id": channel_id, "model": config.get("model"), "mode": config.get("mode"),
                    "sets_api_key": bool(str(config.get("API_KEY") or config.get("api_key") or "").strip())})
    return out


async def _max_request(client: Any) -> int:
    rows = (await _base()._query(client, MAX_REQUEST_QUERY)).get("chat_request") or []
    return int(rows[0]["id"]) if rows else 0


async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base, dep, reasoning = _base(), _dep(), _reasoning()
    route = dep.read_route(Path(args.route_file))
    deployment = _module("sage_precard_check_deployment", _DEPLOYMENT_PATH)
    installed = Path(deployment._installed_service_dir())
    gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True)
    parity = reasoning._run_json([str(REPO_ROOT / ".venv/bin/python"), str(_DEPLOYMENT_PATH), "--mode", "container",
                                  "parity"])
    containers = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
    tests = subprocess.run([str(REPO_ROOT / ".venv/bin/python"), "-m", "pytest", "-q", *OFFLINE_TESTS],
                           capture_output=True, text=True, cwd=REPO_ROOT / "Payload_Type" / "sage")
    phoenix = Path(args.phoenix_db)
    baselines = {"request": await _max_request(client), "task": await base._max_task(client),
                 "phoenix": base.phoenix_mark(phoenix) if phoenix.is_file() else 0}
    queries_parse = True
    try:
        await base._query(client, REQUESTS_QUERY, after=baselines["request"])
        await base._query(client, ROWS_QUERY, rid=baselines["request"])
        await base._query(client, TASKS_QUERY, after=baselines["task"])
        window_spans(phoenix, baselines["phoenix"])
    except Exception as error:  # noqa: BLE001 - reported as a readiness blocker
        queries_parse = f"{type(error).__name__}: {error}"
    report = {
        "route": {"model": route["MODEL"], "endpoint": "from the route file (not recorded)"},
        "check_attempt": {"returncode": gate.returncode, "output": gate.stdout.strip()[-400:]},
        "parity": {"returncode": parity["returncode"], "ready": bool(parity["payload"].get("ready")),
                   "blockers": parity["payload"].get("blockers")},
        "sage_container_running": bool(containers and containers[0].get("container_running")),
        "open_requests": (await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or [],
        "phoenix_readable": phoenix.is_file(),
        "phoenix_health": dep.phoenix_health(args.phoenix_url),
        "queries_parse": queries_parse,
        "offline_tests": {"returncode": tests.returncode, "summary": tests.stdout.strip().splitlines()[-1:]},
        "credential_source": {
            "installed": dep.installed_credentials(installed, route["API_ENDPOINT"]),
            "container": dep._container_key_probe(route),
            "operator_secrets": await reasoning._operator_secret_names(client),
            "channel_config_sets_key": False,
        },
        "baselines": baselines,
    }
    blockers = []
    for ok, reason in ((gate.returncode == 0, "sage-line check-attempt refused"),
                       (report["sage_container_running"], "Sage container not consuming"),
                       (not report["open_requests"], "open chat requests"),
                       (report["phoenix_readable"] and report["phoenix_health"] == 200, "Phoenix unreadable or down"),
                       (queries_parse is True, "a verify query does not parse"),
                       (tests.returncode == 0, "this line's offline tests fail")):
        if not ok:
            blockers.append(reason)
    blockers.extend(dep.credential_blockers(report["credential_source"], route))
    verdict = "deployment_required" if not report["parity"]["ready"] else ("not_ready" if blockers else "ready_for_live")
    report["blockers"], report["verdict"] = blockers, verdict
    run.setdefault("readiness_history", []).append({"at": time.time(), "verdict": verdict, "blockers": blockers})
    run["readiness"] = report
    return report


async def cmd_verify(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    readiness = run.get("readiness") or {}
    if readiness.get("verdict") != "ready_for_live":
        raise SystemExit("readiness is not ready_for_live in this run file")
    if run.get("verify"):
        raise SystemExit("this run file was already verified; the result is read once")
    baselines = readiness["baselines"]
    requests = await _requests(client, int(baselines["request"]))
    tasks = list((await _base()._query(client, TASKS_QUERY, after=int(baselines["task"]))).get("task") or [])
    spans = window_spans(Path(args.phoenix_db), int(baselines["phoenix"]))
    result = evaluate(requests, tasks, spans)
    llm = [span for span in spans if span["kind"] == "LLM"]
    result["observations"] = {
        "requests": len(requests), "tasks": len(tasks), "provider_calls": len(llm),
        "total_tokens": sum(span["tokens"] for span in llm),
        "models": sorted({span["model"] for span in llm if span["model"]}),
        "channels": await _channel_route(client, {int(r["channel_id"]) for r in requests if r.get("channel_id")}),
    }
    result["verified_at"] = time.time()
    run["verify"] = result
    return result


async def _main(args: argparse.Namespace) -> int:
    run_path = Path(args.run_file)
    run = _base()._load(run_path)
    client = await _base().nc.login()
    handlers = {"readiness": cmd_readiness, "verify": cmd_verify}
    try:
        result = await handlers[args.command](client, run, args)
    finally:
        _base()._save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("readiness", "verify"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        command.add_argument("--phoenix-db", required=True,
                             help="the deployed Sage's live phoenix.db, read in place (read-only)")
        if name == "readiness":
            command.add_argument("--route-file", required=True,
                                 help="owner-only KEY=VALUE file with API_ENDPOINT and MODEL (no key)")
            command.add_argument("--plan", required=True, help="the line's plan file, for sage-line check-attempt")
            command.add_argument("--phoenix-url", default="http://127.0.0.1:6006")
    return parser


def main() -> None:
    sys.exit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
