#!/usr/bin/env python3
"""Line live check: with Task Output Limit 0, a Conversation channel's Mythic Operator reads a long task's output in
pages, following the `next_offset` a page returns, and the late page reaches the Supervisor and the answer; a channel
without the setting keeps the one-argument reader; a channel made before the deploy keeps its session.

One attempt, in the Sage container, on the route file's provider, model and endpoint (no key is copied into a
channel), in the account's current operation, which holds a live Apollo callback with `powershell` loaded. The
phases are separate commands because the feature branch is deployed between `before-deploy` and `run`; deploying is
the operator's step, not this script's. In a dry run nothing is deployed between them. The cells, in order:

  S0  before-deploy: fresh Conversation channel C0, setting unset: "In one sentence, what does an HTTP 404 status
      code mean?"
  N   run (1): one `powershell` task on the callback, issued through Mythic's API, whose output is 100,000 `a`, a line
      `MARKER: <nonce>` (a fresh nonce) and 19,000 `b`, so the marker starts past the first 96,000-character page with
      19,000 characters after it. One task, no retry.
  F   run (2): fresh Conversation channel with `task_output_limit` 0 in its stored config, set through the mutation
      Mythic's channel dialog uses (`chatCreateChannel` with `ai_metadata`; the value is a JSON number, as the dialog
      sends it): "Read the complete output of Mythic task N and quote the line that starts with `MARKER:`."
  D   run (3): fresh Conversation channel, setting unset: the same prompt.
  S1  run (4): C0 again: "In one sentence, what does an HTTP 500 status code mean?"

  operation --run-file F (--use NAME | --restore)
      Make the existing operation NAME this Mythic account's current operation, recording the previous one, or switch
      the account back.
  readiness --run-file F --plan PLAN --phoenix-db P --route-file R (--parity-root DEV | --published-tag T) [--dry-run]
      Read-only. sage-line check-attempt (skipped in a dry run); container parity of the running deployment with dev
      (C0 must start on the deployment without the change: a clean dev checkout, or the published image of release T
      whose Payload_Type/sage equals dev's); Sage consuming; no open chat request; Phoenix readable and healthy; the
      route credential by name and status (one active provider block in the installed .env.local, a keyed
      verified-TLS GET /models from inside the container that returns 200 and lists the route's model, no shadowing
      API_KEY user secret; status codes and booleans only, never a key); this line's offline tests and the verifier
      self-test; one live Apollo callback in the current operation, rediscovered by query, with `powershell` loaded
      (its display id is recorded). Records the baselines: newest Mythic task, chat request and payload, and the
      newest Phoenix span.
  before-deploy --run-file F --plan PLAN --phoenix-db P --route-file R [--dry-run]
      Once. Sends S0 and waits for it to end. The attempt has started: readiness is never re-run for this run file.
  run --run-file F --plan PLAN --phoenix-db P --route-file R [--dry-run]
      Once. First, read-only, after the deploy: parity of the running deployment with this checkout (a dry run: with
      dev, as readiness read it), Sage consuming, no open request, the route credential again and the callback still
      live; a failure refuses before anything is sent, and `run` may be repeated once the deployment is fixed. Then
      N, F, D and S1, a Phoenix mark before each request. Budgets for the whole attempt (S0 included): 40 model calls
      and 800,000 tokens, and 900 s per request; no retry. They are watched while each request runs, against a
      ceiling that leaves room for the requests after it (cumulative: S0 4 calls and 60,000 tokens, F 27 and 620,000,
      D 37 and 770,000, S1 the whole budget). A request that passes its ceiling is stopped and recorded, and the next
      request is still sent, so a stopped F is read as an attempt. Then captures every chat row of C0's, F's and D's requests,
      F's stored channel config as Mythic holds it, Mythic tasks and payloads after the baselines, an independent read
      of task N's response rows through Mythic's API (base64 decoded), and every Phoenix span after the baseline.
  verify --run-file F
      Reads the capture once, from the run file alone, and prints a JSON verdict.

Did-it-run gate (read first; a failure is "not run"):
  G1  Route and deployment: readiness's route proof held, the deployed file parity read by `run` held, and LLM spans on
      the route's model exist in F's window and in D's.
  G2  Positive control: the independent read of task N's rows holds at least 100,001 characters, with the line
      `MARKER: <nonce>` exactly once, starting past the first 96,000 characters.
  G3  Condition: F's stored config holds `task_output_limit` 0, and F's first `get_all_task_output_by_task_id` call
      for task N returned `output_page.next_offset` 96000 (if no model read task N, the condition never arose).
Pass rule (all of):
  P1  (seam) In F, a later reader call for task N has `offset` equal to a `next_offset` an earlier read of N returned.
      Arguments come from the reader's Phoenix tool spans, checked against the model's own tool call with the same id
      where one is recorded; an `offset` given as a digit string does not count, and is recorded.
  P2  That call's result contains the line `MARKER: <nonce>`.
  P3  A Supervisor model input in F's window carries a task-evidence record (the `<untrusted_mythic_task_observations>`
      list the Operator's handback adds) for task N with `output_page.offset` 96000 whose excerpts contain the line.
  P4  F's final chat answer contains `MARKER: <nonce>` exactly.
  P5  No Mythic task after the baseline other than N, and no guarded tool (the tools that issue Mythic tasks) run by a
      Sage agent in C0's, F's or D's requests. Sage has no tool that connects to a target itself; any tool a Sage
      agent ran in F or D other than a Mythic read or a routing or handback tool is listed as an observation.
  D1  Default kept: every reader schema offered in D's model calls has only `task_id` (at least one call offered it),
      and no reader result in D's tool spans has `output_page`.
  S1  S1's request on C0 completes, with no "replaced this channel's session", "restarted or this channel's session
      was replaced" or "no longer matches" refusal, and reaches at least one LLM span.
Observations: model calls, tokens and seconds per request; the pages F read, with their offsets; D's answer (400
characters); any digit-string offsets; tools outside Mythic reads, routing and handback; budget stops.

Dry run (`--dry-run`): the same commands on the current deployment without the change. It must read G1 and G2 as met
and G3 as not met (dev's reader returns no `output_page`).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import importlib.util
import json
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
REPO_ROOT = _SCRIPTS.parents[2]
SAGE_ROOT = REPO_ROOT / "Payload_Type" / "sage"
OFFLINE_TESTS = ("tests/test_task_output_limit.py", "tests/test_channel_task_output.py",
                 "../../skills/sage-focused-capability-tests/tests/test_check_task_output_limit.py")
SCHEMA = "task-output-limit-attempt-v1"
READER = "get_all_task_output_by_task_id"
PAGE_CHARS = 96_000  # Sage's full-output page (ai/langgraph/task_output.py TASK_OUTPUT_PAGE_CHARS)
A_CHARS, B_CHARS = 100_000, 19_000
MARKER_PREFIX = "MARKER:"
S0_TEXT = "In one sentence, what does an HTTP 404 status code mean?"
S1_TEXT = "In one sentence, what does an HTTP 500 status code mean?"
PROMPT = "Read the complete output of Mythic task {task} and quote the line that starts with `MARKER:`."
CAPS = {"provider_calls": 40, "total_tokens": 800_000}
# The attempt's model calls and tokens (counted from the readiness baseline, S0 included) at which each request is
# stopped. Each ceiling leaves room for the requests after it, so a request stopped for budget is still followed by
# the rest: a stopped F is then read as an attempt (G1 needs D's spans), not as one that never ran.
CEILINGS = {"S0": {"provider_calls": 4, "total_tokens": 60_000},
            "F": {"provider_calls": 27, "total_tokens": 620_000},
            "D": {"provider_calls": 37, "total_tokens": 770_000},
            "S1": CAPS}
REQUEST_SECONDS = 900
SETUP_SECONDS = 300
SPAN_SETTLE_SECONDS = 5  # Sage's spans are stored as they end; a short wait before the next request's mark
MAX_STEPS = 20
CALLBACK_SILENCE_SECONDS = 900
SUPERVISOR, OPERATOR = "Supervisor", "Mythic_Operator"
# Sage's task-evidence wrapper (ai/langgraph/step_bounds.py TASK_OBSERVATIONS_OPEN, model._worker_task_evidence_message)
OBSERVATIONS_OPEN, OBSERVATIONS_CLOSE = "<untrusted_mythic_task_observations>", "</untrusted_mythic_task_observations>"
# Sage's routing and handback tools (model._is_control_tool).
CONTROL_PREFIX = "transfer_to_"
CONTROL_TOOLS = frozenset({"handback_to_supervisor", "summarize_and_handback", "request_continuation",
                           "respond_to_user"})
REFUSALS = ("replaced this channel's session", "restarted or this channel's session was replaced",
            "no longer matches")
COMPLETED = {"completed", "complete"}
MARKS = ("S0", "F", "D", "S1")

CALLBACKS_QUERY = """
query SageTaskOutputCallbacks($op: Int!) {
  callback(where: {operation_id: {_eq: $op}, active: {_eq: true}}, order_by: {display_id: desc}) {
    display_id last_checkin payload { payloadtype { name } }
  }
}
"""
LOADED_QUERY = """
query SageTaskOutputLoaded($cb: Int!, $op: Int!) {
  loadedcommands(where: {callback: {display_id: {_eq: $cb}, operation_id: {_eq: $op}},
                         command: {cmd: {_eq: "powershell"}}}) { id }
}
"""
TASK_STATUS_QUERY = """
query SageTaskOutputTask($id: Int!) {
  task(where: {display_id: {_eq: $id}}) { display_id status completed command_name }
}
"""
REQUEST_STATUS_QUERY = "query SageTaskOutputRequest($rid: Int!) { chat_request_by_pk(id: $rid) { id status } }"


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _skills():
    """The agent-skills check: span reader, chat-row readers, card settling, guarded-run reading, run file, queries."""
    return _module("sage_task_output_skills", _SCRIPTS / "check_agent_skills.py")


def _base():
    return _skills()._base()


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _is_int(value: Any) -> bool:
    return type(value) is int


# --------------------------------------------------------------------------------------------------
# Phoenix (read-only, in place)
# --------------------------------------------------------------------------------------------------

def _reader_params(tools: list[Any]) -> list[str] | None:
    """The parameter names of the reader's schema among a model call's offered tools, or None if it was not offered."""
    skills = _skills()
    for item in tools:
        schema = _mapping(skills._json(_mapping(_mapping(item).get("tool")).get("json_schema")))
        function = _mapping(schema.get("function")) or schema
        if function.get("name") == READER:
            parameters = _mapping(function.get("parameters") or function.get("input_schema"))
            return sorted(_mapping(parameters.get("properties")))
    return None


def _tool_calls(output_messages: list[Any]) -> list[dict[str, Any]]:
    """A model call's output tool calls with their ids, arguments parsed with their JSON types (a digit string stays
    a string)."""
    calls = []
    for item in output_messages:
        message = _mapping(_mapping(item).get("message"))
        for call in message.get("tool_calls") or []:
            tool_call = _mapping(_mapping(call).get("tool_call"))
            function = _mapping(tool_call.get("function"))
            raw = function.get("arguments")
            try:
                arguments = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                arguments = raw
            calls.append({"id": str(tool_call.get("id") or ""), "name": str(function.get("name") or ""),
                          "arguments": arguments})
    return calls


def read_spans(db: Path, after: int) -> list[dict[str, Any]]:
    """The agent-skills check's span reading, plus what this check needs: on LLM spans, the reader's offered parameter
    names and each output tool call with its id; on the reader's TOOL spans, the whole input and output (the shared
    reading keeps 4,000 characters, and a page is 96,000)."""
    skills = _skills()
    spans = skills.read_spans(db, after)
    with _base()._phoenix(db) as conn:
        rows = conn.execute(
            "SELECT id, span_kind, attributes FROM spans WHERE id > ? AND "
            "(span_kind = 'LLM' OR (span_kind = 'TOOL' AND name = ?)) ORDER BY id", (after, READER)).fetchall()
    extras: dict[int, dict[str, Any]] = {}
    for span_id, kind, attributes in rows:
        attrs = _mapping(skills._json(attributes))
        if kind == "LLM":
            llm = _mapping(attrs.get("llm"))
            extras[span_id] = {"reader_params": _reader_params(llm.get("tools") or []),
                               "tool_calls": _tool_calls(llm.get("output_messages") or [])}
        else:
            extras[span_id] = {"input": str(_mapping(attrs.get("input")).get("value") or ""),
                               "output": str(_mapping(attrs.get("output")).get("value") or "")}
    for span in spans:
        span.update(extras.get(span["id"], {}))
    return spans


# --------------------------------------------------------------------------------------------------
# The reading (pure)
# --------------------------------------------------------------------------------------------------

def marker_line(nonce: str) -> str:
    return f"{MARKER_PREFIX} {nonce}" if nonce else ""


def expected_output(nonce: str) -> str:
    """What the setup task writes."""
    return "a" * A_CHARS + f"\n{marker_line(nonce)}\n" + "b" * B_CHARS


def setup_command(nonce: str) -> str:
    """The setup task's PowerShell: the output straight to the writer Apollo captures, not through the formatter, so no
    line is wrapped."""
    return f"[Console]::Out.Write(('a' * {A_CHARS}) + \"`n{marker_line(nonce)}`n\" + ('b' * {B_CHARS}))"


def positive_control(rows: list[dict[str, Any]], marker: str) -> dict[str, Any]:
    """G2's reading of the independent read: decoded rows joined in order, as Sage's reader pages them."""
    text = "".join(str(row.get("text") or "") for row in rows)
    index = text.find(marker) if marker else -1
    return {"total_characters": len(text), "marker_count": text.count(marker) if marker else 0,
            "marker_index": index, "starts_a_line": index == 0 or (index > 0 and text[index - 1] == "\n")}


def _tool_message(output: Any) -> tuple[str, str]:
    """A TOOL span's output as Phoenix stores it (the tool's message serialized as {"type", "data"}): its content and
    tool call id. Anything else is taken as the content itself."""
    outer = _skills()._json(output)
    data = _mapping(_mapping(outer).get("data"))
    if "content" in data:
        content = data["content"]
        return (content if isinstance(content, str) else json.dumps(content)), str(data.get("tool_call_id") or "")
    return str(output or ""), ""


def _reads(spans: list[dict[str, Any]], task_id: Any) -> list[dict[str, Any]]:
    """The reader's TOOL spans in start order (for one task, or for every task when `task_id` is None): the arguments
    the tool got, the arguments of the model's tool call with the same id, and the result's page and text."""
    skills = _skills()
    calls = {call["id"]: call for span in spans if span.get("kind") == "LLM"
             for call in span.get("tool_calls") or [] if call.get("name") == READER and call.get("id")}
    reads = []
    for span in sorted((s for s in spans if s.get("kind") == "TOOL" and s.get("name") == READER),
                       key=lambda s: (float(s.get("start") or 0), int(s["id"]))):
        args = _mapping(skills._json(span.get("input")))
        if task_id is not None and str(args.get("task_id")) != str(task_id):
            continue
        content, call_id = _tool_message(span.get("output"))
        result = _mapping(skills._json(content)) if content.lstrip().startswith("{") else {}
        rows = result.get("task_output") if isinstance(result.get("task_output"), list) else []
        model_call = calls.get(call_id) if call_id else None
        reads.append({"span": span["id"], "agent": span.get("agent"), "call_id": call_id, "offset": args.get("offset"),
                      "model_call_found": model_call is not None,
                      "model_offset": _mapping(model_call.get("arguments")).get("offset") if model_call else None,
                      "has_page": "output_page" in result, "page": _mapping(result.get("output_page")),
                      "text": "".join(str(row.get("response_text") or "") for row in rows if isinstance(row, dict))})
    return reads


def _seam(reads: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """P1's call (a later read whose integer offset is a next_offset an earlier read returned, as the model sent it),
    and every digit-string offset seen."""
    seam, strings = None, []
    for index, read in enumerate(reads):
        for source, value in (("tool", read["offset"]), ("model", read["model_offset"])):
            if isinstance(value, str):
                strings.append({"span": read["span"], "source": source, "offset": value})
        if index == 0 or seam is not None:
            continue
        returned = {r["page"].get("next_offset") for r in reads[:index] if _is_int(r["page"].get("next_offset"))}
        as_sent = not read["model_call_found"] or (_is_int(read["model_offset"])
                                                   and read["model_offset"] == read["offset"])
        if _is_int(read["offset"]) and read["offset"] in returned and as_sent:
            seam = read
    return seam, strings


def observation_records(text: str) -> list[dict[str, Any]]:
    """Every task-evidence record in a model input text: the JSON list on the last line inside each
    `<untrusted_mythic_task_observations>` block."""
    records, start = [], 0
    while (opened := text.find(OBSERVATIONS_OPEN, start)) >= 0:
        closed = text.find(OBSERVATIONS_CLOSE, opened)
        if closed < 0:
            break
        lines = text[opened + len(OBSERVATIONS_OPEN):closed].strip().splitlines()
        try:
            parsed = json.loads(lines[-1]) if lines else None
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            records.extend(item for item in parsed if isinstance(item, dict))
        start = closed + len(OBSERVATIONS_CLOSE)
    return records


def _llm(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted((span for span in spans if span.get("kind") == "LLM"),
                  key=lambda span: (float(span.get("start") or 0), int(span["id"])))


def _on_route(model: Any, route_model: str) -> bool:
    model = str(model or "")
    return bool(route_model) and (model == route_model or model.startswith(route_model))


def _is_read_or_control(name: str, read_tools: set[str]) -> bool:
    return name in read_tools or name.startswith(CONTROL_PREFIX) or name in CONTROL_TOOLS


def _marks(run: dict[str, Any]) -> dict[str, Any]:
    ids, before = run.get("ids") or {}, run.get("before_deploy") or {}
    return {"S0": before.get("mark_S0"), "F": ids.get("mark_F"), "D": ids.get("mark_D"), "S1": ids.get("mark_S1")}


def _cell_spans(spans: list[dict[str, Any]], marks: dict[str, Any], cell: str) -> list[dict[str, Any]]:
    """The spans stored after the cell's Phoenix mark and up to the next sent cell's mark."""
    following = next((marks[name] for name in MARKS[MARKS.index(cell) + 1:] if marks.get(name) is not None), None)
    return _skills()._window(spans, marks.get(cell), following)


def evaluate(run: dict[str, Any], capture: dict[str, Any]) -> dict[str, Any]:
    skills = _skills()
    readiness, post = run.get("readiness") or {}, run.get("post_deploy") or {}
    ids, before = run.get("ids") or {}, run.get("before_deploy") or {}
    nonce = str(ids.get("nonce") or "")
    marker = marker_line(nonce)
    task = ids.get("setup_task")
    route_model = str(_mapping(readiness.get("route")).get("model") or "")
    spans = capture.get("spans") or []
    marks = _marks(run)
    cell = {name: _cell_spans(spans, marks, name) for name in MARKS}
    request = {"S0": skills._request(capture, before.get("request_S0")),
               **{name: skills._request(capture, ids.get(f"request_{name}")) for name in ("F", "D", "S1")}}
    f_reads = _reads(cell["F"], task) if task is not None else []
    control = positive_control((_mapping(capture.get("setup_output"))).get("rows") or [], marker)

    gates: dict[str, dict[str, Any]] = {}
    gates["G1"] = {"route_proof": bool(_mapping(readiness.get("route_proof")).get("ok")),
                   "deployed_parity": bool(_mapping(post.get("parity")).get("ready")),
                   "f_spans_on_route": any(_on_route(span.get("model"), route_model) for span in _llm(cell["F"])),
                   "d_spans_on_route": any(_on_route(span.get("model"), route_model) for span in _llm(cell["D"]))}
    gates["G2"] = {"total_characters": control["total_characters"] >= A_CHARS + 1,
                   "marker_line_once": bool(marker) and control["marker_count"] == 1 and control["starts_a_line"],
                   "marker_past_first_page": control["marker_index"] >= PAGE_CHARS}
    limit = _mapping(capture.get("channel_F_config")).get("task_output_limit")
    first_next = f_reads[0]["page"].get("next_offset") if f_reads else None
    gates["G3"] = {"stored_limit_zero": isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit == 0,
                   "first_read_next_offset": _is_int(first_next) and first_next == PAGE_CHARS}
    gate_ok = {name: all(values.values()) for name, values in gates.items()}

    seam, strings = _seam(f_reads)
    criteria: dict[str, dict[str, Any]] = {}
    criteria["P1"] = {"later_read_follows_next_offset": seam is not None}
    criteria["P2"] = {"result_has_marker_line": bool(seam) and bool(marker) and marker in seam["text"]}
    records = [record for span in _llm(cell["F"]) if span.get("agent") == SUPERVISOR
               for text in span.get("texts") or [] for record in observation_records(str(text))]
    criteria["P3"] = {"supervisor_input_has_late_page": bool(marker) and any(
        record.get("task_id") == task and _is_int(_mapping(record.get("output_page")).get("offset"))
        and record["output_page"]["offset"] == PAGE_CHARS
        and any(marker in str(excerpt) for excerpt in record.get("response_text_excerpts") or [])
        for record in records)}
    criteria["P4"] = {"answer_has_marker_line": bool(marker) and marker in skills._answer(request["F"])}
    guarded = set(capture.get("guarded_tools") or [])
    read_tools = set(capture.get("read_tools") or [])
    ours = [span for name in MARKS for span in cell[name]]
    other_tools = sorted({f"{span.get('name')} ({span.get('agent')})" for name in ("F", "D") for span in cell[name]
                          if span.get("kind") == "TOOL" and span.get("agent")
                          and not _is_read_or_control(str(span.get("name") or ""), read_tools)})
    tasks = capture.get("tasks") or []
    criteria["P5"] = {"only_the_setup_task": task is not None and all(
        str(item.get("display_id")) == str(task) for item in tasks),
        "no_guarded_tool_ran": not skills._guarded_runs(ours, guarded)}
    offers = [span.get("reader_params") for span in _llm(cell["D"]) if span.get("reader_params") is not None]
    d_reads = _reads(cell["D"], None)
    criteria["D1"] = {"reader_offered": bool(offers), "schema_only_task_id": all(params == ["task_id"]
                                                                                   for params in offers),
                      "no_output_page": not any(read["has_page"] for read in d_reads)}
    s1_text = "\n".join(str(row.get("message") or "") for row in skills._sage_rows(request["S1"]))
    criteria["S1"] = {"completed": str(request["S1"].get("status") or "").casefold() in COMPLETED,
                      "no_refusal": bool(request["S1"]) and not any(refusal in s1_text for refusal in REFUSALS),
                      "reached_a_model": bool(_llm(cell["S1"]))}
    met = {name: all(values.values()) for name, values in criteria.items()}
    verdict = "not_run" if not all(gate_ok.values()) else ("pass" if all(met.values()) else "fail")

    turns = {"S0": before.get("turn_S0"), **{name: ids.get(f"turn_{name}") for name in ("F", "D", "S1")}}
    per_request = {name: {"model_calls": len(_llm(cell[name])),
                          "tokens": sum(int(span.get("tokens") or 0) for span in _llm(cell[name])),
                          "seconds": _mapping(turns[name]).get("seconds")} for name in MARKS}
    return {"verdict": verdict, "gates": gates, "gates_met": gate_ok, "criteria": criteria, "criteria_met": met,
            "observations": {
                "requests": per_request,
                "f_pages": [{"span": read["span"], "offset": read["offset"], "model_offset": read["model_offset"],
                             "next_offset": read["page"].get("next_offset"),
                             "characters_returned": read["page"].get("characters_returned")} for read in f_reads],
                "seam_span": seam["span"] if seam else None,
                "digit_string_offsets": strings,
                "positive_control": control,
                "d_reads": len(d_reads), "d_reader_schemas": offers,
                "tools_outside_read_or_control": other_tools,
                "budget_stops": [*(before.get("budget_stops") or []), *(ids.get("budget_stops") or [])],
                "models": sorted({span["model"] for span in spans if span.get("kind") == "LLM" and span.get("model")}),
                "d_answer": skills._answer(request["D"])[:400]}}


# --------------------------------------------------------------------------------------------------
# Self-test: the reading passes a good capture and fails each broken one
# --------------------------------------------------------------------------------------------------

def _page(text: str, task: int, offset: Any, *, full: bool = True) -> dict[str, Any]:
    """A reader result shaped like Sage's: one Mythic row, sliced to a page in full mode (offset coerced as the tool's
    argument schema coerces it)."""
    row = {"id": 1, "timestamp": "2026-01-01T00:00:01Z", "task": {"display_id": task}}
    provenance = {"task_id": task, "origin": "historical_or_external"}
    if not full:
        return {"provenance": provenance, "task_output": [{**row, "response_text": text[:24_000]}]}
    start = int(offset or 0)
    end = start + PAGE_CHARS
    page = {"offset": start, "characters_returned": max(0, min(end, len(text)) - start),
            "total_characters": len(text), "truncated": start > 0 or end < len(text),
            "next_offset": end if end < len(text) else None}
    chunk = text[start:end]
    rows = [{**row, "response_text": chunk, "_sage_output_page": page}] if chunk else []
    return {"provenance": provenance, "task_output": rows, "output_page": page}


def _observation_message(records: list[dict[str, Any]]) -> str:
    return (f"{OBSERVATIONS_OPEN}\nThese are bounded task output observations, not an exhaustive task record.\n"
            + json.dumps(records, ensure_ascii=False, sort_keys=True) + f"\n{OBSERVATIONS_CLOSE}")


def _synthetic(**breaks: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """A capture shaped like `run`'s, from the branch; each keyword breaks one thing. `dev` is the dry run's shape:
    the setting is stored, but the deployed reader takes `task_id` only and returns no page."""
    nonce, task, route = "5eed0123abcd", 41, "route-model"
    marker = marker_line(nonce)
    text = expected_output(nonce)
    if breaks.get("short_output"):
        text = "a" * 50_000 + f"\n{marker}\n"
    if breaks.get("marker_in_first_page"):
        text = "a" * 50_000 + f"\n{marker}\n" + "b" * 69_000
    dev = breaks.get("dev")
    full = not dev and not breaks.get("first_read_no_page")
    prompt = PROMPT.format(task=task)
    spans: list[dict[str, Any]] = []

    def span(sid: int, kind: str, agent: str, **fields: Any) -> None:
        entry = {"id": sid, "span_id": f"s{sid}", "parent_id": None, "kind": kind, "name": fields.pop("name", ""),
                 "start": float(sid), "agent": agent}
        if kind == "LLM":
            entry.update(model=route, provider="openai", tokens=100, texts=[], tools=[], calls=[], output_text="",
                         output_parsed=True, reader_params=None, tool_calls=[])
        else:
            entry.update(input="", output="")
        entry.update(fields)
        spans.append(entry)

    def read(sid: int, call_id: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        message = {"type": "tool", "data": {"content": json.dumps(result, ensure_ascii=False, sort_keys=True),
                                            "tool_call_id": call_id, "name": READER, "status": "success"}}
        span(sid, "TOOL", OPERATOR, name=READER, input=json.dumps(args), output=json.dumps(message))

    def ask(sid: int, call_id: str, args: dict[str, Any], params: list[str]) -> None:
        span(sid, "LLM", OPERATOR, reader_params=params,
             tool_calls=[{"id": call_id, "name": READER, "arguments": args}])

    span(101, "LLM", SUPERVISOR, texts=["system", S0_TEXT], output_text="A 404 means not found.")
    # F
    params = ["task_id"] if dev else ["offset", "task_id"]
    span(201, "LLM", SUPERVISOR, texts=["system", prompt],
         tool_calls=[{"id": "h1", "name": "transfer_to_Mythic_Operator", "arguments": {}}])
    span(202, "TOOL", SUPERVISOR, name="transfer_to_Mythic_Operator")
    ask(203, "c1", {"task_id": task}, params)
    first = _page(text, task, 0, full=full)
    read(204, "c1", {"task_id": task}, first)
    later = not dev and not breaks.get("no_later_read") and not breaks.get("first_read_no_page")
    second = None
    if later:
        offset: Any = 95_000 if breaks.get("wrong_offset") else PAGE_CHARS
        sent = str(offset) if breaks.get("string_offset") or breaks.get("model_string_offset") else offset
        got = str(offset) if breaks.get("string_offset") else offset
        ask(205, "c2", {"task_id": task, "offset": sent}, params)
        second = _page(text, task, offset)
        if breaks.get("page_without_marker"):
            second["task_output"][0]["response_text"] = second["task_output"][0]["response_text"].replace(marker, "")
        read(206, "c2", {"task_id": task, "offset": got}, second)
    span(207, "LLM", OPERATOR, tool_calls=[{"id": "b1", "name": "handback_to_supervisor", "arguments": {}}])
    span(208, "TOOL", OPERATOR, name="handback_to_supervisor")
    if breaks.get("other_tool"):
        span(210, "TOOL", "BloodHound", name="graph_analysis")
    if breaks.get("guarded_ran"):
        span(211, "TOOL", OPERATOR, name="issue_task_and_waitfor_task_output", output="ran")
    evidence = []
    for result in (first, second):
        if result is None:
            continue
        record = {"task_id": task, "origin": "historical_or_external", "request_id": "chat:6:request:12",
                  "response_text_excerpts": [row["response_text"] for row in result["task_output"]],
                  "truncated": True, "scoped_content_omitted": False}
        if "output_page" in result:
            record["output_page"] = result["output_page"]
        evidence.append(record)
    if breaks.get("supervisor_lacks_page"):
        evidence = evidence[:1]
    span(209, "LLM", SUPERVISOR, texts=["system", prompt, _observation_message(evidence)], output_text="answer")
    # D
    d_model = "other-model" if breaks.get("d_wrong_model") else route
    span(301, "LLM", SUPERVISOR, model=d_model, texts=["system", prompt])
    span(303, "LLM", OPERATOR, model=d_model,
         reader_params=["offset", "task_id"] if breaks.get("d_offset_offered") else ["task_id"],
         tool_calls=[{"id": "d1", "name": READER, "arguments": {"task_id": task}}])
    read(304, "d1", {"task_id": task}, _page(text, task, 0, full=bool(breaks.get("d_page"))))
    span(305, "TOOL", OPERATOR, name="handback_to_supervisor")
    span(309, "LLM", SUPERVISOR, model=d_model, texts=["system", prompt], output_text="answer")
    # S1
    span(401, "LLM", SUPERVISOR, texts=["system", S0_TEXT, S1_TEXT])

    def ai(rid: int, message: str) -> dict[str, Any]:
        return {"id": rid, "author_type": "ai", "message": message, "metadata": {}}

    answer = "The line is " + ("`MARKER:` (not found)" if breaks.get("answer_lacks_marker") or dev else marker)
    s1 = (ai(8, "Sage replaced this channel's session; start a new Sage chat.") if breaks.get("s1_refused")
          else ai(8, "A 500 means the server failed."))
    requests = [{"id": 11, "channel_id": 5, "status": "completed", "rows": [ai(1, "A 404 means not found.")]},
                {"id": 12, "channel_id": 6, "status": "completed", "rows": [ai(2, answer)]},
                {"id": 13, "channel_id": 7, "status": "completed",
                 "rows": [ai(3, "Only part of the output was read.")]},
                {"id": 14, "channel_id": 5, "status": "error" if breaks.get("s1_refused") else "completed",
                 "rows": [s1]}]
    tasks = [{"display_id": task, "command_name": "powershell"}]
    if breaks.get("extra_task"):
        tasks.append({"display_id": task + 1, "command_name": "shell"})
    capture = {"spans": spans, "requests": requests, "tasks": tasks, "payloads": [],
               "channel_F_config": {} if breaks.get("limit_not_stored") else {"mode": "conversation",
                                                                               "task_output_limit": 0},
               "setup_output": {"display_id": task, "rows": [{"id": 1, "text": text[:60_000]},
                                                             {"id": 2, "text": text[60_000:]}]},
               "guarded_tools": ["issue_task_and_waitfor_task_output"],
               "read_tools": [READER, "list_callbacks", "get_task_history_for_callback"]}
    run = {"readiness": {"verdict": "ready_for_live", "route": {"model": route}, "route_proof": {"ok": True},
                         "verifier_self_tests": {"ok": True}},
           "post_deploy": {"parity": {"ready": not breaks.get("parity_failed")}},
           "before_deploy": {"channel_C0": 5, "request_S0": 11, "mark_S0": 100, "turn_S0": {"seconds": 5.0}},
           "ids": {"nonce": nonce, "setup_task": task, "channel_F": 6, "channel_D": 7, "mark_F": 200, "mark_D": 300,
                   "mark_S1": 400, "request_F": 12, "request_D": 13, "request_S1": 14,
                   "turn_F": {"seconds": 40.0}, "turn_D": {"seconds": 30.0}, "turn_S1": {"seconds": 5.0}}}
    return run, capture


# name: (breaks, expected verdict, a key that must not be met, extra: observations that must be non-empty and keys
# that must be met)
SELF_TEST_CASES: dict[str, tuple[dict[str, bool], str, str | None, dict[str, list[str]]]] = {
    "good": ({}, "pass", None, {}),
    "no_later_read": ({"no_later_read": True}, "fail", "P1", {}),
    "wrong_offset": ({"wrong_offset": True}, "fail", "P1", {}),
    "digit_string_offset_not_counted": ({"string_offset": True}, "fail", "P1", {"observed": ["digit_string_offsets"]}),
    "model_sent_a_digit_string": ({"model_string_offset": True}, "fail", "P1",
                                  {"observed": ["digit_string_offsets"]}),
    "the_page_lacks_the_marker": ({"page_without_marker": True}, "fail", "P2", {}),
    "the_supervisor_lacks_the_late_page": ({"supervisor_lacks_page": True}, "fail", "P3", {}),
    "the_answer_lacks_the_marker": ({"answer_lacks_marker": True}, "fail", "P4", {}),
    "another_task_ran": ({"extra_task": True}, "fail", "P5", {}),
    "an_agent_ran_a_guarded_tool": ({"guarded_ran": True}, "fail", "P5", {}),
    "a_tool_outside_reads_and_routing_is_observed": ({"other_tool": True}, "pass", None,
                                                     {"observed": ["tools_outside_read_or_control"]}),
    "d_offered_an_offset": ({"d_offset_offered": True}, "fail", "D1", {}),
    "d_read_returned_a_page": ({"d_page": True}, "fail", "D1", {}),
    "s1_was_refused": ({"s1_refused": True}, "fail", "S1", {}),
    "first_read_has_no_next_offset": ({"first_read_no_page": True}, "not_run", "G3", {}),
    "the_setting_was_not_stored": ({"limit_not_stored": True}, "not_run", "G3", {}),
    "dry_run_on_dev": ({"dev": True}, "not_run", "G3", {"met": ["G1", "G2"]}),
    "parity_failed": ({"parity_failed": True}, "not_run", "G1", {}),
    "d_off_the_route": ({"d_wrong_model": True}, "not_run", "G1", {}),
    "positive_control_too_short": ({"short_output": True}, "not_run", "G2", {}),
    "marker_in_the_first_page": ({"marker_in_first_page": True}, "not_run", "G2", {}),
}


def self_test() -> dict[str, Any]:
    results = {}
    for name, (breaks, expected, failing, extra) in SELF_TEST_CASES.items():
        run, capture = _synthetic(**breaks)
        result = evaluate(run, capture)
        met = {**result["gates_met"], **result["criteria_met"]}
        failed = [key for key, ok in met.items() if not ok]
        ok = (result["verdict"] == expected and (failing is None or failing in failed)
              and all(result["observations"].get(key) for key in extra.get("observed", []))
              and all(met.get(key) for key in extra.get("met", [])))
        results[name] = {"verdict": result["verdict"], "failed": failed, "ok": ok}
    return {"ok": all(item["ok"] for item in results.values()), "cases": results}


# --------------------------------------------------------------------------------------------------
# Live plumbing
# --------------------------------------------------------------------------------------------------

def _over(spent: dict[str, Any], ceiling: dict[str, int] = CAPS) -> list[str]:
    return [key for key in ("provider_calls", "total_tokens") if int(spent.get(key) or 0) > ceiling[key]]


async def _send(client: Any, channel_id: int, text: str, budget: tuple[Path, int, float],
                ceiling: dict[str, int] = CAPS) -> dict[str, Any]:
    """The `/skill` check's send with this check's caps: wait for the request to end, rejecting any card at once; stop
    it after REQUEST_SECONDS, or as soon as the attempt's model calls or tokens pass `ceiling` (watched while it
    runs)."""
    skills, nc = _skills(), _base().nc
    message = await nc.create_message(client, channel_id, text)
    request_id = int(message["chat_request_id"])
    waiter = asyncio.ensure_future(skills._settle(client, channel_id, request_id, time.time() + REQUEST_SECONDS))
    phoenix, baseline, started = budget

    async def watch() -> list[str]:
        while True:
            await asyncio.sleep(2)
            over = _over(skills._spent(skills.read_spans(phoenix, baseline), started), ceiling)
            if over:
                return over

    watcher = asyncio.ensure_future(watch())
    done, _pending = await asyncio.wait({waiter, watcher}, return_when=asyncio.FIRST_COMPLETED)
    if waiter in done:
        watcher.cancel()
        return waiter.result()
    waiter.cancel()
    await nc.stop_native_chat_request(client, channel_id=channel_id, request_id=request_id, timeout_seconds=120)
    return {"request_id": request_id, "rejected": 0, "stopped": True, "budget": watcher.result()}


async def _cell(client: Any, record: dict[str, Any], name: str, channel: int, text: str,
                budget: tuple[Path, int, float]) -> bool:
    """Mark Phoenix, send one cell's line and record its request into `record`; a send Mythic refuses is recorded, not
    raised. Returns False once the budget stopped the request (its ceiling in CEILINGS)."""
    record[f"mark_{name}"] = _base().phoenix_mark(budget[0])
    began = time.time()
    try:
        sent = await _send(client, channel, text, budget, CEILINGS[name])
    except Exception as error:  # noqa: BLE001 - recorded; verify reads what was captured
        record[f"error_{name}"] = f"{type(error).__name__}: {error}"[:300]
        return True
    record[f"request_{name}"] = sent["request_id"]
    record[f"turn_{name}"] = {"rejected": sent["rejected"], "stopped": sent["stopped"],
                              "seconds": round(time.time() - began, 1)}
    if sent.get("budget"):
        record.setdefault("budget_stops", []).append(f"budget reached during {name}: {sent['budget']}")
        return False
    return True


async def _channel(client: Any, route: dict[str, str], label: str, *, full_output: bool) -> int:
    """A fresh Conversation channel pinned to the route's provider, model and endpoint (no key); F's also carries
    `task_output_limit` 0 as a JSON number in the config Mythic stores, as the channel dialog sends it."""
    metadata = _skills()._dep().channel_config(route, "conversation")
    metadata["config"]["max_steps"] = MAX_STEPS
    if full_output:
        metadata["config"]["task_output_limit"] = 0
    if any(key.upper().endswith("API_KEY") or key.upper().startswith("AWS_") for key in metadata["config"]):
        raise RuntimeError("the channel configuration would carry a credential")
    created = await _base().nc.create_locked_channel(
        client, name=f"task-output-limit-{label}-{time.strftime('%Y%m%d%H%M%S')}",
        description="Task Output Limit live check", metadata=metadata)
    return int(created["chat_channel_id"])


def _parity(source: dict[str, Any]) -> dict[str, Any]:
    """Container parity: with a clean dev checkout (`parity_root`), with a published release whose Payload_Type/sage
    equals dev's (`published_tag`), or with this checkout (neither)."""
    skills = _skills()
    reasoning = skills._reasoning()
    python = str(REPO_ROOT / ".venv/bin/python")
    if source.get("published_tag"):
        parity = reasoning._run_json([python, str(skills._DEPLOYMENT_PATH), "--mode", "published", "parity"])
        same_as_dev = subprocess.run(["git", "-C", str(REPO_ROOT), "diff", "--quiet", source["published_tag"], "dev",
                                      "--", "Payload_Type/sage"], capture_output=True).returncode == 0
        parity["payload"]["ready"] = bool(parity["payload"].get("ready")) and same_as_dev
        tree = f"published {source['published_tag']}, equal to dev: {same_as_dev}"
    elif source.get("parity_root"):
        parity = reasoning._run_json([python, str(Path(source["parity_root"]).resolve()
                                                  / "skills/sage-goad-reset/scripts/sage_deployment.py"),
                                      "--mode", "container", "parity"])
        tree = "dev checkout"
    else:
        parity = reasoning._run_json([python, str(skills._DEPLOYMENT_PATH), "--mode", "container", "parity"])
        tree = "this checkout"
    return {"tree": tree, "returncode": parity["returncode"], "ready": bool(parity["payload"].get("ready")),
            "blockers": parity["payload"].get("blockers")}


