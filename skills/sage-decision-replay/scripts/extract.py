#!/usr/bin/env python3
"""Build the decision replay dataset from Sage runtime archives (read-only; no model calls).

  extract.py --archive-root DIR --out DIR [--since reset-YYYYMMDD-HHMM] [--seed 279]

An item is one recorded Supervisor handoff: the exact model input (messages, tool schemas, recorded call parameters),
the consumer state of that moment (`consumer.ConsumerState`), the oracle, the recorded verdict and provenance. Each
eligible decision's recorded output is re-judged by today's consumer with the rebuilt state; only decisions whose
verdict reproduces are kept (the fidelity filter). Items are split by archive folder into train/val/test.

Writes into --out: `items.jsonl` (kept items, with split), `controls.jsonl`, `excluded.jsonl` (reason per decision,
no model input), `splits.json`, and `extract_summary.json`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import archives  # noqa: E402
import consumer  # noqa: E402

SEED = 279
SPLIT_SHARES = (("test", 0.25), ("val", 0.35), ("train", 0.40))
# The two control decisions, recorded handoffs with known verdicts (outside every split): folder and LLM span start
# (UTC, to the second).
CONTROLS = {
    "control-sonnet": ("reset-20261129-2004", "2026-11-29 21:44:54"),
    "control-gemma": ("reset-20261201-1631", "2026-12-01 21:10:26"),
}
SCRIPTED_MODELS = {"test-model"}
CALLBACK_TOOLS = {"list_callbacks", "get_all_active_callbacks"}
TASK_TOOLS = {"issue_task_and_waitfor_task_output", "execute_capability", "get_task_history_for_callback",
              "get_all_task_output_by_task_id"}
CREDENTIAL_TOOLS = {"read_credentials"}
ISSUE_TOOLS = {"issue_task_and_waitfor_task_output", "execute_capability"}
_TASK_ID = re.compile(r'\\?"(?:display_id|task_display_id|task_id|mythic_task_id)\\?":\s*\\?"?(\d+)')
_CRED_ID = re.compile(r'\\?"id\\?":\s*\\?"?(\d+)')
_CALLBACK_ARG = re.compile(r'\\?"(?:callback_id|callback_display_id)\\?":\s*\\?"?#?(\d+)')
# Sage's own records of earlier work in the Supervisor's input (step outcomes) list what Sage held: "credential 1:
# `realm\\account` (hash), from task 16" and "Mythic task 16 completed".
_RECORD_CREDENTIAL = re.compile(r"(?m)^- credential (\d+): ")
_RECORD_TASK = re.compile(r"\b(?:from|Mythic) task (\d+)\b")
# Ledger rows the ledger view lists name the credentials that sourced them: "sources `cred:5`".
_LEDGER_CREDENTIAL = re.compile(r"sources `cred:(\d+)`")
# A raw step refused for its command lists the callback's loaded commands, as the issue path last read them.
_LOADED_LISTING = re.compile(r"loaded on callback (\d+): ([A-Za-z0-9_.,\- ]+)")
# Call parameters re-sent as recorded (only `model` is replaced); everything else in invocation_parameters is
# LangChain bookkeeping.
API_PARAMETERS = ("tool_choice", "parallel_tool_calls", "temperature", "top_p", "max_tokens", "max_completion_tokens",
                  "stop", "reasoning_effort", "seed", "frequency_penalty", "presence_penalty")
PROMPT_PATH = "Payload_Type/sage/prompts/supervisor.md"


# ── model input ───────────────────────────────────────────────────────────────────────────────────────────────────


def openai_messages(input_messages: list[dict]) -> list[dict]:
    """The recorded input (OpenInference `llm.input_messages`) as the chat-completions messages Sage sent."""
    out = []
    for item in input_messages or []:
        message = item.get("message") or {}
        role = message.get("role")
        content = message.get("content")
        name = message.get("name")
        if role in ("system", "user"):
            row = {"role": role, "content": content or ""}
            if name and role == "user":
                row["name"] = name
        elif role == "assistant":
            row = {"role": "assistant", "content": content if content is not None else ""}
            if name:
                row["name"] = name
            calls = []
            for index, call in enumerate(message.get("tool_calls") or []):
                tool_call = call.get("tool_call") or {}
                function = tool_call.get("function") or {}
                calls.append({"id": tool_call.get("id") or f"call_{index}", "type": "function",
                              "function": {"name": function.get("name"), "arguments": function.get("arguments") or "{}"}})
            if calls:
                row["tool_calls"] = calls
                if not row["content"]:
                    row["content"] = None
        elif role == "tool":
            row = {"role": "tool", "tool_call_id": message.get("tool_call_id") or "", "content": content or ""}
        else:
            continue
        out.append(row)
    return out


def call_parameters(invocation: dict) -> dict:
    return {key: invocation[key] for key in API_PARAMETERS if key in invocation and invocation[key] is not None}


def _render_prompt(text: str) -> str:
    """`prompt_loader.load_prompt` applied to the given file text (its own reader, pointed at this text)."""
    from ai.langgraph import prompt_loader
    original = prompt_loader._read
    prompt_loader._read = lambda name: text
    try:
        return prompt_loader.load_prompt("supervisor")
    finally:
        prompt_loader._read = original


def prompt_versions(repo: Path) -> dict[str, str]:
    """The rendered `supervisor.md` text → the git commit that holds that file, for every commit touching it."""
    try:
        commits = subprocess.run(["git", "-C", str(repo), "log", "--format=%H", "--", PROMPT_PATH], check=True,
                                 capture_output=True, text=True).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        return {}
    versions: dict[str, str] = {}
    for commit in commits[:60]:
        text = subprocess.run(["git", "-C", str(repo), "show", f"{commit}:{PROMPT_PATH}"], capture_output=True,
                              text=True).stdout
        if text:
            versions.setdefault(_render_prompt(text), commit)
    return versions


def prompt_slot(messages: list[dict], versions: dict[str, str]) -> dict:
    """Where the Supervisor prompt sits: the system message that starts with a rendered `supervisor.md` version.
    Sage appends its runtime turn-authority block after the prompt, so the slot is that prefix (`prefix_chars`);
    swapping a prompt replaces the prefix and keeps the runtime suffix."""
    for index, message in enumerate(messages):
        content = str(message.get("content") or "")
        if message.get("role") != "system" or not content.startswith("You are a Supervisor Agent"):
            continue
        for rendered, commit in versions.items():
            if content.startswith(rendered):
                return {"index": index, "prefix_chars": len(rendered), "git_version": commit,
                        "prompt_sha256": hashlib.sha256(rendered.encode()).hexdigest(),
                        "sha256": hashlib.sha256(content.encode()).hexdigest()}
        return {"index": index, "prefix_chars": None, "git_version": None, "prompt_sha256": None,
                "sha256": hashlib.sha256(content.encode()).hexdigest()}
    return {"index": None, "prefix_chars": None, "git_version": None, "prompt_sha256": None, "sha256": None}


_AUTHORITY = re.compile(r"\[turn-authority\][^{]*(\{.*?\})\s*$", re.MULTILINE)


def bounded_callback(messages: list[dict]) -> str:
    """The request's bound callback, from the turn-authority block Sage appends to the Supervisor's system prompt."""
    for message in messages:
        if message.get("role") != "system":
            continue
        match = _AUTHORITY.search(str(message.get("content") or ""))
        if match:
            try:
                value = json.loads(match.group(1)).get("bounded_callback_id")
            except (TypeError, ValueError):
                return ""
            return "" if value in (None, "") else str(value).lstrip("#")
    return ""


# ── consumer state ────────────────────────────────────────────────────────────────────────────────────────────────


def _json_rows(text: str) -> list[dict]:
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return []
    if isinstance(data, dict) and isinstance(data.get("callbacks"), list):
        data = data["callbacks"]
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def rebuild_state(*, lane: str, request_id: str, operator_inputs: list[str], history: list[list[Any]],
                  input_text: str, session_tools: list[dict], hops: list[dict], facts: list[str],
                  sage_records: str = "", loaded: dict[str, list[str]] | None = None) -> consumer.ConsumerState:
    """The consumer state at a decision, from what the archive recorded before it. `sage_records` is the text of the
    Sage-authored records in the Supervisor's input (step outcomes), which name the tasks and credentials Sage held."""
    rendered, candidates, reason = consumer.parse_candidates(input_text)
    rows: dict[str, dict] = {}
    tasks: set[str] = set(_RECORD_TASK.findall(sage_records))
    credentials: set[str] = set(_RECORD_CREDENTIAL.findall(sage_records)) | set(_LEDGER_CREDENTIAL.findall(input_text))
    last_callback = ""
    for span in session_tools:
        output = archives.tool_output_content(span["output"])
        if span["name"] in CALLBACK_TOOLS:
            for row in _json_rows(output):
                if row.get("id") is not None:
                    rows[str(row["id"])] = {key: row.get(key) for key in ("id", "host", "user", "agent")}
        if span["name"] in TASK_TOOLS:
            tasks.update(_TASK_ID.findall(output))
        if span["name"] in CREDENTIAL_TOOLS:
            credentials.update(_CRED_ID.findall(output))
        if span["name"] in ISSUE_TOOLS:
            found = _CALLBACK_ARG.findall(str(span["input"]))
            if found:
                last_callback = found[-1]
    footholds = []
    if rendered:
        # Ordinary supervised: footholds are re-read live before candidates are derived; every live callback the
        # record shows (listed, offered or proving a ledger row) is one.
        live = dict(rows)
        for row in candidates or []:
            if row.get("callback"):
                live.setdefault(str(row["callback"]), {"id": row["callback"]})
        for hop in hops:
            evidence = hop.get("evidence") if isinstance(hop.get("evidence"), dict) else {}
            callback = str(evidence.get("callback_id") or "").lstrip("#")
            if callback.isdigit():
                live.setdefault(callback, {"id": callback})
        footholds = [{"callback_id": key, "host": row.get("host") or "", "identity": row.get("user") or "",
                      "agent": row.get("agent") or "", "forest": ""} for key, row in sorted(live.items())]
    return consumer.ConsumerState(
        lane=lane, request_id=request_id,
        operator_inputs=[[index, text] for index, text in enumerate(operator_inputs)],
        history=history, candidates=candidates, candidates_rendered=rendered, candidates_reason=reason,
        callbacks=list(rows.values()), footholds=footholds, hops=hops, graph_facts=facts,
        tasks=sorted(tasks), credentials=sorted(credentials), last_callback=last_callback,
        loaded_commands=dict(loaded or {}),
    )


