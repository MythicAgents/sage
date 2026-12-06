"""Channel-keyed adapter over ``Model``'s session registry.

The session key is ``str(ChannelID)`` — the only stable per-conversation id (``RequestID``
changes per turn). This is a thin wrapper over the existing
``add_session``/``get_session``/``remove_session`` in ``ai.langgraph.model`` so the chat
container reuses the same registry the PayloadType path used, keyed by channel instead of task.
"""

from __future__ import annotations

import aiosqlite
import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from mythic_container.ChatBase import ChatRequest
from runtime_db import DatabaseUnavailable, database_path, unavailable_message

try:  # package vs. flat import, matching the rest of ai/langgraph
    from ai.langgraph.model import add_session, get_session, remove_session
except ImportError:  # pragma: no cover - exercised only under alternate import roots
    from ..ai.langgraph.model import add_session, get_session, remove_session  # type: ignore

if TYPE_CHECKING:
    from ai.langgraph.model import Model


# Model.initialize() uses this same runtime SQLite file for LangGraph checkpoints. A tiny
# channel marker survives process restarts without introducing a second state store.
_CHANNEL_MARKER_DB_PATH: str | None = None


def _connect(path: str | Path) -> aiosqlite.Connection:
    """An autocommit connection: each write here is one statement, so it takes and releases sage.db's write lock
    inside one call and never holds it across an ``await`` (see ``runtime_db.run_write_transaction``)."""
    return aiosqlite.connect(path, timeout=5, isolation_level=None)


async def claim_channel_marker(request: ChatRequest) -> bool:
    """Atomically mark a native channel as seen; return True only on its first claim.

    A fresh process has no channel Model registry. Existing markers let the chat service
    distinguish a restarted channel from a new channel even when Mythic sends empty
    Context. Database failures propagate and stop the request before Model invocation.
    """
    path = _CHANNEL_MARKER_DB_PATH or database_path()
    try:
        async with _connect(path) as db:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS sage_chat_channel_markers ("
                "operation_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, "
                "PRIMARY KEY (operation_id, channel_id))"
            )
            cursor = await db.execute(
                "INSERT OR IGNORE INTO sage_chat_channel_markers "
                "(operation_id, channel_id) VALUES (?, ?)",
                (int(request.OperationID), int(request.ChannelID)),
            )
            await db.commit()
            return cursor.rowcount == 1
    except sqlite3.OperationalError as exc:
        # This is the first sage.db access on a chat turn; name the file in the operator-facing error.
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc

# A channel Sage has seen but never built a session for: it received only slash commands, or its first
# Model failed to build (for example an invalid model setting). Durable, so a restart still treats it as a
# new channel instead of refusing it. A saved channel record always takes precedence over this mark.
async def _channels_without_session(db: aiosqlite.Connection) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS sage_chat_channels_without_session ("
        "operation_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, "
        "PRIMARY KEY (operation_id, channel_id))"
    )


async def mark_channel_without_session(request: ChatRequest) -> None:
    path = channel_session_db_path()
    try:
        async with _connect(path) as db:
            await _channels_without_session(db)
            await db.execute(
                "INSERT OR IGNORE INTO sage_chat_channels_without_session "
                "(operation_id, channel_id) VALUES (?, ?)",
                (int(request.OperationID), int(request.ChannelID)),
            )
            await db.commit()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc


async def channel_without_session(operation_id: int, channel_id: int) -> bool:
    path = channel_session_db_path()
    try:
        async with _connect(path) as db:
            await _channels_without_session(db)
            cursor = await db.execute(
                "SELECT 1 FROM sage_chat_channels_without_session WHERE operation_id=? AND channel_id=?",
                (int(operation_id), int(channel_id)),
            )
            row = await cursor.fetchone()
            await db.commit()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc
    return row is not None


async def clear_channel_without_session(request: ChatRequest) -> None:
    path = channel_session_db_path()
    try:
        async with _connect(path) as db:
            await _channels_without_session(db)
            await db.execute(
                "DELETE FROM sage_chat_channels_without_session WHERE operation_id=? AND channel_id=?",
                (int(request.OperationID), int(request.ChannelID)),
            )
            await db.commit()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc


# Which Sage process received each chat request: four ids, no content. ``chat()`` writes it first, before the
# channel lock, so a request queued behind a busy turn is recorded too. At startup it tells a request an
# earlier process received (lost with that process) from one Mythic may still be delivering.
async def _request_receipts(db: aiosqlite.Connection) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS sage_chat_request_receipts ("
        "operation_id INTEGER NOT NULL, request_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, "
        "process_uuid TEXT NOT NULL, PRIMARY KEY (operation_id, request_id))"
    )


