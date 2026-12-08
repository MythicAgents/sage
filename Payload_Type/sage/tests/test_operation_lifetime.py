"""One operation lifetime: Mythic's ``operation.uuid`` selects the ledger, retained reports and saved chats.

Real stores in one sage.db and the real entry points (the ledger bind, `/report identity`, the report collection at
checkpoint completion, a chat request's lifetime decision and the on-start reconciler); only Mythic's GraphQL transport
is a stand-in. Its identity rows are synthetic and shaped like Mythic 4.0.15's columns. The stored data is the shape
dev (`dc3ca48`) saved: `esl_operations` in dev's exact layout, a report table without scope kinds, chat records with
only an engagement marker. Recorded inputs: the October native report witness
(`fixtures/model_input_boundaries/report_witness_native.json`, under the chat record's marker: a labelled
substitution) and a recorded pre-owner channel record from `approval_reask_cards.json`. The ledger rows are the
secret-free channel 3/4 shapes from `esl_fixtures`, imported through the real legacy importer.
"""

from __future__ import annotations

import asyncio
import copy
import contextlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mythic import mythic as MYTHIC

import sage_chat.service as service
from ai.langgraph import engagement_store
from ai.langgraph import mythic_tools as mythic_tools_module
from ai.langgraph.mythic_tools import MythicTools
from sage_chat import session as chat_session
from sage_chat.headless import HeadlessSageChat, build_chat_request
from sage_chat.operation_memory import OperationMemoryStore
from sage_chat.operation_memory_runtime import OperationMemoryRuntime
from tests import esl_fixtures

FIXTURES = Path(__file__).parent / "fixtures/model_input_boundaries"
WITNESS = json.loads((FIXTURES / "report_witness_native.json").read_text())["row"]
RECORD = next(row["channel_record"] for row in json.loads((FIXTURES / "approval_reask_cards.json").read_text())["rows"]
              if row["kind"] == "legacy")
OPERATION = RECORD["operation_id"]
MARKER = RECORD["engagement_uuid"]                      # recorded legacy engagement marker
CURRENT = "8a4d2f61-7c3b-4e95-b0a8-1f6e2d9c4b37"        # synthetic Mythic operation UUID
EARLIER = "2c9b7e14-5a3f-4d68-9e01-7b4c3a2f1e90"        # synthetic: an earlier lifetime of the same numbers
OLD_MARKER = "5e0b7d2a-9c1f-4a3e-8b6d-2f4c1a9e7d30"     # synthetic: an earlier lifetime's marker
KEY = f"Operation_Chimera_{OPERATION}_{MARKER}"
PREFIX = "Sage durable engagement ledger id: "

# Verbatim from dev dc3ca48 engagement_store._SCHEMA and report_observations._SCHEMA: the layouts a database saved
# before this change holds.
DEV_ESL_OPERATIONS = """CREATE TABLE esl_operations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        mythic_operation_id INTEGER,
        marker_uuid TEXT,
        namespace TEXT UNIQUE,
        engagement_key TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL DEFAULT '',
        next_hop_number INTEGER NOT NULL DEFAULT 1 CHECK (next_hop_number >= 1),
        revision INTEGER NOT NULL DEFAULT 0,
        graph_generation_revision INTEGER NOT NULL DEFAULT 0,
        graph_cut_revision INTEGER NOT NULL DEFAULT 0,
        graph_facts_updated TEXT,
        schema_version INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (mythic_operation_id, marker_uuid),
        CHECK ((namespace IS NULL) <> (marker_uuid IS NULL))
    )"""
DEV_REPORT_OBSERVATIONS = """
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
 PRIMARY KEY(operation_id, engagement_uuid, witness_sha256),
 FOREIGN KEY(operation_id) REFERENCES operations(operation_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS report_observations_scope ON report_observations
 (operation_id, engagement_uuid, task_id, withdrawn);
"""
_WITNESS_COLUMNS = ("operation_id", "engagement_uuid", "task_id", "source_sha256", "witness_sha256", "channel_id",
                    "request_id", "checkpoint_thread", "collected_at", "record_json", "withdrawn")


