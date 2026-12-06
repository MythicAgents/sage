"""No sage.db write transaction may stay open across an event-loop await.

An async writer that holds SQLite's write lock while its coroutine is suspended deadlocks against a synchronous writer
on the event-loop thread: the synchronous writer blocks the loop waiting for the lock, and the suspended coroutine
cannot run to commit. Sage's engagement ledger is such a synchronous writer (``BEGIN IMMEDIATE`` with a 5 s busy
timeout), so the loop froze for 5 s and the ledger write failed with ``database is locked``.

The harness below runs a store's real writers as a task and, after every event-loop step, makes the real ledger write
(``EngagementStore.bind_namespace``) from the loop thread on the same file. Nothing stands in for either side.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest
from langgraph._internal._constants import NULL_TASK_ID
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from ai.langgraph.engagement_store import EngagementStore, LedgerWriteFailed
from ai.langgraph.sqlite_checkpointer import SageAsyncSqliteSaver
from ai.langgraph.tool_cache import ToolCache
from sage_chat import session as chat_session
from sage_chat.operation_findings import (
    FINDING_DELIVERY_SINKS,
    list_pending_finding_deliveries,
    reconcile_findings,
    record_finding_delivery_attempt,
)
from sage_chat.operation_memory import OperationMemoryStore, SourceRecord
from sage_chat.report_observations import admit_observations, withdraw_source
from tests.test_operation_findings import _candidate, _ingest_candidate_evidence
from tests.test_report_operation_limits import ENGAGEMENT, record as observation_record

STEP_SECONDS = 0.003  # long enough for a worker thread to finish one queued statement


class LoopWriterStarved(AssertionError):
    pass


def _run_beside_ledger(db_path: Path, scenario):
    """Run ``scenario()`` while the real ledger writes from the loop thread after every loop step."""
    ledger = EngagementStore(db_path)
    ledger.bind_namespace("loop-writer")  # schema and WAL first, as Sage's file already has them

    async def main():
        task = asyncio.ensure_future(scenario())
        steps = 0
        while not task.done():
            await asyncio.sleep(0)
            time.sleep(STEP_SECONDS)
            started = time.monotonic()
            try:
                ledger.bind_namespace("loop-writer")
            except LedgerWriteFailed as exc:
                raise LoopWriterStarved(
                    f"a ledger write on the event-loop thread waited {time.monotonic() - started:.1f}s and failed "
                    f"at loop step {steps}: {exc}"
                ) from exc
            steps += 1
        return task.result()

    return asyncio.run(main())


# Did-it-run gate: the harness catches a writer that holds the lock across an await, and passes one that does not.

def test_gate_a_writer_holding_the_lock_across_an_await_starves_the_loop_writer(tmp_path):
    db = tmp_path / "sage.db"

    async def bad_writer():
        async with aiosqlite.connect(db, timeout=5) as conn:
            await conn.execute("CREATE TABLE IF NOT EXISTS t (v INTEGER)")
            await conn.execute("INSERT INTO t VALUES (1)")  # implicit BEGIN: the write lock is now held
            await asyncio.sleep(0)
            await conn.commit()

    with pytest.raises(LoopWriterStarved, match="database is locked"):
        _run_beside_ledger(db, bad_writer)


def test_gate_a_whole_transaction_in_a_worker_thread_does_not(tmp_path):
    db = tmp_path / "sage.db"

    def transaction():
        connection = sqlite3.connect(db, timeout=5, isolation_level=None)
        try:
            connection.execute("CREATE TABLE IF NOT EXISTS t (v INTEGER)")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO t VALUES (1)")
            connection.execute("INSERT INTO t VALUES (2)")
            connection.execute("COMMIT")
        finally:
            connection.close()

    async def good_writer():
        for _ in range(5):
            await asyncio.to_thread(transaction)

    _run_beside_ledger(db, good_writer)


# One scenario per store; each calls every writer the store has.

def test_channel_session_writers_never_hold_the_lock_across_an_await(tmp_path):
    db = tmp_path / "sage.db"  # the conftest points the channel-session file here
    request = SimpleNamespace(OperationID=1, ChannelID=47, RequestID=7)

    async def writers():
        assert await chat_session.claim_channel_marker(request) is True
        assert await chat_session.claim_channel_marker(request) is False
        await chat_session.mark_channel_without_session(request)
        assert await chat_session.channel_without_session(1, 47) is True
        await chat_session.clear_channel_without_session(request)
        await chat_session.record_request_receipt(request, "process-a")
        assert await chat_session.request_receipt_process(1, 7) == "process-a"
        record = {"operation_id": 1, "channel_id": 47, "status": chat_session.CHANNEL_SESSION_ACTIVE,
                  "thread_id": "47:generation:a"}
        await chat_session.save_channel_session_record(record)
        assert await chat_session.update_channel_session_record(1, 47, pending=None) is True
        await chat_session.save_acp_binding(1, 47, profile="codex", model="m")
        assert await chat_session.load_acp_binding(1, 47) == {"profile": "codex", "model": "m"}
        assert await chat_session.delete_acp_binding(1, 47) is True
        assert await chat_session.delete_acp_binding(1, 47) is False

    _run_beside_ledger(db, writers)


def test_tool_cache_writers_never_hold_the_lock_across_an_await(tmp_path):
    db = tmp_path / "sage.db"
    cache = ToolCache(str(db))

    async def writers():
        await cache.initialize()
        await cache.set("tool", {"a": 1}, {"r": 1})
        assert await cache.get("tool", {"a": 1}) == {"r": 1}
        await cache.set("tool", {"a": 2}, {"r": 2}, ttl_seconds=-1)  # synthetic: already expired
        assert await cache.get("tool", {"a": 2}) is None  # deletes the expired row
        await cache.set("tool", {"a": 3}, {"r": 3}, ttl_seconds=-1)
        await cache.cleanup_expired()
        await cache.invalidate("tool", {"a": 1})
        await cache.set("other", None, [1])
        await cache.invalidate("other")
        await cache.set("other", None, [1])
        await cache.clear_all()
        assert await cache.get("other") is None

    _run_beside_ledger(db, writers)


def _checkpoint_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}


async def _checkpoint_writes(saver: AsyncSqliteSaver, thread_id: str, *, delete: bool) -> None:
    await saver.setup()
    saved = await saver.aput(_checkpoint_config(thread_id), empty_checkpoint(), {"step": 1}, {})
    await saver.aput_writes(saved, [("messages", ["hello"]), ("route", "next")], "task-1")
    await saver.aput_writes(saved, [("__interrupt__", {"value": 1}), ("messages", ["resumed"])], NULL_TASK_ID)
    await saver.aput_writes(saved, [("__resume__", "ok")], NULL_TASK_ID)  # replaces the null-task snapshot
    if delete:
        await saver.adelete_thread(thread_id)


def test_checkpoint_writers_never_hold_the_lock_across_an_await(tmp_path):
    db = tmp_path / "sage.db"

    async def writers():
        conn = aiosqlite.connect(db, check_same_thread=False)  # as Model builds its checkpointer
        await conn
        try:
            saver = SageAsyncSqliteSaver(conn)
            await _checkpoint_writes(saver, "47:generation:a", delete=False)
            assert await saver.aget_tuple(_checkpoint_config("47:generation:a")) is not None
            await saver.adelete_thread("47:generation:a")
            assert await saver.aget_tuple(_checkpoint_config("47:generation:a")) is None
        finally:
            await conn.close()

    _run_beside_ledger(db, writers)


def _rows(db: Path) -> dict[str, list[tuple]]:
    with sqlite3.connect(db) as connection:
        return {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3, 4").fetchall()
            for table in ("checkpoints", "writes")
        }


@pytest.mark.parametrize("delete", [False, True], ids=["written", "deleted"])
def test_sage_checkpoint_rows_match_langgraph_for_the_same_writes(tmp_path, delete):
    """The rows Sage's saver writes equal LangGraph's own saver's, except the null-task snapshot Sage replaces."""
    async def write(path: Path, saver_class) -> None:
        async with aiosqlite.connect(path, check_same_thread=False) as conn:
            saver = saver_class(conn)
            saved = await saver.aput(_checkpoint_config("t"), empty_checkpoint(), {"step": 1}, {})
            await saver.aput_writes(saved, [("messages", ["hello"]), ("route", "next")], "task-1")
            await saver.aput_writes(saved, [("__interrupt__", {"value": 1})], "task-2")
            await saver.aput(saved, empty_checkpoint(), {"step": 2}, {})
            if delete:
                await saver.adelete_thread("t")

    asyncio.run(write(tmp_path / "sage.db", SageAsyncSqliteSaver))
    asyncio.run(write(tmp_path / "langgraph.db", AsyncSqliteSaver))
    ours, theirs = _rows(tmp_path / "sage.db"), _rows(tmp_path / "langgraph.db")
    # Checkpoint ids are time-ordered uuids and the checkpoint blob carries its id and timestamp, so compare every
    # other column; the writes' values are deterministic.
    strip = {"checkpoints": lambda r: (r[0], r[1], r[4], r[6]),
             "writes": lambda r: (r[0], r[1], r[3], r[4], r[5], r[6], r[7])}
    assert {t: sorted(map(strip[t], ours[t])) for t in ours} == {t: sorted(map(strip[t], theirs[t])) for t in theirs}
    assert bool(ours["checkpoints"]) is not delete