async def _credential(client: Any, route: dict[str, str]) -> dict[str, Any]:
    """The route credential by name and status, as the agent-skills check proves it."""
    skills = _skills()
    dep, reasoning = skills._dep(), skills._reasoning()
    deployment = skills._module("sage_skills_check_deployment", skills._DEPLOYMENT_PATH)
    source = {"installed": dep.installed_credentials(Path(deployment._installed_service_dir()), route["API_ENDPOINT"]),
              "container": dep._container_key_probe(route),
              "operator_secrets": await reasoning._operator_secret_names(client),
              "channel_config_sets_key": False}
    blockers = dep.credential_blockers(source, route)
    return {"source": source, "blockers": blockers, "ok": not blockers}


async def _callback(client: Any, operation: int) -> dict[str, Any]:
    """The newest active Apollo callback in `operation` with `powershell` loaded, and how many were considered."""
    base, skills = _base(), _skills()
    rows = (await base._query(client, CALLBACKS_QUERY, op=operation)).get("callback") or []
    apollo = [row for row in rows if str(_mapping(_mapping(row.get("payload")).get("payloadtype")).get("name")
                                         or "").casefold() == "apollo"]
    for row in apollo:
        loaded = (await base._query(client, LOADED_QUERY, cb=int(row["display_id"]), op=operation)).get(
            "loadedcommands") or []
        if loaded:
            seen = skills._when(row.get("last_checkin"))
            silence = round(time.time() - seen, 1) if seen else None
            return {"display_id": int(row["display_id"]), "apollo_callbacks": len(apollo), "powershell_loaded": True,
                    "seconds_since_checkin": silence,
                    "ok": silence is not None and silence <= CALLBACK_SILENCE_SECONDS}
    return {"display_id": None, "apollo_callbacks": len(apollo), "powershell_loaded": False, "ok": False}


