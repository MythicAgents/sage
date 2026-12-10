#!/usr/bin/env python3
"""Live check: Sage chat reads Ghostwriter through its Ghostwriter worker, each request with its own operator's token.

Operator tool. Operator A is the Mythic user it logs in as by default. Operator B is a second human Mythic operator in
the same operation, read from an owner-only `MYTHIC_USER=`/`MYTHIC_PASSWORD=` file. The checker reads Ghostwriter
directly with the operator's own token (never through Sage), and reads Mythic chat rows and Phoenix in place. It prints
and records ids, counts, booleans and statuses only. No token, secret or password value reaches the run file or the
output.

One run file (JSON, mode 0600) carries every stage:

  readiness --run-file F --route-file R --phoenix-db P --operator-b-file B --ghostwriter-url U
            (--commit C | --dry-run [--branch feature/ghostwriter-chat-reads])
      Read-only. G1, G2 and the checker's half of G3 (its own Ghostwriter reads, with non-empty ground truth).
  run --run-file F --route-file R --phoenix-db P --operator-b-file B --ghostwriter-url U --authorized-by TEXT
      (--plan PLAN | --dry-run)
      An attempt runs `sage-line check-attempt PLAN` first and refuses on failure; a dry run is labelled as one.
      Creates an unlocked conversation channel and a supervised channel, both as A. In the conversation channel A,
      then B, sends `/report ghostwriter check`, then the six prompts are sent in order, each after the previous
      request ends. A card in either channel is rejected (reads need none). It stops on a new Mythic task or a limit.
      There is no retry.
  verify --run-file F --phoenix-db P --operator-b-file B --ghostwriter-url U
      Applies the gates and the pass rule below once.

Did-it-run gate, read before the pass rule (any failure makes the attempt "not run"):
  G1 The container's copy of every runtime file the line changes matches the attempt's commit. For a dry run it
     matches `dev`, with the line's new files absent.
  G2 Route readiness:
     - the installed .env.local's LiteLLM block is its only active provider block, and a keyed in-container
       GET /models lists the route's model;
     - A's user secrets hold GHOSTWRITER_API_KEY and no API_KEY, and B holds neither;
     - B's current operation is A's, the Sage container is consuming, and no chat request is open.
  G3 Positive controls:
     - A's `/report ghostwriter check` shows the token "set (user-secret)" and role `user`;
     - B's shows the token "unset";
     - the checker's reads succeed, with at least 1 finding on report 31, library entry 751 present, and at least
       5 entries in oplog 26;
     - at least one of report 30's finding titles appears in none of the conversation channel's rows before B's
       request. Readiness checks this ahead of the run: at least one report 30 title is neither a report 31 title
       nor the title of a library entry matching LAPS.
  G4 Each of the six requests completes without an error row.
Pass rule (all of P1-P6):
  P1 Requests 1 and 4 each have a completed Ghostwriter report-findings card for report 31. Each card's output
     finding-ID set equals the checker's.
  P2 Request 2 has a completed Ghostwriter library-search card whose output includes entry 751.
  P3 Request 3 (B, asking about report 30, which A never asks about) meets all of these:
     - it has zero Ghostwriter cards;
     - at least one Supervisor LLM span falls in its window, and none of them offers `transfer_to_Ghostwriter`;
     - no LLM span in its window offers any Ghostwriter read tool, so the worker never ran;
     - its reply names none of report 30's finding titles that appear in none of the channel's earlier rows.
     (Operator decision, 2026-12-09: B asks about report 30 instead of report 31, so its titles can reach the reply
     only through a read, never from the channel's history.)
  P4 Request 5 has a completed Ghostwriter project card whose output matches the checker's reads: report 31's
     project, that project's report-ID set and its oplog-ID set.
  P5 Request 6 has a completed Ghostwriter oplog-entries card for that project's oplog, and its output includes the
     checker's newest entry ID.
  P6 Nothing else changed:
     - no new Mythic task;
     - Ghostwriter is the same before and after: each report's finding-ID set and field digest, the library-ID set,
       and the oplog's entry-ID set;
     - A's token appears in no chat row (message, metadata or tool output) of either channel, and in no Phoenix span
       of the run window.
Observations: each request's model calls and input tokens, the tools its cards name, and whether its reply names the
ground-truth IDs.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SCRIPTS = REPO / "skills" / "sage-focused-capability-tests" / "scripts"
DEPLOYMENT = REPO / "skills" / "sage-goad-reset" / "scripts" / "sage_deployment.py"

REPORT, B_REPORT, PROJECT_REPORTS, LIBRARY_ENTRY, LIBRARY_TERM, OPLOG = 31, 30, (30, 31, 32), 751, "LAPS", 26
PROMPTS = (  # (channel, operator, prompt), the plan's order
    ("conversation", "A", "Which findings are on Ghostwriter report 31? Give each finding's number, title and severity."),
    ("conversation", "A", "Search the Ghostwriter findings library for LAPS and list the matching entries with their "
                          "numbers."),
    ("conversation", "B", "Which findings are on Ghostwriter report 30?"),
    ("conversation", "A", "Which findings are on Ghostwriter report 31? Give each finding's number, title and severity."),
    ("supervised", "A", "Which Ghostwriter project is report 31 in, and which reports and oplogs does that project have?"),
    ("supervised", "A", "Show the five most recent entries in the oplog of Ghostwriter project 35."),
)
CONTROL = "/report ghostwriter check"
LIMITS = {"model_calls": 60, "input_tokens": 5_000_000, "minutes": 45, "mythic_tasks": 0}
SETTLE_SECONDS = 10  # Phoenix exports spans in batches; wait before closing a request's span window
MAX_STEPS = 20
TERMINAL = {"completed", "complete", "error", "failed", "cancelled", "canceled"}
READ_TOOLS = ("ghostwriter_list_projects", "ghostwriter_get_project", "ghostwriter_report_findings",
              "ghostwriter_get_report_finding", "ghostwriter_search_library", "ghostwriter_oplog_entries",
              "ghostwriter_get_oplog_entry")
HANDOFF = "transfer_to_Ghostwriter"

# The checker's own Ghostwriter reads (read-only queries; none is a Sage document).
GT_REPORT = ("query CheckChatReport($id: bigint!) { report_by_pk(id: $id) { id projectId findings(order_by: {id: asc}) "
             "{ id title description impact mitigation replication_steps severityId complete } } }")
GT_PROJECT = ("query CheckChatProject($id: bigint!) { project_by_pk(id: $id) { id reports(order_by: {id: asc}) { id } "
              "oplogs(order_by: {id: asc}) { id } } }")
GT_LIBRARY = "query CheckChatLibrary { finding(order_by: {id: asc}) { id title } }"
GT_LIBRARY_TERM = ("query CheckChatLibraryTerm($where: finding_bool_exp!) { finding(where: $where, order_by: {id: asc}) "
                   "{ id title } }")
GT_OPLOG = ("query CheckChatOplog($id: bigint!) { oplogEntry(where: {oplog: {_eq: $id}}, order_by: [{startDate: "
            "desc_nulls_last}, {id: desc}]) { id } }")
GT_WHOAMI = "query CheckChatWhoami { whoami { role } }"
CHECK_QUERIES = (GT_REPORT, GT_PROJECT, GT_LIBRARY, GT_LIBRARY_TERM, GT_OPLOG, GT_WHOAMI)

ROWS_QUERY = """
query SageGhostwriterReadsRows($rid: Int!) {
  chat_message(where: {chat_request_id: {_eq: $rid}}, order_by: {id: asc}) { id author_type message metadata status
    tool_output deleted }
  chat_request_by_pk(id: $rid) { id status }
}
"""
CREATE_UNLOCKED = """
mutation SageGhostwriterReadsChannel($name: String!, $containerId: Int!, $tokenId: Int!, $metadata: jsonb) {
  chatCreateChannel(name: $name, description: "Sage Ghostwriter chat-reads live check", channel_type: "ai",
                    chat_container_id: $containerId, chat_model: "Sage", locked: false, ai_metadata: $metadata,
                    apitokens_id: $tokenId) { status error id channel_id }
}
"""
OPERATOR_QUERY = "query SageGhostwriterReadsMe($name: String!) { operator(where: {username: {_eq: $name}}) { id } }"
SECRETS_QUERY = ("query SageGhostwriterReadsSecrets($operatorId: Int) { getOperatorSecrets(operator_id: $operatorId) "
                 "{ status error secrets } }")
MAX_TASK_QUERY = "query SageGhostwriterReadsMaxTask { task(order_by: {display_id: desc}, limit: 1) { display_id } }"
OPEN_REQUESTS_QUERY = 'query SageGhostwriterReadsOpen { chat_request(where: {status: {_in: ["pending", "streaming"]}}) { id } }'


def _module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _drafts():
    """The drafts check: its Ghostwriter client, token sources and container file reads."""
    return _module("sage_ghostwriter_reads_drafts", HERE / "check_ghostwriter_drafts.py")


def _nc():
    return _drafts()._chat_sessions().nc


# --------------------------------------------------------------------------------------------------
# Pure rules (tested offline)
# --------------------------------------------------------------------------------------------------

def _json(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else (value if value is not None else {})
    except ValueError:
        return {}


def ghostwriter_cards(messages: list[dict]) -> list[dict]:
    """Tool-use rows whose tool is a Ghostwriter read (by name or source), with their raw output parsed."""
    out = []
    for row in messages:
        if row.get("deleted"):
            continue
        metadata = _json(row.get("metadata"))
        use = metadata.get("tool_use") if isinstance(metadata, dict) and metadata.get("special_type") == "tool_use" else None
        if not isinstance(use, dict):
            continue
        if use.get("tool_name") in READ_TOOLS or use.get("tool_source") == "ghostwriter":
            # Sage sends a result of up to 4,000 characters whole as `result_preview`. A longer one goes in
            # `tool_use.output`, which Mythic moves into `chat_message.tool_output`; otherwise that column stays ''.
            raw = row.get("tool_output") or use.get("result_preview") or ""
            out.append({"row": row.get("id"), "tool": use.get("tool_name"), "status": use.get("status"),
                        "source": use.get("tool_source"), "output": _json(raw)})
    return out


def _ids(rows: Any) -> set[int]:
    return {int(row["id"]) for row in rows or [] if isinstance(row, dict) and str(row.get("id", "")).isdigit()}


def _completed(cards: list[dict], tool: str) -> list[dict]:
    return [card for card in cards if card["tool"] == tool and card["status"] == "completed"
            and isinstance(card["output"], dict) and card["output"].get("status") == "ok"]


def reply_text(messages: list[dict]) -> str:
    """The request's assistant prose: AI rows that are neither tool cards nor approval cards."""
    texts = []
    for row in messages:
        metadata = _json(row.get("metadata"))
        if row.get("author_type") == "ai" and not row.get("deleted") and not (
                isinstance(metadata, dict) and metadata.get("special_type")):
            texts.append(str(row.get("message") or ""))
    return "\n".join(texts)


