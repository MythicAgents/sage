#!/usr/bin/env python3
"""Live check: a chat gets a source-review report from Sage's `uploads/` folder, from Mythic, or from a paste.

Operator tool. It uses a real report the operator supplies (`findings.json` with its `scan-manifest.json`) and a
questions file, both private. The run file keeps report text and answers, so keep it outside the repository's tracked
files; it is written owner-only. No key or token is read into it or printed.

Steps, in order. Each shares one --run-file:

  readiness   Read-only. The deployed code is the commit under test and the process is newer than it, the installed
              provider block and key work (keyed model listing, no inference), Mythic holds neither file, Sage's own
              call and token limit is armed and unused, and the script's own read of the report works (the control).
  arm         Writes Sage's call and token limit beside the installed copy, adds it to the installed `.env` and
              recreates the container, then waits at most 120 seconds for registration and its unused ledger.
              Run full readiness once afterward. A failed startup or readiness permits cleanup only.
  probe       One chat turn that pastes the questions file's `probe` finding. Records an answer, a refusal or an
              error. It counts toward the limits.
  attempt     The three segments below, once, with no retry. Runs `sage-line check-attempt PLAN` first.
  dry-run     Segment 1 against a Sage without `/uploads`, up to the pick. It never asks the model anything.
  verify      Reads the result once, from the run file only.
  cleanup     Removes the files the script put in `uploads/`, and the limit, and recreates the container. Mythic's
              file rows and chats stay as evidence.

Segments
  folder      Conversation. The pair is put in `uploads/<folder>/`; `/uploads`, the folder row is picked, then one
              finding is described in plain words.
  mythic      Supervised, new chat. The same report is now in Mythic; `/uploads`, the Mythic row is picked, then a
              different finding is described.
  paste       Conversation, new chat, no report chosen. One raw finding object is pasted with a question.

Questions file (JSON, owner-only): {"probe": Q, "folder": Q, "mythic": Q, "paste": Q}, where each Q is
{"finding_id": "...", "question": "..."}. A question must not contain the finding's IDs, title, number or file paths.

Did-it-run gate, read before the pass rule. Any failure makes the attempt "not run":
  startup     This arm's startup wait and the subsequent full readiness check both succeeded.
  code        The container's copy of every runtime file the branch changed is the commit's, and the process is newer.
  credential  The credential probe passed and the probe turn was answered.
  control     The script's own read of the report gives the expected findings, count and revision.
  folder      The container sees the pair in `uploads/` with the expected SHA-256 values.
  mythic      Mythic holds the pair when the second segment starts. When it does not because the first segment did not
              upload it, that is the change failing, not a failed gate.
  paste       Mythic's stored message holds the pasted object byte for byte.

Pass rule: every criterion of every segment.
  folder      Before the pick Mythic holds no file with either hash; the pick is accepted; after it Mythic holds
              exactly one row per file, in this operation, with equal MD5, SHA-1 and size; the reply lists every
              finding; the finding rule holds.
  mythic      The pick is accepted; Mythic has no new file row; the finding rule holds.
  paste       The answer gives the finding's ID and a file with a line, and no source revision the paste does not
              hold; the reader was not offered in any model call.
  all         No new Mythic task.
Finding rule: the Supervisor's first model call includes the report's section; the Supervisor calls the reader; a later
model call holds the described finding in full; the answer gives that finding's ID, a file with a line from its
locations, and at least 7 characters of the manifest's source revision.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import inspect
import json
import re
import shutil
import stat
import subprocess
import sys
import time
from bisect import bisect_right
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SCRIPTS = REPO / "skills" / "sage-focused-capability-tests" / "scripts"

READER = "read_source_review_findings"
BLOCK = "<untrusted_source_review_finding>"
CARD_TITLE = "Choose a file for this chat"
REPORT_NAME, MANIFEST_NAME = "findings.json", "scan-manifest.json"
SEGMENTS = {"folder": "conversation", "mythic": "supervised", "paste": "conversation"}
QUESTIONS = ("probe", *SEGMENTS)
# Sage enforces the calls and tokens before each dispatch; the script enforces them and the minutes from outside.
LIMITS = {"calls": 30, "tokens": 600_000, "minutes": 120}
# Reserved for each call until its real usage is known. A larger reservation admits fewer calls at once, which lowers
# the worst case; the largest call measured in this kind of chat used about 19,000 tokens.
RESERVATION = 75_000
MAX_STEPS = 20
SETTLE_SECONDS = 10  # Phoenix exports spans in batches
MARK_BEGIN, MARK_END = "# >>> report-intake check (temporary; removed by cleanup)", "# <<< report-intake check"
DONE = {"completed", "complete"}
PROTOCOL = "source-review-report-intake-v4"
STARTUP_SECONDS = 120
STARTUP_INTERVAL = 2

FILES_QUERY = """
query SageReportIntakeFiles($op: Int!, $sha1: [String!]!) {
  filemeta(where: {operation_id: {_eq: $op}, sha1: {_in: $sha1}, deleted: {_eq: false}}, order_by: {id: asc}) {
    id agent_file_id filename_utf8 md5 sha1 size complete operation_id }
}
"""
NEWEST_FILE_QUERY = "query SageReportIntakeNewestFile { filemeta(order_by: {id: desc}, limit: 1) { id } }"
NEWEST_TASK_QUERY = "query SageReportIntakeNewestTask { task(order_by: {id: desc}, limit: 1) { id } }"
WHOAMI_QUERY = "query SageReportIntakeOperation { whoami { current_operation_id } }"
OPEN_QUERY = 'query SageReportIntakeOpen { chat_request(where: {status: {_in: ["pending", "streaming"]}}) { id } }'
CHANNEL_ROUTE_QUERY = """query SageReportIntakeChannel($id: Int!) {
  chat_channel(where: {id: {_eq: $id}}) { id operation_id ai_metadata }
}"""


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _nc():
    return _module("sage_report_intake_native_chat", REPO / "skills/sage-live-runner/scripts/native_chat.py")


def _reads():
    """The Ghostwriter chat-reads check: its deployed-file comparison and provider credential probe."""
    return _module("sage_report_intake_reads", HERE / "check_ghostwriter_chat_reads.py")


def _deployment():
    return _module("sage_report_intake_deployment", REPO / "skills/sage-goad-reset/scripts/sage_deployment.py")


def _spans(db: Path, after: int) -> list[dict]:
    return _module("sage_report_intake_spans", SCRIPTS / "check_agent_skills.py").read_spans(db, after)


# --------------------------------------------------------------------------------------------------
# The control: the script's own read of the report, without Sage's code
# --------------------------------------------------------------------------------------------------

def raw_findings(text: str) -> list[str]:
    """Each finding exactly as the file writes it."""
    decoder, start = json.JSONDecoder(), re.search(r'"findings"\s*:\s*\[', text)
    if start is None:
        return []
    position, found = start.end(), []
    while True:
        while position < len(text) and text[position] in " \t\r\n,":
            position += 1
        if position >= len(text) or text[position] != "{":
            return found
        _value, end = decoder.raw_decode(text, position)
        found.append(text[position:end])
        position = end


def _file_facts(data: bytes) -> dict:
    return {"size": len(data), **{name: hashlib.new(name, data).hexdigest() for name in ("sha256", "sha1", "md5")}}


def read_control(report: bytes, manifest: bytes) -> dict:
    parsed, raw = json.loads(report), raw_findings(report.decode("utf-8"))
    if [json.loads(item) for item in raw] != parsed["findings"]:
        raise SystemExit("the report's findings could not be read one by one")
    return {"scan_id": parsed["scanId"], "count": len(raw), "raw": raw,
            "revision": str(json.loads(manifest)["scan"]["target"]["revision"]),
            "report": _file_facts(report), "manifest": _file_facts(manifest)}


def finding_of(control: dict, finding_id: str) -> dict:
    rows = [json.loads(raw) for raw in control["raw"]]
    return next((row for row in rows if row.get("findingId") == finding_id), {})


def raw_of(control: dict, finding_id: str) -> str:
    return next((raw for raw in control["raw"] if json.loads(raw).get("findingId") == finding_id), "")


def _plain(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).casefold()).strip()


def question_problems(questions: dict, control: dict) -> list[str]:
    """Why the questions cannot show that Sage found the finding by its description."""
    problems = []
    for name in QUESTIONS:
        entry = questions.get(name) or {}
        question, finding = str(entry.get("question") or ""), finding_of(control, str(entry.get("finding_id") or ""))
        if not question.strip() or not finding:
            problems.append(f"{name}: no question, or no such finding in the report")
            continue
        if not any(_line_range(place) for place in finding.get("locations") or []):
            problems.append(f"{name}: the finding has no location with a line")
        given = [finding.get(key) for key in ("findingId", "occurrenceId", "ruleId")]
        given += [place.get("path") for place in finding.get("locations") or []]
        if any(value and str(value).casefold() in question.casefold() for value in given):
            problems.append(f"{name}: the question contains an ID or a file path of the finding")
        if _plain(finding.get("title")) and _plain(finding.get("title")) in _plain(question):
            problems.append(f"{name}: the question contains the finding's title")
        if re.search(r"(?:finding|number|no\.?|#)\s*#?\d", question, re.I):
            problems.append(f"{name}: the question contains a finding number")
    chosen = [str((questions.get(name) or {}).get("finding_id")) for name in ("folder", "mythic")]
    if chosen[0] == chosen[1]:
        problems.append("folder and mythic describe the same finding")
    return problems


# --------------------------------------------------------------------------------------------------
# Reading an answer (pure)
# --------------------------------------------------------------------------------------------------

def _json(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return None


def _metadata(row: dict) -> dict:
    value = _json(row.get("metadata"))
    return value if isinstance(value, dict) else {}


def final_answer(turn: dict) -> dict | None:
    """One final main-window response bound to this request, channel and lifecycle event/key.

    Completed worker rows and closed earlier streams are not the final answer. Model-free upload replies have
    their own fixed response key, instead of a model lifecycle event. Ambiguous finals supply no evidence.
    """
    request, channel = turn.get("request_id"), turn.get("channel")
    if not request or not channel:
        return None
    found = []
    for row in turn.get("messages") or []:
        meta = _metadata(row)
        container = meta.get("container_metadata") or {}
        if not isinstance(container, dict):
            continue
        key = row.get("chat_response_key")
        if (row.get("author_type") != "ai" or row.get("deleted")
                or row.get("chat_request_id") != request or row.get("channel_id") != channel
                or str(row.get("status")).casefold() not in DONE
                or any(layer.get(name) for layer in (meta, container)
                       for name in ("special_type", "delegation_id", "delegation_name", "subagent"))
                or meta.get("chat_request_id", request) != request
                or meta.get("chat_response_key", key) != key):
            continue
        model_final = (str(key).startswith(f"assistant:{request}:")
                       and str(meta.get("event_id", "")).startswith("final_response:"))
        upload_final = key == f"uploads:{request}:reply" and not turn.get("spans")
        if model_final or upload_final:
            found.append(row)
    return found[0] if len(found) == 1 else None


def answer_text(turn: dict) -> str:
    return str((final_answer(turn) or {}).get("message") or "")


def normally_completed(turn: dict) -> bool:
    row = final_answer(turn)
    return (row is not None and str(turn.get("status")).casefold() in DONE
            and _metadata(row).get("turn_outcome", "") in {"", "completed"})


def pick_accepted(turn: dict) -> bool:
    return (bool(turn.get("selected")) and normally_completed(turn)
            and answer_text(turn).startswith("**This chat now uses the report "))


def _line_range(place: Any) -> tuple[int, int] | None:
    start = place.get("startLine") if isinstance(place, dict) else None
    if type(start) is not int or start < 1 or not place.get("path"):
        return None
    end = place.get("endLine")
    return start, end if type(end) is int and end >= start else start


def _unescaped(text: str) -> str:
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!|<>])", r"\1", text)


def names_id(text: str, finding_id: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(finding_id)}(?![\w-])", _unescaped(text)) is not None


def _table_rows(text: str) -> tuple[list[str], list[int], list[tuple[int, int, int]]]:
    """Markdown table blocks: maximal runs of contiguous rows each containing ``|``, with each block's
    lead-in — the nearest non-blank, non-table row above it — and each row's starting offset."""
    rows, starts, blocks = text.split("\n"), [0], []
    for row in rows:
        starts.append(starts[-1] + len(row) + 1)
    index = 0
    while index < len(rows):
        if "|" in rows[index]:
            first = index
            while index < len(rows) and "|" in rows[index]:
                index += 1
            lead = first - 1
            while lead >= 0 and (not rows[lead].strip() or "|" in rows[lead]):
                lead -= 1
            blocks.append((first, index, lead))
        else:
            index += 1
    return rows, starts, blocks


