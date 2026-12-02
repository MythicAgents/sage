"""Live channel-metadata chips for the Mythic chat header.

Static config chips (Provider / Max Steps) are declared on the config options via
``DisplayAsChip=True`` (see ``models.py``). This module builds the DYNAMIC set — controls and counts that
change during a session — which the chat handler publishes each turn via ``turn.update_channel_metadata``.

Mythic stores the payload under the channel's ``ai_metadata.channel_metadata``; operators choose which
chips to show and how to color them with a compact display string in the channel edit dialog (see
``CHAT_CONTAINERS.md`` → "Channel Display Metadata").
"""

from __future__ import annotations

from typing import Any


# Tools declared on a tasking agent's frontmatter that are NOT Mythic C2/tasking actions — control/handoff
# tools and the TTP-library lookups. Excluded from the Mythic-tools count. (`transfer_*` handled by prefix.)
_NON_MYTHIC_TOOLS = frozenset({
    "summarize_and_handback", "handback_to_supervisor", "request_continuation", "respond_to_user",
    "get_ttp_guidance", "get_ttp_full_reference", "list_ttp_categories",
})
# The agents that actually task Mythic (BloodHound/MCP_Manager use MCP tools; Generalist/Supervisor none).
_MYTHIC_TASKING_AGENTS = ("mythic_operator", "mythic_payload")


def _mythic_tool_universe() -> set[str]:
    """Distinct Mythic C2/tasking tools declared across the tasking agents' prompt frontmatter,
    excluding control/handoff and TTP-library tools (which aren't Mythic tasking actions).
    """
    try:
        from ai.langgraph.prompt_loader import get_prompt_tools
    except ImportError:  # pragma: no cover
        from ..ai.langgraph.prompt_loader import get_prompt_tools  # type: ignore
    universe: set[str] = set()
    for agent in _MYTHIC_TASKING_AGENTS:
        try:
            for t in get_prompt_tools(agent):
                if t in _NON_MYTHIC_TOOLS or t.startswith("transfer_"):
                    continue
                universe.add(t)
        except Exception:
            continue
    return universe


def scope_usable_mythic_tools(model: Any) -> int:
    """Count of Mythic tools the CURRENT bot token can actually invoke: the declared
    Mythic tool universe minus the scope-gated (`disabled_tools`) set on the live model's client. The
    universe is static; `disabled_tools` is per-session (set by the token's scope preflight), so this
    number reflects the operator's real reach. No client yet → the full universe (nothing gated).
    """
    universe = _mythic_tool_universe()
    disabled = getattr(getattr(model, "mythic_client", None), "disabled_tools", None) or set()
    try:
        return len(universe - set(disabled))
    except Exception:
        return len(universe)


def _channel_id(model: Any) -> str:
    """Best-effort Mythic chat channel id for the header chip.

    Sage binds every session thread key as ``<channel_id>:generation:<uuid>``
    (``sage_chat/session.py::next_channel_thread_id``), so the id is recoverable without threading a
    new field through the model. Returns "" on any shape surprise — a header must never break a turn.
    """
    try:
        thread_id = str(getattr(model, "_thread_id_override", "") or "")
        head = thread_id.split(":", 1)[0].strip()
        return head if head.isdigit() else ""
    except Exception:
        return ""


def _runtime_rounds(model: Any) -> int:
    """Accumulate model calls across graph-agent and controller-policy execution paths.

    ``_global_step_count`` is cumulative but only covers calls routed through create_agent middleware.
    ``_policy_model_calls`` covers direct controller policy calls and resets at the start of each controller
    solve. Track deltas from both sources so the header remains monotonic across mixed chat turns.
    """
    graph_calls = int(getattr(model, "_global_step_count", 0) or 0)
    policy_calls = int(getattr(model, "_policy_model_calls", 0) or 0)
    if not hasattr(model, "_metadata_rounds_total"):
        try:
            model._metadata_rounds_total = graph_calls + policy_calls
            model._metadata_graph_calls_seen = graph_calls
            model._metadata_policy_calls_seen = policy_calls
            return int(model._metadata_rounds_total)
        except (AttributeError, TypeError):
            return graph_calls + policy_calls

    graph_seen = int(getattr(model, "_metadata_graph_calls_seen", 0) or 0)
    policy_seen = int(getattr(model, "_metadata_policy_calls_seen", 0) or 0)
    graph_delta = max(0, graph_calls - graph_seen)
    policy_delta = policy_calls - policy_seen if policy_calls >= policy_seen else policy_calls
    try:
        model._metadata_rounds_total = (
            int(getattr(model, "_metadata_rounds_total", 0) or 0) + graph_delta + policy_delta
        )
        model._metadata_graph_calls_seen = graph_calls
        model._metadata_policy_calls_seen = policy_calls
        return int(model._metadata_rounds_total)
    except (AttributeError, TypeError):
        return graph_calls + policy_calls


#: Mythic reads `color` (not `status`). Unavailable and degraded share warning: both lose something the operator
#: may need; the tooltip says which.
_BLOODHOUND_CHIP_COLORS = {
    "not_configured": "neutral",
    "unavailable": "warning",
    "degraded": "warning",
    "connected": "success",
}


