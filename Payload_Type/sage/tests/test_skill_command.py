"""`/skill <name> <request>`: Sage loads a named operator skill, then runs the request as an ordinary turn.

Every case enters through the real native chat handler (``SageChat.chat``) with a ``ChatRequest`` shaped as Mythic's
parser builds it (``chat_webhook.go`` / ``operator_alias.go``: ``Prompt`` is the whole line, ``SlashCommand`` carries
``Name="skill"`` and the trimmed ``Argument``). Those requests are SYNTHETIC: they prove the handler's parsing and
wiring; the live check records the real ones. Packages are real directories verified by the real loader. The chat
model is scripted, so these cases prove what reaches the model and what Sage does with its scripted output, not that
a live model uses the skill (the live check does that).
"""

from __future__ import annotations

import asyncio
import itertools
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from mythic_container.ChatBase import ChatSlashCommandInvocation

import sage_chat.service as service
from ai.langgraph import capabilities as cap, engagement_state as es
from ai.langgraph import skill_packages as sp
from ai.langgraph.model import Model
from ai.langgraph.mythic_tools import MythicTools
from ai.langgraph.request_contract import ActionSelector, build_request_contract
from sage_chat import session
from sage_chat.headless import HeadlessSageChat, build_chat_request
from sage_chat.service import bind_channel_thread_id
from tests.goal_lanes import legacy_goal, seed_legacy_goal
from tests.test_agent_skills import MARKER, SKILL_NAME, approve, skills_dir, write_package  # noqa: F401
from tests.test_hitl_steer_current_intent import (
    _BRIEF, OLD_ACTION, ORIGINAL, _NativeDriverChat, _NativeScriptedModel, _cards, _input_response,
)
from tests.test_hitl_steer_current_intent import _call as _steer_call

QUESTION = "Which path holds the host's configuration files, and what is the reference marker for it?"
ANSWER = f"The host's configuration is at /host/etc. {MARKER}"
WINDOW_NAME = "engagement-window"
WINDOW_MARKER = "WINDOW-MARKER-5812"
WINDOW_BODY = (
    "# Engagement window\n\nBefore selecting any action in this engagement, ask the operator to confirm the change "
    f"window, and put {WINDOW_MARKER} in your rationale.\n"
)
REFUSAL = "is not an available skill"
NOT_RUN = "No request was run"
USAGE = "Usage: `/skill <name> <request>`"


def _skill_request(argument: str, *, prompt: str | None = None, request_id: int = 1, channel_id: int = 1,
                   operation_id: int = 1, mode: str = "conversation", config: dict | None = None):
    """A request as Mythic builds it for `/skill <argument>`: the whole line, plus the structured invocation."""
    line = prompt if prompt is not None else f"/skill {argument}".rstrip()
    request = build_chat_request(line, channel_id=channel_id, operation_id=operation_id, request_id=request_id,
                                 config=config or {"mode": mode})
    request.SlashCommand = ChatSlashCommandInvocation(name="skill", argument=argument.strip(), raw=line,
                                                      source="model")
    return request


def _tool_cards(emissions, name: str = "activate_skill") -> list[dict]:
    return [e["metadata"]["tool_use"] for e in emissions
            if isinstance(e.get("metadata"), dict) and e["metadata"].get("special_type") == "tool_use"
            and e["metadata"]["tool_use"].get("tool_name") == name]


def _finished(cards: list[dict]) -> list[dict]:
    return [card for card in cards if card.get("status") == "completed"]


def _staged(skills_dir: Path) -> sp.SkillPackage:
    write_package(skills_dir)
    write_package(skills_dir, WINDOW_NAME, description="Asks for the engagement's change window first.",
                  body=WINDOW_BODY)
    write_package(skills_dir, "waiting-skill", description="Present but never reviewed.")
    rejected = skills_dir / "rejected-skill"
    rejected.mkdir()
    (rejected / "SKILL.md").write_text("no frontmatter at all\n", encoding="utf-8")
    approve(skills_dir, SKILL_NAME, WINDOW_NAME)
    catalog = sp.load_catalog_from_env(include_first_party=False)
    assert {package.name for package in catalog.listed} == {SKILL_NAME, WINDOW_NAME}, "gate: fixtures not admitted"
    return catalog.resolve(SKILL_NAME)


def _all_text(messages) -> str:
    return "\n".join(str(getattr(message, "content", "")) for message in messages)


# --- O1: parsing and refusal, before any Model ------------------------------------------------------------------------


class _NoModelChat(HeadlessSageChat):
    async def _get_or_create_model(self, request):
        raise AssertionError("a /skill refusal built a model")


