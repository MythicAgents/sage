"""Each chat request reads Ghostwriter with its own operator's token, in one warm channel session.

Real: the native chat service turn (`SageChat.chat` through `HeadlessSageChat`), the per-turn Ghostwriter binding,
the graph and its rebuild, the Supervisor's handoff, the Ghostwriter worker, its read tool, the read-only client and
its HTTP request, and the tool card. Scripted: the provider's replies (an in-process HTTP transport, so this proves
wiring given those tool calls, not the model's choice) and Ghostwriter itself (`tests/ghostwriter_fake.py` behind
`httpx.MockTransport`). Sockets are blocked. Tokens, reports and findings are synthetic.

Three operators ask the same question in one channel: A and B each carry their own `GHOSTWRITER_API_KEY` user secret,
C carries none. Mythic sends each request's own requester's secrets while the warm session stays the channel's.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from ai.langgraph import model as model_module
from sage_chat import ghostwriter_client as gc
from sage_chat import service
from sage_chat.headless import build_chat_request
from sage_chat.service import bind_channel_thread_id
from sage_chat.session import drop_channel_session
from tests.ghostwriter_fake import FakeGhostwriter
from tests.test_hitl_steer_current_intent import _NativeDriverChat
from tests.test_payload_handoff_case import case as wire  # OpenAI chat-completion replies, streamed or not

TOKEN_A, TOKEN_B = "gw-operator-a-7d1f0c", "gw-operator-b-93c2aa"
CONFIG = {"GHOSTWRITER_URL": "https://ghostwriter.example.test", "GHOSTWRITER_REPORT_ID": "31"}
PROMPT = "Which findings are on Ghostwriter report 31?"
HANDOFF = {"handoff_title": "Report 31 findings", "handoff_instruction": "List the findings on Ghostwriter report 31."}
SOURCE_TEST = "test_each_request_reads_with_its_own_token_and_a_request_without_one_sends_nothing"
# Sensitivity only: a separate test process replaces the per-turn binding through this variable (see the last test).
BINDING_VARIANT = "SAGE_TEST_GHOSTWRITER_BINDING"


def _sticky_binding():
    """The binding a per-session design would keep: the first request's, reused for every later one."""
    real, kept = service._ghostwriter_reads_for, []

    def bind(request, model):
        if not kept:
            kept.append(real(request, model))
        return kept[0]
    return bind


VARIANTS = {"per_session": _sticky_binding, "unbound": lambda: (lambda request, model: None)}


class _Provider(httpx.AsyncBaseTransport):
    """The provider endpoint. The Supervisor delegates to Ghostwriter whenever that handoff is on offer, and the
    worker reads report 31's findings once. Records each request body with the operator request it served."""

    def __init__(self):
        self.request = 0
        self.calls: list[tuple[int, str, set[str], dict]] = []

    async def handle_async_request(self, request):
        body = json.loads(request.content)
        offered = {tool["function"]["name"] for tool in body.get("tools", [])}
        role = ("Ghostwriter" if "ghostwriter_report_findings" in offered else
                "Supervisor" if "respond_to_user" in offered else "other")
        self.calls.append((self.request, role, offered, body))
        turn = sum(1 for number, name, _, _ in self.calls if number == self.request and name == role)
        if role == "Supervisor" and turn == 1 and "transfer_to_Ghostwriter" in offered:
            tool, args = "transfer_to_Ghostwriter", HANDOFF
        elif role == "Ghostwriter" and turn == 1:
            tool, args = "ghostwriter_report_findings", {"report_id": 31}
        elif role == "Ghostwriter":
            tool, args = None, {"content": "DONE — report 31 has two findings. REMAINING — none."}
        else:
            tool, args = None, {"content": "Final answer."}
        return wire._seed_response(request, body["model"], len(self.calls), tool, args)

    def offered(self, number: int, role: str) -> list[set[str]]:
        return [names for request, name, names, _ in self.calls if request == number and name == role]


