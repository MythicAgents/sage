"""A message sent while Sage restarts is answered once, without a restart notice.

Mythic delivers a chat request with up to three publish attempts, so a request sent while Sage was
down can still be on its way when the new process gets its on-start message. These cases drive the
real ``on_container_start`` → ``_reconcile_open_requests`` → ``_reconcile_open_request``, the real
receipt table in a temporary ``sage.db``, and the SDK's real ``ChatRequestHandler`` delivering into
``SageChat.chat()``. Stand-ins (synthetic): Mythic's GraphQL rows and RPC sends (the restoration
harness), the scripted chat model (wiring only, not model choice), each simulated process's identity,
and a busy turn, represented by holding its channel lock. Mythic's delivery time is represented by
when the test delivers the request; the delivery window is shortened.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress

import pytest
from langchain_core.messages import AIMessage
from mythic_container import ChatBase, chat_utils

import sage_chat.service as service
from ai import observation_channel
from sage_chat import session as chat_session
from sage_chat.restoration import TURN_CLOSED_NOTICE
from tests.test_chat_session_restoration import (  # noqa: F401  (autouse fixtures)
    CHANNEL,
    OPERATION,
    OPERATION_UUID,
    _close_processes,
    _mythic_rows,
    _onstart,
    _open,
    _Process,
    _request,
    _restart,
    _texts,
)

WINDOW = 0.3


@pytest.fixture(autouse=True)
def _hold_state(monkeypatch):
    monkeypatch.setattr(service, "_DELIVERY_WINDOW_SECONDS", WINDOW, raising=False)
    monkeypatch.setattr(ChatBase, "chatServices", {})
    yield
    for name in ("_ONSTART_HELD", "_ONSTART_HOLD_CLIENTS", "_ONSTART_HOLD_TASKS"):
        getattr(service, name, {}).clear()


def _mythic_terminals(process: _Process) -> list[tuple[int, str]]:
    """Mythic's side (synthetic): a request leaves the open list once Sage completes it."""
    terminals: list[tuple[int, str]] = []
    chat = process.chat

    def wrap(name: str, terminal_by_default: bool) -> None:
        original = getattr(chat, name)

        async def send(request, response_key, *args, **kwargs):
            result = await original(request, response_key, *args, **kwargs)
            if kwargs.get("complete_request", terminal_by_default):
                request_id = int(request.RequestID)
                terminals.append((request_id, str(response_key)))
                process.open_requests[:] = [row for row in process.open_requests if row["id"] != request_id]
            return result

        setattr(chat, name, send)

    wrap("send_complete", False)
    wrap("send_response", False)
    wrap("send_error", True)
    return terminals


async def _hold_ends() -> None:
    task = getattr(service, "_ONSTART_HOLD_TASKS", {}).get(OPERATION)
    if task is not None:
        await task
    else:  # no hold task: give one the time it would have taken
        await asyncio.sleep(WINDOW * 2)


async def _deliver(prompt: str, request_id: int) -> None:
    """Mythic's next publish attempt reaches this process: the SDK's real handler runs ``chat()``."""
    await chat_utils.ChatRequestHandler(json.dumps(_request(prompt, request_id).to_json()).encode())


async def _queue_behind_busy_turn(process: _Process, request_id: int):
    """A request received by ``process`` while another turn holds its channel (synthetic busy turn)."""
    lock = service._CHANNEL_TURN_LOCKS.setdefault(str(CHANNEL), asyncio.Lock())
    await lock.acquire()
    waiting = asyncio.ensure_future(process.chat.chat(_request("And the next one?", request_id)))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if lock._waiters:
            break
    assert not waiting.done() and lock._waiters, "the request never reached the channel lock"
    return lock, waiting


async def _process_death(lock: asyncio.Lock, waiting: asyncio.Future) -> None:
    """End the dead process's frozen turn once the test no longer needs it (its output is ignored)."""
    waiting.cancel()
    lock.release()
    with suppress(BaseException):
        await waiting


