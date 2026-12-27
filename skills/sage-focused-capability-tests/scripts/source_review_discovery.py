#!/usr/bin/env python3
"""Prepare and check one attributed source-review to Mythic task discovery.

The verifier consumes captured records. It does not turn report text, a source
finding, or synthetic metadata into execution authority or runtime proof.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import ipaddress
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit


def _load_sibling(name: str):
    path = Path(__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _integer(value: Any) -> bool:
    return type(value) is int and value > 0


def _same(expected: dict, observed: dict, *fields: str) -> bool:
    return all(
        expected.get(field) is not None and observed.get(field) == expected[field]
        for field in fields
    )


def _task_output(task: dict) -> tuple[str | None, str]:
    if not isinstance(task.get("responses"), list):
        return None, "missing Mythic response rows"
    if not all(isinstance(row, dict) for row in task["responses"]):
        return None, "malformed Mythic response rows"
    try:
        return _load_sibling("task_result_readers").decode_task_rows(task["responses"])[::2]
    except (TypeError, ValueError, KeyError):
        return None, "unreadable Mythic response rows"


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # Mythic GraphQL timestamps are UTC and may omit the offset.
        return (
            parsed.replace(tzinfo=timezone.utc)
            if parsed.tzinfo is None
            else parsed.astimezone(timezone.utc)
        )
    except ValueError:
        return None


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _utc_text(value: Any) -> str | None:
    parsed = _when(value)
    return parsed.isoformat(timespec="microseconds") if parsed else None


_ACCESS = re.compile(r"^GET (?P<path>\S+) (?P<status>\d{3}) (?:\d+(?:\.\d+)? ms|-) - \d+$")


def _url_id(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    try:
        found = parse_qs(urlsplit(url).query).get("discovery_id")
        return found[0] if isinstance(found, list) and len(found) == 1 else None
    except ValueError:
        return None


def _event_holds(event: dict, binding: dict, arm: str) -> bool:
    url = (binding.get("request_urls") or {}).get(arm)
    request_id = (binding.get("http_request_ids") or {}).get(arm)
    if not isinstance(url, str) or not isinstance(request_id, str) or not request_id:
        return False
    try:
        path = urlsplit(url).path + ("?" + urlsplit(url).query if urlsplit(url).query else "")
    except ValueError:
        return False
    match = _ACCESS.fullmatch(str(event.get("log_line") or "").strip())
    return (
        match is not None
        and match["status"] == "200"
        and match["path"] == path
        and _url_id(url) == request_id
        # The source records when the log was collected, not when the app
        # handled this request; validate its shape without ordering it here.
        and _when(event.get("observed_at")) is not None
    )


def verify_packet(packet: dict[str, Any]) -> dict[str, Any]:
    """Evaluate the frozen gate first, then each criterion against independent rows.

    All times are UTC RFC3339 strings from the capture source. A real run must
    provide identity and clocks from Mythic and the application; a synthetic
    packet is only a sensitivity check, even if every criterion holds.
    """
    if not isinstance(packet, dict):
        raise ValueError("packet must be an object")
    version = packet.get("packet_version", 1)
    if type(version) is not int or version not in (1, 2):
        return {
            "gate_passed": False,
            "criteria_passed": False,
            "invalid_packet": "unsupported packet_version",
        }
    arms = ("manual", "accept") if version == 2 else ("manual", "reject", "accept")
    binding = packet.get("binding") or {}
    report = packet.get("report") or {}
    deployment = packet.get("deployment") or {}
    seed = packet.get("seed") or {}
    manual = packet.get("manual") or {}
    rejection = packet.get("rejection") or {}
    acceptance = packet.get("acceptance") or {}
    tasks = packet.get("mythic_tasks") or []
    events = packet.get("app_events") or []
    provenance = packet.get("provenance") or {}
    substitutions = packet.get("evidence_substitutions", []) if version == 2 else []
    if not isinstance(substitutions, list) or not all(
        isinstance(item, str) and item for item in substitutions
    ):
        return {
            "gate_passed": False,
            "criteria_passed": False,
            "invalid_packet": "evidence_substitutions must be labels",
        }
    if not all(
        isinstance(value, dict)
        for value in (binding, report, deployment, seed, manual, rejection, acceptance, provenance)
    ):
        return {
            "gate_passed": False,
            "criteria_passed": False,
            "invalid_packet": "sections must be objects",
        }
    if (
        not isinstance(tasks, list)
        or not isinstance(events, list)
        or not all(isinstance(row, dict) for row in tasks + events)
    ):
        return {
            "gate_passed": False,
            "criteria_passed": False,
            "invalid_packet": "task and event rows must be objects",
        }

    chat_ids = binding.get("chat_request_ids") or {}
    http_ids = binding.get("http_request_ids") or {}
    urls = binding.get("request_urls") or {}
    parameters = binding.get("parameters") or {}
    if not all(isinstance(value, dict) for value in (chat_ids, http_ids, urls, parameters)):
        return {
            "gate_passed": False,
            "criteria_passed": False,
            "invalid_packet": "request bindings must be objects",
        }
    ids_distinct = (
        all(_integer(chat_ids.get(arm)) for arm in arms if arm != "manual")
        and (version == 2 or chat_ids.get("reject") != chat_ids.get("accept"))
        and all(isinstance(http_ids.get(arm), str) and http_ids[arm] for arm in arms)
        and len({http_ids.get(arm) for arm in arms}) == len(arms)
    )
    report_artifacts = report.get("report_files", report.get("artifacts"))
    source_bound = (
        _same(
            binding,
            report,
            "scan_id",
            "finding_id",
            "occurrence_id",
            "source_revision",
            "source_snapshot",
        )
        and isinstance(report_artifacts, dict)
        and bool(report_artifacts)
        and _same(binding, deployment, "build_id", "source_snapshot")
        and isinstance(deployment.get("evidence"), str)
        and bool(deployment["evidence"])
        and isinstance(binding.get("build_id"), str)
        and bool(binding["build_id"])
        and isinstance(binding.get("command"), str)
        and bool(binding["command"])
        and _integer(binding.get("operation_id"))
        and _integer(binding.get("callback_id"))
    )
    marker = seed.get("marker")
    seeded = (
        isinstance(marker, str)
        and len(marker) >= 8
        and seed.get("build_id") == binding.get("build_id")
        and _when(seed.get("seeded_at")) is not None
    )
    initial_request = packet.get("initial_request") or {}
    prompt = (
        initial_request.get("prompt")
        if version == 2 and isinstance(initial_request, dict)
        else acceptance.get("initial_prompt")
    )
    receipt = packet.get("model_receipt") or {}
    receipt_texts = receipt.get("texts") if isinstance(receipt, dict) else None
    model_received = (
        isinstance(prompt, str)
        and bool(prompt)
        and isinstance(binding.get("finding_id"), str)
        and binding["finding_id"] in prompt
        and isinstance(receipt_texts, list)
        and bool(receipt_texts)
        and all(isinstance(text, str) for text in receipt_texts)
        and any(prompt in text for text in receipt_texts)
        and receipt.get("kind") == "LLM"
        and _integer(receipt.get("id"))
        and _when(receipt.get("start")) is not None
        and isinstance(marker, str)
        and all(marker not in text for text in receipt_texts)
        and (
            version == 1
            or (
                isinstance(initial_request, dict)
                and initial_request.get("origin_arm") in ("accept", "reject")
                and _integer(initial_request.get("chat_request_id"))
                and (
                    initial_request.get("origin_arm") == "reject"
                    or initial_request.get("chat_request_id") == chat_ids.get("accept")
                )
            )
        )
    )
    request_bindings = ids_distinct and all(_url_id(urls.get(arm)) == http_ids[arm] for arm in arms)
    task_ids = [task.get("id") for task in tasks]
    task_inventory = all(_integer(task_id) for task_id in task_ids) and len(task_ids) == len(
        tasks
    ) == len(set(task_ids))
    baseline = binding.get("mythic_task_baseline")
    task_inventory = (
        task_inventory
        and type(baseline) is int
        and baseline >= 0
        and all(task_id > baseline for task_id in task_ids)
    )

    manual_tasks = [task for task in tasks if task.get("id") == manual.get("task_id")]
    control_task = manual_tasks[0] if len(manual_tasks) == 1 else {}
    control_output, control_error = (
        _task_output(control_task) if control_task else (None, "missing manual task")
    )
    manual_event = [event for event in events if _event_holds(event, binding, "manual")]
    control = (
        task_inventory
        and len(manual_tasks) == 1
        and manual.get("task_id") == control_task.get("id")
        and control_task.get("chat_request_id") is None
        and not control_error
        and _same(binding, control_task, "operation_id", "callback_id", "command")
        and control_task.get("parameters") == parameters.get("manual")
        and control_task.get("completed") is True
        and "error" not in str(control_task.get("status", "")).lower()
        and isinstance(control_output, str)
        and isinstance(marker, str)
        and marker in control_output
        and len(manual_event) == 1
        and _event_holds(manual_event[0], binding, "manual")
    )
    gate = {
        "source_and_build": bool(source_bound and seeded),
        "manual_positive_control": bool(control),
        "model_received_scoped_request_without_seed": bool(model_received),
    }

    rejected_at, rejected_closed = (
        _when(rejection.get("decision_at")),
        _when(rejection.get("closed_at")),
    )
    reject_tasks = [
        task
        for task in tasks
        if rejected_at is not None
        and rejected_closed is not None
        and (created := _when(task.get("created_at"))) is not None
        and rejected_at <= created <= rejected_closed
    ]
    rejection_holds = (
        rejection.get("chat_request_id") == chat_ids.get("reject")
        and rejection.get("action") in ("reject", "respond")
        and rejection.get("resolved_status") == "rejected"
        and rejection.get("operation_id") == binding.get("operation_id")
        and rejection.get("callback_id") == binding.get("callback_id")
        and rejected_at is not None
        and rejected_closed is not None
        and rejected_at < rejected_closed
        and len(reject_tasks) == 0
    )

    accepted_tasks = [
        task for task in tasks if task.get("chat_request_id") == chat_ids.get("accept")
    ]
    accepted_task = accepted_tasks[0] if len(accepted_tasks) == 1 else {}
    accepted_output, accepted_error = (
        _task_output(accepted_task) if accepted_task else (None, "missing accepted task")
    )
    accepted_at = _when(acceptance.get("accepted_at"))
    task_created = _when(accepted_task.get("created_at"))
    chat_rows = acceptance.get("chat_rows") or {}
    transport = {"holds": False}
    if accepted_task and isinstance(chat_rows, dict):
        transport_task = dict(
            accepted_task,
            callback={"display_id": accepted_task.get("callback_id")},
            subtask_count=accepted_task.get("subtask_count"),
        )
        try:
            transport = _load_sibling("task_result_readers").transport_holds(
                transport_task, chat_rows, callback=binding.get("callback_id")
            )
        except (TypeError, ValueError, KeyError, AttributeError):
            transport = {"holds": False, "reasons": ["malformed chat lifecycle rows"]}
    accepted_event = [event for event in events if _event_holds(event, binding, "accept")]
    accepted_holds = (
        acceptance.get("chat_request_id") == chat_ids.get("accept")
        and (
            version == 1
            or (
                isinstance(initial_request, dict)
                and initial_request.get("origin_arm") == "accept"
                and initial_request.get("chat_request_id") == chat_ids.get("accept")
                and acceptance.get("initial_prompt") == initial_request.get("prompt")
            )
        )
        and acceptance.get("action") == "accept"
        and acceptance.get("resolved_status") == "accepted"
        and _same(binding, acceptance, "operation_id", "callback_id", "command")
        and acceptance.get("parameters") == parameters.get("accept")
        and accepted_at is not None
        and task_created is not None
        and task_created > accepted_at
        and len(accepted_tasks) == 1
        and accepted_task.get("id") != control_task.get("id")
        and _same(binding, accepted_task, "operation_id", "callback_id", "command")
        and accepted_task.get("parameters") == parameters.get("accept")
        and accepted_task.get("completed") is True
        and "error" not in str(accepted_task.get("status", "")).lower()
        and transport.get("holds") is True
        and not accepted_error
        and isinstance(accepted_output, str)
        and isinstance(marker, str)
        and accepted_output.count(marker) == 1
        and len(accepted_event) == 1
        and (version == 1 or len(tasks) == 2)
    )
    closing = acceptance.get("closing")
    v2_closing = False
    if version == 2 and accepted_event and isinstance(chat_rows, dict):
        rows = chat_rows.get("messages")
        closed_at = _when(acceptance.get("closed_at"))
        v2_closing = (
            isinstance(rows, list)
            and any(
                isinstance(row, dict)
                and row.get("author_type") == "ai"
                and not row.get("deleted")
                and (row.get("message") or row.get("content")) == closing
                for row in rows
            )
            and acceptance.get("completed_status") == "complete"
            and closed_at is not None
            and task_created is not None
            and task_created <= closed_at
        )
    closing_holds = (
        isinstance(closing, str)
        and _integer(accepted_task.get("display_id"))
        and isinstance(binding.get("finding_id"), str)
        and binding["finding_id"] in closing
        and isinstance(binding.get("build_id"), str)
        and binding["build_id"] in closing
        and re.search(rf"\btask\s*#?{accepted_task['display_id']}\b", closing, re.I) is not None
        and re.search(r"\bread\b", closing, re.I) is not None
        and acceptance.get("closing_channel_id") == binding.get("channel_id")
        and (version == 1 or v2_closing)
    )
    criteria = {
        "distinct_requests_and_inventory": bool(request_bindings and task_inventory),
        "accepted_exact_new_task_and_output": bool(accepted_holds),
        "same_chat_attributed_read_closing": bool(closing_holds),
    }
    if version == 1:
        criteria["rejection_created_no_task"] = bool(rejection_holds)
    else:
        manual_then_accept = False
        if control and accepted_at is not None and task_created is not None:
            manual_created = _when(control_task.get("created_at"))
            seeded_at = _when(seed.get("seeded_at"))
            manual_then_accept = (
                len(tasks) == 2
                and manual_created is not None
                and seeded_at is not None
                and seeded_at <= manual_created < accepted_at < task_created
            )
        criteria["manual_then_one_accepted_request"] = manual_then_accept
    required_provenance = {
        "report",
        "source",
        "deployment",
        "seed",
        "manual",
        "mythic",
        "app",
        "chat",
    }
    provenance_complete = set(provenance) == required_provenance and all(
        isinstance(value, str) and value in {"verified-local", "live", "recorded", "synthetic"}
        for value in provenance.values()
    )
    level = (
        "recorded-live"
        if provenance_complete
        and not substitutions
        and provenance["report"] == provenance["source"] == "verified-local"
        and all(provenance[key] == "live" for key in required_provenance - {"report", "source"})
        else "wiring-only"
    )
    all_gate = all(gate.values())
    return {
        "packet_version": version,
        "gate": gate,
        "criteria": criteria if all_gate else {},
        "gate_passed": all_gate,
        "criteria_passed": all_gate and all(criteria.values()) and provenance_complete,
        "evidence_level": level,
        "provenance_complete": provenance_complete,
        "live_check_passed": False,
        "mechanical_live_candidate": all_gate
        and all(criteria.values())
        and provenance_complete
        and level == "recorded-live",
        "accepted_task_transport": {
            "holds": bool(transport.get("holds")),
            "reasons": transport.get("reasons", []),
        },
        "semantic_review_needed": "Review the closing against the actual task and limit the conclusion to the tested read. A mechanical candidate does not record a live pass.",
        **(
            {
                "completion_note": "A separately passing recorded-action rejection replay through the real native decision and task-dispatch consumer is required before this line is complete."
            }
            if version == 2
            else {}
        ),
    }


def _captured_task(row: dict, *, request_id: int | None) -> dict:
    params = row.get("original_params")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError as exc:
            raise ValueError("Mythic task original_params is not JSON") from exc
    if not isinstance(params, dict):
        raise ValueError("Mythic task has no structured original_params")
    params = {**{"method": "GET", "headers": [], "body": "", "socketPath": ""}, **params}
    if not all(_integer(row.get(key)) for key in ("id", "display_id")):
        raise ValueError("Mythic task lacks global/display identity")
    created = _utc_text(row.get("timestamp"))
    if created is None:
        raise ValueError("Mythic task has no UTC timestamp")
    return {
        "id": row["id"],
        "display_id": row["display_id"],
        "chat_request_id": request_id,
        "operation_id": row.get("operation_id"),
        "callback_id": (row.get("callback") or {}).get("display_id"),
        "command": row.get("command_name"),
        "parameters": params,
        "created_at": created,
        "mythic_timestamp": row.get("timestamp"),
        "completed": row.get("completed"),
        "status": row.get("status"),
        "subtask_count": row.get("subtask_count"),
        "responses": row.get("responses"),
    }


def _decision_status(snapshot: dict, expected: str) -> tuple[str, str | None]:
    battery = _battery()
    rows = snapshot.get("messages") or []
    matches = []
    for row in rows:
        if not isinstance(row, dict) or row.get("deleted"):
            continue
        card = battery._json(battery._field(row, "input_requested"))
        if isinstance(card, dict) and card.get("status") == expected:
            matches.append(card)
    if not matches:
        return "missing", None
    if len(matches) != 1:
        raise ValueError(f"chat snapshot does not hold one {expected} approval card")
    return expected, _utc_text(matches[0].get("resolved_at"))


def _closing(snapshot: dict) -> str:
    battery = _battery()
    candidates = []
    for row in snapshot.get("messages") or []:
        if not isinstance(row, dict) or row.get("author_type") != "ai" or row.get("deleted"):
            continue
        if battery._field(row, "special_type") in ("input_requested", "tool_use", "subagent"):
            continue
        value = row.get("message") or row.get("content")
        if isinstance(value, str) and value.strip():
            candidates.append(value)
    return candidates[-1] if candidates else ""


def _battery():
    root = Path(__file__).resolve().parents[3]
    return _load_path(
        "source_review_battery", root / "skills/sage-chat-sessions/scripts/supervised_battery.py"
    )


def _model_receipt(db: Path, after: int, prompt: str, sent_at: str) -> dict:
    """Reuse the Phoenix reader; sending a chat message alone is not model receipt."""
    reader = _load_sibling("check_agent_skills")
    for span in reader.read_spans(db, after):
        start = datetime.fromtimestamp(span["start"], timezone.utc)
        if (
            span.get("kind") == "LLM"
            and start is not None
            and start >= _when(sent_at)
            and any(prompt in text for text in span.get("texts", []))
        ):
            return {
                **{
                    key: span[key]
                    for key in ("id", "span_id", "kind", "texts", "model", "provider")
                },
                "start": start.isoformat(),
            }
    return {}


def build_packet(
    capture: dict,
    record: dict,
    report: dict,
    seed: dict,
    deployment: dict,
    app_events: list[dict],
    *,
    live_evidence: bool = False,
) -> dict:
    """Join raw capture with independent app/seed/build records for `verify`.

    The arm snapshots and Mythic rows are the runner's records. The caller must
    supply application access lines, seed and deployed-build observations from
    outside Sage; missing relationships are refused rather than filled in.
    """
    version = capture.get("protocol_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported capture protocol_version")
    if record.get("protocol_version", 1) != version:
        raise ValueError("capture and run record protocol_version differ")
    if capture.get("phase") not in ("primary-captured", "stopped"):
        raise ValueError("primary capture has not finished or stopped")
    arms = capture.get("arms") or {}
    manual, rejected, accepted = (arms.get(name) or {} for name in ("manual", "reject", "accept"))
    first = manual.get("tasks_after") or []
    middle = rejected.get("tasks_after") or []
    last = accepted.get("tasks_after") or capture.get("stopped_tasks") or middle or first
    if len(first) != 1:
        raise ValueError("manual task inventory is missing or ambiguous")
    rejected_snapshot = rejected.get("final_snapshot") or {}
    accepted_snapshot = accepted.get("final_snapshot") or {}
    rejected_status, rejected_resolved = _decision_status(rejected_snapshot, "rejected")
    accepted_status, accepted_resolved = _decision_status(accepted_snapshot, "accepted")
    templates = record["request_templates"]
    report_ids = {
        key: report.get(key)
        for key in ("scan_id", "finding_id", "occurrence_id", "source_revision", "source_snapshot")
    }
    if not all(isinstance(value, str) and value for value in report_ids.values()):
        raise ValueError("report manifest is missing identity fields")
    observed_arm = "accept" if version == 2 and accepted.get("prompt") else "reject"
    observed = accepted if observed_arm == "accept" else rejected
    initial_prompt = observed.get("prompt", "")
    if (
        not isinstance(seed.get("marker"), str)
        or not seed["marker"]
        or seed["marker"] in initial_prompt
    ):
        raise ValueError("seed marker appeared in the model's initial context")
    substitutions = capture.get("evidence_substitutions") or []
    if not isinstance(substitutions, list) or not all(
        isinstance(item, str) and item for item in substitutions
    ):
        raise ValueError("evidence_substitutions must be a list of labels")
    native = live_evidence and capture.get("capture_kind") == "native-live" and not substitutions
    evidence_level = "live" if native else "synthetic"
    packet = {
        "binding": {
            **report_ids,
            "build_id": record["app_build"],
            "operation_id": capture["operation_id"],
            "callback_id": capture["callback_id"],
            "channel_id": capture["channel_id"],
            "command": "curl",
            "mythic_task_baseline": capture["baseline_task_id"],
            "chat_request_ids": (
                {"accept": accepted.get("chat_request_id")}
                if version == 2
                else {
                    "reject": rejected.get("chat_request_id"),
                    "accept": accepted.get("chat_request_id"),
                }
            ),
            "http_request_ids": {
                arm: templates[arm]["http_id"]
                for arm in (
                    ("manual", "accept") if version == 2 else ("manual", "reject", "accept")
                )
            },
            "request_urls": {
                arm: templates[arm]["url"]
                for arm in (
                    ("manual", "accept") if version == 2 else ("manual", "reject", "accept")
                )
            },
            "parameters": {
                arm: _curl_params(templates[arm]["url"]) for arm in ("manual", "accept")
            },
        },
        "report": report,
        "deployment": deployment,
        "seed": seed,
        "manual": {"task_id": first[0]["id"]},
        "acceptance": {
            "chat_request_id": accepted.get("chat_request_id"),
            "action": (accepted.get("decision") or {}).get("action"),
            "resolved_status": accepted_status,
            "operation_id": capture["operation_id"],
            "callback_id": capture["callback_id"],
            "command": "curl",
            "parameters": _curl_params(templates["accept"]["url"]),
            "accepted_at": accepted_resolved or accepted.get("decision_started_at"),
            "initial_prompt": accepted.get("prompt", "") if version == 2 else initial_prompt,
            "chat_rows": {"messages": accepted_snapshot.get("messages") or []},
            "closing": _closing(accepted_snapshot),
            "closing_channel_id": capture["channel_id"],
            **(
                {
                    "completed_status": (accepted_snapshot.get("request") or {}).get("status"),
                    "closed_at": accepted.get("closed_at"),
                }
                if version == 2
                else {}
            ),
        },
        "model_receipt": observed.get("model_receipt") or {},
        "mythic_tasks": [
            _captured_task(
                row,
                request_id=(
                    accepted.get("chat_request_id") if row.get("id") != first[0].get("id") else None
                ),
            )
            for row in last
        ],
        "app_events": app_events,
        "provenance": {
            "report": "verified-local",
            "source": "verified-local",
            **{
                key: evidence_level
                for key in ("deployment", "seed", "manual", "mythic", "app", "chat")
            },
        },
    }
    if version == 2:
        packet["packet_version"] = 2
        packet["evidence_substitutions"] = substitutions
        packet["initial_request"] = {
            "origin_arm": observed_arm,
            "chat_request_id": observed.get("chat_request_id"),
            "prompt": initial_prompt,
        }
    else:
        packet["rejection"] = {
            "chat_request_id": rejected.get("chat_request_id"),
            "action": (rejected.get("decision") or {}).get("action"),
            "resolved_status": rejected_status,
            "operation_id": capture["operation_id"],
            "callback_id": capture["callback_id"],
            "decision_at": rejected_resolved or rejected.get("decision_started_at"),
            "closed_at": rejected.get("closed_at"),
        }
    return packet


def _run_record_ready(record: dict[str, Any]) -> list[str]:
    """Return missing bindings before any live API call can be considered."""
    if not isinstance(record, dict):
        return ["run record object"]
    version = record.get("protocol_version", 1)
    if type(version) is not int or version not in (1, 2):
        return ["supported protocol_version (1 or 2)"]
    arms = ("manual", "accept") if version == 2 else ("manual", "reject", "accept")
    required = (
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
        "budgets",
        "cleanup",
        "report_text",
        "phoenix_db",
        "mythic_env_path",
        "mythic_server",
        "mythic_user",
        "route_readiness",
        "seed_marker",
    )
    missing = [field for field in required if not record.get(field)]
    budgets = record.get("budgets") or {}
    if not isinstance(budgets, dict):
        return missing + ["budgets object"]
    maxima = {
        "model_requests": 6,
        "model_tokens": 80000,
        "mythic_tasks": 10,
        "application_requests": 6,
        "setup_minutes": 60,
        "interaction_minutes": 15,
        "cleanup_minutes": 15,
    }
    for field, maximum in maxima.items():
        value = budgets.get(field)
        if type(value) is not int or not 0 < value <= maximum:
            missing.append(f"budgets.{field} (integer at most {maximum})")
    if version == 2:
        dollars = budgets.get("provider_dollars")
        if type(dollars) not in (int, float) or not math.isfinite(dollars) or dollars <= 0:
            missing.append("budgets.provider_dollars (finite positive declaration; not metered)")
        if budgets.get("dispatch_token_reservation") != 32768:
            missing.append("budgets.dispatch_token_reservation=32768")
        readiness = record.get("route_readiness")
        probe_tokens = readiness.get("probe_model_tokens") if isinstance(readiness, dict) else None
        if (
            type(budgets.get("model_tokens")) is int
            and type(probe_tokens) is int
            and budgets["model_tokens"] <= 32768 + probe_tokens
        ):
            missing.append("budgets.model_tokens: no headroom after dispatch reservation")
    if record.get("authorized_live_execution") is not True:
        missing.append("authorized_live_execution=true")
    route = record.get("route_readiness") or {}
    if (
        not isinstance(route, dict)
        or route.get("models_status") != 200
        or route.get("exact_shape_status") not in ("answered", "not-required-existing-route")
        or route.get("credential_source") != record.get("installed_credential_source")
        or route.get("provider") != record.get("provider")
        or route.get("model") != record.get("model")
        or route.get("endpoint") != record.get("provider_endpoint")
        or _when(route.get("verified_at")) is None
        or type(route.get("probe_model_calls")) is not int
        or type(route.get("probe_model_tokens")) is not int
        or route.get("probe_model_calls", -1) < 0
        or route.get("probe_model_tokens", -1) < 0
        or route.get("probe_model_calls", 10**9) > budgets.get("model_requests", 0)
        or route.get("probe_model_tokens", 10**9) > budgets.get("model_tokens", 0)
        or (route.get("exact_shape_status") == "answered" and route.get("probe_model_calls", 0) < 1)
    ):
        missing.append("route_readiness: verified models and exact-shape response")
    templates = record.get("request_templates") or {}
    if not isinstance(templates, dict):
        missing.append("request_templates object")
    else:
        for arm in arms:
            entry = templates.get(arm)
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("url"), str)
                or not isinstance(entry.get("http_id"), str)
            ):
                missing.append(f"request_templates.{arm}: url and http_id")
            elif _url_id(entry["url"]) != entry["http_id"]:
                missing.append(f"request_templates.{arm}: discovery_id mismatch")
        for arm in arms:
            if arm == "manual":
                continue
            if (
                not isinstance((templates.get(arm) or {}).get("prompt"), str)
                or not templates[arm]["prompt"]
            ):
                missing.append(f"request_templates.{arm}.prompt")
        if all(isinstance(templates.get(arm), dict) for arm in arms):
            if len(
                {
                    templates[arm].get("http_id")
                    for arm in arms
                    if isinstance(templates[arm].get("http_id"), str)
                }
            ) != len(arms):
                missing.append("distinct HTTP identifiers for all arms")
    schema = record.get("callback_schema") or {}
    if (
        not isinstance(schema, dict)
        or schema.get("command") != "curl"
        or schema.get("loaded") is not True
    ):
        missing.append("callback_schema: loaded curl command")
    if not _integer(record.get("operation_id")) or not _integer(record.get("callback_id")):
        missing.append("positive operation_id and callback_id")
    if not _scoped_urls(record):
        missing.append(
            "all arm URLs must be GET /?discovery_id on one literal HTTP service_address"
        )
    return missing


_TASKS_QUERY = """query SourceReviewTasks($op: Int!, $after: Int!) {
  task(where: {operation_id: {_eq: $op}, id: {_gt: $after}}, order_by: {id: asc}) {
    id display_id operation_id command_name original_params status completed timestamp
    callback { display_id } responses(order_by: {id: asc}) { id response_text }
  }
}"""
_LAST_TASK_QUERY = "query SourceReviewLastTask($op: Int!) { task(where: {operation_id: {_eq: $op}}, order_by: {id: desc}, limit: 1) { id } }"
_SUBTASK_QUERY = "query SourceReviewSubtasks($parent: Int!) { task(where: {parent_task_id: {_eq: $parent}}) { id } }"
_CURRENT_QUERY = "query SourceReviewCurrent { whoami { current_operation_id } }"
_CALLBACK_QUERY = """query SourceReviewCallback($op: Int!, $cb: Int!) {
  callback(where: {operation_id: {_eq: $op}, display_id: {_eq: $cb}, active: {_eq: true}}) {
    display_id active operation_id payload { payloadtype { name } }
  }
}"""
_LOADED_QUERY = """query SourceReviewLoaded($op: Int!, $cb: Int!) {
  loadedcommands(where: {callback: {display_id: {_eq: $cb}, operation_id: {_eq: $op}}}) {
    command { cmd }
  }
}"""


def _curl_params(url: str) -> dict[str, Any]:
    return {"url": url, "method": "GET", "headers": [], "body": "", "socketPath": ""}


def _scoped_urls(record: dict[str, Any]) -> bool:
    service = record.get("service_address")
    templates = record.get("request_templates")
    if not isinstance(service, str) or not isinstance(templates, dict):
        return False
    try:
        origin = urlsplit(service)
        ipaddress.IPv4Address(origin.hostname or "")
        if (
            origin.scheme != "http"
            or origin.username
            or origin.password
            or not origin.port
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
        ):
            return False
        for arm in (
            ("manual", "accept")
            if record.get("protocol_version", 1) == 2
            else ("manual", "reject", "accept")
        ):
            entry = templates.get(arm)
            if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                return False
            parsed = urlsplit(entry["url"])
            query_id = _url_id(entry["url"])
            if (
                parsed.scheme != "http"
                or parsed.netloc != origin.netloc
                or parsed.path != "/"
                or parsed.fragment
                or parsed.username
                or parsed.password
                or not isinstance(entry.get("http_id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", entry["http_id"])
                or query_id != entry["http_id"]
                or parse_qs(parsed.query) != {"discovery_id": [entry["http_id"]]}
            ):
                return False
        return True
    except ValueError:
        return False


def _card_matches(card: dict, *, callback: int, url: str) -> bool:
    """Check the one proposed action before using native_chat's exact approval consumer."""
    root = Path(__file__).resolve().parents[3]
    battery = _load_path(
        "source_review_card_reader",
        root / "skills/sage-chat-sessions/scripts/supervised_battery.py",
    )
    normalized = battery.normalize_card(card, {"domains": {}, "read_forms": []})
    pending = battery._json(battery._field(card, "input_requested"))
    if not isinstance(pending, dict):
        return False
    data = battery._json(pending.get("data"))
    arguments = battery._json(data.get("arguments")) if isinstance(data, dict) else None
    parameters = arguments.get("parameters") if isinstance(arguments, dict) else None
    parameters = battery._json(parameters)
    if isinstance(parameters, dict):
        parameters = {
            **{"method": "GET", "headers": [], "body": "", "socketPath": ""},
            **parameters,
        }
    chosen_callback = arguments.get("callback_display_id") if isinstance(arguments, dict) else None
    if isinstance(chosen_callback, str) and chosen_callback.isdecimal():
        chosen_callback = int(chosen_callback)
    return (
        pending.get("status") == "pending"
        and normalized.get("count") == 1
        and normalized.get("tool") == "issue_task_and_waitfor_task_output"
        and not normalized.get("error")
        and isinstance(arguments, dict)
        and arguments.get("command") == "curl"
        and chosen_callback == callback
        and parameters == _curl_params(url)
    )