class _Mythic:
    """Mythic's GraphQL answers for one operation, including the queries dev sent (so dev's behaviour is observable).

    ``uuid`` None: the column cannot be read. ``markers``: legacy engagement-marker rows, earliest first. Any query
    that touches the event log while ``eventlog_denied`` fails the test; every event-log write fails it too."""

    def __init__(self, *, uuid=CURRENT, markers=(MARKER,), bound=OPERATION, rows=None):
        self.uuid, self.markers, self.bound, self.rows = uuid, list(markers), bound, rows
        self.queries: list[str] = []
        self.writes: list[str] = []
        self.eventlog_denied = False

    async def execute(self, client, query, variables=None):
        name = query.split("(", 1)[0].replace("query", "").strip()
        self.queries.append(name)
        op = int((variables or {}).get("op") or 0)
        if "operationeventlog" in query:
            assert not self.eventlog_denied, f"event log read after conversion: {name}"
        whoami = {"status": "success", "current_operation_id": self.bound, "active": True, "deleted": False}
        events = [{"message": f"{PREFIX}{marker}"} for marker in self.markers[:1]]
        if "SageOperationById" in query:
            return {"operation_by_pk": {"id": op, "name": "Operation Chimera"} if op == OPERATION else None}
        if "SageEngagementMarker" in query:  # dev's ledger marker read
            return {"operationeventlog": events}
        if "SageReportIdentity" in query:  # dev's report and chat marker read
            return {"whoami": whoami, "operationeventlog": events}
        if "SageOperationIdentity" in query or "SageOperationLifetime" in query:
            if self.uuid is None:
                raise RuntimeError("field 'uuid' not found in type: 'operation'")
            result = {"whoami": whoami, "operation": self.rows if self.rows is not None else
                      [{"id": op, "uuid": self.uuid}]}
            if "SageOperationLifetime" in query:
                result["operationeventlog"] = events
            return result
        raise AssertionError(f"unexpected Mythic query {name}")

    async def send_event_log_message(self, client, message, level="info", source=""):
        self.writes.append(source)
        self.markers.append(message[len(PREFIX):])
        return {"status": "success"}

    def eventlog_reads(self) -> int:
        return sum(1 for name in self.queries if name in {"SageOperationLifetime", "SageEngagementMarker",
                                                          "SageReportIdentity"})


@pytest.fixture
def mythic(monkeypatch):
    fake = _Mythic()

    async def execute_custom_query(client, query, variables=None):
        return await fake.execute(client, query, variables)

    async def send_event_log_message(client, message, level="info", source=""):
        return await fake.send_event_log_message(client, message, level=level, source=source)

    async def login(self):
        self.client = object()

    monkeypatch.setattr(MYTHIC, "execute_custom_query", execute_custom_query)
    monkeypatch.setattr(MYTHIC, "send_event_log_message", send_event_log_message)
    monkeypatch.setattr(MythicTools, "login", login)
    monkeypatch.setattr(mythic_tools_module, "SAGE_ENGAGEMENT_ID", "default")
    return fake


# ── the database dev saved ────────────────────────────────────────────────────────────────────────────────────────

def _db(tmp_path) -> Path:
    return tmp_path / "sage.db"


def _legacy_ledger(path: Path, marker: str = MARKER, *, operation_id: int = OPERATION) -> None:
    """Import the channel 3/4 ledger under a marker key through the real legacy importer, then put `esl_operations`
    back into dev's exact layout (synthetic, labelled: the importer of this branch writes the new layout)."""
    key = f"Operation_Chimera_{operation_id}_{marker}"
    source = esl_fixtures.write_legacy_ledger(path.parent / f"legacy-{marker[:8]}", esl_fixtures.channel34_ledger(key))
    assert engagement_store.import_legacy_file(source, database=path) == "imported"
    store = engagement_store.EngagementStore(path, legacy_dir="/dev/null")
    binding = store.find_binding(key)
    store.apply(binding, engagement_store.hop_mutations([], [{
        "technique": "kerberoast", "target": "svc-sql", "effect": "hash:svc-sql", "status": "pending",
        "source": "issue_task", "evidence": {}}]))
    _as_dev_layout(path)


def _as_dev_layout(path: Path) -> None:
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(esl_operations)")
                   if row[1] != "operation_uuid"]
        if len(columns) == len(list(connection.execute("PRAGMA table_info(esl_operations)"))):
            return
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("BEGIN")
        connection.execute(DEV_ESL_OPERATIONS.replace("esl_operations", "esl_operations_dev", 1))
        connection.execute(f"INSERT INTO esl_operations_dev ({','.join(columns)}) "
                           f"SELECT {','.join(columns)} FROM esl_operations")
        connection.execute("DROP TABLE esl_operations")
        connection.execute("ALTER TABLE esl_operations_dev RENAME TO esl_operations")
        connection.execute("COMMIT")
    finally:
        connection.close()


def _legacy_report(path: Path, marker: str = MARKER, *, withdrawn: int = 0) -> None:
    async def schema():
        store = OperationMemoryStore(path)
        await store.initialize()
        await store.close()
    asyncio.run(schema())
    connection = sqlite3.connect(path)
    try:
        connection.executescript(DEV_REPORT_OBSERVATIONS)
        connection.execute("INSERT OR IGNORE INTO operations(operation_id, created_at, updated_at) VALUES (?, 'x', 'x')",
                           (str(OPERATION),))
        row = {**WITNESS, "operation_id": str(OPERATION), "engagement_uuid": marker, "withdrawn": withdrawn}
        connection.execute(f"INSERT INTO report_observations ({','.join(_WITNESS_COLUMNS)}) VALUES "
                           f"({','.join('?' * len(_WITNESS_COLUMNS))})", [row[c] for c in _WITNESS_COLUMNS])
        connection.commit()
    finally:
        connection.close()


def _report_row_under(path: Path, operation_uuid: str, *, withdrawn: int) -> None:
    """Synthetic, labelled: the witness already retained under the operation UUID (a table in the new layout)."""
    from sage_chat import report_observations

    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        report_observations.upgrade_layout(connection)
        row = {**WITNESS, "operation_id": str(OPERATION), "engagement_uuid": operation_uuid, "withdrawn": withdrawn}
        connection.execute(f"INSERT INTO report_observations ({','.join(_WITNESS_COLUMNS)}, scope_kind) VALUES "
                           f"({','.join('?' * len(_WITNESS_COLUMNS))}, 'operation')",
                           [row[c] for c in _WITNESS_COLUMNS])
        connection.execute("COMMIT")
    finally:
        connection.close()