def _source(operation: str, number: int) -> SourceRecord:
    return SourceRecord.build(
        operation_id=operation,
        record_class="task_output",
        source_record_id=str(number),
        observed_at_utc="2026-08-01T00:00:00Z",
        content=f"output-{number}",
        callback_display_id="4",
        task_display_id=str(number + 100),
        task_output_id=str(number),
    )


def test_operation_memory_writers_never_hold_the_lock_across_an_await(tmp_path):
    db = tmp_path / "sage.db"
    store = OperationMemoryStore(db)

    async def writers():
        await store.initialize()
        try:
            profile = await store.apply_watcher_profile(
                "7", owner_channel_id=4, owner_channel_name="ops", provider="openai", model="m",
                config_sources={"API_KEY": "user-secret"}, interval_seconds=60,
            )
            await store.update_watcher_profile_state("7", expected_generation=profile.generation, paused=True)
            result = await store.ingest_batch("7", [_source("7", 1), _source("7", 2)], stream_key="tasks",
                                              next_cursor="c1")
            assert result.inserted == 2
            decision = await store.reserve_analysis("7", model_input_tokens=10**12, model_calls=10**6)
            assert decision.degraded is True
            assert await store.enqueue_update("7", dedupe_key="k", payload={"v": 1}) is True
            assert await store.enqueue_update("7", dedupe_key="k", payload={"v": 1}) is False
            pending = await store.list_unanalyzed_records("7", record_classes=["task_output"])
            await store.mark_records_analyzed("7", pending)
            assert await store.list_unanalyzed_records("7", record_classes=["task_output"]) == []
            assert await store.wipe_operation("7") is True
        finally:
            await store.close()

    _run_beside_ledger(db, writers)