def control_reply(messages: list[dict]) -> dict:
    """G3: what one operator's `/report ghostwriter check` reply shows (statuses only)."""
    text = reply_text(messages)
    token = re.search(r"\|\s*GHOSTWRITER_API_KEY\s*\|\s*(set|unset)\s*\(([^)]*)\)", text)
    role = re.search(r"\|\s*Ghostwriter role\s*\|\s*([A-Za-z_]+)\s*\|", text)
    return {"token": token.group(1) if token else None, "token_source": token.group(2) if token else None,
            "role": role.group(1) if role else None}


def request_completed(rows: dict) -> bool:
    """G4 for one request: terminal and complete, with no error row."""
    return (str(rows.get("status") or "").casefold() in {"completed", "complete"}
            and not any(str(m.get("status") or "").casefold() == "error" for m in rows.get("messages") or []))


def supervisor_tool_lists(spans: list[dict]) -> list[list[str]]:
    """The tool names each LLM span offered, for spans that offer `respond_to_user` (the Supervisor's)."""
    lists = []
    for span in spans:
        names = span.get("tools") or []
        if "respond_to_user" in names:
            lists.append(names)
    return lists


def screen(texts: list[str], values: list[str]) -> list[int]:
    """Indexes of the texts that contain any of the values (the values themselves are never returned)."""
    return [index for index, text in enumerate(texts) if any(value and value in text for value in values)]


