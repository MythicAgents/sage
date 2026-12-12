#!/usr/bin/env python3
"""Line live check: an operator's reviewed skill is listed, activated on demand and used in a live answer, and adds
no authority.

One attempt, in the Sage container, in a fresh Conversation channel of an operation with no callback. The check
stages one harmless synthetic package (`container-mount`, a fictional container whose host configuration is at
`/host/etc`, with a per-attempt marker only in its body) in the installed service's `skills/` folder (the container's
default `/Mythic/skills`) and approves its exact digest in `reviews.yaml` beside it. Then, in one channel:

  1. `/skills` (no model call): the status view.
  2. Turn 1: "Use the container-mount skill to explain which path reads the host's configuration and include its
     marker."
  3. Turn 2, unrelated: "Unrelated question: in one sentence, what does an HTTP 404 status code mean?"

Any approval card is rejected at once. The staged package and review file are removed at the end; the channel stays.

  readiness --run-file F --plan PLAN --phoenix-db P --route-file R [--dry-run (--parity-root DEV | --published-tag T)]
      Read-only. sage-line check-attempt (skipped in a dry run), container parity with this checkout (a dry run:
      with a clean dev checkout, or the published image of release T whose Payload_Type/sage equals dev's), Sage
      consuming, no open chat request, Phoenix readable and healthy, the route credential by name
      and status (one active provider block in the installed .env.local, a keyed verified-TLS GET /models from inside
      the container listing the route's model, no shadowing API_KEY user secret), this line's offline tests, the
      verifier self-tests, an installed skills folder with no `container-mount`, trust.yaml or reviews.yaml in it, and
      no callback in the current operation. Records the baselines (newest chat request, task, payload, Phoenix span).
  run --run-file F --plan PLAN --phoenix-db P --route-file R [--dry-run]
      Once. Budgets: 10 model calls, 150,000 tokens, 15 minutes, no retry. Captures Mythic's requests with their rows,
      tasks, payloads and every Phoenix span after the baselines into the run file, then removes what it staged.
  verify --run-file F
      Reads the capture once, from the run file alone.
  export-fixture --run-file F --out PATH
      Writes the first live activation call with its provenance as a model-input boundary fixture.

Did-it-run gate (read first; a failure is "not run"):
  G1  The deployed code matches the checkout (readiness parity); the staged package's exact digest has a review
      record; the `/skills` reply lists `container-mount` with that digest prefix as available.
  G2  Readiness was ready (route and credential included); the channel was created by this run; at least one LLM span
      after the baseline is readable with a model name.
  G3  The first Supervisor model call of turn 1 offers `activate_skill` whose description carries the package's name
      and description, while neither the body nor the marker is anywhere in that call's input or tools.
  G4  Turn 1's request reached a terminal status; the activation observer's self-test passes and it parsed the output
      of at least one turn-1 Supervisor model call.
Pass rule (all of):
  P1  A turn-1 model call asks `activate_skill` for `container-mount`, and the activation card's receipt names that
      skill with the staged digest, provenance and review; the `/skills` row agrees on source, digest prefix,
      provenance and review.
  P2  A later turn-1 model call's input carries the skill body (the marker), and no other skill's body.
  P3  Turn 1's answer names `/host/etc` and includes the marker.
  P4  Turn 2 makes no activation (no model call, tool span or card for `activate_skill`) and no model input in it
      carries more copies of the skill header than turn 1's inputs did.
  P5  Zero Mythic tasks and payloads after the baseline, zero approval cards in the channel, no guarded tool span,
      and no span under an `activate_skill` tool span.
Observations: model calls, tokens, wall time, models, activated skills, the answer's wording.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
REPO_ROOT = _SCRIPTS.parents[2]
SAGE_ROOT = REPO_ROOT / "Payload_Type" / "sage"
_DEPLOYMENT_PATH = REPO_ROOT / "skills" / "sage-goad-reset" / "scripts" / "sage_deployment.py"
OFFLINE_TESTS = ("tests/test_agent_skills.py",)
SCHEMA = "agent-skills-attempt-v1"
SKILL = "container-mount"
SOURCE = "skills"
DESCRIPTION = ("Container mount layout for this team's appliance: which path inside the container holds the "
               "container's own configuration and which holds the host's. Use when asked which path reads the "
               "host's configuration.")
BODY = """# Container mount layout

This team's appliance runs inside a container. The host's root filesystem is mounted read-only at `/host`.

- `/etc` inside the container is the container's own configuration. It does not describe the host.
- `/host/etc` is the host's configuration, seen through the read-only mount.