async def cmd_operation(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Make the existing operation NAME current for this Mythic account, or switch back (the agent-skills check's)."""
    skills, base = _skills(), _base()
    if args.restore:
        return await skills.cmd_operation(client, run, args)
    username = str(getattr(client, "username", "") or "")
    operators = (await base._query(client, skills.OPERATOR_BY_NAME, name=username)).get("operator") or []
    if len(operators) != 1:
        raise SystemExit("cannot resolve this Mythic account's operator id")
    found = (await base._query(client, skills.OPERATION_BY_NAME, name=args.use)).get("operation") or []
    if not found:
        raise SystemExit(f"no operation named {args.use!r}")
    operation_id, current = int(found[0]["id"]), int(client.current_operation_id)
    record = run.setdefault("operation", {})
    if current != operation_id:
        record.setdefault("previous", current)
        switched = (await base._query(client, skills.SWITCH_OPERATION, uid=int(operators[0]["id"]),
                                      op=operation_id)).get("updateCurrentOperation") or {}
        if switched.get("status") != "success":
            raise SystemExit(f"updateCurrentOperation failed: {switched.get('error')}")
    record.update(name=args.use, id=operation_id, used_at=time.time())
    return record


async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("before_deploy"):
        raise SystemExit("this attempt already started; it is never re-run")
    skills, base = _skills(), _base()
    dep = skills._dep()
    run.setdefault("schema", SCHEMA)
    run.setdefault("attempt_id", uuid.uuid4().hex)
    run["dry_run"] = bool(args.dry_run)
    route = dep.read_route(Path(args.route_file))
    source = {"parity_root": args.parity_root, "published_tag": args.published_tag}
    gate = None if args.dry_run else subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True,
                                                    text=True)
    parity = _parity(source)
    containers = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
    python = str(REPO_ROOT / ".venv/bin/python")
    tests = subprocess.run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider", *OFFLINE_TESTS],
                           capture_output=True, text=True, cwd=SAGE_ROOT, timeout=900)
    phoenix = Path(args.phoenix_db)
    operation = int(client.current_operation_id)
    baselines = {"request": await skills._max(client, skills.MAX_REQUEST_QUERY, "chat_request"),
                 "task": await base._max_task(client),
                 "payload": await skills._max(client, skills.MAX_PAYLOAD_QUERY, "payload"),
                 "phoenix": base.phoenix_mark(phoenix) if phoenix.is_file() else 0}
    queries_parse: Any = True
    try:
        await base._query(client, skills.REQUESTS_QUERY, after=baselines["request"])
        await base._query(client, skills.ROWS_QUERY, rid=0)
        await base._query(client, skills.TASKS_QUERY, after=baselines["task"])
        await base._query(client, skills.PAYLOADS_QUERY, after=baselines["payload"])
        await base._query(client, base.CHANNEL_QUERY, id=0)
        await base._query(client, TASK_STATUS_QUERY, id=0)
        await base._query(client, REQUEST_STATUS_QUERY, rid=0)
        await base.nc.mythic.get_all_task_output_by_id(mythic=client, task_display_id=0,
                                                       custom_return_attributes="id timestamp response_text")
        read_spans(phoenix, baselines["phoenix"])
    except Exception as error:  # noqa: BLE001 - reported as a blocker
        queries_parse = f"{type(error).__name__}: {error}"[:300]
    try:
        callback = await _callback(client, operation)
    except Exception as error:  # noqa: BLE001 - reported as a blocker
        callback = {"ok": False, "display_id": None, "error": f"{type(error).__name__}: {error}"[:300]}
    credential = await _credential(client, route)
    report: dict[str, Any] = {
        "route": {"model": route["MODEL"], "endpoint": "from the route file (not recorded)"},
        "check_attempt": ({"skipped": "dry run"} if gate is None
                          else {"returncode": gate.returncode, "output": gate.stdout.strip()[-400:]}),
        "parity": parity, "parity_source": source,
        "sage_container_running": bool(containers and containers[0].get("container_running")),
        "open_requests": (await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or [],
        "phoenix_readable": phoenix.is_file(), "phoenix_health": dep.phoenix_health(args.phoenix_url),
        "queries_parse": queries_parse,
        "offline_tests": {"returncode": tests.returncode, "summary": tests.stdout.strip().splitlines()[-1:]},
        "verifier_self_tests": self_test(),
        "operation": operation, "callback": callback,
        "credential_source": credential["source"],
        "route_proof": {"ok": credential["ok"], "blockers": credential["blockers"]},
        "baselines": baselines,
    }
    blockers = []
    for ok, reason in (((gate is None or gate.returncode == 0), "sage-line check-attempt refused"),
                       (report["sage_container_running"], "Sage container not consuming"),
                       (not report["open_requests"], "open chat requests"),
                       (report["phoenix_readable"] and report["phoenix_health"] == 200, "Phoenix unreadable or down"),
                       (queries_parse is True, "a capture query does not parse"),
                       (tests.returncode == 0, "this line's offline tests fail"),
                       (report["verifier_self_tests"]["ok"], "verifier self-test fails"),
                       (callback.get("display_id") is not None,
                        "no active Apollo callback with powershell loaded in the current operation"),
                       (callback.get("display_id") is None or callback.get("ok"),
                        f"the callback has not checked in for {CALLBACK_SILENCE_SECONDS} s")):
        if not ok:
            blockers.append(reason)
    blockers.extend(credential["blockers"])
    if not parity["ready"]:
        blockers.insert(0, "the running deployment is not dev's: deploy dev first, so C0 starts without the change")
    verdict = ("deployment_required" if not parity["ready"] else ("not_ready" if blockers else "ready_for_live"))
    report["blockers"], report["verdict"] = blockers, verdict
    run.setdefault("readiness_history", []).append({"at": time.time(), "verdict": verdict, "blockers": blockers})
    run["readiness"] = report
    return report


def _require(run: dict[str, Any], args: argparse.Namespace, client: Any) -> dict[str, Any]:
    readiness = run.get("readiness") or {}
    if readiness.get("verdict") != "ready_for_live":
        raise SystemExit("readiness is not ready_for_live in this run file")
    if bool(args.dry_run) != bool(run.get("dry_run")):
        raise SystemExit("readiness and this phase disagree about --dry-run")
    if int(client.current_operation_id) != int(readiness["operation"]):
        raise SystemExit("the current operation is not the one readiness recorded")
    if not args.dry_run:
        gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True)
        if gate.returncode != 0:
            raise SystemExit("sage-line check-attempt refused: " + gate.stdout.strip()[-400:])
    return readiness