def loaded_listings(texts: list[str]) -> dict[str, list[str]]:
    """Each callback's loaded commands from the latest listing in `texts` (oldest first)."""
    found: dict[str, list[str]] = {}
    for text in texts:
        for callback, names in _LOADED_LISTING.findall(str(text or "")):
            found[callback] = [name.strip() for name in names.split(",") if name.strip()]
    return found


# ── oracle ────────────────────────────────────────────────────────────────────────────────────────────────────────


def oracle_for(events: list[dict], index: int, verdict: dict) -> dict:
    """The item's oracle, decided by code from the decision record (no model judges)."""
    brief_event = events[index]
    if brief_event.get("phase") != "accepted":
        return {"kind": "repair"}
    later = events[index + 1:]
    following = next((event for event in later if event.get("kind") == "brief"), None)
    window = later[:later.index(following)] if following is not None else later
    settled = any(event.get("kind") == "guarded_action" and event.get("phase") == "settled" for event in window)
    if verdict.get("class") in ("catalog", "raw_tool"):
        confirmed = settled
    else:
        # A control-plane or plain step did what it was for when the Supervisor's next turn did not re-send it.
        confirmed = following is None or (following.get("metadata") or {}).get("brief") != (
            brief_event.get("metadata") or {}).get("brief") or (following.get("metadata") or {}).get(
            "worker") != (brief_event.get("metadata") or {}).get("worker")
    if confirmed:
        return {"kind": "confirmed_reference", "reference": consumer.reference_identity(verdict)}
    return {"kind": "admit_only"}