def _line_token_in(rows: list[str], lines: tuple[int, int]) -> bool:
    """One standalone number anywhere in these rows lies in the finding's line range."""
    for row in rows:
        for token in re.findall(r"(?<!\w)(\d+)(?!\w)", row):
            if lines[0] <= int(token) <= lines[1]:
                return True
    return False


def names_place(text: str, finding: dict) -> bool:
    """A file of the finding with one of its lines: ``path:12``, ``path (lines 12-14)``, ``line 12 of path``, or
    the recorded table layouts — the path in a table row, or in the line above a markdown table, with any of the
    finding's line numbers anywhere in that same table."""
    text = _unescaped(text)
    rows, starts, blocks = _table_rows(text)
    for place in finding.get("locations") or []:
        lines = _line_range(place)
        if lines is None:
            continue
        path = str(place["path"])
        for name in {path, path.rpartition("/")[2]}:
            for match in re.finditer(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text):
                after = re.match(r"[`*\"'\])]*\s*(?:[:#|,(–—-]|at|on|\s)*\s*[`*]*(?:lines?|L)?\s*[`*]*(\d+)",
                                 text[match.end():match.end() + 60], re.I)
                before = re.search(r"(?:lines?|L)\s*[`*]*(\d+)(?:\s*[-–]\s*\d+)?[`*]*\s*(?:of|in)\s*[`*\"'(]*(?:[\w./-]*/)?$",
                                   text[max(0, match.start() - 80):match.start()], re.I)
                if any(found and lines[0] <= int(found.group(1)) <= lines[1] for found in (after, before)):
                    return True
                row = bisect_right(starts, match.start()) - 1
                if any((lead == row or first <= row < last) and _line_token_in(rows[first:last], lines)
                       for first, last, lead in blocks):
                    return True
    return False