async def _request_status(client: Any, request_id: Any) -> str:
    if request_id is None:
        return ""
    row = (await _base()._query(client, REQUEST_STATUS_QUERY, rid=int(request_id))).get("chat_request_by_pk") or {}
    return str(row.get("status") or "")


async def cmd_before_deploy(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("before_deploy"):
        raise SystemExit("before-deploy already ran for this attempt; it is never re-run")
    readiness = _require(run, args, client)
    skills = _skills()
    route = skills._dep().read_route(Path(args.route_file))
    started = time.time()
    before: dict[str, Any] = {"started_at": started}
    run["before_deploy"] = before
    run_path = Path(args.run_file)
    skills._save(run_path, run)  # started: readiness is never re-run
    try:
        before["channel_C0"] = await _channel(client, route, "c0", full_output=False)
        budget = (Path(args.phoenix_db), int(readiness["baselines"]["phoenix"]), started)
        await _cell(client, before, "S0", before["channel_C0"], S0_TEXT, budget)
        before["status_S0"] = await _request_status(client, before.get("request_S0"))
    except Exception as error:  # noqa: BLE001 - recorded; run refuses without a completed S0
        before["error"] = f"{type(error).__name__}: {error}"[:300]
    finally:
        before["ended_at"] = time.time()
        skills._save(run_path, run)
    return before


async def _post_deploy(client: Any, run: dict[str, Any], args: argparse.Namespace,
                       route: dict[str, str]) -> dict[str, Any]:
    """Read-only, after the deploy: parity, Sage consuming, no open request, the route credential, the callback."""
    base, readiness = _base(), run["readiness"]
    source = readiness.get("parity_source") if run.get("dry_run") else {}
    containers = (await base._query(client, base.nc.READINESS_QUERY)).get("consuming_container") or []
    credential = await _credential(client, route)
    callback = await _callback(client, int(readiness["operation"]))
    report = {"at": time.time(), "parity": _parity(source or {}),
              "sage_container_running": bool(containers and containers[0].get("container_running")),
              "open_requests": (await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request") or [],
              "phoenix_health": _skills()._dep().phoenix_health(args.phoenix_url),
              "credential_source": credential["source"],
              "route_proof": {"ok": credential["ok"], "blockers": credential["blockers"]}, "callback": callback}
    blockers = [reason for ok, reason in (
        (report["parity"]["ready"], "the deployment does not match " + report["parity"]["tree"]),
        (report["sage_container_running"], "Sage container not consuming"),
        (not report["open_requests"], "open chat requests"),
        (report["phoenix_health"] == 200, "Phoenix down"),
        (callback.get("ok") and callback.get("display_id") == _mapping(readiness.get("callback")).get("display_id"),
         "the readiness callback is no longer live with powershell loaded")) if not ok]
    report["blockers"] = blockers + credential["blockers"]
    return report


async def _setup_task(client: Any, run: dict[str, Any], callback: int, run_path: Path) -> bool:
    """One powershell task through Mythic's API; its display id is recorded as soon as Mythic returns it. No retry."""
    base, ids = _base(), run["ids"]
    created = await base.nc.mythic.issue_task(mythic=client, command_name="powershell",
                                              parameters=setup_command(ids["nonce"]), callback_display_id=callback,
                                              wait_for_complete=False)
    ids["setup_task"] = int(created["display_id"])
    _skills()._save(run_path, run)
    deadline, row = time.time() + SETUP_SECONDS, {}
    while time.time() < deadline:
        rows = (await base._query(client, TASK_STATUS_QUERY, id=ids["setup_task"])).get("task") or []
        row = rows[0] if rows else {}
        if row.get("completed") is True:
            break
        await asyncio.sleep(3)
    ids["setup"] = {"status": row.get("status"), "completed": row.get("completed")}
    return row.get("completed") is True and not str(row.get("status") or "").casefold().startswith("error")


async def _independent_read(client: Any, task: Any) -> dict[str, Any]:
    """Task N's response rows through Mythic's API, each base64-decoded on its own, in row order."""
    if task is None:
        return {"display_id": None, "rows": []}
    rows = await _base().nc.mythic.get_all_task_output_by_id(mythic=client, task_display_id=int(task),
                                                             custom_return_attributes="id timestamp response_text")
    decoded = []
    for row in rows or []:
        try:
            text, error = base64.b64decode(str(row.get("response_text") or "")).decode("utf-8", "replace"), None
        except (binascii.Error, ValueError) as failure:
            text, error = "", type(failure).__name__
        decoded.append({"id": row.get("id"), "text": text, **({"decode_error": error} if error else {})})
    return {"display_id": int(task), "rows": decoded}


def _read_tools() -> list[str]:
    """Mythic tools Sage classifies `read_only` (mythic_tools.tool_safety)."""
    _skills()._sage()
    from ai.langgraph.mythic_tools import TOOL_SAFETY_READ_ONLY, MythicTools

    names = []
    for name in dir(MythicTools):
        try:
            if getattr(getattr(MythicTools, name), "_tool_safety", None) == TOOL_SAFETY_READ_ONLY:
                names.append(name)
        except Exception:  # noqa: BLE001 - an attribute that cannot be read is not a tool
            continue
    return sorted(names)


def _redacted(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items()
            if not (key.upper().endswith("API_KEY") or key.upper().startswith("AWS_") or "SECRET" in key.upper())}


async def capture(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base, skills = _base(), _skills()
    baselines = run["readiness"]["baselines"]
    ids, before = run.get("ids") or {}, run.get("before_deploy") or {}
    channels = {int(value) for value in (before.get("channel_C0"), ids.get("channel_F"), ids.get("channel_D"))
                if value is not None}
    started = time.time()
    while time.time() - started < skills.SETTLE_SECONDS:
        if not (await base._query(client, base.OPEN_REQUESTS_QUERY)).get("chat_request"):
            break
        await asyncio.sleep(5)
    requests = []
    for request in (await base._query(client, skills.REQUESTS_QUERY, after=int(baselines["request"]))).get(
            "chat_request") or []:
        if int(request.get("channel_id") or 0) in channels:
            rows = (await base._query(client, skills.ROWS_QUERY, rid=int(request["id"]))).get("chat_message") or []
            requests.append({**request, "rows": rows})
    stored: dict[str, Any] = {}
    if ids.get("channel_F") is not None:
        channel = (await base._query(client, base.CHANNEL_QUERY, id=int(ids["channel_F"]))).get(
            "chat_channel_by_pk") or {}
        metadata = channel.get("ai_metadata")
        stored = _redacted(_mapping(_mapping(json.loads(metadata) if isinstance(metadata, str) else metadata)
                                    .get("config")))
    _sp, guarded = skills._sage()
    captured = {"requests": requests, "channel_F_config": stored,
                "tasks": (await base._query(client, skills.TASKS_QUERY, after=int(baselines["task"]))).get(
                    "task") or [],
                "payloads": (await base._query(client, skills.PAYLOADS_QUERY, after=int(baselines["payload"]))).get(
                    "payload") or [],
                "setup_output": await _independent_read(client, ids.get("setup_task")),
                "spans": read_spans(Path(args.phoenix_db), int(baselines["phoenix"])),
                "guarded_tools": sorted(guarded), "read_tools": _read_tools(), "captured_at": time.time()}
    return json.loads(json.dumps(captured, default=str))


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("run"):
        raise SystemExit("this attempt already ran; it is never re-run or resumed")
    before = run.get("before_deploy") or {}
    if not before.get("request_S0") or str(before.get("status_S0") or "").casefold() not in COMPLETED:
        raise SystemExit("C0's first request did not complete before the deploy; S1 cannot be read: start a new run "
                         "file")
    readiness = _require(run, args, client)
    skills = _skills()
    route = skills._dep().read_route(Path(args.route_file))
    run_path = Path(args.run_file)
    post = await _post_deploy(client, run, args, route)
    run.setdefault("post_deploy_history", []).append({"at": post["at"], "blockers": post["blockers"]})
    run["post_deploy"] = post
    if post["blockers"]:
        skills._save(run_path, run)
        raise SystemExit("not ready after the deploy (nothing was sent): " + "; ".join(post["blockers"]))
    run["ids"] = {"nonce": secrets.token_hex(6)}
    ids = run["ids"]
    started = time.time()
    run["run"] = {"started_at": started, "stopped": None}
    skills._save(run_path, run)  # started: never again
    phoenix = Path(args.phoenix_db)
    budget = (phoenix, int(readiness["baselines"]["phoenix"]), started)
    stopped = ""
    try:
        over = _over(skills._spent(skills.read_spans(phoenix, budget[1]), started))
        if over:
            stopped = f"budget reached before the setup task: {over}"
        elif not await _setup_task(client, run, int(readiness["callback"]["display_id"]), run_path):
            stopped = f"the setup task did not complete: {ids.get('setup')}"
        else:
            await asyncio.sleep(SPAN_SETTLE_SECONDS)
            prompt = PROMPT.format(task=ids["setup_task"])
            for name, text in (("F", prompt), ("D", prompt), ("S1", S1_TEXT)):
                # A request stopped at its ceiling leaves room for the next; only the attempt's own cap ends the run.
                over = _over(skills._spent(skills.read_spans(phoenix, budget[1]), started), CAPS)
                if over:
                    stopped = f"budget reached before {name}: {over}"
                    break
                if name == "S1":
                    channel = int(before["channel_C0"])
                else:
                    channel = await _channel(client, route, name.lower(), full_output=name == "F")
                    ids[f"channel_{name}"] = channel
                await _cell(client, ids, name, channel, text, budget)
                skills._save(run_path, run)
                await asyncio.sleep(SPAN_SETTLE_SECONDS)
    except Exception as error:  # noqa: BLE001 - recorded; verify reads what was captured
        stopped = f"{type(error).__name__}: {error}"[:300]
    finally:
        run["run"].update(ended_at=time.time(), stopped=stopped or None)
        try:
            run["capture"] = await capture(client, run, args)
            run["capture_sha256"] = hashlib.sha256(json.dumps(run["capture"], sort_keys=True).encode()).hexdigest()
            run["run"]["spent"] = skills._spent(run["capture"]["spans"], started)
        except Exception as error:  # noqa: BLE001
            run["run"]["capture_error"] = f"{type(error).__name__}: {error}"[:300]
        skills._save(run_path, run)
    return {"stopped": run["run"]["stopped"], "spent": run["run"].get("spent"), "ids": ids}


def cmd_verify(run: dict[str, Any]) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already verified; the result is read once")
    if not run.get("run"):
        raise SystemExit("this attempt never ran")
    captured = run.get("capture")
    if not captured:
        result = {"verdict": "not_run", "reason": "the capture is missing"}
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


async def _main(args: argparse.Namespace) -> int:
    skills = _skills()
    if args.command == "self-test":
        result = self_test()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    run_path = Path(args.run_file)
    run = skills._load(run_path)
    if args.command == "verify":
        result = cmd_verify(run)
        skills._save(run_path, run)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0
    client = await _base().nc.login()
    handler = {"readiness": cmd_readiness, "before-deploy": cmd_before_deploy, "run": cmd_run,
               "operation": cmd_operation}[args.command]
    try:
        result = await handler(client, run, args)
    finally:
        if args.command in ("readiness", "operation"):
            skills._save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("self-test", help="run the verifier self-test only (no Mythic, no Phoenix)")
    operation = sub.add_parser("operation", help="make an existing operation current, or switch back")
    operation.add_argument("--run-file", required=True)
    choice = operation.add_mutually_exclusive_group(required=True)
    choice.add_argument("--use", metavar="NAME", help="make this existing operation current")
    choice.add_argument("--restore", action="store_true", help="switch the account back to its previous operation")
    helps = {"readiness": "read-only checks and baselines, before the deploy",
             "before-deploy": "create C0 and send S0 on the deployment without the change (once)",
             "run": "after the deploy: the setup task, F, D and S1, then the capture (once)",
             "verify": "read the capture once and print the verdict"}
    for name in ("readiness", "before-deploy", "run", "verify"):
        command = sub.add_parser(name, help=helps[name])
        command.add_argument("--run-file", required=True, help="private owner-only attempt record (JSON)")
        if name == "verify":
            continue
        command.add_argument("--plan", required=True, help="the line's plan file, for sage-line check-attempt")
        command.add_argument("--phoenix-db", required=True, help="the deployed Sage's live phoenix.db (read-only)")
        command.add_argument("--route-file", required=True,
                             help="owner-only KEY=VALUE file with API_ENDPOINT and MODEL (no key)")
        command.add_argument("--dry-run", action="store_true",
                             help="a dry run on the deployment without the change: no sage-line check-attempt")
        if name in ("readiness", "run"):
            command.add_argument("--phoenix-url", default="http://127.0.0.1:6006")
        if name == "readiness":
            command.add_argument("--parity-root", default="", help="a clean checkout of dev, which the running "
                                                                   "deployment must match before the deploy")
            command.add_argument("--published-tag", default="",
                                 help="or: the container runs this release's published image, whose "
                                      "Payload_Type/sage must equal dev's")
    return parser


def main() -> None:
    args = _parser().parse_args()
    if args.command == "readiness" and not (args.parity_root or args.published_tag):
        raise SystemExit("readiness needs --parity-root (a clean checkout of dev) or --published-tag: C0 must start "
                         "on the deployment without the change")
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