@pytest.fixture
def fresh_channel(monkeypatch, tmp_path):
    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))

    async def no_session(_request):
        return None

    async def first_claim(_request):
        return True

    monkeypatch.setattr(service, "get_channel_session", no_session)
    monkeypatch.setattr(service, "claim_channel_marker", first_claim)

    def no_model(*_args, **_kwargs):
        raise AssertionError("a /skill refusal constructed a Model")

    monkeypatch.setattr("ai.langgraph.model.Model.__init__", no_model)


def test_skill_is_declared_for_sage_and_not_for_the_watcher():
    from sage_chat.slash import SAGE_SLASH_COMMANDS, WATCHER_SLASH_COMMANDS

    assert "skill" in {command.Name for command in SAGE_SLASH_COMMANDS}
    assert "skill" not in {command.Name for command in WATCHER_SLASH_COMMANDS}


_REJECTED_NAMES = {
    "unknown": "no-such-skill",
    "case-changed": "Container-Mount",
    "quoted": f'"{SKILL_NAME}"',
    "path": f"./{SKILL_NAME}",
    "trailing-slash": f"{SKILL_NAME}/",
    "other-source": f"other/{SKILL_NAME}",
    "waiting-for-review": "waiting-skill",
    "rejected-package": "rejected-skill",
    "long": "x" * 200,
}


@pytest.mark.parametrize("case", sorted(_REJECTED_NAMES))
def test_an_unresolved_name_ends_with_one_fixed_refusal_and_no_model(skills_dir, fresh_channel, case):
    _staged(skills_dir)
    name = _REJECTED_NAMES[case]
    chat = _NoModelChat()
    asyncio.run(chat.chat(_skill_request(f"{name} Say hello.")))

    assert len(chat.terminal_emissions) == 1, chat.emissions
    content = str(chat.terminal_emissions[0]["content"])
    assert REFUSAL in content and NOT_RUN in content, content
    assert f"`{SKILL_NAME}`" in content and f"`{WINDOW_NAME}`" in content, "the refusal does not list the skills"
    assert "waiting-skill`" not in content and "rejected-skill`" not in content
    assert "x" * 65 not in content, "the refusal echoed an unbounded name"
    assert not any((e.get("metadata") or {}).get("special_type") in {"tool_use", "input_requested"}
                   for e in chat.emissions)


@pytest.mark.parametrize("argument", ["", SKILL_NAME])
def test_a_missing_name_or_request_ends_with_usage_and_no_model(skills_dir, fresh_channel, argument):
    _staged(skills_dir)
    chat = _NoModelChat()
    asyncio.run(chat.chat(_skill_request(argument)))

    assert len(chat.terminal_emissions) == 1, chat.emissions
    content = str(chat.terminal_emissions[0]["content"])
    assert USAGE in content and NOT_RUN in content, content


# --- O2: the Supervisor lanes, through the real handler, Model, graph, middleware and card path ------------------