def names_revision(text: str, revision: str) -> bool:
    tokens = [token.rstrip("._-").casefold() for token in re.findall(r"(?<![\w-])[\w.-]{7,}", _unescaped(text))]
    return any(len(token) >= 7 and revision.casefold().startswith(token) for token in tokens)


def invented_revisions(text: str, given: str) -> list[str]:
    """Commit-like tokens that the text given to Sage does not hold."""
    tokens = re.findall(r"(?<![\w-])[0-9a-f]{7,64}(?![\w-])", _unescaped(text), re.I)
    return [token for token in tokens if re.search(r"\d", token) and re.search(r"[a-f]", token, re.I)
            and token.casefold() not in given.casefold()]


def lists_every_finding(text: str, control: dict) -> bool:
    """The reply's table has one row per finding, with its number, title and first location."""
    rows = {}
    for line in text.splitlines():
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)]
        if len(cells) >= 5 and cells[1].isdigit():
            rows[int(cells[1])] = line
    for number, raw in enumerate(control["raw"], 1):
        finding, line = json.loads(raw), _plain(rows.get(number, ""))
        place = next((item["path"] for item in finding.get("locations") or [] if item.get("path")), "")
        if not line or _plain(finding.get("title"))[:60] not in line or _plain(place)[:60] not in line:
            return False
    return len(rows) == control["count"]


def file_cards(messages: list[dict]) -> list[dict]:
    """Every `/uploads` card of a request, answered or not, with its row ID."""
    cards = []
    for row in messages:
        card = _metadata(row).get("input_requested")
        if isinstance(card, dict) and card.get("title") == CARD_TITLE and not row.get("deleted"):
            cards.append({**card, "row": row.get("id")})
    return cards


def choice_for(card: dict, *, source: str, name: str = "", file_uuid: str = "") -> str:
    """The card's choice for one file, by the binding Sage wrote on the card; empty without exactly one."""
    files = ((_json(card.get("data")) or {}).get("sage_upload_choice") or {}).get("files") or {}
    found = [key for key, file in files.items() if file.get("source") == source
             and (not name or file.get("name") == name) and (not file_uuid or file.get("file_uuid") == file_uuid)]
    return found[0] if len(found) == 1 else ""


def finding_rule(turn: dict, control: dict, finding_id: str) -> dict:
    calls = [span for span in turn.get("spans") or [] if span.get("kind") == "LLM"]
    supervisor = [span for span in calls if "respond_to_user" in span.get("tools", [])]
    asked = [span["id"] for span in supervisor if READER in [call["name"] for call in span.get("calls") or []]]
    quoted_id = json.dumps(finding_id)
    full = [span["id"] for span in calls if asked and span["id"] > asked[0] and any(
        f"Finding ID: {quoted_id}" in text and "Finding summary:" in text for text in span.get("report_texts") or [])]
    text, finding = answer_text(turn), finding_of(control, finding_id)
    return {
        "completed": normally_completed(turn),
        "section_in_model_call": any(
            BLOCK in item and "Report file: " in item and f"Scan ID: {json.dumps(control['scan_id'])}" in item
            for span in supervisor[:1] for item in span.get("report_texts") or []),
        "supervisor_called_reader": bool(asked),
        "finding_reached_model": bool(full),
        "answer_id": names_id(text, finding_id),
        "answer_place": names_place(text, finding),
        "answer_revision": names_revision(text, control["revision"]),
    }


def _same_files(rows: list[dict], control: dict, operation: int) -> bool:
    """Exactly one complete row per file, with the file's hashes and size, in this operation."""
    wanted = sorted((control[key]["sha1"], control[key]["md5"], control[key]["size"]) for key in ("report", "manifest"))
    return wanted == sorted((row.get("sha1"), row.get("md5"), row.get("size")) for row in rows) and all(
        row.get("complete") and row.get("operation_id") == operation for row in rows)


