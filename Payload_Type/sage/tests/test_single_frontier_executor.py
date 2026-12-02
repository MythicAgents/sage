"""One frontier executor: the controller. The legacy Autonomous_Executor route and its rollback flags are gone.

Auto and supervised + Autonomous Solve in native chat run the controller, whatever `SAGE_AUTONOMOUS_CONTROLLER` or
`SAGE_CONTROLLER_HITL` say; an off value only logs a warning. The built graph has no `Autonomous_Executor` node, and a
worker handback can name only a node of the built graph as its next owner, while `Autonomous_Executor` stays a recorded
owner label for old records and the controller's collection projection.

Fixtures run the real graph build, dispatch gate, handback tool, handoff-admission check, Supervisor-built handoff
tool and MythicTools effect sink. The handback rows replay recorded model outputs
(`fixtures/model_input_boundaries/handback_next_owners.json`); engagement facts, callbacks and domains are synthetic.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai" / "langgraph"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Imported before the model, in the order its own module uses, so the executor helpers bind the same module copies.
from test_capability_input_resolution import CASES, _client, _issued  # noqa: E402
from test_engagement_wiring import _split_issue  # noqa: E402

from ai.langgraph import model as model_module  # noqa: E402
from ai.langgraph import worker_outcome  # noqa: E402
from ai.langgraph.request_contract import build_request_contract  # noqa: E402
from ai.langgraph.turn_authority import TurnAuthority, authority_from_request_contract  # noqa: E402
from tests.goal_lanes import EACH_PROMPT_GOAL, legacy_goal  # noqa: E402

FIXTURE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "model_input_boundaries" / "handback_next_owners.json").read_text()
)
RETIRED_FLAGS = ("SAGE_AUTONOMOUS_CONTROLLER", "SAGE_CONTROLLER_HITL")


def _hermetic_model(**kwargs) -> model_module.Model:
    """A real Model with an unreachable provider and a Mythic client the build must not call (as test_graph_builds)."""
    model = model_module.Model(
        provider="openai", model="gpt-4o-mini", system_prompt="single frontier executor",
        config={"configurable": {"api_key": "sk-not-a-real-key", "API_ENDPOINT": "http://127.0.0.1:9/v1"}},
        task_id=0, agent_task_id="single-frontier-executor", **kwargs,
    )
    mythic = MagicMock()
    mythic.get_payload_names = AsyncMock(return_value=[])
    model.mythic_client = mythic
    model._payload_names = []
    return model


def _install_lane(model, *, mode: str, autonomous_solve: bool, command_name: str = "") -> None:
    model.mode = mode
    model._request_goal = EACH_PROMPT_GOAL if (autonomous_solve) else None
    if command_name:
        model.command_name = command_name
    model._request_contract = build_request_contract(
        request_id="r1", channel_id="c1", operation_id="o1", mode=mode, goal=legacy_goal(mode, autonomous_solve),
    )
    model._turn_authority = authority_from_request_contract(model._request_contract)


def _gate_model(*, mode: str, autonomous_solve: bool, command_name: str = ""):
    model = object.__new__(model_module.Model)
    _install_lane(model, mode=mode, autonomous_solve=autonomous_solve, command_name=command_name)
    return model


# --- T1: no legacy executor node in any built graph ----------------------------------------------------------------


@pytest.mark.parametrize("kwargs", [
    {"mode": "conversation"},
    {"mode": "supervised"},
    {"mode": "supervised", "goal": EACH_PROMPT_GOAL},
    {"mode": "auto"},
], ids=["conversation", "supervised", "supervised_autonomous_solve", "auto"])
def test_no_built_graph_has_the_legacy_executor_node(kwargs):
    async def build():
        model = _hermetic_model(**kwargs)
        model._rebuild_graph()
        return model.graph

    nodes = set(asyncio.run(build()).nodes)
    assert {"Supervisor", "Mythic_Operator", "BloodHound"} <= nodes
    assert "Autonomous_Executor" not in nodes


# --- T2: no environment flag selects a second executor -------------------------------------------------------------

DISPATCH = [
    # (mode, autonomous_solve, command_name, controller owns the turn)
    ("auto", False, "", True),
    ("supervised", True, "chat", True),
    ("supervised", True, "", False),  # headless supervised + Autonomous Solve: deferred to #266, Supervisor graph
    ("supervised", False, "chat", False),
    ("conversation", False, "chat", False),
]


@pytest.mark.parametrize("off", ["0", "false", "off"])
@pytest.mark.parametrize("mode,autonomous_solve,command_name,expected", DISPATCH)
def test_retired_flags_never_select_another_executor(monkeypatch, off, mode, autonomous_solve, command_name, expected):
    for flag in RETIRED_FLAGS:
        monkeypatch.setenv(flag, off)
    model = _gate_model(mode=mode, autonomous_solve=autonomous_solve, command_name=command_name)
    assert model._should_use_controller(is_interactive=True) is expected


@pytest.mark.parametrize("mode,autonomous_solve,command_name,expected", DISPATCH)
def test_dispatch_table_without_flags_is_unchanged(monkeypatch, mode, autonomous_solve, command_name, expected):
    for flag in RETIRED_FLAGS:
        monkeypatch.delenv(flag, raising=False)
    model = _gate_model(mode=mode, autonomous_solve=autonomous_solve, command_name=command_name)
    assert model._should_use_controller(is_interactive=False) is expected


def test_each_off_flag_is_named_in_one_warning(monkeypatch, caplog):
    for flag in RETIRED_FLAGS:
        monkeypatch.setenv(flag, "0")
    monkeypatch.setattr(model_module, "_RETIRED_FLAG_WARNINGS", set(), raising=False)
    model = _gate_model(mode="auto", autonomous_solve=False)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            assert model._should_use_controller(is_interactive=False) is True
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    for flag in RETIRED_FLAGS:
        assert sum(flag in text for text in warnings) == 1, warnings


def test_an_on_or_unset_flag_logs_nothing(monkeypatch, caplog):
    monkeypatch.setenv("SAGE_AUTONOMOUS_CONTROLLER", "1")
    monkeypatch.delenv("SAGE_CONTROLLER_HITL", raising=False)
    monkeypatch.setattr(model_module, "_RETIRED_FLAG_WARNINGS", set(), raising=False)
    with caplog.at_level(logging.WARNING):
        assert _gate_model(mode="auto", autonomous_solve=False)._should_use_controller(is_interactive=False) is True
    assert not any(flag in record.getMessage() for record in caplog.records for flag in RETIRED_FLAGS)


# --- T3: next_owner names only a built graph node --------------------------------------------------------------------

_NODES: set[str] = set()


def _built_nodes() -> set[str]:
    if not _NODES:
        async def build():
            model = _hermetic_model(mode="supervised")
            model._rebuild_graph()
            return model.graph
        _NODES.update(asyncio.run(build()).nodes)
    return _NODES



def _source_model():
    model = object.__new__(model_module.Model)
    model._message_seq = 1
    model.state = {}
    model._request_contract = None
    model._turn_authority = TurnAuthority(mode="observe", turn_id="turn-1")
    return model


def _handback(case: dict):
    """Run the real handback tool on a worker step whose model output is the recorded handback call."""
    source = _source_model()
    args = {"reason": "Handing back.", "summary": "Worker summary.", "outcome": case["outcome"]}
    if "next_owner" in case:
        args["next_owner"] = case["next_owner"]
    call = AIMessage(content="", name="Mythic_Operator", tool_calls=[{
        "name": "handback_to_supervisor", "args": args, "id": "handback-1", "type": "tool_call"}])
    delegated = HumanMessage(content="Delegated step.", additional_kwargs={"_delegated_to": "Mythic_Operator"})
    tool = model_module._create_handback_to_supervisor_tool(source_model=source)
    command = tool.func(SimpleNamespace(state={"messages": [delegated, call]}, tool_call_id="handback-1"),
                        args["reason"], args["summary"], args["outcome"], args.get("next_owner", ""))
    return source, command.update["supervisor_messages"]


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=[case["id"] for case in FIXTURE["cases"]])
def test_recorded_handbacks_route_only_to_built_graph_nodes(case):
    source, handed_back = _handback(case)
    admitted = [m for m in handed_back if isinstance(m.additional_kwargs.get("_worker_outcome"), dict)]
    refused = [m for m in handed_back if m.additional_kwargs.get("_worker_handoff_invalid")]
    assert bool(admitted) is case["expected"]["admitted"], handed_back
    assert bool(refused) is not case["expected"]["admitted"], handed_back

    # The Supervisor's next delegation goes to Generalist; an admitted outcome may redirect it.
    state = {"messages": [], "supervisor_messages": [HumanMessage(content="Operator request."), *handed_back],
             **{key: [] for key in ("generalist_messages", "mythic_operator_messages", "mythic_payload_messages",
                                    "bloodhound_messages", "mcp_manager_messages", "sandbox_messages")}}
    command = model_module._create_handoff_tool(
        agent_name="Generalist", worker_outcome_lookup=source._latest_admitted_worker_handoff,
    ).func(SimpleNamespace(state=state, tool_call_id="supervisor-1"), "Supervisor's own step.")

    expected = {"next_owner": case.get("next_owner"), "source_worker": "Mythic_Operator", "end": "__end__",
                "requested": "Generalist"}[case["expected"]["route"]]
    assert command.goto == expected
    if expected != "__end__":
        assert expected in _built_nodes()
        delegated = command.update["messages"][1]
        sent = "Supervisor's own step." if case["expected"]["route"] == "requested" else "Worker summary."
        assert delegated.content == sent


def test_retired_executor_is_still_a_recorded_owner_but_not_a_route():
    assert "Autonomous_Executor" in worker_outcome.KNOWN_WORKERS
    assert "Autonomous_Executor" not in worker_outcome.ROUTABLE_WORKERS
    common = {"source_turn_id": "turn-1", "source_seq": 3, "reason": "r", "summary": "s"}
    recorded = worker_outcome.build_handoff_metadata(source_worker="Autonomous_Executor", outcome="complete", **common)
    assert recorded is not None and recorded["source_worker"] == "Autonomous_Executor"
    assert worker_outcome.build_handoff_metadata(
        source_worker="Mythic_Operator", outcome="handoff", next_owner="Autonomous_Executor", **common) is None
    # A progress outcome routes back to its source; an owner that is not a graph node cannot be routed back to.
    progress = worker_outcome.build_handoff_metadata(source_worker="Autonomous_Executor", outcome="progress", **common)
    message = AIMessage(content="s", name="Autonomous_Executor", additional_kwargs={"_worker_outcome": progress})
    assert worker_outcome.latest_admitted_handoff([HumanMessage(content="Operator request."), message], "turn-1") is None


def test_controller_collection_projection_still_records_the_owner_label():
    """The controller's private collection terminal still projects through `Autonomous_Executor` as owner."""
    model = object.__new__(model_module.Model)
    seen = []
    model.mythic_client = SimpleNamespace(_private_collection_transaction_active=lambda: True)
    model.state = {}
    model._canonical_subgoal_projection = lambda: {"status": "active", "owner": ""}
    model._ensure_request_event_ledger = lambda: SimpleNamespace(request_id="r1")
    model.record_request_terminal = lambda status: seen.append(("terminal", status))

    def schedule(**kwargs):
        seen.append(kwargs)
        return {"state": {"status": "active", "owner": kwargs["requested_owner"]}}

    model._schedule_subgoal_transition = schedule
    model._project_private_collection_terminal("complete", "Collected.")

    routed, finished, terminal = seen
    assert routed["requested_owner"] == "Autonomous_Executor" and routed["admitted"] is None
    assert finished["admitted"][0]["source_worker"] == "Autonomous_Executor"
    assert finished["admitted"][0]["outcome"] == "complete"
    assert terminal == ("terminal", "complete")


