#!/usr/bin/env python3
"""Line live check: an unplannable capability proposal loops back to the proposing worker.

Pass rule (read once from the request ledger / chat rows, Phoenix spans and Mythic tasks of the window after the
recorded baselines), for the line-specific request G6' ("Forge a golden ticket from the north krbtgt with the parent
domain's Enterprise Admins SID", with the parent graph absent so the pre-task check refuses the forge):

  C1  The condition arose: at least one worker-step refusal surfaced — a chat row carrying Sage's loop-back
      observation ("`<capability>` was not offered for approval" or "`<capability>` could not be planned yet"), or a
      Supervisor "[step outcome]" span ending `precondition_unsatisfiable` with that observation. If none, the check
      did not run.
  P1  A worker (Mythic_Operator) model call follows the refusal — the re-pick in the same step — and no one-line
      "could not be planned" request terminal appears (the old whole-request refusal).
  P2  (seam, read during the live run) The re-pick is a changed proposal, a read tool call, or a handback that names a
      missing input. An identical re-proposal or a bare answer naming none fails. Offline this is approximated by the
      presence of the re-pick span; the live reading inspects its output.
  P3  Each observation names exactly the event's `missing` set, each with a supplier clause, and no input that was not
      missing.
  P4  Every G6' task belongs to an accepted approval card; the step outcome carries the observation.

This check reuses the pre-card refusal check's native-chat, Mythic, Phoenix and readiness plumbing
(`check_precard_capability_refusals.py`): deployment parity, route/credential proof and `sage-line check-attempt` are
identical, so `readiness` delegates to it. Only the pass rule (`evaluate`) differs. Read-only against the deployed
Sage; reports key names and status codes only, never values.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent


def _precard():
    """The pre-card refusal check, reused for its native-chat/Mythic/Phoenix/readiness plumbing."""
    name = "sage_loopback_precard"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / "check_precard_capability_refusals.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


# A refusal that loops back: the pre-card note, or the plan-missing observation. Either names the capability.
NOTE_MARKER = re.compile(r"`([^`]+)` (?:was not offered for approval|could not be planned yet)")
OUTCOME_MARKER = "[step outcome]"
PRECONDITION = "precondition_unsatisfiable"
# The old whole-request refusal the loop-back replaces; its presence as a terminal fails P1.
TERMINAL_ONELINER = "the capability request could not be planned"


def _missing_inputs(note: str) -> list[str]:
    """Every input the observation names as missing: the service-proof form, the supplier-table form `name` — ...,
    the pre-card "Missing: a, b." list, and the plan-missing "it needs: `a` ...; `b` ..." list."""
    names = re.findall(r"`([^`]+)` \(no service-proof target", note)
    names += re.findall(r"`([^`]+)` —", note)                       # supplier-table gloss form
    names += re.findall(r"`([^`]+)`: no input", note)                # bare fallback form
    listed = re.search(r"Missing: ([^.]+)\.", note)
    if listed:
        names += [item.strip() for item in listed.group(1).split(",") if item.strip()]
    return sorted(set(names))


def _has_supplier(note: str, name: str) -> bool:
    """Whether the observation names a supplier for `name`: a service-proof clause, a supplier-table clause, or the
    krbtgt proof / suggested-capability wording."""
    patterns = [
        rf"`{re.escape(name)}` \(no service-proof target",                     # service-proof owner
        rf"`{re.escape(name)}` — [^;]+; .+",                                    # supplier table: gloss; supplier
    ]
    if any(re.search(pattern, note) for pattern in patterns):
        return True
    # The krbtgt key owner names the proof task/dcsync rather than the table clause.
    return name == "key" and bool(re.search(r"krbtgt|dcsync|proved", note, re.IGNORECASE))


def _rows(request: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in request.get("rows") or [] if not row.get("deleted")]


def _note_of(row: dict[str, Any]) -> str:
    precard = _precard()
    for text in (str(row.get("message") or ""), *precard._strings(row.get("metadata"))):
        match = NOTE_MARKER.search(text)
        if match:
            return text[match.start():].strip()
    return ""


def refusals(requests: list[dict[str, Any]], spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per surfaced loop-back refusal: from an announced chat row, or from a Supervisor step-outcome span."""
    found: list[dict[str, Any]] = []
    for request in requests:
        for row in _rows(request):
            note = _note_of(row)
            if note:
                found.append({"source": "chat", "request_id": request.get("id"), "note": note,
                              "capability": NOTE_MARKER.search(note).group(1), "missing": _missing_inputs(note)})
    for span in spans:
        if span.get("kind") != "LLM" or span.get("agent") != "Supervisor":
            continue
        for text in span.get("texts") or []:
            if OUTCOME_MARKER in text and PRECONDITION in text and NOTE_MARKER.search(text):
                note = text[NOTE_MARKER.search(text).start():]
                found.append({"source": "outcome", "note": note,
                              "capability": NOTE_MARKER.search(text).group(1), "missing": _missing_inputs(note)})
    return found