def _legacy_chat(marker: str = MARKER, *, channel: int | None = None) -> dict:
    record = copy.deepcopy(RECORD)
    record["engagement_uuid"] = marker
    if channel is not None:
        record["channel_id"] = channel
    record.pop("operation_uuid", None)
    asyncio.run(chat_session.save_channel_session_record(record))
    return record


_DATA_TABLES = ("esl_operations", "esl_rows", "esl_events", "esl_legacy_settings", "report_observations",
                "sage_chat_channel_sessions", "sage_chat_channel_owners", "sage_operation_lifetimes")


def _dump(path: Path) -> dict:
    """Every stored row of the three stores and the lifetime receipts, with each table's columns, for an exact
    before/after comparison. A missing table reads as None."""
    connection = sqlite3.connect(path)
    try:
        present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {table: ([row[1] for row in connection.execute(f"PRAGMA table_info({table})")],
                        connection.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid").fetchall())
                if table in present else None for table in _DATA_TABLES}
    finally:
        connection.close()


def _statuses(path: Path, key: str = KEY) -> list[tuple[int, str, str]]:
    """Each hop as runtime proof admission reads it in its own ledger: number, status, pending reason."""
    store = engagement_store.EngagementStore(path, legacy_dir="/dev/null")
    eligible, ineligible = store.snapshot(store.find_binding(key)).runtime_hop_dicts()
    return sorted((hop["number"], hop["status"], hop.get("pending_reason") or "") for hop in eligible + ineligible)


def _ledger_history(path: Path) -> dict:
    """Ledger content that must survive conversion: ids, numbers, identities, payloads, mutation ids, revisions."""
    connection = sqlite3.connect(path)
    try:
        return {
            "operations": connection.execute(
                "SELECT id, mythic_operation_id, marker_uuid, engagement_key, next_hop_number, revision "
                "FROM esl_operations ORDER BY id").fetchall(),
            "rows": connection.execute("SELECT * FROM esl_rows ORDER BY id").fetchall(),
            "events": connection.execute("SELECT * FROM esl_events ORDER BY id").fetchall(),
        }
    finally:
        connection.close()


# ── the real entry points ─────────────────────────────────────────────────────────────────────────────────────────

class _Chat(HeadlessSageChat):
    """A SageChat with its real identity reads; Mythic is the stand-in above."""

    async def _mythic_read_client(self, request, model=None):
        return object()


# The headless driver stubs the identity reads; put SageChat's own back, whatever this version names them.
for _name in ("_read_operation_lifetime", "_read_operation_uuid", "_onstart_operation_uuid"):
    if _name in vars(service.SageChat):
        setattr(_Chat, _name, vars(service.SageChat)[_name])


def _ledger(**kwargs):
    tools = MythicTools(operation_id=OPERATION, channel_id=3)
    tools.client = object()
    asyncio.run(tools._ensure_engagement_key())
    return tools


def _report(path: Path, model=None) -> str:
    async def run():
        chat = _Chat()
        chat._operation_memory_runtime = OperationMemoryRuntime(path)
        try:
            return await chat.handle_identity_report(build_chat_request("", operation_id=OPERATION, channel_id=12,
                                                                        request_id=22), model)
        finally:
            await chat._operation_memory_runtime.store.close()
    return asyncio.run(run())


def _chat_lifetime(channel: int = RECORD["channel_id"], request_id: int = 30) -> str:
    async def run():
        return await _Chat()._resolve_channel_lifetime(
            build_chat_request("hello", operation_id=OPERATION, channel_id=channel, request_id=request_id))
    return asyncio.run(run())


def _witness_shown(report: str) -> bool:
    return ("Primary identity string" in report and "Impersonation identity string" in report
            and "chat:11:request:21" in report)


STORES = ["all", "ledger", "reports", "chats", "reports_and_chats_without_a_ledger"]


@pytest.mark.parametrize("stores", STORES)
def test_upgrade_keeps_the_operations_ledger_reports_and_chats_and_never_needs_the_marker_again(
        tmp_path, mythic, stores):
    """The first access converts what the current marker proves; after that, the marker can disappear and the event
    log cannot be read, and every store still selects the same history through the operation UUID alone.

    dev reads the marker on every access and mints a new one when it is gone: its ledger and reports go empty."""
    path = _db(tmp_path)
    with_ledger = stores in {"all", "ledger"}
    with_reports = stores in {"all", "reports", "reports_and_chats_without_a_ledger"}
    with_chats = stores in {"all", "chats", "reports_and_chats_without_a_ledger"}
    if with_ledger:
        _legacy_ledger(path)
    if with_reports:
        _legacy_report(path)
    if with_chats:
        _legacy_chat()
    before = _ledger_history(path) if with_ledger else None
    statuses = _statuses(path) if with_ledger else None

    def everything():
        ledger = _ledger()
        report = _report(path)
        chat = _chat_lifetime()
        return ledger, report, chat

    ledger, report, chat = everything()
    assert mythic.writes == []
    if with_ledger:
        binding = ledger._require_ledger_binding()
        assert (binding.engagement_key, binding.operation_uuid, binding.marker_uuid) == (KEY, CURRENT, MARKER)
        assert _ledger_history(path) == before  # same parent id, key, rows, numbers, events and mutation ids
        assert _statuses(path) == statuses  # proofs keep their validity in their own ledger
        assert [number for number, *_rest in statuses] == list(range(23, 31))
        assert [status for _number, status, _reason in statuses].count("achieved") == 5
    else:
        assert ledger._require_ledger_binding().engagement_key == f"Operation_Chimera_{OPERATION}_{CURRENT}"
    assert _witness_shown(report) is with_reports
    assert f"Mythic operation UUID {CURRENT}" in report
    assert chat == ""
    if with_chats:
        saved = asyncio.run(chat_session.load_channel_session_record(OPERATION, RECORD["channel_id"]))
        assert saved["operation_uuid"] == CURRENT and "engagement_uuid" not in saved
        assert saved["thread_id"] == RECORD["thread_id"] and saved["pending"] == RECORD["pending"]
        assert asyncio.run(chat_session.load_channel_owner(OPERATION, RECORD["channel_id"])) == CURRENT
    assert mythic.eventlog_reads() == 1  # one combined read, on the first access only

    # The marker is deleted and the event log cannot be read; a restart builds every object again.
    mythic.markers.clear()
    mythic.eventlog_denied = True
    again_ledger, again_report, again_chat = everything()
    assert mythic.writes == [] and again_chat == ""
    assert again_report == report
    if with_ledger:
        assert again_ledger._require_ledger_binding() == ledger._require_ledger_binding()
        assert _ledger_history(path) == before


def test_a_new_lifetime_under_the_same_numbers_starts_fresh_in_every_store(tmp_path, mythic):
    """A database reset gives the operation a new UUID while its numbers repeat: nothing earlier is selectable, a
    fresh ledger and report scope start, the chat starts a new lifetime, and a later reset back cannot reach them."""
    path = _db(tmp_path)
    _legacy_ledger(path, OLD_MARKER)
    _legacy_report(path, OLD_MARKER)
    _legacy_chat(OLD_MARKER)
    mythic.markers = []  # the reset deleted the earlier lifetime's marker
    ledger = _ledger()
    binding = ledger._require_ledger_binding()
    assert binding.operation_uuid == CURRENT and binding.marker_uuid == ""
    assert ledger._ledger_snapshot().display_hops() == []
    assert ledger._ledger_legacy_unavailable is True
    report = _report(path)
    assert not _witness_shown(report) and f"Mythic operation UUID {CURRENT}" in report
    assert "could not be matched to this operation" in report
    assert _chat_lifetime() == ""
    assert asyncio.run(chat_session.load_channel_session_record(OPERATION, RECORD["channel_id"])) is None
    assert asyncio.run(chat_session.load_channel_owner(OPERATION, RECORD["channel_id"])) == CURRENT
    assert mythic.writes == []

    # The earlier lifetime's admitted proof does not count in this lifetime's ledger.
    store = engagement_store.EngagementStore(path, legacy_dir="/dev/null")
    old_key = f"Operation_Chimera_{OPERATION}_{OLD_MARKER}"
    proven = esl_fixtures.channel34_ledger(old_key)["hops"][1]
    assert (24, "achieved", "") in _statuses(path, old_key)
    store.apply(binding, engagement_store.hop_mutations([], [proven]))
    assert _statuses(path, binding.engagement_key) == [(1, "pending", "proof_missing")]

    # Another reset: the lifetime that just started is as unreachable as the first one.
    store.apply(binding, engagement_store.hop_mutations([], [{
        "technique": "dcsync", "target": "lab.local", "effect": "krbtgt", "status": "pending",
        "source": "issue_task", "evidence": {}}]))
    mythic.uuid = EARLIER
    later = _ledger()
    assert later._require_ledger_binding().store_operation_id != binding.store_operation_id
    assert later._ledger_snapshot().display_hops() == []


@pytest.mark.parametrize("failure", ["uuid_column_unreadable", "wrong_operation", "two_rows", "malformed_uuid",
                                     "marker_unreadable"])
def test_an_unverifiable_lifetime_refuses_every_store_and_changes_nothing(tmp_path, mythic, failure):
    path = _db(tmp_path)
    _legacy_ledger(path)
    _legacy_report(path)
    _legacy_chat()
    before = _dump(path)
    if failure == "uuid_column_unreadable":
        mythic.uuid = None
    elif failure == "wrong_operation":
        mythic.bound = OPERATION + 1
    elif failure == "two_rows":
        mythic.rows = [{"id": OPERATION, "uuid": CURRENT}, {"id": OPERATION, "uuid": EARLIER}]
    elif failure == "malformed_uuid":
        mythic.rows = [{"id": OPERATION, "uuid": "not-a-uuid"}]
    else:
        mythic.markers = ["NOT-A-UUID"]
    ledger = _ledger()
    with pytest.raises(engagement_store.LedgerUnavailable, match="operation UUID could not be verified"):
        ledger._require_ledger_binding()
    assert "unavailable" in _report(path)
    notice = _chat_lifetime()
    assert notice and "could not" in notice
    assert asyncio.run(chat_session.load_channel_owner(OPERATION, RECORD["channel_id"])) is None
    assert mythic.writes == []
    after = _dump(path)
    if after["sage_chat_channel_owners"] is not None and before["sage_chat_channel_owners"] is None:
        assert after["sage_chat_channel_owners"][1] == []  # the owner table may be created, empty
        after["sage_chat_channel_owners"] = None
    assert after == before

    if failure == "marker_unreadable":  # a transient fault: the next request converts
        mythic.markers = [MARKER]
        assert _witness_shown(_report(path))


@pytest.mark.parametrize("conflict", ["chat_owned_by_another_lifetime", "chat_stamped_with_another_lifetime",
                                      "report_collision", "ledger_claimed_by_another_lifetime",
                                      "marker_claimed_by_another_lifetime"])
def test_conflicting_evidence_converts_nothing_and_keeps_every_original_readable(tmp_path, mythic, conflict):
    """Synthetic mutations, labelled per case: saved data that the current marker proves but that something else
    already ties to another lifetime. Nothing is converted, nothing is selected, and every store refuses."""
    path = _db(tmp_path)
    _legacy_ledger(path)
    _legacy_report(path)
    record = _legacy_chat()
    if conflict == "marker_claimed_by_another_lifetime":
        mythic.uuid = EARLIER
        assert _witness_shown(_report(path))  # EARLIER converted MARKER's data first
        mythic.uuid = CURRENT
        _legacy_chat(channel=record["channel_id"] + 1)  # a record under MARKER that conversion never saw
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        if conflict == "chat_owned_by_another_lifetime":
            connection.execute("INSERT INTO sage_chat_channel_owners (operation_id, channel_id, operation_uuid) "
                               "VALUES (?, ?, ?)", (OPERATION, record["channel_id"], EARLIER))
        elif conflict == "chat_stamped_with_another_lifetime":
            stamped = {**record, "operation_uuid": EARLIER, "schema_version": 1}
            connection.execute("UPDATE sage_chat_channel_sessions SET payload=? WHERE operation_id=? AND channel_id=?",
                               (json.dumps(stamped, sort_keys=True, separators=(",", ":")), OPERATION,
                                record["channel_id"]))
        elif conflict == "ledger_claimed_by_another_lifetime":
            connection.execute("BEGIN IMMEDIATE")
            engagement_store.upgrade_identity_layout(connection)
            connection.execute("UPDATE esl_operations SET operation_uuid=? WHERE marker_uuid=?", (EARLIER, MARKER))
            connection.execute("COMMIT")
    finally:
        connection.close()
    if conflict == "report_collision":
        _report_row_under(path, CURRENT, withdrawn=1)
    before = _dump(path)
    ledger = _ledger()
    with pytest.raises(engagement_store.LedgerUnavailable, match="could not be upgraded"):
        ledger._require_ledger_binding()
    assert "unavailable" in _report(path)
    assert "could not be upgraded" in _chat_lifetime()
    assert _dump(path) == before
    assert mythic.writes == []


def test_an_identical_replay_under_the_operation_uuid_is_not_a_collision(tmp_path, mythic):
    path = _db(tmp_path)
    _legacy_report(path)
    _report_row_under(path, CURRENT, withdrawn=0)
    assert _witness_shown(_report(path))
    connection = sqlite3.connect(path)
    rows = connection.execute("SELECT engagement_uuid, scope_kind FROM report_observations").fetchall()
    connection.close()
    assert rows == [(CURRENT, "operation")]


def test_an_interrupted_conversion_leaves_the_saved_data_as_it_was(tmp_path, mythic):
    path = _db(tmp_path)
    _legacy_ledger(path)
    _legacy_report(path)
    _legacy_chat()
    before = _dump(path)

    def crash(*args, **kwargs):  # the ledger and report rows were already converted in this transaction
        raise sqlite3.OperationalError("disk I/O error")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(chat_session, "convert_legacy_records", crash)
        with pytest.raises(engagement_store.LedgerUnavailable, match="could not be written"):
            _ledger()._require_ledger_binding()
    assert _dump(path) == before
    assert _ledger()._require_ledger_binding().engagement_key == KEY
    assert _witness_shown(_report(path))


def test_concurrent_first_accesses_convert_once(tmp_path, mythic):
    path = _db(tmp_path)
    _legacy_ledger(path)
    _legacy_report(path)
    _legacy_chat()

    async def bind():
        tools = MythicTools(operation_id=OPERATION, channel_id=3)
        tools.client = object()
        await tools._ensure_engagement_key()
        return tools._require_ledger_binding()

    async def report():
        chat = _Chat()
        chat._operation_memory_runtime = OperationMemoryRuntime(path)
        try:
            return await chat.handle_identity_report(build_chat_request("", operation_id=OPERATION, channel_id=12,
                                                                        request_id=22), None)
        finally:
            await chat._operation_memory_runtime.store.close()

    async def run():
        return await asyncio.gather(bind(), bind(), report(), _Chat()._resolve_channel_lifetime(
            build_chat_request("hi", operation_id=OPERATION, channel_id=RECORD["channel_id"], request_id=31)))

    first, second, shown, chat = asyncio.run(run())
    assert first == second and first.engagement_key == KEY
    assert _witness_shown(shown) and chat == ""
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("SELECT legacy_state, ledger_operation_id, report_rows, chat_records "
                                  "FROM sage_operation_lifetimes").fetchall() == [
            ("converted", first.store_operation_id, 1, 1)]
        assert connection.execute("SELECT COUNT(*) FROM esl_operations").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM report_observations").fetchone()[0] == 1
    finally:
        connection.close()


def test_retained_reports_continue_after_conversion_and_restart(tmp_path, mythic):
    """A new collection admits under the operation UUID beside the converted witness; a repeated admission adds
    nothing; order, hashes and withdrawal survive a restart; identity loss mid-turn leaves the collection out."""
    from sage_chat.report_observations import retained_observations, withdraw_source

    path = _db(tmp_path)
    _legacy_report(path)
    assert _witness_shown(_report(path))
    record = {**json.loads(WITNESS["record_json"]), "request_id": "chat:12:request:40", "task_id": 27,
              "task_internal_id": 27}

    def collect(*, at_turn=CURRENT):
        model = SimpleNamespace(
            mode="conversation", _thread_id_override="12:generation:check", _report_operation_uuid_at_turn=at_turn,
            _operation_uuid=CURRENT, mythic_client=SimpleNamespace(client=object()),
            graph=SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(values={"x": 1}))),
            native_report_collection=lambda values, identity: [dict(record)],
            _graph_run_config=lambda thread: {"configurable": {"thread_id": thread}},
            _session_thread_id=lambda: "12:generation:check")

        async def run():
            chat = _Chat()
            chat._operation_memory_runtime = OperationMemoryRuntime(path)
            try:
                await chat._retain_report_collection(
                    build_chat_request("", operation_id=OPERATION, channel_id=12, request_id=40), model)
            finally:
                await chat._operation_memory_runtime.store.close()
        asyncio.run(run())

    collect()
    collect()  # the same witness again
    mythic.uuid = EARLIER  # Mythic was reset before the checkpoint completed
    collect()
    mythic.uuid = CURRENT
    collect(at_turn=None)  # the turn could not verify its lifetime

    async def read():
        store = OperationMemoryStore(path)
        try:
            return await retained_observations(store, OPERATION, CURRENT)
        finally:
            await store.close()

    rows, omitted, capacity = asyncio.run(read())
    assert [row["task_id"] for row in rows] == [27, 26] and omitted == 0 and not capacity
    assert rows[1]["source_revision_sha256"] == WITNESS["source_sha256"]

    async def withdraw():
        store = OperationMemoryStore(path)
        try:
            return await withdraw_source(store, OPERATION, CURRENT, 26, WITNESS["source_sha256"])
        finally:
            await store.close()

    assert asyncio.run(withdraw()) == 1
    mythic.eventlog_denied = True
    rows, _omitted, _capacity = asyncio.run(read())  # a restart: a new store over the same file
    assert [row["task_id"] for row in rows] == [27]