def test_findings_writers_never_hold_the_lock_across_an_await(tmp_path):
    db = tmp_path / "sage.db"
    store = OperationMemoryStore(db)
    guard_calls = []

    async def ownership_check():  # an external Mythic call, as the Watcher's owner guard makes
        guard_calls.append(1)
        await asyncio.sleep(0.02)

    async def writers():
        await store.initialize()
        try:
            candidates = [_candidate(1), _candidate(2)]
            await _ingest_candidate_evidence(store, "7", candidates)
            result = await reconcile_findings(store, "7", candidates, admission_guard=ownership_check)
            assert [item.finding_id for item in result.view] == [c.finding_id for c in reversed(candidates)]
            assert result.notification is not None
            for pending in await list_pending_finding_deliveries(store, "7"):
                await record_finding_delivery_attempt(store, "7", pending.notification.ledger_id, pending.sink,
                                                      delivered=pending.sink == FINDING_DELIVERY_SINKS[0])
        finally:
            await store.close()

    _run_beside_ledger(db, writers)
    assert guard_calls == [1]


def test_report_observation_writers_never_hold_the_lock_across_an_await(tmp_path):
    db = tmp_path / "sage.db"
    store = OperationMemoryStore(db)

    async def writers():
        try:
            request = "chat:4:request:1"
            written = await admit_observations(
                store, 7, ENGAGEMENT, channel_id=4, request_id=request, checkpoint_thread="4:generation:a",
                records=[observation_record(1, request), observation_record(2, request)],
            )
            assert written == 2
            async with store._lock:
                row = await (await store._connection().execute(
                    "SELECT source_sha256 FROM report_observations WHERE task_id = 1")).fetchone()
            assert await withdraw_source(store, 7, ENGAGEMENT, 1, str(row[0])) == 1
        finally:
            await store.close()

    _run_beside_ledger(db, writers)


def test_a_request_receipt_beside_its_turns_ledger_write_never_stalls(tmp_path):
    """The observed failure: the receipt write runs beside the turn, whose first ledger write lands at once."""
    db = tmp_path / "sage.db"
    ledger = EngagementStore(db)
    ledger.bind_namespace("warm")

    async def turn():
        request = SimpleNamespace(OperationID=1, ChannelID=47, RequestID=9)
        receipt = asyncio.ensure_future(chat_session.record_request_receipt(request, "process-a"))
        for _ in range(20):
            await asyncio.sleep(0)
            time.sleep(STEP_SECONDS)
            started = time.monotonic()
            ledger.bind_namespace("turn")  # raises LedgerWriteFailed on the deadlock
            assert time.monotonic() - started < 1.0
        await receipt
        assert await chat_session.request_receipt_process(1, 9) == "process-a"

    asyncio.run(turn())