async def record_request_receipt(request: ChatRequest, process_id: str) -> None:
    """Record that ``process_id`` received ``request``; a redelivery (a card decision) replaces it."""
    operation_id, request_id = int(request.OperationID or 0), int(request.RequestID or 0)
    if operation_id <= 0 or request_id <= 0 or not process_id:
        return
    async with _connect(channel_session_db_path()) as db:
        await _request_receipts(db)
        await db.execute(
            "INSERT INTO sage_chat_request_receipts (operation_id, request_id, channel_id, process_uuid) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (operation_id, request_id) DO UPDATE SET "
            "channel_id = excluded.channel_id, process_uuid = excluded.process_uuid",
            (operation_id, request_id, int(request.ChannelID or 0), str(process_id)),
        )
        await db.commit()


async def request_receipt_process(operation_id: int, request_id: int) -> str | None:
    """The identity of the process that last received this request, or None if none recorded it."""
    async with _connect(channel_session_db_path()) as db:
        await _request_receipts(db)
        cursor = await db.execute(
            "SELECT process_uuid FROM sage_chat_request_receipts WHERE operation_id=? AND request_id=?",
            (int(operation_id), int(request_id)),
        )
        row = await cursor.fetchone()
        await db.commit()
    return str(row[0]) if row else None


# Versioned per-channel restoration record, kept beside the marker in the same runtime file.
# The LangGraph checkpoint stays the owner of conversation history; this row holds only what the
# checkpoint does not: which generation the channel uses, the identity/config it was bound to, the
# runtime ``/mode`` override, the engagement binding, an outstanding approval card and its claim.
# It never holds secrets: config is a SHA-256 signature and actions are rebuilt from the checkpoint.
CHANNEL_SESSION_SCHEMA_VERSION = 1
CHANNEL_SESSION_ACTIVE = "active"
CHANNEL_SESSION_RETIRED = "retired"


class ChannelSessionRecordInvalid(ValueError):
    """The stored channel record is unreadable or has an unsupported schema."""


def channel_session_db_path() -> str:
    """The runtime file holding markers, channel records and LangGraph checkpoints."""
    return str(_CHANNEL_MARKER_DB_PATH or database_path())


async def _ensure_session_table(db: aiosqlite.Connection) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS sage_chat_channel_sessions ("
        "operation_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, "
        "schema_version INTEGER NOT NULL, payload TEXT NOT NULL, "
        "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY (operation_id, channel_id))"
    )


async def load_channel_session_record(operation_id: int, channel_id: int) -> dict | None:
    """Return the stored record, ``None`` when absent; an unreadable row raises."""
    path = channel_session_db_path()
    try:
        async with _connect(path) as db:
            await _ensure_session_table(db)
            cursor = await db.execute(
                "SELECT schema_version, payload FROM sage_chat_channel_sessions "
                "WHERE operation_id=? AND channel_id=?",
                (int(operation_id), int(channel_id)),
            )
            row = await cursor.fetchone()
            await db.commit()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc
    if row is None:
        return None
    schema_version, payload = row
    if schema_version != CHANNEL_SESSION_SCHEMA_VERSION:
        raise ChannelSessionRecordInvalid(
            f"unsupported channel session schema {schema_version!r}"
        )
    try:
        record = json.loads(payload)
    except (TypeError, ValueError) as exc:
        raise ChannelSessionRecordInvalid("channel session record is not valid JSON") from exc
    if (
        not isinstance(record, dict)
        or record.get("schema_version") != CHANNEL_SESSION_SCHEMA_VERSION
        or record.get("operation_id") != int(operation_id)
        or record.get("channel_id") != int(channel_id)
        or record.get("status") not in {CHANNEL_SESSION_ACTIVE, CHANNEL_SESSION_RETIRED}
        or not isinstance(record.get("thread_id"), str)
    ):
        raise ChannelSessionRecordInvalid("channel session record has an invalid shape")
    return record


async def save_channel_session_record(record: dict) -> None:
    """Replace the channel's record in one transaction."""
    payload = dict(record)
    payload["schema_version"] = CHANNEL_SESSION_SCHEMA_VERSION
    operation_id = int(payload["operation_id"])
    channel_id = int(payload["channel_id"])
    payload["operation_id"] = operation_id
    payload["channel_id"] = channel_id
    path = channel_session_db_path()
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    try:
        async with _connect(path) as db:
            await _ensure_session_table(db)
            await db.execute(
                "INSERT INTO sage_chat_channel_sessions "
                "(operation_id, channel_id, schema_version, payload, updated_at) "
                "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(operation_id, channel_id) DO UPDATE SET "
                "schema_version=excluded.schema_version, payload=excluded.payload, "
                "updated_at=excluded.updated_at",
                (operation_id, channel_id, CHANNEL_SESSION_SCHEMA_VERSION, encoded),
            )
            await db.commit()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc


# A channel's coding-agent selection (`/acp`): which deployment-provisioned profile it uses and the model it
# selected. Independent of the LLM channel session above, so a slash-only channel keeps it too. It never holds
# transport, session or process identity: after a restart the channel is disconnected until it reconnects.
async def _ensure_acp_binding_table(db: aiosqlite.Connection) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS sage_acp_channel_bindings ("
        "operation_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, "
        "profile TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', "
        "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY (operation_id, channel_id))"
    )