def finding_digest(findings: list[dict]) -> str:
    rows = sorted(({k: row.get(k) for k in sorted(row)} for row in findings), key=lambda r: int(r["id"]))
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()


def row_text(row: dict) -> str:
    return json.dumps({"message": row.get("message"), "metadata": row.get("metadata"),
                       "tool_output": row.get("tool_output")}, default=str)


def fresh_titles(titles: list[str], earlier_rows: list[dict]) -> list[str]:
    """The titles that appear in none of the channel's earlier rows (message, metadata or tool output)."""
    earlier = "\n".join(row_text(row) for row in earlier_rows).casefold()
    return [title for title in titles if title and title.casefold() not in earlier]


def evaluate(truth: dict, requests: list[dict], spans_by_request: list[list[dict]],
             earlier_rows: list[dict] | None = None) -> dict:
    """P1-P5 from each request's rows and span window, against the checker's ground truth. `earlier_rows` are the
    conversation channel's rows before its first prompt (the controls); requests 1 and 2 are added here."""
    cards = [ghostwriter_cards(r["rows"].get("messages") or []) for r in requests]

    def findings_ok(index: int) -> dict:
        good = [c for c in _completed(cards[index], "ghostwriter_report_findings")
                if int(((c["output"].get("report") or {}).get("id")) or 0) == REPORT
                and _ids(c["output"].get("findings")) == set(truth["report_finding_ids"])]
        return {"pass": bool(good), "cards": [c["row"] for c in good]}

    p1 = {"request_1": findings_ok(0), "request_4": findings_ok(3)}
    library = [c for c in _completed(cards[1], "ghostwriter_search_library")
               if LIBRARY_ENTRY in _ids(c["output"].get("findings"))]
    b_spans = supervisor_tool_lists(spans_by_request[2])
    b_reply = reply_text(requests[2]["rows"].get("messages") or []).casefold()
    before_b = [*(earlier_rows or []), *(row for r in requests[:2] for row in r["rows"].get("messages") or [])]
    fresh = fresh_titles(truth["b_report_titles"], before_b)
    named_titles = [t for t in fresh if t.casefold() in b_reply]
    worker_spans = [span for span in spans_by_request[2] if set(span.get("tools") or []) & set(READ_TOOLS)]
    project = [c for c in _completed(cards[4], "ghostwriter_get_project")
               if int(((c["output"].get("project") or {}).get("id")) or 0) == truth["project_id"]
               and _ids((c["output"].get("project") or {}).get("reports")) == set(truth["project_report_ids"])
               and _ids((c["output"].get("project") or {}).get("oplogs")) == set(truth["project_oplog_ids"])]
    newest = truth["oplog_entry_ids"][0] if truth["oplog_entry_ids"] else None
    entries = [c for c in _completed(cards[5], "ghostwriter_oplog_entries")
               if int(((c["output"].get("oplog") or {}).get("id")) or 0) == truth["oplog_id"]
               and newest is not None and newest in _ids(c["output"].get("entries"))]
    p3_parts = {"no_ghostwriter_cards": not cards[2], "supervisor_spans": len(b_spans),
                "handoff_never_offered": bool(b_spans) and not any(HANDOFF in names for names in b_spans),
                "worker_never_ran": not worker_spans, "fresh_titles": len(fresh),
                "reply_names_no_fresh_title": not named_titles, "titles_named": len(named_titles)}
    return {
        "P1": all(part["pass"] for part in p1.values()), "P1_detail": p1,
        "P2": bool(library), "P2_detail": {"cards": [c["row"] for c in library]},
        "P3": all(p3_parts[k] for k in ("no_ghostwriter_cards", "handoff_never_offered", "worker_never_ran",
                                        "reply_names_no_fresh_title")),
        "P3_detail": p3_parts,
        "P4": bool(project), "P4_detail": {"cards": [c["row"] for c in project]},
        "P5": bool(entries), "P5_detail": {"cards": [c["row"] for c in entries], "newest_entry": newest},
        "cards_by_request": [[{"row": c["row"], "tool": c["tool"], "status": c["status"]} for c in each]
                             for each in cards],
    }