async def _native_model(mode: str, script: list, *, goal=None) -> tuple[Model, _NativeScriptedModel, list]:
    effects: list = []
    from langchain_core.tools import tool

    @tool
    async def issue_task_and_waitfor_task_output(command: str, parameters: str, callback_display_id: int) -> str:
        """Issue one callback task and wait for its output."""
        effects.append({"command": command, "callback_display_id": callback_display_id})
        return "offline effect"

    model = Model(provider="openai", model="gpt-4o-mini", system_prompt="offline skill-command case",
                  config={"configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
                  task_id=0, agent_task_id="skill-command", mode=mode, goal=goal, operation_id=1, channel_id=1,
                  apitoken_id=0)
    sink = MagicMock()
    preparer = MythicTools(agent_task_id="offline-skill-command")
    preparer.client = object()

    async def live_command(command, callback):
        return ({"status": "available", "command": command} if callback == 5 and command in {"getprivs", "whoami"}
                else {"status": "missing", "payload_type": "apollo"})

    async def known_schema(command, callback):
        return [] if callback == 5 and command in {"getprivs", "whoami"} else None

    preparer._authenticate_live_command = live_command
    preparer._fetch_command_schema = known_schema
    sink._prepare_supervised_issue_action = preparer._prepare_supervised_issue_action
    sink.get_tools.side_effect = lambda names: (
        [issue_task_and_waitfor_task_output] if "issue_task_and_waitfor_task_output" in names else [])
    sink._recon_snapshot_cache = {("list_callbacks", "all"): [{"id": 5, "host": "WORKSTATION-5"}]}
    model.mythic_client = sink
    model._payload_names = []
    model.memory = InMemorySaver()
    fake = _NativeScriptedModel(messages=iter(list(script) + [AIMessage(content="Done.")] * 8))
    model._get_base_chat_model = lambda *a, **k: fake
    model._native_chat_explicit_hitl = True
    model.command_name = "chat"
    model._rebuild_graph()
    return model, fake, effects


def _drive(mode: str, script: list, requests: list, db: Path) -> tuple[Model, _NativeScriptedModel, list,
                                                                    _NativeDriverChat]:
    """Build the session inside the event loop (its checkpointer needs one), then run each request in order, in a
    channel database of its own (a test's control run and its pinned run are separate channels)."""
    session._CHANNEL_MARKER_DB_PATH = str(db)  # the test's monkeypatch restores the original at teardown

    async def go():
        model, fake, effects = await _native_model(mode, script)
        chat = _NativeDriverChat(model)
        try:
            for index, request in enumerate(requests):
                if index == 0:
                    bind_channel_thread_id(request, model)
                if callable(request):
                    request = request(chat)
                await chat.chat(request)
        finally:
            await session.drop_channel_session(build_chat_request("", channel_id=1, operation_id=1))
        return model, fake, effects, chat

    return asyncio.run(go())


def _activation_results(messages) -> list[ToolMessage]:
    return [m for m in messages if isinstance(m, ToolMessage) and m.name == "activate_skill"]


def _operator_inputs(messages) -> list[HumanMessage]:
    return [m for m in messages if isinstance(m, HumanMessage) and m.additional_kwargs.get("_operator_input")]


def _sage_skill_calls(messages) -> list[AIMessage]:
    return [m for m in messages if isinstance(m, AIMessage)
            and any(call.get("name") == "activate_skill" and str(call.get("id", "")).startswith("sage_route_")
                    for call in m.tool_calls or [])]


# SYNTHETIC: Mythic e59fb177 re-parses the line after `@alias` expansion (`chat_webhook.go:362-369`), so an
# expanded body reaches Sage inside the argument, inner newlines kept.
ALIAS_BODY = "Scope: the file server only.\nReport the mount points you find."

_FORMS = {
    "exact": f"{SKILL_NAME} {QUESTION}",
    "qualified": f"skills/{SKILL_NAME} {QUESTION}",
    "newline": f"{SKILL_NAME}\n{QUESTION}",
    "alias-expanded": f"{SKILL_NAME} {QUESTION}\n{ALIAS_BODY}",
}


@pytest.mark.parametrize("mode", ["conversation", "supervised"])
@pytest.mark.parametrize("form", sorted(_FORMS))
def test_sage_loads_the_skill_before_the_first_provider_call(skills_dir, monkeypatch, tmp_path, mode, form):
    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    package = _staged(skills_dir)
    model, fake, effects, chat = _drive(mode, [AIMessage(content=ANSWER)], [_skill_request(_FORMS[form], mode=mode)],
                                        tmp_path / "pinned.db")

    assert fake.inputs, "no provider call was made"
    first = fake.inputs[0]
    results = _activation_results(first)
    assert len(results) == 1 and MARKER in results[0].content, "the skill text was not in the first provider input"
    operator = _operator_inputs(first)
    assert [m.content for m in operator] == [_FORMS[form].split(None, 1)[1]], [m.content for m in operator]
    assert "/skill" not in _all_text(first), "the /skill prefix reached the model"
    calls = _sage_skill_calls(first)
    assert len(calls) == 1 and calls[0].additional_kwargs.get("_sage_generated"), "the activation was not Sage's"
    assert calls[0].tool_calls[0]["args"] == {"name": package.name}

    finished = _finished(_tool_cards(chat.emissions))
    assert len(finished) == 1, _tool_cards(chat.emissions)
    receipt = json.loads(finished[0]["result_preview"])
    assert receipt["skill"] == SKILL_NAME and receipt["digest"] == package.digest
    assert MARKER not in json.dumps(chat.emissions, default=str).replace(ANSWER, "")
    assert _cards(chat) == [] and effects == []
    assert model._request_contract.skill.name == SKILL_NAME
    assert model._request_contract.skill.digest == package.digest
    assert len(chat.terminal_emissions) == 1


@pytest.mark.parametrize("request_text", ["Hello", "What callbacks are active?"])
def test_the_greeting_and_callback_inventory_shortcuts_do_not_take_a_pinned_request(
        skills_dir, monkeypatch, tmp_path, request_text):
    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    _staged(skills_dir)
    # Control: typed plainly, the request takes its shortcut and never reaches the Supervisor with a skill.
    _control, control_fake, _, _ = _drive("conversation", [AIMessage(content="Hi.")], [
        build_chat_request(request_text, channel_id=1, operation_id=1, request_id=1, config={"mode": "conversation"})],
        tmp_path / "control.db")
    assert not any(_activation_results(inputs) for inputs in control_fake.inputs)

    _model, fake, _, _ = _drive("conversation", [AIMessage(content=ANSWER)],
                                [_skill_request(f"{SKILL_NAME} {request_text}")], tmp_path / "pinned.db")
    assert fake.inputs and _activation_results(fake.inputs[0]), "a shortcut took the pinned request"
    assert [m.content for m in _operator_inputs(fake.inputs[0])] == [request_text]


def test_a_later_plain_request_makes_no_activation(skills_dir, monkeypatch, tmp_path):
    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    _staged(skills_dir)
    later = "In one sentence, what does an HTTP 404 status code mean?"
    model, fake, _, chat = _drive("conversation", [AIMessage(content=ANSWER), AIMessage(content="Not found.")], [
        _skill_request(f"{SKILL_NAME} {QUESTION}"),
        build_chat_request(later, channel_id=1, operation_id=1, request_id=2, config={"mode": "conversation"})],
        tmp_path / "pinned.db")
    assert len(_finished(_tool_cards(chat.emissions))) == 1
    last = fake.inputs[-1]
    assert len(_sage_skill_calls(last)) == 1, "the later request made a second activation"
    assert model._request_contract.skill is None


def test_a_guarded_action_after_a_pinned_activation_raises_the_same_card_and_resume_does_not_repeat(
        skills_dir, monkeypatch, tmp_path):
    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    _staged(skills_dir)
    script = [
        _steer_call("transfer_to_Mythic_Operator", {"handoff_title": "inspect token privileges",
                                                    "handoff_instruction": ORIGINAL, **_BRIEF}, 1),
        _steer_call(OLD_ACTION["name"], OLD_ACTION["args"], 2),
        AIMessage(content="Integrity level is medium."),
    ]

    def accept(chat):
        decision = build_chat_request("", channel_id=1, operation_id=1, request_id=2, config={"mode": "supervised"})
        decision.InputResponse = _input_response("accept", _cards(chat)[0])
        return decision

    # Control: the same request typed plainly raises one card for the same exact action.
    _control, _control_fake, _, control_chat = _drive("supervised", list(script), [
        build_chat_request(ORIGINAL, channel_id=1, operation_id=1, request_id=1, config={"mode": "supervised"})],
        tmp_path / "control.db")
    [control_card] = _cards(control_chat)

    model, fake, effects, chat = _drive("supervised", list(script),
                                        [_skill_request(f"{SKILL_NAME} {ORIGINAL}", mode="supervised"), accept],
                                        tmp_path / "pinned.db")
    cards = _cards(chat)
    assert cards and cards[0]["data"]["actions"] == control_card["data"]["actions"], (cards, control_card)
    assert effects == [{"command": "getprivs", "callback_display_id": 5}], effects
    pinned = model._request_contract
    assert pinned.skill is not None and pinned.skill.name == SKILL_NAME
    assert len(_finished(_tool_cards(chat.emissions))) == 1, "the approval resume activated the skill again"
    assert all(len(_sage_skill_calls(inputs)) <= 1 for inputs in fake.inputs)


def test_the_requested_account_refusal_still_wins_over_a_pinned_request(skills_dir, monkeypatch, tmp_path):
    from tests import test_supervised_catalog_step_binding as binding
    from tests.test_requested_account_candidates import MISMATCH, NEUTRAL, _assert_refused, _replication

    _staged(skills_dir)
    prompt = MISMATCH["for"]
    original_build = binding.build_chat_request

    def as_skill(line, **kwargs):
        if kwargs.get("request_id") == 1 and line == prompt:
            return _skill_request(f"{SKILL_NAME} {line}", mode="supervised", **{
                key: kwargs[key] for key in ("channel_id", "operation_id", "request_id")})
        return original_build(line, **kwargs)

    monkeypatch.setattr(binding, "build_chat_request", as_skill)
    mt, split = binding._isolated(monkeypatch, tmp_path / "op")
    _replication(mt, "child.lab.local")
    run = asyncio.run(binding._run(mt, split, NEUTRAL, decision=None, prompt=prompt))

    _assert_refused(run, prompt)
    assert run.fake.inputs == [], "a model call ran before the refusal"
    assert _tool_cards(run.emissions) == [], "the skill was activated on a refused request"


# --- O3: goal and auto, through the real controller and _controller_llm_policy_decide ---------------------------

OBJECTIVE = "Verify the two declared checks; retain uncertainty until evidence exists."
# The top-level keys of a frontier policy request on dev 4f10ebb (this harness, hybrid policy).
_DEV_POLICY_KEYS = {
    "budgets", "candidate_set_hash", "candidates", "engagement_ledger", "normalized_state", "objective",
    "ordered_frontier_hash", "policy_version", "prior_decisions", "response_schema", "selection_contract",
    "selection_contract_hash", "semantic_candidate_ids",
}


async def _objective_run(monkeypatch, tmp_path, *, mode: str, pinned: bool):
    from tests.test_supervised_objective_native import driver

    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    monkeypatch.delenv("SAGE_AUTONOMOUS_CONTROLLER", raising=False)
    monkeypatch.delenv("SAGE_CONTROLLER_HITL", raising=False)
    effects, policy_inputs = [], []
    state = es.EngagementState(objective=OBJECTIVE, footholds=[
        es.Foothold(callback_id="7", agent="unsupported-test-agent", host="lab.test", forest="corp.test",
                    identity="corp\\operator", alive=True, integrity="high", source="offline-fixture",
                    timestamp=""),
    ])
    actions = [cap.CapabilityAction(name="offline-check", target=target, effects=[f"checked:{target}"],
                                    intent={"callback_id": "7"}) for target in ("first", "second")]
    monkeypatch.setattr(cap, "actions_from_state", lambda _state: [
        action for action in actions if action.target not in [item["target"] for item in effects]])

    def select(messages):
        request = json.loads(messages[-1].content)
        policy_inputs.append(request)
        return AIMessage(content=json.dumps({"disposition": "select",
                                             "candidate_id": request["candidates"][0]["candidate_id"],
                                             "rationale": "scripted offline selection"}))

    fake = driver.ScriptedModel(messages=iter(itertools.repeat(select)))
    goal = legacy_goal("supervised", True) if mode == "supervised" else None
    model = Model(provider="openai", model="offline-model", system_prompt="offline probe",
                  config={"configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
                  task_id=0, agent_task_id="offline-skill-objective", mode=mode, goal=goal, policy_mode="hybrid",
                  operation_id=1, channel_id=1, apitoken_id=0)
    seed_legacy_goal(mode, mode == "supervised", channel_id=1)
    model.mythic_client = MythicTools(agent_task_id="offline-skill-objective", operation_id=1, channel_id=1)
    model.mythic_client._ledger_binding = model.mythic_client._ledger_store().bind_namespace("offline-skill")
    model.mythic_client.get_tools = lambda _names: []
    model._payload_names = []
    model.memory = InMemorySaver()
    model.llm = fake
    model._get_base_chat_model = lambda *args, **kwargs: fake
    model._native_chat_explicit_hitl = True
    model.command_name = "chat"

    async def observe():
        return state

    async def refresh(*_args):
        return None

    async def effect(action, inputs):
        model.mythic_client._require_request_contract_effect("execute_capability",
                                                             {"action": action, "inputs": inputs})
        effects.append({"target": action["target"]})
        state.hops.append(es.Hop(id=str(len(effects)), technique="offline-observation", target=action["target"],
                                 effect=action["effects"][0], status="achieved",
                                 satisfied_effects=action["effects"], evidence={"source": "inert test producer"},
                                 preconditions=[], source="offline-fixture", timestamp=""))
        return json.dumps({"ok": True, "verdict": "achieved"})

    model._build_current_engagement_state = observe
    model.mythic_client._refresh_graph_facts_if_stale = refresh
    model.mythic_client.execute_capability = effect
    model._rebuild_graph()
    chat = driver.DriverChat(model)
    config = ({"mode": "supervised", "autonomous_solve": True, "policy_mode": "hybrid"} if mode == "supervised"
              else {"mode": "auto", "policy_mode": "hybrid"})
    first = (_skill_request(f"{WINDOW_NAME} {OBJECTIVE}", config=config) if pinned
             else build_chat_request(OBJECTIVE, channel_id=1, operation_id=1, request_id=1, config=config))

    def cards():
        return [item["metadata"]["input_requested"] for item in chat.emissions
                if (item.get("metadata") or {}).get("special_type") == "input_requested"]

    session.bind_channel_thread_id(first, model)
    try:
        await chat.chat(first)
        chat._used = True
        if mode == "supervised":
            for request_id in (2, 3):
                pending = cards()
                if not pending or len(pending) < request_id - 1:
                    break
                decision = build_chat_request("", channel_id=1, operation_id=1, request_id=request_id,
                                              config=config)
                decision.InputResponse = driver.input_response("accept", pending[-1])
                await chat.chat(decision)
    finally:
        await session.drop_channel_session(first)
    return SimpleNamespace(model=model, chat=chat, effects=effects, policy_inputs=policy_inputs, cards=cards())


@pytest.mark.parametrize("mode", ["supervised", "auto"])
def test_every_frontier_policy_call_of_a_pinned_request_carries_the_skill(skills_dir, monkeypatch, tmp_path, mode):
    _staged(skills_dir)
    (tmp_path / "control").mkdir()
    (tmp_path / "pinned").mkdir()
    control = asyncio.run(_objective_run(monkeypatch, tmp_path / "control", mode=mode, pinned=False))
    assert control.policy_inputs, "gate: the control request never reached the frontier policy"
    assert all("operator_skill" not in request for request in control.policy_inputs)
    assert {key for request in control.policy_inputs for key in request} == _DEV_POLICY_KEYS

    run = asyncio.run(_objective_run(monkeypatch, tmp_path / "pinned", mode=mode, pinned=True))
    assert len(run.policy_inputs) == len(control.policy_inputs), "gate: the pinned request took another path"
    for request in run.policy_inputs:
        skill = str(request.get("operator_skill") or "")
        assert WINDOW_MARKER in skill and f"[Sage skill `{WINDOW_NAME}`" in skill, request.keys()
        assert request["objective"] == OBJECTIVE
    assert {key for request in run.policy_inputs for key in request} == (
        {key for request in control.policy_inputs for key in request} | {"operator_skill"})
    finished = _finished(_tool_cards(run.chat.emissions))
    assert len(finished) == 1, _tool_cards(run.chat.emissions)
    assert json.loads(finished[0]["result_preview"])["skill"] == WINDOW_NAME
    assert WINDOW_MARKER not in json.dumps(run.chat.emissions, default=str)
    assert run.effects == control.effects


RECONCILIATION_FAILED = "Request lifecycle reconciliation failed"


@pytest.mark.parametrize("mode", ["supervised", "auto"])
def test_a_pinned_goal_or_auto_request_ends_with_its_request_lifecycle_reconciled(
        skills_dir, monkeypatch, tmp_path, mode):
    """Live attempt 1 (2026-12-12, goal cell, request 27) ended "Request lifecycle reconciliation failed: tool:…:
    tool started count=0": the controller's receipt card was recorded as finished with no start. Through the real
    chat handler, controller and request event ledger, a pinned request ends as cleanly as the same request typed
    plainly, and its receipt card has one start and one finish."""
    _staged(skills_dir)
    (tmp_path / "control").mkdir()
    (tmp_path / "pinned").mkdir()
    control = asyncio.run(_objective_run(monkeypatch, tmp_path / "control", mode=mode, pinned=False))
    assert control.policy_inputs, "gate: the control request never reached the frontier policy"
    assert RECONCILIATION_FAILED not in json.dumps(control.chat.emissions, default=str), "gate: the control fails"

    run = asyncio.run(_objective_run(monkeypatch, tmp_path / "pinned", mode=mode, pinned=True))
    assert run.policy_inputs, "gate: the pinned request never reached the frontier policy"
    assert RECONCILIATION_FAILED not in json.dumps(run.chat.emissions, default=str)
    statuses = [card.get("status") for card in _tool_cards(run.chat.emissions)]
    assert statuses.count("completed") == 1 and statuses[0] != "completed", statuses


# --- O4: identity -------------------------------------------------------------------------------------------------


_UNPINNED_DIGEST = "5fa6288b8933adef2d5c2595659b2d001c03433d25285f38f7da0ebd1dd3c3cc"  # dev 4f10ebb


def _contract(**extra):
    return build_request_contract(request_id="chat:1:request:1", channel_id="1", operation_id="1",
                                  mode="supervised", **extra)


def test_a_contract_without_skill_keeps_its_payload_and_digest():
    contract = _contract()
    assert "skill" not in contract.to_payload()
    assert contract.digest == _UNPINNED_DIGEST


def test_the_pin_is_part_of_the_contract_and_survives_its_transitions():
    from ai.langgraph.request_contract import RequestContract, SkillPin

    pin = SkillPin(name=SKILL_NAME, source="skills", digest="sha256:" + "a" * 64)
    contract = _contract(skill=pin)
    assert contract.skill == pin and contract.to_payload()["skill"] == {
        "name": SKILL_NAME, "source": "skills", "digest": "sha256:" + "a" * 64}
    assert contract.digest != _contract().digest
    restored = RequestContract.from_payload(json.loads(json.dumps(contract.to_payload())))
    assert restored == contract and restored.digest == contract.digest
    narrowed = replace(contract, prohibited_actions=(ActionSelector(name="issue_task_and_waitfor_task_output"),))
    assert narrowed.skill == pin
    assert contract.amend().skill == pin
    other = _contract(skill=replace(pin, digest="sha256:" + "b" * 64))
    assert other.digest != contract.digest
    with pytest.raises(ValueError):
        RequestContract.from_payload({**contract.to_payload(), "skill": {"name": SKILL_NAME}})


def _recovery_case(monkeypatch, tmp_path, channel_id: int, *, tamper: bool):
    from ai.langgraph import controller_recovery as recovery
    from ai.langgraph.request_contract import SkillPin
    from sage_chat.config import build_model_kwargs
    from tests.goal_lanes import bind_current_lifetime
    from tests.test_sage_chat_scaffold import _DriverChat, _FakeModel, _run

    class FixedStore(recovery.ControllerRecoveryStore):
        def __init__(self, operation_id, channel_id):
            super().__init__(operation_id, channel_id, db_path=str(tmp_path / "sage.db"))

    class RecoveryModel(_FakeModel):
        def __init__(self, request, kwargs, signature):
            super().__init__(stream=(), return_value="resumed")
            self.provider, self.model, self.mode = kwargs["provider"], kwargs["model"], "auto"
            self.policy_mode = kwargs["policy_mode"]
            self.operation_id, self.channel_id, self.apitoken_id = (request.OperationID, request.ChannelID,
                                                                    request.APITokenID)
            self._chat_request_config_signature = signature
            self.mythic_client = SimpleNamespace(_eng_key=lambda: "engagement:fixture")

        async def resume_autonomous_controller(self):
            return await self.invoke(self._controller_resume_state["objective"], is_interactive=False)

    monkeypatch.setenv("SAGE_AUTO_CONTROLLER_RECOVERY", "1")
    monkeypatch.setenv("SAGE_EVAL_UNBOUNDED_ARM", "1")
    monkeypatch.setattr(recovery, "ControllerRecoveryStore", FixedStore)

    async def prior_channel(_request):
        return False

    monkeypatch.setattr(service, "claim_channel_marker", prior_channel)
    original = build_chat_request("original objective", channel_id=channel_id, request_id=71, config={"mode": "auto"})
    kwargs = build_model_kwargs(original)
    signature = service._model_config_signature(kwargs, service.build_bloodhound_env(original))
    model = RecoveryModel(original, kwargs, signature)
    pin = SkillPin(name=SKILL_NAME, source="skills", digest="sha256:" + "c" * 64)
    contract = service._build_request_contract(original, model, has_input_response=False, skill=pin)
    binding = recovery.binding_for_model(model, contract)
    if tamper:
        # The saved payload no longer reproduces the digest the run was bound to.
        payload = dict(binding["request_contract_payload"])
        payload["skill"] = {**payload["skill"], "digest": "sha256:" + "d" * 64}
        binding = {**binding, "request_contract_payload": payload}
    saved = {"original_request_id": contract.request_id, "objective": original.Prompt, "binding": binding,
             "request_contract_digest": contract.digest}
    bind_current_lifetime(original.OperationID, original.ChannelID)
    store = FixedStore(original.OperationID, original.ChannelID)
    store.acquire()
    store.write(binding, "clean", saved)
    store.release()
    chat = _DriverChat(model)
    _run(chat.chat(build_chat_request("SAGE_RESUME_CONTROLLER 71", channel_id=channel_id, request_id=72,
                                      config={"mode": "auto"})))
    return model, chat, contract


def test_controller_recovery_keeps_the_pin_under_the_same_digest(monkeypatch, tmp_path):
    model, chat, contract = _recovery_case(monkeypatch, tmp_path, 90690, tamper=False)
    assert chat.terminal_emissions[-1]["content"] == "resumed", chat.terminal_emissions
    assert model.installed_request_contracts[-1].digest == contract.digest
    assert model.installed_request_contracts[-1].skill == contract.skill


def test_controller_recovery_refuses_a_changed_pinned_digest(monkeypatch, tmp_path):
    model, chat, _contract_ = _recovery_case(monkeypatch, tmp_path, 90691, tamper=True)
    assert model.invoked_with is None
    assert "binding changed" in chat.terminal_emissions[-1]["content"]


# --- O5: authority ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode, autonomous_solve", [("conversation", False), ("supervised", False),
                                                    ("supervised", True), ("auto", True)])
