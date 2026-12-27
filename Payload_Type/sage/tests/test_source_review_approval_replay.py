"""Recorded raw-task approval shape through native decision and outbound task sink."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "skills"
    / "sage-focused-capability-tests/scripts/replay_source_review_approval.py"
)


def replay(*args: str) -> dict:
    run = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    lines = run.stdout.strip().splitlines()
    assert len(lines) == 1, (run.stdout, run.stderr[-2000:])
    assert run.returncode == 0, (run.stdout, run.stderr[-2000:])
    return json.loads(lines[0])


def test_recorded_shape_rejection_never_dispatches():
    result = replay("--decision", "reject")
    assert result["proposal_matches_recorded_shape"]
    assert result["response_matches_pending"]
    assert result["paused"]
    assert result["dispatches_before_decision"] == 0
    assert result["dispatches"] == []
    assert result["resumed_checkpoint"]
    assert result["pending_saved"]
    assert result["durable_claim"] == {
        "status": "consumed",
        "decision": "deny",
        "matches_card": True,
    }


@pytest.mark.parametrize("decision_request_id", [1, 2, 99])
def test_fresh_equivalent_accept_reaches_real_mythic_outbound_call_once(decision_request_id):
    result = replay("--decision", "accept", "--decision-request-id", str(decision_request_id))
    assert result["proposal_matches_recorded_shape"]
    assert result["response_matches_pending"]
    assert result["dispatches_before_decision"] == 0
    assert result["pending_saved"]
    assert result["durable_claim"] == {
        "status": "consumed",
        "decision": "approve",
        "matches_card": True,
    }
    assert result["dispatches"] == [
        {
            "command": "curl",
            "callback_display_id": 7,
            "wait_for_complete": False,
            "parameters": {
                "body": "",
                "headers": [],
                "method": "GET",
                "url": "http://example.invalid:3001/?discovery_id=synthetic-accept-1",
            },
        }
    ]


@pytest.mark.parametrize("mutation", ["card", "action", "request"])
def test_wrong_native_echo_binding_fails_closed(mutation):
    result = replay("--decision", "accept", "--mutation", mutation)
    assert not result["response_matches_pending"]
    assert result["dispatches"] == []
    assert not result["durable_claim"]["matches_card"]