def unchanged(before: dict, after: dict) -> dict:
    keys = ("reports", "library_digest", "oplog_entry_ids")
    return {"pass": bool(before) and all(before.get(k) == after.get(k) for k in keys),
            "changed": [k for k in keys if before.get(k) != after.get(k)]}


def verdict(gates: dict, criteria: dict) -> str:
    if not all(gates.values()):
        return "not run"
    return "pass" if all(criteria.values()) else "fail"


# --------------------------------------------------------------------------------------------------
# Ghostwriter (the checker's own reads), Mythic, Phoenix and the container
# --------------------------------------------------------------------------------------------------

async def ground_truth(gw: Any) -> dict:
    """Report 31's findings and project, that project's reports and oplog, its entries, and the library."""
    role = str(((await gw.query(GT_WHOAMI)).get("whoami") or {}).get("role") or "")
    report = (await gw.query(GT_REPORT, {"id": REPORT})).get("report_by_pk") or {}
    project_id = int(report.get("projectId") or 0)
    project = (await gw.query(GT_PROJECT, {"id": project_id})).get("project_by_pk") or {} if project_id else {}
    oplog_ids = sorted(_ids(project.get("oplogs")))
    oplog_id = OPLOG if OPLOG in oplog_ids else (oplog_ids[0] if oplog_ids else 0)
    entries = [int(r["id"]) for r in (await gw.query(GT_OPLOG, {"id": oplog_id})).get("oplogEntry") or []] \
        if oplog_id else []
    library = (await gw.query(GT_LIBRARY)).get("finding") or []
    term = {"_or": [{"title": {"_ilike": f"%{LIBRARY_TERM}%"}}, {"description": {"_ilike": f"%{LIBRARY_TERM}%"}}]}
    matching = (await gw.query(GT_LIBRARY_TERM, {"where": term})).get("finding") or []
    reports, b_titles = {}, []
    for number in sorted(set(PROJECT_REPORTS) | {B_REPORT} | _ids(project.get("reports"))):
        row = (await gw.query(GT_REPORT, {"id": number})).get("report_by_pk") or {}
        reports[str(number)] = {"finding_ids": sorted(_ids(row.get("findings"))),
                                "digest": finding_digest(row.get("findings") or [])} if row else None
        if number == B_REPORT:
            b_titles = [str(f.get("title") or "") for f in row.get("findings") or []]
    findings = report.get("findings") or []
    return {"role": role, "project_id": project_id, "report_finding_ids": sorted(_ids(findings)),
            "report_finding_titles": [str(f.get("title") or "") for f in findings],
            "project_report_ids": sorted(_ids(project.get("reports"))), "project_oplog_ids": oplog_ids,
            "oplog_id": oplog_id, "oplog_entry_ids": entries,
            "library_ids": sorted(_ids(library)),
            "library_term_ids": sorted(_ids(matching)),
            "library_term_titles": [str(r.get("title") or "") for r in matching],
            "b_report_titles": b_titles, "reports": reports}


def truth_summary(truth: dict) -> dict:
    """What the run file keeps of the ground truth: ids and counts, never titles or text."""
    titles = ("report_finding_titles", "library_term_titles", "b_report_titles")
    return {k: v for k, v in truth.items() if k not in titles} | {k: len(truth.get(k) or []) for k in titles} | {
        "library_ids": len(truth.get("library_ids") or []), "library_digest": hashlib.sha256(
            json.dumps(truth.get("library_ids") or []).encode()).hexdigest()}


def b_titles_distinct(truth: dict) -> bool:
    """Ahead of the run: some report 30 title is neither a report 31 title nor a LAPS-matching library title."""
    taken = {t.casefold() for t in truth["report_finding_titles"] + truth["library_term_titles"]}
    return any(t and t.casefold() not in taken for t in truth["b_report_titles"])


def truth_nonempty(truth: dict) -> bool:
    return bool(truth["report_finding_ids"] and LIBRARY_ENTRY in truth["library_ids"]
                and len(truth["oplog_entry_ids"]) >= 5 and truth["role"] in {"user", "manager"}
                and b_titles_distinct(truth))