class _NoSyncProvider(httpx.BaseTransport):
    def handle_request(self, request):
        raise AssertionError("synchronous provider call")


def _ghostwriter() -> FakeGhostwriter:
    fake = FakeGhostwriter(reports=(31,), tokens=(TOKEN_A, TOKEN_B),
                           projects=[{"id": 35, "codename": "Chimera", "client": "Demo", "reports": [31]}])
    fake._new(31, {"title": "Finding one", "severityId": 4})
    fake._new(31, {"title": "Finding two", "severityId": 5})
    return fake


def _mythic() -> MagicMock:
    mythic = MagicMock()
    mythic.get_payload_names = AsyncMock(return_value=[])
    mythic.get_tools.side_effect = lambda names: []
    mythic.disabled_tools = set()
    mythic._ledger_view = lambda: SimpleNamespace(hops=[], graph_facts=[], corrected_hops=[], snapshot=None)
    return mythic


async def _session(mode: str, fake: FakeGhostwriter) -> dict:
    provider = _Provider()
    factory = model_module.init_chat_model

    def offline_factory(*args, **kwargs):
        kwargs.update(http_async_client=httpx.AsyncClient(transport=provider),
                      http_client=httpx.Client(transport=_NoSyncProvider()), max_retries=0)
        return factory(*args, **kwargs)

    def ghostwriter_http(**kwargs):
        return httpx.AsyncClient(transport=fake.transport(), timeout=kwargs["timeout"])

    channel = 7 if mode == "conversation" else 8
    with patch.object(model_module, "init_chat_model", offline_factory), \
            patch.object(gc, "httpx", SimpleNamespace(AsyncClient=ghostwriter_http, HTTPError=httpx.HTTPError)):
        model = model_module.Model(
            provider="openai", model="gpt-4o-mini", system_prompt="offline ghostwriter reads",
            config={"configurable": {"api_key": "offline-only", "base_url": "http://127.0.0.1:9/v1"}},
            task_id=0, agent_task_id="ghostwriter-reads", mode=mode, operation_id=1, channel_id=channel,
            apitoken_id=0)
        model.mythic_client = _mythic()
        model._payload_names = []
        model.memory = InMemorySaver()
        model._native_chat_explicit_hitl = True
        model.command_name = "chat"
        model._rebuild_graph()  # as a session build does; each request's turn then refreshes it for its own binding
        chat = _NativeDriverChat(model)
        bindings = []
        try:
            for number, secrets in enumerate(({"GHOSTWRITER_API_KEY": TOKEN_A}, {"GHOSTWRITER_API_KEY": TOKEN_B}, {}),
                                             start=1):
                provider.request = number
                request = build_chat_request(PROMPT, channel_id=channel, operation_id=1, request_id=number,
                                             config={"mode": mode, **CONFIG}, secrets=secrets)
                bind_channel_thread_id(request, model)
                sent_before = len(fake.requests)
                await chat.chat(request)
                bindings.append((len(fake.requests) - sent_before, model._ghostwriter_reads))
            snapshot = await model.graph.aget_state(model._graph_run_config(model._session_thread_id()))
        finally:
            await drop_channel_session(build_chat_request("", channel_id=channel, operation_id=1))
    return {"provider": provider, "chat": chat, "bindings": bindings, "snapshot": snapshot.values,
            "checkpoint": repr(dict(model.memory.storage)) + repr(dict(model.memory.writes))}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    for name in ("GHOSTWRITER_URL", "GHOSTWRITER_REPORT_ID", "GHOSTWRITER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    if os.environ.get(BINDING_VARIANT):
        monkeypatch.setattr(service, "_ghostwriter_reads_for", VARIANTS[os.environ[BINDING_VARIANT]]())


def _cards(chat) -> list[dict]:
    return [emission for emission in chat.emissions if "ghostwriter_report_findings" in json.dumps(emission,
                                                                                                    default=str)]


@pytest.mark.parametrize("mode", ["conversation", "supervised"])
def test_each_request_reads_with_its_own_token_and_a_request_without_one_sends_nothing(mode, capfd):
    fake = _ghostwriter()
    run = asyncio.run(_session(mode, fake))
    provider = run["provider"]

    # A and B: each request's one Ghostwriter read carries that request's own token, through the read-only client.
    assert [request["auth"] for request in fake.requests] == [f"Bearer {TOKEN_A}", f"Bearer {TOKEN_B}"]
    assert [request["operationName"] for request in fake.requests] == ["SageChatReportFindings"] * 2
    assert [sent for sent, _ in run["bindings"]] == [1, 1, 0]
    for number in (1, 2):
        assert "transfer_to_Ghostwriter" in provider.offered(number, "Supervisor")[0]
        assert provider.offered(number, "Ghostwriter"), f"request {number} never reached the Ghostwriter worker"
    # C: no token, so no handoff on offer, no worker call, and nothing sent to Ghostwriter.
    assert all("transfer_to_Ghostwriter" not in names for names in provider.offered(3, "Supervisor"))
    assert provider.offered(3, "Ghostwriter") == [] and run["bindings"][2][1] is None
    # The worker's result reached the operator as a Ghostwriter tool card.
    cards = json.dumps(_cards(run["chat"]), default=str)
    assert "Finding one" in cards and '"ghostwriter"' in cards

    # Neither token reached model context, graph state, the checkpoint, the chat rows or the logs.
    out, err = capfd.readouterr()
    places = {"provider requests": json.dumps([body for *_, body in provider.calls]),
              "graph state": repr(run["snapshot"]), "checkpoint": run["checkpoint"],
              "chat rows": json.dumps(run["chat"].emissions, default=str), "logs": out + err}
    for token in (TOKEN_A, TOKEN_B):
        leaked = [place for place, text in places.items() if token in text]
        assert not leaked, f"a Ghostwriter token reached: {leaked}"


@pytest.mark.parametrize("mode, bound", [("conversation", True), ("supervised", True), ("auto", False), (None, False)])
def test_the_service_binds_reads_only_in_conversation_and_supervised_chats(mode, bound):
    """Auto never gets a binding. Sage Watcher requests return before any session or model is built (the Watcher
    tests forbid `_get_or_create_model`), so they never reach this binding at all."""
    url = CONFIG["GHOSTWRITER_URL"]
    request = build_chat_request("q", config=CONFIG, secrets={"GHOSTWRITER_API_KEY": TOKEN_A})
    binding = service._ghostwriter_reads_for(request, SimpleNamespace(mode=mode))
    assert (binding == gc.ReadsBinding(url, TOKEN_A, 31)) is bound and (binding is None) is not bound
    no_token = build_chat_request("q", config={"GHOSTWRITER_URL": url})
    assert service._ghostwriter_reads_for(no_token, SimpleNamespace(mode=mode)) is None

@pytest.mark.skipif(bool(os.environ.get(BINDING_VARIANT)), reason="runs only in the parent process")
@pytest.mark.parametrize("variant, reason", [
    # Kept per session, A's token reads for B and for C, who has none.
    ("per_session", "At index 1 diff: 'Bearer gw-operator-a-7d1f0c' != 'Bearer gw-operator-b-93c2aa'"),
    ("unbound", "AssertionError: assert [] == ['Bearer gw-o"),
])
def test_the_same_check_fails_in_a_separate_process_without_the_per_turn_binding(variant, reason):
    """Red runs of the source test, each in its own process with only the per-turn binding replaced: kept from the
    first request (a per-session binding), or never set. The source test passing here is the green run."""
    root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         f"{Path(__file__).resolve()}::{SOURCE_TEST}[conversation]"],
        cwd=root, env={**os.environ, BINDING_VARIANT: variant}, capture_output=True, text=True, timeout=300)
    assert result.returncode == 1, result.stdout[-2000:]
    assert reason in result.stdout, result.stdout[-3000:]