def test_a_message_sent_while_sage_restarts_is_answered_once(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="mythic")

    async def scenario():
        # Mythic created request 7 while Sage was down; its delivery is still being retried.
        sage = _Process([AIMessage(content="READY")], open_requests=[_open(7, status="pending")])
        terminals = _mythic_terminals(sage)
        monkeypatch.setattr(ChatBase, "chatServices", {"sage": sage.chat})
        await _onstart(sage)
        at_onstart = list(terminals)
        await _deliver("Reply with the single word READY.", 7)
        await _hold_ends()
        return sage, at_onstart, terminals

    sage, at_onstart, terminals = asyncio.run(scenario())
    assert at_onstart == []
    assert [key for _, key in terminals if key.startswith("restoration:")] == []
    assert len([key for request_id, key in terminals if request_id == 7]) == 1
    assert "READY" in "".join(_texts(sage.chat))
    assert not any(TURN_CLOSED_NOTICE in text for text in _texts(sage.chat))
    assert "request 7: held" in caplog.text


def test_a_message_an_earlier_process_received_is_closed_at_startup(monkeypatch):
    async def scenario():
        # Synthetic receipt, written by the real writers: the previous process received request 9, verified the
        # operation it belongs to, and died.
        received = _request("Still working.", 9)
        await chat_session.record_request_receipt(received, observation_channel.process_uuid())
        await chat_session.stamp_request_receipt(received, observation_channel.process_uuid(), OPERATION_UUID)
        monkeypatch.setattr(observation_channel, "_process_uuid", "restarted-process")
        sage = _Process([], open_requests=[_open(9, status="pending")])
        terminals = _mythic_terminals(sage)
        await _onstart(sage)
        return sage, list(terminals)

    sage, at_onstart = asyncio.run(scenario())
    assert at_onstart == [(9, "restoration:9:closed")]
    assert [e["content"] for e in sage.chat.emissions] == [TURN_CLOSED_NOTICE]
    assert not service._ONSTART_HELD.get(OPERATION) and OPERATION not in service._ONSTART_HOLD_TASKS


def test_an_undelivered_message_is_closed_once_after_the_delivery_window(caplog):
    caplog.set_level(logging.INFO, logger="mythic")

    async def scenario():
        # Mythic will never deliver request 8 (no attempt reaches a bound queue and nothing fails it).
        sage = _Process([], open_requests=[_open(8, status="pending")])
        terminals = _mythic_terminals(sage)
        await _onstart(sage)
        at_onstart = list(terminals)
        await asyncio.sleep(WINDOW / 3)
        inside_window = list(terminals)
        await _hold_ends()
        return sage, at_onstart, inside_window, terminals

    sage, at_onstart, inside_window, terminals = asyncio.run(scenario())
    assert at_onstart == [] and inside_window == []
    assert terminals == [(8, "restoration:8:closed")]
    assert [e["content"] for e in sage.chat.emissions] == [TURN_CLOSED_NOTICE]
    assert "request 8: closed: not delivered within Mythic's delivery window" in caplog.text


def test_a_streaming_message_is_closed_at_startup():
    async def scenario():
        sage = _Process([], open_requests=[_open(10, status="streaming")])
        terminals = _mythic_terminals(sage)
        await _onstart(sage)
        return list(terminals)

    assert asyncio.run(scenario()) == [(10, "restoration:10:closed")]
    assert not service._ONSTART_HELD.get(OPERATION) and OPERATION not in service._ONSTART_HOLD_TASKS


def test_a_message_queued_behind_a_busy_turn_has_a_receipt_and_closes_at_startup():
    async def scenario():
        first = _Process([])
        await _onstart(first)  # the container's start: it reads the operation's identity
        lock, waiting = await _queue_behind_busy_turn(first, 11)
        received_by = await chat_session.request_receipt_process(OPERATION, 11)
        first_process = observation_channel.process_uuid()
        await _restart(first)  # the waiting turn never resumes
        try:
            sage = _Process([], open_requests=[_open(11, status="pending")])
            terminals = _mythic_terminals(sage)
            await _onstart(sage)
            return received_by, first_process, list(terminals)
        finally:
            await _process_death(lock, waiting)

    received_by, first_process, at_onstart = asyncio.run(scenario())
    assert received_by == first_process
    assert at_onstart == [(11, "restoration:11:closed")]