def test_a_warm_ledger_from_an_earlier_lifetime_is_not_reused_by_state(tmp_path, mythic):
    from sage_chat import slash

    path = _db(tmp_path)
    warm = _ledger()
    assert warm._require_ledger_binding().operation_uuid == CURRENT
    mythic.uuid = EARLIER
    model = SimpleNamespace(mythic_client=warm, mode="supervised", provider="t", model="t", state={})
    resolved = asyncio.run(slash._resolve_chat_ledger(model, build_chat_request("x", operation_id=OPERATION,
                                                                                 channel_id=3)))
    assert resolved is not warm
    assert resolved is not None and resolved._require_ledger_binding().operation_uuid == EARLIER
    assert path.exists()


def test_archived_databases_from_before_the_change_stay_readable_without_being_changed(tmp_path, mythic):
    path = _db(tmp_path)
    _legacy_ledger(path)
    before = _dump(path)
    exports = engagement_store.export_database(path, tmp_path / "exports")
    assert list(exports) == [KEY]
    exported = json.loads(Path(exports[KEY]).read_text())
    assert exported["operation"]["marker_uuid"] == MARKER and exported["operation"]["operation_uuid"] == ""
    assert len(exported["hops"]) == 8
    store = engagement_store.EngagementStore(path, legacy_dir="/dev/null")
    assert store.find_binding(KEY).operation_uuid == ""
    assert store.legacy_hop_count(OPERATION, MARKER) == 8
    assert store.operation_hop_count(OPERATION, CURRENT) is None
    assert _dump(path) == before


