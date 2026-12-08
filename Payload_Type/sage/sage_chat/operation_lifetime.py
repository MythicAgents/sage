"""One identity for a Mythic operation lifetime: Mythic's own ``operation.uuid``.

Sage's engagement ledger, retained report observations and saved chats are scoped to an operation lifetime. Mythic
reuses its numeric operation and channel ids after a database reset or a reinstall; its operation UUID does not
repeat. ``verified_lifetime`` is the one place that decides which lifetime a request belongs to: it reads the UUID on
the authenticated client and returns it only once the database it was given records that lifetime
(``sage_operation_lifetimes``).

Data saved before Sage used the UUID is keyed by Sage's own engagement marker, an operation event-log row. The first
access for a lifetime whose database holds such data reads the UUID and the earliest marker together, then converts
the ledger, the retained report rows and the saved chats that marker proves in one SQLite transaction with the
lifetime's receipt. After that, and on a database with nothing to convert, the event log is never read again. When
the evidence is unreadable or conflicts, nothing is converted or recorded and the caller refuses with the reason;
the next request tries again.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any

try:
    from ai.langgraph import engagement_store
except ImportError:  # pragma: no cover - package-relative fallback
    from ..ai.langgraph import engagement_store  # type: ignore
from runtime_db import database_path, run_write_transaction

from . import report_observations
from . import session as chat_session
from .report_identity import MARKER_ABSENT, MARKER_PRESENT, lifetime_evidence, operation_uuid


RECEIPTS = "sage_operation_lifetimes"
_RECEIPT_TABLE = f"""CREATE TABLE IF NOT EXISTS {RECEIPTS} (
    mythic_operation_id INTEGER NOT NULL CHECK (mythic_operation_id >= 1),
    operation_uuid TEXT NOT NULL UNIQUE CHECK (length(operation_uuid) = 36),
    legacy_state TEXT NOT NULL CHECK (legacy_state IN ('no_legacy', 'converted', 'not_matched', 'marker_absent')),
    legacy_marker TEXT UNIQUE,
    ledger_operation_id INTEGER,
    report_rows INTEGER NOT NULL DEFAULT 0,
    chat_records INTEGER NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (mythic_operation_id, operation_uuid)
)"""

NO_LEGACY = "no_legacy"          # nothing saved before Sage used the UUID under this operation number
CONVERTED = "converted"          # the marker proved saved data, which now belongs to this lifetime
NOT_MATCHED = "not_matched"      # the marker matched nothing: what is saved belongs to earlier lifetimes
MARKER_WAS_ABSENT = "marker_absent"  # saved data exists but no marker proves it: kept, never shown

LEGACY_UNAVAILABLE_NOTICE = (
    "Some ledger, report or chat history saved under this operation's numbers before Sage used Mythic's operation "
    "UUID could not be matched to this operation. It is kept, and not shown."
)


@dataclass(frozen=True)
class Lifetime:
    """``operation_uuid`` when verified and recorded, else None with the operator-facing ``reason``."""

    operation_uuid: str | None
    reason: str = ""
    legacy_unavailable: bool = False


class _Changed(ValueError):
    """Saved data changed between the read and the write: decided again on the next request."""


def _counts(db: sqlite3.Connection, operation_id: int) -> int:
    return (engagement_store.unconverted_ledger_count(db, operation_id)
            + report_observations.legacy_report_count(db, operation_id)
            + chat_session.legacy_record_count(db, operation_id))


def _receipt(db: sqlite3.Connection, current: str) -> tuple[int, str] | None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (RECEIPTS,)).fetchone():
        return None
    row = db.execute(
        f"SELECT mythic_operation_id, legacy_state FROM {RECEIPTS} WHERE operation_uuid=?", (current,)
    ).fetchone()
    return (int(row[0]), str(row[1])) if row else None


def _read_state(path: Path, operation_id: int, current: str) -> tuple[tuple[int, str] | None, int]:
    """Read-only: this lifetime's receipt, and how much data saved before the UUID waits for conversion."""
    if not path.exists():
        return None, 0
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        receipt = _receipt(connection, current)
        return receipt, (0 if receipt is not None else _counts(connection, operation_id))
    finally:
        connection.close()


