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
from runtime_db import DatabaseUnavailable, database_path, run_write_transaction, unavailable_message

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
# earlier process received (lost with that process) from one Mythic may still be delivering. Request ids restart
# with a Mythic reset, so the turn stamps the receipt with the operation UUID it verified; another process's receipt
# counts at startup only when that UUID is the current one.
def _ensure_receipt_table(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS sage_chat_request_receipts ("
        "operation_id INTEGER NOT NULL, request_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, "
        "process_uuid TEXT NOT NULL, PRIMARY KEY (operation_id, request_id))"
    )
    columns = {row[1] for row in db.execute("PRAGMA table_info(sage_chat_request_receipts)")}
    if "operation_uuid" not in columns:
        db.execute("ALTER TABLE sage_chat_request_receipts ADD COLUMN operation_uuid TEXT")


async def _receipt_write(body) -> Any:
    path = channel_session_db_path()

    def run(db: sqlite3.Connection) -> Any:
        _ensure_receipt_table(db)
        return body(db)

    try:
        return await run_write_transaction(path, run)
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc


async def record_request_receipt(
    request: ChatRequest, process_id: str, operation_uuid: str | None = None
) -> None:
    """Record that ``process_id`` received ``request``; a redelivery (a card decision) replaces it.

    ``operation_uuid`` is the operation identity this process last verified, if any. A stale one only makes
    startup hold the request for Mythic's delivery window. A receipt taken over by another process keeps no stamp
    of the earlier one."""
    operation_id, request_id = int(request.OperationID or 0), int(request.RequestID or 0)
    if operation_id <= 0 or request_id <= 0 or not process_id:
        return
    await _receipt_write(lambda db: db.execute(
        "INSERT INTO sage_chat_request_receipts "
        "(operation_id, request_id, channel_id, process_uuid, operation_uuid) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (operation_id, request_id) DO UPDATE SET "
        "operation_uuid = CASE WHEN process_uuid = excluded.process_uuid "
        "AND channel_id = excluded.channel_id THEN COALESCE(operation_uuid, excluded.operation_uuid) "
        "ELSE excluded.operation_uuid END, "
        "channel_id = excluded.channel_id, process_uuid = excluded.process_uuid",
        (operation_id, request_id, int(request.ChannelID or 0), str(process_id), operation_uuid or None),
    ))


async def stamp_request_receipt(request: ChatRequest, process_id: str, operation_uuid: str) -> None:
    """Mark this process's receipt as received under the verified operation ``operation_uuid``."""
    operation_id, request_id = int(request.OperationID or 0), int(request.RequestID or 0)
    if operation_id <= 0 or request_id <= 0 or not process_id or not operation_uuid:
        return
    await _receipt_write(lambda db: db.execute(
        "INSERT INTO sage_chat_request_receipts "
        "(operation_id, request_id, channel_id, process_uuid, operation_uuid) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (operation_id, request_id) DO UPDATE SET channel_id = excluded.channel_id, "
        "process_uuid = excluded.process_uuid, operation_uuid = excluded.operation_uuid",
        (operation_id, request_id, int(request.ChannelID or 0), str(process_id), str(operation_uuid)),
    ))


async def request_receipt(operation_id: int, request_id: int) -> tuple[str, str | None] | None:
    """``(process_uuid, operation_uuid or None)`` of the process that last received this request, or None."""
    row = await _receipt_write(lambda db: db.execute(
        "SELECT process_uuid, operation_uuid FROM sage_chat_request_receipts "
        "WHERE operation_id=? AND request_id=?",
        (int(operation_id), int(request_id)),
    ).fetchone())
    return (str(row[0]), str(row[1]) if row[1] else None) if row else None


async def request_receipt_process(operation_id: int, request_id: int) -> str | None:
    """The identity of the process that last received this request, or None if none recorded it."""
    found = await request_receipt(operation_id, request_id)
    return found[0] if found else None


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


def _decode_record(row: Any, operation_id: int, channel_id: int) -> dict | None:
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
    return _decode_record(row, operation_id, channel_id)


class ChannelOwnerChanged(RuntimeError):
    """A write for a chat lifetime that no longer owns the channel: the channel now belongs to a newer Mythic
    operation lifetime, so a delayed, retried or stale writer must not attach its fields to the new session."""


# Which Mythic operation lifetime owns each channel's saved state. Mythic's numeric operation and channel ids
# restart after a database reset or reinstall; its operation UUID does not repeat. ``goal_floor`` hides goal
# entries an earlier lifetime recorded under the same numbers (the goal history is append-only).
def _ensure_sync_tables(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS sage_chat_channel_sessions ("
        "operation_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, "
        "schema_version INTEGER NOT NULL, payload TEXT NOT NULL, "
        "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY (operation_id, channel_id))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS sage_chat_channel_owners ("
        "operation_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, operation_uuid TEXT NOT NULL, "
        "goal_floor INTEGER NOT NULL DEFAULT 0, bound_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY (operation_id, channel_id))"
    )


def _owner_row(db: sqlite3.Connection, operation_id: int, channel_id: int) -> tuple[str, int] | None:
    row = db.execute(
        "SELECT operation_uuid, goal_floor FROM sage_chat_channel_owners WHERE operation_id=? AND channel_id=?",
        (int(operation_id), int(channel_id)),
    ).fetchone()
    return (str(row[0]), int(row[1])) if row else None


def _record_row(db: sqlite3.Connection, operation_id: int, channel_id: int) -> Any:
    return db.execute(
        "SELECT schema_version, payload FROM sage_chat_channel_sessions WHERE operation_id=? AND channel_id=?",
        (int(operation_id), int(channel_id)),
    ).fetchone()


def _write_record(db: sqlite3.Connection, payload: dict) -> None:
    if payload.get("operation_uuid"):
        # A record bound to Mythic's operation UUID never carries Sage's old engagement marker again, even when a
        # merge started from a record saved before the conversion.
        payload = {key: value for key, value in payload.items() if key != "engagement_uuid"}
    db.execute(
        "INSERT INTO sage_chat_channel_sessions "
        "(operation_id, channel_id, schema_version, payload, updated_at) "
        "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(operation_id, channel_id) DO UPDATE SET "
        "schema_version=excluded.schema_version, payload=excluded.payload, "
        "updated_at=excluded.updated_at",
        (payload["operation_id"], payload["channel_id"], CHANNEL_SESSION_SCHEMA_VERSION,
         json.dumps(payload, sort_keys=True, separators=(",", ":"))),
    )


def _check_owner(db: sqlite3.Connection, operation_id: int, channel_id: int, operation_uuid: Any) -> None:
    owner = _owner_row(db, operation_id, channel_id)
    if owner is not None and operation_uuid != owner[0]:
        raise ChannelOwnerChanged("this channel's saved session belongs to a newer Mythic operation")


async def _session_write(body) -> Any:
    path = channel_session_db_path()

    def run(db: sqlite3.Connection) -> Any:
        _ensure_sync_tables(db)
        return body(db)

    try:
        return await run_write_transaction(path, run)
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(unavailable_message(path, exc)) from exc


async def save_channel_session_record(record: dict) -> None:
    """Replace the channel's record in one transaction, only for the lifetime that owns the channel.

    A record names its ``operation_uuid``; once the channel has an owner, a record for any other lifetime (or
    none) is refused with ``ChannelOwnerChanged``, in the same transaction as the write.
    """
    payload = dict(record)
    payload["schema_version"] = CHANNEL_SESSION_SCHEMA_VERSION
    payload["operation_id"] = int(payload["operation_id"])
    payload["channel_id"] = int(payload["channel_id"])

    def body(db: sqlite3.Connection) -> None:
        _check_owner(db, payload["operation_id"], payload["channel_id"], payload.get("operation_uuid"))
        _write_record(db, payload)

    await _session_write(body)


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
    expected_operation_uuid: str | None = None,
    **fields: Any,
) -> bool:
    """Merge fields into an existing record in one transaction.

    False when absent, bound to another generation, or (with ``expected_operation_uuid``) owned by another
    Mythic operation lifetime. An unreadable row raises ``ChannelSessionRecordInvalid``.
    """
    def body(db: sqlite3.Connection) -> bool:
        record = _decode_record(_record_row(db, operation_id, channel_id), operation_id, channel_id)
        if record is None:
            return False
        if expected_thread_id is not None and record.get("thread_id") != expected_thread_id:
            return False
        if expected_operation_uuid is not None:
            owner = _owner_row(db, operation_id, channel_id)
            saved = record.get("operation_uuid")
            if (owner is not None and owner[0] != expected_operation_uuid) or (
                saved is not None and saved != expected_operation_uuid
            ):
                return False
        record.update(fields)
        _write_record(db, record)
        return True

    return await _session_write(body)


async def retire_channel_session_record(
    operation_id: int,
    channel_id: int,
    *,
    thread_id: str,
    reason: str,
    operation_uuid: str | None = None,
) -> bool:
    """Mark an intentionally dropped session so a later restart keeps today's refusal."""
    try:
        return await update_channel_session_record(
            operation_id,
            channel_id,
            expected_thread_id=thread_id,
            expected_operation_uuid=operation_uuid,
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
                operation_uuid=getattr(current, "_operation_uuid", None) or None,
            )
        except DatabaseUnavailable:
            # The in-memory drop already happened; a later restore then sees an active row and
            # validates it like any other, so this degrades to restoration, never to new authority.
            pass
    return True


# ------------------------------------------------------------------------------------------------
# Channel lifetimes: which Mythic operation (by its UUID) the saved state under two numbers belongs to
# ------------------------------------------------------------------------------------------------

async def load_channel_owner(operation_id: int, channel_id: int) -> str | None:
    """The operation UUID that owns this channel's saved state, or ``None`` before any was bound."""
    owner = await _session_write(lambda db: _owner_row(db, operation_id, channel_id))
    return owner[0] if owner else None


def channel_goal_floor(db_path: str | Path, operation_id: int, channel_id: int) -> int:
    """Goal entries at or below this id belong to an earlier lifetime of the same numbers (0: none hidden)."""
    path = Path(db_path)
    if not path.exists():
        return 0
    connection = sqlite3.connect(str(path), timeout=5)
    try:
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sage_chat_channel_owners'"
        ).fetchone() is None:
            return 0
        row = connection.execute(
            "SELECT goal_floor FROM sage_chat_channel_owners WHERE operation_id=? AND channel_id=?",
            (int(operation_id), int(channel_id)),
        ).fetchone()
    finally:
        connection.close()
    return int(row[0]) if row else 0