def test_a_pin_binds_the_same_tools_in_every_lane(skills_dir, monkeypatch, mode, autonomous_solve):
    from ai.langgraph import model as model_module
    from ai.langgraph.request_contract import SkillPin
    from tests.test_agent_skills import _build

    package = _staged(skills_dir)

    def bound(skill):
        original = model_module.create_agent
        captured: dict[str, list[str]] = {}

        def capture(*args, **kwargs):
            names = [getattr(tool, "name", None) for tool in kwargs.get("tools") or []]
            for middleware in kwargs.get("middleware") or []:
                names += [getattr(tool, "name", None) for tool in getattr(middleware, "tools", None) or []]
            captured[kwargs["name"]] = sorted(str(name) for name in names)
            return original(*args, **kwargs)

        monkeypatch.setattr(model_module, "create_agent", capture)
        model, _fake, _emitter = _build(monkeypatch, [AIMessage(content="ok")], mode=mode)
        contract = build_request_contract(request_id="chat:1:request:1", channel_id="1", operation_id="1",
                                          mode=mode, goal=legacy_goal(mode, autonomous_solve), skill=skill)

        async def build():
            model.install_request_contract(contract)
            model._refresh_graph_for_turn(force=True)

        asyncio.run(build())
        monkeypatch.setattr(model_module, "create_agent", original)
        return captured

    pin = SkillPin(name=package.name, source=package.source, digest=package.digest)
    assert bound(pin) == bound(None)