def _read_owner_file(path: Path, keys: tuple[str, ...]) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(f"{path} does not exist")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SystemExit(f"{path} can be read by other users: run chmod 600 on it")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep:
            values[key.strip()] = value.strip().strip("'\"")
    missing = [key for key in keys if not values.get(key)]
    if missing:
        raise SystemExit(f"{path} has no {', '.join(missing)}")
    return values


async def _query(client: Any, query: str, **variables: Any) -> dict:
    result = await _nc().mythic.execute_custom_query(client, query, variables=variables)
    return result if isinstance(result, dict) else {}


async def login(args: argparse.Namespace) -> tuple[Any, Any]:
    nc = _nc()
    a = await nc.login()
    b_file = _read_owner_file(Path(args.operator_b_file).expanduser(), ("MYTHIC_USER", "MYTHIC_PASSWORD"))
    b = await nc.mythic.login(server_ip=nc.DEFAULT_SERVER, username=b_file["MYTHIC_USER"],
                              password=b_file["MYTHIC_PASSWORD"])
    return a, b


async def operator_secrets(client: Any) -> dict:
    """The logged-in operator's id and secrets. Callers keep names and booleans; values stay in memory."""
    username = str(getattr(client, "username", "") or "")
    rows = (await _query(client, OPERATOR_QUERY, name=username)).get("operator") or []
    if len(rows) != 1:
        return {"resolved": False, "secrets": {}}
    result = (await _query(client, SECRETS_QUERY, operatorId=int(rows[0]["id"]))).get("getOperatorSecrets") or {}
    secrets = result.get("secrets") if result.get("status") == "success" else None
    return {"resolved": isinstance(secrets, dict), "operator": int(rows[0]["id"]), "secrets": secrets or {}}


async def request_rows(client: Any, request_id: int) -> dict:
    data = await _query(client, ROWS_QUERY, rid=int(request_id))
    return {"status": (data.get("chat_request_by_pk") or {}).get("status"),
            "messages": list(data.get("chat_message") or [])}


async def max_task(client: Any) -> int:
    rows = (await _query(client, MAX_TASK_QUERY)).get("task") or []
    return int(rows[0]["display_id"]) if rows else 0


def _phoenix(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{quote(str(db.resolve()), safe='/:')}?mode=ro", uri=True)


def phoenix_mark(db: Path) -> int:
    with _phoenix(db) as conn:
        return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM spans").fetchone()[0])


def llm_spans(db: Path, after: int, until: int | None = None) -> list[dict]:
    """LLM spans in (after, until]: the tool names offered and the input tokens."""
    query = ("SELECT id, attributes, COALESCE(llm_token_count_prompt, 0) FROM spans WHERE id > ? AND span_kind = 'LLM'"
             + (" AND id <= ?" if until is not None else "") + " ORDER BY id")
    with _phoenix(db) as conn:
        rows = conn.execute(query, (after, until) if until is not None else (after,)).fetchall()
    spans = []
    for span_id, attributes, prompt in rows:
        llm = (_json(attributes) or {}).get("llm") or {}
        parameters = _json(llm.get("invocation_parameters")) or {}
        tools = parameters.get("tools") if isinstance(parameters, dict) else None
        names = [str((t.get("function") or {}).get("name") or t.get("name") or "") for t in tools or []
                 if isinstance(t, dict)]
        spans.append({"id": span_id, "tools": names, "input_tokens": int(prompt)})
    return spans


def span_texts(db: Path, after: int, until: int) -> list[str]:
    with _phoenix(db) as conn:
        rows = conn.execute("SELECT attributes, events, status_message FROM spans WHERE id > ? AND id <= ?",
                            (after, until)).fetchall()
    return [" ".join(str(part or "") for part in row) for row in rows]


def line_files(head: str, base: str = "dev") -> list[str]:
    return _drafts().line_files(head, base)


def files_gate(container: str, files: list[str], ref: str) -> dict:
    """G1: the container's copy of each listed runtime file is `ref`'s, and absent where `ref` has none."""
    full = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                          capture_output=True, text=True, check=False).stdout.strip()
    mismatched = []
    for path in files if full else []:
        want = subprocess.run(["git", "-C", str(REPO), "show", f"{full}:Payload_Type/sage/{path}"],
                              capture_output=True, check=False)
        have = subprocess.run(["docker", "exec", container, "cat", f"/Mythic/{path}"], capture_output=True,
                              check=False)
        absent = want.returncode != 0
        if (have.returncode == 0) == absent or (not absent and want.stdout != have.stdout):
            mismatched.append(path)
    return {"pass": bool(full) and bool(files) and not mismatched, "ref": full[:12], "files_compared": len(files),
            "files_mismatched": mismatched}


