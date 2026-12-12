"""Every surface the Supervisor and its workers see names only what the worker can run in the request's mode.

The Supervisor's hand-offs, their `allowed_tools` / `allowed_capabilities` choices and descriptions, its system
prompt, and each worker's own prompt are checked against the tools each worker is actually bound on the provider
wire, in every mode: conversation, conversation + goal, supervised, supervised + goal and auto.

These tests drive the real graph through the harness of `tests/test_conversation_tool_surface.py`: real tool
registration, the agents `_rebuild_graph` builds with their full middleware, and the real `ChatOpenAI` client whose
HTTP transport records each request body. Only external I/O is inert. The MCP registry holds the BloodHound MCP
server's thirteen tool names and the policy is the shipped `mcp_tool_policy.json`. Assertions read the request body
the provider would receive.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from ai.langgraph import handoff_brief as hb
from ai.langgraph import mcp_tool_policy
from ai.langgraph import model as mm
from ai.langgraph.mythic_tools import CONTROL_PLANE_STAGING_TOOLS, GUARDED_TOOLS
from ai.langgraph.prompt_loader import MIDDLEWARE_PROVIDED_TOOLS, get_prompt_tools
from tests.test_conversation_tool_surface import (  # noqa: F401  (harness is a fixture)
    _bloodhound_tools, _model, _name, _names, _run, harness,
)

BLOODHOUND_ALL = (
    "domain_info", "user_info", "group_info", "computer_info", "ou_info", "gpo_info", "graph_analysis",
    "adcs_info", "cypher_query", "data_quality", "custom_nodes", "asset_groups", "file_upload",
)
LANES = (
    ("conversation", False), ("conversation", True), ("supervised", False), ("supervised", True), ("auto", False),
)
LANE_IDS = ["conversation", "conversation+goal", "supervised", "supervised+goal", "auto"]
WORKER_PROMPTS = {
    "Generalist": "generalist", "Mythic_Operator": "mythic_operator", "Mythic_Payload": "mythic_payload",
    "BloodHound": "bloodhound", "MCP_Manager": "mcp_manager", "Sandbox": "sandbox", "Ghostwriter": "ghostwriter",
}
CHANNELS = {
    "Generalist": "generalist_messages", "Mythic_Operator": "mythic_operator_messages",
    "Mythic_Payload": "mythic_payload_messages", "BloodHound": "bloodhound_messages",
    "MCP_Manager": "mcp_manager_messages", "Sandbox": "sandbox_messages", "Ghostwriter": "ghostwriter_messages",
}
HANDBACKS = {"summarize_and_handback", "handback_to_supervisor"}
SCOPE_FIELDS = ("allowed_tools", "allowed_capabilities", "candidate_ref", "proof_host")
# Fields that only a catalog procedure uses; `allowed_capabilities` may still carry `control_plane` for a target-facing
# worker without `execute_capability` (a read-only step), but never a procedure.
PROCEDURE_FIELDS = ("candidate_ref", "proof_host")


def _known_names() -> set[str]:
    """Every tool name Sage knows of: each prompt's declared tools, the BloodHound MCP server's, and both
    execution classifications. Read from their sources, not from the projection under test."""
    known = set(GUARDED_TOOLS) | set(CONTROL_PLANE_STAGING_TOOLS) | set(BLOODHOUND_ALL)
    for prompt in (*WORKER_PROMPTS.values(), "supervisor"):
        known |= set(get_prompt_tools(prompt))
    return known


def _named(text: str, names: set[str]) -> set[str]:
    return {name for name in names if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text)}


def _system_text(body: dict[str, Any]) -> str:
    parts = []
    for message in body.get("messages", []):
        if message.get("role") not in ("system", "developer"):
            continue
        content = message.get("content")
        if isinstance(content, list):
            parts.extend(str(block.get("text") or "") for block in content if isinstance(block, dict))
        else:
            parts.append(str(content or ""))
    return "\n".join(parts)


def _block(text: str, heading: str | None) -> str:
    """The generated mode block that starts at `heading`, up to the next blank line; "" when absent."""
    if not heading or heading not in text:
        return ""
    return text[text.index(heading):].split("\n\n", 1)[0]


async def _surface(harness, mode: str, goal: bool) -> tuple[Any, dict[str, dict[str, Any]]]:
    """Each agent's first provider request in this mode. Workers are invoked with their channel's seeded system
    prompt, as `_wrap_create_agent` sends them, so their system text is what the provider receives."""
    model = await _model(harness, mode, goal)
    surface: dict[str, dict[str, Any]] = {}
    for name, (agent, _kwargs) in list(harness.agents.items()):
        harness.wire.requests.clear()
        harness.wire.replies.clear()
        messages: list[Any] = []
        seeded = (model.state.get(CHANNELS.get(name, ""), None) or [None])[0]
        if isinstance(seeded, SystemMessage):
            messages.append(seeded)
        messages.append(HumanMessage(content="Which tools can you use here?"))
        await asyncio.wait_for(agent.ainvoke({"messages": messages}), 30)
        body = harness.wire.requests[0]
        surface[name] = {"tools": list(body.get("tools") or []), "system": _system_text(body)}
    return model, surface


@pytest.fixture
def full_registry(harness, monkeypatch):
    monkeypatch.setattr(mcp_tool_policy, "_loaded_policy",
                        json.loads((Path(__file__).resolve().parents[1] / "mcp_tool_policy.json").read_text()))
    harness.registry["BloodHound"] = _bloodhound_tools(BLOODHOUND_ALL)
    return harness


def _handoffs(surface: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {_name(tool).removeprefix("transfer_to_"): tool["function"]
            for tool in surface["Supervisor"]["tools"] if _name(tool).startswith("transfer_to_")}


def _enum(function: dict[str, Any], field: str) -> list[str] | None:
    prop = function.get("parameters", {}).get("properties", {}).get(field)
    if prop is None:
        return None
    for option in prop.get("anyOf", [prop]):
        items = option.get("items") if isinstance(option, dict) else None
        if isinstance(items, dict) and "enum" in items:
            return list(items["enum"])
        if isinstance(items, dict) and "const" in items:  # a one-choice Literal serialises as const
            return [items["const"]]
    return []


def _violations(surface: dict[str, dict[str, Any]]) -> list[str]:
    known = _known_names()
    wire = {name: set(_names(entry["tools"])) for name, entry in surface.items()}
    handoffs = _handoffs(surface)
    found: list[str] = []
    reachable = set(wire["Supervisor"])
    for worker in handoffs:
        reachable |= wire.get(worker, set())

    for worker, function in handoffs.items():
        if worker not in wire:
            found.append(f"transfer_to_{worker}: no such worker")
            continue
        guarded = wire[worker] & GUARDED_TOOLS
        tools = _enum(function, "allowed_tools")
        if tools is not None and not set(tools) <= guarded:
            found.append(f"transfer_to_{worker}.allowed_tools offers {sorted(set(tools) - guarded)}, unbound")
        capabilities = _enum(function, "allowed_capabilities")
        if capabilities is not None:
            procedures = sorted(set(capabilities) - {hb.CONTROL_PLANE})
            if procedures and "execute_capability" not in wire[worker]:
                found.append(f"transfer_to_{worker}.allowed_capabilities offers procedures without execute_capability")
            if hb.CONTROL_PLANE in capabilities and worker not in hb.TARGET_FACING_WORKERS:
                found.append(f"transfer_to_{worker}.allowed_capabilities offers control_plane to a worker that "
                             "tasks no callback")
        if not guarded:
            present = [field for field in SCOPE_FIELDS if field in function.get("parameters", {}).get("properties", {})]
            if present:
                found.append(f"transfer_to_{worker} carries scope fields {present} but can run no guarded tool")
        elif "execute_capability" not in wire[worker]:
            present = [field for field in PROCEDURE_FIELDS
                       if field in function.get("parameters", {}).get("properties", {})]
            if present:
                found.append(f"transfer_to_{worker} carries procedure fields {present} without execute_capability")
        # activate_skill is registered by the skill middleware only while an operator skill is admitted; with none
        # (as here) the worker has no such tool by design, so it is not one of the tools this check expects to run.
        declared = set(get_prompt_tools(WORKER_PROMPTS[worker])) - HANDBACKS - MIDDLEWARE_PROVIDED_TOOLS
        if declared and not (declared & wire[worker]):
            found.append(f"transfer_to_{worker} offered but {worker} runs none of its declared tools here")
        if worker == "BloodHound":
            reads = wire[worker] & set(BLOODHOUND_ALL)
            missing = reads - _named(function.get("description", ""), reads)
            if missing:
                found.append(f"transfer_to_BloodHound description omits its reads {sorted(missing)}")
        if worker == "MCP_Manager":
            admitted = wire[worker] - HANDBACKS
            description = function.get("description", "")
            if admitted - _named(description, admitted):
                found.append("transfer_to_MCP_Manager description omits its admitted tools")
            no_tools = getattr(mm, "_MCP_MANAGER_NO_TOOLS_TEXT", None)
            if not admitted and (not no_tools or no_tools not in description):
                found.append("transfer_to_MCP_Manager offers third-party tools it does not have")

    supervisor_text = surface["Supervisor"]["system"] + "\n" + json.dumps(list(handoffs.values()))
    removed = _named(_block(surface["Supervisor"]["system"], getattr(mm, "_MODE_LIMITS_HEADING", None)), known)
    unbound = _named(supervisor_text, known) - reachable - removed
    if unbound:
        found.append(f"Supervisor prompt or hand-offs name {sorted(unbound)}, which no offered worker runs here")

    for worker, entry in surface.items():
        # A worker the Supervisor does not offer never receives its prompt in this mode.
        if worker not in handoffs or worker not in WORKER_PROMPTS:
            continue
        declared = set(get_prompt_tools(WORKER_PROMPTS[worker]))
        note = _named(_block(entry["system"], getattr(mm, "_WORKER_MODE_NOTE_HEADING", None)), known)
        claimed = _named(entry["system"], declared) - wire[worker] - note
        if claimed:
            found.append(f"{worker} prompt names its tools {sorted(claimed)}, unbound here and not in its mode note")
    return found


@pytest.mark.parametrize("mode,goal", LANES, ids=LANE_IDS)
def test_every_surface_names_only_what_its_worker_can_run(full_registry, mode, goal):
    _model_obj, surface = _run(lambda: _surface(full_registry, mode, goal))
    assert _violations(surface) == []


@pytest.mark.parametrize("mode,goal", LANES, ids=LANE_IDS)
def test_mode_menu_equals_the_wire(full_registry, mode, goal):
    model, surface = _run(lambda: _surface(full_registry, mode, goal))
    menus = {name: list(model._worker_mode_menu(name)) for name in surface if name != "Supervisor"}
    assert menus == {name: _names(entry["tools"]) for name, entry in surface.items() if name != "Supervisor"}


def test_a_scope_removed_tool_is_neither_offered_nor_admitted(full_registry):
    async def scenario():
        model = await _model(full_registry, "supervised", False)
        model.mythic_client.disabled_tools = {"create_payload", "add_credential"}
        model._rebuild_graph()
        _again, surface = await _surface_of(full_registry, model)
        return model, surface

    model, surface = _run(scenario)
    handoffs = _handoffs(surface)
    assert _enum(handoffs["Mythic_Payload"], "allowed_tools") == ["delete_payload"]
    assert "add_credential" not in _enum(handoffs["Mythic_Operator"], "allowed_tools")
    errors = model._check_handoff_brief("Mythic_Payload", hb.HandoffBrief(allowed_tools=("create_payload",)),
                                        "Build the payload.")
    assert errors and any("create_payload is not a guarded tool of Mythic_Payload" in e for e in errors[0])


async def _surface_of(harness, model) -> tuple[Any, dict[str, dict[str, Any]]]:
    """The surface of an already built model (no rebuild)."""
    surface: dict[str, dict[str, Any]] = {}
    for name, (agent, _kwargs) in list(harness.agents.items()):
        harness.wire.requests.clear()
        harness.wire.replies.clear()
        await asyncio.wait_for(agent.ainvoke({"messages": [HumanMessage(content="Which tools?")]}), 30)
        body = harness.wire.requests[0]
        surface[name] = {"tools": list(body.get("tools") or []), "system": _system_text(body)}
    return model, surface


def test_a_payload_step_cannot_name_a_catalog_procedure(full_registry):
    model, surface = _run(lambda: _surface(full_registry, "supervised", False))
    payload = _handoffs(surface)["Mythic_Payload"]["parameters"]["properties"]
    assert not set(PROCEDURE_FIELDS) & set(payload)
    assert "allowed_tools" in payload
    errors = model._check_handoff_brief(
        "Mythic_Payload", hb.HandoffBrief(allowed_capabilities=("dcsync-krbtgt",)), "Run DCSync.")
    assert errors and any("execute_capability" in e and "Mythic_Payload" in e for e in errors[0]), errors
    # The Operator, which holds execute_capability, keeps its procedure fields unchanged.
    operator = _handoffs(surface)["Mythic_Operator"]["parameters"]["properties"]
    assert set(PROCEDURE_FIELDS) <= set(operator)


# --- Conversation backstop and repeat refusal, through native chat ----------------------------------------------
# The six recorded transfer_to_Mythic_Payload calls of a Conversation payload build request (battery row
# conversation_build_briefs.json), sent as the Supervisor's tool calls in the real graph through the native chat
# handler. The model is scripted: this proves what Sage does given those calls, not what a live model sends.

BUILD = json.loads((Path(__file__).resolve().parent / "fixtures" / "model_input_boundaries"
                    / "conversation_build_briefs.json").read_text())
BUILD_IDS = [call["id"] for call in BUILD["calls"]]


def _native_bounds():
    from tests import test_step_bounds  # the native chat harness (scripted model, inert Mythic)
    return test_step_bounds


def _payload_call(args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "transfer_to_Mythic_Payload", "args": dict(args),
                                              "id": call_id, "type": "tool_call"}])


def _drive(monkeypatch, script: list, mode: str) -> Any:
    native = _native_bounds()
    monkeypatch.setattr(native, "ORIGINAL", BUILD["operator_input"])
    asyncio.run(native._native(script, "", mode=mode))
    return native._native.last


def _payload_steps(run: Any) -> list:
    return [m for m in run.values.get("mythic_payload_messages", [])
            if isinstance(m, HumanMessage) and m.additional_kwargs.get("_delegated_to") == "Mythic_Payload"]


def _payload_calls(run: Any) -> list[str]:
    return [call["name"] for m in run.values.get("mythic_payload_messages", []) if isinstance(m, AIMessage)
            for call in m.tool_calls]


def _final(run: Any) -> AIMessage:
    return [m for m in run.values["supervisor_messages"] if m.additional_kwargs.get("_is_final_report")][-1]


@pytest.mark.parametrize("call", BUILD["calls"], ids=BUILD_IDS)
def test_a_recorded_build_call_in_conversation_opens_no_step_and_ends_needing_supervised(monkeypatch, call):
    run = _drive(monkeypatch, [_payload_call(call["arguments"], "b1"), AIMessage(content="unused")], "conversation")

    assert _payload_steps(run) == [] and _payload_calls(run) == [] and run.cards == []
    final = _final(run)
    assert "Supervised" in str(final.content) and "create_payload" in str(final.content)
    assert final.additional_kwargs["_turn_outcome"] == mm._TURN_OUTCOME_BLOCKED
    [event] = run.model._request_event_ledger.actual_events(kind="brief")
    assert (event.phase, json.loads(dict(event.metadata)["mode_refused"])) == ("rejected", ["create_payload"])


@pytest.mark.parametrize("call", BUILD["calls"], ids=BUILD_IDS)
def test_the_same_call_in_supervised_is_admitted_as_before(monkeypatch, call):
    script = [_payload_call(call["arguments"], "b1"), AIMessage(content="Not built yet."),
              *[AIMessage(content="Final.") for _ in range(3)]]
    run = _drive(monkeypatch, script, "supervised")

    assert len(_payload_steps(run)) == 1
    [event] = run.model._request_event_ledger.actual_events(kind="brief")
    assert event.phase == "accepted" and json.loads(dict(event.metadata)["brief"])["allowed_tools"] == ["create_payload"]


def _read_call(call: dict[str, Any], call_id: str) -> AIMessage:
    """A recorded call as a Conversation Supervisor can send it: the offered schema has no scope fields."""
    return _payload_call({key: value for key, value in call["arguments"].items() if key not in SCOPE_FIELDS},
                         call_id)


def test_a_conversation_step_re_sent_after_it_answered_is_refused_then_ends_the_request(monkeypatch):
    calls = BUILD["calls"]
    first, second = "Building needs Supervised mode.", "Building still needs Supervised mode."
    script = [_read_call(calls[0], "c1"), AIMessage(content=first), _read_call(calls[1], "c2"),
              _read_call(calls[2], "c3"), AIMessage(content=second), _read_call(calls[3], "c4"),
              _read_call(calls[4], "c5"), AIMessage(content="unused")]
    run = _drive(monkeypatch, script, "conversation")

    # Titles 1 and 2 are casefold-equal: 2 is refused with 1's answer. Title 3 is new and runs; 4 is refused with its
    # answer, and 5, the second refusal in a row, ends the request with that answer.
    assert len(_payload_steps(run)) == 2
    # What each hand-off returned, as the Supervisor's next model input and the final state carry it.
    returned = {m.tool_call_id: str(m.content) for messages in [*run.model._get_base_chat_model().inputs,
                                                                run.values.get("supervisor_messages", [])]
                for m in messages if isinstance(m, ToolMessage)}
    assert "not dispatched" in returned["c2"] and first in returned["c2"]
    assert "not dispatched" in returned["c4"] and second in returned["c4"]
    assert "already answered" in returned["c5"]
    assert str(_final(run).content) == second


def test_two_differently_titled_conversation_reads_both_run(monkeypatch):
    calls = BUILD["calls"]
    script = [_read_call(calls[0], "c1"), AIMessage(content="Payload types: one."),
              _read_call(calls[2], "c2"), AIMessage(content="C2 profiles: one."),
              AIMessage(content="Final."), AIMessage(content="Final.")]
    run = _drive(monkeypatch, script, "conversation")

    assert len(_payload_steps(run)) == 2


# --- Supervised and auto keep their surfaces, except the named changes -----------------------------------------

SNAPSHOT = json.loads((Path(__file__).resolve().parent / "fixtures" / "mode_aware_surface_bf5ce3d.json").read_text())
PROCEDURE_ONLY = ("allowed_capabilities", "candidate_ref", "proof_host")


def _digest(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"),
                                                           ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _without(tool: dict[str, Any], *, props: tuple[str, ...] = (), description: bool = False) -> dict[str, Any]:
    tool = copy.deepcopy(tool)
    if description:
        tool["function"].pop("description", None)
    parameters = tool["function"].get("parameters", {})
    for name in props:
        parameters.get("properties", {}).pop(name, None)
    if "required" in parameters:
        parameters["required"] = [name for name in parameters["required"] if name not in props]
    return tool


@pytest.mark.parametrize("lane", list(SNAPSHOT["surfaces"]))
def test_supervised_and_auto_surfaces_equal_bf5ce3d_except_the_named_changes(full_registry, lane):
    mode, goal = {"supervised": ("supervised", False), "supervised+goal": ("supervised", True),
                  "auto": ("auto", False)}[lane]
    _model_, surface = _run(lambda: _surface(full_registry, mode, goal))
    expected = SNAPSHOT["surfaces"][lane]
    assert sorted(surface) == sorted(expected)
    for agent, entry in surface.items():
        system = entry["system"]
        if agent == "Supervisor":
            for old, new in SNAPSHOT["supervisor_line_changes"]:
                assert new in system, new
                system = system.replace(new, old)
        assert _digest(system) == expected[agent]["system"], (agent, "system")
        assert [_name(tool) for tool in entry["tools"]] == [name for name, _ in expected[agent]["tools"]], agent
        for tool, (name, digest) in zip(entry["tools"], expected[agent]["tools"]):
            if agent == "Supervisor" and name == "transfer_to_Mythic_Payload" and lane in SNAPSHOT[
                    "payload_handoff_without_scope"]:
                properties = tool["function"]["parameters"]["properties"]
                assert not set(PROCEDURE_ONLY) & set(properties)
                assert _enum(tool["function"], "allowed_tools") == ["create_payload", "delete_payload"]
                assert _digest(_without(tool, props=("allowed_tools",))) == SNAPSHOT["payload_handoff_without_scope"][
                    lane]
            elif agent == "Supervisor" and name in SNAPSHOT["handoffs_without_description"].get(lane, {}):
                assert _digest(_without(tool, description=True)) == SNAPSHOT["handoffs_without_description"][lane][
                    name], name
            else:
                assert _digest(tool) == digest, (agent, name)
