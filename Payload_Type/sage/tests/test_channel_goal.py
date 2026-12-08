"""Mode answers authority only; an explicit channel goal (`/goal`) sets when a request stops.

Before this change the Autonomous Solve setting decided, per session, whether a supervised request pursued an
objective (and the prompt was that objective). These cases drive the real request contract, the real channel
goal history in sage.db (a temporary file per test), the real slash dispatch, the real ``Model`` and the real
``HeadlessSageChat`` handler. Stand-ins are labelled where they are built: the scripted chat model (wiring only,
not model choice), the Mythic sink of the restoration harness, and the controller kernel, whose own behaviour is
not changed here (the handler cases record the objective and contract it was handed instead of running it).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

import sage_chat.service as service
from ai.hillclimb import headless_solver
from ai.langgraph import autonomous_controller
from ai.langgraph import mythic_tools
from ai.langgraph.engagement_store import EngagementStore
from ai.langgraph.model import Model
from ai.langgraph.request_contract import (
    GoalKind,
    RequestContract,
    RequestGoal,
    RequestLane,
    StopConditionKind,
    build_request_contract,
)
from ai.langgraph.turn_authority import authority_from_request_contract
from sage_chat import channel_goal
from sage_chat.config import build_model_kwargs
from sage_chat.headless import build_chat_request
from sage_chat.models import _CONFIG_OPTIONS
from sage_chat.session import load_channel_session_record, save_channel_session_record
from sage_chat.slash import SAGE_SLASH_COMMANDS, handle_slash
from tests.test_shared_guarded_approval import (  # noqa: F401 - the real-controller restart harness and its fixture
    CONTROLLER_CHANNEL,
    _ControllerProcess,
    _process_death,
    controller_world,
    driver,
)
from tests.test_chat_session_restoration import (  # noqa: F401 - its autouse fixtures close each process
    CHANNEL,
    OPERATION,
    REFUSAL,
    _close_processes,
    _mythic_rows,
    _Process,
    _restart,
    _texts,
)

G = "Obtain domain admin on north.sevenkingdoms.local"
P = "Proceed."
TEXT_GOAL = RequestGoal(goal_id="7", kind=GoalKind.TEXT, text=G)
EACH_PROMPT = RequestGoal(goal_id="8", kind=GoalKind.EACH_PROMPT, source="migrated")


def _contract(mode: str, goal: RequestGoal | None = None, request_id: str = "r1") -> RequestContract:
    return build_request_contract(request_id=request_id, channel_id=str(CHANNEL), operation_id=str(OPERATION),
                                  mode=mode, goal=goal)


# ── the request contract ───────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mode", "goal", "lane", "kind", "value"),
    (
        ("conversation", None, RequestLane.CONVERSATIONAL, StopConditionKind.RESPONSE_EMITTED, ""),
        ("conversation", TEXT_GOAL, RequestLane.CONVERSATIONAL, StopConditionKind.RESPONSE_EMITTED, ""),
        ("conversation", EACH_PROMPT, RequestLane.CONVERSATIONAL, StopConditionKind.RESPONSE_EMITTED, ""),
        ("supervised", None, RequestLane.SUPERVISED_WORKFLOW, StopConditionKind.ACTIONS_COMPLETE, ""),
        ("supervised", TEXT_GOAL, RequestLane.SUPERVISED_WORKFLOW, StopConditionKind.OBJECTIVE_PROVED, "goal:7"),
        ("supervised", EACH_PROMPT, RequestLane.SUPERVISED_WORKFLOW, StopConditionKind.OBJECTIVE_PROVED,
         "each-prompt:8"),
        ("auto", None, RequestLane.AUTONOMOUS_OBJECTIVE, StopConditionKind.OBJECTIVE_PROVED, ""),
        ("auto", TEXT_GOAL, RequestLane.AUTONOMOUS_OBJECTIVE, StopConditionKind.OBJECTIVE_PROVED, ""),
    ),
)
def test_mode_answers_authority_and_the_goal_answers_the_stop(mode, goal, lane, kind, value):
    contract = _contract(mode, goal)
    assert contract.lane == lane
    assert contract.stop_condition.kind == kind
    assert contract.stop_condition.value == value


def test_the_digest_pins_the_goal_entry_and_old_payloads_still_round_trip():
    first = _contract("supervised", TEXT_GOAL)
    changed = _contract("supervised", RequestGoal(goal_id="9", kind=GoalKind.TEXT, text=G))
    assert first.digest != changed.digest != _contract("supervised").digest
    assert RequestContract.from_payload(first.to_payload()).digest == first.digest
    # A contract persisted before this change (supervised, Autonomous Solve on) carried an empty value.
    legacy = first.to_payload()
    legacy["stop_condition"] = {"kind": "objective_proved", "value": ""}
    assert RequestContract.from_payload(legacy).to_payload() == legacy
    # Auto's payload is unchanged, so controller recovery digests saved before the change still match.
    assert _contract("auto").to_payload()["stop_condition"] == {"kind": "objective_proved", "value": ""}
    with pytest.raises(ValueError):
        build_request_contract(request_id="r", channel_id="1", operation_id="1", mode="supervised", goal=G)
    with pytest.raises(TypeError):
        build_request_contract(request_id="r", channel_id="1", operation_id="1", mode="supervised",
                               autonomous_solve=True)


# ── the goal history ───────────────────────────────────────────────────────────────────────────


def test_goal_history_is_append_only_and_newest_first():
    store = channel_goal.goal_store()
    assert store.channel_goal(OPERATION, CHANNEL) is None  # no file or table yet: no goal
    first = store.record_channel_goal(OPERATION, CHANNEL, kind="text", text=f"  {G}  ", source="operator")
    assert first.text == G and first.active
    assert store.record_channel_goal(OPERATION, CHANNEL, kind="each_prompt", source="migrated",
                                     only_if_unset=True) is None
    assert store.record_channel_goal(OPERATION, CHANNEL, kind="text", text=G, source="auto",
                                     only_if_changed=True) is None
    cleared = store.record_channel_goal(OPERATION, CHANNEL, kind="cleared", source="operator")
    assert [entry.kind for entry in store.channel_goal_history(OPERATION, CHANNEL)] == ["cleared", "text"]
    assert not cleared.active and store.channel_goal_entry(first.id).text == G
    assert store.channel_goal(OPERATION, CHANNEL + 1) is None
    with sqlite3.connect(store.path) as connection, pytest.raises(sqlite3.DatabaseError, match="append-only"):
        connection.execute("UPDATE channel_goals SET text = 'other' WHERE id = ?", (first.id,))
    with pytest.raises(ValueError):
        store.record_channel_goal(OPERATION, CHANNEL, kind="text", text="  ", source="operator")


# ── /goal ──────────────────────────────────────────────────────────────────────────────────────


class _SlashChat:
    def __init__(self):
        self.sent: list[str] = []

    async def send_complete(self, request, response_key, *, content, complete_request):
        assert complete_request is True
        self.sent.append(content)


def _slash(argument: str, request_id: int = 1):
    request = build_chat_request("", channel_id=CHANNEL, operation_id=OPERATION, request_id=request_id,
                                 config={"mode": "supervised"})
    request.SlashCommand = type("Slash", (), {"Name": "goal", "Argument": argument})()
    return request


def _goal(argument: str, chat: _SlashChat | None = None) -> str:
    chat = chat or _SlashChat()
    assert asyncio.run(handle_slash(chat, _slash(argument), None, "slash:goal")) is True
    return chat.sent[-1]


def test_goal_sets_shows_clears_and_keeps_history_without_a_session():
    assert "no goal" in _goal("")
    reply = _goal(G)
    assert G in reply and "administrative control of `north.sevenkingdoms.local`" in reply
    shown = _goal("")  # a new chat object and store: the goal is durable, not session state
    assert f"**Goal:** {G}" in shown and "set with /goal" in shown
    assert "Goal cleared" in _goal("clear")
    assert "no goal" in _goal("clear")
    history = _goal("")
    assert "no goal" in history and f"- {G} · set with /goal" in history


def test_goal_reply_says_when_sage_cannot_recognize_completion():
    reply = _goal("Keep the network quiet while you look around")
    assert "finds no domain, account or host target" in reply


def test_goal_is_declared_and_autonomous_solve_is_not():
    assert "goal" in {command.Name for command in SAGE_SLASH_COMMANDS}
    options = {option.Name: option for option in _CONFIG_OPTIONS}
    assert "autonomous_solve" not in options
    assert "approval" in options["mode"].Description and "/goal" in options["mode"].Description
    kwargs = build_model_kwargs(build_chat_request(P, config={"mode": "supervised", "autonomous_solve": "true"}))
    assert "autonomous_solve" not in kwargs


# ── the Model's lane and objective ─────────────────────────────────────────────────────────────


def _model(mode: str = "supervised", goal: str | None = None, *, chat: bool = True) -> Model:
    async def build() -> Model:  # the constructor binds to a running loop, as in the chat service
        return Model(provider="openai", model="gpt-4o-mini", system_prompt="offline channel-goal case",
                     config={"configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
                     task_id=0, agent_task_id="", mode=mode, goal=goal, operation_id=OPERATION, channel_id=CHANNEL)

    model = asyncio.run(build())
    if chat:
        model.command_name = "chat"
        model._native_chat_explicit_hitl = True
    return model


def _install(model: Model, contract: RequestContract) -> None:
    model.install_request_contract(contract)
    model._install_turn_authority(authority_from_request_contract(contract))


def test_a_supervised_goal_selects_the_controller_and_each_action_still_needs_approval():
    model = _model()
    _install(model, _contract("supervised", TEXT_GOAL))
    assert model._autonomous_execution_enabled_for_turn() is True
    assert model._should_use_controller(False, P) is True
    assert model._controller_hitl_enabled() is True  # the controller pauses every move for a card
    with_goal = model._graph_turn_signature()

    _install(model, _contract("supervised", request_id="r2"))
    assert model._autonomous_execution_enabled_for_turn() is False
    assert model._should_use_controller(False, P) is False
    # The goal changed between two requests of one session, so the turn's graph is rebuilt.
    assert model._graph_turn_signature() != with_goal


@pytest.mark.parametrize("mode", ("conversation", "auto"))
def test_mode_alone_decides_conversation_and_auto(mode):
    model = _model(mode)
    _install(model, _contract(mode, TEXT_GOAL))
    assert model._autonomous_execution_enabled_for_turn() is (mode == "auto")
    assert model._should_use_controller(False, P) is (mode == "auto")


def test_headless_supervised_takes_an_explicit_goal_and_never_runs_the_controller():
    assert "goal" in inspect.signature(headless_solver.run_headless_solve).parameters
    assert "autonomous_solve" not in inspect.signature(headless_solver.run_headless_solve).parameters
    with_goal = _model(goal=G, chat=False)
    contract = with_goal._build_typed_session_request_contract()
    assert contract.stop_condition.kind == StopConditionKind.OBJECTIVE_PROVED
    _install(with_goal, contract)
    assert with_goal._autonomous_execution_enabled_for_turn() is True
    # No approval transport: the Supervisor graph runs, and its guarded moves fail closed at the sink.
    assert with_goal._should_use_controller(False, P) is False
    assert with_goal._request_objective_text(P, contract) == G

    without = _model(chat=False)
    contract = without._build_typed_session_request_contract()
    assert contract.stop_condition.kind == StopConditionKind.ACTIONS_COMPLETE
    assert without._request_objective_text(P, contract) == P


def test_a_goal_outranks_the_stored_objective_but_not_the_env_pin(monkeypatch):
    monkeypatch.setattr(mythic_tools, "SAGE_ENGAGEMENT_ID", "channel-goal")
    monkeypatch.setattr(mythic_tools, "SAGE_ENGAGEMENT_OBJECTIVE", "")
    store = EngagementStore()
    store.update_objective(store.bind_namespace("channel-goal"), "obtain control of essos.local", "operator")
    model = _model()
    model.mythic_client = mythic_tools.MythicTools(agent_task_id="goal")
    _install(model, _contract("supervised", TEXT_GOAL))
    model._request_goal = TEXT_GOAL
    model._install_request_objective(model._request_objective_text(P, model._request_contract))
    assert model.mythic_client._engagement_objective() == G
    # The goal lives in the goal history; the operation's stored objective is untouched.
    assert store.legacy_settings(store.bind_namespace("channel-goal"))["objective"] == "obtain control of essos.local"
    monkeypatch.setattr(mythic_tools, "SAGE_ENGAGEMENT_OBJECTIVE", "env pin: control example.local")
    assert model.mythic_client._engagement_objective() == "env pin: control example.local"

    # A request without a goal text clears it: the stored objective (sticky) wins over the seed again.
    monkeypatch.setattr(mythic_tools, "SAGE_ENGAGEMENT_OBJECTIVE", "")
    _install(model, _contract("supervised", EACH_PROMPT, request_id="r2"))
    model._install_request_objective(model._request_objective_text(P, model._request_contract))
    assert model.mythic_client._request_goal_objective == ""
    assert model.mythic_client._engagement_objective() == "obtain control of essos.local"


def test_a_contract_naming_another_goal_entry_fails_closed():
    model = _model()
    contract = _contract("supervised", TEXT_GOAL)
    model._request_goal = RequestGoal(goal_id="99", kind=GoalKind.TEXT, text="something else")
    with pytest.raises(RuntimeError, match="channel goal is unavailable"):
        model._request_objective_text(P, contract)


class _StopAfterEntry(Exception):
    pass


@pytest.mark.parametrize(
    ("goal", "objective", "source"),
    ((TEXT_GOAL, G, "this channel's goal"), (EACH_PROMPT, P, "each prompt is this channel's goal")),
)
def test_a_supervised_controller_run_names_its_objective_once_when_it_starts(monkeypatch, goal, objective, source):
    model = _model()
    _install(model, _contract("supervised", goal))
    streamed: list[str] = []

    async def _stream(message, *args, **kwargs):
        streamed.append(str(message))

    def _stop(*args, **kwargs):  # cut the real kernel right after its entry
        raise _StopAfterEntry()

    monkeypatch.setattr(model, "_stream_message_to_mythic", _stream)
    monkeypatch.setattr(autonomous_controller, "ControllerConfig", _stop)
    for replanning in (False, True):
        model._controller_hitl_replanning = replanning
        with pytest.raises(_StopAfterEntry):
            asyncio.run(model._run_autonomous_controller_kernel(objective))
    assert len(streamed) == 1, streamed  # not again when it re-plans after a Reject
    assert streamed[0].startswith(f"**Objective**\n{objective}\n") and source in streamed[0]


# ── the real chat handler ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def controller_runs(monkeypatch):
    """Stand-in for the controller kernel (unchanged here): record what the handler handed it."""
    runs: list[dict] = []

    async def _run(self, objective):
        runs.append({
            "objective": objective,
            "stop": self._request_contract.stop_condition,
            "lane": self._request_contract.lane,
            "client_goal": getattr(self.mythic_client, "_request_goal_objective", None),
        })
        return "controller stand-in finished."

    monkeypatch.setattr(Model, "_run_autonomous_controller", _run)
    return runs


def _goal_process(script=()) -> _Process:
    process = _Process(list(script))

    async def _bloodhound(**_kwargs):  # an objective run requires BloodHound; it is connected here
        return True

    process.chat._ensure_bloodhound_connected = _bloodhound
    return process


def _chat_request(prompt: str, request_id: int, config: dict):
    return build_chat_request(prompt, channel_id=CHANNEL, operation_id=OPERATION, request_id=request_id,
                              config=config)


def _goal_request(argument: str, request_id: int, config: dict):
    request = _chat_request("", request_id, config)
    request.SlashCommand = type("Slash", (), {"Name": "goal", "Argument": argument})()
    return request


def _notices(chat, text: str) -> int:
    return sum(text in item for item in _texts(chat))


def test_an_autonomous_solve_channel_migrates_once_and_keeps_its_prompt_as_the_objective(controller_runs):
    legacy = {"mode": "supervised", "autonomous_solve": "true"}
    saved = {"mode": "supervised"}  # Mythic's settings dialog drops the undeclared key on the next save

    async def scenario():
        process = _goal_process()
        await process.chat.chat(_chat_request("Take north.", 1, legacy))
        await process.chat.chat(_chat_request("Now take sevenkingdoms.", 2, legacy))
        await process.chat.chat(_chat_request("And essos.", 3, saved))
        await process.chat.chat(_goal_request("", 4, saved))
        return process

    process = asyncio.run(scenario())
    assert _notices(process.chat, "Autonomous Solve is retired") == 1
    assert [run["objective"] for run in controller_runs] == ["Take north.", "Now take sevenkingdoms.", "And essos."]
    assert all(run["stop"].kind == StopConditionKind.OBJECTIVE_PROVED for run in controller_runs)
    assert all(run["stop"].value.startswith("each-prompt:") for run in controller_runs)
    assert all(run["client_goal"] == "" for run in controller_runs)  # today's seed path, not a fixed goal
    history = channel_goal.goal_store().channel_goal_history(OPERATION, CHANNEL)
    assert [(entry.kind, entry.source) for entry in history] == [("each_prompt", "migrated")]
    assert "each prompt you send" in _texts(process.chat)[-1]


@pytest.mark.parametrize("config", ({"mode": "supervised"}, {"mode": "conversation", "autonomous_solve": "true"}))
def test_channels_that_never_acted_on_autonomous_solve_do_not_migrate(config):
    async def scenario():
        process = _goal_process([AIMessage(content="Nothing to run.")])
        await process.chat.chat(_chat_request("Hello.", 1, config))
        return process

    process = asyncio.run(scenario())
    assert _notices(process.chat, "Autonomous Solve is retired") == 0
    assert channel_goal.goal_store().channel_goal(OPERATION, CHANNEL) is None


def test_a_goal_set_with_slash_is_the_next_supervised_requests_objective_until_cleared(controller_runs):
    supervised = {"mode": "supervised"}

    async def scenario():
        process = _goal_process([AIMessage(content="No goal: nothing to pursue.")])
        await process.chat.chat(_goal_request(G, 1, supervised))
        await process.chat.chat(_chat_request(P, 2, supervised))
        await process.chat.chat(_goal_request("clear", 3, supervised))
        await process.chat.chat(_chat_request(P, 4, supervised))
        return process

    process = asyncio.run(scenario())
    assert len(controller_runs) == 1, controller_runs
    (run,) = controller_runs
    assert run["objective"] == G and run["client_goal"] == G
    assert run["lane"] == RequestLane.SUPERVISED_WORKFLOW and run["stop"].value.startswith("goal:")
    assert any("No goal: nothing to pursue." in text for text in _texts(process.chat))


def test_conversation_ignores_the_goal_and_says_so_once(controller_runs):
    conversation = {"mode": "conversation"}

    async def scenario():
        process = _goal_process([AIMessage(content="Answer one."), AIMessage(content="Answer two.")])
        await process.chat.chat(_goal_request(G, 1, conversation))
        await process.chat.chat(_chat_request("What do we know?", 2, conversation))
        await process.chat.chat(_chat_request("Anything else?", 3, conversation))
        return process

    process = asyncio.run(scenario())
    assert controller_runs == []
    assert _notices(process.chat, "Mode is **Conversation**, which is read-only") == 1


def test_auto_pursues_its_prompt_and_records_it_as_the_channel_goal(controller_runs):
    auto = {"mode": "auto"}

    async def scenario():
        process = _goal_process()
        await process.chat.chat(_goal_request("Something the operator set earlier", 1, auto))
        await process.chat.chat(_chat_request(G, 2, auto))
        return process

    asyncio.run(scenario())
    (run,) = controller_runs
    assert run["objective"] == G and run["lane"] == RequestLane.AUTONOMOUS_OBJECTIVE
    assert run["stop"].value == "" and run["client_goal"] == ""
    current = channel_goal.goal_store().channel_goal(OPERATION, CHANNEL)
    assert (current.kind, current.text, current.source) == ("text", G, "auto")


def test_a_session_saved_before_the_retirement_restores_under_its_old_identity():
    """Synthetic mutation, labelled: the record is rewritten to the identity a pre-retirement Sage saved (its
    kwargs carried the resolved Autonomous Solve flag) with the base flags it also stored."""
    config = {"mode": "supervised", "autonomous_solve": "true"}

    async def scenario():
        first = _goal_process([AIMessage(content="Noted.")])
        await first.chat.chat(_goal_request("clear", 1, config))  # an operator decision: no migration, no goal
        await first.chat.chat(_chat_request("Remember amber-seven. Do not run tools.", 2, config))
        record = await load_channel_session_record(OPERATION, CHANNEL)
        request = _chat_request("", 3, config)
        kwargs = build_model_kwargs(request)
        legacy_kwargs = {**kwargs, "autonomous_solve": True}
        bloodhound = service._bloodhound_env_or_empty(request)
        await save_channel_session_record({
            **record,
            "config_signature": service._model_config_signature(legacy_kwargs, bloodhound),
            "core_signature": service._core_config_signature(legacy_kwargs, bloodhound),
            "base_autonomous_solve": True,
            "mode_override_base_autonomous_solve": None,
        })
        await _restart(first)
        second = _goal_process([AIMessage(content="You asked me to remember amber-seven.")])
        await second.chat.chat(_chat_request("What did I ask you to remember?", 4, config))
        return second, record, await load_channel_session_record(OPERATION, CHANNEL), kwargs, bloodhound

    second, before, after, kwargs, bloodhound = asyncio.run(scenario())
    texts = _texts(second.chat)
    assert not any(REFUSAL in text or "configuration" in text.casefold() and "changed" in text for text in texts)
    assert any("amber-seven" in text for text in texts)
    assert after["thread_id"] == before["thread_id"]
    assert after["config_signature"] == service._model_config_signature(kwargs, bloodhound)
    assert "base_autonomous_solve" not in after


def _slash_request(name: str, argument: str, request_id: int, config: dict):
    request = _chat_request("", request_id, config)
    request.SlashCommand = type("Slash", (), {"Name": name, "Argument": argument})()
    return request


async def _as_saved_before_the_retirement(config: dict, *, solving: bool) -> None:
    """Synthetic mutation, labelled: rewrite this channel's real record to what a pre-retirement Sage saved for the
    same config and `/mode` override (dev `_session_record_for`): its identity hashed the resolved flag (auto, or
    supervised with the toggle) and it stored the base flags the build and `/mode` bound."""
    record = await load_channel_session_record(OPERATION, CHANNEL)
    request = _chat_request("", 99, config)
    legacy = {**build_model_kwargs(request), "autonomous_solve": solving}
    bloodhound = service._bloodhound_env_or_empty(request)
    signature = service._model_config_signature(legacy, bloodhound)
    assert record["mode_override"] == "supervised"
    assert record["mode_override_base_signature"] == record["config_signature"]
    await save_channel_session_record({
        **record,
        "config_signature": signature,
        "core_signature": service._core_config_signature(legacy, bloodhound),
        "mode_override_base_signature": signature,
        "base_autonomous_solve": solving,
        "mode_override_base_autonomous_solve": solving,
    })


def test_a_pre_retirement_session_that_solved_objectives_keeps_each_prompt_as_its_goal(controller_runs):
    """F2: an Autonomous channel whose session was saved with `/mode supervised` before the retirement pursued each
    prompt. On restore it records the migrated each-prompt goal once, says so once, and keeps doing that."""
    auto = {"mode": "auto"}

    async def scenario():
        first = _goal_process()
        # Labelled: a pre-retirement Sage recorded no auto goal, so this channel has no goal history.
        recorded, service.record_auto_goal = service.record_auto_goal, lambda *_args, **_kwargs: None
        try:
            await first.chat.chat(_chat_request("Take north.", 1, auto))
        finally:
            service.record_auto_goal = recorded
        await first.chat.chat(_slash_request("mode", "supervised", 2, auto))
        await _as_saved_before_the_retirement(auto, solving=True)
        await _restart(first)
        second = _goal_process()
        await second.chat.chat(_chat_request(P, 3, auto))
        await second.chat.chat(_chat_request("Now take essos.", 4, auto))
        after = await load_channel_session_record(OPERATION, CHANNEL)
        await _restart(second)
        third = _goal_process()
        await third.chat.chat(_chat_request("And sevenkingdoms.", 5, auto))
        return second, third, after

    second, third, after = asyncio.run(scenario())
    assert _notices(second.chat, "Autonomous Solve is retired") == 1
    assert _notices(third.chat, "Autonomous Solve is retired") == 0
    history = channel_goal.goal_store().channel_goal_history(OPERATION, CHANNEL)
    assert [(entry.kind, entry.source) for entry in history] == [("each_prompt", "migrated")]
    restored = controller_runs[1:]
    assert [run["objective"] for run in restored] == [P, "Now take essos.", "And sevenkingdoms."]
    assert all(run["lane"] == RequestLane.SUPERVISED_WORKFLOW for run in restored)
    assert all(run["stop"].value.startswith("each-prompt:") for run in restored)
    assert "base_autonomous_solve" not in after and "mode_override_base_autonomous_solve" not in after


@pytest.mark.parametrize("failure", ["bloodhound", "goal_store"])
def test_a_restore_that_fails_before_the_migration_still_migrates_on_the_next_one(controller_runs, failure):
    """The cold review's counterexample and its sibling: the first restore after the change re-signs the record and
    then fails, in the build (BloodHound is not connected yet: the real fail-closed check of an objective build) or
    in the goal write itself. The operator resends in the same process: that restore must record the each-prompt
    goal, so the channel pursues the prompt. Stand-ins: the external BloodHound connect reports "not connected", or
    the migration raises, for that one request."""
    import ai.bloodhound_config as bloodhound_config

    auto = {"mode": "auto"}

    async def _down(env=None):
        return False, "BloodHound MCP connection refused"

    def _unavailable(*_args, **_kwargs):
        raise RuntimeError("the goal store is unavailable")

    async def scenario():
        first = _goal_process()
        recorded, service.record_auto_goal = service.record_auto_goal, lambda *_args, **_kwargs: None
        try:
            await first.chat.chat(_chat_request("Take north.", 1, auto))
        finally:
            service.record_auto_goal = recorded
        await first.chat.chat(_slash_request("mode", "supervised", 2, auto))
        await _as_saved_before_the_retirement(auto, solving=True)
        await _restart(first)
        second = _goal_process()
        connect, migrate = bloodhound_config.ensure_bloodhound_connected, service.migrate_pre_retirement_session
        ensure = second.chat._ensure_bloodhound_connected
        if failure == "bloodhound":
            second.chat._ensure_bloodhound_connected = service.SageChat._ensure_bloodhound_connected.__get__(
                second.chat)
            bloodhound_config.ensure_bloodhound_connected = _down
        else:
            service.migrate_pre_retirement_session = _unavailable
        try:
            await second.chat.chat(_chat_request(P, 3, auto))
        except Exception:  # the request fails; only the stored record and what follows matter here
            pass
        finally:
            bloodhound_config.ensure_bloodhound_connected = connect
            service.migrate_pre_retirement_session = migrate
            second.chat._ensure_bloodhound_connected = ensure
        between = await load_channel_session_record(OPERATION, CHANNEL)
        await second.chat.chat(_chat_request("Now take essos.", 4, auto))
        return between, second

    between, second = asyncio.run(scenario())
    assert between["base_autonomous_solve"] is True  # re-signed, flags kept for the restore that succeeds
    assert [(entry.kind, entry.source) for entry in channel_goal.goal_store().channel_goal_history(
        OPERATION, CHANNEL)] == [("each_prompt", "migrated")]
    assert _notices(second.chat, "Autonomous Solve is retired") == 1
    assert [run["objective"] for run in controller_runs[1:]] == ["Now take essos."]
    assert controller_runs[-1]["stop"].value.startswith("each-prompt:")


def test_a_pre_retirement_session_that_never_solved_objectives_records_no_goal(controller_runs):
    """The recorded shape of `approval_reask_cards.json` row 5: Conversation config, `/mode supervised`, both base
    flags false. It restores supervised with no goal and stops when its actions finish."""
    conversation = {"mode": "conversation"}

    async def scenario():
        first = _goal_process([AIMessage(content="Noted.")])
        await first.chat.chat(_chat_request("Hello.", 1, conversation))
        await first.chat.chat(_slash_request("mode", "supervised", 2, conversation))
        await _as_saved_before_the_retirement(conversation, solving=False)
        await _restart(first)
        second = _goal_process([AIMessage(content="Nothing to run.")])
        await second.chat.chat(_chat_request(P, 3, conversation))
        return second

    second = asyncio.run(scenario())
    assert any("Nothing to run." in text for text in _texts(second.chat))
    assert _notices(second.chat, "Autonomous Solve is retired") == 0
    assert channel_goal.goal_store().channel_goal(OPERATION, CHANNEL) is None
    assert controller_runs == []


def test_the_goal_chip_replaces_the_autonomous_chip():
    from sage_chat.metadata import build_channel_metadata

    model = _model()
    for goal, shown in ((None, "none"), (TEXT_GOAL, "set"), (EACH_PROMPT, "each prompt")):
        model._request_goal = goal
        items = {item["key"]: item for item in build_channel_metadata(model)["items"]}
        assert "cfg_autonomous" not in items
        assert items["cfg_goal"]["value"] == shown and items["cfg_goal"]["click"] == "/goal"
    json.dumps(items)


@pytest.mark.parametrize("decision", ["reject", "accept"])
def test_a_goal_channels_card_resumes_after_a_restart_under_its_goal(controller_world, decision):
    """The real controller raises a card in a goal channel; Sage dies; the decision reaches a new process. The
    paused request keeps its goal entry (its contract digest) and pursues the goal's text again, never the prompt.
    Stand-ins are those of the shared approval harness (scripted policy model, Mythic sink); the controller is real."""
    config = {"mode": "supervised", "policy_mode": "hybrid"}
    seen: dict = {}

    def request(request_id, prompt="", card=None):
        value = build_chat_request(prompt, channel_id=CONTROLLER_CHANNEL, operation_id=OPERATION,
                                   request_id=request_id, config=config)
        if card is not None:
            value.InputResponse = driver.input_response(decision, card)
        return value

    async def scenario():
        first = _ControllerProcess(controller_world)
        # The operator sets the goal with `/goal` first: goals are kept per Mythic operation lifetime of the channel.
        goal = build_chat_request("", channel_id=CONTROLLER_CHANNEL, operation_id=OPERATION, request_id=1,
                                  config=config)
        goal.SlashCommand = type("Slash", (), {"Name": "goal", "Argument": G})()
        await first.chat.chat(goal)
        await first.chat.chat(request(2, P))
        before = first.models[-1]
        seen["stop"] = before._request_contract.stop_condition.value
        seen["goal_before"] = before.mythic_client._request_goal_objective
        seen["started"] = [str(e.get("content") or "") for e in first.chat.emissions]
        card = first.cards()[0]
        await _process_death(first)
        second = _ControllerProcess(controller_world)
        await second.chat.chat(request(2, card=card))
        after = second.models[-1]
        seen["stop_after"] = after._request_contract.stop_condition.value
        seen["goal_after"] = after.mythic_client._request_goal_objective
        seen["texts"] = [str(e.get("content") or "") for e in second.chat.emissions]

    asyncio.run(scenario())
    assert seen["stop"].startswith("goal:") and seen["stop_after"] == seen["stop"]
    assert seen["goal_before"] == G and seen["goal_after"] == G
    assert sum(text.startswith(f"**Objective**\n{G}\n") for text in seen["started"]) == 1
    assert any("**Action denied**" in text for text in seen["texts"]) is (decision == "reject")
    assert not any("not restored" in text or "no longer active" in text for text in seen["texts"])
