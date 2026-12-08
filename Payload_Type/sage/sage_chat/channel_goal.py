"""A channel goal decides when a request stops; Mode decides only whether actions need approval.

One explicit goal per channel (`/goal`), kept with its history in sage.db beside the engagement ledger and never
adopted silently. A supervised request with a goal pursues it until the objective is proved, with every action
still approved; without one it stops when its requested actions finish. Conversation ignores a goal. In auto the
prompt that starts the run is the channel's goal.

The retired Autonomous Solve setting migrates once, on a channel's first request, to an "each prompt is the goal"
entry, so the channel keeps its behaviour after Mythic's settings dialog drops the undeclared key. A session saved
before the retirement whose flags show it solved objectives (an Autonomous channel switched to `/mode supervised`,
for example) migrates the same way when it is restored.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mythic_container.ChatBase import ChatRequest

from .config import legacy_autonomous_solve_requested
from .session import channel_goal_floor, channel_session_db_path

try:
    from ai.langgraph.engagement_store import ChannelGoal, EngagementStore
    from ai.langgraph.request_contract import (
        EACH_PROMPT_STOP_PREFIX,
        GOAL_STOP_PREFIX,
        GoalKind,
        RequestGoal,
    )
except ImportError:  # pragma: no cover - package layout
    from ..ai.langgraph.engagement_store import ChannelGoal, EngagementStore  # type: ignore
    from ..ai.langgraph.request_contract import (  # type: ignore
        EACH_PROMPT_STOP_PREFIX,
        GOAL_STOP_PREFIX,
        GoalKind,
        RequestGoal,
    )


MIGRATION_NOTICE = (
    "**Autonomous Solve is retired.** This channel had it on, so each prompt you send stays this channel's goal, "
    "as before. Use `/goal <text>` to set a fixed goal, `/goal clear` to stop pursuing one, and `/goal` to see it. "
    "Mode now decides only whether actions need approval."
)
CONVERSATION_IGNORES_GOAL_NOTICE = (
    "This channel has a goal, but Mode is **Conversation**, which is read-only and does not pursue it. "
    "Switch to Supervised (`/mode supervised`) to pursue it with an approval for each action."
)
GOAL_USAGE = "Usage: `/goal` (show) · `/goal <text>` (set) · `/goal clear`."


def goal_store() -> EngagementStore:
    """The channel goal history lives in the same runtime database as the channel's session."""
    return EngagementStore(channel_session_db_path())


def _ids(request: ChatRequest) -> tuple[int, int]:
    return int(request.OperationID), int(request.ChannelID)


def _floor(request: ChatRequest) -> int:
    """Entries at or below this id were recorded by an earlier Mythic operation under the same numbers."""
    return channel_goal_floor(channel_session_db_path(), *_ids(request))


def request_goal_from_entry(entry: ChannelGoal | None) -> RequestGoal | None:
    if entry is None or not entry.active:
        return None
    return RequestGoal(goal_id=str(entry.id), kind=GoalKind(entry.kind), text=entry.text, source=entry.source)


def current_request_goal(request: ChatRequest) -> RequestGoal | None:
    """The channel's current goal as a typed request goal, or ``None`` (no goal, or cleared)."""
    return request_goal_from_entry(goal_store().channel_goal(*_ids(request), after_id=_floor(request)))


def request_goal_for_contract(contract: Any) -> RequestGoal | None:
    """The goal entry a contract was built with (entries never change), or ``None``."""
    value = str(getattr(getattr(contract, "stop_condition", None), "value", "") or "")
    for prefix in (GOAL_STOP_PREFIX, EACH_PROMPT_STOP_PREFIX):
        if value.startswith(prefix) and value[len(prefix):].isdigit():
            return request_goal_from_entry(goal_store().channel_goal_entry(int(value[len(prefix):])))
    return None


def migrate_legacy_autonomous_solve(request: ChatRequest) -> bool:
    """Record the one-time "each prompt is the goal" entry; True only on the request that migrated."""
    if not legacy_autonomous_solve_requested(request):
        return False
    entry = goal_store().record_channel_goal(
        *_ids(request),
        kind=GoalKind.EACH_PROMPT.value,
        source="migrated",
        actor="sage",
        request_id=str(request.RequestID),
        only_if_unset=True,
        after_id=_floor(request),
    )
    return entry is not None


PRE_RETIREMENT_FLAGS = ("base_autonomous_solve", "mode_override_base_autonomous_solve")