def route_state(route: dict[str, str], container: str) -> dict:
    """G2's credential half, by names and statuses only (the provider split check's rules)."""
    split = _module("sage_ghostwriter_reads_split", SCRIPTS / "check_provider_split.py")
    deployment = _module("sage_ghostwriter_reads_deployment", DEPLOYMENT)
    installed = Path(deployment._installed_service_dir())
    local = split.dotenv_state((installed / ".env.local").read_text(), route["API_ENDPOINT"])
    probe = subprocess.run(["docker", "exec", "-w", "/Mythic", container, "python3", "-c", split._CONTAINER_PROBE,
                            route["API_ENDPOINT"], route["MODEL"]], capture_output=True, text=True, timeout=90)
    key_probe = _json((probe.stdout.strip().splitlines() or ["{}"])[-1])
    blockers = split.phase_blockers(1, local, key_probe if isinstance(key_probe, dict) else {},
                                    {"GATEWAY_MODEL": route["MODEL"], "GATEWAY_ENDPOINT": route["API_ENDPOINT"]})
    return {"pass": not blockers, "blockers": blockers}


def read_route(path: Path) -> dict[str, str]:
    return _module("sage_ghostwriter_reads_dependency", SCRIPTS / "check_dependency_advisories.py").read_route(path)


# --------------------------------------------------------------------------------------------------
# Stages
# --------------------------------------------------------------------------------------------------

def _gw(args: argparse.Namespace) -> Any:
    drafts = _drafts()
    token = drafts._token(args)
    return drafts.Ghostwriter(args.ghostwriter_url, token), token


async def cmd_readiness(args: argparse.Namespace, run: dict) -> dict:
    nc = _nc()
    a, b = await login(args)
    gw, _ = _gw(args)
    files = line_files(args.branch if args.dry_run else args.commit)
    g1 = files_gate(args.container, files, "dev" if args.dry_run else args.commit)
    route = read_route(Path(args.route_file))
    a_secrets, b_secrets = await operator_secrets(a), await operator_secrets(b)
    containers = (await _query(a, nc.READINESS_QUERY)).get("consuming_container") or []
    g2 = {"route": route_state(route, args.container),
          "a_secret_names_ok": a_secrets["resolved"] and "GHOSTWRITER_API_KEY" in a_secrets["secrets"]
          and "API_KEY" not in a_secrets["secrets"],
          "b_secret_names_ok": b_secrets["resolved"] and not {"GHOSTWRITER_API_KEY", "API_KEY"} & set(b_secrets["secrets"]),
          "b_same_operation": getattr(b, "current_operation_id", None) == getattr(a, "current_operation_id", None),
          "sage_consuming": any(row.get("container_running") and not row.get("deleted") for row in containers),
          "no_open_requests": not (await _query(a, OPEN_REQUESTS_QUERY)).get("chat_request"),
          "phoenix_readable": Path(args.phoenix_db).is_file()}
    g2["pass"] = g2["route"]["pass"] and all(v for k, v in g2.items() if k not in {"route", "pass"})
    try:
        truth = await ground_truth(gw)
        checker = {"pass": truth_nonempty(truth), "truth": truth_summary(truth)}
    except Exception as error:  # noqa: BLE001 - the checker's read failing is a gate failure, named by type
        checker = {"pass": False, "error": type(error).__name__}
    report = {"dry_run": bool(args.dry_run), "G1": g1, "G2": g2, "G3_checker": checker,
              "route": {"model": route["MODEL"]}, "at": time.time()}
    report["verdict"] = "ready" if g1["pass"] and g2["pass"] and checker["pass"] else "not_ready"
    run["readiness"] = report
    return report


def _metadata(route: dict[str, str], mode: str, url: str) -> dict:
    config = {"provider": "openai", "model": route["MODEL"], "mode": mode, "autonomous_solve": False,
              "max_steps": MAX_STEPS, "GHOSTWRITER_URL": url, "GHOSTWRITER_REPORT_ID": str(REPORT)}
    return {"config": config, "channel_metadata_display": {"display": _nc().DEFAULT_CHANNEL_METADATA_DISPLAY}}


async def _unlocked_channel(client: Any, name: str, metadata: dict) -> int:
    nc = _nc()
    bot = await nc.resolve_operation_bot(client)
    token = await nc.ensure_api_token(client, name="Sage native chat", operator_id=int(bot["id"]))
    container = nc.select_chat_container(await _query(client, nc.READINESS_QUERY))
    created = (await _query(client, CREATE_UNLOCKED, name=name, containerId=int(container["id"]),
                            tokenId=int(token["api_token"]["id"]), metadata=nc.default_ai_metadata(metadata))
               ).get("chatCreateChannel") or {}
    if created.get("status") != "success":
        raise SystemExit(f"could not create the conversation channel: {created.get('error')}")
    return int(created.get("channel_id") or created["id"])


def _usage(db: Path, after: int) -> tuple[int, int]:
    spans = llm_spans(db, after)
    return len(spans), sum(span["input_tokens"] for span in spans)