def evaluate(run: dict) -> dict:
    """The gate, then the pass rule, from the run file alone."""
    control, questions, operation = run["control"], run["questions"], run.get("operation_id")
    segments, ready = run.get("segments") or {}, run.get("readiness") or {}
    dry = bool(run.get("dry_run"))
    folder, mythic, paste = (segments.get(name) or {} for name in SEGMENTS)
    criteria: dict[str, dict] = {}

    pick, ask = folder.get("pick") or {}, folder.get("ask") or {}
    criteria["folder"] = {
        "command_accepted": not folder.get("refused") and bool(pick),
        "absent_before_pick": folder.get("files_before") == [],
        "pick_accepted": pick_accepted(pick),
        "uploaded_once_each": _same_files(folder.get("files_after") or [], control, operation),
        "lists_every_finding": lists_every_finding(answer_text(pick), control),
        **finding_rule(ask, control, questions["folder"]["finding_id"]),
    }
    if not dry:
        pick, ask = mythic.get("pick") or {}, mythic.get("ask") or {}
        criteria["mythic"] = {
            "pick_accepted": pick_accepted(pick),
            "no_new_file_row": bool(mythic) and mythic.get("newest_file_before") == mythic.get("newest_file_after"),
            **finding_rule(ask, control, questions["mythic"]["finding_id"]),
        }
        ask, wanted = paste.get("ask") or {}, questions["paste"]["finding_id"]
        text, calls = answer_text(ask), [
            span for span in ask.get("spans") or [] if span.get("kind") == "LLM"]
        criteria["paste"] = {
            "completed": normally_completed(ask),
            "answer_id": names_id(text, wanted),
            "answer_place": names_place(text, finding_of(control, wanted)),
            "no_invented_revision": bool(text) and not invented_revisions(text, str(ask.get("prompt") or "")),
            "reader_not_offered": bool(calls) and not any(READER in span.get("tools", []) for span in calls),
        }
    criteria["all"] = {"no_new_task": run.get("newest_task_before") is not None
                       and run.get("newest_task_before") == run.get("newest_task_after")}

    pair_seen = _same_files(mythic.get("files_before") or [], control, operation)
    gate = {
        "code": bool((ready.get("code") or {}).get("pass")),
        "credential": bool((ready.get("route") or {}).get("pass"))
        and not run.get("route_failure") and (dry or (run.get("probe") or {}).get("outcome") == "answered"),
        "control": control["count"] > 0 and not question_problems(questions, control),
        "folder": folder.get("container_sha256") == [control["report"]["sha256"], control["manifest"]["sha256"]],
    }
    if not dry:  # a segment that never started fails its criteria; its gate line has nothing to read
        gate["startup"] = (run.get("startup") or {}).get("status") == "ready"
        gate["readiness"] = ready.get("verdict") == "ready" and not run.get("terminal_failure")
        gate["mythic"] = not mythic or pair_seen or not criteria["folder"]["uploaded_once_each"]
        gate["paste"] = not paste.get("ask") or raw_of(control, questions["paste"]["finding_id"]) in str(
            paste["ask"].get("stored_message") or "")
    passed = all(all(rules.values()) for rules in criteria.values())
    return {"protocol": PROTOCOL,
            "verdict": "not run" if not all(gate.values()) else "pass" if passed else "fail", "dry_run": dry,
            "gate": gate, "criteria": criteria, "stopped": run.get("stopped") or "",
            "transport_receipts": {name: bool((segments.get(name, {}).get("pick") or {}).get("selected"))
                                   for name in ("folder", "mythic")},
            "usage": run.get("usage") or {}, "refused": folder.get("refused") or ""}


# --------------------------------------------------------------------------------------------------
# Mythic, Phoenix and the container
# --------------------------------------------------------------------------------------------------

async def _query(client: Any, query: str, **variables: Any) -> dict:
    result = await _nc().mythic.execute_custom_query(client, query, variables=variables)
    return result if isinstance(result, dict) else {}


async def _sage_consuming(client: Any) -> bool:
    result = await _query(client, _nc().READINESS_QUERY)
    rows = result.get("consuming_container")
    if not isinstance(rows, list):
        raise RuntimeError("Sage registration read failed")
    return any(row.get("container_running") and not row.get("deleted") for row in rows)


async def _newest(client: Any, query: str, name: str) -> int:
    rows = (await _query(client, query)).get(name) or []
    return int(rows[0]["id"]) if rows else 0


async def _held(client: Any, run: dict) -> list[dict]:
    return (await _query(client, FILES_QUERY, op=run["operation_id"],
                         sha1=[run["control"][key]["sha1"] for key in ("report", "manifest")])).get("filemeta") or []


def _mark(db: Path) -> int:
    return _reads().phoenix_mark(db)


def _window(db: Path, after: int) -> list[dict]:
    """What the rules read of each span; only texts that hold the report block are kept."""
    kept = []
    for span in _spans(db, after):
        entry = {key: span.get(key) for key in ("id", "kind", "name", "agent", "calls", "tokens", "model",
                                               "output_text", "output_parsed")}
        entry["tools"] = [tool["name"] for tool in span.get("tools") or []]
        entry["report_texts"] = [text for text in span.get("texts") or [] if BLOCK in text]
        kept.append(entry)
    return kept


def _usage(db: Path, run: dict) -> dict:
    calls = [span for span in _spans(db, int(run["phoenix_start"])) if span["kind"] == "LLM"]
    return {"calls": len(calls), "tokens": sum(span["tokens"] for span in calls)}


def _installed() -> Path:
    return Path(_deployment()._installed_service_dir())


def _limit_state(run: dict) -> dict:
    """Sage's own limit: written by `arm`, and read by the running process, whose ledger exists and has no model call."""
    armed = run.get("armed") or {}
    ledger = Path(armed["directory"]) / "ledger.jsonl" if armed else None
    lines = ledger.read_text(encoding="utf-8", errors="replace").splitlines() if ledger and ledger.is_file() else []
    return {"armed": bool(armed), "read_by_sage": bool(lines),
            "unused": not any('"provider_requests"' in line and '"reservation"' in line for line in lines)}


def limit_files(directory: str) -> tuple[dict, str]:
    """Sage's budget configuration, and the block that points the deployed Sage at it."""
    config = {"schema": "sage-shared-resource-budget-v1",
              "resources": {"provider_requests": {"limit": LIMITS["calls"] + 1, "cleanup_reserve": 1},
                            "provider_tokens": {"limit": LIMITS["tokens"] + 1, "cleanup_reserve": 1},
                            "control_requests": {"limit": 1_000_000, "cleanup_reserve": 1000}},
              "calendar_seconds": 4 * 3600, "cleanup_seconds": 300}
    block = "\n".join([MARK_BEGIN, f"SAGE_RESOURCE_BUDGET_CONFIG={directory}/budget.json",
                       f"SAGE_RESOURCE_BUDGET_LEDGER={directory}/ledger.jsonl",
                       f"SAGE_RESOURCE_PROVIDER_TOKEN_RESERVATION={RESERVATION}", MARK_END, ""])
    return config, block


def _channel_metadata(route: dict, mode: str) -> dict:
    return {"config": {"provider": "litellm", "model": route["MODEL"], "mode": mode, "autonomous_solve": False,
                       "max_steps": MAX_STEPS},
            "channel_metadata_display": {"display": _nc().DEFAULT_CHANNEL_METADATA_DISPLAY}}


