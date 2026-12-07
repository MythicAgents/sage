"""`/model <name>` is decided for the operator who sent it, not for the channel key's owner.

The request enters through the installed SDK's real receive path (``rabbitmq.messageProcessThread`` binding Mythic's
auth-context header, then ``chat_utils.ChatRequestHandler``), runs Sage's real ``chat()`` and slash dispatch, and the
change leaves through the SDK's real ``Chat.update_channel_metadata`` serializer and ``_publish_rpc_message``. Only the
AMQP exchange is replaced.

**Synthetic boundary, labelled.** ``SyntheticMythic`` stands in for the Mythic server. Its RPC mirrors
``recv_mythic_rpc_chat_channel_metadata_update.go:42-135`` at d8a94943 (token lookup, scope, the sender's
admin-or-lead-or-creator rule, ``config`` replaced whole, top-level keys copied from the stored row, ``chat_model`` kept
for an empty ``channel_model``); its GraphQL ``chatUpdateChannel`` mirrors ``chat_update_webhook.go:135-171,239-241``
for the caller, which is the channel key's owner. Role assignments other than the recorded fixture's are synthetic.
These tests prove Sage's wiring: which identity rides the write and what is sent. Mythic's own decision is proved by
the native check (``check_sender_model_setting.py``).

The request body, stored row and roles come from the recorded dry-run request
``fixtures/native_chat/model_slash_request_sender_mismatch.json``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from pathlib import Path
from typing import Any

import mythic_container
import pytest
from mythic import mythic as mythic_api
from mythic_container import ChatBase, chat_utils, rabbitmq

import sage_chat.service as service
from sage_chat import session as chat_session
from sage_chat.headless import HeadlessSageChat
from sage_chat.model_command import CHANNEL_SETTINGS_QUERY

RECORDED = json.loads(
    (Path(__file__).parent / "fixtures/native_chat/model_slash_request_sender_mismatch.json").read_text()
)
REFUSAL = "only the channel creator or an operation admin can update this channel"
OPERATION = RECORDED["request"]["operation_id"]
X = RECORDED["channel"]["id"]  # recorded: created by operator 1 (admin, lead), keyed to operator 2 (ordinary)
Y = X + 1  # synthetic second channel
ADMIN, BOT = 1, 2  # recorded roles
SCOPE = "chat-ai.write"


class SyntheticMythic:
    """Synthetic stand-in for the Mythic server's settings paths (see the module docstring)."""

    def __init__(self) -> None:
        self.operators = {int(k): dict(v) for k, v in RECORDED["operators"].items()}
        self.channels: dict[int, dict[str, Any]] = {}
        self.tokens: dict[str, dict[str, Any]] = {}
        self.rpcs: list[dict[str, Any]] = []
        self.mutations: list[dict[str, Any]] = []
        self.rpc_reply: dict[str, Any] | None = None
        self.add_channel(X, created_by=RECORDED["channel"]["created_by"],
                         key_owner=RECORDED["channel"]["key_owner_operator_id"],
                         ai_metadata=RECORDED["channel"]["ai_metadata"])

    def add_channel(self, channel_id: int, *, created_by: int, key_owner: int, ai_metadata: dict) -> None:
        self.channels[channel_id] = {"created_by": created_by, "key_owner": key_owner, "chat_model": "Sage",
                                     "ai_metadata": copy.deepcopy(ai_metadata)}

    def may_edit(self, operator_id: int, channel_id: int) -> bool:
        who = self.operators[operator_id]
        return bool(who["admin"]) or who["view_mode"] == "lead" or self.channels[channel_id]["created_by"] == operator_id

    def mint(self, sender: int, channel_id: int) -> str:
        """chat_webhook.go:376-383 then send_chat_request.go:61-75: key scopes, the sender, an opaque token."""
        token = f"synthetic-{uuid.uuid4().hex}"
        self.tokens[token] = {"chat_operator_id": sender, "channel_id": channel_id, "operation_id": OPERATION,
                              "container": "sage", "scopes": {SCOPE, "chat-ai.read", "apitoken.write"}}
        return token

    def rpc(self, routing_key: str, headers: dict, body: dict) -> dict:
        self.rpcs.append({"routing_key": routing_key, "headers": dict(headers), "body": copy.deepcopy(body)})
        if self.rpc_reply is not None:
            return self.rpc_reply
        token = headers.get(rabbitmq.MYTHIC_AUTH_CONTEXT_HEADER)
        if not token:
            return {"success": False, "error": "missing RabbitMQ auth context - no mythic-auth-context header"}
        context = self.tokens.get(token)
        if context is None:
            return {"success": False, "error": "invalid RabbitMQ auth context"}
        if SCOPE not in context["scopes"]:
            return {"success": False, "error": f"missing required scope: {SCOPE}"}
        row = self.channels[context["channel_id"]]
        metadata = copy.deepcopy(row["ai_metadata"])
        chat_model = row["chat_model"]
        if body.get("channel_model") or body.get("channel_config") is not None:
            if not self.may_edit(context["chat_operator_id"], context["channel_id"]):
                return {"success": False, "error": REFUSAL}
            if body.get("channel_model"):
                chat_model = body["channel_model"]
            if body.get("channel_config"):
                metadata["config"] = body["channel_config"]
        row["ai_metadata"], row["chat_model"] = metadata, chat_model
        return {"success": True, "error": ""}

    async def graphql(self, client: "KeyClient", query: str, variables: dict) -> dict:
        if query == CHANNEL_SETTINGS_QUERY:
            assert variables == {"channel_id": client.channel_id, "operation_id": OPERATION}, variables
            row = self.channels[client.channel_id]
            return {"chat_channel": [{"id": client.channel_id, "ai_metadata": copy.deepcopy(row["ai_metadata"])}]}
        if "chatUpdateChannel" in query:
            self.mutations.append({"as": client.operator_id, "variables": copy.deepcopy(variables)})
            if not self.may_edit(client.operator_id, int(variables["channel_id"])):
                return {"chatUpdateChannel": {"status": "error", "error": REFUSAL}}
            self.channels[int(variables["channel_id"])]["ai_metadata"] = copy.deepcopy(variables["ai_metadata"])
            return {"chatUpdateChannel": {"status": "success", "error": ""}}
        raise AssertionError(f"unexpected GraphQL: {query}")