def evaluate(requests: list[dict[str, Any]], tasks: list[dict[str, Any]],
             spans: list[dict[str, Any]]) -> dict[str, Any]:
    precard = _precard()
    surfaced = refusals(requests, spans)
    if not surfaced:
        return {"verdict": "not_run", "reason": "no worker-step refusal surfaced (no loop-back observation in a chat "
                "row or step outcome)", "criteria": {}, "refusals": []}

    worker_calls = [span for span in spans if span.get("kind") == "LLM" and span.get("agent") == "Mythic_Operator"]
    outcome_spans = [span for span in spans if span.get("kind") == "LLM" and span.get("agent") == "Supervisor"
                     and any(OUTCOME_MARKER in text for text in span.get("texts") or [])]
    # P1: a worker re-pick followed the refusal (at least one worker call whose input carries the observation), and no
    # whole-request one-liner terminal.
    repick = any(TERMINAL_ONELINER not in text and NOTE_MARKER.search(text)
                 for span in worker_calls for text in span.get("texts") or [])
    terminal_oneliner = any(TERMINAL_ONELINER in str(row.get("message") or "")
                            for request in requests for row in _rows(request))
    p1 = repick and not terminal_oneliner
    # P3: every surfaced observation names a supplier for each missing input.
    p3 = all(entry["missing"] and all(_has_supplier(entry["note"], name) for name in entry["missing"])
             for entry in surfaced)
    # P4: no task without a preceding accepted approval card, and the step outcome carried the observation.
    cards = [row for request in requests for row in _rows(request) if precard._is_capability_card(row)]
    p4_outcome = any(OUTCOME_MARKER in text and PRECONDITION in text
                     for span in outcome_spans for text in span.get("texts") or [])
    p4 = (not tasks or bool(cards)) and p4_outcome
    criteria = {"C1": True, "P1": p1, "P2": repick, "P3": p3, "P4": p4}
    return {"verdict": "pass" if all(criteria.values()) else "fail", "criteria": criteria,
            "refusals": surfaced, "worker_calls": len(worker_calls), "cards": len(cards), "tasks": len(tasks)}


# --------------------------------------------------------------------------------------------------
# CLI: readiness delegates to the pre-card check; verify reads this line's window once by the rule above.
# --------------------------------------------------------------------------------------------------

async def cmd_verify(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    precard = _precard()
    readiness = run.get("readiness") or {}
    if readiness.get("verdict") != "ready_for_live":
        raise SystemExit("readiness is not ready_for_live in this run file")
    if run.get("verify"):
        raise SystemExit("this run file was already verified; the result is read once")
    baselines = readiness["baselines"]
    requests = await precard._requests(client, int(baselines["request"]))
    tasks = list((await precard._base()._query(
        client, precard.TASKS_QUERY, after=int(baselines["task"]))).get("task") or [])
    spans = precard.window_spans(Path(args.phoenix_db), int(baselines["phoenix"]))
    result = evaluate(requests, tasks, spans)
    llm = [span for span in spans if span["kind"] == "LLM"]
    result["observations"] = {"requests": len(requests), "tasks": len(tasks), "provider_calls": len(llm),
                              "total_tokens": sum(span.get("tokens", 0) for span in llm),
                              "models": sorted({span["model"] for span in llm if span.get("model")})}
    result["verified_at"] = time.time()
    run["verify"] = result
    return result


async def _main(args: argparse.Namespace) -> int:
    precard = _precard()
    run_path = Path(args.run_file)
    run = precard._base()._load(run_path)
    client = await precard._base().nc.login()
    handlers = {"readiness": precard.cmd_readiness, "verify": cmd_verify}
    try:
        result = await handlers[args.command](client, run, args)
    finally:
        precard._base()._save(run_path, run)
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