# --- T4 and T5: headless supervised + Autonomous Solve runs the Supervisor graph, guarded by the sink ---------------


class _LedgerWithNextCapability:
    """Synthetic engagement facts whose ledger exposes a grounded next capability (forge a golden ticket)."""

    def __init__(self):
        from ai.langgraph import engagement_state as es

        stamp = "2026-06-16T12:00:00Z"
        self._engagement_footholds = [es.Foothold(
            callback_id="3", agent="apollo", host="WS01", forest="north.lab.local", identity="NORTH\\operator",
            integrity="medium", alive=True, source="test", timestamp=stamp)]
        self._engagement_hops = [es.Hop(
            id=f"seed:{effect}", technique="seed", target="seed", effect=effect, status="achieved",
            evidence={"provenance": "test"}, preconditions=[], satisfied_effects=[effect], source="test",
            timestamp=stamp) for effect in ("da:north.lab.local", "kerberos-context:north.lab.local@callback:3",
                                            "krbtgt-hash:north.lab.local")]
        self._engagement_graph_facts = []

    def _engagement_objective(self):
        return "compromise lab.local"


def _supervisor_tools(model) -> dict:
    captured = {}
    original = model_module.create_agent

    def capture(*args, **kwargs):
        if kwargs.get("name") == "Supervisor":
            captured.update({tool.name: tool for tool in kwargs["tools"]})
        return original(*args, **kwargs)

    model_module.create_agent = capture
    try:
        model._rebuild_graph()
    finally:
        model_module.create_agent = original
    return captured


