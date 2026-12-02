"""The request goal that reproduces what the retired Autonomous Solve flag selected, for existing cases.

A supervised channel that had the flag on is migrated to an "each prompt is the goal" entry, which keeps the prompt
as the objective and stops on objective proof. Cases written against the flag use this goal so their expectations
stay exactly what they were; auto and conversation never needed it.
"""

from __future__ import annotations

from typing import Any

from ai.langgraph.request_contract import GoalKind, RequestGoal

EACH_PROMPT_GOAL = RequestGoal(goal_id="1", kind=GoalKind.EACH_PROMPT, source="migrated")


def legacy_goal(mode: Any, autonomous_solve: Any) -> RequestGoal | None:
    return EACH_PROMPT_GOAL if str(mode) == "supervised" and bool(autonomous_solve) else None


def seed_legacy_goal(mode: Any, autonomous_solve: Any, *, operation_id: int = 1, channel_id: int = 1) -> None:
    """Record the migrated each-prompt entry a channel that had the flag on carries (the chat handler reads it)."""
    if legacy_goal(mode, autonomous_solve) is None:
        return
    from sage_chat.channel_goal import goal_store

    goal_store().record_channel_goal(int(operation_id), int(channel_id), kind="each_prompt", source="migrated",
                                     actor="sage", only_if_unset=True)