async def bind_channel_owner(
    operation_id: int, channel_id: int, operation_uuid: str, *, thread_id: str | None = None
) -> bool:
    """Bind a channel saved before owners existed to the operation it was proven to belong to, once.

    With ``thread_id``, the saved record naming that generation is stamped in the same transaction. False when
    another lifetime already owns the channel."""
    def body(db: sqlite3.Connection) -> bool:
        owner = _owner_row(db, operation_id, channel_id)
        if owner is not None:
            return owner[0] == operation_uuid
        db.execute(
            "INSERT INTO sage_chat_channel_owners (operation_id, channel_id, operation_uuid) VALUES (?, ?, ?)",
            (int(operation_id), int(channel_id), str(operation_uuid)),
        )
        if thread_id:
            record = _decode_record(_record_row(db, operation_id, channel_id), operation_id, channel_id)
            if record is not None and record.get("thread_id") == thread_id and not record.get("operation_uuid"):
                record["operation_uuid"] = str(operation_uuid)
                _write_record(db, record)
        return True

    return await _session_write(body)


def legacy_record_count(db: sqlite3.Connection, operation_id: int) -> int:
    """For the lifetime conversion: this operation number's records saved with only an engagement marker."""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sage_chat_channel_sessions'"
    ).fetchone():
        return 0
    count = 0
    for (payload,) in db.execute(
            "SELECT payload FROM sage_chat_channel_sessions WHERE operation_id=?", (int(operation_id),)):
        try:
            record = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if isinstance(record, dict) and record.get("engagement_uuid") and not record.get("operation_uuid"):
            count += 1
    return count