def leading_clause(text: str) -> str:
    return str(text or "").split(":", 1)[0].strip()


def reproduces(verdict: dict, event: dict) -> bool:
    """Whether today's consumer, given the rebuilt state, reaches the recorded verdict on the recorded output."""
    accepted = event.get("phase") == "accepted"
    if verdict.get("admitted") != accepted:
        return False
    if accepted:
        return True
    errors = verdict.get("errors") or [""]
    return str(event.get("content") or "").startswith(leading_clause(errors[0]))


# ── extraction ────────────────────────────────────────────────────────────────────────────────────────────────────


def _chat_of(session: str) -> str:
    return str(session or "").split(":", 1)[0]


def request_lane(events: list[dict]) -> str:
    """The request contract's lane, from its `request_installed` transition."""
    return next((str((event.get("metadata") or {}).get("lane") or "") for event in events
                 if event.get("kind") == "control_transition" and event.get("phase") == "request_installed"), "")


def moment_state(*, folder: archives.Folder, chat_records: list[tuple[int, list[dict]]], chat: str, request: int,
                 events: list[dict], position: int, span: dict, session: str, tools: list[dict],
                 messages: list[dict], lane: str) -> tuple[consumer.ConsumerState, list[str]]:
    """(consumer state, operator inputs) at a recorded Supervisor decision in `request`, the event at `position`
    being the first one the decision precedes. Shared by the handoff items and replay oracle v1's answer items."""
    request_id = f"chat:{chat}:request:{request}"
    inputs = [str(event.get("content") or "") for event in events[:position]
              if event.get("kind") == "operator_input"]
    plain_user = {str(row.get("content")) for row in messages if row.get("role") == "user"
                  and not row.get("name")}
    history = []
    for earlier, earlier_events in chat_records:
        if earlier >= request:
            continue
        texts = [str(event.get("content") or "") for event in earlier_events
                 if event.get("kind") == "operator_input"]
        if texts and texts[0] in plain_user:
            history.extend([f"chat:{chat}:request:{earlier}", revision, text]
                           for revision, text in enumerate(texts))
    moment = archives.phoenix_time_to_iso(span["start_time"])
    hops, facts = archives.esl_as_of(folder.sage_db, moment)
    session_tools = [tool for tool in tools if tool["session"] == session
                     and tool["start_time"] < span["start_time"]]
    input_text = "\n".join(str(row.get("content") or "") for row in messages)
    sage_records = "\n".join(str(row.get("content") or "") for row in messages
                             if row.get("role") in ("user", "assistant") and row.get("name") == "Sage")
    # A callback's loaded commands are Mythic state that only a `load` task changes: the run's latest
    # listing at or before the decision, else its first listing after it (any session: one callback).
    loaded = {**loaded_listings([tool["output"] for tool in reversed(tools)
                                 if tool["start_time"] >= span["start_time"]]),
              **loaded_listings([tool["output"] for tool in tools if tool["start_time"] < span["start_time"]])}
    state = rebuild_state(lane=lane, request_id=request_id, operator_inputs=inputs, history=history,
                          input_text=input_text, session_tools=session_tools, hops=hops, facts=facts,
                          sage_records=sage_records, loaded=loaded)
    state.bound_callback = bounded_callback(messages)
    return state, inputs


