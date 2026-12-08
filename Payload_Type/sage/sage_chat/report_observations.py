"""Bounded native task observations in the existing operation-memory connection."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
from typing import Any, Mapping

from .operation_memory import OperationMemoryStore


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_MAX_ROWS = 512
_MAX_RECORD_BYTES = 32_768
_MAX_REPORT_SOURCES = 8
# ``engagement_uuid`` holds the operation lifetime the row belongs to. ``scope_kind`` says which identity that is:
# ``operation`` (Mythic's ``operation.uuid``, the only scope read or written) or ``legacy_marker`` (Sage's engagement
# marker, for rows retained before Sage used the operation UUID and not converted). A legacy row is never selected.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS report_observations (
 operation_id TEXT NOT NULL,
 engagement_uuid TEXT NOT NULL,
 task_id INTEGER NOT NULL,
 source_sha256 TEXT NOT NULL,
 witness_sha256 TEXT NOT NULL,
 channel_id INTEGER NOT NULL,
 request_id TEXT NOT NULL,
 checkpoint_thread TEXT NOT NULL,
 collected_at TEXT NOT NULL,
 record_json TEXT NOT NULL,
 withdrawn INTEGER NOT NULL DEFAULT 0,
 scope_kind TEXT NOT NULL CHECK (scope_kind IN ('operation', 'legacy_marker')),
 PRIMARY KEY(operation_id, engagement_uuid, witness_sha256),
 FOREIGN KEY(operation_id) REFERENCES operations(operation_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS report_observations_scope ON report_observations
 (operation_id, engagement_uuid, task_id, withdrawn);
"""
# A table created before scope kinds held only marker-scoped rows.
_ADD_SCOPE_KIND = ("ALTER TABLE report_observations ADD COLUMN scope_kind TEXT NOT NULL DEFAULT 'legacy_marker' "
                   "CHECK (scope_kind IN ('operation', 'legacy_marker'))")
_COLUMNS = ("operation_id", "engagement_uuid", "task_id", "source_sha256", "witness_sha256", "channel_id",
            "request_id", "checkpoint_thread", "collected_at", "record_json", "withdrawn", "scope_kind")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _scope(operation_id: Any, operation_uuid: Any) -> tuple[str, str]:
    if type(operation_id) is not int or operation_id <= 0:
        raise ValueError("exact operation ID required")
    if not isinstance(operation_uuid, str) or not _UUID.fullmatch(operation_uuid):
        raise ValueError("canonical operation UUID required")
    return str(operation_id), operation_uuid


def ensure_table(db: sqlite3.Connection) -> None:
    """Create the table, or give one from before scope kinds its ``scope_kind`` column (existing rows: legacy)."""
    for statement in _SCHEMA.split(";"):  # statement by statement: executescript would commit the transaction
        if statement.strip():
            db.execute(statement)
    if "scope_kind" not in {row[1] for row in db.execute("PRAGMA table_info(report_observations)")}:
        db.execute(_ADD_SCOPE_KIND)


async def _table(store: OperationMemoryStore) -> None:
    await store.initialize()
    async with store._lock:
        await store._write(ensure_table)


