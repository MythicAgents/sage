"""SQLite checkpoint saver for nested HITL resumes, writing outside the event loop.

LangGraph before 1.2.16 passed accumulated null-task writes back to the saver
after each resume. Their positional indexes can shift when a special resume
write is removed, so the SQLite rows must be replaced as one snapshot.
Checkpoints paused under those releases still carry the accumulated writes, so
this saver stays in place for them; current releases resume correctly through
either saver.

Every write runs whole inside a worker thread. LangGraph's async saver commits
in a separate awaited call, so sage.db's write lock stayed held while the
coroutine was suspended, and a synchronous writer on the event-loop thread (the
engagement ledger) then deadlocked the loop until the busy timeout. Reads keep
the async connection.
"""

import asyncio
import sqlite3
from collections.abc import Sequence
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph._internal._constants import NULL_TASK_ID
from langgraph.checkpoint.base import WRITES_IDX_MAP, ChannelVersions, Checkpoint, CheckpointMetadata
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

try:
    from runtime_db import WRITE_BUSY_TIMEOUT_SECONDS, run_write_transaction
except ImportError:  # pragma: no cover - runtime_db sits at the Sage root on sys.path
    from ...runtime_db import WRITE_BUSY_TIMEOUT_SECONDS, run_write_transaction  # type: ignore


def _with_sync_saver(path: str, serde: Any, method: str, *args: Any) -> Any:
    """Run one of LangGraph's synchronous saver writes on its own connection, in the calling (worker) thread."""
    connection = sqlite3.connect(path, timeout=WRITE_BUSY_TIMEOUT_SECONDS)
    try:
        saver = SqliteSaver(connection, serde=serde)
        saver.is_setup = True  # the async saver's setup created the tables
        return getattr(saver, method)(*args)
    finally:
        connection.close()


class SageAsyncSqliteSaver(AsyncSqliteSaver):
    _database_file: str | None = None  # learned at setup; "" for an in-memory database

    async def setup(self) -> None:
        await super().setup()
        if self._database_file is None:
            async with self.conn.execute("PRAGMA database_list") as cursor:
                rows = await cursor.fetchall()
            self._database_file = next((str(row[2] or "") for row in rows if row[1] == "main"), "")

    async def _write(self, method: str, *args: Any) -> Any:
        """LangGraph's own synchronous write of the same rows, whole in a worker thread."""
        return await asyncio.to_thread(_with_sync_saver, self._database_file, self.serde, method, *args)

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        await self.setup()
        if not self._database_file:  # in-memory: no other connection can reach it
            return await super().aput(config, checkpoint, metadata, new_versions)
        async with self.lock:
            return await self._write("put", config, checkpoint, metadata, new_versions)

    async def adelete_thread(self, thread_id: str) -> None:
        await self.setup()
        if not self._database_file:
            await super().adelete_thread(thread_id)
            return
        async with self.lock:
            await self._write("delete_thread", thread_id)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await self.setup()
        if not self._database_file:
            await self._aput_writes_in_connection(config, writes, task_id, task_path)
            return
        if task_id != NULL_TASK_ID:
            async with self.lock:
                await self._write("put_writes", config, writes, task_id, task_path)
            return
        key, insert_mode, rows = self._null_task_snapshot(config, writes, task_id)

        def replace_snapshot(connection: sqlite3.Connection) -> None:
            connection.execute(
                "DELETE FROM writes WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=? AND task_id=?",
                key,
            )
            connection.executemany(
                f"INSERT OR {insert_mode} INTO writes "
                "(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

        async with self.lock:
            await run_write_transaction(self._database_file, replace_snapshot)

    def _null_task_snapshot(
        self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str
    ) -> tuple[tuple[str, str, str, str], str, list[tuple[Any, ...]]]:
        identity = config["configurable"]
        key = (
            str(identity["thread_id"]),
            str(identity["checkpoint_ns"]),
            str(identity["checkpoint_id"]),
            task_id,
        )
        # Match the installed saver when a batch contains only special
        # channels: the final write to a special index wins.
        insert_mode = "REPLACE" if all(channel in WRITES_IDX_MAP for channel, _ in writes) else "IGNORE"
        rows = [
            (*key, WRITES_IDX_MAP.get(channel, index), channel, *self.serde.dumps_typed(value))
            for index, (channel, value) in enumerate(writes)
        ]
        return key, insert_mode, rows

    async def _aput_writes_in_connection(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str,
    ) -> None:
        """An in-memory database's writes, on its own connection (nothing else can share that database)."""
        if task_id != NULL_TASK_ID:
            await super().aput_writes(config, writes, task_id, task_path)
            return
        key, insert_mode, rows = self._null_task_snapshot(config, writes, task_id)
        async with self.lock, self.conn.cursor() as cursor:
            try:
                await cursor.execute(
                    "DELETE FROM writes WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=? AND task_id=?",
                    key,
                )
                await cursor.executemany(
                    f"INSERT OR {insert_mode} INTO writes "
                    "(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
