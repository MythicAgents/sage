"""Read-only access to Sage runtime archives: Phoenix spans, sealed decision records and the ESL store.

Every SQLite database is opened with `mode=ro` (the WAL is applied in place; nothing is written to the database or its
WAL). Decision records are read as files. Nothing here talks to a network, Mythic or a model.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

FOLDER_RE = re.compile(r"^reset-\d{8}-\d{4}$")
_RECORD_RE = re.compile(r"^chat_(\d+)_request_(\d+)\.jsonl$")


def connect_ro(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


@dataclass
class Folder:
    """One archived reset folder: one run group."""

    name: str
    path: Path
    phoenix: list[Path] = field(default_factory=list)
    records: list[Path] = field(default_factory=list)
    sage_db: Path | None = None


def folders(root: Path, since: str = "reset-20261109-2210") -> list[Folder]:
    out = []
    for name in sorted(os.listdir(root)):
        if not FOLDER_RE.match(name) or name < since:
            continue
        folder = Folder(name=name, path=root / name)
        for directory, _dirs, files in os.walk(folder.path):
            base = Path(directory)
            if "phoenix.db" in files:
                folder.phoenix.append(base / "phoenix.db")
            if base.name == "decision_records":
                folder.records.extend(sorted(base / item for item in files if _RECORD_RE.match(item)))
            if "sage.db" in files and base.name == "installed" and folder.sage_db is None:
                folder.sage_db = base / "sage.db"
        out.append(folder)
    return out


# ── Phoenix ───────────────────────────────────────────────────────────────────────────────────────────────────────


def llm_spans(db: Path, agent: str = "Supervisor") -> Iterator[dict[str, Any]]:
    """The agent's LLM spans in start order, each with its parsed attributes."""
    with connect_ro(db) as connection:
        for row in connection.execute(
                "select id, span_id, start_time, attributes from spans where span_kind='LLM' order by start_time"):
            attributes = json.loads(row["attributes"])
            if (attributes.get("metadata") or {}).get("lc_agent_name") != agent:
                continue
            yield {"rowid": row["id"], "span_id": row["span_id"], "start_time": row["start_time"],
                   "attributes": attributes}


def tool_spans(db: Path) -> list[dict[str, Any]]:
    """Every TOOL span: name, start time, session, agent, input and output values (text)."""
    out = []
    with connect_ro(db) as connection:
        for row in connection.execute(
                "select name, start_time, attributes from spans where span_kind='TOOL' order by start_time"):
            attributes = json.loads(row["attributes"])
            out.append({
                "name": row["name"], "start_time": row["start_time"],
                "session": (attributes.get("session") or {}).get("id", ""),
                "agent": (attributes.get("metadata") or {}).get("lc_agent_name", ""),
                "input": (attributes.get("input") or {}).get("value", ""),
                "output": (attributes.get("output") or {}).get("value", ""),
            })
    return out


def tool_output_content(value: str) -> str:
    """A TOOL span's output value as the model saw it (the wrapped ToolMessage content when present)."""
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return str(value or "")
    if isinstance(data, dict) and isinstance(data.get("data"), dict) and "content" in data["data"]:
        return str(data["data"]["content"])
    return str(value or "")


# ── decision records ──────────────────────────────────────────────────────────────────────────────────────────────


def record_events(path: Path) -> list[dict[str, Any]]:
    """A sealed decision record's own (not projected) events with their sequence numbers."""
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        event = row.get("event") or {}
        if event.get("projected"):
            continue
        event = dict(event)
        event["_seq"] = int(row.get("seq") or 0)
        events.append(event)
    return events


def record_key(path: Path) -> tuple[int, int]:
    match = _RECORD_RE.match(path.name)
    return int(match.group(1)), int(match.group(2))


# ── ESL as of a moment ────────────────────────────────────────────────────────────────────────────────────────────


def esl_as_of(db: Path, moment: str) -> tuple[list[dict], list[str]]:
    """(hop payloads, graph-fact predicates) the ledger held at `moment` (ISO UTC), rebuilt from its events the way
    `EngagementStore.rebuild_heads` reads them: a head is the latest create/import/update payload; a retraction holds
    until undone; an invalidation marks the row."""
    hops: list[dict] = []
    facts: list[str] = []
    if db is None or not Path(db).exists():
        return hops, facts
    with connect_ro(db) as connection:
        kinds = {int(row["id"]): str(row["kind"]) for row in connection.execute("select id, kind from esl_rows")}
        heads: dict[int, dict[str, Any]] = {}
        for event in connection.execute(
                "select id, row_id, kind, recorded_at, payload, target_event_id from esl_events order by id"):
            if event["row_id"] is None or str(event["recorded_at"]) > moment:
                continue
            head = heads.setdefault(int(event["row_id"]), {"payload": None, "retraction": None, "invalidated": False})
            kind = event["kind"]
            if kind in {"create", "import", "update"}:
                try:
                    head["payload"] = json.loads(event["payload"]) if event["payload"] else None
                except (TypeError, ValueError):
                    head["payload"] = None
            elif kind == "retract":
                head["retraction"] = int(event["id"])
            elif kind == "undo_retraction" and head["retraction"] == event["target_event_id"]:
                head["retraction"] = None
            elif kind == "invalidate":
                head["invalidated"] = True
    for row_id, head in sorted(heads.items()):
        payload = head["payload"]
        if not isinstance(payload, dict) or head["retraction"] is not None or head["invalidated"]:
            continue
        if kinds.get(row_id) == "hop":
            hops.append(payload)
        elif kinds.get(row_id) == "graph_fact" and payload.get("predicate"):
            facts.append(str(payload["predicate"]))
    return hops, facts


def phoenix_time_to_iso(start_time: str) -> str:
    """Phoenix `2026-11-29 21:44:54.643241` (UTC) as the ESL's `2026-11-29T21:44:54.643241+00:00` ordering key."""
    return str(start_time).replace(" ", "T") + ("" if "+" in str(start_time) else "+00:00")