async def admit_observations(
    store: OperationMemoryStore, operation_id: int, engagement_uuid: str,
    *, channel_id: int, request_id: str, checkpoint_thread: str,
    records: list[Mapping[str, Any]],
) -> int:
    """Persist only caller-matched bounded records with a collection witness."""
    operation, engagement = _scope(operation_id, engagement_uuid)
    if (type(channel_id) is not int or channel_id <= 0 or not isinstance(request_id, str)
            or not request_id.startswith(f"chat:{channel_id}:request:")
            or len(request_id) > 256 or not isinstance(checkpoint_thread, str)
            or len(checkpoint_thread) > 256 or not checkpoint_thread
            or not isinstance(records, list) or len(records) > 8):
        raise ValueError("invalid report collection witness")
    prepared = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        row = dict(record)
        if (row.get("request_id") != request_id or type(row.get("task_id")) is not int
                or row["task_id"] < 0):
            continue
        source = {key: value for key, value in row.items() if key not in {"request_id", "origin"}}
        encoded = _canonical(row)
        if len(encoded.encode("utf-8")) > _MAX_RECORD_BYTES:
            continue
        source_hash = hashlib.sha256(_canonical(source).encode("utf-8")).hexdigest()
        witness = hashlib.sha256(_canonical([source_hash, channel_id, request_id,
                                                checkpoint_thread]).encode("utf-8")).hexdigest()
        prepared.append((row["task_id"], source_hash, witness, encoded))
    if not prepared:
        return 0
    def write(db: sqlite3.Connection) -> int:  # one transaction, in a worker thread
        store._ensure_operation(db, operation)
        count = ((db.execute(
            "SELECT count(*) FROM report_observations WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation'",
            (operation, engagement))).fetchone())[0]
        written = 0
        for task_id, source_hash, witness, encoded in prepared:
            if count >= _MAX_ROWS:
                break
            withdrawn = (db.execute(
                "SELECT 1 FROM report_observations WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation' AND task_id=? AND withdrawn=1 LIMIT 1",
                (operation, engagement, task_id))).fetchone()
            if withdrawn:
                continue
            existing = (db.execute(
                "SELECT 1 FROM report_observations WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation' AND witness_sha256=?",
                (operation, engagement, witness))).fetchone()
            if existing:
                continue
            db.execute(f"""INSERT INTO report_observations ({",".join(_COLUMNS)}) VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'operation')""",
                (operation, engagement, task_id, source_hash, witness, channel_id,
                 request_id, checkpoint_thread,
                 datetime.now(timezone.utc).isoformat(), encoded))
            count += 1
            written += 1
        return written

    await _table(store)
    async with store._lock:
        return await store._write(write)


async def withdraw_source(store: OperationMemoryStore, operation_id: int,
                          engagement_uuid: str, task_id: int, source_sha256: str) -> int:
    """Explicit source-bound withdrawal also suppresses all older task revisions."""
    operation, engagement = _scope(operation_id, engagement_uuid)
    if type(task_id) is not int or task_id < 0 or not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise ValueError("exact source required")
    def write(db: sqlite3.Connection) -> int:  # one transaction, in a worker thread
        exists = db.execute(
            "SELECT 1 FROM report_observations WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation' AND task_id=? AND source_sha256=?",
            (operation, engagement, task_id, source_sha256)).fetchone()
        if not exists:
            return 0
        return db.execute(
            "UPDATE report_observations SET withdrawn=1 WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation' AND task_id=?",
            (operation, engagement, task_id)).rowcount

    await _table(store)
    async with store._lock:
        return await store._write(write)


async def retained_observations(store: OperationMemoryStore, operation_id: int,
                                engagement_uuid: str) -> tuple[list[dict], int, bool]:
    """Return eight task sources plus omitted-task count; revisions stay ambiguous."""
    operation, engagement = _scope(operation_id, engagement_uuid)
    if not store.db_path.is_file():
        raise RuntimeError("retained observation store is unavailable")
    await store.initialize()
    async with store._lock:
        db = store._connection()
        table = await (await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='report_observations'"
        )).fetchone()
        if not table:
            return [], 0, False
        columns = {row[1] for row in await (await db.execute(
            "PRAGMA table_info(report_observations)")).fetchall()}
        if "scope_kind" not in columns:
            # Not converted to operation scopes yet: a storage state, never an empty scope.
            raise RuntimeError("retained observation store has not been converted")
        tasks = await (await db.execute("""SELECT task_id, max(rowid) AS latest FROM report_observations
            WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation' AND withdrawn=0 GROUP BY task_id
            ORDER BY latest DESC LIMIT ?""", (operation, engagement, _MAX_REPORT_SOURCES + 1))).fetchall()
        chosen = [row[0] for row in tasks[:_MAX_REPORT_SOURCES]]
        omitted = max(0, len(tasks) - _MAX_REPORT_SOURCES)
        total_tasks = (await (await db.execute("""SELECT count(DISTINCT task_id) FROM report_observations
            WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation' AND withdrawn=0""", (operation, engagement))).fetchone())[0]
        omitted = max(omitted, total_tasks - _MAX_REPORT_SOURCES)
        retained_count = (await (await db.execute(
            "SELECT count(*) FROM report_observations WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation'",
            (operation, engagement))).fetchone())[0]
        capacity_reached = retained_count >= _MAX_ROWS
        if not chosen:
            return [], omitted, capacity_reached
        marks = ",".join("?" for _ in chosen)
        rows = await (await db.execute(f"""SELECT task_id, source_sha256, channel_id,
            request_id, checkpoint_thread, collected_at, record_json FROM report_observations
            WHERE operation_id=? AND engagement_uuid=? AND scope_kind='operation' AND withdrawn=0 AND task_id IN ({marks})
            ORDER BY rowid ASC LIMIT ?""", (operation, engagement, *chosen, _MAX_ROWS + 1))).fetchall()
    by_task: dict[int, dict[str, tuple[dict, list[str], int]]] = {}
    for row in rows[:_MAX_ROWS]:
        try:
            record = json.loads(row[6])
        except (TypeError, ValueError):
            continue
        witnesses = by_task.setdefault(row[0], {})
        if row[1] not in witnesses:
            witnesses[row[1]] = (record, [], 0)
        first, shown_witnesses, count = witnesses[row[1]]
        witness = f"channel {row[2]}; request {row[3]}; thread {row[4]}; collected {row[5]}"
        if witness not in shown_witnesses:
            if len(shown_witnesses) < 8:
                shown_witnesses.append(witness)
            witnesses[row[1]] = (first, shown_witnesses, count + 1)
    result = []
    for task_id in chosen:
        revisions = by_task.get(task_id, {})
        if not revisions:
            continue
        record, witnesses, witness_count = next(iter(revisions.values()))
        record["collection_witnesses"] = witnesses
        record["collection_witnesses_omitted"] = max(0, witness_count - len(witnesses))
        record["source_revision_sha256"] = next(iter(revisions))
        if len(revisions) != 1:
            record["source_metadata_conflict"] = True
            record["revision_ambiguity"] = True
        if capacity_reached:
            # Once writes are refused, a later contradicting revision may be
            # absent from this store. Keep excerpts visible but do not promote
            # any retained row as a supported current-scope fact.
            record["source_metadata_conflict"] = True
            record["retention_capacity_exhausted"] = True
        result.append(record)
    return result, omitted, capacity_reached