def test_headless_supervised_autonomous_solve_handoff_reaches_the_requested_worker(monkeypatch):
    for flag in RETIRED_FLAGS:
        monkeypatch.delenv(flag, raising=False)

    async def run():
        model = _hermetic_model(mode="supervised", goal=EACH_PROMPT_GOAL)
        _install_lane(model, mode="supervised", autonomous_solve=True)
        assert model._should_use_controller(is_interactive=False) is False  # the Supervisor graph runs this turn
        tools = _supervisor_tools(model)
        model.mythic_client = _LedgerWithNextCapability()
        state = {"messages": [], "supervisor_messages": [],
                 **{key: [] for key in ("generalist_messages", "mythic_operator_messages", "mythic_payload_messages",
                                        "bloodhound_messages", "mcp_manager_messages", "sandbox_messages")}}
        return tools["transfer_to_Mythic_Operator"].func(
            SimpleNamespace(state=state, tool_call_id="supervisor-1"),
            handoff_instruction="List the live callbacks and report their hosts.",
            handoff_title="List callbacks",
            allowed_capabilities=["control_plane"],
            expected_result="The live callbacks and their hosts.",
        )

    command = asyncio.run(run())
    assert command.goto == "Mythic_Operator"
    delegated = command.update["mythic_operator_messages"][1]
    text = "\n".join([str(delegated.content), str(delegated.additional_kwargs.get("_assisted_assignment") or "")])
    assert "List the live callbacks" in text and "AUTONOMOUS STEP DRIVER" not in text