def convert_legacy_records(db: sqlite3.Connection, operation_id: int, marker_uuid: str, operation_uuid: str) -> int:
    """Inside the caller's conversion transaction: bind this operation's records saved under its legacy marker to its
    operation UUID. Each such record gets ``operation_uuid``, loses the marker field, and its channel gets this
    lifetime as owner when it has none. A record or owner already naming another lifetime raises ``ValueError``.
    Records under another marker, or none, are left as they are. Returns the records converted."""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sage_chat_channel_sessions'"
    ).fetchone():
        return 0
    _ensure_sync_tables(db)
    converted = 0
    rows = db.execute(
        "SELECT channel_id, schema_version, payload FROM sage_chat_channel_sessions WHERE operation_id=? "
        "ORDER BY channel_id", (int(operation_id),)).fetchall()
    for channel_id, schema_version, payload in rows:
        try:
            record = _decode_record((schema_version, payload), operation_id, channel_id)
        except ChannelSessionRecordInvalid:
            continue  # unreadable rows keep today's refusal and are never rewritten
        if record is None or record.get("engagement_uuid") != marker_uuid:
            continue
        saved = record.get("operation_uuid")
        owner = _owner_row(db, operation_id, channel_id)
        if (saved and saved != operation_uuid) or (owner is not None and owner[0] != operation_uuid):
            raise ValueError("a saved chat of this operation already belongs to another operation lifetime")
        if owner is None:
            db.execute(
                "INSERT INTO sage_chat_channel_owners (operation_id, channel_id, operation_uuid) VALUES (?, ?, ?)",
                (int(operation_id), int(channel_id), operation_uuid),
            )
        record["operation_uuid"] = operation_uuid
        _write_record(db, record)
        converted += 1
    return converted


