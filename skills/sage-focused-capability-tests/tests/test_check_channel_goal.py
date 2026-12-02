"""Offline checks for the channel-goal live check: its reading, and that it reads the strings Sage really emits."""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_channel_goal.py"
SPEC = importlib.util.spec_from_file_location("check_channel_goal", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

SAGE = Path(__file__).resolve().parents[3] / "Payload_Type" / "sage"
if str(SAGE) not in sys.path:
    sys.path.insert(0, str(SAGE))


def test_the_reading_can_pass_and_each_criterion_can_fail():
    result = check.self_test()
    assert result["ok"], result["cases"]


def test_the_check_reads_the_markers_sage_emits(tmp_path, monkeypatch):
    from mythic_container.ChatBase import ChatRequest

    from ai.langgraph import model as model_module
    from sage_chat import channel_goal, session

    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    request = ChatRequest(container_name="sage", operation_id=1, channel_id=5, request_id=1, model="Sage",
                          prompt="", config={"mode": "supervised", "autonomous_solve": "true"}, secrets={})
    assert check.MIGRATION_MARKER in channel_goal.MIGRATION_NOTICE
    assert check.GOAL_SET_MARKER in channel_goal.handle_goal_command(request, check.G)
    assert check.GOAL_CLEARED_MARKER in channel_goal.handle_goal_command(request, "clear")
    other = ChatRequest(container_name="sage", operation_id=1, channel_id=6, request_id=2, model="Sage",
                        prompt="", config={"mode": "supervised", "autonomous_solve": "true"}, secrets={})
    assert channel_goal.migrate_legacy_autonomous_solve(other) is True
    shown = channel_goal.handle_goal_command(other, "")
    assert all(marker in shown for marker in check.MIGRATED_SHOWN)
    start = inspect.getsource(model_module.Model._stream_controller_objective_start)
    assert check.OBJECTIVE_HEADER.replace("*", "\\*") in start.replace("*", "\\*")
    assert check.DENIED_MARKER in inspect.getsource(model_module.Model)


def test_a_ledger_without_the_operation_reads_as_an_empty_frontier(tmp_path):
    from ai.langgraph.engagement_store import EngagementStore

    db = tmp_path / "sage.db"
    EngagementStore(db, legacy_dir=str(tmp_path / "legacy")).record_channel_goal(1, 1, kind="cleared",
                                                                                source="operator")
    reading = check.frontier_for_goal(db, {"display_id": 2, "operation_id": 1, "host": "HOST", "user": "u",
                                           "domain": "D", "integrity_level": 2})
    assert reading["readable"] and reading["frontier"] == []