def migrate_pre_retirement_session(request: ChatRequest, record: Mapping[str, Any]) -> bool:
    """A session saved before the retirement that pursued objectives keeps doing so: record the one-time "each prompt
    is the goal" entry when its saved flags say it solved objectives; True only on the restore that recorded it.

    The flags are the build's resolved Autonomous Solve (auto, or supervised with the toggle) and the base autonomy a
    `/mode` override bound, as a pre-retirement Sage stored them (JSON booleans). This covers an Autonomous channel
    switched to `/mode supervised`, which carried no toggle for the request-level migration to read.
    """
    if not any(record.get(flag) is True for flag in PRE_RETIREMENT_FLAGS):
        return False
    entry = goal_store().record_channel_goal(
        *_ids(request),
        kind=GoalKind.EACH_PROMPT.value,
        source="migrated",
        actor="sage",
        request_id=str(request.RequestID),
        only_if_unset=True,
        after_id=_floor(request),
    )
    return entry is not None


def record_auto_goal(request: ChatRequest, prompt: str) -> None:
    """In auto, the prompt that starts the run is the channel's goal (recorded, never a change of authority)."""
    text = " ".join(str(prompt or "").split())
    if not text:
        return
    store = goal_store()
    floor = _floor(request)
    current = store.channel_goal(*_ids(request), after_id=floor)
    if current is not None and current.kind == GoalKind.EACH_PROMPT.value:
        return  # every prompt is already the goal
    store.record_channel_goal(
        *_ids(request),
        kind=GoalKind.TEXT.value,
        text=text,
        source="auto",
        actor="sage",
        request_id=str(request.RequestID),
        only_if_changed=True,
        after_id=floor,
    )


def completion_recognition(text: str) -> str:
    """Whether the existing objective parser can recognize this goal's completion, in operator terms."""
    try:
        from ai.langgraph import engagement_state as _engagement_state
    except ImportError:  # pragma: no cover - package layout
        from ..ai.langgraph import engagement_state as _engagement_state  # type: ignore
    domains = sorted(_engagement_state._objective_target_domains(text))
    credentials = sorted(_engagement_state._objective_credential_targets(text))
    hosts = sorted(_engagement_state._objective_remote_exec_targets(text))
    parts = [f"administrative control of `{domain}`" for domain in domains]
    parts += [f"credential material for `{account}@{domain}`" for account, domain in credentials]
    parts += [f"remote execution on `{host}`" + (f" in `{domain}`" if domain else "") for host, domain in hosts]
    if parts:
        return "Sage can recognize when this goal is met: " + "; ".join(parts) + "."
    return (
        "Sage finds no domain, account or host target in this text, so it cannot check the goal itself: it treats "
        "the goal as met when no further step advances it, or stops at a budget."
    )


def _describe(entry: ChannelGoal) -> str:
    if entry.kind == GoalKind.EACH_PROMPT.value:
        return "each prompt you send"
    if entry.kind == "cleared":
        return "no goal"
    return entry.text


_SOURCES = {"operator": "set with /goal", "auto": "an Autonomous prompt", "migrated": "migrated from Autonomous Solve"}


def handle_goal_command(request: ChatRequest, arg: str) -> str:
    """`/goal` shows, `/goal <text>` sets and `/goal clear` clears this channel's goal."""
    text = " ".join(str(arg or "").split())
    store = goal_store()
    operation_id, channel_id = _ids(request)
    floor = _floor(request)
    actor = f"apitoken:{getattr(request, 'APITokenID', '')}"
    if text.casefold() == "clear":
        current = store.channel_goal(operation_id, channel_id, after_id=floor)
        if current is None or not current.active:
            return "This channel has no goal. Supervised requests stop when their requested actions finish."
        store.record_channel_goal(operation_id, channel_id, kind="cleared", source="operator", actor=actor,
                                  request_id=str(request.RequestID))
        return ("🎯 Goal cleared. Supervised requests now stop when their requested actions finish; a request "
                "already running keeps the goal it started with.")
    if text:
        store.record_channel_goal(operation_id, channel_id, kind=GoalKind.TEXT.value, text=text, source="operator",
                                  actor=actor, request_id=str(request.RequestID))
        return "\n\n".join((
            f"🎯 Goal set for this channel: **{text}**",
            completion_recognition(text),
            "In Supervised, each request pursues this goal and every action still needs your approval. "
            "Conversation ignores it. A request already running keeps the goal it started with.",
        ))
    history = store.channel_goal_history(operation_id, channel_id, limit=5, after_id=floor)
    if not history or not history[0].active:
        lines = ["This channel has no goal. Supervised requests stop when their requested actions finish. "
                 "Set one with `/goal <text>`."]
    else:
        current = history[0]
        lines = [f"🎯 **Goal:** {_describe(current)}",
                 f"From {_SOURCES.get(current.source, current.source)}, {current.recorded_at}."]
        if current.kind == GoalKind.TEXT.value:
            lines.append(completion_recognition(current.text))
    earlier = history[1:]
    if earlier:
        lines.append("**Earlier:**\n" + "\n".join(
            f"- {_describe(entry)} · {_SOURCES.get(entry.source, entry.source)} · {entry.recorded_at}"
            for entry in earlier
        ))
    lines.append(GOAL_USAGE)
    return "\n\n".join(lines)