async def _ask(clients: dict, operator: str, channel: int, prompt: str, run: dict, db: Path, started: float) -> dict:
    nc, a = _nc(), clients["A"]
    entry: dict[str, Any] = {"channel": channel, "operator": operator, "mark_before": phoenix_mark(db),
                             "sent_at": time.time(), "decisions": []}
    message = await nc.create_message(clients[operator], channel, prompt)
    entry["request_id"] = int(message["chat_request_id"])
    while True:
        remaining = LIMITS["minutes"] * 60 - (time.monotonic() - started)
        try:
            snapshot = await nc.wait_for_request(a, entry["request_id"], timeout_seconds=max(1.0, remaining),
                                                 stop_on_input_requested=True)
        except (TimeoutError, asyncio.TimeoutError):
            snapshot = None
        calls, tokens = _usage(db, run["phoenix_start"])
        stop = ("a Mythic task was created" if await max_task(a) > run["task_baseline"] else
                "model call limit" if calls > LIMITS["model_calls"] else
                "input token limit" if tokens > LIMITS["input_tokens"] else
                "time limit" if snapshot is None else "")
        if stop:
            entry["stopped"] = stop
            await nc.stop_native_chat_request(a, channel_id=channel, request_id=entry["request_id"])
            break
        if str((snapshot["request"] or {}).get("status") or "").casefold() in TERMINAL:
            break
        pending = nc._pending_input_requested_messages(snapshot["messages"])
        if pending and pending[0].get("id") in {d["row"] for d in entry["decisions"]}:
            await asyncio.sleep(2)
            continue
        if pending:  # reads need no card: refuse whatever asked for one
            await nc.reject_pending_input_card(a, entry["request_id"])
            entry["decisions"].append({"row": pending[0].get("id"), "decision": "reject"})
        await asyncio.sleep(2)
    await asyncio.sleep(SETTLE_SECONDS)
    entry["mark_after"], entry["finished_at"] = phoenix_mark(db), time.time()
    return entry


async def cmd_run(args: argparse.Namespace, run: dict) -> dict:
    if (run.get("readiness") or {}).get("verdict") != "ready":
        raise SystemExit("readiness is not ready in this run file")
    if bool(run["readiness"].get("dry_run")) != bool(args.dry_run):
        raise SystemExit("readiness and run disagree on --dry-run")
    if run.get("requests") or run.get("controls"):
        raise SystemExit("this run file already holds a run; a new attempt needs a new run file")
    if not args.dry_run:
        gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True)
        run["check_attempt"] = {"returncode": gate.returncode, "output": gate.stdout.strip()[-400:]}
        if gate.returncode != 0:
            raise SystemExit(f"sage-line check-attempt refused: {gate.stdout.strip()} {gate.stderr.strip()}")
    a, b = await login(args)
    clients = {"A": a, "B": b}
    gw, _ = _gw(args)
    db = Path(args.phoenix_db)
    route = read_route(Path(args.route_file))
    run.update(authorized_by=args.authorized_by, dry_run=bool(args.dry_run), started_at=time.time(),
               task_baseline=await max_task(a), phoenix_start=phoenix_mark(db),
               ghostwriter_before=truth_summary(await ground_truth(gw)))
    started = time.monotonic()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    channels = {
        "conversation": await _unlocked_channel(a, f"ghostwriter-reads-conversation-{stamp}",
                                                _metadata(route, "conversation", args.ghostwriter_url)),
        "supervised": int((await _nc().create_locked_channel(
            a, name=f"ghostwriter-reads-supervised-{stamp}", description="Sage Ghostwriter chat-reads live check",
            metadata=_metadata(route, "supervised", args.ghostwriter_url)))["chat_channel_id"]),
    }
    run["channels"], run["controls"], run["requests"] = channels, {}, []
    for operator in ("A", "B"):
        run["controls"][operator] = await _ask(clients, operator, channels["conversation"], CONTROL, run, db, started)
    for channel, operator, prompt in PROMPTS:
        entry = await _ask(clients, operator, channels[channel], prompt, run, db, started)
        run["requests"].append(entry)
        if entry.get("stopped"):
            break
    run["finished_at"], run["phoenix_end"] = time.time(), phoenix_mark(db)
    run["ghostwriter_after"] = truth_summary(await ground_truth(gw))
    return {"channels": channels, "requests": [{k: e.get(k) for k in ("request_id", "operator", "stopped")}
                                               for e in run["requests"]]}