def _bloodhound_chip(model: Any, manager: Any) -> dict[str, Any]:
    """The BloodHound chip from this turn's observed state, or today's process-global value without one."""
    item = {"key": "bloodhound", "label": "BloodHound", "order": 5, "click": "/bloodhound",
            "click_confirmation_text": "Run /bloodhound to (re)connect or show BloodHound status?"}
    state = getattr(model, "_bloodhound_turn_state", None)
    try:
        try:
            from ai.bloodhound_config import BloodHoundTurnState
        except ImportError:  # pragma: no cover
            from ..ai.bloodhound_config import BloodHoundTurnState  # type: ignore
        observed = isinstance(state, BloodHoundTurnState)
    except Exception:  # pragma: no cover - a header must never break a turn
        observed = False
    if observed:
        return {**item, "value": state.state, "display_value": state.label,
                "color": _BLOODHOUND_CHIP_COLORS.get(state.state, "neutral"),
                "tooltip": f"BloodHound: {state.reason} Click to run /bloodhound."}
    try:
        connected = any(manager.is_bloodhound_server(s) for s in manager.get_connected_servers())
    except Exception:
        connected = False
    return {**item, "value": connected, "display_value": "connected" if connected else "off",
            "color": "success" if connected else "neutral",
            "tooltip": "BloodHound MCP connection — click to run /bloodhound"}


def build_channel_metadata(model: Any) -> dict[str, Any]:
    """Build the ``{"items": [...]}`` channel-metadata payload from the running model + MCP singleton.

    Every field is best-effort and self-guarding: a live header must never break a chat turn, so any
    lookup failure degrades that chip to 0/off rather than raising.
    """
    try:
        from ai.mcp import MCPManager
    except ImportError:  # pragma: no cover
        from ..ai.mcp import MCPManager  # type: ignore

    try:
        summary = MCPManager.get_tools_summary() or {}
    except Exception:
        summary = {}
    mcp_tools = int(summary.get("total_tools", 0) or 0)
    mcp_servers = int(summary.get("connected_servers", 0) or 0)

    rounds = _runtime_rounds(model)

    bloodhound_item = _bloodhound_chip(model, MCPManager)

    # Config-value chips (Model / Policy / Mode / Autonomous) — rendered as metadata chips (NOT via DisplayAsChip)
    # so they can carry a color or a click: Mythic locks config chips to neutral and gives them no click.
    # Model shows the model this session actually invokes and runs /model, as Mode runs /mode.
    mode = str(getattr(model, "mode", "") or "conversation")
    goal = getattr(model, "_request_goal", None)
    goal_kind = str(getattr(getattr(goal, "kind", None), "value", "") or "")
    goal_display = "none" if goal is None else "each prompt" if goal_kind == "each_prompt" else "set"
    policy_mode = str(getattr(model, "policy_mode", "") or "hybrid")
    active_agent = str(getattr(model, "_active_agent_label", "") or "Idle")
    policy_color = {
        "llm": "success",
        "hybrid": "info",
        "symbolic": "warning",
    }.get(policy_mode, "neutral")
    mode_color = {
        "conversation": "success",
        "supervised": "info",
        "auto": "warning",
    }.get(mode, "neutral")
    goal_color = "neutral" if goal is None else "info"

    items = [
        # Mythic's UI surfaces no readable channel id, which makes "stay in this chat" an
        # un-followable instruction and makes log correlation guesswork — every Sage thread key is
        # `<channel>:generation:<uuid>`. order=0 puts it leftmost, ahead of Agent.
        {"key": "channel_id", "label": "Channel", "value": _channel_id(model), "order": 0,
         "color": "neutral",
         "tooltip": "Mythic chat channel ID — matches the <channel>:generation:<uuid> thread key in Sage's logs"},
        {"key": "active_agent", "label": "Agent", "value": active_agent, "order": 1,
         "color": "neutral" if active_agent == "Idle" else "info",
         "tooltip": "Sage component currently processing this channel"},
        {"key": "cfg_policy", "label": "Policy", "value": policy_mode, "color": policy_color, "order": 2,
         "tooltip": "Semantic capability selection backend"},
        {"key": "cfg_model", "label": "Model", "value": str(getattr(model, "model", "") or ""), "order": 3,
         "color": "neutral", "click": "/model",
         "click_confirmation_text": "Run /model to show or change this chat's model?",
         "tooltip": "The model this chat is using — click to run /model"},
        {"key": "cfg_mode", "label": "Mode", "value": mode, "color": mode_color, "order": 3,
         "click": "/mode", "click_confirmation_text": "Run /mode to show or change Sage's mode?",
         "tooltip": "Whether actions need approval — click to run /mode"},
        {"key": "cfg_goal", "label": "Goal", "value": goal_display, "color": goal_color, "order": 4,
         "click": "/goal", "click_confirmation_text": "Run /goal to show this channel's goal?",
         "tooltip": "This channel's goal decides when a request stops — click to run /goal"},
        {"key": "mythic_tools", "label": "Mythic Tools", "value": scope_usable_mythic_tools(model),
         "order": 4, "tooltip": "Mythic tools the current bot token can invoke (scope-gated)"},
        {"key": "mcp_servers", "label": "MCP Servers", "value": mcp_servers, "order": 10,
         "click": "/mcp", "click_confirmation_text": "Run /mcp to list connected MCP servers and their tools?",
         "tooltip": "Connected MCP servers — click to run /mcp"},
        {"key": "mcp_tools", "label": "MCP Tools", "value": mcp_tools, "order": 20,
         "tooltip": "Tools across connected MCP servers"},
        {"key": "rounds", "label": "Rounds", "value": rounds, "order": 30,
         "tooltip": "Model calls observed across graph-agent and controller execution"},
        bloodhound_item,
    ]
    return {"items": items}
