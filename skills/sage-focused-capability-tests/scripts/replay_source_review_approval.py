"""Replay a recorded raw-task card through native chat to Mythic's outbound task call.

The recorded shape has synthetic bindings and a scripted model. Mythic's command,
schema and liveness reads use deterministic substitutes; the task tool, approval
claim and graph resume remain real through Mythic's replaced outbound transport.
This proves consumer wiring, not live model choice, a target request or a
completed live rejection turn.
"""

# ruff: noqa: E402 - add Sage's source directory before importing its assembled runtime.

from __future__ import annotations

import argparse
import asyncio
import copy
import importlib.util
import json
import os
import socket
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "Payload_Type" / "sage"))

from ai.langgraph.model import Model
from ai.langgraph.mythic_tools import MythicTools
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from mythic import mythic
from sage_chat import session
from sage_chat.headless import build_chat_request
from sage_chat.hitl import approval_response_matches
from sage_chat.session import load_channel_session_record

DRIVER_PATH = Path(__file__).with_name("run_offline_human_led_case.py")
DRIVER_SPEC = importlib.util.spec_from_file_location("source_review_approval_driver", DRIVER_PATH)
assert DRIVER_SPEC is not None and DRIVER_SPEC.loader is not None
driver = importlib.util.module_from_spec(DRIVER_SPEC)
DRIVER_SPEC.loader.exec_module(driver)

FIXTURE = (
    ROOT / "Payload_Type/sage/tests/fixtures/model_input_boundaries/source_review_approval.json"
)


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text())


async def _replay(decision: str, mutation: str, decision_request_id: int) -> dict:
    fixture = _fixture()
    raw = copy.deepcopy(fixture["action"]["arguments"])
    prompt = fixture["prompt"]
    callback = raw["callback_display_id"]
    command = raw["command"]
    dispatches: list[dict] = []
    tools = MythicTools(agent_task_id="offline-source-review", operation_id=1, channel_id=1)
    tools.client = object()
    tools._recon_snapshot_cache[("list_callbacks", "all")] = [
        {"id": callback, "host": fixture["callback_host"]}
    ]
    schema = [
        {
            "name": key,
            "cli_name": key,
            "type": "String",
            "parameter_group_name": "Default",
            "required": key in {"method", "url"},
            "default_value": "",
            "choices": [],
        }
        for key in ("body", "headers", "method", "url")
    ]

    async def command_available(name, selected_callback):
        if name == command and selected_callback == callback:
            return {"status": "available", "command": command}
        return {"status": "missing"}

    async def schema_for(name, selected_callback, **_kwargs):
        if name == command and selected_callback == callback:
            return copy.deepcopy(schema)
        return None

    async def outward_task(
        *, mythic, command_name, parameters, callback_display_id, wait_for_complete, timeout
    ):
        dispatches.append(
            {
                "command": command_name,
                "parameters": copy.deepcopy(parameters),
                "callback_display_id": callback_display_id,
                "wait_for_complete": wait_for_complete,
            }
        )
        # Stop after the real _issue_mythic_task enters Mythic's outbound API.
        raise RuntimeError("offline outbound task transport reached")

    tools._authenticate_live_command = command_available
    tools._fetch_command_schema = schema_for
    tools._callback_tasking_liveness_blocker = AsyncMock(return_value=None)

    script = [
        driver.call(
            "transfer_to_Mythic_Operator",
            {
                "handoff_title": "read attributed finding",
                "handoff_instruction": prompt,
                "callback_display_id": callback,
                "targets": [fixture["callback_host"]],
                "allowed_tools": [fixture["action"]["tool_name"]],
                "command": command,
                "expected_result": "The anonymous read's actual Mythic output.",
            },
            1,
        ),
        driver.call(fixture["action"]["tool_name"], raw, 2),
        AIMessage(content="The offline task transport result is unavailable."),
        AIMessage(content="The approved read was not verified in this offline replay."),
    ]
    model = Model(
        provider="openai",
        model="offline-model",
        system_prompt="offline replay",
        config={
            "configurable": {"api_key": "offline-only", "API_ENDPOINT": "http://127.0.0.1:9/v1"}
        },
        task_id=0,
        agent_task_id="offline-source-review",
        mode="supervised",
        operation_id=1,
        channel_id=1,
        apitoken_id=0,
    )
    model.mythic_client = tools
    model._payload_names = []
    model.memory = InMemorySaver()
    fake = driver.ScriptedModel(messages=iter(script))
    model._get_base_chat_model = lambda *args, **kwargs: fake
    model._native_chat_explicit_hitl = True
    model.command_name = "chat"
    model._rebuild_graph()
    chat = driver.DriverChat(model)
    first = build_chat_request(
        prompt,
        channel_id=1,
        operation_id=1,
        request_id=1,
        config={"mode": "supervised", "autonomous_solve": False},
    )
    session.bind_channel_thread_id(first, model)
    try:
        with patch.object(mythic, "issue_task", outward_task):
            await asyncio.wait_for(chat.chat(first), timeout=15)
            chat._used = True
            cards = [
                item["metadata"]["input_requested"]
                for item in chat.emissions
                if (item.get("metadata") or {}).get("special_type") == "input_requested"
            ]
            card = cards[0] if len(cards) == 1 else {}
            action = (card.get("data") or {}).get("actions") or []
            proposed = action[0] if len(action) == 1 else {}
            expected = copy.deepcopy(raw)
            expected.pop("token_id", None)
            expected.pop("timeout", None)
            arguments = proposed.get("arguments") or {}
            proposal_matches = (
                proposed.get("tool_name") == fixture["action"]["tool_name"]
                and all(arguments.get(key) == value for key, value in expected.items())
                and sorted(arguments) == sorted(fixture["recorded_card_argument_keys"])
                and arguments.get("timeout") == raw["timeout"]
                and arguments.get("token_id") is None
                and isinstance(arguments.get("visibility_context"), dict)
                and arguments["visibility_context"].get("_sage_prepared_action") is True
            )
            paused = await model._hitl_interrupt_pending(model._session_thread_id())
            before = len(dispatches)
            pending_record = await load_channel_session_record(1, 1)
            pending_saved = isinstance((pending_record or {}).get("pending"), dict)
            if not card:
                return {
                    "status": "no_card",
                    "dispatches": dispatches,
                    "card_count": len(cards),
                    "paused": paused,
                }
            echoed = copy.deepcopy(card)
            if mutation == "card":
                echoed["data"]["actions"][0]["arguments"]["parameters"]["url"] = (
                    "http://example.invalid:3001/?discovery_id=wrong"
                )
            elif mutation == "action":
                echoed["data"]["actions"][0]["tool_name"] = "get_task_output"
            elif mutation == "request":
                echoed["data"]["sage_approval_context"]["request_id"] = "wrong-original-request"
            second = build_chat_request(
                "",
                channel_id=1,
                operation_id=1,
                request_id=decision_request_id,
                config={"mode": "supervised", "autonomous_solve": False},
            )
            second.InputResponse = driver.input_response(decision, echoed)
            match = approval_response_matches(second, model._pending_approval_context)
            await asyncio.wait_for(chat.chat(second), timeout=12)
            stored = await load_channel_session_record(1, 1)
            stored_claim = (stored or {}).get("claim") or {}
            return {
                "status": "replayed",
                "decision": decision,
                "mutation": mutation,
                "card_count": len(cards),
                "proposal_matches_recorded_shape": proposal_matches,
                "paused": paused,
                "response_matches_pending": match,
                "dispatches_before_decision": before,
                "dispatches": dispatches,
                "pending_saved": pending_saved,
                "durable_claim": {
                    "status": stored_claim.get("status"),
                    "decision": stored_claim.get("decision"),
                    "matches_card": bool(stored_claim.get("approval_id"))
                    and stored_claim.get("approval_id")
                    == (card.get("data", {}).get("sage_approval_context") or {}).get("approval_id"),
                },
                "terminal_count": len(chat.terminal_emissions),
                "resumed_checkpoint": not await model._hitl_interrupt_pending(
                    model._session_thread_id()
                ),
                "provenance": fixture["provenance"],
            }
    finally:
        await session.drop_channel_session(first)