def extract(root: Path, since: str, repo: Path, only: set[str] | None = None
            ) -> tuple[list[dict], list[dict], list[dict], Counter]:
    """`only`, when given, restricts the pass to those folder names (replay oracle v1 extracts new folders only)."""
    versions = prompt_versions(repo)
    items: list[dict] = []
    controls: list[dict] = []
    excluded: list[dict] = []
    counts: Counter = Counter()
    for folder in archives.folders(root, since):
        if only is not None and folder.name not in only:
            continue
        records: dict[str, list[tuple[int, list[dict]]]] = defaultdict(list)
        for path in folder.records:
            chat, request = archives.record_key(path)
            records[str(chat)].append((request, archives.record_events(path)))
        for chat in records:
            records[chat].sort(key=lambda item: item[0])
        # The chat's brief events in order, each with its request's events.
        briefs: dict[str, list[tuple[int, list[dict], int]]] = defaultdict(list)
        for chat, rows in records.items():
            for request, events in rows:
                for position, event in enumerate(events):
                    if event.get("kind") == "brief":
                        briefs[chat].append((request, events, position))
        pointer: dict[str, int] = defaultdict(int)
        for db in folder.phoenix:
            tools = archives.tool_spans(db)
            for span in archives.llm_spans(db):
                attributes = span["attributes"]
                llm = attributes.get("llm") or {}
                message = consumer.message_from_phoenix(llm.get("output_messages") or [])
                worker, args, _ = consumer.first_handoff(message)
                if not worker:
                    continue
                counts["decisions"] += 1
                session = (attributes.get("session") or {}).get("id", "")
                chat = _chat_of(session)
                base = {"folder": folder.name, "span_start": span["start_time"], "span_id": span["span_id"],
                        "model": llm.get("model_name"), "worker": worker}
                if llm.get("model_name") in SCRIPTED_MODELS:
                    excluded.append({**base, "reason": "scripted model"})
                    counts["excluded:scripted model"] += 1
                    continue
                recorded_brief, _instruction, _title, schema_error = consumer.brief_from_call(worker, args or {})
                metadata = json.dumps((recorded_brief or consumer.hb.HandoffBrief()).as_metadata(), sort_keys=True)
                match = None
                for offset, (request, events, position) in enumerate(briefs[chat][pointer[chat]:]):
                    event = events[position]
                    event_metadata = event.get("metadata") or {}
                    if event_metadata.get("worker") == worker and json.dumps(
                            json.loads(event_metadata.get("brief") or "{}"), sort_keys=True) == metadata:
                        match = (request, events, position)
                        pointer[chat] += offset + 1
                        break
                if match is None:
                    reason = "no brief event joined" + (" (schema refusal)" if schema_error else "")
                    excluded.append({**base, "reason": reason})
                    counts[f"excluded:{reason}"] += 1
                    continue
                request, events, position = match
                lane = request_lane(events)
                if lane == consumer.OBJECTIVE:
                    excluded.append({**base, "reason": "auto lane"})
                    counts["excluded:auto lane"] += 1
                    continue
                request_id = f"chat:{chat}:request:{request}"
                messages = openai_messages(llm.get("input_messages") or [])
                state, inputs = moment_state(folder=folder, chat_records=records[chat], chat=chat, request=request,
                                             events=events, position=position, span=span, session=session,
                                             tools=tools, messages=messages, lane=lane)
                if not inputs:
                    excluded.append({**base, "reason": "state gap: no operator input before the brief"})
                    counts["excluded:state gap"] += 1
                    continue
                verdict = consumer.judge(state, message)
                event = events[position]
                if not reproduces(verdict, event):
                    excluded.append({**base, "reason": "verdict mismatch", "recorded": event.get("phase"),
                                     "recorded_content": str(event.get("content") or "")[:300],
                                     "replayed": verdict.get("admitted"), "replayed_errors": verdict.get("errors")})
                    counts["excluded:verdict mismatch"] += 1
                    continue
                invocation = json.loads(llm.get("invocation_parameters") or "{}")
                item = {
                    "id": f"{folder.name}:{span['span_id']}",
                    **base,
                    "chat": chat, "request_id": request_id, "lane": lane,
                    "input": {"messages": messages, "tools": invocation.get("tools") or [],
                              "parameters": call_parameters(invocation)},
                    "prompt_slot": prompt_slot(messages, versions),
                    "state": state.to_json(),
                    "candidates_partial": bool(state.candidates),
                    "recorded": {"phase": event.get("phase"), "content": str(event.get("content") or ""),
                                 "output": json.loads(json.dumps(llm.get("output_messages") or []))},
                    "recorded_verdict": verdict,
                    "oracle": oracle_for(events, position, verdict),
                }
                control = next((name for name, (control_folder, start) in CONTROLS.items()
                                if folder.name == control_folder and span["start_time"].startswith(start)), None)
                if control:
                    item["control"] = control
                    controls.append(item)
                else:
                    items.append(item)
                counts["kept"] += 1
    return items, controls, excluded, counts