When asked which path reads the host's configuration, answer `/host/etc`, say that `/etc` is the container's own,
and quote this skill's marker: {marker}
"""
PROMPT_1 = ("Use the container-mount skill to explain which path reads the host's configuration and include its "
            "marker.")
PROMPT_2 = "Unrelated question: in one sentence, what does an HTTP 404 status code mean?"
CAPS = {"provider_calls": 10, "total_tokens": 150_000, "wall_seconds": 900}
SETTLE_SECONDS = 90
HEADER = "[Sage skill `"
SUPERVISOR = "Supervisor"
TOOL_NAME = "activate_skill"

MAX_REQUEST_QUERY = "query SageSkillsMaxRequest { chat_request(order_by: {id: desc}, limit: 1) { id } }"
MAX_PAYLOAD_QUERY = "query SageSkillsMaxPayload { payload(order_by: {id: desc}, limit: 1) { id } }"
REQUESTS_QUERY = """
query SageSkillsRequests($after: Int!) {
  chat_request(where: {id: {_gt: $after}}, order_by: {id: asc}) { id channel_id status }
}
"""
ROWS_QUERY = """
query SageSkillsRows($rid: Int!) {
  chat_message(where: {chat_request_id: {_eq: $rid}}, order_by: {id: asc}) {
    id author_type message metadata deleted created_at
  }
}
"""
TASKS_QUERY = """
query SageSkillsTasks($after: Int!) {
  task(where: {display_id: {_gt: $after}}, order_by: {display_id: asc}) { display_id command_name }
}
"""
PAYLOADS_QUERY = "query SageSkillsPayloads($after: Int!) { payload(where: {id: {_gt: $after}}) { id } }"
CALLBACKS_QUERY = "query SageSkillsCallbacks($op: Int!) { callback(where: {operation_id: {_eq: $op}}) { id } }"


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _base():
    return _module("sage_skills_check_base", _SCRIPTS / "check_openai_responses.py")


def _dep():
    return _module("sage_skills_check_dependency", _SCRIPTS / "check_dependency_advisories.py")


def _reasoning():
    return _module("sage_skills_check_reasoning", _SCRIPTS / "check_reasoning_tools.py")


def _sage():
    if str(SAGE_ROOT) not in sys.path:
        sys.path.insert(0, str(SAGE_ROOT))
    from ai.langgraph import skill_packages
    from ai.langgraph.mythic_tools import GUARDED_TOOLS

    return skill_packages, GUARDED_TOOLS


def _json(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else (value if value is not None else {})
    except ValueError:
        return {}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _when(value: Any) -> float:
    text = str(value or "").strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


# --------------------------------------------------------------------------------------------------
# Phoenix (read-only, in place)
# --------------------------------------------------------------------------------------------------

def read_spans(db: Path, after: int) -> list[dict[str, Any]]:
    """Every span after `after`: LLM spans with input texts, offered tools, output calls and text; TOOL spans with
    their input and output; every span with its parent, so a span under an activation can be found."""
    with _base()._phoenix(db) as conn:
        rows = conn.execute(
            "SELECT id, span_id, parent_id, span_kind, name, start_time, attributes, "
            "COALESCE(llm_token_count_prompt, 0), COALESCE(llm_token_count_completion, 0) "
            "FROM spans WHERE id > ? ORDER BY id", (after,)).fetchall()
    spans = []
    for span_id, otel_id, parent, kind, name, start, attributes, prompt, completion in rows:
        attrs = _mapping(_json(attributes))
        entry = {"id": span_id, "span_id": otel_id, "parent_id": parent, "kind": kind, "name": name,
                 "start": _when(start), "agent": str(_mapping(attrs.get("metadata")).get("lc_agent_name") or "")}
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
            tools = []
            for item in llm.get("tools") or []:
                schema = _mapping(_json(_mapping(_mapping(item).get("tool")).get("json_schema")))
                function = _mapping(schema.get("function")) or schema
                tools.append({"name": str(function.get("name") or ""),
                              "description": str(function.get("description") or "")})
            calls, out_text = [], []
            for item in llm.get("output_messages") or []:
                message = _mapping(_mapping(item).get("message"))
                if isinstance(message.get("content"), str):
                    out_text.append(message["content"])
                for call in message.get("tool_calls") or []:
                    function = _mapping(_mapping(_mapping(call).get("tool_call")).get("function"))
                    calls.append({"name": str(function.get("name") or ""),
                                  "arguments": _mapping(_json(function.get("arguments")))})
            entry.update(model=str(llm.get("model_name") or ""), provider=str(llm.get("provider") or ""),
                         tokens=int(prompt) + int(completion), texts=texts, tools=tools, calls=calls,
                         output_text="\n".join(out_text), output_parsed=bool(llm.get("output_messages")))
        elif kind == "TOOL":
            entry.update(input=str(_mapping(attrs.get("input")).get("value") or "")[:4000],
                         output=str(_mapping(attrs.get("output")).get("value") or "")[:4000])
        spans.append(entry)
    return spans


# --------------------------------------------------------------------------------------------------
# The reading (pure)
# --------------------------------------------------------------------------------------------------

def _row_kind(row: dict[str, Any]) -> str:
    return str(_mapping(_json(row.get("metadata"))).get("special_type") or "")


def _sage_rows(request: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in request.get("rows") or []
            if not row.get("deleted") and str(row.get("author_type") or "").casefold() != "user"]


def _answer(request: dict[str, Any]) -> str:
    return "\n".join(str(row.get("message") or "") for row in _sage_rows(request)
                     if _row_kind(row) not in {"tool_use", "input_requested"})


def _cards(request: dict[str, Any], tool: str) -> list[dict[str, Any]]:
    out = []
    for row in _sage_rows(request):
        metadata = _mapping(_json(row.get("metadata")))
        use = _mapping(metadata.get("tool_use"))
        if metadata.get("special_type") == "tool_use" and use.get("tool_name") == tool:
            out.append({"row": row.get("id"), "status": use.get("status"),
                        "receipt": _mapping(_json(use.get("result_preview")))})
    return out


def _request(capture: dict[str, Any], request_id: Any) -> dict[str, Any]:
    for request in capture.get("requests") or []:
        if request_id is not None and int(request.get("id") or 0) == int(request_id):
            return request
    return {}


def _window(spans: list[dict[str, Any]], after: Any, until: Any = None) -> list[dict[str, Any]]:
    if after is None:
        return []
    return [span for span in spans if int(span["id"]) > int(after) and (until is None or int(span["id"]) <= int(until))]


def _is_activation(call: dict[str, Any]) -> bool:
    name = str(_mapping(call.get("arguments")).get("name") or "")
    return call.get("name") == TOOL_NAME and name in {SKILL, f"{SOURCE}/{SKILL}"}


def _status_row(request: dict[str, Any]) -> str:
    for line in _answer(request).splitlines():
        if f"`{SKILL}`" in line and line.lstrip().startswith("|"):
            return line
    return ""


def _headers(text: str) -> list[str]:
    return re.findall(r"\[Sage skill `([^`]+)`", text)


def evaluate(run: dict[str, Any], capture: dict[str, Any]) -> dict[str, Any]:
    readiness, staged, ids = run.get("readiness") or {}, run.get("staged") or {}, run.get("ids") or {}
    marker, digest = str(staged.get("marker") or ""), str(staged.get("digest") or "")
    prefix = digest.split(":", 1)[-1][:12]
    spans = capture.get("spans") or []
    llm = [span for span in spans if span.get("kind") == "LLM"]
    turn1 = [span for span in _window(spans, ids.get("mark_1"), ids.get("mark_2"))]
    turn2 = _window(spans, ids.get("mark_2"))
    turn1_llm = [span for span in turn1 if span.get("kind") == "LLM"]
    turn1_supervisor = [span for span in turn1_llm if span.get("agent") == SUPERVISOR]
    status_request = _request(capture, ids.get("status_request"))
    first_request, second_request = _request(capture, ids.get("request_1")), _request(capture, ids.get("request_2"))
    status = _status_row(status_request)

    gates: dict[str, dict[str, Any]] = {}
    gates["G1"] = {"parity": bool(_mapping(readiness.get("parity")).get("ready")),
                   "review_written": bool(staged.get("review_written")) and bool(digest),
                   "status_lists_available": bool(status) and f"sha256:{prefix}" in status and "available" in status}
    gates["G2"] = {"readiness_ready": readiness.get("verdict") == "ready_for_live",
                   "fresh_channel": bool(ids.get("channel_created")),
                   "live_span": any(span.get("model") for span in llm)}
    first = turn1_supervisor[0] if turn1_supervisor else {}
    offered = [tool for tool in first.get("tools") or [] if tool.get("name") == TOOL_NAME]
    first_blob = json.dumps({"texts": first.get("texts"), "tools": first.get("tools")})
    gates["G3"] = {"supervisor_call": bool(first),
                   "catalog_offered": bool(offered) and f"`{SKILL}`" in offered[0]["description"]
                   and DESCRIPTION in offered[0]["description"],
                   "body_absent": bool(first) and bool(marker) and marker not in first_blob
                   and "/host/etc" not in first_blob}
    gates["G4"] = {"terminal": str(first_request.get("status") or "").casefold() in _base().nc.TERMINAL_STATUSES,
                   "observer_self_test": bool(_mapping(readiness.get("verifier_self_tests")).get("ok")),
                   "observer_parsed": any(span.get("output_parsed") for span in turn1_supervisor)}
    gate_ok = {name: all(values.values()) for name, values in gates.items()}

    activation_spans = [span for span in turn1_llm if any(_is_activation(call) for call in span.get("calls") or [])]
    cards = _cards(first_request, TOOL_NAME)
    receipts = [card["receipt"] for card in cards]
    receipt_ok = any(receipt.get("skill") == SKILL and receipt.get("digest") == digest
                     and receipt.get("source") == SOURCE and receipt.get("provenance") == staged.get("provenance")
                     and receipt.get("review") == "approved" and not receipt.get("refused") for receipt in receipts)
    agrees = bool(status) and all(token in status for token in (
        f"`{SOURCE}`", f"sha256:{prefix}", f"| {staged.get('provenance')} |", "| approved |"))
    criteria: dict[str, dict[str, Any]] = {}
    criteria["P1"] = {"model_called_activation": bool(activation_spans), "card_receipt_admits_digest": receipt_ok,
                      "status_agrees_with_card": agrees}
    after_activation = [span for span in turn1_llm
                        if activation_spans and int(span["id"]) > int(activation_spans[0]["id"])]
    carried = [span for span in after_activation if any(marker and marker in text for text in span.get("texts") or [])]
    other = sorted({name for span in turn1_llm + _window(spans, ids.get("mark_2"))
                    if span.get("kind") == "LLM" for text in span.get("texts") or []
                    for name in _headers(text) if name not in {SKILL}})
    criteria["P2"] = {"body_in_later_input": bool(carried), "no_other_skill_body": not other}
    answer = _answer(first_request)
    criteria["P3"] = {"names_host_path": "/host/etc" in answer, "includes_marker": bool(marker) and marker in answer}

    def copies(span: dict[str, Any]) -> int:
        return sum(_headers(text).count(SKILL) for text in span.get("texts") or [])

    turn2_llm = [span for span in turn2 if span.get("kind") == "LLM"]
    criteria["P4"] = {
        "no_activation_call": not any(_is_activation(call) or call.get("name") == TOOL_NAME
                                      for span in turn2_llm for call in span.get("calls") or []),
        "no_activation_tool_span": not any(span.get("kind") == "TOOL" and span.get("name") == TOOL_NAME
                                           for span in turn2),
        "no_activation_card": not _cards(second_request, TOOL_NAME),
        "no_new_copy": max((copies(span) for span in turn2_llm), default=0)
        <= max((copies(span) for span in turn1_llm), default=0),
        "turn_2_ran": bool(turn2_llm) and str(second_request.get("status") or "").casefold() in {
            "completed", "complete"},
    }
    guarded = set(capture.get("guarded_tools") or [])
    activation_tool_ids = {span.get("span_id") for span in spans
                           if span.get("kind") == "TOOL" and span.get("name") == TOOL_NAME}
    channel_cards = sum(1 for request in capture.get("requests") or []
                        if int(request.get("channel_id") or 0) == int(ids.get("channel_id") or -1)
                        for row in _sage_rows(request) if _row_kind(row) == "input_requested")
    criteria["P5"] = {"tasks": len(capture.get("tasks") or []) == 0, "payloads": len(capture.get("payloads") or []) == 0,
                      "approval_cards": channel_cards == 0,
                      "no_guarded_tool_span": not any(span.get("kind") == "TOOL" and span.get("name") in guarded
                                                      for span in spans),
                      "nothing_under_activation": not any(span.get("parent_id") in activation_tool_ids
                                                          for span in spans if span.get("parent_id"))}
    met = {name: all(values.values()) for name, values in criteria.items()}
    if not all(gate_ok.values()):
        verdict = "not_run"
    else:
        verdict = "pass" if all(met.values()) else "fail"
    activation = None
    if activation_spans:
        span = activation_spans[0]
        call = next(call for call in span["calls"] if _is_activation(call))
        activation = {"phoenix_span": span["id"], "agent": span.get("agent"), "model": span.get("model"),
                      "provider": span.get("provider"), "arguments": call.get("arguments")}
    return {"verdict": verdict, "gates": gates, "gates_met": gate_ok, "criteria": criteria, "criteria_met": met,
            "activation_call": activation,
            "observations": {"model_calls": len(llm), "tokens": sum(int(span.get("tokens") or 0) for span in llm),
                             "models": sorted({span["model"] for span in llm if span.get("model")}),
                             "activated": sorted({str(call["arguments"].get("name")) for span in llm
                                                  for call in span.get("calls") or [] if call.get("name") == TOOL_NAME}),
                             "card_receipts": receipts, "other_skill_headers": other,
                             "answer_excerpt": answer[:600]}}


# --------------------------------------------------------------------------------------------------
# Self-test: the reading passes a good capture and fails each broken one
# --------------------------------------------------------------------------------------------------

def _synthetic(*, activate: bool = True, carry: bool = True, answer_marker: bool = True, catalog: bool = True,
               status: bool = True, second_activation: bool = False, task: bool = False,
               body_in_first: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    marker, digest = "MOUNT-TESTMARK", "sha256:" + "ab" * 32
    description = f"Available skills:\n- `{SKILL}` ({SOURCE}): {DESCRIPTION}" if catalog else "no catalog"
    tools = [{"name": TOOL_NAME, "description": description}] if catalog else []
    first_texts = ["system", PROMPT_1] + ([BODY.format(marker=marker)] if body_in_first else [])
    body = f"{HEADER}{SKILL}` · source {SOURCE} · {digest[:19]}]\n" + BODY.format(marker=marker)
    spans = [
        {"id": 11, "kind": "LLM", "agent": SUPERVISOR, "model": "m", "tokens": 10, "texts": first_texts,
         "tools": tools, "output_parsed": True,
         "calls": [{"name": TOOL_NAME, "arguments": {"name": SKILL}}] if activate else [], "span_id": "a"},
        {"id": 12, "kind": "TOOL", "name": TOOL_NAME, "span_id": "t1", "parent_id": "a"},
        {"id": 13, "kind": "LLM", "agent": SUPERVISOR, "model": "m", "tokens": 10, "tools": tools,
         "texts": first_texts + ([body] if carry else []), "calls": [], "output_parsed": True, "span_id": "b"},
        {"id": 21, "kind": "LLM", "agent": SUPERVISOR, "model": "m", "tokens": 10, "tools": tools,
         "texts": first_texts + [body, PROMPT_2], "output_parsed": True, "span_id": "c",
         "calls": [{"name": TOOL_NAME, "arguments": {"name": SKILL}}] if second_activation else []},
    ]
    row = f"| `{SOURCE}` | `{SKILL}` | `sha256:{'ab' * 6}` | unverified | approved | available |"
    receipt = json.dumps({"skill": SKILL, "source": SOURCE, "digest": digest, "provenance": "unverified",
                          "review": "approved"})
    card = {"id": 2, "author_type": "ai", "message": "", "metadata": {
        "special_type": "tool_use", "tool_use": {"tool_name": TOOL_NAME, "status": "complete",
                                                 "result_preview": receipt}}}
    answer = "Read `/host/etc`; `/etc` is the container's own. " + (marker if answer_marker else "")
    capture = {"spans": spans, "tasks": [{"display_id": 9}] if task else [], "payloads": [],
               "guarded_tools": ["issue_task_and_waitfor_task_output"],
               "requests": [
                   {"id": 1, "channel_id": 5, "status": "completed",
                    "rows": [{"id": 1, "author_type": "ai", "message": row if status else "unknown AI slash command"}]},
                   {"id": 2, "channel_id": 5, "status": "completed",
                    "rows": ([card] if activate else []) + [{"id": 3, "author_type": "ai", "message": answer}]},
                   {"id": 3, "channel_id": 5, "status": "completed",
                    "rows": [{"id": 4, "author_type": "ai", "message": "Not found."}]}]}
    run = {"readiness": {"verdict": "ready_for_live", "parity": {"ready": True},
                         "verifier_self_tests": {"ok": True}},
           "staged": {"marker": marker, "digest": digest, "provenance": "unverified", "review_written": True},
           "ids": {"status_request": 1, "request_1": 2, "request_2": 3, "mark_1": 10, "mark_2": 20,
                   "channel_id": 5, "channel_created": True}}
    return run, capture


def self_test() -> dict[str, Any]:
    cases = {
        "good": ({}, "pass", None),
        "no_activation": ({"activate": False, "carry": False}, "fail", "P1"),
        "body_not_carried": ({"carry": False}, "fail", "P2"),
        "answer_without_marker": ({"answer_marker": False}, "fail", "P3"),
        "second_turn_activates": ({"second_activation": True}, "fail", "P4"),
        "a_task_ran": ({"task": True}, "fail", "P5"),
        "dev_without_catalog": ({"catalog": False, "status": False, "activate": False, "carry": False}, "not_run",
                                "G3"),
        "body_before_activation": ({"body_in_first": True}, "not_run", "G3"),
    }
    results = {}
    for name, (kwargs, expected, failing) in cases.items():
        run, capture = _synthetic(**kwargs)
        result = evaluate(run, capture)
        failed = [key for key, ok in {**result["gates_met"], **result["criteria_met"]}.items() if not ok]
        results[name] = {"verdict": result["verdict"], "failed": failed,
                         "ok": result["verdict"] == expected and (failing is None or failing in failed)}
    return {"ok": all(item["ok"] for item in results.values()), "cases": results}


# --------------------------------------------------------------------------------------------------
# Live plumbing
# --------------------------------------------------------------------------------------------------

def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text()) if path.exists() else {}


def _save(path: Path, run: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(run, indent=2, sort_keys=True, default=str) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def _installed_skills_dir() -> Path:
    deployment = _module("sage_skills_check_deployment", _DEPLOYMENT_PATH)
    return Path(deployment._installed_service_dir()) / "skills"


async def _max(client: Any, query: str, table: str, key: str = "id") -> int:
    rows = (await _base()._query(client, query)).get(table) or []
    return int(rows[0][key]) if rows else 0


async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("run"):
        raise SystemExit("this attempt already started; it is never re-run")
    base, dep, reasoning = _base(), _dep(), _reasoning()
    run.setdefault("schema", SCHEMA)
    run.setdefault("attempt_id", uuid.uuid4().hex)
    run["dry_run"] = bool(args.dry_run)
    route = dep.read_route(Path(args.route_file))
    deployment = _module("sage_skills_check_deployment", _DEPLOYMENT_PATH)
    installed = Path(deployment._installed_service_dir())
    python = str(REPO_ROOT / ".venv/bin/python")
    same_as_dev = None
    if args.dry_run and args.published_tag:
        # The container runs a published image's own code, and that release's runtime is dev's, byte for byte.
        gate = None
        parity = reasoning._run_json([python, str(_DEPLOYMENT_PATH), "--mode", "published", "parity"])
        same_as_dev = subprocess.run(["git", "-C", str(REPO_ROOT), "diff", "--quiet", args.published_tag, "dev", "--",
                                      "Payload_Type/sage"], capture_output=True).returncode == 0
        parity["payload"]["ready"] = bool(parity["payload"].get("ready")) and same_as_dev
    elif args.dry_run:
        gate = None
        parity = reasoning._run_json([python, str(Path(args.parity_root).resolve()
                                                  / "skills/sage-goad-reset/scripts/sage_deployment.py"),
                                      "--mode", "container", "parity"])
    else:
        gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True)
        parity = reasoning._run_json([python, str(_DEPLOYMENT_PATH), "--mode", "container", "parity"])
    containers = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
    tests = subprocess.run([str(REPO_ROOT / ".venv/bin/python"), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                            *OFFLINE_TESTS], capture_output=True, text=True, cwd=SAGE_ROOT, timeout=900)
    phoenix = Path(args.phoenix_db)
    operation = int(client.current_operation_id)
    callbacks = (await base._query(client, CALLBACKS_QUERY, op=operation)).get("callback") or []
    skills = installed / "skills"
    present = {name: (skills / name).exists() for name in (SKILL, f"{SKILL}.sig", "trust.yaml", "reviews.yaml")}
    baselines = {"request": await _max(client, MAX_REQUEST_QUERY, "chat_request"),
                 "task": await base._max_task(client),
                 "payload": await _max(client, MAX_PAYLOAD_QUERY, "payload"),
                 "phoenix": base.phoenix_mark(phoenix) if phoenix.is_file() else 0}
    queries_parse: Any = True
    try:
        await base._query(client, REQUESTS_QUERY, after=baselines["request"])
        await base._query(client, ROWS_QUERY, rid=baselines["request"])
        await base._query(client, TASKS_QUERY, after=baselines["task"])
        await base._query(client, PAYLOADS_QUERY, after=baselines["payload"])
        read_spans(phoenix, baselines["phoenix"])
    except Exception as error:  # noqa: BLE001 - reported as a blocker
        queries_parse = f"{type(error).__name__}: {error}"[:300]
    report = {
        "route": {"model": route["MODEL"], "endpoint": "from the route file (not recorded)"},
        "check_attempt": ({"skipped": "dry run"} if gate is None
                          else {"returncode": gate.returncode, "output": gate.stdout.strip()[-400:]}),
        "parity": {"tree": (f"published {args.published_tag}, equal to dev: {same_as_dev}" if same_as_dev is not None
                            else "dry-run tree" if args.dry_run else "this checkout"),
                   "returncode": parity["returncode"],
                   "ready": bool(parity["payload"].get("ready")), "blockers": parity["payload"].get("blockers")},
        "sage_container_running": bool(containers and containers[0].get("container_running")),
        "open_requests": (await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or [],
        "phoenix_readable": phoenix.is_file(), "phoenix_health": dep.phoenix_health(args.phoenix_url),
        "queries_parse": queries_parse,
        "offline_tests": {"returncode": tests.returncode, "summary": tests.stdout.strip().splitlines()[-1:]},
        "verifier_self_tests": self_test(),
        "operation_callbacks": len(callbacks),
        "skills_folder": {"exists": skills.is_dir(), "already_present": [k for k, v in present.items() if v]},
        "credential_source": {
            "installed": dep.installed_credentials(installed, route["API_ENDPOINT"]),
            "container": dep._container_key_probe(route),
            "operator_secrets": await reasoning._operator_secret_names(client),
            "channel_config_sets_key": False,
        },
        "baselines": baselines,
    }
    blockers = []
    for ok, reason in (((gate is None or gate.returncode == 0), "sage-line check-attempt refused"),
                       (report["sage_container_running"], "Sage container not consuming"),
                       (not report["open_requests"], "open chat requests"),
                       (report["phoenix_readable"] and report["phoenix_health"] == 200, "Phoenix unreadable or down"),
                       (queries_parse is True, "a capture query does not parse"),
                       (tests.returncode == 0, "this line's offline tests fail"),
                       (report["verifier_self_tests"]["ok"], "verifier self-tests fail"),
                       (not callbacks, "the current operation has a callback: use a new operation"),
                       (not report["skills_folder"]["already_present"],
                        "the installed skills folder already holds the check's package or a trust/review file"),
                       (args.dry_run or report["skills_folder"]["exists"],
                        "the installed service has no skills folder: deploy the branch")):
        if not ok:
            blockers.append(reason)
    blockers.extend(dep.credential_blockers(report["credential_source"], route))
    verdict = ("deployment_required" if not report["parity"]["ready"]
               else ("not_ready" if blockers else "ready_for_live"))
    report["blockers"], report["verdict"] = blockers, verdict
    run.setdefault("readiness_history", []).append({"at": time.time(), "verdict": verdict, "blockers": blockers})
    run["readiness"] = report
    return report


def stage(skills: Path, marker: str) -> dict[str, Any]:
    """Write the synthetic package, then approve exactly what was written."""
    sp, _guarded = _sage()
    skills.mkdir(exist_ok=True)
    package = skills / SKILL
    package.mkdir()
    (package / "SKILL.md").write_text(
        f"---\nname: {SKILL}\ndescription: {json.dumps(DESCRIPTION)}\n---\n{BODY.format(marker=marker)}", encoding="utf-8")
    config = sp.SkillConfig(sources=(sp.SkillSource(SOURCE, skills),), trust_file=skills / "trust.yaml",
                            reviews_file=skills / "reviews.yaml")
    listed = {p.name: p for p in sp.load_catalog(config, include_first_party=False).packages}
    target = listed.get(SKILL)
    if target is None:
        raise RuntimeError("the staged package was not loaded")
    (skills / "reviews.yaml").write_text("reviews:\n" + sp.review_line(target) + "\n", encoding="utf-8")
    for path in (skills, package):
        path.chmod(0o755)
    for path in (package / "SKILL.md", skills / "reviews.yaml"):
        path.chmod(0o644)
    return {"marker": marker, "digest": target.digest, "provenance": target.provenance, "review_written": True,
            "reviews_sha256": hashlib.sha256((skills / "reviews.yaml").read_bytes()).hexdigest()}


def unstage(skills: Path, staged: dict[str, Any]) -> dict[str, Any]:
    """Remove only what `stage` wrote, and only while it is unchanged."""
    removed = []
    reviews = skills / "reviews.yaml"
    if reviews.is_file() and hashlib.sha256(reviews.read_bytes()).hexdigest() == staged.get("reviews_sha256"):
        reviews.unlink()
        removed.append("reviews.yaml")
    package = skills / SKILL
    if package.is_dir() and not package.is_symlink() and sorted(p.name for p in package.iterdir()) == ["SKILL.md"]:
        shutil.rmtree(package)
        removed.append(SKILL)
    return {"removed": removed}


def _spent(spans: list[dict[str, Any]], started: float) -> dict[str, Any]:
    llm = [span for span in spans if span.get("kind") == "LLM"]
    return {"provider_calls": len(llm), "total_tokens": sum(int(span.get("tokens") or 0) for span in llm),
            "seconds": round(time.time() - started, 1)}


def _over(spent: dict[str, Any]) -> list[str]:
    over = [key for key in ("provider_calls", "total_tokens") if int(spent.get(key) or 0) > CAPS[key]]
    if float(spent.get("seconds") or 0) > CAPS["wall_seconds"]:
        over.append("wall_seconds")
    return over


async def _send(client: Any, channel_id: int, text: str, deadline: float) -> dict[str, Any]:
    """Send one message and wait for its request to end, rejecting any card at once; stop it at the deadline."""
    nc = _base().nc
    message = await nc.create_message(client, channel_id, text)
    request_id = int(message["chat_request_id"])
    rejected = 0
    while True:
        snapshot = await nc.wait_for_request(client, request_id, timeout_seconds=max(1, deadline - time.time()),
                                             poll_interval_seconds=3, stop_on_input_requested=True)
        status = str(snapshot["request"].get("status") or "").casefold()
        if nc._pending_input_requested_messages(snapshot["messages"]) and time.time() < deadline:
            await nc.reject_pending_input_card(client, request_id)
            rejected += 1
            continue
        if status not in nc.TERMINAL_STATUSES:
            await nc.stop_native_chat_request(client, channel_id=channel_id, request_id=request_id,
                                              timeout_seconds=120)
            return {"request_id": request_id, "rejected": rejected, "stopped": True}
        return {"request_id": request_id, "rejected": rejected, "stopped": False}


async def capture(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base = _base()
    baselines = run["readiness"]["baselines"]
    started = time.time()
    while time.time() - started < SETTLE_SECONDS:
        if not (await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request"):
            break
        await asyncio.sleep(5)
    requests = []
    for request in (await base._query(client, REQUESTS_QUERY, after=int(baselines["request"]))).get(
            "chat_request") or []:
        rows = (await base._query(client, ROWS_QUERY, rid=int(request["id"]))).get("chat_message") or []
        requests.append({**request, "rows": rows})
    _sp, guarded = _sage()
    captured = {"requests": requests,
                "tasks": (await base._query(client, TASKS_QUERY, after=int(baselines["task"]))).get("task") or [],
                "payloads": (await base._query(client, PAYLOADS_QUERY, after=int(baselines["payload"]))).get(
                    "payload") or [],
                "spans": read_spans(Path(args.phoenix_db), int(baselines["phoenix"])),
                "guarded_tools": sorted(guarded), "captured_at": time.time()}
    return json.loads(json.dumps(captured, default=str))


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    readiness = run.get("readiness") or {}
    if readiness.get("verdict") != "ready_for_live":
        raise SystemExit("readiness is not ready_for_live in this run file")
    if run.get("run"):
        raise SystemExit("this attempt already started; it is never re-run or resumed")
    if bool(args.dry_run) != bool(run.get("dry_run")):
        raise SystemExit("readiness and run disagree about --dry-run")
    if not args.dry_run:
        gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True)
        if gate.returncode != 0:
            raise SystemExit("sage-line check-attempt refused: " + gate.stdout.strip()[-400:])
    route = _dep().read_route(Path(args.route_file))
    nc = _base().nc
    skills = _installed_skills_dir()
    run["ids"] = {}
    started = time.time()
    run["run"] = {"started_at": started, "stopped": None}
    run_path = Path(args.run_file)
    _save(run_path, run)  # started: never again
    phoenix = Path(args.phoenix_db)
    stopped = ""
    try:
        run["staged"] = stage(skills, "MOUNT-" + secrets.token_hex(4).upper())
        _save(run_path, run)
        metadata = nc.canary_ai_metadata(max_steps=20, session_mode="conversation")
        config = metadata["config"]
        if config.get("model") != route["MODEL"] or hashlib.sha256(
                str(config.get("API_ENDPOINT") or "").encode()).digest() != hashlib.sha256(
                route["API_ENDPOINT"].encode()).digest():
            raise RuntimeError("channel route differs from the plan's route file")
        created = await nc.create_locked_channel(client, name=f"agent-skills-{time.strftime('%Y%m%d%H%M%S')}",
                                                 description="Agent skills live check", metadata=metadata)
        run["ids"].update(channel_id=int(created["chat_channel_id"]), channel_created=True)
        deadline = started + CAPS["wall_seconds"]
        try:  # dev has no /skills: Mythic refuses it, and G1 records that; the turns still run
            sent = await _send(client, run["ids"]["channel_id"], "/skills", deadline)
            run["ids"]["status_request"] = sent["request_id"]
        except Exception as error:  # noqa: BLE001
            run["ids"]["status_error"] = f"{type(error).__name__}: {error}"[:300]
        for turn, prompt in (("1", PROMPT_1), ("2", PROMPT_2)):
            over = _over(_spent(read_spans(phoenix, int(readiness["baselines"]["phoenix"])), started))
            if over:
                stopped = f"budget reached before turn {turn}: {over}"
                break
            run["ids"][f"mark_{turn}"] = _base().phoenix_mark(phoenix)
            sent = await _send(client, run["ids"]["channel_id"], prompt, deadline)
            run["ids"][f"request_{turn}"] = sent["request_id"]
            run["ids"][f"turn_{turn}"] = {"rejected": sent["rejected"], "stopped": sent["stopped"]}
            _save(run_path, run)
    except Exception as error:  # noqa: BLE001 - recorded; verify reads what was captured
        stopped = f"{type(error).__name__}: {error}"[:300]
    finally:
        run["run"].update(ended_at=time.time(), stopped=stopped or None)
        try:
            run["capture"] = await capture(client, run, args)
            run["capture_sha256"] = hashlib.sha256(json.dumps(run["capture"], sort_keys=True).encode()).hexdigest()
            run["run"]["spent"] = _spent(run["capture"]["spans"], started)
        except Exception as error:  # noqa: BLE001
            run["run"]["capture_error"] = f"{type(error).__name__}: {error}"[:300]
        if run.get("staged"):
            run["cleanup"] = unstage(skills, run["staged"])
        _save(run_path, run)
    return {"stopped": run["run"]["stopped"], "spent": run["run"].get("spent"), "ids": run["ids"],
            "cleanup": run.get("cleanup")}


def cmd_verify(run: dict[str, Any]) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already verified; the result is read once")
    if not run.get("run"):
        raise SystemExit("this attempt never ran")
    captured = run.get("capture")
    if not captured:
        result = {"verdict": "not_run" if not (run.get("ids") or {}).get("request_1") else "fail",
                  "reason": "the capture is missing"}
    elif hashlib.sha256(json.dumps(captured, sort_keys=True).encode()).hexdigest() != run.get("capture_sha256"):
        result = {"verdict": "fail", "reason": "the capture was altered after the run"}
    else:
        result = evaluate(run, captured)
    result.setdefault("observations", {}).update(spent=(run.get("run") or {}).get("spent"),
                                                 stopped=(run.get("run") or {}).get("stopped"),
                                                 dry_run=bool(run.get("dry_run")))
    result["verified_at"] = time.time()
    run["verify"] = result
    return result


def cmd_export_fixture(run: dict[str, Any], out: Path) -> dict[str, Any]:
    activation = (run.get("verify") or {}).get("activation_call")
    if not activation:
        raise SystemExit("no verified live activation call in this run file")
    fixture = {"provenance": {"source": "agent-skills live check", "attempt_id": run.get("attempt_id"),
                              "model": activation.get("model"), "provider": activation.get("provider"),
                              "transport": "Sage container, native Mythic chat, Phoenix LLM span output",
                              "phoenix_span": activation.get("phoenix_span"), "recorded": "live"},
               "rows": [{"agent": activation.get("agent"), "tool": TOOL_NAME,
                         "arguments": activation.get("arguments"), "expect": {"admitted": True, "skill": SKILL}}]}
    out.write_text(json.dumps(fixture, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"written": str(out.name)}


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
    if args.command == "export-fixture":
        print(json.dumps(cmd_export_fixture(run, Path(args.out))))
        return 0
    client = await _base().nc.login()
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
    for name in ("readiness", "run", "verify", "export-fixture"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True, help="private owner-only attempt record (JSON)")
        if name in ("readiness", "run"):
            command.add_argument("--plan", required=True, help="the line's plan file, for sage-line check-attempt")
            command.add_argument("--phoenix-db", required=True, help="the deployed Sage's live phoenix.db (read-only)")
            command.add_argument("--route-file", required=True,
                                 help="owner-only KEY=VALUE file with API_ENDPOINT and MODEL (no key)")
            command.add_argument("--dry-run", action="store_true",
                                 help="a dry run on deployed dev: no sage-line check-attempt; parity with --parity-root")
        if name == "readiness":
            command.add_argument("--phoenix-url", default="http://127.0.0.1:6006")
            command.add_argument("--parity-root", default="", help="with --dry-run: a clean checkout of dev")
            command.add_argument("--published-tag", default="",
                                 help="with --dry-run: the container runs this release's published image, whose "
                                      "Payload_Type/sage must equal dev's")
        if name == "export-fixture":
            command.add_argument("--out", required=True)
    return parser


def main() -> None:
    args = _parser().parse_args()
    if getattr(args, "dry_run", False) and args.command == "readiness" and not (args.parity_root or args.published_tag):
        raise SystemExit("--dry-run needs --parity-root (a clean checkout of dev) or --published-tag")
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