def run_case(
    decision: str = "reject", mutation: str = "none", decision_request_id: int = 2
) -> dict:
    def no_network(*_args, **_kwargs):
        raise RuntimeError("offline replay blocked network access")

    with (
        tempfile.TemporaryDirectory(prefix="sage-source-review-replay-") as scratch,
        redirect_stdout(sys.stderr),
        patch.object(socket.socket, "connect", no_network),
        patch.object(socket.socket, "connect_ex", no_network),
        patch.dict(
            os.environ,
            {
                "SAGE_DATABASE_PATH": str(Path(scratch) / "sage.db"),
                "SAGE_ENGAGEMENT_ID": "source-review-offline-replay",
                "SAGE_ENGAGEMENT_STATE_DIR": str(Path(scratch) / "engagement"),
                "SAGE_EVAL_OBSERVATIONS_DIR": str(Path(scratch) / "observations"),
                "SAGE_TRAJECTORY_STORE": str(Path(scratch) / "trajectory.jsonl"),
            },
        ),
    ):
        prior = session._CHANNEL_MARKER_DB_PATH
        try:
            session._CHANNEL_MARKER_DB_PATH = str(Path(scratch) / "sage.db")
            return asyncio.run(_replay(decision, mutation, decision_request_id))
        finally:
            session._CHANNEL_MARKER_DB_PATH = prior


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decision", choices=("reject", "accept"), default="reject")
    parser.add_argument("--mutation", choices=("none", "card", "action", "request"), default="none")
    parser.add_argument(
        "--decision-request-id",
        type=int,
        default=2,
        help="Native request ID carrying the decision; Mythic may return the original request ID",
    )
    args = parser.parse_args()
    if args.decision_request_id <= 0:
        parser.error("decision request ID must be positive")
    result = run_case(args.decision, args.mutation, args.decision_request_id)
    print(json.dumps(result, sort_keys=True))
    expected_dispatches = 1 if args.decision == "accept" and args.mutation == "none" else 0
    claim = result.get("durable_claim") or {}
    claim_holds = (
        (
            claim.get("matches_card") is True
            and claim.get("status") == "consumed"
            and claim.get("decision") == ("approve" if args.decision == "accept" else "deny")
        )
        if args.mutation == "none"
        else claim.get("matches_card") is not True
    )
    passed = (
        result["status"] == "replayed"
        and result["proposal_matches_recorded_shape"]
        and result["paused"]
        and result["dispatches_before_decision"] == 0
        and result["pending_saved"]
        and result["response_matches_pending"] == (args.mutation == "none")
        and claim_holds
        and len(result["dispatches"]) == expected_dispatches
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
