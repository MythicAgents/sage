"""`/report ghostwriter` and `/report ghostwriter check` in native chat: routing, settings, the unconfigured path,
the read-only check, and one end-to-end draft through SageChat's handler.

Real: slash routing, `SageChat.handle_ghostwriter_report`, settings resolution, the Ghostwriter client, the drafting
run and its table. Stubbed: the Ghostwriter HTTP transport (`tests/ghostwriter_fake.py`), Mythic's GraphQL calls,
and, for the end-to-end case only, the ledger session (`slash._resolve_chat_ledger` returns the recorded 2026-12-05
ledger seeded as in `test_ghostwriter_drafting`) and the chat model (a SYNTHETIC scripted response).
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import httpx
import pytest
from mythic_container.ChatBase import ChatSlashCommandInvocation

import sage_chat.config as sage_config
import sage_chat.ghostwriter_client as gc
import sage_chat.slash as slash
from sage_chat.headless import HeadlessSageChat, build_chat_request
from sage_chat.models import SAGE_MODELS
from sage_chat.operation_memory_runtime import OperationMemoryRuntime
from sage_chat.slash import handle_slash
from tests.ghostwriter_fake import TOKEN, FakeGhostwriter
from tests.test_ghostwriter_drafting import LIFETIME, LIBRARY, OPERATION, PICK_GPO_WRITE_LAPS, Model, Mythic
from tests.test_weakness_projection import DEC05, _seeded
from ai.langgraph import mythic_tools

CONFIG = {"GHOSTWRITER_URL": "https://ghostwriter.example.test", "GHOSTWRITER_REPORT_ID": "2"}
SECRETS = {"GHOSTWRITER_API_KEY": TOKEN}


@pytest.fixture(autouse=True)
def _no_environment_settings(monkeypatch):
    for name in (gc.SETTING_URL, gc.SETTING_REPORT, gc.SETTING_TOKEN):
        monkeypatch.delenv(name, raising=False)


def _request(argument="ghostwriter", *, config=None, secrets=None):
    request = build_chat_request("", operation_id=OPERATION, channel_id=48, request_id=31,
                                 config=config or {}, secrets=secrets or {})
    request.SlashCommand = ChatSlashCommandInvocation(name="report", argument=argument)
    return request


def _ghostwriter(monkeypatch, fake: FakeGhostwriter) -> None:
    """Every client Sage builds talks to the fake; anything else would be a real network call."""
    real = gc.httpx.AsyncClient

    def client(**kwargs):
        assert isinstance(kwargs.get("verify"), __import__("ssl").SSLContext)
        return real(transport=fake.transport(), timeout=kwargs["timeout"])

    monkeypatch.setattr(gc.httpx, "AsyncClient", client)


def _no_http(monkeypatch) -> None:
    def refuse(**kwargs):
        raise AssertionError("Ghostwriter was called while unconfigured")

    monkeypatch.setattr(gc.httpx, "AsyncClient", refuse)


class _Routes(HeadlessSageChat):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def handle_identity_report(self, request, model):
        self.calls.append("identity")
        return "**Identity report**"

    async def handle_ghostwriter_report(self, request, model, *, check=False):
        self.calls.append(("ghostwriter", check))
        return "**Ghostwriter**"


# --- routing ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("argument,expected", [("", "identity"), ("identity", "identity"),
                                               ("ghostwriter", ("ghostwriter", False)),
                                               (" ghostwriter check ", ("ghostwriter", True))])
def test_report_routes_identity_and_ghostwriter(argument, expected):
    chat = _Routes()
    model = SimpleNamespace(mode="supervised")
    assert asyncio.run(handle_slash(chat, _request(argument), model, "report:31")) is True
    assert chat.calls == [expected]


@pytest.mark.parametrize("argument", ["ghostwriter now", "Ghostwriter", "ghostwriter check now", "check"])
def test_unknown_report_arguments_show_the_usage(argument):
    chat = _Routes()
    asyncio.run(handle_slash(chat, _request(argument), SimpleNamespace(mode="conversation"), "report:31"))
    content = chat.terminal_emissions[0]["content"]
    assert chat.calls == [] and content.startswith("Usage: `/report` or `/report identity`")
    assert "`/report ghostwriter`" in content and "`/report ghostwriter check`" in content


@pytest.mark.parametrize("argument", ["ghostwriter", "ghostwriter check"])
def test_auto_mode_is_refused_before_any_call(monkeypatch, argument):
    _no_http(monkeypatch)
    chat = _Routes()
    asyncio.run(handle_slash(chat, _request(argument), SimpleNamespace(mode="auto"), "report:31"))
    assert chat.calls == [] and "conversation or supervised" in chat.terminal_emissions[0]["content"]
    reply = asyncio.run(HeadlessSageChat().handle_ghostwriter_report(_request(argument), SimpleNamespace(mode="auto")))
    assert "conversation or supervised" in reply


def test_the_command_and_settings_are_declared_for_sage_only():
    ordinary, watcher = (model.Metadata for model in SAGE_MODELS)
    report = next(command for command in ordinary.SlashCommands if command.Name == "report")
    assert "/report ghostwriter" in report.Description
    options = {option.Name for option in ordinary.ConfigurationOptions}
    assert {"GHOSTWRITER_URL", "GHOSTWRITER_REPORT_ID"} <= options and "GHOSTWRITER_API_KEY" not in options
    assert {"GHOSTWRITER_URL", "GHOSTWRITER_REPORT_ID", "GHOSTWRITER_API_KEY"} <= set(ordinary.OptionalUserSecrets)
    assert not any("GHOSTWRITER" in option.Name for option in watcher.ConfigurationOptions)
    assert not any("GHOSTWRITER" in name for name in watcher.OptionalUserSecrets)


# --- settings and the unconfigured path ---------------------------------------------------------------------------------

@pytest.mark.parametrize("check", [False, True])
def test_unconfigured_names_what_is_unset_and_calls_nothing(monkeypatch, check):
    _no_http(monkeypatch)
    reply = asyncio.run(HeadlessSageChat().handle_ghostwriter_report(
        _request(), SimpleNamespace(mode="conversation"), check=check))

    for name in ("GHOSTWRITER_URL", "GHOSTWRITER_REPORT_ID", "GHOSTWRITER_API_KEY"):
        assert f"{name} is unset" in reply
    assert "My Settings" in reply


def test_the_token_comes_only_from_the_operators_user_secret(monkeypatch):
    monkeypatch.setenv(gc.SETTING_TOKEN, "environment-token")
    in_config = gc.resolve_settings(_request(config={**CONFIG, "GHOSTWRITER_API_KEY": "channel-token"}))
    from_secret = gc.resolve_settings(_request(config=CONFIG, secrets=SECRETS))

    assert in_config.token == "" and any("GHOSTWRITER_API_KEY is unset" in item for item in in_config.problems)
    assert from_secret.ready and from_secret.token == TOKEN and from_secret.report_id == 2
    assert from_secret.sources == {"GHOSTWRITER_URL": "ui-config", "GHOSTWRITER_REPORT_ID": "ui-config",
                                   "GHOSTWRITER_API_KEY": "user-secret"}


def test_url_and_report_may_come_from_a_secret_or_the_environment(monkeypatch):
    monkeypatch.setenv(gc.SETTING_REPORT, "7")
    settings = gc.resolve_settings(_request(secrets={**SECRETS, "GHOSTWRITER_URL": "https://gw.example.test/"}))

    assert settings.ready and settings.url == "https://gw.example.test" and settings.report_id == 7
    assert settings.sources[gc.SETTING_URL] == "user-secret" and settings.sources[gc.SETTING_REPORT] == "environment"


@pytest.mark.parametrize("url", ["http://ghostwriter.example.test", "https://ghostwriter.example.test/graphql",
                                 "https://user:pw@ghostwriter.example.test", "ghostwriter.example.test",
                                 "https://ghostwriter.example.test/?x=1"])
def test_a_url_that_is_not_a_bare_https_address_is_refused(monkeypatch, url):
    _no_http(monkeypatch)
    settings = gc.resolve_settings(_request(config={**CONFIG, "GHOSTWRITER_URL": url}, secrets=SECRETS))
    assert not settings.ready and "must be an https address" in settings.problems[0]


@pytest.mark.parametrize("report", ["0", "two", "-1"])
def test_a_report_that_is_not_a_number_is_refused(report):
    settings = gc.resolve_settings(_request(config={**CONFIG, "GHOSTWRITER_REPORT_ID": report}, secrets=SECRETS))
    assert not settings.ready and "not a report number" in " ".join(settings.problems)


# --- the read-only check ----------------------------------------------------------------------------------------------

def test_check_reports_statuses_only_and_writes_nothing(monkeypatch):
    fake = FakeGhostwriter(library=LIBRARY)
    _ghostwriter(monkeypatch, fake)
    reply = asyncio.run(HeadlessSageChat().handle_ghostwriter_report(
        _request("ghostwriter check", config=CONFIG, secrets=SECRETS), SimpleNamespace(mode="conversation"),
        check=True))

    assert "| Ghostwriter role | user |" in reply and "| Report 2 visible | yes |" in reply
    assert "| Findings library entries | 3 |" in reply and "all present" in reply and "Ready to draft." in reply
    assert "| GHOSTWRITER_API_KEY | set (user-secret) |" in reply and TOKEN not in reply
    assert not any(request["operationName"] in gc.WRITE_OPERATIONS for request in fake.requests)


def test_check_with_a_rejected_token_says_so_without_the_token(monkeypatch):
    fake = FakeGhostwriter(library=LIBRARY)
    _ghostwriter(monkeypatch, fake)
    reply = asyncio.run(HeadlessSageChat().handle_ghostwriter_report(
        _request("ghostwriter check", config=CONFIG, secrets={"GHOSTWRITER_API_KEY": "rejected-token"}),
        SimpleNamespace(mode="conversation"), check=True))

    assert "did not answer the check" in reply and "401" in reply and "rejected-token" not in reply


# --- end to end through SageChat's handler -----------------------------------------------------------------------------

def test_report_ghostwriter_drafts_then_leaves_the_findings_unchanged(monkeypatch, tmp_path):
    fake = FakeGhostwriter(library=LIBRARY)
    _ghostwriter(monkeypatch, fake)
    mythic = Mythic(DEC05)
    monkeypatch.setattr(mythic_tools.mythic, "execute_custom_query", mythic.execute_custom_query)
    monkeypatch.setattr(mythic_tools.mythic, "get_all_task_output_by_id", mythic.get_all_task_output_by_id)
    tools, binding = _seeded(DEC05)
    tools._ledger_binding = dataclasses.replace(binding, operation_uuid=LIFETIME)

    async def ledger(model, request):
        assert request.OperationID == OPERATION
        return tools

    scripted = Model(PICK_GPO_WRITE_LAPS)
    monkeypatch.setattr(slash, "_resolve_chat_ledger", ledger)
    bound = SimpleNamespace(ainvoke=scripted)  # the drafting call binds its response schema (the wire test reads it)
    monkeypatch.setattr(sage_config, "init_chat_model_from_profile",
                        lambda profile: SimpleNamespace(bind=lambda **kwargs: bound))

    async def run():
        chat = HeadlessSageChat()
        chat._operation_memory_runtime = OperationMemoryRuntime(tmp_path / "memory.db")
        try:
            request = _request(config=CONFIG, secrets=SECRETS)
            first = await chat.handle_ghostwriter_report(request, SimpleNamespace(mode="supervised"))
            second = await chat.handle_ghostwriter_report(request, SimpleNamespace(mode="supervised"))
            return first, second
        finally:
            await chat._operation_memory_runtime.store.close()

    first, second = asyncio.run(run())
    assert first.count("| drafted |") == 2 and second.count("| unchanged |") == 2
    assert len(fake.findings) == 2 and len(scripted.calls) == 1
    assert TOKEN not in first + second
    assert all(variables["op"] == OPERATION for _, variables in mythic.queries)