def test_the_layout_upgrade_keeps_ids_sequences_and_references(tmp_path, mythic):
    path = _db(tmp_path)
    _legacy_ledger(path)
    _legacy_ledger(path, OLD_MARKER)
    connection = sqlite3.connect(path)
    before = (connection.execute("SELECT * FROM esl_operations ORDER BY id").fetchall(),
              connection.execute("SELECT seq FROM sqlite_sequence WHERE name='esl_operations'").fetchone())
    connection.close()
    _ledger()
    connection = sqlite3.connect(path)
    try:
        assert "operation_uuid" in [row[1] for row in connection.execute("PRAGMA table_info(esl_operations)")]
        after = connection.execute("SELECT * FROM esl_operations ORDER BY id").fetchall()
        assert [row[:-1] for row in after] == before[0]
        assert [row[-1] for row in after] == [CURRENT, None]
        assert connection.execute("SELECT seq FROM sqlite_sequence WHERE name='esl_operations'").fetchone() == before[1]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()


def test_a_fresh_database_never_reads_the_event_log_and_writes_no_marker(tmp_path, mythic):
    """Nothing was saved before the operation UUID: every store binds by the UUID alone, before and after restart."""
    path = _db(tmp_path)
    mythic.eventlog_denied = True
    for _restart in range(2):
        ledger = _ledger()
        assert ledger._require_ledger_binding().operation_uuid == CURRENT
        assert ledger._ledger_legacy_unavailable is False
        report = _report(path)
        assert f"Mythic operation UUID {CURRENT}" in report and "could not be matched" not in report
        assert _chat_lifetime() == ""
    assert mythic.eventlog_reads() == 0 and mythic.writes == []
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("SELECT legacy_state, legacy_marker FROM sage_operation_lifetimes").fetchall() == [
            ("no_legacy", None)]
    finally:
        connection.close()


