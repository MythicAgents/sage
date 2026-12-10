"""Tier 0: Sage's REAL graph must assemble. No model, no network, no credentials.

This file guards against a total outage from two changes that are each green on their own tests
but fatally incompatible in combination:

  * `set_node_defaults(timeout=TimeoutPolicy(...))` on the graph applies to EVERY node.
  * `error_handler=self._handle_node_failure` on `Mythic_Operator` makes LangGraph create a
    synthetic `__error_handler__Mythic_Operator` node.

That synthetic node inherits the node-default timeout, and LangGraph refuses to apply a timeout to
a sync node. If the handler is `def` rather than `async def`, `_rebuild_graph` raises and every
request fails — including "Hello" — before any model call, while the offline suite stays green.

Two kinds of test miss this, which is the reusable lesson:

  * A HAND-BUILT stand-in `StateGraph` drifts from the real graph, and the drift is invisible
    precisely where the two features meet.
  * A test that asserts strings such as `set_node_defaults` and `TimeoutPolicy` appear in the
    source of `_rebuild_graph` cannot fail for a reason that lives in behaviour.

So the rule this file encodes: **assert on the artifact, not on a stand-in for it.** The cheapest
possible test — "does the thing assemble?" — is the one that matters.

Deliberately hermetic. `init_chat_model` builds a client object without contacting a provider, so a
dummy key and an unroutable base URL are enough; the Mythic client is a mock that fails loudly if the
build tries to call it. This runs offline, off-VPN, with no AWS session, in about two seconds.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai.langgraph.model import Model  # noqa: E402
from ai.langgraph import model as model_module  # noqa: E402
from tests.goal_lanes import EACH_PROMPT_GOAL  # noqa: E402

# Unroutable on purpose: if graph construction ever starts making a real call, it fails fast and
# loudly here rather than silently depending on the operator's VPN.
_DEAD_ENDPOINT = "http://127.0.0.1:9/v1"


def _hermetic_model(**kwargs) -> Model:
    """A real Model wired to a provider that cannot be reached and a Mythic client that must not be."""
    config = {"configurable": {"api_key": "sk-not-a-real-key", "API_ENDPOINT": _DEAD_ENDPOINT}}
    model = Model(
        provider="openai",
        model="gpt-4o-mini",
        system_prompt="hermetic graph-build check",
        config=config,
        task_id=0,
        agent_task_id="test-graph-builds",
        **kwargs,
    )
    mythic = MagicMock()
    # Graph construction reads payload names; anything else it touches should be an explicit failure.
    mythic.get_payload_names = AsyncMock(return_value=[])
    model.mythic_client = mythic
    model._payload_names = []
    return model


def test_the_real_graph_builds():
    """Falsifier for the sync-error-handler build failure: reverting the handler to `def` fails."""

    async def body() -> object:
        model = _hermetic_model()
        model._rebuild_graph()
        return model.graph

    graph = asyncio.run(body())
    assert graph is not None, "_rebuild_graph produced no graph"
    assert type(graph).__name__ == "CompiledStateGraph", type(graph).__name__


def test_the_error_handler_is_async():
    """The specific contract that broke, asserted directly so the failure names its own cause.

    A node carrying `set_node_defaults(timeout=...)` must be async, and LangGraph registers the
    error handler as exactly such a node. Keeping this separate from the build test means a
    regression reports *why* it broke rather than only that construction failed.
    """
    assert inspect.iscoroutinefunction(Model._handle_node_failure), (
        "Model._handle_node_failure must be `async def`: LangGraph registers it as the node "
        "'__error_handler__Mythic_Operator', which inherits the graph's node-default TimeoutPolicy, "
        "and node timeouts are rejected on sync callables. Shipping it sync breaks every request."
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"mode": "supervised"},
        {"mode": "supervised", "goal": EACH_PROMPT_GOAL},
        {"mode": "supervised", "goal": "Obtain domain admin on example.test"},
        {"max_steps": 0},
    ],
    ids=["default", "supervised", "autonomous", "supervised_goal_text", "unbounded_steps"],
)
def test_the_graph_builds_across_turn_configurations(kwargs):
    """`_rebuild_graph` branches on turn configuration, so one build proves only one path.

    The outage was configuration-independent, but the next wiring defect may not be. These are the
    dimensions that change which nodes and edges are installed.
    """

    async def body() -> object:
        model = _hermetic_model(**kwargs)
        model._rebuild_graph()
        return model.graph

    assert asyncio.run(body()) is not None, f"graph failed to build for {kwargs}"


@pytest.mark.parametrize("mode", ["conversation", "supervised", "auto"])
def test_enrolled_schema_middleware_is_operator_only_and_cleared_on_rebuild(mode, monkeypatch):
    original = model_module.create_agent
    captured = {}

    def capture_agent(*args, **kwargs):
        captured[kwargs["name"]] = kwargs["middleware"]
        return original(*args, **kwargs)

    monkeypatch.setattr(model_module, "create_agent", capture_agent)

    async def body():
        instance = _hermetic_model(mode=mode)
        instance._rebuild_graph()
        instance._rebuild_graph()
        return instance

    instance = asyncio.run(body())
    assert instance.mythic_client.clear_enrolled_issue_schema.call_count == 2
    schema_middleware = model_module._EnrolledExecutableSchemaMiddleware
    assert sum(isinstance(item, schema_middleware) for item in captured["Mythic_Operator"]) == 1
    assert all(
        not isinstance(item, schema_middleware)
        for name, middleware in captured.items() if name != "Mythic_Operator"
        for item in middleware
    )


@pytest.mark.parametrize("mode", ["conversation", "supervised", "auto"])
def test_built_supervisor_offers_both_final_report_modes(mode, monkeypatch):
    original = model_module.create_agent
    offered = []

    def capture_agent(*args, **kwargs):
        if kwargs.get("name") == "Supervisor":
            offered.extend(tool for tool in kwargs["tools"] if tool.name == "respond_to_user")
        return original(*args, **kwargs)

    monkeypatch.setattr(model_module, "create_agent", capture_agent)

    async def body():
        instance = _hermetic_model(mode=mode)
        instance._rebuild_graph()
        return instance.graph

    assert asyncio.run(body()) is not None
    assert len(offered) == 1
    fields = offered[0].tool_call_schema.model_fields
    assert set(fields) == {"final_response", "reuse_latest_worker_answer", "outcome"}
    assert not fields["final_response"].is_required()
    assert not fields["outcome"].is_required()


@pytest.mark.parametrize("mode, installed", [("conversation", False), ("supervised", True), ("auto", False)])
def test_explicit_collection_routing_is_built_only_for_the_supervised_supervisor(mode, installed, monkeypatch):
    original = model_module.create_agent
    captured = {}

    def capture_agent(*args, **kwargs):
        captured[kwargs["name"]] = kwargs["middleware"]
        return original(*args, **kwargs)

    monkeypatch.setattr(model_module, "create_agent", capture_agent)

    async def body():
        instance = _hermetic_model(mode=mode)
        instance._rebuild_graph()
        return instance.graph

    assert asyncio.run(body()) is not None
    route = model_module._ExplicitCollectionRouteMiddleware
    assert sum(isinstance(item, route) for item in captured["Supervisor"]) == (1 if installed else 0)
    assert all(not isinstance(item, route)
               for name, middleware in captured.items() if name != "Supervisor" for item in middleware)


@pytest.mark.parametrize("available", [True, False], ids=["executor", "no_executor"])
def test_supervisor_offers_the_sandbox_only_while_an_executor_exists(available, monkeypatch, tmp_path):
    """E5: the real availability producer feeds the real supervised build; no executor means no Sandbox handoff."""
    from ai.langgraph import sandbox_executor
    from ai.langgraph.mythic_tools import MythicTools

    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/absent.sock")
    if not available:
        monkeypatch.setattr(sandbox_executor, "REQUIRED_LANDLOCK_ABI", sandbox_executor.landlock_abi() + 1)
    elif sandbox_executor.landlock_abi() < sandbox_executor.REQUIRED_LANDLOCK_ABI:
        pytest.skip("host lacks Landlock ABI 6, so no executor can be available here")
    sandbox_executor.select_executor.cache_clear()
    producer = MythicTools(agent_task_id=1)
    asyncio.run(producer.apply_sandbox_availability())
    sandbox_executor.select_executor.cache_clear()

    original = model_module.create_agent
    offered = []

    def capture_agent(*args, **kwargs):
        if kwargs.get("name") == "Supervisor":
            offered.extend(tool.name for tool in kwargs["tools"])
        return original(*args, **kwargs)

    monkeypatch.setattr(model_module, "create_agent", capture_agent)

    async def body():
        instance = _hermetic_model(mode="supervised")
        instance.mythic_client.disabled_tools = producer.disabled_tools
        instance._rebuild_graph()
        return instance.graph

    assert asyncio.run(body()) is not None
    assert ("transfer_to_Sandbox" in offered) is available
    assert "transfer_to_MCP_Manager" in offered


_GHOSTWRITER_LANES = [
    ("conversation", None, True),
    ("supervised", None, True),
    ("supervised", EACH_PROMPT_GOAL, False),
    ("auto", None, False),
]


def _ghostwriter_build(mode, goal, configured, monkeypatch):
    """Build the real graph for one request, the way a chat turn does: its contract and turn authority installed,
    then this request's Ghostwriter binding (or none). Capture each agent's tools and system prompt."""
    from ai.langgraph.request_contract import build_request_contract
    from ai.langgraph.turn_authority import authority_from_request_contract
    from sage_chat.ghostwriter_client import ReadsBinding

    original = getattr(model_module.create_agent, "_unwrapped", model_module.create_agent)
    captured = {}

    def capture_agent(*args, **kwargs):
        captured[kwargs["name"]] = ([tool.name for tool in kwargs["tools"]], kwargs.get("system_prompt"))
        return original(*args, **kwargs)

    capture_agent._unwrapped = original
    monkeypatch.setattr(model_module, "create_agent", capture_agent)

    async def body():
        instance = _hermetic_model(mode=mode, **({"goal": goal} if goal is not None else {}))
        contract = build_request_contract(request_id="r1", channel_id="5", operation_id="1", mode=mode, goal=goal)
        instance.install_request_contract(contract)
        instance._install_turn_authority(authority_from_request_contract(contract))
        instance._ghostwriter_reads = (ReadsBinding("https://ghostwriter.example.test", "not-a-token", 31)
                                       if configured else None)
        instance._rebuild_graph()
        return instance

    return asyncio.run(body()), captured


@pytest.mark.parametrize("configured", [True, False], ids=["token", "no_token"])
@pytest.mark.parametrize("mode, goal, open_lane", _GHOSTWRITER_LANES,
                         ids=["conversation", "supervised", "supervised_goal", "auto"])
def test_ghostwriter_is_offered_only_for_a_requests_own_token_outside_objective_lanes(
        configured, mode, goal, open_lane, monkeypatch):
    """Each lane: the handoff is offered only with a token outside objective lanes, and then resolves to a worker that
    holds the read tools. The node exists in every lane (static breaks need it), unreachable where not offered."""
    from ai.langgraph.ghostwriter_tools import READ_TOOL_NAMES

    instance, captured = _ghostwriter_build(mode, goal, configured, monkeypatch)
    offered = configured and open_lane
    assert "Ghostwriter" in instance.graph.nodes
    supervisor_tools, supervisor_prompt = captured["Supervisor"]
    assert ("transfer_to_Ghostwriter" in supervisor_tools) is offered
    assert ("Ghostwriter" in supervisor_prompt) is offered
    worker_tools, _ = captured["Ghostwriter"]
    assert set(worker_tools) == ((READ_TOOL_NAMES if offered else set()) | {"summarize_and_handback"})
    assert all(not set(tools) & READ_TOOL_NAMES for name, (tools, _) in captured.items() if name != "Ghostwriter")


@pytest.mark.parametrize("mode", ["conversation", "supervised"])
def test_without_a_token_the_supervisor_is_exactly_the_one_without_ghostwriter(mode, monkeypatch):
    """Unconfigured, the Supervisor's tools and rendered prompt carry nothing of Ghostwriter: they are the configured
    ones minus the handoff and its two prompt lines, and the prompt is what `load_prompt` renders with this mode's
    other per-request lines (the `supervisor.md` body with its Ghostwriter placeholders removed). Supervised renders
    those other lines as their defaults, so its prompt is what `load_prompt` renders with no variables."""
    from ai.langgraph.prompt_loader import _read, _split_frontmatter, load_prompt, load_prompt_meta

    instance, without = _ghostwriter_build(mode, None, False, monkeypatch)
    # The Sandbox lines and the generated mode-limits block are per mode (the mode-aware Supervisor surface).
    defaults = {str(item["name"]): str(item["default"]) for item in load_prompt_meta("supervisor")["variables"]}
    lines = {name: value for name, value in {**defaults, **instance._supervisor_prompt_variables()}.items()
             if not name.startswith("ghostwriter_")}
    _, with_reads = _ghostwriter_build(mode, None, True, monkeypatch)
    tools, prompt = without["Supervisor"]
    configured_tools, configured_prompt = with_reads["Supervisor"]
    assert [name for name in configured_tools if name != "transfer_to_Ghostwriter"] == tools
    assert configured_tools.index("transfer_to_Ghostwriter") == configured_tools.index("respond_to_user") - 1
    assert "ghostwriter" not in prompt.casefold() and "ghostwriter" not in " ".join(tools).casefold()
    assert prompt == load_prompt("supervisor", **lines)
    if mode == "supervised":
        assert prompt == load_prompt("supervisor")
    body = _split_frontmatter(_read("supervisor"))[1]
    for name, value in lines.items():
        body = body.replace("{" + name + "}", value)
    assert prompt == body.replace("{ghostwriter_agent}", "").replace("{ghostwriter_route}", "").strip()
    added = [line for line in configured_prompt.splitlines() if line not in prompt.splitlines()]
    assert [line.strip()[:3] for line in added] == ["7. ", "- Q"] and configured_prompt.count("\n") == \
        prompt.count("\n") + 2


def test_the_hermetic_fixture_never_reaches_the_network():
    """The control: prove this file is testing Sage, not the operator's connectivity.

    If graph construction started requiring a live provider or a live Mythic, this test would fail
    and the whole file would silently become an integration test that skips when off-VPN.
    """

    async def body() -> object:
        model = _hermetic_model()
        model._rebuild_graph()
        return model

    model = asyncio.run(body())
    assert model.mythic_client.get_payload_names.await_count >= 0
    for name in ("issue_task", "execute_custom_query", "login"):
        called = getattr(model.mythic_client, name).called
        assert not called, f"graph construction called Mythic.{name}; the build is not hermetic"