def test_headless_supervised_autonomous_solve_guarded_capability_needs_an_approval_claim(monkeypatch, tmp_path):
    """No approval transport, no approval claim: the sink refuses the guarded move and Mythic issues nothing."""
    mt, _ = _client(monkeypatch, tmp_path, "same-domain")
    model = _gate_model(mode="supervised", autonomous_solve=True)
    assert model._should_use_controller(is_interactive=False) is False
    # The executor fixture loads the sink as a flat module; bind the same lane with that copy's contract type.
    package = type(mt).__module__.rpartition(".")[0]
    contract = importlib.import_module(f"{package}.request_contract" if package else "request_contract") \
        .build_request_contract(request_id="r1", channel_id="c1", operation_id="o1", mode="supervised",
                                goal=legacy_goal("supervised", True))
    assert contract.digest == model._request_contract.digest
    mt.set_turn_authority(model._turn_authority)
    mt.set_request_contract(contract)
    assert getattr(mt, "_active_approval_claim", None) is None

    calls: dict = {}
    with _split_issue(lambda: "ok", calls, display_id=lambda: 30 + len(calls.get("issued", []))):
        with pytest.raises(PermissionError, match="lacks an exact active approval claim"):
            asyncio.run(mt.execute_capability(
                {"capability": "ensure-kerberos-context", "callback_id": "13"},
                {**CASES["same-domain"], "proof_host": "dc01.lab.local", "timeout": 5}))
    assert _issued(calls) == []