# ── the line's live check: its in-container fixture, rehearsed through the real stores ───────────────────────────────

def _lifetime_check():
    """The line's live check module (skills/), for its fixture program, reply readers and rules."""
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[3] / "skills" / "sage-focused-capability-tests" / "scripts" / \
        "check_operation_lifetime.py"
    spec = importlib.util.spec_from_file_location("check_operation_lifetime_rehearsal", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _program(check, setup: dict) -> dict:
    """The check's in-container program, run as the container runs it (Sage's directory, its own interpreter)."""
    import os
    import subprocess
    import sys

    done = subprocess.run([sys.executable, "-c", check.PROGRAM], input=json.dumps(setup) + "\n",
                          capture_output=True, text=True, timeout=120, env=dict(os.environ),
                          cwd=str(Path(__file__).resolve().parents[1]))
    lines = [line for line in done.stdout.splitlines() if line.startswith(check.MARK)]
    assert lines, done.stderr[-2000:]
    return json.loads(lines[-1][len(check.MARK):])


def _select(monkeypatch, path) -> None:
    """Sage reads this database, as SAGE_DATABASE_PATH selects it in the deployed process."""
    monkeypatch.setenv("SAGE_DATABASE_PATH", str(path))
    monkeypatch.setattr(chat_session, "_CHANNEL_MARKER_DB_PATH", str(path))


def _checkpoint(path, thread: str) -> None:
    """Synthetic, labelled: one LangGraph checkpoint for the thread, as the deployed saver writes it."""
    import aiosqlite
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    async def write():
        async with aiosqlite.connect(path) as connection:
            saver = AsyncSqliteSaver(connection)
            await saver.setup()
            await saver.aput({"configurable": {"thread_id": thread, "checkpoint_ns": ""}}, empty_checkpoint(), {}, {})
    asyncio.run(write())


def _state_text(path) -> str:
    from sage_chat import slash

    tools = _ledger()
    return slash._render_ledger_markdown(tools, build_chat_request("/state", operation_id=OPERATION, channel_id=40), None)


def _dev_stamped_chat(path, channel: int) -> None:
    """The shape dev saves since it stamps Mythic's UUID beside the marker (4 of the 17 marker chats in the deployed
    database at planning): the record carries both, its channel has an owner row naming the current UUID, and its
    request receipt names it too. Values are this module's synthetic ones."""
    record = _legacy_chat(channel=channel)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        row = db.execute("SELECT payload FROM sage_chat_channel_sessions WHERE operation_id=? AND channel_id=?",
                         (OPERATION, channel)).fetchone()
        saved = json.loads(row[0])
        saved["operation_uuid"] = CURRENT
        db.execute("UPDATE sage_chat_channel_sessions SET payload=? WHERE operation_id=? AND channel_id=?",
                   (json.dumps(saved, sort_keys=True, separators=(",", ":")), OPERATION, channel))
        db.execute("CREATE TABLE IF NOT EXISTS sage_chat_channel_owners (operation_id INTEGER NOT NULL, channel_id "
                   "INTEGER NOT NULL, operation_uuid TEXT NOT NULL, goal_floor INTEGER NOT NULL DEFAULT 0, bound_at "
                   "TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (operation_id, channel_id))")
        db.execute("INSERT INTO sage_chat_channel_owners (operation_id, channel_id, operation_uuid) VALUES (?, ?, ?)",
                   (OPERATION, channel, CURRENT))
        db.execute("CREATE TABLE IF NOT EXISTS sage_chat_request_receipts (operation_id INTEGER NOT NULL, request_id "
                   "INTEGER NOT NULL, channel_id INTEGER NOT NULL, process_uuid TEXT NOT NULL, operation_uuid TEXT, "
                   "PRIMARY KEY (operation_id, request_id))")
        db.execute("INSERT INTO sage_chat_request_receipts VALUES (?, ?, ?, ?, ?)",
                   (OPERATION, 7001, channel, "p" * 32, CURRENT))
    assert record["channel_id"] == channel


def test_the_live_checks_copies_read_as_an_upgrade_and_an_earlier_lifetime_through_the_real_stores(
        tmp_path, mythic, monkeypatch):
    """Offline rehearsal of the line's live check: its own program copies a pre-change database twice, makes U an
    upgrade copy (the October witness under the marker) and R an earlier lifetime (the deployed code converts it to
    another UUID), then seeds C's chat into both. Sage's real stores then continue U and start R fresh, and the
    check's readers and rules read them as the plan says. Mythic is the stand-in above; C's saved chat and its
    checkpoint are synthetic (a recorded record's shape)."""
    check = _lifetime_check()
    original = _db(tmp_path)
    _legacy_ledger(original)
    _legacy_chat()
    _legacy_chat("7f3e9a21-4c8b-4d5e-a6f0-1b2c3d4e5f60", channel=RECORD["channel_id"] + 1)  # synthetic: another marker
    _dev_stamped_chat(original, RECORD["channel_id"] + 2)
    before = _dump(original)
    paths = {"upgrade": str(tmp_path / "check" / "upgrade.db"), "reused": str(tmp_path / "check" / "reused.db")}
    base = {"operation": OPERATION, "original": str(original), "paths": paths, "marker": MARKER,
            "earlier_uuid": EARLIER, "old_marker": OLD_MARKER, "witness_row": json.dumps(WITNESS)}
    copied = _program(check, {**base, "action": "copy"})
    assert copied["ok"] and copied["native"], copied
    assert check._parent(copied["upgrade"], marker=check.digest(MARKER), operation_uuid=None)["hops"] == 8

    # Phase R: C's first turn records the current lifetime (nothing unconverted is left, so no event-log read).
    channel_c, channel_b = 40, 41
    _select(monkeypatch, paths["reused"])
    mythic.eventlog_denied = True
    assert _chat_lifetime(channel=channel_c) == ""
    thread = f"{channel_c}:generation:{'a' * 32}"
    record = {**copy.deepcopy(RECORD), "channel_id": channel_c, "thread_id": thread, "operation_uuid": CURRENT,
              "pending": None, "status": "active"}
    record.pop("engagement_uuid")
    asyncio.run(chat_session.save_channel_session_record(record))
    _checkpoint(paths["reused"], thread)
    seeded = _program(check, {**base, "action": "seed", "c": channel_c, "b": channel_b})
    assert seeded["ok"], seeded
    run = {"identity_read": {"uuid": check.digest(CURRENT), "marker": check.digest(MARKER)}, "native_deployed": True,
           "fixture_identities": {"earlier_uuid": check.digest(EARLIER), "old_marker": check.digest(OLD_MARKER),
                                  "earlier_scope": check.digest(EARLIER)},
           "prepared": {"upgrade": seeded["upgrade"], "reused": seeded["reused"],
                        "upgrade_read_before_selected": True, "reused_read_before_selected": True}}
    assert check.g3_prepared(run)["holds"], check.g3_prepared(run)

    b_state = check.state_facts(_state_text(paths["reused"]), current=CURRENT, marker=MARKER)
    b_report = check.report_facts(_report(Path(paths["reused"])), current=CURRENT)
    assert _chat_lifetime(channel=channel_b) == ""
    reused_after = _program(check, {**base, "action": "read", "roles": ["reused"],
                                    "chats": {"c": channel_c, "b": channel_b}})["reused"]
    assert b_state["key_names_current_uuid"] and b_state["hops"] == 0 and not b_state["unavailable"]
    assert b_report["uuid_shown"] and not b_report["witness"] and not b_report["unavailable"]
    assert reused_after["chats"]["b"] is None and reused_after["owners"]["b"]["uuid"] == check.digest(CURRENT)

    # Phase U: the first access converts; the readers see the same ledger, the witness and the operation UUID.
    _select(monkeypatch, paths["upgrade"])
    mythic.eventlog_denied = False
    c_state = check.state_facts(_state_text(paths["upgrade"]), current=CURRENT, marker=MARKER)
    c_report = check.report_facts(_report(Path(paths["upgrade"])), current=CURRENT)
    assert _chat_lifetime(channel=channel_c) == ""
    upgrade_after = _program(check, {**base, "action": "read", "roles": ["upgrade"],
                                     "chats": {"c": channel_c, "b": channel_b}})["upgrade"]
    recall = {"status": "complete", "reply": True, "flags": {}, "stub": [{"label_a": True}]}  # synthetic: no model here
    run.update(upgrade_after=upgrade_after, turns={"c_state": {"state": c_state}, "c_report": {"report": c_report},
                                                   "c_recall": recall})
    assert check.p1_upgrade(run)["holds"], check.p1_upgrade(run)

    request = f"chat:{channel_c}:request:9000001"
    replayed = _program(check, {**base, "action": "replay", "c": channel_c, "request_id": request,
                                "thread": f"{channel_c}:generation:check", "scope": CURRENT})
    assert replayed["admitted"] == [1, 0]
    shown = check.report_facts(_report(Path(paths["upgrade"])), current=CURRENT, replay_request=request)
    assert shown["witness"] and shown["replay"] and shown["uuid_shown"]
    assert mythic.writes == [] and _dump(original) == before