class KeyClient:
    """The channel key's Mythic client, as `_mythic_read_client` returns it."""

    def __init__(self, operator_id: int, channel_id: int) -> None:
        self.operator_id, self.channel_id = operator_id, channel_id


class _Exchange:
    """The AMQP exchange: hands the published RPC to the synthetic server and answers its future."""

    def __init__(self, mythic: SyntheticMythic) -> None:
        self.mythic = mythic
        self.hold: asyncio.Event | None = None
        self.publishing = asyncio.Event()

    async def publish(self, message, routing_key, **_kwargs):
        self.publishing.set()
        if self.hold is not None:
            await self.hold.wait()
        reply = self.mythic.rpc(routing_key, dict(message.headers or {}), json.loads(message.body))
        mythic_container.RabbitmqConnection.futures.pop(message.correlation_id).set_result(reply)


class _Incoming:
    def __init__(self, body: bytes, headers: dict) -> None:
        self.body, self.headers, self.routing_key = body, headers, "sage_chat_request"
        self.acked = self.nacked = False

    async def ack(self) -> None:
        self.acked = True

    async def nack(self, requeue: bool = True) -> None:
        self.nacked = True


class Harness:
    def __init__(self, monkeypatch) -> None:
        self.mythic = SyntheticMythic()
        self.exchange = _Exchange(self.mythic)
        mythic = self.mythic

        class _Chat(HeadlessSageChat):
            update_channel_metadata = ChatBase.Chat.update_channel_metadata  # the installed SDK's RPC sender

            async def _ensure_bloodhound_connected(self, **_kwargs):
                return False

            async def _mythic_read_client(self, request, model=None):
                return KeyClient(mythic.channels[int(request.ChannelID)]["key_owner"], int(request.ChannelID))

        self.chat = _Chat()
        exchange = self.exchange

        async def rpc_client():
            return None, exchange

        async def execute_custom_query(client, query, variables=None):
            return await mythic.graphql(client, query, dict(variables or {}))

        monkeypatch.setattr(mythic_container.RabbitmqConnection, "_get_rpc_client_locked", rpc_client)
        monkeypatch.setattr(mythic_api, "execute_custom_query", execute_custom_query)
        monkeypatch.setitem(ChatBase.chatServices, "sage", self.chat)
        self._next = RECORDED["request"]["request_id"]

    def body(self, channel_id: int, argument: str, *, sender: int, config: dict | None = None) -> dict:
        self._next += 1
        body = copy.deepcopy(RECORDED["request"])
        raw = f"/model {argument}".strip()
        body.update(channel_id=channel_id, request_id=self._next, request_message_id=self._next + 1000,
                    operator_id=sender, prompt=raw,
                    config=copy.deepcopy(config if config is not None
                                         else self.mythic.channels[channel_id]["ai_metadata"]["config"]),
                    slash_command={"raw": raw, "name": "model", "source": "model", "argument": argument})
        return body

    async def deliver(self, body: dict, *, sender: int | None) -> str:
        """Mythic's dispatch: one token per request, then the SDK's receive path. Returns the terminal text."""
        token = self.mythic.mint(sender, body["channel_id"]) if sender is not None else ""
        message = _Incoming(json.dumps(body).encode(), {rabbitmq.MYTHIC_AUTH_CONTEXT_HEADER: token} if token else {})
        await rabbitmq.messageProcessThread(message, chat_utils.ChatRequestHandler)
        assert message.acked and not message.nacked
        return self.reply(body["request_id"])

    def reply(self, request_id: int) -> str:
        key = f"slash:{request_id}"
        found = [e for e in self.chat.terminal_emissions if e.get("response_key") == key]
        assert len(found) == 1, self.chat.emissions
        return str(found[0].get("content") or found[0].get("error") or "")

    def stored(self, channel_id: int) -> dict:
        return copy.deepcopy(self.mythic.channels[channel_id])