def legacy_report_count(db: sqlite3.Connection, operation_id: int) -> int:
    """For the lifetime conversion: rows this operation number retained under an engagement marker."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='report_observations'").fetchone():
        return 0
    if "scope_kind" not in {row[1] for row in db.execute("PRAGMA table_info(report_observations)")}:
        return int(db.execute("SELECT count(*) FROM report_observations WHERE operation_id=?",
                              (str(operation_id),)).fetchone()[0])
    return int(db.execute("SELECT count(*) FROM report_observations WHERE operation_id=? AND scope_kind='legacy_marker'",
                          (str(operation_id),)).fetchone()[0])


def upgrade_layout(db: sqlite3.Connection) -> None:
    """Inside the caller's conversion transaction: give an existing table its scope kinds (rows: legacy)."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='report_observations'").fetchone():
        ensure_table(db)


def convert_legacy_reports(db: sqlite3.Connection, operation_id: int, marker_uuid: str, operation_uuid: str) -> int:
    """Inside the caller's conversion transaction: move this operation's rows retained under its legacy marker to
    its operation UUID, in place (rowid, hashes, witnesses, order and withdrawal kept). A row already present under
    the operation UUID with identical columns is the same collection replayed, so the marker copy is dropped; any
    other difference is a collision and raises ``ValueError``. Returns the rows moved."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='report_observations'").fetchone():
        return 0
    ensure_table(db)
    operation = str(int(operation_id))
    compared = [column for column in _COLUMNS if column not in {"engagement_uuid", "scope_kind"}]
    moved = 0
    rows = db.execute(
        f"SELECT rowid, {','.join(compared)} FROM report_observations "
        "WHERE operation_id=? AND engagement_uuid=? AND scope_kind='legacy_marker' ORDER BY rowid",
        (operation, marker_uuid)).fetchall()
    for row in rows:
        values = tuple(row)[1:]
        existing = db.execute(
            f"SELECT {','.join(compared)} FROM report_observations "
            "WHERE operation_id=? AND engagement_uuid=? AND witness_sha256=?",
            (operation, operation_uuid, values[compared.index("witness_sha256")])).fetchone()
        if existing is not None:
            if tuple(existing) != values:
                raise ValueError("a retained report row collides with a different row under the operation UUID")
            db.execute("DELETE FROM report_observations WHERE rowid=?", (row[0],))
            continue
        db.execute("UPDATE report_observations SET engagement_uuid=?, scope_kind='operation' WHERE rowid=?",
                   (operation_uuid, row[0]))
        moved += 1
    return moved