async def begin_channel_lifetime(
    operation_id: int, channel_id: int, operation_uuid: str, *, previous_owner: str | None
) -> bool:
    """Give the channel's numbers to a new Mythic operation lifetime, in one transaction.

    The earlier lifetime's record, coding-agent selection and controller-recovery row move to
    ``sage_chat_superseded_channels`` (its checkpoints stay where they are, unreferenced); its seen-marker and
    new-channel mark are cleared; its goal entries fall below the new floor. The request then runs exactly as a never-seen channel. False when the
    owner changed since the caller read it (the caller decides again)."""
    def body(db: sqlite3.Connection) -> bool:
        owner = _owner_row(db, operation_id, channel_id)
        current = owner[0] if owner else None
        if current == operation_uuid:
            return True
        if current != previous_owner:
            return False
        ids = (int(operation_id), int(channel_id))
        db.execute(
            "CREATE TABLE IF NOT EXISTS sage_chat_superseded_channels ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, "
            "previous_operation_uuid TEXT, operation_uuid TEXT NOT NULL, session_payload TEXT, acp_binding TEXT, "
            "controller_recovery TEXT, "
            "superseded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        record_row = _record_row(db, *ids)
        acp = (
            db.execute("SELECT profile, model FROM sage_acp_channel_bindings WHERE operation_id=? AND channel_id=?",
                       ids).fetchone()
            if "sage_acp_channel_bindings" in tables else None
        )
        recovery = (
            db.execute("SELECT binding_digest, phase, payload FROM sage_auto_controller_recovery "
                       "WHERE operation_id=? AND channel_id=?", ids).fetchone()
            if "sage_auto_controller_recovery" in tables else None
        )
        if record_row is not None or acp is not None or recovery is not None:
            db.execute(
                "INSERT INTO sage_chat_superseded_channels (operation_id, channel_id, previous_operation_uuid, "
                "operation_uuid, session_payload, acp_binding, controller_recovery) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (*ids, previous_owner, str(operation_uuid), record_row[1] if record_row else None,
                 json.dumps({"profile": acp[0], "model": acp[1]}) if acp else None,
                 json.dumps({"binding_digest": recovery[0], "phase": recovery[1], "payload": recovery[2]})
                 if recovery else None),
            )
        db.execute("DELETE FROM sage_chat_channel_sessions WHERE operation_id=? AND channel_id=?", ids)
        for table in ("sage_chat_channel_markers", "sage_chat_channels_without_session", "sage_acp_channel_bindings",
                      "sage_auto_controller_recovery"):
            if table in tables:
                db.execute(f"DELETE FROM {table} WHERE operation_id=? AND channel_id=?", ids)
        floor = 0
        if "channel_goals" in tables:
            floor = int(db.execute(
                "SELECT COALESCE(MAX(id), 0) FROM channel_goals WHERE mythic_operation_id=? AND channel_id=?", ids
            ).fetchone()[0])
        db.execute(
            "INSERT INTO sage_chat_channel_owners (operation_id, channel_id, operation_uuid, goal_floor, bound_at) "
            "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(operation_id, channel_id) DO UPDATE SET "
            "operation_uuid=excluded.operation_uuid, goal_floor=excluded.goal_floor, bound_at=excluded.bound_at",
            (*ids, str(operation_uuid), floor),
        )
        return True

    return await _session_write(body)