@pytest.fixture(autouse=True)
def _isolation():
    yield

    async def close():
        for channel in (X, Y):
            await chat_session.remove_session(str(channel))

    asyncio.run(close())
    service._CHANNEL_TURN_LOCKS.clear()


def _with_model(row: dict, value: str) -> dict:
    expected = copy.deepcopy(row)
    expected["ai_metadata"]["config"]["model"] = value
    return expected


def test_recorded_creator_on_a_channel_keyed_to_an_ordinary_member_changes_the_model(monkeypatch):
    """Recorded request 41: on dev the creator was refused because the write ran as the key's owner."""
    harness = Harness(monkeypatch)
    before = harness.stored(X)
    body = copy.deepcopy(RECORDED["request"])

    reply = asyncio.run(harness.deliver(body, sender=RECORDED["request"]["operator_id"]))

    assert "Model set to `fixture-model-v1`" in reply, reply
    assert harness.stored(X) == _with_model(before, "fixture-model-v1")  # siblings, top-level keys, profile kept
    assert not harness.mythic.mutations
    (rpc,) = harness.mythic.rpcs
    assert rpc["routing_key"] == mythic_container.CHAT_CHANNEL_METADATA_UPDATE_ROUTING_KEY
    assert harness.mythic.tokens[rpc["headers"][rabbitmq.MYTHIC_AUTH_CONTEXT_HEADER]]["chat_operator_id"] == ADMIN
    assert rpc["body"] == {"channel_metadata": None, "channel_model": "",
                           "channel_config": _with_model(before, "fixture-model-v1")["ai_metadata"]["config"]}


def test_ordinary_member_on_an_admin_keyed_channel_is_refused_and_nothing_changes(monkeypatch):
    """Synthetic channel Y: created by and keyed to the admin; the ordinary member sends `/model`."""
    harness = Harness(monkeypatch)
    harness.mythic.add_channel(Y, created_by=ADMIN, key_owner=ADMIN, ai_metadata=RECORDED["channel"]["ai_metadata"])
    before = harness.stored(Y)

    reply = asyncio.run(harness.deliver(harness.body(Y, "fixture-model-v2", sender=BOT), sender=BOT))

    assert REFUSAL in reply and "fixture-model-seed" in reply, reply
    assert harness.stored(Y) == before
    assert not harness.mythic.mutations and len(harness.mythic.rpcs) == 1


def test_a_request_queued_behind_another_senders_write_carries_its_own_sender(monkeypatch):
    """Synthetic: the admin's change is in flight on Y when the member's `/model` arrives and waits on the channel."""
    harness = Harness(monkeypatch)
    harness.mythic.add_channel(Y, created_by=ADMIN, key_owner=ADMIN, ai_metadata=RECORDED["channel"]["ai_metadata"])
    before = harness.stored(Y)

    async def scenario():
        harness.exchange.hold = asyncio.Event()
        first = asyncio.create_task(harness.deliver(harness.body(Y, "fixture-model-v3", sender=ADMIN), sender=ADMIN))
        await asyncio.wait_for(harness.exchange.publishing.wait(), 5)
        second_body = harness.body(Y, "fixture-model-v4", sender=BOT)
        second = asyncio.create_task(harness.deliver(second_body, sender=BOT))
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(harness.mythic.rpcs) == 0  # the admin's write is still held; the member waits on the channel
        harness.exchange.hold.set()
        return await first, await second

    admin_reply, bot_reply = asyncio.run(scenario())

    assert "Model set to `fixture-model-v3`" in admin_reply, admin_reply
    assert REFUSAL in bot_reply, bot_reply
    assert harness.stored(Y) == _with_model(before, "fixture-model-v3")
    senders = [harness.mythic.tokens[r["headers"][rabbitmq.MYTHIC_AUTH_CONTEXT_HEADER]]["chat_operator_id"]
               for r in harness.mythic.rpcs]
    assert senders == [ADMIN, BOT]
    assert not harness.mythic.mutations