async def load_acp_binding(operation_id: int, channel_id: int) -> dict[str, str] | None:
    """Return ``{"profile", "model"}`` for the channel, or ``None`` when it has no selection."""
    path = channel_session_db_path()
    try:
        async with _connect(path) as db:
            await _ensure_acp_binding_table(db)
            cursor = await db.execute(
                "SELECT profile, model FROM sage_acp_channel_bindings WHERE operation_id=? AND channel_id=?",
                (int(operation_id), int(channel_id)),
            )
            row = await cursor.fetchone()
            await db.commit()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc
    if row is None:
        return None
    return {"profile": str(row[0]), "model": str(row[1] or "")}


async def save_acp_binding(operation_id: int, channel_id: int, *, profile: str, model: str = "") -> None:
    path = channel_session_db_path()
    try:
        async with _connect(path) as db:
            await _ensure_acp_binding_table(db)
            await db.execute(
                "INSERT INTO sage_acp_channel_bindings (operation_id, channel_id, profile, model, updated_at) "
                "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(operation_id, channel_id) DO UPDATE SET "
                "profile=excluded.profile, model=excluded.model, updated_at=excluded.updated_at",
                (int(operation_id), int(channel_id), str(profile), str(model or "")),
            )
            await db.commit()
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc


async def delete_acp_binding(operation_id: int, channel_id: int) -> bool:
    path = channel_session_db_path()
    try:
        async with _connect(path) as db:
            await _ensure_acp_binding_table(db)
            cursor = await db.execute(
                "DELETE FROM sage_acp_channel_bindings WHERE operation_id=? AND channel_id=?",
                (int(operation_id), int(channel_id)),
            )
            await db.commit()
            return cursor.rowcount > 0
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc


async def update_channel_session_record(
    operation_id: int,
    channel_id: int,
    *,
    expected_thread_id: str | None = None,
    **fields: Any,
) -> bool:
    """Merge fields into an existing record; False when absent or bound to another generation."""
    record = await load_channel_session_record(operation_id, channel_id)
    if record is None:
        return False
    if expected_thread_id is not None and record.get("thread_id") != expected_thread_id:
        return False
    record.update(fields)
    await save_channel_session_record(record)
    return True


async def retire_channel_session_record(
    operation_id: int,
    channel_id: int,
    *,
    thread_id: str,
    reason: str,
) -> bool:
    """Mark an intentionally dropped session so a later restart keeps today's refusal."""
    try:
        return await update_channel_session_record(
            operation_id,
            channel_id,
            expected_thread_id=thread_id,
            status=CHANNEL_SESSION_RETIRED,
            retired_reason=str(reason or "dropped"),
            pending=None,
        )
    except ChannelSessionRecordInvalid:
        return False


def channel_session_key(request: ChatRequest) -> str:
    return str(request.ChannelID)


def next_channel_thread_id(request: ChatRequest) -> str:
    key = channel_session_key(request)
    # This identifier is also a durable LangGraph checkpoint key. A process-local counter would
    # restart at 1 after every Sage restart and could reattach a new Model to an old pending HITL
    # checkpoint. A random generation keeps replacement/restart sessions collision-resistant.
    return f"{key}:generation:{uuid4().hex}"


def bind_channel_thread_id(request: ChatRequest, model: "Model") -> str:
    thread_id = str(getattr(model, "_thread_id_override", "") or "").strip()
    if thread_id:
        return thread_id
    thread_id = next_channel_thread_id(request)
    model._thread_id_override = thread_id
    return thread_id


async def get_channel_session(request: ChatRequest) -> "Model | None":
    return await get_session(channel_session_key(request))


async def put_channel_session(request: ChatRequest, model: "Model") -> None:
    await add_session(channel_session_key(request), model)


async def drop_channel_session(
    request: ChatRequest,
    *,
    expected_model: "Model | None" = None,
    reason: str = "dropped",
    retire: bool = True,
) -> bool:
    current = await get_channel_session(request)
    if expected_model is not None and current is not expected_model:
        return False
    await remove_session(channel_session_key(request))
    if not retire:
        # The caller replaces this Model on the same generation at once (an OpenAI route settings change
        # on an idle channel); the record stays active and keeps naming that generation.
        return True
    # An intentional drop (stop, cancel, runtime error, rotation) keeps today's "start a new chat"
    # outcome after a restart too. Only a session still registered when the process died is restored.
    thread_id = str(getattr(current, "_thread_id_override", "") or "")
    if thread_id:
        try:
            await retire_channel_session_record(
                int(request.OperationID),
                int(request.ChannelID),
                thread_id=thread_id,
                reason=reason,
            )
        except DatabaseUnavailable:
            # The in-memory drop already happened; a later restore then sees an active row and
            # validates it like any other, so this degrades to restoration, never to new authority.
            pass
    return True
