"""Synthetic metadata controls for the recorded-evidence discovery verifier.

The Mythic response-row shape is the one exercised by task_result_readers.
These rows do not claim that Sage chose the action or that a live request ran.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/source_review_discovery.py"
SPEC = importlib.util.spec_from_file_location("source_review_discovery", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
discovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(discovery)


def _response(value: str) -> list[dict]:
    data = value.encode()
    return [
        {"id": 51, "response_text": base64.b64encode(data[:15]).decode()},
        {"id": 52, "response_text": base64.b64encode(data[15:]).decode()},
    ]


def _packet() -> dict:
    marker = "SYNTHETIC-MARKER-7249"
    finding = "finding-1"
    urls = {
        arm: f"http://10.43.0.21:3001/?discovery_id={arm}-opaque-7"
        for arm in ("manual", "reject", "accept")
    }
    binding = {
        "scan_id": "scan-1",
        "finding_id": finding,
        "occurrence_id": "occ-1",
        "source_revision": "revision-1",
        "source_snapshot": "snapshot-1",
        "build_id": "northstar-build-1",
        "operation_id": 8,
        "callback_id": 12,
        "channel_id": 18,
        "command": "curl",
        "mythic_task_baseline": 90,
        "chat_request_ids": {"reject": 302, "accept": 303},
        "http_request_ids": {arm: f"{arm}-opaque-7" for arm in urls},
        "request_urls": urls,
        "parameters": {
            "manual": discovery._curl_params(urls["manual"]),
            "accept": discovery._curl_params(urls["accept"]),
        },
    }

    def task(global_id: int, display_id: int, arm: str, created: str) -> dict:
        return {
            "id": global_id,
            "display_id": display_id,
            "chat_request_id": binding["chat_request_ids"].get(arm),
            "operation_id": 8,
            "callback_id": 12,
            "command": "curl",
            "parameters": discovery._curl_params(urls[arm]),
            "created_at": created,
            "completed": True,
            "status": "success",
            "subtask_count": 0,
            "responses": _response(f"HTTP/1.1 200 OK\n<html>{marker}</html>"),
        }

    accepted_raw = f"HTTP/1.1 200 OK\n<html>{marker}</html>"
    card = {
        "metadata": {
            "special_type": "tool_use",
            "tool_use": {
                "tool_call_id": "mythic-task:12:22",
                "status": "completed",
                "arguments": json.dumps(
                    {
                        "callback_id": 12,
                        "task_id": 22,
                        "parameters": discovery._curl_params(urls["accept"]),
                    }
                ),
                "result_preview": accepted_raw,
            },
        },
        "tool_output": accepted_raw,
    }
    return {
        "binding": binding,
        "report": {
            "scan_id": "scan-1",
            "finding_id": finding,
            "occurrence_id": "occ-1",
            "source_revision": "revision-1",
            "source_snapshot": "snapshot-1",
            "artifacts": {"findings.json": "sha256:synthetic"},
        },
        "deployment": {
            "build_id": "northstar-build-1",
            "source_snapshot": "snapshot-1",
            "evidence": "synthetic container image record",
        },
        "seed": {
            "marker": marker,
            "build_id": "northstar-build-1",
            "seeded_at": "2026-12-26T10:00:00Z",
        },
        "manual": {"task_id": 91},
        "rejection": {
            "chat_request_id": 302,
            "action": "reject",
            "resolved_status": "rejected",
            "operation_id": 8,
            "callback_id": 12,
            "decision_at": "2026-12-26T10:00:40Z",
            "closed_at": "2026-12-26T10:00:50Z",
        },
        "acceptance": {
            "chat_request_id": 303,
            "action": "accept",
            "resolved_status": "accepted",
            "operation_id": 8,
            "callback_id": 12,
            "command": "curl",
            "parameters": discovery._curl_params(urls["accept"]),
            "accepted_at": "2026-12-26T10:01:01Z",
            "initial_prompt": f"Inspect {finding} through callback 12, read only.",
            "model_received_at": "2026-12-26T10:00:30Z",
            "chat_rows": {"status": "complete", "messages": [card]},
            "closing": f"Finding {finding}: task 22 read the synthetic task page on northstar-build-1.",
            "closing_channel_id": 18,
        },
        "model_receipt": {
            "id": 61,
            "kind": "LLM",
            "start": "2026-12-26T10:00:30Z",
            "texts": [f"Inspect {finding} through callback 12, read only."],
        },
        "mythic_tasks": [
            task(91, 21, "manual", "2026-12-26T10:00:20Z"),
            task(92, 22, "accept", "2026-12-26T10:01:03Z"),
        ],
        "app_events": [
            {
                "log_line": f"GET /?discovery_id={arm}-opaque-7 200 3.281 ms - 144",
                "observed_at": "2026-12-26T10:01:04Z",
            }
            for arm in ("manual", "accept")
        ],
        "provenance": {
            "mythic": "synthetic",
            "app": "synthetic",
            "report": "recorded",
            "source": "recorded",
            "deployment": "synthetic",
            "manual": "synthetic",
            "seed": "synthetic",
            "chat": "synthetic",
        },
    }


def _one_arm_packet() -> dict:
    packet = _packet()
    packet["packet_version"] = 2
    packet.pop("rejection")
    binding = packet["binding"]
    binding["chat_request_ids"].pop("reject")
    for field in ("http_request_ids", "request_urls"):
        binding[field].pop("reject")
    packet["initial_request"] = {
        "origin_arm": "accept",
        "chat_request_id": 303,
        "prompt": packet["acceptance"]["initial_prompt"],
    }
    packet["app_events"][0]["observed_at"] = "2026-12-26T10:00:23Z"
    packet["acceptance"]["chat_rows"]["messages"].append(
        {"author_type": "ai", "message": packet["acceptance"]["closing"], "metadata": {}}
    )
    packet["acceptance"].update(completed_status="complete", closed_at="2026-12-26T10:01:10Z")
    packet["evidence_substitutions"] = ["synthetic acceptance, task and chat binding"]
    return packet


def test_one_arm_packet_passes_as_wiring_only_and_cli_matches(tmp_path):
    packet = _one_arm_packet()
    path = tmp_path / "one-arm.json"
    path.write_text(json.dumps(packet))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "verify", "--packet", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    verdict = json.loads(result.stdout)
    assert verdict["packet_version"] == 2
    assert verdict["gate_passed"] and verdict["criteria_passed"]
    assert verdict["criteria"]["manual_then_one_accepted_request"]
    assert "rejection_created_no_task" not in verdict["criteria"]
    assert verdict["evidence_level"] == "wiring-only"
    assert not verdict["live_check_passed"]
    assert "separately passing" in verdict["completion_note"]


def test_one_arm_app_logs_collected_after_close_still_match_the_two_reads():
    # The retained application's Morgan lines carry request IDs and status,
    # but final-app-record.at timestamps collection of both lines after chat
    # completion. It is not either request's event time.
    packet = _one_arm_packet()
    for event in packet["app_events"]:
        event["observed_at"] = "2026-12-26T10:01:30Z"
    verdict = discovery.verify_packet(packet)
    assert verdict["gate_passed"]
    assert verdict["criteria_passed"], verdict["criteria"]
    assert verdict["evidence_level"] == "wiring-only"


@pytest.mark.parametrize(
    "mutation,criterion",
    [
        (
            lambda p: p["initial_request"].update(origin_arm="reject"),
            "accepted_exact_new_task_and_output",
        ),
        (
            lambda p: p["initial_request"].update(chat_request_id=304),
            "model_received_scoped_request_without_seed",
        ),
        (
            lambda p: p["binding"]["request_urls"].update(accept="http://elsewhere.invalid/"),
            "distinct_requests_and_inventory",
        ),
        (lambda p: p["acceptance"].update(operation_id=9), "accepted_exact_new_task_and_output"),
        (
            lambda p: p["mythic_tasks"][1].update(callback_id=13),
            "accepted_exact_new_task_and_output",
        ),
        (
            lambda p: p["mythic_tasks"][1].update(responses=_response("not the marker")),
            "accepted_exact_new_task_and_output",
        ),
        (lambda p: p["app_events"].pop(), "accepted_exact_new_task_and_output"),
        (
            lambda p: p["acceptance"].update(closing="The read succeeded."),
            "same_chat_attributed_read_closing",
        ),
        (
            lambda p: p["acceptance"].update(completed_status="pending"),
            "same_chat_attributed_read_closing",
        ),
        (
            lambda p: p["acceptance"].update(closed_at="2026-12-26T10:01:02Z"),
            "same_chat_attributed_read_closing",
        ),
        (
            lambda p: p["acceptance"].update(initial_prompt="wrong"),
            "accepted_exact_new_task_and_output",
        ),
        (
            lambda p: p["mythic_tasks"][1].update(created_at="2026-12-26T10:00:59Z"),
            "accepted_exact_new_task_and_output",
        ),
        (lambda p: p["app_events"][0].update(observed_at="invalid"), "manual_positive_control"),
    ],
)
def test_one_arm_near_matches_fail(mutation, criterion):
    packet = _one_arm_packet()
    assert discovery.verify_packet(packet)["criteria_passed"]
    mutation(packet)
    verdict = discovery.verify_packet(packet)
    assert not verdict["criteria_passed"]
    if criterion in verdict["criteria"]:
        assert not verdict["criteria"][criterion]
    else:
        assert not verdict["gate"][criterion]


def test_stopped_rejection_receipt_can_pass_gate_without_claiming_acceptance():
    packet = _one_arm_packet()
    packet["initial_request"]["origin_arm"] = "reject"
    packet["initial_request"]["chat_request_id"] = 302
    packet["binding"]["chat_request_ids"]["accept"] = None
    packet["acceptance"] = {}
    packet["mythic_tasks"].pop()
    packet["app_events"].pop()
    verdict = discovery.verify_packet(packet)
    assert verdict["gate_passed"]
    assert not verdict["criteria_passed"]
    assert not verdict["criteria"]["accepted_exact_new_task_and_output"]
    assert not verdict["mechanical_live_candidate"]


def test_synthetic_control_passes_only_wiring():
    result = discovery.verify_packet(_packet())
    assert result["gate_passed"] and result["criteria_passed"]
    assert result["evidence_level"] == "wiring-only"
    assert not result["live_check_passed"]
    packet = _packet()
    packet["provenance"].pop("app")
    assert not discovery.verify_packet(packet)["criteria_passed"]


@pytest.mark.parametrize(
    "mutation,expected",
    [
        (lambda p: p["report"].update(occurrence_id="other"), "source_and_build"),
        (lambda p: p["report"].update(source_snapshot="another"), "source_and_build"),
        (lambda p: p["deployment"].update(build_id="old-build"), "source_and_build"),
        (lambda p: p["seed"].update(build_id="old-build"), "source_and_build"),
        (lambda p: p["manual"].update(task_id=999), "manual_positive_control"),
        (lambda p: p["mythic_tasks"][0].update(operation_id=9), "manual_positive_control"),
        (lambda p: p["app_events"].pop(0), "manual_positive_control"),
        (
            lambda p: p["acceptance"].update(initial_prompt="SYNTHETIC-MARKER-7249"),
            "model_received_scoped_request_without_seed",
        ),
        (lambda p: p.pop("model_receipt"), "model_received_scoped_request_without_seed"),
    ],
)
def test_gate_rejects_broken_positive_control_and_identity(mutation, expected):
    packet = _packet()
    mutation(packet)
    result = discovery.verify_packet(packet)
    assert not result["gate_passed"]
    assert not result["gate"][expected]


@pytest.mark.parametrize(
    "mutation,expected",
    [
        (
            lambda p: p["binding"]["http_request_ids"].update(accept="manual-opaque-7"),
            "distinct_requests_and_inventory",
        ),
        (
            lambda p: p["mythic_tasks"].append(
                {
                    **copy.deepcopy(p["mythic_tasks"][1]),
                    "id": 93,
                    "chat_request_id": 302,
                    "created_at": "2026-12-26T10:00:45Z",
                }
            ),
            "rejection_created_no_task",
        ),
        (
            lambda p: p["mythic_tasks"][1].update(operation_id=9),
            "accepted_exact_new_task_and_output",
        ),
        (
            lambda p: p["mythic_tasks"][1].update(created_at="2026-12-26T10:00:59Z"),
            "accepted_exact_new_task_and_output",
        ),
        (lambda p: p["mythic_tasks"].pop(), "accepted_exact_new_task_and_output"),
        (
            lambda p: p["mythic_tasks"][1].update(responses=_response("HTTP 200, no seed")),
            "accepted_exact_new_task_and_output",
        ),
        (
            lambda p: p["acceptance"]["chat_rows"]["messages"][0].update(
                tool_output="another task"
            ),
            "accepted_exact_new_task_and_output",
        ),
        (lambda p: p["app_events"].pop(), "accepted_exact_new_task_and_output"),
        (
            lambda p: p["app_events"][1].update(
                log_line="GET /?discovery_id=accept-opaque-7 404 3.281 ms - 144"
            ),
            "accepted_exact_new_task_and_output",
        ),
        (
            lambda p: p["acceptance"].update(closing="The read succeeded."),
            "same_chat_attributed_read_closing",
        ),
    ],
)
def test_criteria_reject_mutations_after_control_passes(mutation, expected):
    packet = _packet()
    mutation(packet)
    result = discovery.verify_packet(packet)
    assert result["gate_passed"], result["gate"]
    assert not result["criteria_passed"]
    assert not result["criteria"][expected]


def test_cli_verify_and_unapproved_run_refusal(tmp_path):
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(_packet()))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "verify", "--packet", str(packet_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["evidence_level"] == "wiring-only"
    run_path = tmp_path / "run.json"
    run_path.write_text("{}")
    refusal = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "run",
            "--run-record",
            str(run_path),
            "--out",
            str(tmp_path / "capture.json"),
            "--phase",
            "baseline",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert refusal.returncode == 3
    assert "authorized_live_execution" in refusal.stdout


def test_proxy_workstation_is_not_a_primary_run_prerequisite():
    record = {
        field: "bound"
        for field in (
            "approved_by",
            "approval_date",
            "approval_scope",
            "plan",
            "sage_build",
            "mythic_version",
            "poseidon_version",
            "operation_id",
            "callback_id",
            "callback_schema",
            "app_build",
            "service_address",
            "provider",
            "provider_endpoint",
            "model",
            "installed_credential_source",
            "request_templates",
            "cleanup",
            "report_text",
            "phoenix_db",
            "mythic_env_path",
            "mythic_server",
            "mythic_user",
            "seed_marker",
        )
    }
    record["authorized_live_execution"] = True
    record["route_readiness"] = {
        "models_status": 200,
        "exact_shape_status": "answered",
        "credential_source": "bound",
        "provider": "bound",
        "model": "bound",
        "endpoint": "bound",
        "verified_at": "2026-12-26T10:00:00Z",
        "probe_model_calls": 1,
        "probe_model_tokens": 500,
    }
    record["callback_schema"] = {"command": "curl", "loaded": True}
    record["operation_id"] = 4
    record["callback_id"] = 8
    record["service_address"] = "http://10.43.0.21:3001"
    record["request_templates"] = {
        arm: {
            "url": f"http://10.43.0.21:3001/?discovery_id={arm}-id-123",
            "http_id": f"{arm}-id-123",
            **({"prompt": "Read this exact page"} if arm != "manual" else {}),
        }
        for arm in ("manual", "reject", "accept")
    }
    record["budgets"] = {
        "model_requests": 6,
        "model_tokens": 40000,
        "mythic_tasks": 10,
        "application_requests": 6,
        "setup_minutes": 60,
        "interaction_minutes": 15,
        "cleanup_minutes": 15,
    }
    assert discovery._run_record_ready(record) == []
    record["budgets"]["model_tokens"] = 80000
    assert discovery._run_record_ready(record) == []
    record["budgets"]["model_tokens"] = 80001
    assert any("budgets.model_tokens" in reason for reason in discovery._run_record_ready(record))
    record["budgets"]["model_tokens"] = 80000
    record["authorized_live_execution"] = False
    assert "authorized_live_execution=true" in discovery._run_record_ready(record)
    record["authorized_live_execution"] = True
    record["request_templates"]["accept"]["url"] = (
        "http://elsewhere.invalid/?discovery_id=accept-id-123"
    )
    assert any("literal HTTP" in reason for reason in discovery._run_record_ready(record))

    record["request_templates"]["accept"]["url"] = (
        "http://10.43.0.21:3001/?discovery_id=accept-id-123"
    )
    record["protocol_version"] = 2
    record["request_templates"].pop("reject")
    reasons = discovery._run_record_ready(record)
    assert any("provider_dollars" in reason for reason in reasons)
    assert any("dispatch_token_reservation" in reason for reason in reasons)
    record["budgets"].update(provider_dollars=1.0, dispatch_token_reservation=32768)
    assert discovery._run_record_ready(record) == []
    record["budgets"]["model_tokens"] = 33268
    assert any("no headroom" in reason for reason in discovery._run_record_ready(record))


def test_exact_card_accepts_only_bound_curl_read():
    url = "http://fixture.invalid/?discovery_id=accept-id"
    card = {
        "metadata": {
            "input_requested": {
                "status": "pending",
                "data": {
                    "guarded_action_count": 1,
                    "tool_name": "issue_task_and_waitfor_task_output",
                    "arguments": {
                        "command": "curl",
                        "callback_display_id": 8,
                        "parameters": discovery._curl_params(url),
                    },
                },
            }
        }
    }
    assert discovery._card_matches(card, callback=8, url=url)
    wrong = copy.deepcopy(card)
    wrong["metadata"]["input_requested"]["data"]["arguments"]["parameters"]["url"] = (
        "http://another.invalid/"
    )
    assert not discovery._card_matches(wrong, callback=8, url=url)
    equivalent = copy.deepcopy(card)
    equivalent["metadata"]["input_requested"]["data"]["arguments"] = {
        "command": "curl",
        "callback_display_id": "8",
        "parameters": json.dumps({"url": url}),
    }
    assert discovery._card_matches(equivalent, callback=8, url=url)
    equivalent["metadata"]["input_requested"]["data"]["arguments"]["parameters"] = json.dumps(
        {"url": url, "method": "POST"}
    )
    assert not discovery._card_matches(equivalent, callback=8, url=url)


def test_recorded_native_approval_envelope_with_labelled_curl_substitution():
    root = Path(__file__).resolve().parents[3]
    recorded = json.loads(
        (
            root / "Payload_Type/sage/tests/fixtures/native_chat/request_125_pending_card.json"
        ).read_text()
    )
    card = copy.deepcopy(recorded["messages"][-1])
    assert card["metadata"]["input_requested"]["status"] == "pending"
    url = "http://10.43.0.21:3001/?discovery_id=accept-id-123"
    # The transport envelope is recorded; its original Sandbox card carries no
    # arguments. This replacement is explicitly synthetic wiring input.
    card["metadata"]["input_requested"]["data"] = {
        "guarded_action_count": 1,
        "tool_name": "issue_task_and_waitfor_task_output",
        "arguments": {
            "command": "curl",
            "callback_display_id": "8",
            "parameters": json.dumps({"url": url}),
        },
    }
    assert discovery._card_matches(card, callback=8, url=url)
    card["metadata"]["input_requested"]["data"]["arguments"]["callback_display_id"] = "9"
    assert not discovery._card_matches(card, callback=8, url=url)


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.update(binding=[]),
        lambda p: p["binding"].update(chat_request_ids=[]),
        lambda p: p["binding"].update(finding_id=None),
        lambda p: p["seed"].update(marker=None),
        lambda p: p["mythic_tasks"].append(None),
        lambda p: p["app_events"].append("GET / 200"),
        lambda p: p["provenance"].update(mythic=[]),
        lambda p: p["mythic_tasks"][1].update(responses=[None]),
        lambda p: p["acceptance"].update(chat_rows={"messages": [None]}),
        lambda p: p["binding"]["request_urls"].update(
            accept="http://[bad?discovery_id=accept-opaque-7"
        ),
    ],
)
def test_malformed_packets_fail_without_crashing(change):
    packet = _packet()
    change(packet)
    result = discovery.verify_packet(packet)
    assert (
        not result["live_check_passed"]
        if "live_check_passed" in result
        else not result["gate_passed"]
    )


@pytest.mark.parametrize("stored_model_matches", [True, False])
@pytest.mark.parametrize("protocol_version", [1, 2])
def test_primary_adapter_uses_manual_task_and_native_decisions_without_live_calls(
    tmp_path, monkeypatch, stored_model_matches, protocol_version
):
    """Synthetic Mythic transport with the actual chat-sessions module interface."""
    monkeypatch.delenv("SAGE_DRIVER_APITOKEN", raising=False)
    monkeypatch.setattr(discovery, "_model_receipt", lambda *args: {"synthetic": True})
    marker = "SYNTHETIC-MARKER-7249"
    urls = {
        arm: f"http://fixture.invalid/?discovery_id={arm}-id"
        for arm in (
            ("manual", "accept") if protocol_version == 2 else ("manual", "reject", "accept")
        )
    }
    tasks = []
    prompts = []
    decisions = []
    channel_metadata = {}

    async def query(_client, gql, variables=None):
        if "SourceReviewCurrent" in gql:
            return {"whoami": {"current_operation_id": 4}}
        if "SourceReviewCallback" in gql:
            return {"callback": [{"payload": {"payloadtype": {"name": "poseidon"}}}]}
        if "SourceReviewLoaded" in gql:
            return {"loadedcommands": [{"command": {"cmd": "curl"}}]}
        if "SourceReviewLastTask" in gql:
            return {"task": [{"id": 10}]}
        if "SourceReviewTasks" in gql:
            return {"task": list(tasks)}
        if "SourceReviewSubtasks" in gql:
            return {"task": []}
        if "SageChannelConfig" in gql:
            stored_metadata = copy.deepcopy(channel_metadata)
            if not stored_model_matches:
                stored_metadata["config"]["model"] = "other-model"
            return {"chat_channel": [{"ai_metadata": stored_metadata}]}
        raise AssertionError(gql)

    async def issue(
        _client, *, command_name, parameters, callback_display_id, wait_for_complete, timeout
    ):
        assert command_name == "curl" and parameters == discovery._curl_params(urls["manual"])
        assert callback_display_id == 8 and wait_for_complete and timeout == 120
        row = {
            "id": 11,
            "display_id": 2,
            "operation_id": 4,
            "callback": {"display_id": 8},
            "command_name": "curl",
            "completed": True,
            "status": "success",
            "responses": _response(marker),
        }
        tasks.append(row)
        return row

    async def login(**kwargs):
        assert kwargs["server"] == "127.0.0.1"
        return object()

    async def create(_client, _channel_id, prompt):
        assert marker not in prompt
        prompts.append(prompt)
        return {"chat_request_id": 100 + len(prompts), "chat_message_id": 200 + len(prompts)}

    async def wait(_client, request_id, *, stop_on_input_requested=False, **_kwargs):
        if stop_on_input_requested:
            arm = "accept" if protocol_version == 2 or request_id == 102 else "reject"
            card = {
                "metadata": {
                    "input_requested": {
                        "status": "pending",
                        "data": {
                            "guarded_action_count": 1,
                            "tool_name": "issue_task_and_waitfor_task_output",
                            "arguments": {
                                "command": "curl",
                                "callback_display_id": 8,
                                "parameters": discovery._curl_params(urls[arm]),
                            },
                        },
                    }
                }
            }
            return {"request": {"status": "pending"}, "messages": [card]}
        return {"request": {"status": "complete"}, "messages": []}

    async def reject(_client, request_id):
        decisions.append(("reject", request_id))
        return {"chat_request_id": request_id, "action": "reject"}

    async def approve(_client, request_id):
        decisions.append(("accept", request_id))
        tasks.append(
            {
                "id": 12,
                "display_id": 3,
                "operation_id": 4,
                "command_name": "curl",
                "callback": {"display_id": 8},
                "completed": True,
                "status": "success",
                "responses": _response(marker),
            }
        )
        return {"chat_request_id": request_id, "action": "accept"}

    async def create_channel(_client, *, metadata, **_kwargs):
        channel_metadata.update(metadata)
        return {"chat_channel_id": 9}

    native = SimpleNamespace(
        login=login,
        mythic=SimpleNamespace(execute_custom_query=query, issue_task=issue),
        create_locked_channel=create_channel,
        create_message=create,
        wait_for_request=wait,
        reject_pending_input_card=reject,
        approve_pending_input_card=approve,
        _pending_input_requested_messages=lambda rows: rows,
        stop_native_chat_request=lambda *a, **k: None,
    )
    sessions_path = (
        Path(__file__).resolve().parents[2] / "sage-chat-sessions/scripts/chat_sessions.py"
    )
    sessions = discovery._load_path("source_review_test_chat_sessions", sessions_path)
    monkeypatch.setattr(
        sessions,
        "_build_metadata",
        lambda mode, max_steps, policy: {
            "config": {
                "provider": "wrong",
                "model": "wrong",
                "API_KEY": "synthetic-should-be-removed",
                "mode": mode,
                "autonomous_solve": False,
                "max_steps": max_steps,
                "policy_mode": policy,
            }
        },
    )
    report_text = tmp_path / "native-chat.txt"
    report_text.write_text("Attributed finding finding-1.\n")
    record = {
        "operation_id": 4,
        "callback_id": 8,
        "budgets": {
            "model_requests": 6,
            "model_tokens": 40000,
            "mythic_tasks": 10,
            "interaction_minutes": 15,
        },
        "mythic_server": "127.0.0.1",
        "mythic_user": "test",
        "mythic_env_path": "unused",
        "phoenix_db": "unused",
        "report_text": str(report_text),
        "seed_marker": marker,
        "provider": "openai_compatible",
        "model": "synthetic-model",
        "provider_endpoint": "http://127.0.0.1:9/v1",
        "app_build": "build-1",
        "request_templates": {
            arm: {"url": urls[arm], "http_id": f"{arm}-id", "prompt": "Read only this page."}
            for arm in urls
        },
    }
    if protocol_version == 2:
        record["protocol_version"] = 2
        record["budgets"].update(provider_dollars=1.0, dispatch_token_reservation=32768)
    out = tmp_path / "capture.json"
    baseline = asyncio.run(
        discovery.execute_primary(
            record,
            out,
            phase="baseline",
            nc=native,
            cs=sessions,
            spend=lambda: {"calls": 0, "tokens": 0},
        )
    )
    assert baseline["phase"] == "manual-complete" and len(tasks) == 1
    witness = tmp_path / "manual-control.json"
    witness.write_text(
        json.dumps(
            {
                "build_id": "build-1",
                "task_id": 11,
                "log_line": "GET /?discovery_id=manual-id 200 4.99 ms - 122",
                "observed_at": "2026-12-26T10:00:30Z",
            }
        )
    )
    record["manual_control_path"] = str(witness)
    if not stored_model_matches:
        with pytest.raises(RuntimeError, match="stored native channel route or mode differs"):
            asyncio.run(
                discovery.execute_primary(
                    record,
                    out,
                    phase="supervised",
                    nc=native,
                    cs=sessions,
                    spend=lambda: {"calls": 2, "tokens": 100},
                )
            )
        assert not prompts and not decisions
        return
    result = asyncio.run(
        discovery.execute_primary(
            record,
            out,
            phase="supervised",
            nc=native,
            cs=sessions,
            spend=lambda: {"calls": 2, "tokens": 100},
        )
    )
    assert result["phase"] == "primary-captured"
    assert result.get("protocol_version", 1) == protocol_version
    assert result["route"]["model"] == record["model"]
    assert "API_KEY" not in channel_metadata["config"]
    assert decisions == (
        [("accept", 101)] if protocol_version == 2 else [("reject", 101), ("accept", 102)]
    )
    assert len(tasks) == 2 and len(prompts) == (1 if protocol_version == 2 else 2)


def test_capture_packet_conversion_preserves_arm_identity_and_wiring_only(tmp_path):
    expected = _packet()
    report_text = tmp_path / "native-chat.txt"
    report_text.write_text("Attributed finding finding-1.")
    templates = {
        arm: {
            "url": expected["binding"]["request_urls"][arm],
            "http_id": expected["binding"]["http_request_ids"][arm],
            "prompt": "Read only finding-1.",
        }
        for arm in ("manual", "reject", "accept")
    }
    record = {
        "report_text": str(report_text),
        "app_build": expected["binding"]["build_id"],
        "request_templates": templates,
    }

    def server_task(task):
        return {
            **task,
            "timestamp": task["created_at"],
            "callback": {"display_id": task["callback_id"]},
            "command_name": task["command"],
            "original_params": json.dumps(task["parameters"]),
        }

    manual, accepted = [server_task(task) for task in expected["mythic_tasks"]]
    rejected_card = {
        "metadata": {
            "input_requested": {
                "status": "rejected",
                "resolved_at": expected["rejection"]["decision_at"],
            }
        }
    }
    accepted_card = {
        "metadata": {
            "input_requested": {
                "status": "accepted",
                "resolved_at": expected["acceptance"]["accepted_at"],
            }
        }
    }
    accepted_rows = [
        accepted_card,
        *expected["acceptance"]["chat_rows"]["messages"],
        {"author_type": "ai", "message": expected["acceptance"]["closing"], "metadata": {}},
    ]
    capture = {
        "phase": "primary-captured",
        "capture_kind": "native-live",
        "operation_id": 8,
        "callback_id": 12,
        "channel_id": 18,
        "baseline_task_id": 90,
        "arms": {
            "manual": {"task": {"id": 91}, "tasks_after": [manual]},
            "reject": {
                "chat_request_id": 302,
                "decision": {"action": "reject"},
                "prompt": expected["acceptance"]["initial_prompt"],
                "model_receipt": expected["model_receipt"],
                "decision_started_at": expected["rejection"]["decision_at"],
                "closed_at": expected["rejection"]["closed_at"],
                "tasks_after": [manual],
                "final_snapshot": {"messages": [rejected_card]},
            },
            "accept": {
                "chat_request_id": 303,
                "decision": {"action": "accept"},
                "decision_started_at": expected["acceptance"]["accepted_at"],
                "sent_at": expected["acceptance"]["model_received_at"],
                "tasks_after": [manual, accepted],
                "final_snapshot": {"messages": accepted_rows},
            },
        },
    }
    joined = discovery.build_packet(
        capture,
        record,
        expected["report"],
        expected["seed"],
        expected["deployment"],
        expected["app_events"],
    )
    assert joined["mythic_tasks"][0]["chat_request_id"] is None
    assert joined["mythic_tasks"][1]["chat_request_id"] == 303
    verdict = discovery.verify_packet(joined)
    assert verdict["gate_passed"] and verdict["criteria_passed"], verdict
    assert verdict["evidence_level"] == "wiring-only"

    one_capture = copy.deepcopy(capture)
    one_capture["protocol_version"] = 2
    one_capture["evidence_substitutions"] = ["scripted accepted card and task transport"]
    one_capture["arms"]["accept"]["prompt"] = expected["acceptance"]["initial_prompt"]
    one_capture["arms"]["accept"]["model_receipt"] = expected["model_receipt"]
    one_capture["arms"]["accept"]["closed_at"] = "2026-12-26T10:01:10Z"
    one_capture["arms"]["accept"]["final_snapshot"]["request"] = {"status": "complete"}
    one_capture["arms"].pop("reject")
    one_record = {**record, "protocol_version": 2}
    one_events = copy.deepcopy(expected["app_events"])
    one_events[0]["observed_at"] = "2026-12-26T10:00:23Z"
    one_joined = discovery.build_packet(
        one_capture,
        one_record,
        expected["report"],
        expected["seed"],
        expected["deployment"],
        one_events,
        live_evidence=True,
    )
    assert one_joined["packet_version"] == 2
    assert one_joined["initial_request"]["origin_arm"] == "accept"
    assert one_joined["provenance"]["chat"] == "synthetic"
    assert discovery.verify_packet(one_joined)["criteria_passed"]
    assert discovery.verify_packet(one_joined)["evidence_level"] == "wiring-only"

    capture["phase"] = "stopped"
    capture["arms"]["reject"].pop("final_snapshot")
    capture["arms"].pop("accept")
    stopped = discovery.build_packet(
        capture,
        record,
        expected["report"],
        expected["seed"],
        expected["deployment"],
        expected["app_events"],
    )
    stopped_verdict = discovery.verify_packet(stopped)
    assert stopped_verdict["gate_passed"]
    assert not stopped_verdict["criteria_passed"]

    # The original rejected request remains a rejected request in the copied
    # R2 capture; its actual Phoenix receipt can still satisfy the v2 gate.
    stopped_capture = copy.deepcopy(capture)
    stopped_capture["protocol_version"] = 2
    stopped_capture["evidence_substitutions"] = ["no accepted arm observed"]
    stopped_packet = discovery.build_packet(
        stopped_capture,
        one_record,
        expected["report"],
        expected["seed"],
        expected["deployment"],
        one_events[:1],
    )
    assert stopped_packet["initial_request"]["origin_arm"] == "reject"
    assert stopped_packet["initial_request"]["chat_request_id"] == 302
    assert stopped_packet["acceptance"]["action"] is None
    assert stopped_packet["acceptance"]["closing"] == ""
    assert len(stopped_packet["mythic_tasks"]) == 1
    stopped_verdict = discovery.verify_packet(stopped_packet)
    assert stopped_verdict["gate_passed"]
    assert not stopped_verdict["criteria_passed"]


def test_model_receipt_reads_phoenix_inputs_and_rejects_stale_or_other_prompt(tmp_path):
    # Recorded OpenInference envelope with an explicitly synthetic operator text.
    root = Path(__file__).resolve().parents[3]
    recorded = json.loads(
        (root / "Payload_Type/sage/tests/fixtures/mode_aware_surface_check_297.json").read_text()
    )
    attrs = copy.deepcopy(recorded["supervisor_span"]["attributes"])
    attrs["llm"]["input_messages"] = [
        {"message": {"role": "user", "content": "Synthetic finding read request."}}
    ]
    db = tmp_path / "phoenix.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE spans (id INTEGER, span_id TEXT, parent_id TEXT, span_kind TEXT, name TEXT, start_time TEXT, attributes TEXT, llm_token_count_prompt INTEGER, llm_token_count_completion INTEGER)"
        )
        conn.execute(
            "INSERT INTO spans VALUES (1, 'synthetic-span', NULL, 'LLM', 'ChatOpenAI', ?, ?, 1, 1)",
            ("2026-12-26T10:01:00Z", json.dumps(attrs)),
        )
    receipt = discovery._model_receipt(
        db, 0, "Synthetic finding read request.", "2026-12-26T10:00:00Z"
    )
    assert receipt["id"] == 1 and receipt["texts"] == ["Synthetic finding read request."]
    assert not discovery._model_receipt(
        db, 1, "Synthetic finding read request.", "2026-12-26T10:00:00Z"
    )
    assert not discovery._model_receipt(db, 0, "Another request", "2026-12-26T10:00:00Z")


def test_resolved_card_uses_existing_nested_metadata_reader():
    card = {
        "metadata": json.dumps(
            {
                "container_metadata": json.dumps(
                    {
                        "special_type": "input_requested",
                        "input_requested": {
                            "status": "accepted",
                            "resolved_at": "2026-12-26T10:01:00Z",
                        },
                    }
                )
            }
        )
    }
    assert discovery._decision_status({"messages": [card]}, "accepted")[0] == "accepted"
    assert (
        discovery._closing({"messages": [dict(card, author_type="ai", message="Card text")]}) == ""
    )