@pytest.mark.parametrize(
    ("label", "sender", "role", "created_by", "key_owner", "allowed"),
    [
        ("creator only (synthetic: not admin, not lead)", 3, {"admin": False, "view_mode": "operator"}, 3, BOT, True),
        ("admin, not creator", ADMIN, None, 3, BOT, True),
        ("lead, not admin, not creator (synthetic)", 4, {"admin": False, "view_mode": "lead"}, ADMIN, BOT, True),
        ("ordinary member, not creator", BOT, None, ADMIN, ADMIN, False),
    ],
)
def test_each_relationship_gets_the_settings_dialogs_decision(monkeypatch, label, sender, role, created_by,
                                                              key_owner, allowed):
    harness = Harness(monkeypatch)
    if role is not None:
        harness.mythic.operators[sender] = role
    harness.mythic.add_channel(Y, created_by=created_by, key_owner=key_owner,
                               ai_metadata=RECORDED["channel"]["ai_metadata"])
    assert harness.mythic.may_edit(sender, Y) is allowed  # the dialog's rule for the sender
    assert harness.mythic.may_edit(key_owner, Y) is not allowed or key_owner == sender  # the key owner's differs
    before = harness.stored(Y)

    reply = asyncio.run(harness.deliver(harness.body(Y, "fixture-model-v5", sender=sender), sender=sender))

    if allowed:
        assert "Model set to `fixture-model-v5`" in reply, (label, reply)
        assert harness.stored(Y) == _with_model(before, "fixture-model-v5")
    else:
        assert REFUSAL in reply, (label, reply)
        assert harness.stored(Y) == before
    assert not harness.mythic.mutations


def test_without_the_requests_auth_context_mythics_error_is_shown_and_no_other_identity_is_used(monkeypatch):
    """A call outside the request's context sends no header; Sage reports Mythic's error and never falls back."""
    harness = Harness(monkeypatch)
    before = harness.stored(X)
    body = harness.body(X, "fixture-model-v6", sender=ADMIN)

    async def scenario():
        await harness.chat.chat(ChatBase.ChatRequest(**body))  # not through messageProcessThread: no header
        return harness.reply(body["request_id"])

    reply = asyncio.run(scenario())

    assert "Mythic did not change this chat's model" in reply and "missing RabbitMQ auth context" in reply, reply
    assert harness.mythic.rpcs[0]["headers"] == {}
    assert harness.stored(X) == before and not harness.mythic.mutations


def test_an_empty_rpc_answer_is_reported_as_unconfirmed(monkeypatch):
    """The SDK returns an empty answer after its retries; Sage does not claim the change."""
    harness = Harness(monkeypatch)
    harness.mythic.rpc_reply = {}
    reply = asyncio.run(harness.deliver(harness.body(X, "fixture-model-v7", sender=ADMIN), sender=ADMIN))
    assert "Mythic did not confirm the change" in reply and "Model set to" not in reply, reply
    assert not harness.mythic.mutations


def test_a_sibling_changed_after_dispatch_and_before_sages_read_survives(monkeypatch):
    """Synthetic: another writer changed a nested config value after Mythic dispatched the request."""
    harness = Harness(monkeypatch)
    dispatched_config = copy.deepcopy(harness.mythic.channels[X]["ai_metadata"]["config"])
    harness.mythic.channels[X]["ai_metadata"]["config"]["fixture_nested_sibling"] = {"keep": "edited later"}
    harness.mythic.channels[X]["ai_metadata"]["added_later"] = True
    before = harness.stored(X)

    body = harness.body(X, "fixture-model-v8", sender=ADMIN, config=dispatched_config)
    reply = asyncio.run(harness.deliver(body, sender=ADMIN))

    assert "Model set to `fixture-model-v8`" in reply, reply
    assert harness.stored(X) == _with_model(before, "fixture-model-v8")


def test_bare_model_reads_and_writes_nothing(monkeypatch):
    harness = Harness(monkeypatch)
    reply = asyncio.run(harness.deliver(harness.body(X, "", sender=BOT), sender=BOT))
    assert "`fixture-model-seed`" in reply, reply
    assert not harness.mythic.rpcs and not harness.mythic.mutations


def test_a_malformed_value_is_refused_before_any_read_or_write(monkeypatch):
    harness = Harness(monkeypatch)
    reply = asyncio.run(harness.deliver(harness.body(X, "two words", sender=ADMIN), sender=ADMIN))
    assert "Usage" in reply
    assert not harness.mythic.rpcs and not harness.mythic.mutations