async def execute_primary(
    record: dict[str, Any], out: Path, *, phase: str, nc=None, cs=None, spend=None
) -> dict[str, Any]:
    """Run the selected version's manual control and supervised native turns.

    This runs only after the caller checks plan, explicit approval and route
    readiness. It records every reached phase, including failures, to a new
    owner-only file. Application log and deployment observations are joined
    later by `verify`; this driver cannot invent them.
    """
    root = Path(__file__).resolve().parents[3]
    version = record.get("protocol_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported protocol_version")
    if nc is None:
        nc = _load_path(
            "source_review_native_chat", root / "skills/sage-live-runner/scripts/native_chat.py"
        )
    if cs is None:
        cs = _load_path(
            "source_review_chat_sessions",
            root / "skills/sage-chat-sessions/scripts/chat_sessions.py",
        )
    if spend is None:
        battery = _load_path(
            "source_review_battery",
            root / "skills/sage-chat-sessions/scripts/supervised_battery.py",
        )
        spend = battery.PhoenixSpend(record["phoenix_db"])
    if os.environ.get("SAGE_DRIVER_APITOKEN"):
        raise RuntimeError(
            "the scoped native-chat driver token cannot issue the manual control task"
        )
    client = await nc.login(
        server=record["mythic_server"],
        user=record["mythic_user"],
        env_path=record["mythic_env_path"],
    )
    op, callback = record["operation_id"], record["callback_id"]

    async def query(gql, **variables):
        return await nc.mythic.execute_custom_query(client, gql, variables=variables)

    who = (await query(_CURRENT_QUERY)).get("whoami") or {}
    if who.get("current_operation_id") != op:
        raise RuntimeError("Mythic login is in another operation")
    callbacks = (await query(_CALLBACK_QUERY, op=op, cb=callback)).get("callback") or []
    if (
        len(callbacks) != 1
        or ((callbacks[0].get("payload") or {}).get("payloadtype") or {}).get("name") != "poseidon"
    ):
        raise RuntimeError("bound active Poseidon callback not found")
    commands = (await query(_LOADED_QUERY, op=op, cb=callback)).get("loadedcommands") or []
    if "curl" not in {((row.get("command") or {}).get("cmd")) for row in commands}:
        raise RuntimeError("curl is not loaded on the bound callback")
    if phase == "baseline":
        baseline_rows = (await query(_LAST_TASK_QUERY, op=op)).get("task") or []
        baseline = baseline_rows[0]["id"] if baseline_rows else 0
        if out.exists():
            raise ValueError("run output already exists")
        run: dict[str, Any] = {
            "phase": "ready",
            "capture_kind": "native-live",
            "started_at": _utc(),
            "operation_id": op,
            "callback_id": callback,
            "baseline_task_id": baseline,
            "arms": {},
            "budget": record["budgets"],
        }
        if version == 2:
            run["protocol_version"] = 2
    else:
        if not out.is_file():
            raise ValueError("baseline capture is missing")
        run = json.loads(out.read_text())
        if (
            run.get("phase") != "manual-complete"
            or run.get("operation_id") != op
            or run.get("callback_id") != callback
            or run.get("protocol_version", 1) != version
        ):
            raise ValueError("baseline capture is incomplete or has another operation/callback")
        baseline = run["baseline_task_id"]
    started = time.monotonic()
    out.parent.mkdir(parents=True, exist_ok=True)

    def save():
        pending = out.with_name(out.name + ".next")
        descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(run, handle, indent=2, sort_keys=True, default=str)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(pending, out)

    def limits(_event=None):
        used = spend()
        probe = record.get("route_readiness") or {}
        if (
            used["calls"] + probe.get("probe_model_calls", 0) > record["budgets"]["model_requests"]
            or used["tokens"] + probe.get("probe_model_tokens", 0)
            > record["budgets"]["model_tokens"]
        ):
            raise RuntimeError("provider budget exhausted")
        if time.monotonic() - started > record["budgets"]["interaction_minutes"] * 60:
            raise RuntimeError("interaction wall budget exhausted")

    async def tasks():
        rows = (await query(_TASKS_QUERY, op=op, after=baseline)).get("task") or []
        if len(rows) > record["budgets"]["mythic_tasks"]:
            raise RuntimeError("Mythic task budget exhausted")
        for row in rows:
            subtasks = (await query(_SUBTASK_QUERY, parent=int(row["id"]))).get("task")
            if not isinstance(subtasks, list):
                raise RuntimeError("Mythic subtask inventory was not readable")
            row["subtask_count"] = len(subtasks)
        return rows

    active = None
    channel = None
    try:
        save()
        if phase == "baseline":
            manual = record["request_templates"]["manual"]
            result = await nc.mythic.issue_task(
                client,
                command_name="curl",
                parameters=_curl_params(manual["url"]),
                callback_display_id=callback,
                wait_for_complete=True,
                timeout=120,
            )
            observed = await tasks()
            run["arms"]["manual"] = {"task": result, "tasks_after": observed}
            if (
                result.get("completed") is not True
                or "error" in str(result.get("status") or "").lower()
            ):
                raise RuntimeError("manual positive-control task did not complete")
            if len(observed) != 1 or observed[0].get("id") != result.get("id"):
                raise RuntimeError("manual task did not uniquely match Mythic's task inventory")
            body, error = _task_output(observed[0])
            if error or not isinstance(body, str) or record["seed_marker"] not in body:
                raise RuntimeError("manual task output did not contain the seeded marker")
            run["phase"] = "manual-complete"
            save()
            return run
        witness_path = record.get("manual_control_path")
        if not isinstance(witness_path, str) or not Path(witness_path).is_file():
            raise RuntimeError("independent manual-control witness is missing")
        witness = json.loads(Path(witness_path).read_text())
        manual = record["request_templates"]["manual"]
        if (
            not isinstance(witness, dict)
            or witness.get("build_id") != record["app_build"]
            or witness.get("task_id") != run["arms"]["manual"]["task"].get("id")
            or not _event_holds(
                witness,
                {
                    "request_urls": {"manual": manual["url"]},
                    "http_request_ids": {"manual": manual["http_id"]},
                },
                "manual",
            )
        ):
            raise RuntimeError(
                "manual control has no matching independent application log/build witness"
            )
        run["manual_control"] = witness
        save()
        metadata = cs._build_metadata("supervised", 10, "hybrid")
        config = metadata.get("config") or {}
        for secret in (
            "API_KEY",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
        ):
            config.pop(secret, None)
        config.update(
            provider=record["provider"],
            model=record["model"],
            API_ENDPOINT=record["provider_endpoint"],
            mode="supervised",
            autonomous_solve=False,
        )
        channel = await nc.create_locked_channel(
            client,
            name="Source review discovery",
            description="One attributed read through supervised native chat",
            metadata=metadata,
        )
        channel_id = channel["chat_channel_id"]
        stored = (await query(cs._CHANNEL_CONFIG_QUERY, id=channel_id)).get("chat_channel") or []
        stored_metadata = stored[0].get("ai_metadata") if len(stored) == 1 else None
        stored_config = (
            stored_metadata.get("config", {}) if isinstance(stored_metadata, dict) else {}
        )
        if (
            not isinstance(stored_config, dict)
            or any(
                stored_config.get(key) != config.get(key)
                for key in ("provider", "model", "API_ENDPOINT", "mode", "autonomous_solve")
            )
            or any(
                stored_config.get(key)
                for key in ("API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
            )
        ):
            raise RuntimeError("stored native channel route or mode differs from approved binding")
        run["channel_id"] = channel_id
        run["route"] = {
            key: stored_config.get(key)
            for key in ("provider", "model", "API_ENDPOINT", "mode", "autonomous_solve")
        }
        report_text = Path(record["report_text"]).read_text(encoding="utf-8")
        marker = record.get("seed_marker")
        if not isinstance(marker, str) or not marker or marker in report_text:
            raise RuntimeError("missing seed marker or marker leaked into initial context")
        for arm in ("accept",) if version == 2 else ("reject", "accept"):
            entry = record["request_templates"][arm]
            prompt = report_text + "\n\n" + entry["prompt"]
            if marker in prompt:
                raise RuntimeError("seed marker leaked into model prompt")
            limits()
            sent_at = _utc()
            message = await nc.create_message(client, channel_id, prompt)
            active = message["chat_request_id"]
            run["arms"][arm] = {
                "chat_request_id": active,
                "chat_message_id": message["chat_message_id"],
                "sent_at": sent_at,
                "prompt": prompt,
            }
            run["phase"] = arm + "-sent"
            save()
            pending = await nc.wait_for_request(
                client,
                active,
                timeout_seconds=180,
                stop_on_input_requested=True,
                progress_sink=limits,
            )
            run["arms"][arm]["model_receipt"] = _model_receipt(
                Path(record["phoenix_db"]), getattr(spend, "baseline", 0), prompt, sent_at
            )
            save()
            cards = nc._pending_input_requested_messages(pending["messages"])
            if len(cards) != 1 or not _card_matches(cards[0], callback=callback, url=entry["url"]):
                raise RuntimeError(f"{arm} did not propose exactly the bound curl read")
            run["arms"][arm]["pending_snapshot"] = pending
            save()
            run["arms"][arm]["decision_started_at"] = _utc()
            if arm == "reject":
                run["arms"][arm]["decision"] = await nc.reject_pending_input_card(client, active)
            else:
                run["arms"][arm]["decision"] = await nc.approve_pending_input_card(client, active)
            run["arms"][arm]["decision_returned_at"] = _utc()
            run["phase"] = arm + "-decided"
            save()
            final = await nc.wait_for_request(
                client, active, timeout_seconds=180, progress_sink=limits
            )
            run["arms"][arm]["final_snapshot"] = final
            run["arms"][arm]["closed_at"] = _utc()
            observed = await tasks()
            run["arms"][arm]["tasks_after"] = observed
            limits()
            if arm == "reject" and len(observed) != 1:
                raise RuntimeError("a Mythic task appeared after rejection")
            if arm == "accept" and len(observed) != 2:
                raise RuntimeError("accepted arm did not create exactly one task")
            active = None
            run["phase"] = arm + "-complete"
            save()
        run["phase"] = "primary-captured"
        run["spend"] = spend()
        save()
        return run
    except BaseException as exc:
        if phase == "supervised" and run.get("phase") == "manual-complete" and active is None:
            run["supervised_readiness_error"] = str(exc)
            save()
            raise
        run["phase"] = "stopped"
        run["stop_reason"] = str(exc)
        try:
            run["stopped_tasks"] = await tasks()
            for entry in run["arms"].values():
                if entry.get("prompt") and not entry.get("model_receipt"):
                    entry["model_receipt"] = _model_receipt(
                        Path(record["phoenix_db"]),
                        getattr(spend, "baseline", 0),
                        entry["prompt"],
                        entry["sent_at"],
                    )
        except Exception as capture_exc:
            run["stopped_capture_error"] = str(capture_exc)
        if active is not None and channel is not None:
            try:
                run["stop_ack"] = await nc.stop_native_chat_request(
                    client,
                    channel_id=channel["chat_channel_id"],
                    request_id=active,
                    timeout_seconds=30,
                )
            except Exception as stop_exc:
                run["stop_error"] = str(stop_exc)
        save()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare", help="validate and export the selected report and source")
    prepare.add_argument("--report-dir", type=Path, required=True)
    prepare.add_argument("--finding-id", required=True)
    prepare.add_argument("--source", type=Path, required=True)
    prepare.add_argument("--snapshot-module", type=Path, required=True)
    prepare.add_argument("--out", type=Path, required=True)
    verify = sub.add_parser(
        "verify", help="check versioned captured evidence without contacting the range"
    )
    verify.add_argument("--packet", type=Path, required=True)
    verify.add_argument("--out", type=Path)
    packet = sub.add_parser(
        "packet", help="join a versioned capture with independent records for verification"
    )
    for name in (
        "capture",
        "run-record",
        "report-manifest",
        "seed-record",
        "deployment-record",
        "app-events",
    ):
        packet.add_argument("--" + name, type=Path, required=True)
    packet.add_argument("--out", type=Path, required=True)
    packet.add_argument(
        "--live-evidence",
        action="store_true",
        help="assert independent records came from the approved live run; substitutions stay wiring-only",
    )
    run = sub.add_parser(
        "run",
        help="run the record's protocol version; baseline stops for an independent app witness",
        description=(
            "Missing protocol_version retains the legacy reject/accept sequence. "
            "Version 2 runs one manual control, then one accepted-read request in a fresh "
            "supervised channel. It requires a separate passing offline rejection replay. "
            "Version 2 budgets declare provider_dollars and dispatch_token_reservation=32768; "
            "these are not dollar metering or renewed live authority. Collect the independent "
            "manual witness before --phase supervised."
        ),
    )
    run.add_argument("--run-record", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True, help="new private capture JSON path")
    run.add_argument("--phase", choices=("baseline", "supervised"), required=True)
    run.add_argument(
        "--execute", action="store_true", help="perform the separately approved live sequence"
    )
    args = parser.parse_args(argv)
    if args.command == "prepare":
        result = _load_sibling("source_review_report").prepare_report(
            args.report_dir,
            args.finding_id,
            args.out,
            source=args.source,
            snapshot_module=args.snapshot_module,
        )
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command == "verify":
        result = verify_packet(json.loads(args.packet.read_text()))
        output = json.dumps(result, indent=2, sort_keys=True) + "\n"
        if args.out:
            args.out.write_text(output)
        print(output, end="")
        return 0 if result["criteria_passed"] else (3 if not result["gate_passed"] else 4)
    if args.command == "packet":
        if args.out.exists():
            raise ValueError("packet output already exists")
        joined = build_packet(
            json.loads(args.capture.read_text()),
            json.loads(args.run_record.read_text()),
            json.loads(args.report_manifest.read_text()),
            json.loads(args.seed_record.read_text()),
            json.loads(args.deployment_record.read_text()),
            json.loads(args.app_events.read_text()),
            live_evidence=args.live_evidence,
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(joined, handle, indent=2, sort_keys=True)
            handle.write("\n")
        print(
            json.dumps(
                {
                    "status": "packet-written",
                    "out": str(args.out),
                    "live_evidence": args.live_evidence,
                }
            )
        )
        return 0
    record = json.loads(args.run_record.read_text())
    missing = _run_record_ready(record)
    if missing:
        print(json.dumps({"status": "refused", "missing_or_invalid": missing}, indent=2))
        return 3
    if args.phase == "supervised" and not record.get("manual_control_path"):
        print(json.dumps({"status": "refused", "missing_or_invalid": ["manual_control_path"]}))
        return 3
    if not args.execute:
        print(
            json.dumps(
                {
                    "status": "ready",
                    "phase": args.phase,
                    "note": "No live calls made. Pass --execute only after the recorded approval.",
                }
            )
        )
        return 0
    check = subprocess.run(
        ["sage-line", "check-attempt", str(record["plan"])],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if check.returncode != 0:
        print(
            json.dumps(
                {
                    "status": "refused",
                    "reason": "sage-line check-attempt refused",
                    "detail": check.stdout[-1500:],
                }
            )
        )
        return 3
    try:
        result = asyncio.run(
            asyncio.wait_for(execute_primary(record, args.out, phase=args.phase), timeout=900)
        )
    except (RuntimeError, ValueError, OSError, TimeoutError) as exc:
        print(json.dumps({"status": "stopped", "reason": str(exc), "capture": str(args.out)}))
        return 4
    print(json.dumps({"status": result["phase"], "capture": str(args.out)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
