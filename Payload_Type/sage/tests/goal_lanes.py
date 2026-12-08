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


def bind_current_lifetime(operation_id: int, channel_id: int, operation_uuid: str | None = None) -> None:
    """Bind the channel to the Mythic operation lifetime its requests will read, as its first request would.

    Every production goal write runs inside a request, after the channel's owner is bound; a goal seeded before
    that belongs to no lifetime and a request treats it as an earlier one's. Safe inside a running event loop."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from sage_chat.headless import HEADLESS_OPERATION_UUID
    from sage_chat.session import bind_channel_owner

    with ThreadPoolExecutor(max_workers=1) as pool:
        bound = pool.submit(asyncio.run, bind_channel_owner(
            int(operation_id), int(channel_id), operation_uuid or HEADLESS_OPERATION_UUID)).result()
    assert bound, "the channel already belongs to another operation lifetime"


def seed_legacy_goal(mode: Any, autonomous_solve: Any, *, operation_id: int = 1, channel_id: int = 1) -> None:
    """Record the migrated each-prompt entry a channel that had the flag on carries (the chat handler reads it)."""
    if legacy_goal(mode, autonomous_solve) is None:
        return
    from sage_chat.channel_goal import goal_store

    bind_current_lifetime(operation_id, channel_id)
    goal_store().record_channel_goal(int(operation_id), int(channel_id), kind="each_prompt", source="migrated",
                                     actor="sage", only_if_unset=True)