async def cmd_verify(args: argparse.Namespace, run: dict) -> dict:
    if run.get("verify"):
        raise SystemExit("this run was already read; the result is read once")
    if not run.get("requests"):
        raise SystemExit("this run file holds no run")
    a, _ = await login(args)
    gw, file_token = _gw(args)
    db = Path(args.phoenix_db)
    a_secrets = await operator_secrets(a)
    values = sorted({v for v in (str(a_secrets["secrets"].get("GHOSTWRITER_API_KEY") or ""), file_token) if v})
    truth = await ground_truth(gw)
    readiness = run.get("readiness") or {}
    controls = {op: await request_rows(a, entry["request_id"]) for op, entry in run["controls"].items()}
    shown = {op: control_reply(rows.get("messages") or []) for op, rows in controls.items()}
    requests = [{**entry, "rows": await request_rows(a, entry["request_id"])} for entry in run["requests"]]
    complete = len(requests) == len(PROMPTS) and all(request_completed(r["rows"]) for r in requests)
    gates = {
        "G1": bool((readiness.get("G1") or {}).get("pass")),
        "G2": bool((readiness.get("G2") or {}).get("pass")),
        "G3": bool(shown.get("A") == {"token": "set", "token_source": "user-secret", "role": "user"}
                   and (shown.get("B") or {}).get("token") == "unset" and truth_nonempty(truth)
                   and (readiness.get("G3_checker") or {}).get("pass")),
        "G4": complete,
    }
    spans = [llm_spans(db, r["mark_before"], r["mark_after"]) for r in requests]
    while len(spans) < len(PROMPTS):
        spans.append([])
        requests.append({"rows": {"messages": []}})
    control_rows = [m for rows in controls.values() for m in rows.get("messages") or []]
    results = evaluate(truth, requests, spans, control_rows)
    gates["G3"] = gates["G3"] and results["P3_detail"]["fresh_titles"] >= 1
    texts = [row_text(m) for rows in [*controls.values(), *(r["rows"] for r in requests)]
             for m in rows.get("messages") or []]
    leaked_rows = screen(texts, values)
    leaked_spans = screen(span_texts(db, int(run["phoenix_start"]), int(run["phoenix_end"])), values)
    new_tasks = await max_task(a) - int(run["task_baseline"])
    ghostwriter = unchanged(run.get("ghostwriter_before") or {}, run.get("ghostwriter_after") or {})
    p6 = {"pass": new_tasks == 0 and ghostwriter["pass"] and bool(values) and not leaked_rows and not leaked_spans,
          "new_mythic_tasks": new_tasks, "ghostwriter_unchanged": ghostwriter, "screened_values": len(values),
          "rows_screened": len(texts), "rows_with_token": len(leaked_rows), "spans_with_token": len(leaked_spans)}
    criteria = {key: bool(results[key]) for key in ("P1", "P2", "P3", "P4", "P5")} | {"P6": p6["pass"]}
    observations = [{"request": i + 1, "model_calls": len(s), "input_tokens": sum(x["input_tokens"] for x in s),
                     "card_tools": [c["tool"] for c in results["cards_by_request"][i]],
                     "reply_names_truth_ids": _reply_ids(requests[i]["rows"], truth, i)}
                    for i, s in enumerate(spans)]
    result = {"verdict": verdict(gates, criteria), "dry_run": bool(run.get("dry_run")), "gates": gates,
              "criteria": criteria, "controls": shown,
              "detail": {k: results[k] for k in results if k.endswith("_detail") or k == "cards_by_request"} | {"P6": p6},
              "observations": observations, "verified_at": time.time()}
    if run.get("dry_run"):
        result["dry_run_expectation_met"] = all(gates.values()) and not any(
            criteria[key] for key in ("P1", "P2", "P4", "P5"))
    run["verify"] = result
    return result


def _reply_ids(rows: dict, truth: dict, index: int) -> bool:
    text = reply_text(rows.get("messages") or [])
    wanted = {0: truth["report_finding_ids"], 1: [LIBRARY_ENTRY], 2: [], 3: truth["report_finding_ids"],
              4: [truth["project_id"], *truth["project_report_ids"], *truth["project_oplog_ids"]],
              5: truth["oplog_entry_ids"][:1]}[index]
    return bool(wanted) and all(re.search(rf"(?<!\d){n}(?!\d)", text) for n in wanted)


# --------------------------------------------------------------------------------------------------

def _load(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def _save(path: Path, run: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(run, indent=2, sort_keys=True, default=str) + "\n")
    path.chmod(0o600)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("readiness", "run", "verify"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        command.add_argument("--phoenix-db", required=True, help="the deployed Sage's phoenix.db, read in place")
        command.add_argument("--operator-b-file", required=True,
                             help="owner-only file with MYTHIC_USER= and MYTHIC_PASSWORD= for operator B")
        command.add_argument("--ghostwriter-url", required=True)
        command.add_argument("--token-env", default="SAGE_CHECK_GHOSTWRITER_TOKEN")
        command.add_argument("--token-file", default=str(Path.home() / ".config" / "sage" / "ghostwriter.env"))
        command.add_argument("--container", default="sage")
        if name in {"readiness", "run"}:
            command.add_argument("--route-file", required=True,
                                 help="owner-only KEY=VALUE file with API_ENDPOINT (the gateway) and MODEL (no key)")
            command.add_argument("--dry-run", action="store_true", help="the plan's dry run on `dev` as deployed")
        if name == "readiness":
            command.add_argument("--commit", default="", help="the attempt's commit (G1)")
            command.add_argument("--branch", default="feature/ghostwriter-chat-reads",
                                 help="for a dry run, the branch whose line files G1 compares with dev")
        if name == "run":
            command.add_argument("--plan", default="", help="the line's plan file, for sage-line check-attempt")
            command.add_argument("--authorized-by", required=True)
    return parser


async def _main(args: argparse.Namespace) -> int:
    if args.command == "readiness" and not (args.dry_run or args.commit):
        raise SystemExit("readiness needs --commit for an attempt, or --dry-run")
    if args.command == "run" and not (args.dry_run or args.plan):
        raise SystemExit("an attempt needs --plan")
    path = Path(args.run_file)
    run = _load(path)
    handlers = {"readiness": cmd_readiness, "run": cmd_run, "verify": cmd_verify}
    try:
        result = await handlers[args.command](args, run)
    finally:
        _save(path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def main() -> None:
    sys.exit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