@pytest.mark.parametrize("became", ["live", "busy"])
def test_the_recheck_never_touches_a_request_this_process_now_serves(became, caplog):
    caplog.set_level(logging.INFO, logger="mythic")

    async def scenario():
        sage = _Process([], open_requests=[_open(12, status="pending")])
        terminals = _mythic_terminals(sage)
        await _onstart(sage)
        # Just before the re-check, the delivery reached this process (synthetic live SDK task), or its
        # channel's turn lock is held.
        blocker = asyncio.get_running_loop().create_future()
        lock = service._CHANNEL_TURN_LOCKS.setdefault(str(CHANNEL), asyncio.Lock())
        if became == "live":
            ChatBase.chatRequestTasks[12] = asyncio.ensure_future(blocker)
        else:
            await lock.acquire()
        try:
            await _hold_ends()
        finally:
            ChatBase.chatRequestTasks.pop(12, None)
            blocker.cancel()
            if lock.locked():
                lock.release()
        return list(terminals)

    assert asyncio.run(scenario()) == []
    expected = "fenced: request task live" if became == "live" else "fenced: channel turn in progress"
    assert f"On-start re-check: operation {OPERATION} channel {CHANNEL} request 12: {expected}" in caplog.text


def test_a_failed_receipt_write_still_answers_and_a_later_orphan_waits_for_the_window(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="mythic")

    async def refuse(request, process_id, operation_uuid=None):
        raise chat_session.sqlite3.OperationalError("database is locked")  # synthetic sage.db failure

    monkeypatch.setattr(service, "record_request_receipt", refuse)

    async def scenario():
        first = _Process([AIMessage(content="Answered anyway.")])
        first_terminals = _mythic_terminals(first)
        first.open_requests.append(_open(13, status="pending"))
        await first.chat.chat(_request("Say hello.", 13))
        lock, waiting = await _queue_behind_busy_turn(first, 14)
        await _restart(first)
        try:
            sage = _Process([], open_requests=[_open(14, status="pending")])
            terminals = _mythic_terminals(sage)
            await _onstart(sage)
            at_onstart = list(terminals)
            await _hold_ends()
            return first, first_terminals, at_onstart, terminals
        finally:
            await _process_death(lock, waiting)

    first, first_terminals, at_onstart, terminals = asyncio.run(scenario())
    assert [request_id for request_id, _ in first_terminals] == [13]
    assert "Answered anyway." in "".join(_texts(first.chat))
    assert "Request receipt not recorded (OperationalError)" in caplog.text
    assert at_onstart == []
    assert terminals == [(14, "restoration:14:closed")]


def test_requests_reach_their_channel_turn_in_delivery_order(monkeypatch):
    real = service.record_request_receipt

    async def slow_first(request, process_id):
        if int(request.RequestID) == 21:  # synthetic: a busy sage.db slows the first request's receipt write
            await asyncio.sleep(0.05)
        await real(request, process_id)

    monkeypatch.setattr(service, "record_request_receipt", slow_first)

    async def scenario():
        sage = _Process([AIMessage(content="First answer."), AIMessage(content="Second answer.")],
                        open_requests=[_open(21, status="pending"), _open(22, status="pending")])
        terminals = _mythic_terminals(sage)
        await asyncio.gather(sage.chat.chat(_request("First.", 21)), sage.chat.chat(_request("Second.", 22)))
        await asyncio.sleep(0.1)  # the slow receipt write ends
        receipts = [await chat_session.request_receipt_process(OPERATION, request_id) for request_id in (21, 22)]
        return [request_id for request_id, _ in terminals], receipts

    order, receipts = asyncio.run(scenario())
    assert order == [21, 22]
    assert receipts == [observation_channel.process_uuid()] * 2