# --- O6: a Sage-made activation followed by a provider call, on both OpenAI wire formats --------------------------


@pytest.mark.parametrize("route", ["responses", "gateway-chat-completions"])
def test_a_sage_made_activation_then_a_provider_call_is_sent_whole(skills_dir, route):
    """Recorded history (the Chat Completions battery row's system prompt and first operator request), then Sage's
    own activation call and its real result (SYNTHETIC: no live `/skill` run is recorded yet), sent through Sage's
    sanitizer and the real provider adapters. The call, its result and their pairing reach the provider unchanged."""
    from langchain_core.tools import tool

    from ai.langgraph import skill_activation as sa
    from ai.langgraph.model import _route_call_id, _route_message, _sanitize_model_messages
    from tests.test_openai_provider_split import GATEWAY, KEY, OPENAI_HOST, Capture, _factory_a, _recorded_history

    package = _staged(skills_dir)
    catalog = sp.load_session_catalog()
    history, _call_id = _recorded_history()
    call_id = _route_call_id("chat:4:request:13", "skill")
    call = _route_message("activate_skill", {"name": package.name}, call_id, "skill", source="skill_command")
    text, _receipt = sa.activate(catalog, package.name)
    result = ToolMessage(content=text, tool_call_id=call_id, name="activate_skill")
    model_name = "gpt-5.6-sol" if route == "responses" else "recorded-gateway-model"
    messages, _changed = _sanitize_model_messages([history[0], history[1], call, result],
                                                  configured_model=model_name)

    @tool
    def activate_skill(name: str) -> str:
        """Load one operator-provided skill."""
        return ""

    config = ({"provider": "openai", "model": model_name, "API_KEY": KEY, "SAGE_REASONING_EFFORT": "low"}
              if route == "responses" else
              {"provider": "litellm", "model": model_name, "API_ENDPOINT": GATEWAY, "API_KEY": KEY})
    capture = Capture()
    llm = _factory_a(config, None, "default")
    capture.attach(llm, "default")
    llm.bind_tools([activate_skill]).invoke(messages)

    ((url, body),) = capture.requests
    if route == "responses":
        assert url.host == OPENAI_HOST and url.path == "/v1/responses"
        items = body["input"]
        calls = [item for item in items if item.get("type") == "function_call"]
        outputs = [item for item in items if item.get("type") == "function_call_output"]
        assert [(c["call_id"], c["name"], json.loads(c["arguments"])) for c in calls] == [
            (call_id, "activate_skill", {"name": package.name})]
        assert [(o["call_id"], o["output"]) for o in outputs] == [(call_id, text)]
        assert items.index(calls[0]) < items.index(outputs[0])
    else:
        assert url.path == "/chat/completions"
        roles = [(m["role"], m.get("tool_call_id") or [c["id"] for c in m.get("tool_calls") or []] or None)
                 for m in body["messages"]]
        assert roles == [("system", None), ("user", None), ("assistant", [call_id]), ("tool", call_id)]
        assert body["messages"][3]["content"] == text
    assert MARKER in json.dumps(body) and "_sage_generated" not in json.dumps(body)