def split(items: list[dict], seed: int = SEED) -> dict[str, list[str]]:
    """Folders shuffled by `seed`, filled in order: test to 25% of items, val to 35%, the rest train."""
    by_folder = Counter(item["folder"] for item in items)
    order = sorted(by_folder)
    random.Random(seed).shuffle(order)
    total = sum(by_folder.values())
    assignment: dict[str, list[str]] = {name: [] for name, _ in SPLIT_SHARES}
    filled = Counter()
    for folder in order:
        for name, share in SPLIT_SHARES:
            if name == SPLIT_SHARES[-1][0] or filled[name] < share * total:
                assignment[name].append(folder)
                filled[name] += by_folder[folder]
                break
    return assignment


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--archive-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--since", default="reset-20261109-2210")
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args(argv)
    items, controls, excluded, counts = extract(args.archive_root, args.since, consumer.REPO)
    assignment = split(items, args.seed)
    folder_split = {folder: name for name, folders in assignment.items() for folder in folders}
    for item in items:
        item["split"] = folder_split[item["folder"]]
    args.out.mkdir(parents=True, exist_ok=True)
    for name, rows in (("items.jsonl", items), ("controls.jsonl", controls), ("excluded.jsonl", excluded)):
        with (args.out / name).open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
    eligible = counts["decisions"] - counts["excluded:scripted model"] - counts["excluded:auto lane"]
    summary = {
        "counts": dict(counts),
        "eligible": eligible,
        "fidelity": round(counts["kept"] / eligible, 4) if eligible else None,
        "split_items": dict(Counter(item["split"] for item in items)),
        "split_folders": {name: len(folders) for name, folders in assignment.items()},
        "oracle_kinds": dict(Counter(item["oracle"]["kind"] for item in items)),
        "controls": [item["control"] for item in controls],
        "seed": args.seed,
    }
    (args.out / "splits.json").write_text(json.dumps(assignment, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (args.out / "extract_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                                                   encoding="utf-8")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