def _convert(db: sqlite3.Connection, operation_id: int, current: str, marker: str | None, read_candidates: int) -> str:
    """One transaction: convert what ``marker`` proves and record the lifetime. Any exception rolls all of it back."""
    db.execute(_RECEIPT_TABLE)
    receipt = _receipt(db, current)
    if receipt is not None:  # a concurrent first access, or a retry, recorded it already
        if receipt[0] != operation_id:
            raise ValueError("this operation UUID is recorded for another Mythic operation")
        return receipt[1]
    candidates = _counts(db, operation_id)
    if candidates and not read_candidates:
        raise _Changed("saved data appeared while Sage was checking this operation")
    # Stored layouts move to explicit lifetimes whatever the marker shows, so every later read is by the UUID alone.
    if engagement_store._columns(db, "esl_operations"):
        engagement_store.upgrade_identity_layout(db)
    report_observations.upgrade_layout(db)
    ledger_id, reports, chats = None, 0, 0
    if marker:
        if db.execute(f"SELECT 1 FROM {RECEIPTS} WHERE legacy_marker=?", (marker,)).fetchone():
            raise ValueError("this engagement marker was already converted for another operation lifetime")
        ledger_id = engagement_store.convert_legacy_ledger(db, operation_id, marker, current)
        reports = report_observations.convert_legacy_reports(db, operation_id, marker, current)
        chats = chat_session.convert_legacy_records(db, operation_id, marker, current)
        state = CONVERTED if (ledger_id is not None or reports or chats) else NOT_MATCHED
    else:
        state = MARKER_WAS_ABSENT if candidates else NO_LEGACY
    db.execute(
        f"INSERT INTO {RECEIPTS} (mythic_operation_id, operation_uuid, legacy_state, legacy_marker, "
        "ledger_operation_id, report_rows, chat_records, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (operation_id, current, state, marker, ledger_id, reports, chats, datetime.now(timezone.utc).isoformat()),
    )
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("the conversion would break a stored reference")
    return state


async def verified_lifetime(client: Any, operation_id: Any, *, db_path: str | Path | None = None) -> Lifetime:
    """The exact operation's verified UUID once ``db_path`` (sage.db by default) records its lifetime.

    Never creates anything in Mythic. Refuses (``operation_uuid`` None, with a reason) when the UUID cannot be
    verified, the database cannot be read or written, or the saved data's evidence is unreadable or conflicts.
    """
    if type(operation_id) is not int or operation_id <= 0:
        return Lifetime(None, "this request has no Mythic operation id")
    current = await operation_uuid(client, operation_id)
    if not current:
        return Lifetime(None, "Mythic did not return this operation's identity")
    path = Path(db_path) if db_path is not None else database_path()
    try:
        receipt, candidates = await asyncio.to_thread(_read_state, path, operation_id, current)
    except (sqlite3.Error, OSError):
        return Lifetime(None, "Sage's database could not be read")
    if receipt is not None:
        if receipt[0] != operation_id:
            return Lifetime(None, "this operation UUID is recorded for another Mythic operation")
        return Lifetime(current, legacy_unavailable=receipt[1] == MARKER_WAS_ABSENT)
    marker = None
    if candidates:
        evidence_uuid, state, value = await lifetime_evidence(client, operation_id)
        if evidence_uuid != current:
            return Lifetime(None, "Mythic did not return this operation's identity")
        if state not in (MARKER_PRESENT, MARKER_ABSENT):
            return Lifetime(None, "its engagement marker could not be read, so its saved data was not upgraded")
        marker = value if state == MARKER_PRESENT else None
    try:
        state = await run_write_transaction(
            path, lambda db: _convert(db, operation_id, current, marker, candidates), row_factory=sqlite3.Row)
    except _Changed as exc:
        return Lifetime(None, str(exc))
    except (ValueError, engagement_store.LedgerUnavailable) as exc:
        return Lifetime(None, f"its saved data could not be upgraded: {exc}")
    except (sqlite3.Error, OSError):
        return Lifetime(None, "Sage's database could not be written")
    return Lifetime(current, legacy_unavailable=state == MARKER_WAS_ABSENT)


def recorded_lifetime(db_path: str | Path, operation_id: int, current: str) -> str | None:
    """Read-only, for evaluators: this lifetime's recorded conversion state, or None when none is recorded."""
    receipt, _ = _read_state(Path(db_path), int(operation_id), current)
    return receipt[1] if receipt is not None and receipt[0] == int(operation_id) else None