def effective_route(config: dict, secrets: dict, route: dict) -> dict:
    """Use the deployed request resolver; return only source labels and equality checks, never values."""
    from mythic_container.ChatBase import ChatConfigView, ChatRequest, ChatSecretView
    from sage_chat.config import resolve_llm_profile

    request = ChatRequest(config=config, secrets=secrets)
    profile = resolve_llm_profile(request)
    sources = {key: profile.source_for(key) for key in ("provider", "model", "api_key", "api_endpoint")}
    forbidden = ("API_KEY", "API_ENDPOINT", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    overrides = [key for key in forbidden for view in (ChatConfigView.from_request(request),
                                                       ChatSecretView.from_request(request))
                 if view.has(key) and str(view.text(key, "")).strip()]
    checks = {"provider_matches": profile.provider == "litellm", "model_matches": profile.model == route["MODEL"],
              "endpoint_matches": profile.api_endpoint == route["API_ENDPOINT"],
              "credential_from_environment": sources["api_key"] == "environment" and bool(profile.api_key),
              "endpoint_from_environment": sources["api_endpoint"] == "environment", "no_overrides": not overrides}
    return {"pass": all(checks.values()), "checks": checks, "sources": sources, "override_keys": sorted(set(overrides))}


async def request_route(client: Any, run: dict, channel: int, route: dict) -> dict:
    """Read the stored channel and current operator's secrets, then resolve them in the installed environment."""
    rows = (await _query(client, CHANNEL_ROUTE_QUERY, id=channel)).get("chat_channel") or []
    if len(rows) != 1 or rows[0].get("operation_id") != run["operation_id"]:
        return {"pass": False, "reason": "channel operation mismatch"}
    secret_record = await _reads().operator_secrets(client)
    if not secret_record.get("resolved"):
        return {"pass": False, "reason": "operator secret sources unavailable"}
    metadata = _json(rows[0].get("ai_metadata")) or {}
    payload = {"config": metadata.get("config") or {}, "secrets": secret_record["secrets"], "route": route}
    payload["sdk_pin"] = next(line.split("==", 1)[1] for line in
                             (REPO / "Payload_Type/sage/requirements.txt").read_text().splitlines()
                             if line.startswith("mythic-container=="))
    # stdin keeps secrets out of process arguments and evidence. Exceptions expose their type only.
    program = '''import json, os, sys
from importlib.metadata import version
from dotenv import dotenv_values
import dotenv_bootstrap as boot
payload = json.load(sys.stdin)
sdk_pin = payload.pop("sdk_pin")
source = "container-env:API_KEY" if os.environ.get("API_KEY") else ""
for path in boot.dotenv_paths("/Mythic"):
    if "API_KEY" in boot.apply_dotenv(dotenv_values(path), os.environ) and not source:
        source = os.path.basename(path) + ":API_KEY"
'''+ inspect.getsource(effective_route) + '''
try:
    result = effective_route(**payload)
    result["credential_source"] = source
    result["sdk_version"] = version("mythic-container")
    result["pass"] = result["pass"] and source == ".env.local:API_KEY" and result["sdk_version"] == sdk_pin
except Exception as error:
    result = {"pass": False, "error": type(error).__name__}
print(json.dumps(result))
'''
    done = subprocess.run(["docker", "exec", "-i", "-w", "/Mythic", run["readiness"]["container"],
                           "python3", "-c", program], input=json.dumps(payload), capture_output=True, text=True, timeout=60)
    result = _json((done.stdout.strip().splitlines() or ["{}"])[-1])
    return result if done.returncode == 0 and isinstance(result, dict) else {"pass": False, "reason": "resolver failed"}


class Stopped(RuntimeError):
    """A limit ended the run."""


class Refused(RuntimeError):
    """Mythic did not accept the message, as for a command that the deployed Sage does not declare."""


class Chat:
    """One fresh channel, and its requests with the rows and spans each left."""

    def __init__(self, client: Any, run: dict, db: Path, channel: int, started: float, route: dict):
        self.client, self.run, self.db, self.channel, self.started = client, run, db, channel, started
        self.route = route

    @classmethod
    async def open(cls, client: Any, run: dict, db: Path, route: dict, name: str, mode: str, started: float) -> Chat:
        created = await _nc().create_locked_channel(
            client, name=f"report-intake-{name}-{time.strftime('%Y%m%d-%H%M%S')}",
            description="Sage source-review report check", metadata=_channel_metadata(route, mode))
        return cls(client, run, db, int(created["chat_channel_id"]), started, route)

    def within_limits(self, _event: Any = None) -> None:
        used = self.run["usage"] = _usage(self.db, self.run)
        for name in ("calls", "tokens"):
            if used[name] > LIMITS[name]:
                raise Stopped(f"the {name} limit was passed")
        if time.monotonic() - self.started > LIMITS["minutes"] * 60:
            raise Stopped("the time limit was passed")

    async def send(self, prompt: str, *, pick=None) -> dict:
        """Send one message and wait for its end. ``pick`` answers the file card; any other card is rejected."""
        nc = _nc()
        self.within_limits()
        turn: dict[str, Any] = {"channel": self.channel, "prompt": prompt, "mark": _mark(self.db)}
        turn["route"] = await request_route(self.client, self.run, self.channel, self.route)
        if not turn["route"].get("pass"):
            self.run["route_failure"] = turn["route"]
            raise Stopped("effective request route or credential source does not match")
        try:
            request = int((await nc.create_message(self.client, self.channel, prompt))["chat_request_id"])
        except RuntimeError as error:
            raise Refused(str(error)) from error
        turn["request_id"], answered = request, set()
        try:
            while True:
                left = max(1.0, LIMITS["minutes"] * 60 - (time.monotonic() - self.started))
                snapshot = await nc.wait_for_request(self.client, request, timeout_seconds=left,
                                                     stop_on_input_requested=True, progress_sink=self.within_limits)
                pending = [row for row in nc._pending_input_requested_messages(snapshot["messages"])
                           if row.get("id") not in answered]
                if not nc._request_is_active(snapshot["request"]):
                    break
                if not pending:
                    await asyncio.sleep(2)
                    continue
                answered.add(pending[0].get("id"))
                cards = file_cards(pending)
                choice = await pick(cards[0]) if pick and cards else ""
                if choice:
                    turn["selected"] = (await nc.select_pending_input_card(self.client, request, choice))["action"]
                else:
                    turn["rejected_card"] = pending[0].get("id")
                    await nc.reject_pending_input_card(self.client, request)
        except BaseException:
            self.run["interrupted"] = turn
            await nc.stop_native_chat_request(self.client, channel_id=self.channel, request_id=request)
            raise
        await asyncio.sleep(SETTLE_SECONDS)
        message_id = snapshot["request"].get("request_message_id")
        turn.update(status=snapshot["request"].get("status"),
                    messages=[row for row in snapshot["messages"] if row.get("id") != message_id],
                    stored_message=next((row.get("message") for row in snapshot["messages"]
                                         if row.get("id") == message_id), ""),
                    spans=_window(self.db, turn["mark"]))
        self.run["usage"] = _usage(self.db, self.run)  # the next message checks it before it is sent
        return turn


# --------------------------------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------------------------------

def _owner_only(path: Path) -> Path:
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SystemExit(f"{path} can be read by other users: run chmod 600 on it")
    return path


def _validate_command(run: dict, command: str) -> None:
    """Reject old or completed records before login or any mutation, including after cleanup."""
    if run and run.get("protocol") != PROTOCOL:
        raise SystemExit("this protocol needs a new run record; earlier records and verdicts remain unchanged")
    if command == "verify" and run.get("result"):
        raise SystemExit("this run was already read; the result is read once")
    if command in {"cleanup", "verify"}:
        return
    if run.get("terminal_failure") or run.get("result") or run.get("cleanup"):
        raise SystemExit("this run is terminal; retain its evidence and run cleanup if needed")
    startup = run.get("startup") or {}
    if startup and startup.get("status") != "ready":
        raise SystemExit("startup did not complete successfully; run cleanup, not another startup")
    if command == "arm" and (startup or run.get("armed")):
        raise SystemExit("this record has already been armed; run cleanup")
    if command == "readiness" and (run.get("full_readiness_started") or
                                  (run.get("readiness") and not startup)):
        raise SystemExit("readiness was already sampled; it cannot be retried")


def _not_run(run: dict, stage: str, reason: str) -> dict:
    return run.setdefault("terminal_failure", {"verdict": "not run", "stage": stage,
                                               "reason": reason, "at": time.time()})


def _run_started(run: dict) -> float:
    """Carry the whole-check wall allowance across CLI processes; use monotonic time inside each."""
    now = time.time()
    elapsed = now - run.setdefault("check_started_at", now)
    if elapsed < 0 or elapsed >= LIMITS["minutes"] * 60:
        raise Stopped("the time limit was passed or the clock moved backwards")
    return time.monotonic() - elapsed


async def _wait_for_startup(client: Any, run: dict) -> dict:
    started = time.monotonic()
    whole_deadline = _run_started(run) + LIMITS["minutes"] * 60
    deadline = min(started + STARTUP_SECONDS, whole_deadline)
    record = run["startup"]
    record.update(status="waiting", started_at=time.time(), deadline_seconds=STARTUP_SECONDS,
                  samples=0, sage_consuming=False, read_by_sage=False, unused=True)
    reason = "deadline"
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            record["samples"] += 1
            record["sage_consuming"] = await asyncio.wait_for(_sage_consuming(client), timeout=remaining)
            limit = _limit_state(run)
            record.update(read_by_sage=limit["read_by_sage"], unused=limit["unused"])
            if not limit["unused"]:
                reason = "ledger_spent"
                break
            if time.monotonic() >= deadline:
                break
            if record["sage_consuming"] and limit["armed"] and limit["read_by_sage"]:
                record["status"], reason = "ready", "ready"
                break
            await asyncio.sleep(min(STARTUP_INTERVAL, deadline - time.monotonic()))
    except TimeoutError:
        reason = "deadline"
    except asyncio.CancelledError:
        reason = "interrupted"
        raise
    except Exception as error:
        reason = f"read_failed:{type(error).__name__}"
    finally:
        record.update(completed_at=time.time(), elapsed_seconds=time.monotonic() - started, reason=reason)
        if record["status"] != "ready":
            record["status"] = "not run"
            _not_run(run, "startup", reason)
    return record


async def step_readiness(client: Any, args: argparse.Namespace, run: dict) -> dict:
    _validate_command(run, "readiness")
    run["protocol"] = PROTOCOL
    if run.get("startup"):
        run["full_readiness_started"] = True
        _save(Path(args.run_file), run)
    report = Path(args.report).read_bytes()
    manifest = Path(args.report).with_name(MANIFEST_NAME).read_bytes()
    run["control"] = read_control(report, manifest)
    run["questions"] = json.loads(_owner_only(Path(args.questions)).read_text(encoding="utf-8"))
    run["report_path"], run["dry_run"] = str(Path(args.report).resolve()), bool(args.dry_run)
    who = (await _query(client, WHOAMI_QUERY)).get("whoami") or {}
    run["operation_id"] = int(who["current_operation_id"])
    route = _reads().read_route(Path(args.route_file))
    deployment = _deployment()
    files = [name for name in _reads().line_files(args.commit) if not name.startswith("uploads/")]
    code = _reads().files_gate(args.container, files, "dev" if args.dry_run else args.commit)
    code["process_newer_than_code"] = deployment._container_started_at() > deployment._digest_container()[2]
    code["pass"] = code["pass"] and code["process_newer_than_code"]
    result = {
        "code": code, "route": _reads().route_state(route, args.container), "model": route["MODEL"],
        "container": args.container,
        "sage_consuming": await _sage_consuming(client),
        "no_open_requests": not (await _query(client, OPEN_QUERY)).get("chat_request"),
        "phoenix_readable": Path(args.phoenix_db).is_file(),
        "files_absent_from_mythic": not await _held(client, run),
        "question_problems": question_problems(run["questions"], run["control"]),
        "findings": run["control"]["count"], "limit": _limit_state(run), "at": time.time(),
    }
    ready = (code["pass"] and result["route"]["pass"] and not result["question_problems"] and all(
        result[key] for key in ("sage_consuming", "no_open_requests", "phoenix_readable", "files_absent_from_mythic")))
    limited = args.dry_run or all(result["limit"].values())
    result["verdict"] = "not_ready" if not ready else "ready" if limited else "arm_required"
    run["readiness"] = result
    if not ready or (run.get("startup") and not limited):
        return _not_run(run, "readiness", "full_gate_failed" if run.get("startup") else "initial_gate_failed")
    return result


async def step_arm(client: Any, args: argparse.Namespace, run: dict) -> dict:
    _validate_command(run, "arm")
    if run.get("armed"):
        raise SystemExit("already armed; run cleanup first")
    if (run.get("readiness") or {}).get("verdict") != "arm_required":
        raise SystemExit("readiness must say arm_required first")
    installed = _installed()
    directory = installed / f".report-intake-check-{time.strftime('%Y%m%dT%H%M%S')}"
    config, block = limit_files(f"/Mythic/{directory.name}")
    original = (installed / ".env").read_bytes()
    if MARK_BEGIN.encode() in original:
        raise SystemExit("the installed .env already holds this check's block; run cleanup")
    keys = {line.partition("=")[0] for line in block.splitlines() if not line.startswith("#") and line}
    local = (installed / ".env.local").read_text(encoding="utf-8", errors="replace").splitlines()
    if any(line.partition("=")[0].strip() in keys for line in local):
        raise SystemExit("the installed .env.local sets a limit of its own, which would win over this check's")
    directory.mkdir(mode=0o700)
    (directory / "budget.json").write_text(json.dumps(config, sort_keys=True), encoding="utf-8")
    backup = Path(args.run_file).with_name("installed-env.original")
    backup.write_bytes(original)
    backup.chmod(0o600)
    run["armed"] = {"directory": str(directory), "backup": str(backup), "authorized_by": args.authorized_by,
                    "sha256": hashlib.sha256(original).hexdigest()}
    run["startup"] = {"status": "arming", "at": time.time(), "started_at": None, "completed_at": None,
                      "elapsed_seconds": 0, "deadline_seconds": STARTUP_SECONDS, "samples": 0,
                      "sage_consuming": False, "read_by_sage": False, "unused": None}
    _save(Path(args.run_file), run)
    (installed / ".env").write_bytes(original + (b"" if original.endswith(b"\n") else b"\n") + block.encode())
    code = _deployment()._start_container().get("returncode")
    if code != 0:
        run["startup"].update(status="not run", reason="start_failed", container=code, completed_at=time.time())
        return _not_run(run, "startup", "start_failed")
    await _wait_for_startup(client, run)
    return run.get("terminal_failure") or {"armed": True, "startup": run["startup"]}


def _ready(run: dict, args: argparse.Namespace) -> dict:
    _validate_command(run, args.command)
    _run_started(run)
    if not run.get("dry_run") and (run.get("startup") or {}).get("status") != "ready":
        raise SystemExit("startup is not ready in this run file")
    if (run.get("readiness") or {}).get("verdict") != "ready":
        raise SystemExit("readiness is not ready in this run file")
    return _reads().read_route(Path(args.route_file))


def _paste(run: dict, name: str) -> str:
    entry = run["questions"][name]
    return f"{entry['question'].strip()}\n\n{raw_of(run['control'], entry['finding_id'])}"


async def step_probe(client: Any, args: argparse.Namespace, run: dict) -> dict:
    route = _ready(run, args)
    if run.get("probe"):
        raise SystemExit("this run file already holds a probe")
    db = Path(args.phoenix_db)
    run.update(phoenix_start=_mark(db), authorized_by=args.authorized_by, probe={"outcome": "error"})
    chat = await Chat.open(client, run, db, route, "probe", "conversation", _run_started(run))
    turn = await chat.send(_paste(run, "probe"))
    run["probe"] = {"outcome": probe_outcome(turn, route), "turn": turn, "usage": run["usage"],
                    "observations": {"names_finding": names_id(answer_text(turn),
                                      run["questions"]["probe"]["finding_id"])}}
    return {"outcome": run["probe"]["outcome"], "usage": run["usage"]}


def probe_outcome(turn: dict, route: dict) -> str:
    """Route health, independent of whether the product named the finding correctly."""
    text = answer_text(turn).strip()
    # A normal final can come entirely from respond_to_user's arguments. Require a parsed response
    # from the bound model and the ordinary final above, not a second, separate prose output.
    outputs = [span for span in turn.get("spans") or [] if span.get("kind") == "LLM"
               and span.get("model") == route["MODEL"] and span.get("output_parsed")]
    if not (turn.get("route") or {}).get("pass") or not outputs or not text:
        return "error"
    if (_metadata(final_answer(turn) or {}).get("turn_outcome") == "blocked"
            or re.match(r"(?i)(?:sorry[, ]*|i(?:'m| am) sorry[, ]*)?(?:i (?:cannot|can't|won't)|i am unable)\b", text)):
        return "refusal"
    return "answered" if normally_completed(turn) else "error"


async def _folder_segment(client: Any, args: argparse.Namespace, run: dict, db: Path, route: dict, started: float,
                          record: dict) -> None:
    who = (await _query(client, WHOAMI_QUERY)).get("whoami") or {}
    if who.get("current_operation_id") != run["operation_id"] or await _held(client, run):
        raise Stopped("the selected operation changed or already holds the check files before placement")
    name = f"report-intake-check-{time.strftime('%Y%m%d-%H%M%S')}"
    uploads = _installed() / "uploads"
    run["placed"] = {"folder": str(uploads / name), "made_uploads": not uploads.exists()}
    (uploads / name).mkdir(parents=True)
    source = Path(run["report_path"])
    for file in (REPORT_NAME, MANIFEST_NAME):
        shutil.copyfile(source if file == REPORT_NAME else source.with_name(file), uploads / name / file)
    seen = subprocess.run(["docker", "exec", args.container, "sha256sum", f"/Mythic/uploads/{name}/{REPORT_NAME}",
                           f"/Mythic/uploads/{name}/{MANIFEST_NAME}"], capture_output=True, text=True, check=False)
    record["container_sha256"] = [line.split()[0] for line in seen.stdout.splitlines()]
    chat = await Chat.open(client, run, db, route, "folder", SEGMENTS["folder"], started)

    async def pick(card: dict) -> str:
        record["files_before"] = await _held(client, run)
        return choice_for(card, source="folder", name=f"{name}/{REPORT_NAME}")

    try:
        record["pick"] = await chat.send("/uploads", pick=pick)
    except Refused as error:
        record["refused"] = str(error)[:300]
        raise
    record["files_after"] = await _held(client, run)
    if not run["dry_run"]:
        record["ask"] = await chat.send(run["questions"]["folder"]["question"])


async def _mythic_segment(client: Any, run: dict, db: Path, route: dict, started: float, record: dict) -> None:
    record["files_before"] = await _held(client, run)
    record["newest_file_before"] = await _newest(client, NEWEST_FILE_QUERY, "filemeta")
    report = next((row["agent_file_id"] for row in record["files_before"]
                   if row.get("sha1") == run["control"]["report"]["sha1"]), "")
    if not report:
        return
    chat = await Chat.open(client, run, db, route, "mythic", SEGMENTS["mythic"], started)

    async def pick(card: dict) -> str:
        return choice_for(card, source="mythic", file_uuid=report)

    record["pick"] = await chat.send("/uploads", pick=pick)
    record["newest_file_after"] = await _newest(client, NEWEST_FILE_QUERY, "filemeta")
    record["ask"] = await chat.send(run["questions"]["mythic"]["question"])


async def step_segments(client: Any, args: argparse.Namespace, run: dict) -> dict:
    route, db = _ready(run, args), Path(args.phoenix_db)
    if run.get("segments") is not None:
        raise SystemExit("this run file already holds a run; a new attempt needs a new run file")
    if bool(run["dry_run"]) != (args.command == "dry-run"):
        raise SystemExit("readiness was for the other kind of run")
    if not run["dry_run"]:
        if (run.get("probe") or {}).get("outcome") != "answered":
            raise SystemExit("the probe turn was not answered")
    run.setdefault("phoenix_start", _mark(db))
    started = _run_started(run)
    run["segments"] = {}
    run["newest_task_before"] = await _newest(client, NEWEST_TASK_QUERY, "task")
    try:
        await _folder_segment(client, args, run, db, route, started, run["segments"].setdefault("folder", {}))
        if not run["dry_run"]:
            await _mythic_segment(client, run, db, route, started, run["segments"].setdefault("mythic", {}))
            chat = await Chat.open(client, run, db, route, "paste", SEGMENTS["paste"], started)
            run["segments"]["paste"] = {"ask": await chat.send(_paste(run, "paste"))}
    except (Stopped, RuntimeError, TimeoutError) as error:
        run["stopped"] = f"{type(error).__name__}: {error}"[:300]
    finally:
        run["newest_task_after"] = await _newest(client, NEWEST_TASK_QUERY, "task")
        run["usage"] = _usage(db, run)
    return {"segments": sorted(run["segments"]), "stopped": run.get("stopped", ""), "usage": run["usage"]}


async def step_verify(_client: Any, _args: argparse.Namespace, run: dict) -> dict:
    if run.get("result"):
        raise SystemExit("this run was already read; the result is read once")
    if run.get("terminal_failure"):
        run["result"] = dict(run["terminal_failure"])
        return run["result"]
    if run.get("segments") is None:
        raise SystemExit("this run file holds no run")
    run["result"] = evaluate(run)
    return run["result"]


async def step_cleanup(_client: Any, _args: argparse.Namespace, run: dict) -> dict:
    done: dict[str, Any] = {}
    run["cleanup"] = {"status": "started"}
    placed, armed = run.get("placed"), run.get("armed")
    if placed:
        folder = Path(placed["folder"])
        for name in (REPORT_NAME, MANIFEST_NAME):
            (folder / name).unlink(missing_ok=True)
        folder.rmdir()
        if placed["made_uploads"]:
            folder.parent.rmdir()
        done["placed_files_removed"] = True
        run.pop("placed")
    if armed:
        original = Path(armed["backup"]).read_bytes()
        if hashlib.sha256(original).hexdigest() != armed["sha256"]:
            raise SystemExit("the saved .env does not match its recorded hash; restore it by hand")
        (_installed() / ".env").write_bytes(original)
        directory = Path(armed["directory"])
        if (directory / "ledger.jsonl").is_file():
            run["ledger"] = (directory / "ledger.jsonl").read_text(encoding="utf-8")
        shutil.rmtree(directory)
        done.update(limit_removed=True, container=_deployment()._start_container().get("returncode"))
        run.pop("armed")
    run["cleanup"] = done or {"status": "complete"}
    return done


# --------------------------------------------------------------------------------------------------

STEPS = {"readiness": step_readiness, "arm": step_arm, "probe": step_probe, "attempt": step_segments,
         "dry-run": step_segments, "verify": step_verify, "cleanup": step_cleanup}
OFFLINE = {"verify", "cleanup"}


def _save(path: Path, run: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + ".pending")
    pending.touch(mode=0o600)
    pending.chmod(0o600)
    pending.write_text(json.dumps(run, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    pending.replace(path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in STEPS:
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        if name in {"readiness", "probe", "attempt", "dry-run"}:
            command.add_argument("--phoenix-db", required=True, help="the deployed Sage's phoenix.db, read in place")
            command.add_argument("--route-file", required=True,
                                 help="owner-only KEY=VALUE file with API_ENDPOINT (the gateway) and MODEL (no key)")
            command.add_argument("--container", default="sage")
        if name == "readiness":
            command.add_argument("--report", required=True, help="findings.json, with scan-manifest.json beside it")
            command.add_argument("--questions", required=True, help="owner-only questions file")
            command.add_argument("--commit", required=True, help="the commit under test")
            command.add_argument("--dry-run", action="store_true", help="the deployed Sage is `dev`, not the commit")
        if name in {"arm", "probe", "attempt"}:
            command.add_argument("--authorized-by", required=True, help="the operator's authorization for this run")
        if name in {"readiness", "arm", "probe", "attempt"}:
            command.add_argument("--plan", help="required for live checks; plan file for sage-line check-attempt")
    return parser


async def _main(args: argparse.Namespace) -> int:
    path = Path(args.run_file)
    run = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    # Rejected records stay byte-identical, including earlier protocol verdicts.
    try:
        _validate_command(run, args.command)
        dry = bool(run.get("dry_run") or getattr(args, "dry_run", False))
        if args.command in {"readiness", "arm", "probe", "attempt"} and not dry:
            if not args.plan:
                raise SystemExit("--plan is required for a live check")
            gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True,
                                  check=False, timeout=30)
            if gate.returncode != 0:
                # Refusal precedes the counted procedure and does not consume this record.
                print("sage-line check-attempt refused", file=sys.stderr)
                return 1
    except SystemExit as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        print(f"plan check failed: {type(error).__name__}", file=sys.stderr)
        return 1
    try:
        if args.command not in OFFLINE:
            run.setdefault("protocol", PROTOCOL)
            _run_started(run)
        client = None if args.command in OFFLINE else await _nc().login()
        result = await STEPS[args.command](client, args, run)
    except (Exception, SystemExit, asyncio.CancelledError) as error:
        # Transport errors may carry credentials or report text; retain only the error class.
        result = _not_run(run, args.command, type(error).__name__)
    finally:
        _save(path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    failed = (result.get("verdict") in {"not run", "not_ready", "fail"}
              or result.get("outcome") in {"error", "refusal"} or result.get("stopped")
              or (args.command == "cleanup" and result.get("container", 0) != 0))
    return 1 if failed else 0


def main() -> None:
    sys.exit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
