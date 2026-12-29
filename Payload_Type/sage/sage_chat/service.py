"""``SageChat`` — the native Mythic v4.0.0 chat container fronting Sage's ``Model`` runtime.

Singleton (instantiated once at startup); all per-conversation state lives in the channel-keyed
session registry, never on ``self``. One ``chat()`` call = one Mythic request =
exactly one terminal status.

Always-terminal (the safety-critical invariant): every request path ends with a
terminal status so the channel never wedges. This is guaranteed in layers —
the handler finalizes the last visible assistant block with ``complete(complete_request=True)``;
``run_chat_turn`` provides a non-empty fallback when no assistant block was emitted and sends
``send_error(complete_request=True)`` on a handler exception. The SDK's ``ChatRequestHandler``
emits ``cancelled`` on ``CancelledError`` and ``error`` on any unhandled exception. This code's
job is to use ``run_chat_turn`` correctly and never swallow ``CancelledError``.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import copy
import hashlib
import json
import os
import re
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import aiosqlite
from mythic_container import ChatBase as _sdk_chat
from mythic_container.ChatBase import (
    Chat,
    ChatRequest,
    ContainerOnStartMessage,
    ContainerOnStartMessageResponse,
)
from mythic_container.logging import logger

from _version import agent_version
from ai import phoenix_auth
from ai.langgraph.source_review_report import pasted_finding_id, with_pasted_finding_id
from ai.observation_channel import process_uuid

from .channel_goal import (
    CONVERSATION_IGNORES_GOAL_NOTICE,
    MIGRATION_NOTICE,
    PRE_RETIREMENT_FLAGS,
    current_request_goal,
    migrate_legacy_autonomous_solve,
    migrate_pre_retirement_session,
    record_auto_goal,
    request_goal_for_contract,
)
from .config import (
    OPENAI_ROUTE_FIELDS,
    build_bloodhound_env,
    build_model_kwargs,
    legacy_autonomous_solve_requested,
    resolve_llm_profile,
)
from .findings_watcher import FindingsWatcherManager, render_watcher_status
from .hitl import (
    STOP_CHOICE,
    approval_response_matches,
    continuation_binding_of,
    continuation_card,
    continuation_choice,
    make_card_emitter,
    resolve_approval_decision,
)
from .metadata import build_channel_metadata
from .models import SAGE_MODELS
from .operation_memory_runtime import (
    OperationMemoryRuntime,
    assess_finding_id,
    render_assessment_markdown,
    render_findings_markdown,
)
from .operation_memory import WatcherOwnerConflict
from .restoration import (
    CLAIM_CLOSED_NOTICE,
    CONTINUATION_STOPPED_NOTICE,
    CONTROL_UNCONFIRMED_NOTICE,
    SAVED_DECISION_UNAVAILABLE_NOTICE,
    STALE_RESPONSE_NOTICE,
    STOPPED_CLOSURE,
    LEGACY_PENDING_NOTICE,
    LEGACY_UNLINKED_DETAIL,
    MISMATCHED_CARD_CLOSURE,
    MISMATCHED_CARD_NOTICE,
    RESTORED_NOTICE,
    REJECTED_CLAIM_CLOSURE,
    RETIRED_CARD_CLOSURE,
    RETIRED_REFUSAL,
    TURN_CLOSED_NOTICE,
    UNKNOWN_OUTCOME_CLOSURE,
    card_closed_notice,
    card_row_state,
    control_row_choice,
    changed_refusal,
    channel_generations,
    channel_had_model_turn,
    describe_receipts,
    identity_unavailable_notice,
    input_response_from_card_row,
    open_container_requests,
    paused_action_requests,
    pending_record,
    read_card_row,
    read_control_row,
    request_number,
    restored_pending_context,
    saved_decision_digest,
    unproven_refusal,
    unreadable_refusal,
    unrun_approved_action_error,
)
from .session import (
    CHANNEL_SESSION_ACTIVE,
    ChannelSessionRecordInvalid,
    begin_channel_lifetime,
    bind_channel_owner,
    bind_channel_thread_id,
    channel_session_db_path,
    channel_session_key,
    claim_channel_marker,
    channel_without_session,
    clear_channel_without_session,
    drop_channel_session,
    get_channel_session,
    load_channel_owner,
    load_channel_session_record,
    mark_channel_without_session,
    next_channel_thread_id,
    put_channel_session,
    record_request_receipt,
    request_receipt,
    save_channel_session_record,
    stamp_request_receipt,
    update_channel_session_record,
)
from .skill_command import is_skill_command, resolve_skill_command
from .slash import handle_slash, looks_like_tool_inventory_prompt, render_tool_inventory
from . import source_review_uploads as uploads
from .streaming import ChatStreamEmitter
from .watcher_control import WatcherControlBoundaryError
from .watcher_graph import build_watcher_graph, render_watcher_explanation


_CHANNEL_METADATA_HEARTBEAT_SECONDS = 2.0
# The terminal request statuses Mythic stores; it rewrites any other status sent with complete=True.
_MYTHIC_TERMINAL_REQUEST_STATUSES = frozenset({"complete", "error", "cancelled"})
_CHANNEL_TURN_LOCKS: dict[str, asyncio.Lock] = {}
# Mythic may resend on-start for an operation (restarts, file sync, heartbeat gaps); one at a time.
_ONSTART_RECONCILE_LOCKS: dict[int, asyncio.Lock] = {}
# Mythic publishes a chat request in up to 3 attempts. Each waits up to RPC_TIMEOUT (10 s) for the broker and
# sleeps 10 s after a failure, then Mythic marks the request failed (Mythic-v4.0.0 utils_rabbitmq_routing.go
# SendMessage; chat_webhook.go markChatRequestFailed). So 3 x (10 s + 10 s) = 60 s after a request is created,
# Mythic has delivered or failed it; 15 s is margin. A pending request that no Sage process received is closed at
# startup only after this window. This works around Mythic not recording delivery
# (https://github.com/its-a-feature/Mythic/issues/618); once it does, the receipt and this hold can go.
_DELIVERY_WINDOW_SECONDS = 75.0
# Requests held for that window, per operation: request id -> (channel id, monotonic deadline). One task per
# operation re-checks them, with the newest on-start client (its token lives 5 minutes).
_ONSTART_HELD: dict[int, dict[int, tuple[int, float]]] = {}
_ONSTART_HOLD_CLIENTS: dict[int, Any] = {}
_ONSTART_HOLD_TASKS: dict[int, asyncio.Task[None]] = {}
_HELD_FOR_DELIVERY = "held: pending with no receipt; re-checked after Mythic's delivery window"
_RECEIPT_WRITES: set[asyncio.Task[None]] = set()  # running receipt writes, kept until each ends
# The operation UUID this process last read for each operation number, written on each receipt it records so a
# request queued behind a busy turn is stamped too. Only a hint: a stale value can make startup hold a request
# for Mythic's delivery window, never close one early, and nothing else reads it.
_VERIFIED_OPERATION_UUIDS: dict[int, str] = {}


class _LegacyRefusal(str):
    """A refusal for a chat saved before owners were recorded (not an unreadable identity)."""
_WATCHER_TURN_TASKS: dict[tuple[int, int], asyncio.Task[Any]] = {}
# Restoration outcome for a request it answered itself without a terminal (a held decision re-offered).
_RESTORE_HANDLED = "\x00restore-handled"


def _nonempty_native_response_text(value: Any) -> str:
    """Return the model's real terminal text when a quiet turn produced one."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return text if text.strip() else ""


def _earlier_context_message(request: ChatRequest) -> bool:
    """Mythic's context for this request holds a message sent before it in this channel (a lower message id; any
    other message when the ids cannot be compared)."""
    current_id = getattr(request, "RequestMessageID", None)
    for message in getattr(request, "Context", ()) or ():
        message_id = getattr(message, "ID", None)
        if not message_id or message_id == current_id:
            continue
        if type(message_id) is not int or type(current_id) is not int or message_id < current_id:
            return True
    return False


def _channel_has_prior_context(request: ChatRequest) -> bool:
    """Detect an existing native channel from Mythic's persisted message context.

    The current operator message may itself be present in ``Context``. Only a different
    persisted message proves that this is a continuation whose in-memory scope could
    have been lost by a Sage restart. No inference is made from globally allocated
    request/message numbers, which are shared across channels.
    """
    current_id = getattr(request, "RequestMessageID", None)
    for message in getattr(request, "Context", ()) or ():
        message_id = getattr(message, "ID", None)
        if message_id and message_id != current_id:
            return True
    return False


def provider_configuration_rejection(error: BaseException) -> Any:
    try:
        from ai.langgraph.operator_error import provider_configuration_rejection as classify
    except ImportError:  # pragma: no cover - packaged import fallback
        from ..ai.langgraph.operator_error import provider_configuration_rejection as classify  # type: ignore
    return classify(error)


def _provider_configuration_text(error: BaseException, request: ChatRequest) -> str:
    """The configuration action for a provider refusal of this chat's route, naming each setting's source."""
    try:
        from ai.langgraph.operator_error import provider_configuration_notice
    except ImportError:  # pragma: no cover - packaged import fallback
        from ..ai.langgraph.operator_error import provider_configuration_notice  # type: ignore
    try:
        profile = resolve_llm_profile(request)
    except Exception:
        profile = None
    return provider_configuration_notice(error, profile)


def _unproven_model_text(error: BaseException, request: ChatRequest) -> str:
    """The fix for a failure before this chat's Model ever answered, for any provider."""
    try:
        from ai.langgraph.operator_error import unproven_model_notice
    except ImportError:  # pragma: no cover - packaged import fallback
        from ..ai.langgraph.operator_error import unproven_model_notice  # type: ignore
    try:
        profile = resolve_llm_profile(request)
    except Exception:
        profile = None
    return unproven_model_notice(error, profile)


def _provider_unanswered_text(error: BaseException, request: ChatRequest, model: Any, keeps: bool) -> str:
    """The notice for a provider Sage could not reach or that never answered, for any provider."""
    try:
        from ai.langgraph.operator_error import provider_unanswered_notice
    except ImportError:  # pragma: no cover - packaged import fallback
        from ..ai.langgraph.operator_error import provider_unanswered_notice  # type: ignore
    try:
        profile = resolve_llm_profile(request)
    except Exception:
        profile = None
    return provider_unanswered_notice(error, profile, getattr(model, "_provider_call_pending", None), keeps=keeps)


def _resource_budget_notice(error: BaseException) -> str:
    """Distinguish a locally refused reservation from a provider connection failure.

    OpenAI-compatible clients may wrap transport exceptions in ``APIConnectionError``.
    Walk only the exception chain and match the concrete local budget class; arbitrary
    error text mentioning a budget is not evidence of a local refusal.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if (
            type(current).__name__ == "ResourceBudgetExceeded"
            and type(current).__module__.endswith("resource_budget")
        ):
            return "Sage's configured resource budget stopped this request."
        for linked in (current.__cause__, current.__context__):
            if isinstance(linked, BaseException):
                pending.append(linked)
    return ""


def _with_task_provenance(model: Any, content: str) -> str:
    """Compose one native terminal narrative with exact request/task lineage."""
    provenance_getter = getattr(
        model,
        "current_request_task_provenance_notice",
        None,
    )
    provenance_notice = (
        str(provenance_getter() or "").strip()
        if callable(provenance_getter)
        else ""
    )
    if provenance_notice and provenance_notice not in content:
        return f"{content.rstrip()}\n\n{provenance_notice}"
    return content


def _model_config_signature(
    kwargs: dict[str, Any],
    bloodhound_env: dict[str, str] | None = None,
) -> str:
    """Bind a reusable session to the exact resolved ChatRequest constructor config.

    ``bloodhound_env`` is folded in even though it is not a ``Model`` constructor kwarg. It has to
    be: ``Model.initialize()`` wires the BloodHound agent's tools from the MCP servers connected at
    that moment, so a session whose graph already resolved its tool list cannot pick up a later
    connection. Changing BloodHound configuration must therefore rotate the session, not mutate it.

    Folded in only when non-empty, so a request with no BloodHound configuration hashes exactly as
    it did before this parameter existed — existing sessions do not churn on upgrade. The result is
    a SHA-256 digest, so no credential value is retained.
    """
    payload: dict[str, Any] = dict(kwargs)
    if bloodhound_env:
        payload["__bloodhound__"] = dict(sorted(bloodhound_env.items()))
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


REASONING_EFFORT_FIELD = "reasoning_effort"
# Every value a saved signature can hold for the effort ("" = not sent); validated at resolution.
_REASONING_EFFORT_VALUES = ("", "none", "minimal", "low", "medium", "high", "xhigh", "max")


def _signature_without(
    kwargs: dict[str, Any],
    bloodhound_env: dict[str, str] | None,
    *,
    model: bool,
    effort: bool,
) -> str:
    """The session signature without the OpenAI route settings and, as asked, the model and reasoning effort."""
    payload = dict(kwargs)
    if model:
        payload.pop("model", None)
    dropped = set(OPENAI_ROUTE_FIELDS) | ({REASONING_EFFORT_FIELD} if effort else set())
    config = dict(payload.get("config") or {})
    configurable = {
        key: value
        for key, value in dict(config.get("configurable") or {}).items()
        if key not in dropped
    }
    payload["config"] = {**config, "configurable": configurable}
    return _model_config_signature(payload, bloodhound_env)


def _core_config_signature(
    kwargs: dict[str, Any],
    bloodhound_env: dict[str, str] | None = None,
) -> str:
    """The session signature without the model, the OpenAI route settings and the reasoning effort.

    Two configurations with equal core signatures differ only in which model this chat uses, how it reaches
    it or how much it reasons, so an idle channel may apply the change on its existing conversation
    generation. Everything else (provider, endpoint, key, mode, BloodHound) still rotates the session.
    """
    return _signature_without(kwargs, bloodhound_env, model=True, effort=True)


def _effort_bound_core_signature(
    kwargs: dict[str, Any],
    bloodhound_env: dict[str, str] | None = None,
) -> str:
    """The core signature as records saved before the reasoning effort became continuable store it."""
    return _signature_without(kwargs, bloodhound_env, model=True, effort=False)


def _route_only_core_signature(
    kwargs: dict[str, Any],
    bloodhound_env: dict[str, str] | None = None,
) -> str:
    """The core signature as records saved before the model became continuable store it (model included)."""
    return _signature_without(kwargs, bloodhound_env, model=False, effort=False)


def _with_reasoning_effort(kwargs: dict[str, Any], effort: str) -> dict[str, Any]:
    """``kwargs`` as a request with this effort would resolve them (blank is not sent, so not present)."""
    config = dict(kwargs.get("config") or {})
    configurable = dict(config.get("configurable") or {})
    configurable.pop(REASONING_EFFORT_FIELD, None)
    if effort:
        configurable[REASONING_EFFORT_FIELD] = effort
    return {**kwargs, "config": {**config, "configurable": configurable}}


def _reasoning_effort_of(model: Any) -> str:
    config = getattr(model, "config", None)
    configurable = (config or {}).get("configurable") if isinstance(config, dict) else None
    return str((configurable or {}).get(REASONING_EFFORT_FIELD) or "")


def _bloodhound_env_or_empty(request: ChatRequest) -> dict[str, str]:
    try:
        return build_bloodhound_env(request)
    except Exception as exc:  # pragma: no cover - resolution must never block a chat turn
        logger.debug(f"BloodHound credential resolution skipped for signature: {exc}")
        return {}


def _claim_outstanding(record: dict[str, Any]) -> bool:
    """An approval decision claimed but not yet known to have finished (a consumed claim is history)."""
    claim = record.get("claim")
    return isinstance(claim, dict) and claim.get("status") != "consumed"


SETTINGS_CONTINUED_NOTICE = (
    "Applied this chat's updated OpenAI settings (OpenAI API, OpenAI Daybreak, OpenAI Safety "
    "Identifier or Reasoning Effort). The "
    "conversation continues with its earlier messages; the model, provider and endpoint are unchanged."
)
MODEL_CHANGED_NOTICE = (
    "This chat now uses model `{current}` (was `{previous}`). The conversation continues with its earlier "
    "messages; the provider and endpoint are unchanged."
)
HELD_CHANGE_NOTICE = (
    "Sage has not applied this chat's changed model or OpenAI settings yet: an approval or step raised by "
    "model `{model}` is still waiting. Answer or decline it first; `{model}` applies your decision, and the "
    "change takes effect on your next message after that. Nothing was run for this message."
)
HELD_DECISION_NOTICE = (
    "Your decision is applied by model `{model}`, which raised the approval. This chat's changed model or "
    "OpenAI settings take effect on your next message."
)
HELD_AFTER_RESTART_NOTICE = (
    "Sage restarted while an approval raised by model `{model}` was waiting, and this chat's model or OpenAI "
    "settings have changed since. Sage cannot answer that approval under different settings, so nothing was "
    "run. Set the changed setting back (Model `{model}`) and send your message or answer again; the change "
    "can be made after the approval is settled."
)
HELD_OFFER_NOTICE = (
    "Sage restarted while an approval raised by model `{model}` was waiting, and this chat's model or OpenAI "
    "settings have changed since, so your decision was not applied. Set the changed setting back (Model "
    "`{model}`), then choose Continue to apply your decision or Stop to discard it."
)


def _settings_notice(previous_model: str, current_model: str) -> str:
    if previous_model != current_model:
        return MODEL_CHANGED_NOTICE.format(previous=previous_model or "its previous model", current=current_model)
    return SETTINGS_CONTINUED_NOTICE


def _model_unproven(model: Any) -> bool:
    """True when nothing has run on this Model: no model call completed, no Mythic task, no approval."""
    if getattr(model, "_model_call_completed", False):
        return False
    issued = getattr(getattr(model, "mythic_client", None), "_task_source_request_ids", None)
    if not isinstance(issued, dict) or issued:
        return False
    return not getattr(model, "_hitl_card_pending", False) and getattr(model, "_pending_approval_context", None) is None


def _runtime_routing_matches(
    model: Any,
    kwargs: dict[str, Any],
    *,
    config_signature: str = "",
) -> bool:
    """Detect routing drift while preserving an override bound to unchanged base config."""
    resolved_signature = config_signature or _model_config_signature(kwargs)
    stored_signature = str(getattr(model, "_chat_request_config_signature", "") or "")
    override_mode = str(getattr(model, "_chat_mode_override", "") or "")
    override_signature = str(
        getattr(model, "_chat_mode_override_base_signature", "") or ""
    )
    expected_mode = str(kwargs.get("mode", ""))
    if (
        override_mode in {"conversation", "supervised", "auto"}
        and stored_signature
        and stored_signature == resolved_signature == override_signature
    ):
        expected_mode = override_mode
    return bool(
        str(getattr(model, "mode", "")) == expected_mode
        and str(getattr(model, "policy_mode", "")) == str(kwargs.get("policy_mode", ""))
        and int(getattr(model, "_max_steps", -1)) == int(kwargs.get("max_steps", -2))
    )


def _pursues_objective(model: Any, request: ChatRequest) -> bool:
    """Whether this channel's next request is an objective run: auto, or supervised with a channel goal."""
    mode = str(getattr(model, "mode", "") or "")
    return mode == "auto" or (mode == "supervised" and current_request_goal(request) is not None)


def _with_legacy_autonomous_solve(kwargs: dict[str, Any], request: ChatRequest) -> dict[str, Any]:
    """The constructor config as sessions saved before Autonomous Solve retired hashed it."""
    mode = str(kwargs.get("mode", ""))
    return {**kwargs, "autonomous_solve": mode == "auto" or (
        mode == "supervised" and legacy_autonomous_solve_requested(request)
    )}


def _pre_goal_signature(kwargs: dict[str, Any], bloodhound_env: dict[str, str], request: ChatRequest) -> str:
    return _model_config_signature(_with_legacy_autonomous_solve(kwargs, request), bloodhound_env)


def _resigned_record(record: dict[str, Any], signature: str, core_signature: str) -> dict[str, Any]:
    """A pre-retirement record under the current identity: same generation, override and pending state.

    Its Autonomous Solve flags stay until a restore has recorded what they meant (`_forget_pre_retirement_flags`),
    so a restore that fails after this save still migrates the channel on the next one.
    """
    resigned = dict(record)
    old = resigned.get("config_signature")
    if resigned.get("mode_override_base_signature") == old:
        resigned["mode_override_base_signature"] = signature
    resigned["config_signature"] = signature
    resigned["core_signature"] = core_signature
    return resigned


async def _forget_pre_retirement_flags(request: ChatRequest, thread_id: str) -> None:
    """Drop a restored record's Autonomous Solve flags once the channel goal holds what they meant."""
    stored = await load_channel_session_record(int(request.OperationID), int(request.ChannelID))
    if stored is None or stored.get("thread_id") != thread_id:
        return
    if any(flag in stored for flag in PRE_RETIREMENT_FLAGS):
        await save_channel_session_record({key: value for key, value in stored.items()
                                           if key not in PRE_RETIREMENT_FLAGS})


def _build_request_contract(
    request: ChatRequest,
    model: Any,
    *,
    has_input_response: bool,
    skill: Any = None,
):
    """Compile the request contract from typed native transport/session fields only. ``skill`` is the package pin a
    `/skill` request resolved; an approval response keeps the paused request's contract, pin included."""
    try:
        from ai.langgraph.request_contract import (
            RequestContract,
            RequestIntent,
            build_request_contract,
        )
    except ImportError:  # pragma: no cover
        from ..ai.langgraph.request_contract import (  # type: ignore
            RequestContract,
            RequestIntent,
            build_request_contract,
        )
    pending_context = getattr(model, "_pending_approval_context", None)
    active_contract = getattr(model, "_request_contract", None)
    if (
        has_input_response
        and isinstance(active_contract, RequestContract)
        and isinstance(pending_context, dict)
        and str(pending_context.get("request_id") or "") == active_contract.request_id
        and str(pending_context.get("request_contract_digest") or "")
        == active_contract.digest
    ):
        # Approval is a typed transition of the already-paused request. Reinstall the same immutable
        # contract so the resumed action reaches the sink under the digest the operator reviewed.
        return active_contract
    parent_request_id = (
        str(pending_context.get("request_id") or "")
        if isinstance(pending_context, dict)
        else ""
    )
    return build_request_contract(
        request_id=f"chat:{request.ChannelID}:request:{request.RequestID}",
        channel_id=str(request.ChannelID),
        operation_id=str(request.OperationID),
        mode=str(getattr(model, "mode", "conversation") or "conversation"),
        goal=getattr(model, "_request_goal", None),
        intent=RequestIntent.CONTINUE if has_input_response else None,
        parent_request_id=parent_request_id,
        skill=skill,
    )


def _saved_skill_pin(binding: Any) -> Any:
    """The `/skill` pin of a saved controller run's contract payload, or None. A malformed pin raises ValueError."""
    try:
        from ai.langgraph.request_contract import SkillPin
    except ImportError:  # pragma: no cover
        from ..ai.langgraph.request_contract import SkillPin  # type: ignore
    payload = binding.get("request_contract_payload") if isinstance(binding, dict) else None
    if not isinstance(payload, dict) or "skill" not in payload:
        return None
    return SkillPin.from_payload(payload["skill"])


def _unrun_approved_tools(model: Any, event_ids: tuple[str, ...], call_ids: set[str]) -> list[str]:
    """Tool names of approved calls whose tool event, open at the claim, is still open."""
    ledger = getattr(model, "_request_event_ledger", None)
    open_now = set(model._open_tool_lifecycle_ids())
    names: list[str] = []
    for event_id in event_ids:
        if event_id not in open_now:
            continue
        opened = ledger.actual_events(event_id=event_id, kind="tool")
        metadata = dict(opened[0].metadata) if opened else {}
        if metadata.get("tool_call_id") in call_ids:
            names.append(str(metadata.get("tool_name") or "unknown_tool"))
    return names


_BLOODHOUND_NOT_PINNED = (
    "The connected BloodHound MCP is not the one SAGE_BLOODHOUND_MCP_DIR and the configured launcher point at."
)


def _bloodhound_unavailable_message(reason: str | None = None) -> str:
    """Compose the operator-facing autonomous refusal, with a fallback that still names BloodHound.

    Lazy import to match this module's convention of keeping `ai.*` off the import path. The
    fallback matters: if the import fails, the refusal must still say what is wrong rather than
    reverting to an internal phrase like "exact-tool admission", which would be a defect.
    """
    try:
        from ai.bloodhound_config import autonomous_unavailable_message
    except ImportError:  # pragma: no cover
        try:
            from ..ai.bloodhound_config import autonomous_unavailable_message  # type: ignore
        except ImportError:
            detail = f" {reason.strip()}" if reason and reason.strip() else ""
            return (
                "Autonomous execution is unavailable because BloodHound is not connected."
                f"{detail} Connect BloodHound and start a new chat."
            )
    return autonomous_unavailable_message(reason)



def _ghostwriter_reads_for(request: Any, model: Any):
    """The request's `ReadsBinding` in a conversation or supervised chat when its settings allow reads; else None."""
    if getattr(model, "mode", None) not in {"conversation", "supervised"}:
        return None
    from .ghostwriter_client import binding_from_settings, resolve_settings
    try:
        return binding_from_settings(resolve_settings(request))
    except Exception as exc:  # noqa: BLE001 - unreadable settings offer no reads; the type only, never a value
        logger.warning(f"Ghostwriter settings unreadable for this request ({type(exc).__name__}); no reads offered")
        return None


async def _source_review_report_for(request: Any, model: Any):
    """The report the operator chose for this chat, checked against Mythic for this request; None without one."""
    if getattr(model, "mode", None) not in {"conversation", "supervised"}:
        return None
    try:
        return await uploads.chosen_report(getattr(getattr(model, "mythic_client", None), "client", None), request)
    except Exception as exc:  # noqa: BLE001 - the store could not say whether the chat has a report
        logger.warning(f"Could not read this chat's source-review report choice ({type(exc).__name__})")
        return None


class SageChat(Chat):
    name = "sage"
    description = "Sage — AI red-team operator assistant (native Mythic v4.0.0 chat container)."
    # Mythic shows semver as the container's own version, so it is Sage's release version, not Mythic's.
    semver = agent_version()
    # rc5: the chat container's service icon (light + dark). Only sage.svg exists today, so it serves both
    # until a dedicated dark variant lands. Path is resolved from this module (…/sage_chat/) up to the sage root.
    agent_icon_path = str(Path(__file__).resolve().parent.parent / "sage.svg")
    dark_mode_agent_icon_path = str(Path(__file__).resolve().parent.parent / "sage.svg")
    models = SAGE_MODELS

    def _findings_watcher(self) -> FindingsWatcherManager:
        watcher = getattr(self, "_findings_watcher_manager", None)
        if watcher is None:
            watcher = FindingsWatcherManager(
                runtime=getattr(self, "_operation_memory_runtime", None)
            )
            self._findings_watcher_manager = watcher
        return watcher

    def _operation_memory(self) -> OperationMemoryRuntime:
        runtime = getattr(self, "_operation_memory_runtime", None)
        return runtime if runtime is not None else self._findings_watcher().runtime

    async def _retain_report_collection(self, request: ChatRequest, model: Any) -> None:
        """Admit only this native turn's paired task reads after checkpoint completion."""
        if (getattr(model, "mode", None) not in {"conversation", "supervised"}
                or not getattr(model, "_thread_id_override", None)):
            return
        getter = getattr(getattr(model, "graph", None), "aget_state", None)
        collector = getattr(model, "native_report_collection", None)
        if not callable(getter) or not callable(collector):
            return
        identity = f"chat:{request.ChannelID}:request:{request.RequestID}"
        try:
            snapshot = await getter(model._graph_run_config(model._session_thread_id()))
            values = getattr(snapshot, "values", None)
            if not isinstance(values, dict):
                return
            records = collector(values, identity)
            if not records:
                return
            client = getattr(getattr(model, "mythic_client", None), "client", None)
            from .operation_lifetime import verified_lifetime
            from .report_observations import admit_observations
            store = self._operation_memory().store
            # Admitted only for the lifetime the turn started in: a reset or identity loss since leaves it out.
            lifetime = await verified_lifetime(client, request.OperationID, db_path=store.db_path)
            current = lifetime.operation_uuid
            if current and current == getattr(model, "_report_operation_uuid_at_turn", None):
                await admit_observations(
                    store, request.OperationID, current,
                    channel_id=request.ChannelID, request_id=identity,
                    checkpoint_thread=model._session_thread_id(), records=records)
        except Exception as exc:
            logger.warning("Retained report collection unavailable (%s)", type(exc).__name__)

    async def handle_identity_report(self, request: ChatRequest, model: Any | None) -> str:
        """Verify the exact operation's lifetime (Mythic's operation UUID), then read its local retained sources."""
        unavailable = (
            "Retained task observations are unavailable. This report cannot establish identity or access."
        )
        mode = getattr(model, "mode", None)
        if model is None:
            try:
                mode = build_model_kwargs(request)["mode"]
            except Exception:
                return unavailable
        if mode not in {"conversation", "supervised"}:
            return "`/report identity` is available only in conversation or supervised mode."
        try:
            client = getattr(getattr(model, "mythic_client", None), "client", None)
            if client is None:
                from ai.langgraph.mythic_tools import MythicTools
                auth = MythicTools(operation_id=request.OperationID,
                    channel_id=request.ChannelID, apitoken_id=request.APITokenID)
                await auth.login()
                client = auth.client
            from .operation_lifetime import LEGACY_UNAVAILABLE_NOTICE, verified_lifetime
            from .report_observations import retained_observations
            store = self._operation_memory().store
            lifetime = await verified_lifetime(client, request.OperationID, db_path=store.db_path)
            current = lifetime.operation_uuid
            if not current:
                return unavailable
            if model is not None and current != getattr(model, "_operation_uuid", None):
                return unavailable  # a warm session from another lifetime of these numbers
            records, omitted, capacity_reached = await retained_observations(
                store, request.OperationID, current)
            from ai.langgraph.assisted_reporting import render_identity_report
            report = render_identity_report(records, operation_scope=(request.OperationID, current),
                                            omitted_sources=omitted, capacity_reached=capacity_reached)
            return f"{LEGACY_UNAVAILABLE_NOTICE}\n\n{report}" if lifetime.legacy_unavailable else report
        except Exception as exc:
            logger.warning("Identity report unavailable (%s)", type(exc).__name__)
            return unavailable

    @staticmethod
    async def _next_turn_mode(request: ChatRequest, model: Any | None) -> str:
        """The mode this chat's next request would run in, read without building its session.

        A `/mode` override holds only for the settings it was set under. When the settings changed since, ``auto``
        on either side wins, so a caller that refuses auto never admits it on a guess.
        """
        kwargs = build_model_kwargs(request)
        if model is not None:
            override = str(getattr(model, "mode", "") or "")
            base = str(getattr(model, "_chat_request_config_signature", "") or "")
        else:
            record = await load_channel_session_record(int(request.OperationID), int(request.ChannelID)) or {}
            override = str(record.get("mode_override") or "")
            base = str(record.get("mode_override_base_signature") or "")
        configured = str(kwargs["mode"])
        if override and base == _model_config_signature(kwargs, _bloodhound_env_or_empty(request)):
            return override
        return "auto" if "auto" in (override, configured) else configured

    async def handle_uploads(self, request: ChatRequest, model: Any | None, argument: str = "") -> str | None:
        """`/uploads`, or the answer to its card: the text that ends the request, or ``None`` once a card is open."""
        operation_uuid = str(request._sage_operation_uuid)  # verified for every request before a command runs
        try:
            mode = await self._next_turn_mode(request, model)
        except Exception as exc:
            logger.warning("`/uploads` could not read the chat's mode (%s)", type(exc).__name__)
            return uploads.MODE_UNREADABLE
        if mode not in {"conversation", "supervised"}:
            return uploads.MODE_REFUSAL
        answering = uploads.card_binding_of(request) is not None
        text = " ".join(argument.split())
        picked = uploads.picked_file(request, operation_uuid) if answering else {}
        if isinstance(picked, str):
            return picked
        if not answering and text.casefold() == "clear":
            return uploads.clear_report(request, operation_uuid)
        from ai.langgraph.mythic_tools import MythicTools
        tools = MythicTools(operation_id=request.OperationID, channel_id=request.ChannelID,
                            apitoken_id=request.APITokenID)
        try:
            await tools.login()
        except Exception as exc:
            logger.warning("`/uploads` could not log in to Mythic (%s)", type(exc).__name__)
        if tools.client is None:
            return uploads.NO_MYTHIC
        if answering:
            pursues_goal = mode == "supervised" and current_request_goal(request) is not None
            return await uploads.answer_upload_card(tools, request, operation_uuid, picked, pursues_goal=pursues_goal)
        card = await uploads.upload_card(tools, request, operation_uuid, text)
        if isinstance(card, str):
            return card
        await self.send_single_choice_request(request, **card, response_key=f"uploads:{request.RequestID}")
        return None

    async def handle_ghostwriter_report(self, request: ChatRequest, model: Any | None, *,
                                        check: bool = False) -> str:
        """Draft one Ghostwriter report finding per weakness this operation's ledger proves, as the operator.

        `check` is read-only: settings and where each came from, the token's role, the report's visibility, the
        library's size and the schema's operations. Unconfigured, nothing is called. The token is never shown.
        """
        mode = getattr(model, "mode", None)
        if model is None:
            try:
                mode = build_model_kwargs(request)["mode"]
            except Exception:
                return "Ghostwriter drafting is unavailable: this channel's mode could not be read."
        if mode not in {"conversation", "supervised"}:
            return "`/report ghostwriter` is available only in conversation or supervised mode."
        from .ghostwriter_client import GhostwriterClient, GhostwriterError, render_check, resolve_settings
        settings = resolve_settings(request)
        if check:
            if not settings.ready:
                return render_check(settings, None)
            try:
                status = await GhostwriterClient(settings.url, settings.token).check(report_id=settings.report_id)
            except GhostwriterError as exc:
                return render_check(settings, None, error=str(exc))
            return render_check(settings, status)
        if not settings.ready:
            return ("Ghostwriter is not configured, so nothing was drafted. `/report ghostwriter check` shows each "
                    "setting.\n\n" + "\n".join(f"- {problem}" for problem in settings.problems))
        try:
            from ai.langgraph.weakness_projection import proof_callback_ids, project
            from .config import resolve_llm_profile
            from .ghostwriter_drafts import (DraftTable, MythicEvidence, draft_findings, invoke_drafting_model,
                                             render_reply)
            from .slash import _resolve_chat_ledger
            tools = await _resolve_chat_ledger(model, request)
            binding = getattr(tools, "_ledger_binding", None)
            operation_uuid = str(getattr(binding, "operation_uuid", "") or "")
            if tools is None or not operation_uuid:
                return ("Ghostwriter drafting is unavailable: this operation's engagement ledger could not be read "
                        "for its current lifetime.")
            evidence = MythicEvidence(tools, request.OperationID)
            view = tools._ledger_view()
            identities = await evidence.callback_identities(proof_callback_ids(view.hops))
            projection = project(view.hops, view.graph_facts, binding.engagement_key,
                                 callback_identities=identities)
            table = DraftTable(self._operation_memory().store, request.OperationID, operation_uuid,
                               settings.report_id)

            async def invoke(messages):  # the channel's own route, the drafting call's schema
                return await invoke_drafting_model(resolve_llm_profile(request), messages)

            report = await draft_findings(projection, client=GhostwriterClient(settings.url, settings.token),
                                          table=table, evidence=evidence, invoke_model=invoke,
                                          report_id=settings.report_id)
            return render_reply(report, report_id=settings.report_id)
        except GhostwriterError as exc:
            return f"Ghostwriter drafting stopped: {exc}"
        except Exception as exc:
            logger.warning("Ghostwriter drafting unavailable (%s)", type(exc).__name__)
            return f"Ghostwriter drafting is unavailable ({type(exc).__name__})."

    async def on_container_start(
        self, message: ContainerOnStartMessage
    ) -> ContainerOnStartMessageResponse:
        watcher = self._findings_watcher()
        watcher_error: Exception | None = None
        try:
            await watcher.restore_operation(
                message.OperationID,
                server_name=message.ServerName,
                bootstrap_token=message.APIToken,
            )
        except Exception as exc:
            watcher_error = exc
        # A restart leaves this container's open requests with no owner, and Mythic refuses every
        # new prompt in their channels until they end. Never raises: the SDK requeues on an error.
        try:
            await self._reconcile_open_requests(message)
        except Exception as exc:
            logger.warning("Open-request reconciliation failed (%s)", type(exc).__name__)
        # Mythic posts EventLogErrorMessage as a warning in every operation's event log, without an API token.
        # The Phoenix default-password check runs at the first on-start only (ai/phoenix_auth.py).
        warnings: list[str] = []
        if watcher_error is not None:
            warnings.append(
                "Sage findings watcher startup failed before scheduling: "
                f"{type(watcher_error).__name__}."
            )
        try:
            phoenix_notice = await phoenix_auth.default_password_notice()
        except Exception as exc:
            phoenix_notice = None
            logger.warning("Phoenix default-password check failed (%s)", type(exc).__name__)
        if phoenix_notice:
            warnings.append(phoenix_notice)
        if watcher_error is not None:
            return ContainerOnStartMessageResponse(
                ContainerName=self.name,
                EventLogErrorMessage="\n\n".join(warnings),
            )
        return ContainerOnStartMessageResponse(
            ContainerName=self.name,
            EventLogInfoMessage=(
                "Sage Watcher startup profile reconciliation completed for operation "
                f"{message.OperationID}; use /watcher status to inspect the exact state."
            ),
            EventLogErrorMessage="\n\n".join(warnings),
        )

    def _start_request_receipt(self, request: ChatRequest) -> None:
        task = asyncio.get_running_loop().create_task(self._record_request_receipt(request))
        _RECEIPT_WRITES.add(task)
        task.add_done_callback(_RECEIPT_WRITES.discard)

    @staticmethod
    async def _record_request_receipt(request: ChatRequest) -> None:
        try:
            await record_request_receipt(
                request, process_uuid(), _VERIFIED_OPERATION_UUIDS.get(int(request.OperationID or 0))
            )
        except Exception as exc:
            # The turn goes on; without the receipt, a crash orphan of this request waits for the delivery window.
            logger.warning("Request receipt not recorded (%s)", type(exc).__name__)

    async def _onstart_client(self, message: ContainerOnStartMessage) -> Any:
        """Mythic client for the on-start token, through the Watcher's existing login owner."""
        return await self._findings_watcher().control_plane.login_onstart(
            str(message.APIToken or ""), server_name=str(message.ServerName or "")
        )

    async def _reconcile_open_requests(self, message: ContainerOnStartMessage) -> None:
        """End, or offer the saved decision of, each request a restart left without an owner."""
        operation_id = int(message.OperationID)
        if operation_id <= 0:
            return
        lock = _ONSTART_RECONCILE_LOCKS.setdefault(operation_id, asyncio.Lock())
        async with lock:
            client = await self._onstart_client(message)
            # Saved state under these numbers is used only for the operation lifetime that owns it.
            current = await self._onstart_operation_uuid(client, operation_id)
            # Every request in this read was created before it, so Mythic's publishing of it ends by read_at + window.
            read_at = time.monotonic()
            rows = await open_container_requests(client, operation_id, self.name)
            for row in rows:
                channel_id, request_id = int(row["channel_id"]), int(row["id"])
                try:
                    outcome = await self._reconcile_open_request(
                        client, operation_id, channel_id, request_id, str(row.get("status") or ""),
                        operation_uuid=current,
                    )
                except Exception as exc:
                    outcome = f"failed ({type(exc).__name__})"
                if outcome == _HELD_FOR_DELIVERY:
                    self._hold_for_delivery(
                        client, operation_id, channel_id, request_id, read_at + _DELIVERY_WINDOW_SECONDS
                    )
                logger.info(
                    "On-start reconciliation: operation %s channel %s request %s: %s",
                    operation_id, channel_id, request_id, outcome,
                )

    def _hold_for_delivery(
        self, client: Any, operation_id: int, channel_id: int, request_id: int, deadline: float
    ) -> None:
        """Re-check this request at ``deadline``; a later on-start keeps its earlier deadline and joins the one task."""
        held = _ONSTART_HELD.setdefault(operation_id, {})
        earlier = held.get(request_id)
        held[request_id] = (channel_id, min(deadline, earlier[1]) if earlier else deadline)
        _ONSTART_HOLD_CLIENTS[operation_id] = client
        task = _ONSTART_HOLD_TASKS.get(operation_id)
        if task is None or task.done():
            _ONSTART_HOLD_TASKS[operation_id] = asyncio.create_task(self._recheck_held_requests(operation_id))

    async def _recheck_held_requests(self, operation_id: int) -> None:
        """Once each held request's window has passed, reconcile it again if Mythic still shows it open. Never raises."""
        try:
            while True:
                held = _ONSTART_HELD.get(operation_id)
                if not held:
                    return
                wait = min(deadline for _channel, deadline in held.values()) - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                    continue
                lock = _ONSTART_RECONCILE_LOCKS.setdefault(operation_id, asyncio.Lock())
                async with lock:
                    now = time.monotonic()
                    due = {request_id: channel_id for request_id, (channel_id, deadline) in held.items()
                           if deadline <= now}
                    for request_id in due:
                        held.pop(request_id, None)
                    client = _ONSTART_HOLD_CLIENTS.get(operation_id)
                    current = await self._onstart_operation_uuid(client, operation_id)
                    rows = {int(row["id"]): row
                            for row in await open_container_requests(client, operation_id, self.name)}
                    for request_id, channel_id in due.items():
                        row = rows.get(request_id)
                        if row is None:
                            outcome = "left alone: no longer open"
                        else:
                            try:
                                outcome = await self._reconcile_open_request(
                                    client, operation_id, int(row["channel_id"]), request_id,
                                    str(row.get("status") or ""), after_window=True, operation_uuid=current,
                                )
                            except Exception as exc:
                                outcome = f"failed ({type(exc).__name__})"
                        logger.info(
                            "On-start re-check: operation %s channel %s request %s: %s",
                            operation_id, channel_id, request_id, outcome,
                        )
        except Exception as exc:
            logger.warning("Held-request re-check failed (%s)", type(exc).__name__)
        finally:
            if _ONSTART_HOLD_TASKS.get(operation_id) is asyncio.current_task():
                _ONSTART_HOLD_TASKS.pop(operation_id, None)

    @staticmethod
    async def _request_receipt(operation_id: int, request_id: int) -> tuple[str, str | None] | None:
        """``(process, operation_uuid)`` of the request's receipt; None when absent or unreadable."""
        try:
            return await request_receipt(operation_id, request_id)
        except Exception as exc:  # unreadable: treated as no receipt, so the request is held, never closed early
            logger.warning("Request receipt unreadable (%s)", type(exc).__name__)
            return None

    async def _onstart_operation_uuid(self, client: Any, operation_id: int) -> str | None:
        from .operation_lifetime import verified_lifetime

        lifetime = await verified_lifetime(client, int(operation_id), db_path=channel_session_db_path())
        found = lifetime.operation_uuid
        if found:
            _VERIFIED_OPERATION_UUIDS[int(operation_id)] = found
        else:
            logger.warning("On-start reconciliation could not verify operation %s's identity: %s",
                           operation_id, lifetime.reason)
        return found

    async def _owned_by(
        self, client: Any, operation_id: int, channel_id: int, record: dict[str, Any], current: str
    ) -> bool:
        """Whether ``record`` belongs to the current operation lifetime; a provable pre-owner record is bound."""
        owner = await load_channel_owner(operation_id, channel_id)
        if owner is not None:
            saved = record.get("operation_uuid")
            return owner == current and saved in (None, current)
        thread_id = str(record.get("thread_id") or "")
        saved = record.get("operation_uuid")
        if isinstance(saved, str) and saved:
            proven = saved == current
        elif isinstance(record.get("engagement_uuid"), str) and record["engagement_uuid"]:
            # The lifetime's conversion already bound every record its engagement marker proved; this one it did not.
            proven = False
        else:
            proven = await self._card_proves_generation(client, operation_id, channel_id, record)
        return proven and await bind_channel_owner(operation_id, channel_id, current, thread_id=thread_id)

    @staticmethod
    def _request_task_live(request_id: int) -> bool:
        task = _sdk_chat.chatRequestTasks.get(int(request_id))
        return task is not None and not task.done()

    async def _reconcile_open_request(
        self,
        client: Any,
        operation_id: int,
        channel_id: int,
        request_id: int,
        status: str = "",
        *,
        after_window: bool = False,
        operation_uuid: str | None = None,
    ) -> str:
        target = ChatRequest(
            container_name=self.name,
            operation_id=operation_id,
            channel_id=channel_id,
            request_id=request_id,
        )
        target._sage_operation_uuid = operation_uuid
        # Fencing: never touch a request this process is serving.
        if self._request_task_live(request_id):
            return "fenced: request task live"
        lock = _CHANNEL_TURN_LOCKS.setdefault(channel_session_key(target), asyncio.Lock())
        if lock.locked():
            return "fenced: channel turn in progress"
        async with lock:
            if self._request_task_live(request_id):
                return "fenced: request task live"
            if await get_channel_session(target) is not None:
                return "fenced: channel session registered"
            if not operation_uuid:
                # Which lifetime saved this channel's state, or received this request, cannot be told: never close
                # or offer from it. Mythic may still deliver the request; the re-check reads the identity again.
                return _HELD_FOR_DELIVERY if not after_window else "left open: operation identity unavailable"
            request_key = f"chat:{channel_id}:request:{request_id}"
            try:
                record = await load_channel_session_record(operation_id, channel_id)
            except Exception:
                record = None
            if isinstance(record, dict) and not await self._owned_by(
                client, operation_id, channel_id, record, operation_uuid
            ):
                # Saved by an earlier Mythic operation under the same numbers: its claims and cards are not
                # this request's.
                record = None
            if isinstance(record, dict) and record.get("status") == CHANNEL_SESSION_ACTIVE:
                claim = record.get("claim")
                if (
                    isinstance(claim, dict)
                    and claim.get("status") == "claimed"
                    and claim.get("request_id") == request_key
                ):
                    # The next prompt's restore reports the exact task status; never resumed.
                    await self._close_open_request(target, CLAIM_CLOSED_NOTICE)
                    return "closed: unconsumed claim"
                pending = record.get("pending")
                context = pending.get("context") if isinstance(pending, dict) else None
                if isinstance(context, dict) and context.get("request_id") == request_key:
                    return await self._offer_or_close(client, target, record, context)
            # A turn sends nothing to Mythic before its final answer, so ``pending`` alone cannot tell a request
            # still being delivered from one a dead process received. The receipt can.
            if status == "pending":
                received = await self._request_receipt(operation_id, request_id)
                received_by, received_in = received if received else (None, None)
                if received_by == process_uuid():
                    return "left open: received by this process"
                if received_by is not None and received_in != operation_uuid:
                    # Another process's receipt for these numbers from an unknown or earlier operation lifetime.
                    received_by = None
                if received_by is None:
                    if not after_window:
                        return _HELD_FOR_DELIVERY
                    await self._close_open_request(target, TURN_CLOSED_NOTICE)
                    return "closed: not delivered within Mythic's delivery window"
            await self._close_open_request(target, TURN_CLOSED_NOTICE)
            return "closed: no card"

    _CONTINUATION_BINDING_KEYS = (
        "control_id", "request_id", "native_request_id", "thread_id",
        "source_approval_id", "source_message_id", "decision_digest", "operation_id",
    )

    @classmethod
    def _continuation_binding(cls, continuation: dict[str, Any]) -> dict[str, str]:
        return {key: str(continuation.get(key) or "") for key in cls._CONTINUATION_BINDING_KEYS}

    @staticmethod
    def _continuation_key(continuation: dict[str, Any]) -> str:
        return f"restoration:{continuation.get('native_request_id')}:continue:{continuation.get('control_id')}"

    async def _offer_or_close(
        self,
        client: Any,
        target: ChatRequest,
        record: dict[str, Any],
        context: dict[str, Any],
    ) -> str:
        """Leave a pending card open; offer a decided card's saved decision; close anything unprovable.

        A decided card row cannot say whether Mythic delivered the decision, still has it queued,
        or refused it while Sage was down. Startup therefore never applies or discards it: it
        offers one Continue/Stop control in the same request and keeps the original approval
        context valid, so either the original delivery or Continue claims it exactly once.
        """
        operation_id, channel_id = int(target.OperationID), int(target.ChannelID)
        thread_id = str(record.get("thread_id") or "")
        approval_id = str(context.get("approval_id") or "")
        try:
            row = await read_card_row(client, operation_id, channel_id, approval_id)
        except Exception:
            row = None
        state = card_row_state(row)
        if state == "pending":
            return "left open: card pending in Mythic"
        if state != "decided":
            return await self._close_card_request(
                target, thread_id, "its card could not be read in Mythic"
            )
        pending = record.get("pending") if isinstance(record.get("pending"), dict) else {}
        if not isinstance(pending.get("lifecycle"), dict):
            return await self._close_card_request(
                target, thread_id, "it was saved without its request state"
            )
        controller = pending["lifecycle"].get("controller")
        proposal = controller.get("proposal") if isinstance(controller, dict) else None
        if controller is not None:
            # A paused controller move's card actions are saved with its continuation, not in a checkpoint.
            action_requests = (
                [{"name": proposal.get("tool"), "args": proposal.get("args"),
                  "display_name": proposal.get("display_name") or ""}]
                if isinstance(proposal, dict) else []
            )
        else:
            try:
                action_requests = await paused_action_requests(channel_session_db_path(), thread_id)
            except Exception:
                action_requests = []
        restored, _contract, reason = restored_pending_context(pending, action_requests, thread_id)
        if restored is None:
            return await self._close_card_request(target, thread_id, reason)
        envelope = input_response_from_card_row(row)
        digest = saved_decision_digest(envelope)
        continuation = record.get("continuation") if isinstance(record.get("continuation"), dict) else None
        same = bool(
            continuation
            and continuation.get("source_approval_id") == approval_id
            and continuation.get("decision_digest") == digest
            and continuation.get("native_request_id") == str(target.RequestID)
            and continuation.get("thread_id") == thread_id
        )
        n = 1
        if same:
            if continuation.get("status") != "offered":
                return await self._close_card_request(
                    target, thread_id, "its saved decision was already handled"
                )
            try:
                control = await read_control_row(
                    client, operation_id, channel_id, str(continuation.get("control_id") or "")
                )
            except Exception:
                return "left open: Continue/Stop card unreadable"
            choice = control_row_choice(control)
            if choice == "pending":
                return "left open: Continue/Stop card pending"
            if choice == "stop":
                return await self._revoke_continuation(target, thread_id, continuation)
            if control is None:
                # Saved before its card reached Mythic: send it under the same stable key.
                await self._send_continuation_card(target, continuation, envelope, row)
                return "continuation sent"
            if choice != "continue":
                return await self._close_card_request(
                    target, thread_id, "its Continue/Stop card could not be read in Mythic"
                )
            # Continue was chosen while Sage could not receive it: never resend an answered key.
            n = int(continuation.get("n") or 1) + 1
        binding = {
            "control_id": f"{approval_id}:{n}",
            "request_id": str(context.get("request_id") or ""),
            "native_request_id": str(target.RequestID),
            "thread_id": thread_id,
            "source_approval_id": approval_id,
            "source_message_id": str(row.get("id")),
            "decision_digest": digest,
            "operation_id": str(operation_id),
        }
        continuation = {**binding, "n": n, "status": "offered"}
        # Write-ahead: the record names the control before it exists, so a crash before the send
        # is repaired by sending the same key at the next start.
        saved = await update_channel_session_record(
            operation_id, channel_id, expected_thread_id=thread_id, continuation=continuation,
            expected_operation_uuid=getattr(target, "_sage_operation_uuid", None),
        )
        if not saved:
            return await self._close_card_request(target, thread_id, "its saved session changed")
        await self._send_continuation_card(target, continuation, envelope, row)
        return "continuation offered"

    async def _send_continuation_card(
        self,
        target: ChatRequest,
        continuation: dict[str, Any],
        envelope: Any,
        source_row: dict[str, Any],
    ) -> None:
        source_card = ((source_row.get("metadata") or {}).get("input_requested") or {})
        title = str(source_card.get("title") or "").strip()
        kwargs = continuation_card(
            self._continuation_binding(continuation),
            saved_action=str(getattr(envelope, "Action", "") or ""),
            tool_label=f"“{title}”" if title else "",
        )
        await self.send_single_choice_request(
            target,
            title=kwargs["title"],
            prompt=kwargs["prompt"],
            choices=kwargs["choices"],
            description=kwargs["description"],
            data=kwargs["data"],
            response_key=self._continuation_key(continuation),
        )

    async def _revoke_continuation(
        self, target: ChatRequest, thread_id: str, continuation: dict[str, Any]
    ) -> str:
        """Stop chosen (or the request cancelled) while Sage could not receive it: nothing runs."""
        try:
            await update_channel_session_record(
                int(target.OperationID),
                int(target.ChannelID),
                expected_thread_id=thread_id,
                expected_operation_uuid=getattr(target, "_sage_operation_uuid", None),
                pending=None,
                continuation={**continuation, "status": "stopped"},
            )
        except Exception:
            logger.warning("Stopped saved decision was not recorded", exc_info=True)
        await self._close_open_request(target, CONTINUATION_STOPPED_NOTICE)
        return "closed: saved decision stopped"

    async def _resolve_saved_decision(
        self, request: ChatRequest, model: Any
    ) -> tuple[str, str, dict[str, Any] | None]:
        """Route an input response against the channel's saved decision: ``(outcome, notice, continuation)``.

        ``continue``: a Continue answer; ``request.InputResponse`` now carries the original card's
        stored decision, re-read from Mythic and unchanged. ``superseded``: the original decision
        arrived itself while a control was offered and not stopped. ``stop``: Stop was chosen (or
        the request cancelled, or the saved decision cannot be proven); nothing may run.
        ``hold``: whether the control was answered cannot be read; nothing runs, the request stays
        open. ``stale``: a duplicate or late answer for a request whose decision is already handled
        or still pending on another card; it must neither act nor end that request. ``""``: no
        saved decision is involved; the existing claim path decides.
        """
        operation_id, channel_id = int(request.OperationID), int(request.ChannelID)
        native = int(request.RequestID)
        try:
            record = await load_channel_session_record(operation_id, channel_id)
        except Exception:
            record = None
        if (
            not isinstance(record, dict)
            or record.get("status") != CHANNEL_SESSION_ACTIVE
            or record.get("thread_id") != getattr(model, "_thread_id_override", None)
        ):
            return "", "", None
        continuation = record.get("continuation") if isinstance(record.get("continuation"), dict) else None
        offered = bool(
            continuation
            and continuation.get("status") == "offered"
            and continuation.get("native_request_id") == str(native)
        )
        pending = record.get("pending") if isinstance(record.get("pending"), dict) else {}
        pending_context = pending.get("context") if isinstance(pending.get("context"), dict) else {}
        binding = continuation_binding_of(request)
        if binding is not None:
            expected = self._continuation_binding(continuation) if offered else None
            if expected is None or binding != expected:
                return "stale", STALE_RESPONSE_NOTICE, None
            choice = continuation_choice(request, expected)
            if not choice:
                return "stale", STALE_RESPONSE_NOTICE, None
            if choice == STOP_CHOICE:
                return "stop", CONTINUATION_STOPPED_NOTICE, continuation
            try:
                client = await self._mythic_read_client(request, model)
                row = await read_card_row(
                    client, operation_id, channel_id, str(continuation.get("source_approval_id") or "")
                )
            except Exception:
                row = None
            envelope = input_response_from_card_row(row)
            if (
                envelope is None
                or saved_decision_digest(envelope) != continuation.get("decision_digest")
                or str(envelope.InputRequestMessageID) != str(continuation.get("source_message_id"))
            ):
                return "stop", SAVED_DECISION_UNAVAILABLE_NOTICE, continuation
            request.InputResponse = envelope
            return "continue", "", continuation
        matches = approval_response_matches(request, getattr(model, "_pending_approval_context", None))
        if (
            offered
            and matches
            and pending_context.get("approval_id") == continuation.get("source_approval_id")
        ):
            try:
                client = await self._mythic_read_client(request, model)
                control = await read_control_row(
                    client, operation_id, channel_id, str(continuation.get("control_id") or "")
                )
            except Exception:
                control = None
            choice = control_row_choice(control)
            if choice == "stop":
                return "stop", CONTINUATION_STOPPED_NOTICE, continuation
            if choice in {"pending", "continue"}:
                return "superseded", "", continuation
            return "hold", CONTROL_UNCONFIRMED_NOTICE, continuation
        if not matches:
            claim = record.get("claim") if isinstance(record.get("claim"), dict) else {}
            owned = (
                request_number(claim.get("request_id"), channel_id) == native
                or request_number(pending_context.get("request_id"), channel_id) == native
                or bool(continuation and continuation.get("native_request_id") == str(native))
            )
            if owned:
                return "stale", STALE_RESPONSE_NOTICE, None
        return "", "", None

    async def _retire_control_row(
        self, request: ChatRequest, model: Any, continuation: dict[str, Any]
    ) -> None:
        """Mark an unused Continue/Stop card no longer answerable before its request ends."""
        try:
            client = await self._mythic_read_client(request, model)
            row = await read_control_row(
                client, int(request.OperationID), int(request.ChannelID),
                str(continuation.get("control_id") or ""),
            )
            if control_row_choice(row) != "pending":
                return
            card = dict(((row.get("metadata") or {}).get("input_requested")) or {})
            card.update({
                "status": "cancelled",
                "response": {
                    "action": "cancel",
                    "reason": "The original decision arrived and was applied; this card is no longer needed.",
                    "input_request_message_id": row.get("id"),
                },
            })
            await self.send_response(
                request,
                response_key=self._continuation_key(continuation),
                content="",
                status="complete",
                complete=False,
                complete_request=False,
                metadata={"special_type": "input_requested", "input_requested": card},
            )
        except Exception:
            logger.warning("Unused Continue/Stop card was not retired", exc_info=True)

    async def _close_card_request(self, target: ChatRequest, thread_id: str, reason: str) -> str:
        # Clearing the card lets the next prompt's restore retire the paused call with history kept.
        try:
            await update_channel_session_record(
                int(target.OperationID),
                int(target.ChannelID),
                expected_thread_id=thread_id,
                expected_operation_uuid=getattr(target, "_sage_operation_uuid", None),
                pending=None,
            )
        except Exception:
            logger.warning("Pending card could not be cleared after reconciliation", exc_info=True)
        await self._close_open_request(target, card_closed_notice(reason))
        return f"closed: card not re-asked ({reason})"

    async def _close_open_request(self, target: ChatRequest, notice: str) -> None:
        await self.send_complete(
            target,
            f"restoration:{target.RequestID}:closed",
            content=notice,
            complete_request=True,
        )

    async def handle_model_command(self, request: ChatRequest, model: Any, argument: str) -> str:
        """``/model``: show this chat's model, or write a new one to the chat's Model setting in Mythic."""
        from .model_command import parse_model_argument, write_channel_model

        value, usage = parse_model_argument(argument)
        if usage:
            return usage
        try:
            profile = resolve_llm_profile(request)
            configured, source = profile.model, profile.source_for("model")
        except Exception as exc:  # an invalid route still lets the operator see and fix the model
            configured = str((getattr(request, "Config", None) or {}).get("model") or "")
            source = f"settings not fully resolved: {exc}"
        live = str(getattr(model, "model", "") or "") if model is not None else ""
        if not value:
            text = (
                f"This chat's model is `{configured or '(not set)'}` ({source}). Change it with `/model <name>` "
                "or the chat's **Model** setting; the conversation continues with the new model."
            )
            if live and live != configured:
                text += f" This chat's session is still using `{live}` until your next message."
            return text
        try:
            client = await self._mythic_read_client(request, model)
            failure = await write_channel_model(self, request, client, value)
        except Exception as exc:
            from ai.langgraph.operator_error import operator_error_text

            failure = operator_error_text(exc)
        if failure:
            return (
                f"Mythic did not change this chat's model: {failure}. The model is still "
                f"`{configured or live or '(not set)'}`."
            )
        text = (
            f"Model set to `{value}` in this chat's settings. It applies to your next message, and the "
            "conversation continues."
        )
        if model is not None and (
            getattr(model, "_hitl_card_pending", False)
            or isinstance(getattr(model, "_controller_hitl_pending", None), dict)
        ):
            text += f" An approval raised by `{live}` is still waiting; `{live}` answers it first."
        return text

    async def handle_finding_command(
        self,
        request: ChatRequest,
        model: Any | None,
    ) -> str:
        """Render the watcher-owned current view without entering the model runtime."""
        try:
            view, snapshot = await self._operation_memory().current_view(
                str(request.OperationID)
            )
            watcher = self._findings_watcher().status(str(request.OperationID))
            return (
                render_findings_markdown(view, snapshot)
                + "\n\n---\n\n"
                + render_watcher_status(watcher)
            )
        except Exception as exc:
            logger.warning(
                f"Operation-memory view failed for operation "
                f"{request.OperationID}: {exc}"
            )
            return (
                "Operation findings are unavailable because Sage could not read "
                "the watcher-owned operation evidence index."
            )

    async def handle_watcher_command(self, request: ChatRequest, argument: str) -> str:
        action = str(argument or "status").strip().casefold() or "status"
        try:
            if action == "apply":
                channel = await self._findings_watcher().control_plane.inspect_request_channel(request)
                record = await self._findings_watcher().apply_profile(request, channel)
                return (
                    f"Watcher profile generation `{record.generation}` applied from locked owner "
                    f"`{record.owner_channel_name}` (`{record.owner_channel_id}`).\n\n"
                    + render_watcher_status(self._findings_watcher().status(str(request.OperationID)))
                )
            owner_channel_id: int | None = None
            if action != "status":
                channel = await self._findings_watcher().control_plane.inspect_request_channel(request)
                if not channel.valid_owner_candidate:
                    raise WatcherOwnerConflict("Watcher control channel is not active and locked")
                owner_channel_id = channel.channel_id
            status = await self._findings_watcher().command(
                str(request.OperationID), action, owner_channel_id=owner_channel_id
            )
        except (ValueError, WatcherOwnerConflict, WatcherControlBoundaryError) as exc:
            return (
                f"Watcher control denied: `{type(exc).__name__}`. "
                "Use `/watcher status`; apply or mutate only from the exact active locked `Sage Watcher` owner. "
                "Valid controls: `/watcher apply|scan|pause|resume|interval <seconds>|interval default`."
            )
        return render_watcher_status(status)

    @staticmethod
    def _bloodhound_connection_locally_pinned(server: Any) -> bool:
        try:
            from ai.mcp import MCPManager
        except ImportError:  # pragma: no cover
            from ..ai.mcp import MCPManager  # type: ignore
        return bool(MCPManager.is_bloodhound_server(server))

    def _bloodhound_admission(self, connected: bool) -> tuple[bool, str]:
        """(admitted, why not): exact-tool admission of the one locally pinned BloodHound server.

        The single admission rule for both the connect path and the per-turn state, so the chip, the guard
        and the autonomous refusal cannot disagree about whether BloodHound is usable.
        """
        try:
            from ai.bloodhound_config import bloodhound_tool_admission
        except ImportError:  # pragma: no cover
            from ..ai.bloodhound_config import bloodhound_tool_admission  # type: ignore
        admission = bloodhound_tool_admission()
        ready = bool(admission.get("ready"))
        admitted = bool(connected and ready and self._bloodhound_connection_locally_pinned(admission.get("server")))
        if admitted:
            return True, ""
        return False, (_BLOODHOUND_NOT_PINNED if connected and ready else str(admission.get("reason") or ""))

    def _bloodhound_channel_records(self) -> tuple[dict, dict]:
        """(last connect message, last observed state) per (operation, channel), for this process's lifetime.

        On the service, not the Model: a Model is rebuilt on a settings change, a model switch or a restore,
        and a flag kept there would forget that the channel was already told.
        """
        records = getattr(self, "_bloodhound_records", None)
        if records is None:
            records = ({}, {})
            self._bloodhound_records = records
        return records

    @staticmethod
    def _bloodhound_channel_key(request: Any) -> tuple[str, str]:
        return (str(getattr(request, "OperationID", "")), str(getattr(request, "ChannelID", "")))

    async def _ensure_bloodhound_connected(
        self,
        *,
        autonomous_required: bool = False,
        request: Any = None,
    ) -> bool:
        """Lazily auto-connect the BloodHound MCP on the chat-request path.

        Connected here rather than at container boot on purpose: the MCP stdio session is bound to the
        event loop that creates it, so it must be opened from the same serving loop that later runs the
        graph (see ``ai/bloodhound_config.ensure_bloodhound_connected``). Process-global, so only the
        first channel to reach this actually connects; all later sessions no-op. Needs
        ``SAGE_BLOODHOUND_MCP_DIR`` (or an explicit dir) to locate the MCP server.

        Supervised/non-autonomous chat remains fail-soft so operators can still inspect a degraded
        session. Autonomous chat is different: it must fail closed before ``Model.initialize()``
        unless the canonical BloodHound server exposes the exact required tool names.
        """
        try:
            from ai.bloodhound_config import credential_diagnostic, ensure_bloodhound_connected
        except ImportError:  # pragma: no cover
            from ..ai.bloodhound_config import credential_diagnostic, ensure_bloodhound_connected  # type: ignore
        bloodhound_env: dict[str, str] = {}
        if request is not None:
            try:
                try:
                    from .config import build_bloodhound_env
                except ImportError:  # pragma: no cover
                    from config import build_bloodhound_env  # type: ignore
                bloodhound_env = build_bloodhound_env(request)
            except Exception as exc:  # pragma: no cover - resolution must never block connect
                logger.debug(f"BloodHound credential resolution skipped: {exc}")
        try:
            connected, message = await ensure_bloodhound_connected(env=bloodhound_env or None)
            if request is not None:
                # The channel's last connect outcome is the reason its turn state reads unavailable when no
                # session is admitted. Kept per channel: the connection is process-global, its outcome is not.
                self._bloodhound_channel_records()[0][self._bloodhound_channel_key(request)] = message
            summary = f"BloodHound auto-connect (chat): {message}" + (
                f" [credentials supplied: {sorted(bloodhound_env)}]" if bloodhound_env else ""
            )
            if connected:
                logger.info(summary)
            else:
                # WARNING, not INFO, because Mythic runs this container at DEBUG_LEVEL=warning and
                # sets that level itself. An INFO diagnostic here is discarded before it reaches
                # anyone: the container showed four `McpError: Connection closed` failures and ZERO
                # explanations, because the one line that named the missing variable was filtered
                # out. Success stays at INFO — a working connect is not news.
                logger.warning(f"{summary}\n{credential_diagnostic(bloodhound_env)}")
            admitted, not_admitted_reason = self._bloodhound_admission(connected)
            if autonomous_required and not admitted:
                raise RuntimeError(_bloodhound_unavailable_message(not_admitted_reason))
        except Exception as exc:
            if autonomous_required:
                raise RuntimeError(_bloodhound_unavailable_message(str(exc))) from exc
            if request is not None:
                self._bloodhound_channel_records()[0][self._bloodhound_channel_key(request)] = (
                    f"BloodHound auto-connect skipped: {exc}"
                )
            # Same reasoning as the not-connected branch above: this path swallows the failure so
            # conversation chat stays fail-soft, and at DEBUG it swallowed the reason too.
            logger.warning(
                f"BloodHound auto-connect (chat) skipped: {exc}\n"
                f"{credential_diagnostic(bloodhound_env)}"
            )
            return False
        if autonomous_required:
            # Exact tool names do not prove the server can report ingest status, and an autonomous solve
            # that cannot verify its graph collection must not start. One live status read decides it.
            # Conversation and supervised stay fail-soft: their degraded-ingest notice is sent per turn.
            try:
                from ai.bloodhound_config import autonomous_ingest_unavailable_message, probe_ingest_contract
            except ImportError:  # pragma: no cover
                from ..ai.bloodhound_config import (  # type: ignore
                    autonomous_ingest_unavailable_message,
                    probe_ingest_contract,
                )
            contract = await probe_ingest_contract()
            if not contract.ready:
                logger.warning(f"BloodHound ingest contract not ready ({contract.kind}): {contract.reason}")
                raise RuntimeError(autonomous_ingest_unavailable_message(contract))
        return admitted

    async def _refresh_auth_context(self, model: Any, request: ChatRequest) -> None:
        """Assert that a reused model still belongs to the same Mythic auth identity.

        A Model contains checkpoint history, engagement evidence, and raw credential caches. Re-login
        cannot safely transfer that state to a different token or operation; callers must rotate the
        entire session instead.
        """
        token_changed = getattr(model, "apitoken_id", None) != request.APITokenID
        operation_changed = getattr(model, "operation_id", None) != request.OperationID
        if token_changed or operation_changed:
            raise RuntimeError("Mythic auth identity changed; a fresh Sage session is required.")

    @staticmethod
    async def _stop_and_close_request_lifecycles(
        model: Any,
        *,
        status: str,
        reason: str = "session_rotated",
    ) -> None:
        """End a session's request lifecycle and tell the operator why.

        `reason` defaults to session rotation rather than to an operator stop, because **no caller
        of this helper is an operator pressing stop** — they are identity/config rotation and
        refused resumes. Reporting "Session stopped by operator" here sends operators looking for a
        stop they never issued.
        """
        try:
            from ai.langgraph.model import stop_notice_for
        except ImportError:  # matches the lazy relative-import fallback used elsewhere in this file
            from ..ai.langgraph.model import stop_notice_for  # type: ignore

        try:
            model.request_stop(reason)
        except Exception:
            logger.warning("request_stop() failed during lifecycle cleanup", exc_info=True)
        emit_terminal = getattr(model, "_emit_operator_stop", None)
        if callable(emit_terminal) and status in {"stopped", "cancelled"}:
            try:
                await emit_terminal(
                    _with_task_provenance(model, stop_notice_for(reason)),
                    status=status,
                )
                return
            except Exception:
                logger.warning(
                    "request lifecycle terminalization failed",
                    exc_info=True,
                )
        close_all = getattr(model, "_close_all_request_lifecycles", None)
        if not callable(close_all):
            close_all = getattr(model, "_close_all_delegations", None)
        if callable(close_all):
            try:
                await close_all(status=status)
            except Exception:
                logger.warning("request lifecycle cleanup failed", exc_info=True)

    async def _rotate_auth_changed_session(self, request: ChatRequest, model: Any | None) -> Any | None:
        if model is None:
            return None
        if (
            getattr(model, "apitoken_id", None) == request.APITokenID
            and getattr(model, "operation_id", None) == request.OperationID
        ):
            return model
        await self._stop_and_close_request_lifecycles(
            model, status="stopped", reason="session_rotated"
        )
        await drop_channel_session(request, expected_model=model)
        logger.info("Rotated Sage channel session after Mythic token/operation identity changed")
        return None

    async def _get_or_create_model(self, request: ChatRequest) -> tuple[Any, bool]:
        """Return ``(model, preexisted)`` for this channel.

        A found session is reused only when its full resolved constructor config still matches the
        current request. Provider/model credentials and routing topology are initialization-owned, so
        any change rotates the Model instead of mutating a partially stale graph in place.
        """
        kwargs = build_model_kwargs(request)
        try:
            bloodhound_env = build_bloodhound_env(request)
        except Exception as exc:  # pragma: no cover - resolution must never block a chat turn
            logger.debug(f"BloodHound credential resolution skipped for signature: {exc}")
            bloodhound_env = {}
        config_signature = _model_config_signature(kwargs, bloodhound_env)
        existing = await get_channel_session(request)
        existing = await self._rotate_auth_changed_session(request, existing)
        if existing is not None and (
            getattr(existing, "_chat_request_config_signature", "") != config_signature
            or not _runtime_routing_matches(
                existing,
                kwargs,
                config_signature=config_signature,
            )
        ):
            continued = await self._continue_settings_change(
                request, existing, kwargs, config_signature,
                _core_config_signature(kwargs, bloodhound_env),
            )
            if continued is not None and continued is not existing:
                return continued, True
            if continued is None:
                await self._stop_and_close_request_lifecycles(
                    existing,
                    status="stopped",
                    reason="session_rotated",
                )
                await drop_channel_session(request, expected_model=existing)
                logger.info("Rotated Sage channel session after ChatRequest configuration changed")
                existing = None
            # Otherwise the change is held: the existing Model keeps serving this request unchanged.
        if existing is not None:
            existing._native_chat_explicit_hitl = True
            await self._refresh_auth_context(existing, request)
            if _pursues_objective(existing, request):
                admitted = await self._ensure_bloodhound_connected(
                    autonomous_required=True, request=request
                )
                if not getattr(existing, "_bloodhound_exact_admission_at_initialize", False):
                    raise RuntimeError(
                        _bloodhound_unavailable_message(
                            "This session's graph was built while BloodHound was unavailable, so it "
                            "has no attack-graph tools; start a new chat once BloodHound is "
                            "connected."
                        )
                    )
                if not admitted:
                    raise RuntimeError(
                        _bloodhound_unavailable_message(
                            "BloodHound was connected when this session started but is not "
                            "available on this turn."
                        )
                    )
            else:
                # Fail-soft keep-warm, in every mode, not only autonomous: without it a reused
                # conversation/supervised session never tries to connect BloodHound, and an operator
                # who configured it and kept chatting sees nothing happen, not even an error.
                # Idempotent when already connected. Note this cannot retro-fit tools into
                # THIS session's graph (Model.initialize() already resolved its tool list); the
                # signature change above is what rebuilds the session when configuration changes.
                await self._ensure_bloodhound_connected(request=request)
            return existing, True

        model = await self._build_model(request, kwargs, config_signature)
        await put_channel_session(request, model)
        await self._save_session_record(request, model)
        try:
            await clear_channel_without_session(request)
        except Exception:
            logger.warning("New-channel mark was not cleared; the saved record takes precedence", exc_info=True)
        return model, False

    async def _mark_if_never_built(self, request: ChatRequest) -> None:
        """Mark a channel with no saved record as new; a record always takes precedence."""
        try:
            if await load_channel_session_record(int(request.OperationID), int(request.ChannelID)) is None:
                await mark_channel_without_session(request)
        except Exception:
            logger.warning("New-channel mark was not saved", exc_info=True)

    async def _settings_change_state(self, request: ChatRequest, model: Any) -> str:
        """``idle``, ``pending`` (consent or work is outstanding on this session) or ``unverified``."""
        if getattr(request, "InputResponse", None) is not None:
            return "pending"
        if getattr(model, "_hitl_card_pending", False) or isinstance(
            getattr(model, "_controller_hitl_pending", None), dict
        ):
            return "pending"
        thread_id = str(getattr(model, "_thread_id_override", "") or "")
        if not thread_id:
            return "unverified"
        try:
            if await model._hitl_interrupt_pending(thread_id):
                return "pending"
            record = await load_channel_session_record(int(request.OperationID), int(request.ChannelID))
        except Exception:
            logger.warning("Settings change could not verify an idle channel", exc_info=True)
            return "unverified"
        if (
            record is None
            or record.get("status") != CHANNEL_SESSION_ACTIVE
            or record.get("thread_id") != thread_id
        ):
            return "unverified"
        if record.get("pending") or _claim_outstanding(record):
            return "pending"
        return "idle"

    async def _continue_settings_change(
        self,
        request: ChatRequest,
        existing: Any,
        kwargs: dict[str, Any],
        config_signature: str,
        core_signature: str,
    ) -> Any | None:
        """Rebuild an idle session on its own generation when only the model, OpenAI route settings or reasoning
        effort changed.

        Returns the new registered Model; the existing Model, marked held, when an approval, decision or
        controller step is outstanding (consent never crosses a model change); or ``None`` to keep today's
        rotation (any other change, or a record that cannot be verified). The replacement is built before
        the existing Model is released, so a build failure leaves the channel exactly as it was. The
        checkpoint stays the owner of history; the new Model restores from it exactly as a restart does.
        """
        stored_core = str(getattr(existing, "_chat_request_core_signature", "") or "")
        if not stored_core or stored_core != core_signature:
            return None
        state = await self._settings_change_state(request, existing)
        if state == "unverified":
            return None
        if state == "pending":
            existing._held_change_model = str(getattr(existing, "model", "") or "")
            return existing
        thread_id = str(existing._thread_id_override)
        old_signature = str(getattr(existing, "_chat_request_config_signature", "") or "")
        # The running chat keeps the skills it verified when it started; only a new or restored chat reads the
        # skill folders again.
        model = await self._build_model(request, kwargs, config_signature, thread_id=thread_id,
                                        skill_catalog=getattr(existing, "_skill_catalog", None))
        override = str(getattr(existing, "_chat_mode_override", "") or "")
        if override and getattr(existing, "_chat_mode_override_base_signature", "") == old_signature:
            self._apply_saved_mode_override(model, {
                "mode_override": override,
                "mode_override_base_signature": config_signature,
            }, config_signature)
        try:
            await model.restore_session_state_from_checkpoint(thread_id)
        except LookupError:
            pass  # a generation whose only request failed before any checkpoint write
        await drop_channel_session(request, expected_model=existing, retire=False)
        await put_channel_session(request, model)
        await self._save_session_record(request, model)
        model._settings_continuation_notice = _settings_notice(
            str(getattr(existing, "model", "") or ""), str(getattr(model, "model", "") or "")
        )
        logger.info("Applied changed model, OpenAI route or reasoning effort settings on the channel's existing generation")
        return model

    async def _construct_model(self, kwargs: dict[str, Any]) -> Any:
        # Lazy import: keep the heavy LangGraph/LangChain import off the module load path so the pure
        # config/streaming/models modules (and their tests) don't pull it in.
        try:
            from ai.langgraph.model import Model
        except ImportError:  # pragma: no cover
            from ..ai.langgraph.model import Model  # type: ignore

        return Model(**kwargs)

    async def _initialize_model(self, model: Any) -> None:
        await model.initialize()
        # The chat container always runs at full detail — the collapsible tool cards ARE the "verbose"
        # view, so there is no operator verbose toggle (removed). set_verbose(True) also enables the local
        # tmux stream log; user-facing tool detail always renders as cards regardless of this flag.
        model.set_verbose(True)

    async def _build_model(
        self,
        request: ChatRequest,
        kwargs: dict[str, Any],
        config_signature: str,
        *,
        thread_id: str = "",
        skill_catalog: Any = None,
    ) -> Any:
        """Construct and initialize one channel Model; a restore passes its stored generation, and a settings
        change passes the running chat's verified skill catalog, bound before the graph is built."""
        model = await self._construct_model(kwargs)
        if skill_catalog is None:
            # A `/skill` request on a channel with no session resolved its name against this catalog: the new chat
            # starts on that same verified snapshot.
            skill_catalog = getattr(request, "_sage_skill_catalog", None)
        if skill_catalog is not None:
            model._skill_catalog = skill_catalog
        model._chat_request_config_signature = config_signature
        model._chat_request_core_signature = _core_config_signature(
            kwargs, _bloodhound_env_or_empty(request)
        )
        model._chat_mode_override = ""
        model._chat_mode_override_base_signature = ""
        # Native chat is a real interactive approval transport. Set this before graph construction so any
        # runtime checks see the same command identity as the legacy `chat` task path.
        model.command_name = "chat"
        model._native_chat_explicit_hitl = True
        # The Mythic operation lifetime this session belongs to; its record writes are refused once another owns it.
        model._operation_uuid = getattr(request, "_sage_operation_uuid", None)
        # A restored channel keeps its existing checkpoint generation, bound before initialize().
        if thread_id:
            model._thread_id_override = thread_id
        bind_channel_thread_id(request, model)
        # Auto-connect the BloodHound MCP BEFORE the graph is built — Model.initialize() wires the
        # BloodHound agent's tools from the currently-connected MCP servers, so a later connect
        # wouldn't be seen by this session's graph.
        # An objective run needs BloodHound: auto, or a supervised channel with a goal.
        admitted_at_initialize = await self._ensure_bloodhound_connected(
            autonomous_required=_pursues_objective(SimpleNamespace(mode=kwargs.get("mode")), request),
            request=request,
        )
        model._bloodhound_exact_admission_at_initialize = bool(admitted_at_initialize)
        await self._initialize_model(model)
        return model

    # ------------------------------------------------------------------------------------------
    # Channel restoration after a process restart
    # ------------------------------------------------------------------------------------------

    @staticmethod
    def _session_record_for(request: ChatRequest, model: Any) -> dict[str, Any]:
        return {
            "operation_id": int(request.OperationID),
            "channel_id": int(request.ChannelID),
            "status": CHANNEL_SESSION_ACTIVE,
            "retired_reason": "",
            "thread_id": str(getattr(model, "_thread_id_override", "") or ""),
            "apitoken_id": int(request.APITokenID),
            "config_signature": str(getattr(model, "_chat_request_config_signature", "") or ""),
            "core_signature": str(getattr(model, "_chat_request_core_signature", "") or ""),
            "model": str(getattr(model, "model", "") or ""),
            REASONING_EFFORT_FIELD: _reasoning_effort_of(model),
            "mode_override": str(getattr(model, "_chat_mode_override", "") or ""),
            "mode_override_base_signature": str(
                getattr(model, "_chat_mode_override_base_signature", "") or ""
            ),
            "operation_uuid": getattr(model, "_operation_uuid", None)
            or getattr(request, "_sage_operation_uuid", None),
            "pending": None,
            "claim": None,
        }

    async def _save_session_record(self, request: ChatRequest, model: Any) -> None:
        if not getattr(model, "_thread_id_override", None):
            return
        await save_channel_session_record(self._session_record_for(request, model))

    async def _update_session_record(
        self,
        request: ChatRequest,
        model: Any,
        *,
        required: bool,
        **fields: Any,
    ) -> None:
        """Merge fields into this generation's record; ``required`` writes fail the turn."""
        thread_id = str(getattr(model, "_thread_id_override", "") or "")
        if not thread_id:
            return
        try:
            record = await load_channel_session_record(
                int(request.OperationID), int(request.ChannelID)
            )
            if record is None:
                record = self._session_record_for(request, model)
            elif record.get("thread_id") != thread_id:
                if await get_channel_session(request) is model:
                    # This process's registered Model is the channel's live session; a record
                    # naming another generation is stale and is replaced by this one.
                    record = self._session_record_for(request, model)
                elif required:
                    raise RuntimeError(
                        "This channel's saved session no longer matches its active session."
                    )
                return
            record.update(fields)
            await save_channel_session_record(record)
        except Exception:
            if required:
                raise
            logger.warning("Channel session record update failed", exc_info=True)

    async def _mark_claim_consumed(
        self, request: ChatRequest, model: Any, approval_id: str
    ) -> None:
        """Record that a claimed decision's resume completed; a newer card's state is untouched."""
        try:
            record = await load_channel_session_record(
                int(request.OperationID), int(request.ChannelID)
            )
            claim = (record or {}).get("claim")
            if (
                isinstance(claim, dict)
                and claim.get("approval_id") == approval_id
                and record.get("thread_id") == getattr(model, "_thread_id_override", None)
            ):
                record["claim"] = {**claim, "status": "consumed"}
                await save_channel_session_record(record)
        except Exception:
            # Left "claimed", a restart checks the checkpoint: a finished resume counts as consumed.
            logger.warning("Approval claim completion was not saved", exc_info=True)

    async def _persist_session_settings(self, request: ChatRequest, model: Any) -> None:
        """Save the runtime `/mode` override this restore must reapply."""
        record = self._session_record_for(request, model)
        await self._update_session_record(
            request,
            model,
            required=False,
            **{
                key: record[key]
                for key in (
                    "mode_override",
                    "mode_override_base_signature",
                )
            },
        )

    async def _mythic_read_client(self, request: ChatRequest, model: Any | None = None) -> Any:
        """The channel token's Mythic client: restoration lookups and `/model`'s read of the stored settings."""
        client = getattr(getattr(model, "mythic_client", None), "client", None)
        if client is not None:
            return client
        from ai.langgraph.mythic_tools import MythicTools

        auth = MythicTools(
            operation_id=request.OperationID,
            channel_id=request.ChannelID,
            apitoken_id=request.APITokenID,
        )
        await auth.login()
        return auth.client

    # ------------------------------------------------------------------------------------------
    # Which Mythic operation lifetime a channel's saved state belongs to
    # ------------------------------------------------------------------------------------------

    async def _read_operation_lifetime(self, request: ChatRequest) -> "Lifetime":
        """The request's verified Mythic operation lifetime, read through a fresh channel-scoped client.

        Never the warm Model's client: after a Mythic reset its token may belong to the earlier operation. Saved data
        from before Sage used the operation UUID is converted first, so what follows reads by the UUID alone."""
        from .operation_lifetime import Lifetime, verified_lifetime
        try:
            client = await self._mythic_read_client(request)
        except Exception as exc:
            logger.warning("Operation identity client unavailable (%s)", type(exc).__name__)
            return Lifetime(None, "Mythic did not return this operation's identity")
        return await verified_lifetime(client, int(request.OperationID), db_path=channel_session_db_path())

    @staticmethod
    async def _stamp_request_receipt(request: ChatRequest, operation_uuid: str) -> None:
        try:
            await stamp_request_receipt(request, process_uuid(), operation_uuid)
        except Exception as exc:
            # Unstamped, a crash orphan of this request is held for Mythic's delivery window, never closed early.
            logger.warning("Request receipt not stamped (%s)", type(exc).__name__)

    async def _resolve_channel_lifetime(self, request: ChatRequest, *, model_free: bool = False) -> str:
        """Decide which Mythic operation lifetime owns this channel's saved state, before any of it is read.

        Mythic reuses operation and channel numbers after a reset or reinstall; its operation UUID does not repeat.
        Same owner: the request continues on today's path. A new lifetime: the earlier lifetime's saved state is
        set aside in one transaction and the request runs exactly as a never-seen channel. Returns "" to continue,
        or a notice that ends the request with nothing saved opened or changed.
        """
        operation_id, channel_id = int(request.OperationID), int(request.ChannelID)
        lifetime = await self._read_operation_lifetime(request)
        current = lifetime.operation_uuid
        if not current:
            await self._note_unserved_request(request)
            return identity_unavailable_notice(lifetime.reason or "Mythic did not return this operation's identity")
        _VERIFIED_OPERATION_UUIDS[operation_id] = current
        request._sage_operation_uuid = current
        await self._stamp_request_receipt(request, current)
        verdict = ""
        for _attempt in range(2):
            owner = await load_channel_owner(operation_id, channel_id)
            if owner == current:
                verdict = "same"
            elif owner is not None:
                verdict = "new"
            elif await self._serving_unbound(request, current):
                verdict = "same"
            else:
                verdict = await self._legacy_lifetime(request, current)
            if verdict == "same":
                break
            if isinstance(verdict, _LegacyRefusal) and model_free:
                return ""  # reads nothing saved for the chat; nothing is bound until a prompt can be linked
            if verdict != "new":
                return str(verdict)
            if await begin_channel_lifetime(operation_id, channel_id, current, previous_owner=owner):
                # Runs as a never-seen channel: nothing saved under these numbers is this lifetime's to restore,
                # even when Mythic's context shows earlier model-free commands.
                request._sage_new_lifetime = True
                logger.info(
                    "Channel %s of operation %s now belongs to a new Mythic operation lifetime; "
                    "the earlier lifetime's saved state was set aside", channel_id, operation_id,
                )
                break
        else:
            return identity_unavailable_notice("this channel's saved owner changed while Sage was checking it")
        existing = await get_channel_session(request)
        if existing is not None:
            stamp = getattr(existing, "_operation_uuid", None)
            if stamp is not None and stamp != current:
                # Not closed through its lifecycles: their request ids now name the new operation's requests.
                await drop_channel_session(request, expected_model=existing, retire=False)
            elif stamp is None:
                existing._operation_uuid = current
        return ""

    @staticmethod
    async def _serving_unbound(request: ChatRequest, current: str) -> bool:
        """This process already serves the channel with no owner recorded: bind it to the current lifetime.

        Only a session registered outside a request (headless drivers) has no owner row; it is this process's
        live session, which takes precedence over anything saved, as it always has."""
        existing = await get_channel_session(request)
        if existing is None or getattr(existing, "_operation_uuid", None) not in (None, current):
            return False
        thread_id = str(getattr(existing, "_thread_id_override", "") or "")
        return await bind_channel_owner(int(request.OperationID), int(request.ChannelID), current,
                                        thread_id=thread_id or None)

    async def _note_unserved_request(self, request: ChatRequest) -> None:
        """A request answered only with an identity notice served nothing. On numbers that hold nothing saved, with no
        earlier message in Mythic's context, record that (the existing new-channel mark), so the operator's resend
        runs as the new channel it is instead of counting this request as an earlier served turn. A channel with an
        owner, a saved record or checkpoints, or earlier messages keeps today's decision."""
        operation_id, channel_id = int(request.OperationID), int(request.ChannelID)
        try:
            if _earlier_context_message(request) or await load_channel_owner(operation_id, channel_id) is not None:
                return
            if await channel_generations(channel_session_db_path(), channel_id):
                return
            await self._mark_if_never_built(request)  # refuses when any record, even an unreadable one, exists
        except Exception as exc:
            logger.warning("Unserved new-channel request was not recorded (%s)", type(exc).__name__)

    async def _legacy_lifetime(self, request: ChatRequest, current: str) -> str:
        """A channel saved before owners were recorded: ``same``, ``new``, or a notice (everything kept)."""
        operation_id, channel_id = int(request.OperationID), int(request.ChannelID)
        client: Any = None

        async def read_client() -> Any:
            nonlocal client
            if client is None:
                try:
                    client = await self._mythic_read_client(request)
                except Exception as exc:
                    logger.warning("Legacy ownership client unavailable (%s)", type(exc).__name__)
            return client

        invalid = ""
        try:
            record = await load_channel_session_record(operation_id, channel_id)
        except ChannelSessionRecordInvalid as exc:
            record, invalid = None, str(exc)
        if record is not None:
            thread_id = str(record.get("thread_id") or "")
            saved = record.get("operation_uuid")
            if isinstance(saved, str) and saved:
                if saved != current:
                    return "new"
                return "same" if await bind_channel_owner(operation_id, channel_id, current, thread_id=thread_id) \
                    else "new"
            engagement = record.get("engagement_uuid")
            if isinstance(engagement, str) and engagement:
                # The lifetime's conversion bound every record its engagement marker proved; an earlier lifetime's
                # marker, or one no marker in Mythic proves, leaves this record set aside as a new lifetime does.
                return "new"
            if await self._card_proves_generation(await read_client(), operation_id, channel_id, record):
                return "same" if await bind_channel_owner(
                    operation_id, channel_id, current, thread_id=thread_id) else "new"
        nothing_saved = False
        if record is None and not invalid and not await channel_generations(channel_session_db_path(), channel_id):
            if await channel_without_session(operation_id, channel_id):
                return "new"  # Sage recorded that these numbers never had a session to resume
            nothing_saved = True
        had_turn = await self._earlier_turn_in_channel(request, read_client)
        if had_turn is None:
            if nothing_saved:
                await self._note_unserved_request(request)
            return identity_unavailable_notice("this channel's earlier requests could not be read")
        if not had_turn:
            return "new"  # a new channel: nothing it holds came from an earlier turn
        if invalid:
            return _LegacyRefusal(unreadable_refusal(invalid))
        # A served channel whose state Sage cannot restore keeps the restart refusal it always had.
        return _LegacyRefusal(unproven_refusal(
            "no saved conversation was found" if nothing_saved else LEGACY_UNLINKED_DETAIL))

    async def _earlier_turn_in_channel(self, request: ChatRequest, read_client: Any) -> bool | None:
        """Whether Mythic shows an earlier model turn in exactly this channel; None when it cannot be read."""
        if getattr(request, "InputResponse", None) is not None:
            return True  # a decision answers a card an earlier turn of this channel raised
        return await channel_had_model_turn(
            await read_client(), int(request.OperationID), int(request.ChannelID), int(request.RequestID)
        )

    @staticmethod
    async def _card_proves_generation(
        client: Any, operation_id: int, channel_id: int, record: dict[str, Any]
    ) -> bool:
        """A Sage card in exactly this channel carries the record's own approval id and random generation."""
        thread_id = str(record.get("thread_id") or "")
        pending = record.get("pending") if isinstance(record.get("pending"), dict) else {}
        claim = record.get("claim") if isinstance(record.get("claim"), dict) else {}
        context = pending.get("context") if isinstance(pending.get("context"), dict) else {}
        approval_ids = {str(value) for value in (context.get("approval_id"), claim.get("approval_id")) if value}
        for approval_id in sorted(approval_ids):
            try:
                row = await read_card_row(client, operation_id, channel_id, approval_id)
            except Exception:
                row = None
            card = ((row or {}).get("metadata") or {}).get("input_requested") or {}
            data = card.get("data") if isinstance(card, dict) else None
            saved = (data or {}).get("sage_approval_context") if isinstance(data, dict) else None
            if (
                isinstance(saved, dict)
                and str(saved.get("approval_id") or "") == approval_id
                and thread_id
                and str(saved.get("thread_id") or "") == thread_id
                and str(saved.get("operation_id") or "") == str(operation_id)
            ):
                return True
        return False

    @staticmethod
    def _apply_saved_mode_override(model: Any, record: dict[str, Any], signature: str) -> None:
        """Reapply a saved `/mode` override exactly as `/mode` set it, only on unchanged config.

        Records saved before Autonomous Solve retired also carry its base flags; the channel goal now holds what
        they meant (the restore records it once), so the override reads only the mode.
        """
        override = str(record.get("mode_override") or "")
        if (
            override not in {"conversation", "supervised", "auto"}
            or str(record.get("mode_override_base_signature") or "") != signature
        ):
            return
        model.mode = override
        model._chat_mode_override = override
        model._chat_mode_override_base_signature = signature

    async def _retire_into_new_generation(
        self,
        request: ChatRequest,
        model: Any,
        closure_text: str,
    ) -> None:
        """Close the restored generation's open work in code and continue on a new generation."""
        new_thread_id = next_channel_thread_id(request)
        model.retire_restored_generation(new_thread_id, closure_text)
        model._pending_approval_context = None
        record = self._session_record_for(request, model)
        await save_channel_session_record(record)

    async def _restore_channel_session(
        self,
        request: ChatRequest,
    ) -> tuple[Any | None, str, list[str]]:
        """Rebuild this channel's Model after a restart: ``(model, refusal, notices)``.

        The model is registered only on success. Authority is never carried from the old process:
        the request's current config/identity must match what the session was saved under, and a
        paused action resumes only through the same exact approval correlation as before.
        ``(None, "", [])`` means the channel never had a session: the caller builds it as a new channel.
        """
        operation_id, channel_id = int(request.OperationID), int(request.ChannelID)
        try:
            record = await load_channel_session_record(operation_id, channel_id)
        except ChannelSessionRecordInvalid as exc:
            return None, unreadable_refusal(str(exc)), []
        if record is None:
            # A new channel, or a new operation lifetime of these numbers, is marked as having no session yet.
            # Otherwise the channel was served and its saved conversation is gone: an older one is kept, never
            # adopted from matching prompt text.
            if await channel_without_session(operation_id, channel_id):
                return None, "", []
            return None, unproven_refusal("no saved conversation was found"), []
        kwargs = build_model_kwargs(request)
        bloodhound_env = _bloodhound_env_or_empty(request)
        signature = _model_config_signature(kwargs, bloodhound_env)
        if record.get("status") != CHANNEL_SESSION_ACTIVE:
            return None, RETIRED_REFUSAL, []
        if record.get("apitoken_id") != int(request.APITokenID):
            return None, changed_refusal("Mythic identity"), []
        settings_changed = False
        previous_model = str(record.get("model") or kwargs.get("model") or "")
        saved_record = record  # as loaded: a pre-retirement record carries its Autonomous Solve flags
        legacy_signature = _pre_goal_signature(kwargs, bloodhound_env, request)
        if record.get("config_signature") == legacy_signature != signature:
            # Saved before Autonomous Solve retired: the same configuration under its old identity. The channel
            # goal now carries the flag, so continue under the current identity with nothing changed.
            record = _resigned_record(record, signature, _core_config_signature(kwargs, bloodhound_env))
            await save_channel_session_record(record)
        if record.get("config_signature") != signature:
            # Only the model or OpenAI route settings changed: continue this generation when nothing is
            # pending, and hold the change while an approval or decision is (nothing runs).
            continuable_from = await self._continuable_from(record, kwargs, bloodhound_env)
            if continuable_from is None:
                continuable_from = await self._continuable_from(
                    record, _with_legacy_autonomous_solve(kwargs, request), bloodhound_env
                )
            if continuable_from is None:
                return None, changed_refusal("configuration"), []
            previous_model = continuable_from
            record = {**record, "model": continuable_from}
            if (
                record.get("pending")
                or _claim_outstanding(record)
                or getattr(request, "InputResponse", None) is not None
            ):
                return await self._hold_restored_change(request, record)
            settings_changed = True
            old_signature = record.get("config_signature")
            record = dict(record)
            if record.get("mode_override_base_signature") == old_signature:
                record["mode_override_base_signature"] = signature
            record["config_signature"] = signature
        thread_id = str(record["thread_id"])
        model = await self._build_model(request, kwargs, signature, thread_id=thread_id)
        self._apply_saved_mode_override(model, record, signature)
        if not _runtime_routing_matches(model, kwargs, config_signature=signature):
            return None, changed_refusal("configuration"), []
        notices = [RESTORED_NOTICE] + (
            [_settings_notice(previous_model, str(getattr(model, "model", "") or ""))]
            if settings_changed else []
        )
        if settings_changed:
            await save_channel_session_record({**record, **self._session_record_for(request, model),
                                               "pending": None, "claim": None})
        try:
            values = await model.restore_session_state_from_checkpoint(thread_id)
        except LookupError:
            values = None
            notices = [
                "Sage restarted and found no saved conversation for this channel, so earlier "
                "messages are not part of its context. State the current scope and evidence "
                "before continuing."
            ]
        except Exception as exc:
            return None, unreadable_refusal(
                f"its saved conversation is unreadable ({type(exc).__name__})"
            ), []
        if migrate_pre_retirement_session(request, saved_record):
            # Saved before Autonomous Solve retired by a session that pursued objectives (an Autonomous channel
            # under `/mode supervised`, for example): it keeps pursuing each prompt, and says so once.
            notices.append(MIGRATION_NOTICE)
        if any(flag in saved_record for flag in PRE_RETIREMENT_FLAGS):
            # Only now, with the goal recorded: a restore that failed earlier kept them for the next one.
            await _forget_pre_retirement_flags(request, thread_id)
        await put_channel_session(request, model)
        if REASONING_EFFORT_FIELD not in record:
            # Saved before the model or reasoning effort joined the continuable settings: record them and the
            # current core signature now, so later changes compare like with like.
            try:
                await update_channel_session_record(
                    operation_id, channel_id, expected_thread_id=thread_id,
                    expected_operation_uuid=getattr(model, "_operation_uuid", None),
                    core_signature=str(getattr(model, "_chat_request_core_signature", "") or ""),
                    model=str(getattr(model, "model", "") or ""),
                    **{REASONING_EFFORT_FIELD: _reasoning_effort_of(model)},
                )
            except Exception:
                logger.warning("Channel record was not upgraded; it is checked again next restart", exc_info=True)
        pending = record.get("pending") if isinstance(record.get("pending"), dict) else {}
        controller_card = isinstance(pending.get("lifecycle"), dict) and pending["lifecycle"].get("controller")
        if values is not None or controller_card:
            # A controller-only generation may have no graph checkpoint; its card is saved with the record.
            notices.extend(await self._restore_pending_work(request, model, record, thread_id))
        return model, "", notices

    async def _continuable_from(
        self, record: dict[str, Any], kwargs: dict[str, Any], bloodhound_env: dict[str, str]
    ) -> str | None:
        """The model the record was saved with, when only the model, OpenAI route settings or reasoning effort
        changed; else None.

        A current record stores its reasoning effort and a core signature without it. A record saved before
        the effort became continuable stores a core signature that includes the effort: a match rebuilt with
        one of the effort's few possible values proves only the effort changed. A record saved before the
        model became continuable also includes the model and stores no model value: a model change is proven
        only when the signature, rebuilt with a model name this generation's own checkpoint recorded, matches.
        Anything else keeps the refusal.
        """
        core = str(record.get("core_signature") or "")
        if not core:
            return None
        if REASONING_EFFORT_FIELD in record:
            return str(record.get("model") or "") if core == _core_config_signature(kwargs, bloodhound_env) else None
        efforts = [_with_reasoning_effort(kwargs, effort) for effort in _REASONING_EFFORT_VALUES]
        if "model" in record:
            if any(core == _effort_bound_core_signature(item, bloodhound_env) for item in efforts):
                return str(record["model"])
            return None
        if any(core == _route_only_core_signature(item, bloodhound_env) for item in efforts):
            return str(kwargs.get("model") or "")
        for candidate in await self._checkpoint_model_names(str(record.get("thread_id") or "")):
            if any(core == _route_only_core_signature({**item, "model": candidate}, bloodhound_env)
                   for item in efforts):
                return candidate
        return None

    @staticmethod
    async def _checkpoint_model_names(thread_id: str) -> list[str]:
        """Model names the provider reported on this generation's saved answers (read-only)."""
        if not thread_id:
            return []
        try:
            from ai.langgraph.sqlite_checkpointer import SageAsyncSqliteSaver
        except ImportError:  # pragma: no cover
            from ..ai.langgraph.sqlite_checkpointer import SageAsyncSqliteSaver  # type: ignore
        names: list[str] = []
        try:
            async with aiosqlite.connect(channel_session_db_path(), timeout=5) as conn:
                saved = await SageAsyncSqliteSaver(conn).aget_tuple(
                    {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
                )
        except Exception:
            logger.warning("Saved conversation could not be read for its model names", exc_info=True)
            return []
        values = dict((saved.checkpoint or {}).get("channel_values") or {}) if saved is not None else {}
        for value in values.values():
            for message in value if isinstance(value, list) else ():
                metadata = getattr(message, "response_metadata", None)
                if not isinstance(metadata, dict):
                    continue
                for key in ("model_name", "model", "model_id"):
                    name = metadata.get(key)
                    if isinstance(name, str) and name and name not in names:
                        names.append(name)
        return names

    async def _hold_restored_change(
        self, request: ChatRequest, record: dict[str, Any]
    ) -> tuple[Any | None, str, list[str]]:
        """A changed model or OpenAI settings meet a waiting approval after a restart: nothing runs.

        The old Model cannot be rebuilt (the record holds a signature, not the old settings), so the
        operator sets the setting back. A decision delivered meanwhile is offered back through the same
        Continue/Stop control on-start uses, so it is applied once, under the original settings, or not at all.
        """
        recorded_model = str(record.get("model") or "") or "the model that raised it"
        pending = record.get("pending") if isinstance(record.get("pending"), dict) else {}
        context = pending.get("context") if isinstance(pending.get("context"), dict) else None
        if getattr(request, "InputResponse", None) is not None and context is not None:
            client = await self._mythic_read_client(request)
            await self.send_response(
                request,
                response_key=f"restoration:{request.RequestID}:held:{uuid4().hex}",
                content=HELD_OFFER_NOTICE.format(model=recorded_model),
                status="complete",
                complete=False,
                complete_request=False,
                metadata={},
            )
            outcome = await self._offer_or_close(client, request, record, context)
            logger.info(f"Held a decision sent with changed settings after a restart: {outcome}")
            return None, _RESTORE_HANDLED, []
        return None, HELD_AFTER_RESTART_NOTICE.format(model=recorded_model), []

    async def _restore_pending_work(
        self,
        request: ChatRequest,
        model: Any,
        record: dict[str, Any],
        thread_id: str,
    ) -> list[str]:
        """Reattach a provably unconsumed card, or retire paused work that cannot resume."""
        try:
            from ai.langgraph.model import _collect_hitl_action_requests
        except ImportError:  # pragma: no cover
            from ..ai.langgraph.model import _collect_hitl_action_requests  # type: ignore
        claim = record.get("claim") if isinstance(record.get("claim"), dict) else None
        pending = record.get("pending") if isinstance(record.get("pending"), dict) else None
        saved_lifecycle = (pending or {}).get("lifecycle")
        if claim and claim.get("status") == "claimed" and claim.get("executor") == "controller":
            # A controller move has no checkpoint to show whether it finished: a claimed decision is never
            # resumed again, and an approved one is reported from its exact task receipts.
            return await self._retire_claimed_decision(request, model, claim)
        if isinstance(saved_lifecycle, dict) and saved_lifecycle.get("controller") is not None:
            return await self._restore_controller_pending(request, model, pending, thread_id)
        snapshot = await model.graph.aget_state(model._graph_run_config(thread_id))
        action_requests = _collect_hitl_action_requests(snapshot)
        if claim and claim.get("status") == "claimed":
            if not action_requests:
                # The approved resume finished and was checkpointed; its result is in history.
                await self._update_session_record(
                    request, model, required=True, claim={**claim, "status": "consumed"},
                )
                return []
            return await self._retire_claimed_decision(request, model, claim)
        if not action_requests:
            if record.get("pending"):
                await self._update_session_record(request, model, required=True, pending=None)
                return [
                    "The approval card raised before the restart can no longer be resumed. Its "
                    "action was not executed."
                ]
            return []
        context, contract, reason = restored_pending_context(
            record.get("pending"), action_requests, thread_id
        )
        if context is None:
            await self._retire_into_new_generation(request, model, RETIRED_CARD_CLOSURE)
            return [
                f"The action waiting for approval before the restart was not restored ({reason}). "
                "It was not executed and will not be resent."
            ]
        lifecycle = (record.get("pending") or {}).get("lifecycle")
        if lifecycle is None:
            # Saved by an earlier version without its request state: resuming would start a second
            # lifecycle for the same request, so it is retired with its history kept.
            await self._retire_into_new_generation(request, model, RETIRED_CARD_CLOSURE)
            return [LEGACY_PENDING_NOTICE]
        checkpoint_subgoal = copy.deepcopy((getattr(model, "state", None) or {}).get("_subgoal_state"))
        resuming = (
            getattr(request, "InputResponse", None) is not None
            and isinstance(lifecycle, dict)
            and lifecycle.get("native_request_id") == int(request.RequestID)
        )
        if resuming:
            # The decision arrives in the card's own request: continue that request's lifecycle.
            try:
                model._restored_emitter_rows = model.restore_pending_request(contract, lifecycle)
            except (TypeError, ValueError) as exc:
                await self._retire_into_new_generation(request, model, RETIRED_CARD_CLOSURE)
                return [
                    "The action waiting for approval before the restart was not restored (its saved "
                    f"request state is unreadable: {type(exc).__name__}). It was not executed and "
                    "will not be resent."
                ]
            # The graph was compiled at initialize for the configured mode and default authority;
            # resume against one built for the restored mode and contract, and only if it still
            # has the paused step with the same actions.
            model._refresh_graph_for_turn()
            present, paused_calls = await model.restored_paused_tool_calls(
                thread_id, str(context.get("action_digest") or "")
            )
            if not present:
                # The restored request lifecycle stays installed so its cards close on this
                # request's terminal, which carries the notice (the handler skips the claim).
                await self._retire_into_new_generation(request, model, MISMATCHED_CARD_CLOSURE)
                model._restored_refusal_notice = MISMATCHED_CARD_NOTICE
                return []
            model._restored_paused_calls = paused_calls
        else:
            model.install_request_contract(contract)
        self._restore_subgoal_state(model, contract, checkpoint_subgoal)
        model._pending_approval_context = context
        return []

    async def _retire_claimed_decision(
        self, request: ChatRequest, model: Any, claim: dict[str, Any]
    ) -> list[str]:
        """A decision claimed before the restart whose resume did not finish: never resumed again."""
        if claim.get("decision") == "deny":
            await self._retire_into_new_generation(request, model, REJECTED_CLAIM_CLOSURE)
            return [
                "Sage restarted while applying your rejection of an action. The action was not "
                "executed and will not be resent."
            ]
        detail = await describe_receipts(
            getattr(model, "mythic_client", None), list(claim.get("receipts") or [])
        )
        await self._retire_into_new_generation(
            request, model, UNKNOWN_OUTCOME_CLOSURE.format(detail=detail)
        )
        return [
            "An approved action was interrupted by the restart before its result was saved. "
            f"Sage will not resend it. {detail}"
        ]

    async def _restore_controller_pending(
        self,
        request: ChatRequest,
        model: Any,
        pending: dict[str, Any],
        thread_id: str,
    ) -> list[str]:
        """Reattach a paused controller move's card from its saved continuation, or retire it.

        The controller pauses outside the graph, so its card's actions come from the continuation saved with the
        card, and must reproduce the digest the card carried under the same saved contract and lifecycle."""
        lifecycle = pending.get("lifecycle")
        controller = lifecycle.get("controller") if isinstance(lifecycle, dict) else None
        proposal = controller.get("proposal") if isinstance(controller, dict) else None
        action_requests = (
            [{"name": proposal.get("tool"), "args": proposal.get("args"),
              "display_name": proposal.get("display_name") or ""}]
            if isinstance(proposal, dict) else []
        )
        context, contract, reason = restored_pending_context(pending, action_requests, thread_id)
        if context is None:
            await self._retire_into_new_generation(request, model, RETIRED_CARD_CLOSURE)
            return [
                f"The action waiting for approval before the restart was not restored ({reason}). "
                "It was not executed and will not be resent."
            ]
        resuming = (
            getattr(request, "InputResponse", None) is not None
            and lifecycle.get("native_request_id") == int(request.RequestID)
        )
        try:
            if resuming:
                # The decision arrives in the card's own request: continue that request's lifecycle.
                model._restored_emitter_rows = model.restore_pending_request(contract, lifecycle)
            else:
                model.install_request_contract(contract)
                model._restore_controller_continuation(controller)
        except (TypeError, ValueError) as exc:
            await self._retire_into_new_generation(request, model, RETIRED_CARD_CLOSURE)
            return [
                "The action waiting for approval before the restart was not restored (its saved "
                f"request state is unreadable: {type(exc).__name__}). It was not executed and "
                "will not be resent."
            ]
        model._pending_approval_context = context
        return []

    @staticmethod
    def _restore_subgoal_state(model: Any, contract: Any, raw: Any) -> None:
        """Keep the paused request's checkpointed subgoal progress after reinstalling its contract."""
        if not isinstance(raw, dict) or not raw:
            return
        try:
            from ai.langgraph.subgoal_state import SubgoalState
        except ImportError:  # pragma: no cover
            from ..ai.langgraph.subgoal_state import SubgoalState  # type: ignore
        try:
            subgoal = SubgoalState.from_dict(raw)
        except ValueError:
            return
        if subgoal.request_id != contract.request_id:
            return
        lock = getattr(model, "_subgoal_authority_lock", None)
        if lock is None:
            model._subgoal_authority = subgoal
        else:
            with lock:
                model._subgoal_authority = subgoal
        state = getattr(model, "state", None)
        if isinstance(state, dict):
            state["_subgoal_state"] = subgoal.to_dict()

    async def _observe_bloodhound_turn(self, model: Any, request: ChatRequest) -> None:
        """Record this turn's BloodHound state on the Model, and tell a channel once when it loses BloodHound.

        The state drives the BloodHound chip and the BloodHound agent's guard. No availability notice is sent,
        with one exception: a channel whose last observed state was connected and is now anything else gets
        one loss notice, re-armed when it reads connected again. Kept per channel, so another channel's loss
        is never hidden and a channel that never had BloodHound is never told it lost it.

        Fail-soft: any failure leaves no state (the chip and the guard fall back to today's rule) and is
        logged; observing an optional dependency must never break a working turn.
        """
        model._bloodhound_turn_state = None
        try:
            try:
                from ai.bloodhound_config import (
                    BLOODHOUND_STATE_CONNECTED,
                    bloodhound_connected,
                    bloodhound_lost_chat_notice,
                    observe_bloodhound_state,
                )
                from .config import build_bloodhound_env
            except ImportError:  # pragma: no cover
                from ..ai.bloodhound_config import (  # type: ignore
                    BLOODHOUND_STATE_CONNECTED,
                    bloodhound_connected,
                    bloodhound_lost_chat_notice,
                    observe_bloodhound_state,
                )
                from config import build_bloodhound_env  # type: ignore
            connect_messages, last_states = self._bloodhound_channel_records()
            key = self._bloodhound_channel_key(request)
            # The same session test the connect short-circuit returns on later turns, so a session left behind
            # by a failed reachability probe reads the same on its first turn as on every later one.
            connected = bloodhound_connected()
            admitted, not_admitted_reason = self._bloodhound_admission(connected)
            reason = not_admitted_reason if connected and not admitted else connect_messages.get(key)
            state = await observe_bloodhound_state(
                admitted=admitted, env=build_bloodhound_env(request), connect_message=reason
            )
            model._bloodhound_turn_state = state
            previous = last_states.get(key)
            last_states[key] = state.state
            if previous == BLOODHOUND_STATE_CONNECTED and state.state != BLOODHOUND_STATE_CONNECTED:
                await self.send_response(
                    request,
                    response_key=f"bloodhound_lost:{request.ChannelID}",
                    content=bloodhound_lost_chat_notice(state),
                    status="complete",
                    complete=False,
                    metadata={},
                )
        except Exception as exc:  # pragma: no cover - never break a turn over an optional dependency
            logger.warning(f"BloodHound state not observed: {exc}")

    async def _notify_goal_ignored_once(self, model: Any, request: ChatRequest) -> None:
        """Tell the operator once per session that Conversation mode does not pursue the channel goal.

        Conversation is read-only, so a goal cannot widen it; saying so keeps the operator from assuming a run is
        underway. Skipped once `/mode` has moved the session out of conversation. Fail-soft: a notice must never
        break a working turn.
        """
        if getattr(model, "_goal_ignored_notice_sent", False):
            return
        try:
            if str(getattr(model, "mode", "")) != "conversation" or getattr(model, "_request_goal", None) is None:
                return
            await self.send_response(
                request,
                response_key=f"goal_ignored:{request.ChannelID}",
                content=CONVERSATION_IGNORES_GOAL_NOTICE,
                status="complete",
                complete=False,
                metadata={},
            )
            model._goal_ignored_notice_sent = True
        except Exception as exc:  # pragma: no cover - never break a turn over a notice
            logger.warning(f"Channel goal notice not delivered: {exc}")

    async def _chat_watcher(self, request: ChatRequest) -> None:
        """Serve one stateless Watcher control/explanation turn without a Sage session."""

        async def _handler(_turn) -> None:
            slash = getattr(request, "SlashCommand", None)
            slash_name = str(getattr(slash, "Name", "") or "").lower().lstrip("/")
            watcher_key = (int(request.OperationID), int(request.ChannelID))
            if slash_name == "stop":
                active = _WATCHER_TURN_TASKS.get(watcher_key)
                if active is not None and active is not asyncio.current_task() and not active.done():
                    active.cancel()
                    content = "Stop requested for the active Watcher explanation on this channel."
                else:
                    content = "No running Watcher explanation to stop on this channel."
                await self.send_complete(
                    request,
                    f"watcher-slash:{request.RequestID}",
                    content=content,
                    complete_request=True,
                )
                return None
            if slash is not None and slash_name not in {"findings", "watcher"}:
                await self.send_complete(
                    request,
                    f"watcher-slash:{request.RequestID}",
                    content=(
                        f"`/{slash_name or 'unknown'}` is not available to Sage Watcher. "
                        "Available controls: `/findings`, `/watcher`, and `/stop`."
                    ),
                    complete_request=True,
                )
                return None
            if slash is not None:
                if await handle_slash(self, request, None, f"watcher-slash:{request.RequestID}"):
                    return None
            try:
                channel = await self._findings_watcher().control_plane.inspect_request_channel(request)
                if not channel.valid_owner_candidate:
                    raise WatcherOwnerConflict("Watcher explanation requires the active locked owner channel")
                profile = self._findings_watcher().console_profile(
                    str(request.OperationID), request.ChannelID
                )
                view, _snapshot = await self._operation_memory().current_view(
                    str(request.OperationID)
                )
                findings = [
                    {
                        "finding_id": item.finding_id,
                        "title": item.title,
                        "state": item.state.value,
                        "confidence": item.confidence,
                        "observed_at_utc": item.observed_at_utc,
                        "evidence": [dict(pointer) for pointer in item.evidence],
                        "missing_assumptions": list(item.missing_assumptions),
                        "rationale": item.rationale,
                    }
                    for item in view
                ]
                graph = build_watcher_graph(profile)
                current = asyncio.current_task()
                if current is None:  # pragma: no cover - asyncio always binds a running task here
                    raise RuntimeError("Watcher explanation has no active asyncio task")
                _WATCHER_TURN_TASKS[watcher_key] = current
                try:
                    result = await graph.ainvoke(
                        {
                            "request": str(request.Prompt or ""),
                            "findings": findings,
                            "summary": "",
                            "citations": [],
                        }
                    )
                finally:
                    if _WATCHER_TURN_TASKS.get(watcher_key) is current:
                        _WATCHER_TURN_TASKS.pop(watcher_key, None)
                content = render_watcher_explanation(
                    str(result.get("summary") or ""),
                    list(result.get("citations") or []),
                )
            except (WatcherOwnerConflict, WatcherControlBoundaryError, ValueError) as exc:
                content = (
                    f"Watcher explanation unavailable: `{type(exc).__name__}`. "
                    "Use `/watcher status`; the exact locked owner may use `/watcher apply` to recover."
                )
            await self.send_complete(
                request,
                f"watcher:{request.RequestID}:turn",
                content=content,
                complete_request=True,
            )
            return None

        await self.run_chat_turn(
            request,
            _handler,
            response_key=f"watcher:{request.RequestID}:turn",
            model=request.Model,
            complete_content="Watcher turn completed.",
        )

    async def chat(self, request: ChatRequest) -> None:
        # First, before the Watcher branch and the channel lock, so a request queued behind a busy turn is
        # recorded too: after a restart it is closed at once, not held as possibly still on its way. The write
        # runs beside the turn: awaiting it here would let a later request reach the channel lock first.
        self._start_request_receipt(request)
        if str(request.Model or "") == "Sage Watcher":
            await self._chat_watcher(request)
            return
        prompt = request.Prompt or ""
        pasted_identity = pasted_finding_id(prompt)
        resume_match = (
            re.fullmatch(r"SAGE_RESUME_CONTROLLER ([1-9][0-9]*)", prompt.strip())
            if os.environ.get("SAGE_AUTO_CONTROLLER_RECOVERY") == "1" else None
        )
        resume_request_id = resume_match.group(1) if resume_match else ""
        assessment_finding_id = assess_finding_id(prompt)

        async def _serialized_handler(turn) -> dict[str, Any] | None:
            nonlocal prompt
            model: Any | None = None
            native_response_text = ""
            # `/skill <name> <request>`: the command resolved below, and the pin its contract carries.
            skill_command = None
            skill_pin = None
            # Before any saved channel state is read: which Mythic operation lifetime owns it. Model-free commands
            # that never restore a session (below) still run in a channel whose saved chat cannot be linked.
            entry_slash = str(getattr(getattr(request, "SlashCommand", None), "Name", "") or "").lower().lstrip("/")
            model_free = (
                (entry_slash == "state" and not str(getattr(request.SlashCommand, "Argument", "") or "").strip())
                or entry_slash in {"report", "tools", "skills", "acp", "goal", "uploads"}
                or uploads.card_binding_of(request) is not None
                or (not entry_slash and getattr(request, "SlashCommand", None) is None
                    and looks_like_tool_inventory_prompt(prompt))
            )
            lifetime_notice = await self._resolve_channel_lifetime(request, model_free=model_free)
            if lifetime_notice:
                await self.send_complete(
                    request, turn.response_key, content=lifetime_notice, complete_request=True
                )
                return None
            # A process restart clears the channel-keyed Model registry. Its scope,
            # evidence selections, and turn authority are not reconstructed from chat
            # prose. The marker in Sage's existing checkpoint DB catches a resumed
            # channel even when Mythic omits Context; prior Context catches an old
            # unmarked channel during rollout.
            existing_at_entry = await get_channel_session(request)
            first_channel_claim = await claim_channel_marker(request)
            channel_identity = (int(request.OperationID), int(request.ChannelID))
            recovery_state = None
            if resume_request_id:
                try:
                    from ai.langgraph.controller_recovery import ControllerRecoveryStore, RecoveryBlocked
                except ImportError:  # pragma: no cover
                    from ..ai.langgraph.controller_recovery import ControllerRecoveryStore, RecoveryBlocked
                recovery_store = ControllerRecoveryStore(*channel_identity)
                recovery_info = recovery_store.inspect()
                if os.environ.get("SAGE_EVAL_UNBOUNDED_ARM", "").strip() != "1":
                    recovery_error = "controller recovery requires the explicitly unbounded evaluation arm"
                elif existing_at_entry is not None or recovery_info["active"]:
                    recovery_error = "autonomous controller is already active"
                elif recovery_info["phase"] not in {"clean", "terminal"}:
                    recovery_error = f"controller recovery blocked at {recovery_info['phase'] or 'missing'} boundary"
                else:
                    record = recovery_store.load()
                    recovery_state = record["payload"] if record else None
                    recovery_error = (
                        "controller recovery request identity changed"
                        if not recovery_state or recovery_state.get("original_request_id") !=
                        f"chat:{request.ChannelID}:request:{resume_request_id}"
                        else ""
                    )
                    if not recovery_error:
                        try:
                            from ai.langgraph.controller_recovery import binding_digest
                        except ImportError:  # pragma: no cover
                            from ..ai.langgraph.controller_recovery import binding_digest
                        saved_binding = recovery_state.get("binding") or {}
                        try:
                            skill_pin = _saved_skill_pin(saved_binding)
                        except ValueError:
                            skill_pin = None
                            saved_binding = {}
                        resolved_kwargs = build_model_kwargs(request)
                        resolved_signature = _model_config_signature(
                            resolved_kwargs, build_bloodhound_env(request)
                        )
                        original_contract = replace(
                            _build_request_contract(
                                request,
                                # Auto's contract carries no goal: its prompt is the objective.
                                SimpleNamespace(mode=resolved_kwargs["mode"], _request_goal=None),
                                has_input_response=False,
                                skill=skill_pin,
                            ),
                            request_id=str(recovery_state["original_request_id"]),
                        )
                        if (
                            not isinstance(saved_binding, dict)
                            or binding_digest(saved_binding) != record["binding_digest"]
                            or int(saved_binding.get("apitoken_id", -1)) != int(request.APITokenID)
                            or saved_binding.get("config_signature") != resolved_signature
                            or saved_binding.get("provider") != resolved_kwargs["provider"]
                            or saved_binding.get("model") != resolved_kwargs["model"]
                            or saved_binding.get("mode") != "auto"
                            or saved_binding.get("request_contract_digest") != original_contract.digest
                        ):
                            recovery_error = "authenticated run binding changed"
                if recovery_error:
                    await self.send_complete(
                        request, turn.response_key,
                        content=f"Sage recovery blocked: {recovery_error}. No controller action was issued.",
                        complete_request=True,
                    )
                    return None
                if recovery_info["phase"] == "terminal":
                    await self.send_complete(
                        request, turn.response_key,
                        metadata={
                            "channel_id": request.ChannelID,
                            "runtime_telemetry": recovery_state.get("terminal_telemetry")
                            or (recovery_state.get("resources") or {}).get("runtime_telemetry")
                            or {},
                        },
                        content=recovery_state.get("terminal_report") or (
                            "Saved Sage controller terminal: "
                            f"{recovery_state.get('terminal_status', 'unknown')} — "
                            f"{recovery_state.get('terminal_reason', '')}. "
                            f"Cycles: {len(recovery_state.get('cycles') or [])}; "
                            f"verified effects: {len(recovery_state.get('achieved_effects') or [])}. "
                            "No controller action was issued."
                        ),
                        complete_request=True,
                    )
                    return None
            slash = getattr(request, "SlashCommand", None)
            read_only_state = (
                slash is not None
                and str(getattr(slash, "Name", "") or "").lower().lstrip("/") == "state"
                and not str(getattr(slash, "Argument", "") or "").strip()
            )
            read_only_report = (
                slash is not None
                and str(getattr(slash, "Name", "") or "").lower().lstrip("/") == "report"
            )
            tool_discovery = (slash is not None and str(getattr(slash, "Name", "") or "").lower().lstrip("/") == "tools") or (
                slash is None and looks_like_tool_inventory_prompt(prompt)
            )
            # `/acp` configures the channel's coding-agent connection, which is independent of the Sage model:
            # it must never restore (and so build) one.
            acp_control = slash is not None and str(getattr(slash, "Name", "") or "").lower().lstrip("/") == "acp"
            # `/goal` reads and writes only the channel's goal history; it never needs (or builds) a model.
            goal_control = slash is not None and str(getattr(slash, "Name", "") or "").lower().lstrip("/") == "goal"
            # Autonomous Solve retired: a channel that had it on keeps its behaviour through one recorded goal
            # entry, written on its first request (before any session build reads the goal) and announced once.
            if recovery_state is None and migrate_legacy_autonomous_solve(request):
                await self.send_response(
                    request,
                    response_key=f"goal_migrated:{request.RequestID}",
                    content=MIGRATION_NOTICE,
                    status="complete",
                    complete=False,
                    complete_request=False,
                    metadata={},
                )
            # `/uploads` and the answer to its card, before any restore: neither needs a model, and the card's answer
            # must never reach the approval path, which would end it as an inactive approval.
            if entry_slash == "uploads" or uploads.card_binding_of(request) is not None:
                reply = await self.handle_uploads(
                    request, existing_at_entry, str(getattr(slash, "Argument", "") or ""))
                if reply is not None:
                    await self.send_complete(request, f"uploads:{request.RequestID}:reply", content=reply,
                                             complete_request=True)
                if first_channel_claim and existing_at_entry is None:
                    await self._mark_if_never_built(request)
                return None
            # Set only when this request restored the session: a resume the restored graph refused,
            # and the paused calls (fingerprint -> tool_call_id) it will resume.
            restored_refusal = ""
            restored_paused_calls: dict[str, str] | None = None
            if existing_at_entry is None and not read_only_state and not read_only_report and not tool_discovery and not acp_control and not goal_control and (
                not first_channel_claim
                or (first_channel_claim and _channel_has_prior_context(request))
            ) and recovery_state is None and not getattr(request, "_sage_new_lifetime", False):
                # This process has no Model for a channel it has seen before. Rebuild it from the
                # channel record and its checkpoint, or explain specifically why that is unsafe.
                restored_model, refusal, restoration_notices = await self._restore_channel_session(
                    request
                )
                if restored_model is None and refusal == _RESTORE_HANDLED:
                    return None
                if restored_model is None and refusal:
                    await self.send_complete(
                        request,
                        turn.response_key,
                        content=refusal,
                        complete_request=True,
                    )
                    return None
                if restored_model is not None:
                    # A restored Model has no emitter from an earlier turn. Bind this request's, so any
                    # lifecycle notice before the turn's own emitter (a set-aside card) reaches this
                    # channel instead of the legacy task RPC.
                    restored_model._response_emitter = ChatStreamEmitter(self, request)
                    # Continue the rows this request created before the restart, so new blocks never
                    # reuse (and overwrite) one of them.
                    saved_rows = getattr(restored_model, "_restored_emitter_rows", None)
                    restored_model._restored_emitter_rows = None
                    restored_refusal = str(getattr(restored_model, "_restored_refusal_notice", "") or "")
                    restored_model._restored_refusal_notice = ""
                    restored_paused_calls = getattr(restored_model, "_restored_paused_calls", None)
                    restored_model._restored_paused_calls = None
                    if saved_rows is not None:
                        restored_model._response_emitter.import_rows(saved_rows)
                    if restoration_notices:
                        await self.send_response(
                            request,
                            response_key=f"restoration:{request.RequestID}",
                            content="\n\n".join(restoration_notices),
                            status="complete",
                            complete=False,
                            metadata={},
                        )
            if slash is None and tool_discovery:
                existing = await self._rotate_auth_changed_session(request, existing_at_entry)
                if existing is not None:
                    await self._refresh_auth_context(existing, request)
                await self.send_complete(
                    request, turn.response_key,
                    content=render_tool_inventory(existing),
                    complete_request=True,
                )
                if first_channel_claim and existing_at_entry is None:
                    await self._mark_if_never_built(request)
                return None
            # Slash commands dispatch first — they operate on the existing session (if any) and don't
            # need a fresh Model.initialize(). A handled command sends its own terminal → return None.
            # Unknown structured slash commands also terminate locally; control input is never
            # reinterpreted as a model prompt.
            if slash is not None:
                existing = await get_channel_session(request)
                existing = await self._rotate_auth_changed_session(request, existing)
                if existing is not None:
                    await self._refresh_auth_context(existing, request)
                if is_skill_command(slash):
                    # Not a model-free command: it runs the request as a turn with the named skill loaded. The name
                    # resolves against the catalog the turn's chat uses: the running session's, or, for a channel with
                    # no session, one catalog loaded now that the new chat starts with (`_build_model`).
                    if existing is not None and callable(getattr(existing, "skill_command_package", None)):
                        catalog = existing._skill_catalog_for_session()
                        skill_command = resolve_skill_command(slash, catalog, resolve=existing.skill_command_package)
                    else:
                        try:
                            from ai.langgraph.skill_packages import load_session_catalog
                        except ImportError:  # pragma: no cover
                            from ..ai.langgraph.skill_packages import load_session_catalog  # type: ignore
                        catalog = load_session_catalog()
                        request._sage_skill_catalog = catalog
                        skill_command = resolve_skill_command(slash, catalog)
                    if skill_command.refusal:
                        await self.send_complete(request, turn.response_key, content=skill_command.refusal,
                                                 complete_request=True)
                        if first_channel_claim and existing_at_entry is None:
                            await self._mark_if_never_built(request)
                        return None
                    # Every consumer from here on reads the request as if it had been typed plainly.
                    prompt = skill_command.request
                elif await handle_slash(self, request, existing, f"slash:{request.RequestID}"):
                    if existing is not None:
                        # `/mode` changes routing outside Mythic's stored config; keep it restorable.
                        await self._persist_session_settings(request, existing)
                    if first_channel_claim and existing_at_entry is None:
                        await self._mark_if_never_built(request)
                    return None

            try:
                model, preexisted = await self._get_or_create_model(request)
            except Exception:
                # A first build that fails (an invalid model setting, for example) leaves this channel a
                # new channel, here and after a restart, so the corrected setting can be retried in place.
                if existing_at_entry is None:
                    await self._mark_if_never_built(request)
                raise
            if skill_command is not None:
                bound = (model.skill_command_package(skill_command.name)
                         if callable(getattr(model, "skill_command_package", None)) else None)
                wanted = skill_command.package
                if bound is None or (bound.source, bound.name, bound.digest) != (
                        wanted.source, wanted.name, wanted.digest):
                    from ai.langgraph.skill_activation import skill_command_refusal
                    await self.send_complete(
                        request, turn.response_key,
                        content=skill_command_refusal(model._skill_catalog_for_session(), skill_command.name),
                        complete_request=True,
                    )
                    return None
                from ai.langgraph.request_contract import SkillPin
                skill_pin = SkillPin(name=bound.name, source=bound.source, digest=bound.digest)
            held_model = str(getattr(model, "_held_change_model", "") or "")
            if held_model:
                model._held_change_model = ""
                if getattr(request, "InputResponse", None) is None:
                    await self.send_complete(
                        request,
                        turn.response_key,
                        content=HELD_CHANGE_NOTICE.format(model=held_model),
                        complete_request=True,
                    )
                    return None
                await self.send_response(
                    request,
                    response_key=f"settings:{request.RequestID}:held:{uuid4().hex}",
                    content=HELD_DECISION_NOTICE.format(model=held_model),
                    status="complete",
                    complete=False,
                    complete_request=False,
                    metadata={},
                )
            if existing_at_entry is not None and not preexisted:
                # Config/auth rotation also loses the prior scope. A new Model may have
                # initialized, but it must not consume this old channel's next prompt.
                await drop_channel_session(request, expected_model=model)
                await self.send_complete(
                    request,
                    turn.response_key,
                    content=(
                        "Sage replaced this channel's session. Its prior scope and evidence "
                        "are not restored. Start a new Sage chat and state the current scope "
                        "and evidence before continuing. No action was issued."
                    ),
                    complete_request=True,
                )
                return None
            settings_notice = str(getattr(model, "_settings_continuation_notice", "") or "")
            if settings_notice:
                model._settings_continuation_notice = ""
                await self.send_response(
                    request,
                    response_key=f"settings:{request.RequestID}",
                    content=settings_notice,
                    status="complete",
                    complete=False,
                    metadata={},
                )
            thread_id = bind_channel_thread_id(request, model)
            has_input_response = getattr(request, "InputResponse", None) is not None
            retry_state = getattr(model, "_provider_retry_state", None)
            if retry_state is not None and preexisted and recovery_state is None and not has_input_response:
                retry_state.reset_for_new_request()
            controller_pending = isinstance(getattr(model, "_controller_hitl_pending", None), dict)
            hitl_pending = False
            hitl_probe_failed = False
            try:
                hitl_pending = await model._hitl_interrupt_pending(thread_id)
            except Exception:
                hitl_probe_failed = True
                logger.warning("HITL checkpoint probe failed; refusing implicit fresh-prompt resume", exc_info=True)

            if not has_input_response and preexisted and (
                controller_pending or hitl_pending or hitl_probe_failed
            ):
                await self._stop_and_close_request_lifecycles(
                    model,
                    status="stopped",
                    reason="resume_refused",
                )
                await drop_channel_session(request, expected_model=model)
                model, preexisted = await self._get_or_create_model(request)
                thread_id = bind_channel_thread_id(request, model)
                controller_pending = False
                hitl_pending = False
                hitl_probe_failed = False
            elif not has_input_response and hitl_probe_failed:
                # A newly-created model uses a collision-resistant checkpoint generation, so it cannot
                # legitimately have a pending interrupt. Failure to inspect that state is a storage/runtime
                # error; fail closed instead of invoking against an unknown checkpoint.
                await drop_channel_session(request, expected_model=model)
                raise RuntimeError("Unable to verify fresh Sage HITL checkpoint state.")

            saved_decision, saved_notice, saved_continuation = "", "", None
            if has_input_response and not hitl_probe_failed and not restored_refusal:
                saved_decision, saved_notice, saved_continuation = await self._resolve_saved_decision(
                    request, model
                )
                if saved_decision in {"stale", "hold"}:
                    # Never a terminal: the request belongs to the decision already handled, or
                    # its Continue/Stop card is still the operator's to answer.
                    await self.send_response(
                        request,
                        response_key=f"restoration:{request.RequestID}:{saved_decision}:{uuid4().hex}",
                        content=saved_notice,
                        status="complete",
                        complete=False,
                        complete_request=False,
                        metadata={},
                    )
                    return None
            if not has_input_response:
                model._pending_approval_context = None
                if str(getattr(model, "mode", "")) == "auto":
                    record_auto_goal(request, prompt)
                # The channel's current goal decides when this request stops; read once, pinned by the contract.
                model._request_goal = current_request_goal(request)
            else:
                # A decision continues the paused request under the goal entry its contract was built with.
                model._request_goal = request_goal_for_contract(getattr(model, "_request_contract", None))
            request_contract = _build_request_contract(
                request,
                model,
                has_input_response=has_input_response,
                skill=skill_pin,
            )
            if recovery_state is not None:
                try:
                    from ai.langgraph.controller_recovery import binding_for_model, binding_digest
                except ImportError:  # pragma: no cover
                    from ..ai.langgraph.controller_recovery import binding_for_model, binding_digest
                original_request_id = str(recovery_state["original_request_id"])
                request_contract = replace(request_contract, request_id=original_request_id)
                recovered_binding = binding_for_model(model, request_contract)
                if (
                    request_contract.digest != recovery_state.get("request_contract_digest")
                    or binding_digest(recovered_binding) != recovery_store.load()["binding_digest"]
                    or str(getattr(model, "mode", "")) != "auto"
                ):
                    await drop_channel_session(request, expected_model=model)
                    await self.send_complete(
                        request, turn.response_key,
                        content="Sage recovery blocked: authenticated run binding changed. No controller action was issued.",
                        complete_request=True,
                    )
                    return None
                model._controller_resume_state = recovery_state
            model._provider_call_pending = None  # a call cancelled in an earlier turn is never this turn's
            begin_visibility = getattr(model, "begin_visibility_turn", None)
            if callable(begin_visibility):
                scope = f"chat:{request.ChannelID}:request:{request.RequestID}"
                if callable(getattr(model, "request_event_transcript", None)):
                    begin_visibility(
                        scope,
                        operator_prompt=prompt,
                        native_request_id=str(request.RequestID),
                        logical_request_id=request_contract.request_id,
                    )
                else:
                    begin_visibility(scope)
            install_request_contract = getattr(
                model,
                "install_request_contract",
                None,
            )
            if callable(install_request_contract):
                install_request_contract(request_contract)
            else:
                # Compatibility for lightweight test/eval models. Production Model instances install
                # the contract through the typed method above.
                model._request_contract = request_contract
            # This request's Ghostwriter reads: the requester's own user-secret token, or none. Bound on every turn,
            # a card decision included (Mythic sends the resolver's secrets), because one warm session serves every
            # operator in the channel. Never kept per session, in graph state or in a checkpoint.
            model._ghostwriter_reads = _ghostwriter_reads_for(request, model)
            # The chat's source-review report, read again from Mythic when its file changed.
            model._source_review_report = await _source_review_report_for(request, model)
            # Bind the operation lifetime before the turn can read any target task output. A lifetime that is
            # unverified, or no longer the session's, makes this turn's collection ineligible.
            if getattr(model, "mode", None) in {"conversation", "supervised"}:
                from .operation_lifetime import verified_lifetime
                lifetime = await verified_lifetime(
                    getattr(getattr(model, "mythic_client", None), "client", None),
                    request.OperationID, db_path=channel_session_db_path())
                current = lifetime.operation_uuid
                if current and getattr(model, "_operation_uuid", None) is None:
                    model._operation_uuid = current
                model._report_operation_uuid_at_turn = (
                    current if current and current == getattr(model, "_operation_uuid", None) else None)
            # Reassert on reused sessions too; older in-memory sessions created before this field was wired
            # should gain controller-native HITL without requiring a process restart.
            model.command_name = "chat"
            # Re-bind per-turn: the stream + card emitters are scoped to THIS request; the thread key is the
            # current collision-resistant channel generation. Never cache emitters across turns; an
            # approval resume of the same request only continues the previous emitter's row
            # bookkeeping. _hitl_card_pending is reset each turn; the interrupt surface sets it True when it emits a channel-release card,
            # so we then return None and let run_chat_turn skip its own terminal completion.
            stream_emitter = ChatStreamEmitter(
                self, request, continues=getattr(model, "_response_emitter", None)
            )
            model._response_emitter = stream_emitter
            retry_state = getattr(model, "_provider_retry_state", None)
            if retry_state is not None:
                async def publish_retry_event(event: dict[str, Any]) -> None:
                    phase = event.get("event")
                    await self.send_response(
                        request,
                        response_key=f"provider_retry:{request.RequestID}",
                        content=("Provider retry wait finished." if phase == "retry_wait_completed"
                                 else "Provider retry is waiting."),
                        complete=False,
                        complete_request=False,
                        metadata={
                            "runtime_telemetry": {"provider_retry": event["provider_retry"]},
                            "provider_retry_event_id": event["event_id"],
                        },
                    )
                    stream_emitter.note_created(f"provider_retry:{request.RequestID}")
                retry_state.bind_async_event_sink(publish_retry_event, asyncio.get_running_loop())
            await self._observe_bloodhound_turn(model, request)
            await self._notify_goal_ignored_once(model, request)

            def approval_context() -> dict[str, str]:
                authority = getattr(model, "_turn_authority", None)
                active_contract = getattr(model, "_request_contract", request_contract)
                return {
                    "thread_id": thread_id,
                    "turn_id": str(getattr(authority, "turn_id", "") or thread_id),
                    "request_id": active_contract.request_id,
                    "request_contract_digest": active_contract.digest,
                    "operation_id": str(request.OperationID),
                    "apitoken_id": str(request.APITokenID),
                }

            def pending_with_lifecycle(context: dict[str, Any]) -> dict[str, Any]:
                snapshot = getattr(model, "pending_lifecycle_snapshot", None)
                return pending_record(
                    context,
                    getattr(model, "_request_contract", None),
                    snapshot(int(request.RequestID)) if callable(snapshot) else None,
                )

            async def prepare_pending_approval(context: dict[str, Any]) -> None:
                # Durable before the card is exposed: a restart can then reattach this exact card
                # and continue its request lifecycle. A new card also ends any earlier claim, whose
                # action is already checkpointed.
                await self._update_session_record(
                    request,
                    model,
                    required=True,
                    pending=pending_with_lifecycle(context),
                    claim=None,
                )

            async def store_pending_approval(context: dict[str, Any]) -> None:
                model._pending_approval_context = dict(context)

            async def record_approval_receipt(receipt: dict[str, Any]) -> None:
                record = await load_channel_session_record(
                    int(request.OperationID), int(request.ChannelID)
                )
                claim = (record or {}).get("claim")
                if (
                    not isinstance(claim, dict)
                    or claim.get("status") != "claimed"
                    or claim.get("approval_id") != receipt.get("approval_id")
                    or record.get("thread_id") != getattr(model, "_thread_id_override", None)
                ):
                    return
                receipts = [*list(claim.get("receipts") or []), {
                    "task_display_id": receipt.get("task_display_id"),
                    "callback_display_id": receipt.get("callback_display_id"),
                    "command": str(receipt.get("command") or ""),
                }]
                record["claim"] = {**claim, "receipts": receipts}
                await save_channel_session_record(record)

            receipt_setter = getattr(getattr(model, "mythic_client", None), "set_approval_receipt_sink", None)
            if callable(receipt_setter):
                receipt_setter(record_approval_receipt)
            model._hitl_card_emitter = make_card_emitter(
                self,
                request,
                delegation_lookup=getattr(model, "_single_active_delegation", None),
                approval_context_lookup=approval_context,
                approval_context_store=store_pending_approval,
                decision_context_lookup=getattr(model, "_hitl_decision_context", None),
                approval_context_prepare=prepare_pending_approval,
            )
            model._hitl_card_pending = False
            set_active_agent = getattr(model, "set_active_agent", None)
            if callable(set_active_agent):
                set_active_agent("Supervisor")
            last_channel_metadata: dict[str, Any] | None = None

            async def publish_channel_metadata(*, force: bool = False) -> None:
                nonlocal last_channel_metadata
                channel_metadata = build_channel_metadata(model)
                if not force and channel_metadata == last_channel_metadata:
                    return
                try:
                    await turn.update_channel_metadata(channel_metadata)
                    last_channel_metadata = channel_metadata
                except Exception:
                    logger.debug("channel metadata update failed (non-fatal)", exc_info=True)

            async def metadata_heartbeat() -> None:
                while True:
                    await asyncio.sleep(_CHANNEL_METADATA_HEARTBEAT_SECONDS)
                    await publish_channel_metadata()

            try:
                from ai.mcp import MCPManager
            except ImportError:  # pragma: no cover
                from ..ai.mcp import MCPManager  # type: ignore
            execution_observer = getattr(model, "_emit_execution_event", None)
            observer_token = MCPManager.set_execution_observer(execution_observer)
            await publish_channel_metadata(force=True)
            metadata_task = asyncio.create_task(metadata_heartbeat())
            try:
                # Atomically claim the exact pending approval before the first resume await. Mythic can
                # dispatch requests for one channel concurrently; clearing here makes a replay/stale card
                # lose the claim instead of entering the same LangGraph checkpoint twice. A new card raised
                # during resume may safely install its own context without being erased afterward.
                approval_claimed = False
                approval_claim_context: dict[str, Any] = {}
                operator_decision = None
                if (
                    has_input_response
                    and not hitl_probe_failed
                    and saved_decision != "stop"
                    and not restored_refusal
                    and (controller_pending or hitl_pending)
                    and approval_response_matches(
                        request,
                        getattr(model, "_pending_approval_context", None),
                    )
                ):
                    approval_claim_context = dict(model._pending_approval_context or {})
                    model._pending_approval_context = None
                    # The one classification of this response, for whichever executor paused on the card.
                    operator_decision = resolve_approval_decision(request, approval_claim_context)
                    # Durable claim before any resume await. After a crash an unconsumed claim is
                    # never resumed again; its outcome is reconciled from exact task receipts.
                    await self._update_session_record(
                        request,
                        model,
                        required=True,
                        pending=None,
                        claim={
                            "approval_id": str(approval_claim_context.get("approval_id") or ""),
                            "request_id": str(approval_claim_context.get("request_id") or ""),
                            "action_digest": str(approval_claim_context.get("action_digest") or ""),
                            "decision": "approve" if operator_decision.approved else "deny",
                            "executor": "controller" if controller_pending else "graph",
                            "status": "claimed",
                            "receipts": [],
                        },
                        **(
                            {"continuation": {
                                **saved_continuation,
                                "status": "used" if saved_decision == "continue" else "superseded",
                            }}
                            if saved_continuation is not None
                            and saved_decision in {"continue", "superseded"}
                            else {}
                        ),
                    )
                    approval_claimed = True
                stale_approval_response = bool(
                    has_input_response and not approval_claimed and saved_decision != "stop"
                    and not restored_refusal
                )
                approved_action_ids = (
                    tuple(operator_decision.approved_action_ids)
                    if approval_claimed and operator_decision is not None and operator_decision.approved
                    else ()
                )
                approval_decision = "approve" if approved_action_ids else "deny"
                claimed_open_tool_ids: tuple[str, ...] = ()
                if approval_claimed:
                    open_tool_ids = getattr(
                        model,
                        "_open_tool_lifecycle_ids",
                        None,
                    )
                    if callable(open_tool_ids):
                        claimed_open_tool_ids = tuple(open_tool_ids())
                approval_installed = False
                if approval_claimed:
                    apply_decision = getattr(
                        model,
                        "apply_guarded_decision",
                        None,
                    )
                    if callable(apply_decision):
                        approval_claim_context = apply_decision(
                            approval_claim_context,
                            operator_decision,
                        )
                    elif getattr(model, "mythic_client", None) is not None:
                        raise RuntimeError(
                            "Native supervised selection cannot reach the request contract."
                        )
                if approval_claimed and approval_decision == "approve":
                    install_claim = getattr(model, "install_approval_claim", None)
                    if callable(install_claim):
                        install_claim(approval_claim_context)
                        approval_installed = True
                    elif getattr(model, "mythic_client", None) is not None:
                        raise RuntimeError(
                            "Native supervised approval cannot reach the final effect sink."
                        )
                try:
                    if assessment_finding_id is not None and not has_input_response:
                        if str(getattr(model, "mode", "") or "") != "supervised":
                            native_response_text = (
                                "Finding assessment requires `supervised` mode. Run "
                                "`/mode supervised`, then submit the exact "
                                f"`assess {assessment_finding_id}` command. No action was issued."
                            )
                        else:
                            try:
                                finding_view, _ = await self._operation_memory().current_view(
                                    str(request.OperationID)
                                )
                                selected = next(
                                    (
                                        item
                                        for item in finding_view
                                        if item.finding_id == assessment_finding_id
                                    ),
                                    None,
                                )
                                native_response_text = (
                                    render_assessment_markdown(
                                        selected,
                                        str(request.OperationID),
                                    )
                                    if selected is not None
                                    else (
                                        f"`{assessment_finding_id}` is not an active finding in "
                                        f"operation `{request.OperationID}`. No action was issued."
                                    )
                                )
                            except Exception:
                                native_response_text = (
                                    "Operation findings are unavailable because Sage could not "
                                    "read the watcher-owned operation evidence index."
                                )
                    elif saved_decision == "stop":
                        # Nothing resumes: the paused work is retired in code with its history kept,
                        # and the request's restored lifecycle closes on the normal terminal path.
                        model._pending_approval_context = None
                        await self._retire_into_new_generation(request, model, STOPPED_CLOSURE)
                        native_response_text = saved_notice
                    elif restored_refusal:
                        # The restore already retired the paused work; end the request the same way.
                        native_response_text = restored_refusal
                    elif stale_approval_response:
                        await stream_emitter(
                            "That approval request is no longer active. No action was executed; "
                            "submit the instruction again if it is still needed."
                        )
                    elif has_input_response and controller_pending:
                        # The controller's pause is not a LangGraph interrupt, so it has its own continuation
                        # adapter; the decision and its meaning are the same shared ones as the graph's.
                        native_response_text = _nonempty_native_response_text(
                            await model.handle_controller_hitl_resume(operator_decision)
                        )
                    elif has_input_response and hitl_pending:
                        # A prior turn raised a card and finished; this request is the operator's answer. Resume
                        # the paused graph in place with the shared decision already applied to the request.
                        native_response_text = _nonempty_native_response_text(
                            await model.handle_hitl_resume(operator_decision, thread_id)
                        )
                    else:
                        if recovery_state is None:
                            # Max Steps caps each new request; an approval resume above keeps its request's
                            # budget, and a recovered autonomous run continues the one it belongs to.
                            reset_step_budget = getattr(model, "reset_step_budget", None)
                            if callable(reset_step_budget):
                                reset_step_budget()
                        native_response_text = _nonempty_native_response_text(
                            await (
                                model.resume_autonomous_controller()
                                if recovery_state is not None
                                else model.invoke(prompt, is_interactive=preexisted)
                            )
                        )
                finally:
                    if approval_installed:
                        clear_claim = getattr(model, "clear_approval_claim", None)
                        if callable(clear_claim):
                            clear_claim()
                if approval_claimed:
                    await self._mark_claim_consumed(
                        request, model, str(approval_claim_context.get("approval_id") or "")
                    )
                    if saved_decision == "superseded" and saved_continuation is not None:
                        await self._retire_control_row(request, model, saved_continuation)
                    if (
                        restored_paused_calls
                        and approval_decision == "approve"
                        and not getattr(model, "_stop_requested", False)
                    ):
                        unrun = _unrun_approved_tools(
                            model,
                            claimed_open_tool_ids,
                            {restored_paused_calls[a] for a in approved_action_ids
                             if a in restored_paused_calls},
                        )
                        if unrun:
                            # The claim is consumed, so nothing is resent; the error path closes
                            # the lifecycles and reports it.
                            raise RuntimeError(unrun_approved_action_error(unrun[0]))
                    # LangGraph does not emit a normal tool-end callback for a
                    # denied/unselected guarded call. Close only the tool events
                    # that remain open after resume; approved calls that already
                    # completed or errored are untouched.
                    close_open_tools = getattr(
                        model,
                        "_close_open_tool_lifecycles",
                        None,
                    )
                    if callable(close_open_tools):
                        await close_open_tools(
                            status="cancelled",
                            event_ids=claimed_open_tool_ids,
                        )
            except asyncio.CancelledError:
                # Operator cancel: cooperatively stop the graph so it stops issuing tasks, then re-raise
                # so the SDK emits the terminal `cancelled` status. Never swallow this.
                await self._stop_and_close_request_lifecycles(
                    model,
                    status="cancelled",
                    reason="operator",  # genuinely the operator: this is the cancel path
                )
                finalize_visibility = getattr(
                    model,
                    "finalize_visibility_turn",
                    None,
                )
                if (
                    callable(finalize_visibility)
                    and callable(getattr(model, "request_event_transcript", None))
                ):
                    reconciled = await finalize_visibility(require_final=True)
                    if not reconciled.get("ok", False):
                        logger.error(
                            "Cancelled request lifecycle reconciliation failed: %s",
                            reconciled,
                        )
                await drop_channel_session(request, expected_model=model)
                raise
            except Exception as error:
                # A graph/runtime exception can occur after a sub-agent card was already opened.
                # Without an explicit terminal update Mythic keeps that card on "Running" even though
                # run_chat_turn will emit an error terminal for the request itself.
                await self._stop_and_close_request_lifecycles(
                    model,
                    status="error",
                    reason="runtime_error",  # a fault in Sage, not an operator action
                )
                unproven = _model_unproven(model)
                configuration_rejected = not has_input_response and (
                    provider_configuration_rejection(error) is not None or unproven
                )
                if not configuration_rejected:
                    # A provider refusal of this chat's route, or any failure before this Model has
                    # answered or run anything, leaves the session and its history in place:
                    # correcting the configuration and sending again continues this channel.
                    await drop_channel_session(request, expected_model=model)
                record_terminal = getattr(model, "record_request_terminal", None)
                record_final = getattr(model, "record_final_response", None)
                record_projection = getattr(
                    model,
                    "record_final_response_projection",
                    None,
                )
                finalize_visibility = getattr(
                    model,
                    "finalize_visibility_turn",
                    None,
                )
                if all(callable(item) for item in (
                    record_terminal,
                    record_final,
                    record_projection,
                    finalize_visibility,
                )):
                    # Not str(error): a single-arg exception stringifies to its payload's
                    # repr, so an escaped langgraph control-flow exception would publish an
                    # entire Command(update={...}) as this turn's operator-facing error.
                    try:
                        from ai.langgraph.model import stop_notice_for
                        from ai.langgraph.operator_error import operator_error_text
                    except ImportError:  # pragma: no cover - packaged import fallback
                        from ..ai.langgraph.model import stop_notice_for  # type: ignore
                        from ..ai.langgraph.operator_error import (  # type: ignore
                            operator_error_text,
                        )
                    # A DELIBERATE halt (step budget exhausted, operator stop) arrives here as an
                    # argless exception, which would otherwise render as the bare "Sage request
                    # failed." and present an intentional stop as an unexplained crash, even after
                    # the requested work completed. When the exception states why it halted, render
                    # that reason through the same notice table `/stop` and session rotation use.
                    halt_reason = str(getattr(error, "stop_reason", "") or "")
                    if halt_reason:
                        error_text = stop_notice_for(
                            halt_reason,
                            str(getattr(error, "stop_detail", "") or ""),
                        ).strip()
                    else:
                        error_text = (
                            _resource_budget_notice(error)
                            or _provider_configuration_text(error, request)
                            or _provider_unanswered_text(error, request, model, configuration_rejected)
                            or (_unproven_model_text(error, request) if configuration_rejected else "")
                            or operator_error_text(error)
                            or "Sage request failed."
                        )
                    error_text = _with_task_provenance(model, error_text)
                    preterminal = await finalize_visibility(require_final=False)
                    if not preterminal.get("ok", False):
                        logger.error(
                            "Failed request lifecycle was already degraded: %s",
                            preterminal,
                        )
                    record_terminal("error")
                    response_key = turn.response_key
                    event_id = record_final(
                        error_text,
                        response_key=response_key,
                    )
                    control_transitions = getattr(
                        model,
                        "request_control_transitions",
                        None,
                    )
                    error_metadata = {
                        "channel_id": request.ChannelID,
                        "event_id": event_id,
                    }
                    if callable(control_transitions):
                        error_metadata["control_transitions"] = (
                            control_transitions()
                        )
                    await self.send_error(
                        request,
                        response_key,
                        error=error_text,
                        metadata=turn._metadata(error_metadata),
                        complete_request=True,
                    )
                    record_projection(event_id, response_key=response_key)
                    reconciled = await finalize_visibility(require_final=True)
                    if not reconciled.get("ok", False):
                        logger.error(
                            "Failed request lifecycle reconciliation failed: %s",
                            reconciled,
                        )
                    return None
                raise
            finally:
                metadata_task.cancel()
                with suppress(asyncio.CancelledError):
                    await metadata_task
                MCPManager.reset_execution_observer(observer_token)
                if callable(set_active_agent):
                    set_active_agent("Idle")
                await publish_channel_metadata()
            # Refresh the header's live count chips (MCP servers/tools, rounds, BloodHound) now that the
            # turn's work is done. The publisher de-duplicates unchanged payloads.
            await publish_channel_metadata()
            await self._retain_report_collection(request, model)
            if getattr(model, "_hitl_card_pending", False):
                # A confirmation card already released this request (complete_request=False). Returning None
                # tells run_chat_turn to send no terminal while the graph waits on disk.
                # Refresh the saved request state to its exact state at release; the write made
                # before the card was exposed stays in force if this one fails.
                released = getattr(model, "_pending_approval_context", None)
                if isinstance(released, dict):
                    try:
                        record = await load_channel_session_record(
                            int(request.OperationID), int(request.ChannelID)
                        )
                        saved = ((record or {}).get("pending") or {}).get("context") or {}
                        if (
                            saved.get("approval_id") == released.get("approval_id")
                            and record.get("thread_id") == getattr(model, "_thread_id_override", None)
                        ):
                            record["pending"] = pending_with_lifecycle(released)
                            await save_channel_session_record(record)
                    except Exception:
                        logger.warning("Saved request state was not refreshed at release", exc_info=True)
                return None
            runtime_telemetry = {}
            get_runtime_telemetry = getattr(model, "controller_runtime_telemetry", None)
            if callable(get_runtime_telemetry):
                runtime_telemetry = dict(get_runtime_telemetry() or {})
            terminal_metadata = {"channel_id": request.ChannelID}
            if runtime_telemetry:
                terminal_metadata["runtime_telemetry"] = runtime_telemetry
            # The terminal must land in the MAIN chat window. When the last streamed block was a
            # delegation/event (sub-agent) stream, its response_key points at the sub-agent panel —
            # collapsed by default — so keying the terminal there leaves the operator with no visible
            # final (the channel-3 "nothing in the main window" defect: the whole request ended inside
            # the Mythic_Operator panel). Reuse the last streamed key only when it is a main-window
            # assistant block; otherwise force the main turn key.
            #
            # Reuse it only while it is still the newest row the request created. Mythic orders the
            # transcript by row creation, so finalizing an older block put the request's checkpoint
            # above the progress messages and sub-agent panels that came after it. The key is chosen
            # only after the pre-terminal closes below, which can still create rows.
            _main_turn_key = f"assistant:{request.RequestID}:turn"

            def terminal_key() -> str:
                return stream_emitter.reusable_terminal_key() or _main_turn_key

            _last_streamed = stream_emitter.last_content
            if _last_streamed and _last_streamed.lstrip().startswith("Command("):
                _last_streamed = ""
            # A self-requested halt (loop-breaker, no-progress, step-budget, …) returns through this normal
            # terminal path; its status must not be recorded as `complete`, and its fallback narrative must
            # explain the halt rather than claim "Completed." (the channel-3 false-success defect).
            terminal_status = "complete"
            halt_notice = ""
            disposition = getattr(model, "request_terminal_disposition", None)
            if callable(disposition):
                terminal_status, halt_notice = disposition()
            # How the request really ended, recorded where Mythic keeps it: a halt's own status, else
            # the outcome the final report declared (completed / blocked / checkpoint).
            turn_outcome = terminal_status if terminal_status != "complete" else ""
            declared_outcome = getattr(model, "request_turn_outcome", None)
            if not turn_outcome and callable(declared_outcome):
                turn_outcome = declared_outcome()
            if turn_outcome:
                terminal_metadata["turn_outcome"] = turn_outcome
            response_content = (
                native_response_text
                or _last_streamed
                or halt_notice
                or "Completed."
            )
            if (pasted_identity and getattr(model, "mode", None) in {"conversation", "supervised"}
                    and getattr(model, "_request_goal", None) is None
                    and getattr(model, "_source_review_report", None) is None
                    and terminal_status == "complete" and turn_outcome in {"", "completed"}
                    and (native_response_text or _last_streamed)):
                response_content = with_pasted_finding_id(response_content, pasted_identity)
            # Model prose is not the provenance authority. Apply one deterministic
            # request/task-lineage composer to every service-owned terminal narrative, including
            # normal, handled-error, and lifecycle stop/cancel paths.
            response_content = _with_task_provenance(model, response_content)
            record_final = getattr(model, "record_final_response", None)
            record_terminal = getattr(model, "record_request_terminal", None)
            record_projection = getattr(
                model,
                "record_final_response_projection",
                None,
            )
            finalize_visibility = getattr(model, "finalize_visibility_turn", None)
            lifecycle_event_id = ""
            if callable(record_final) and callable(finalize_visibility):
                # A guarded tool that never executes never receives a tool-end callback, so
                # its `started` ledger event has no terminal and reconciliation below fails — turning
                # a request that behaved correctly into `status=error` for the operator. Two paths
                # produce one: an operator rejection, and a call the turn-authority gate strips before
                # execution. The cancelled and failed paths already close these; the NORMAL terminal
                # path did not.
                #
                # Safe to close unconditionally *here*: this branch runs only once the request is
                # terminating with a final response. A card still awaiting an operator decision
                # releases the channel and returns before reaching this point, so nothing pending can
                # be closed out from under the operator.
                #
                # Delegations need the same close: a refusal that ends the request mid-delegation (an
                # unplannable capability, an identical re-proposal stop) leaves the specialist's
                # delegation open, and the reconciliation below raised on it.
                close_open = getattr(model, "_close_all_request_lifecycles", None)
                if not callable(close_open):
                    close_open = getattr(model, "_close_open_tool_lifecycles", None)
                if callable(close_open):
                    await close_open(status="stopped")

                preterminal = await finalize_visibility(require_final=False)
                if not preterminal.get("ok", False):
                    raise RuntimeError(
                        "Request lifecycle reconciliation failed before terminal response."
                    )
                if callable(record_terminal):
                    record_terminal(terminal_status)
                # Closing a delegation above creates a row when its close content is new text (a
                # refusal appended to the specialist's streamed text), so the key is chosen only now.
                response_key = terminal_key()
                lifecycle_event_id = record_final(
                    response_content,
                    response_key=response_key,
                )
                terminal_metadata["event_id"] = lifecycle_event_id
                control_transitions = getattr(
                    model,
                    "request_control_transitions",
                    None,
                )
                if callable(control_transitions):
                    terminal_metadata["control_transitions"] = (
                        control_transitions()
                    )
            else:
                # A model without the request ledger closes nothing here. Its key is chosen before the
                # reconcile, whose failure warning must stay a separate block, not be overwritten.
                response_key = terminal_key()
                if callable(finalize_visibility):
                    await finalize_visibility()
            # Mythic stores only complete, error, and cancelled as a request's terminal status and rewrites
            # any other status sent with complete=True to `complete`. So a self-halt (`stopped`) still
            # terminates as `complete` here; its real ending rides in the terminal's `turn_outcome`
            # metadata and in the control-transition ledger, and its content is the halt notice.
            if terminal_status not in _MYTHIC_TERMINAL_REQUEST_STATUSES:
                terminal_status = "complete"
            if terminal_status == "complete":
                await self.send_complete(
                    request,
                    response_key,
                    metadata=turn._metadata(terminal_metadata),
                    content=response_content,
                    complete_request=True,
                )
            else:
                await self.send_response(
                    request,
                    response_key,
                    content=response_content,
                    complete=True,
                    complete_request=True,
                    status=terminal_status,
                    metadata=turn._metadata(terminal_metadata),
                )
            if lifecycle_event_id and callable(record_projection):
                record_projection(
                    lifecycle_event_id,
                    response_key=response_key,
                )
                reconciled = await finalize_visibility(require_final=True)
                if not reconciled.get("ok", False):
                    logger.error(
                        "Request lifecycle reconciliation failed after terminal response: %s",
                        reconciled,
                    )
            return None

        async def _handler(turn) -> dict[str, Any] | None:
            # `/stop` must bypass serialization so it can cancel a long-running turn that currently
            # owns the channel lock. Every other request is serialized because Model state, graph,
            # authority, checkpoint resume, and emitters are channel-scoped mutable state.
            slash = getattr(request, "SlashCommand", None)
            slash_name = str(getattr(slash, "Name", "") or "").lower().lstrip("/")
            if slash_name == "stop":
                existing = await get_channel_session(request)
                if await handle_slash(self, request, existing, f"slash:{request.RequestID}"):
                    return None
            key = channel_session_key(request)
            lock = _CHANNEL_TURN_LOCKS.setdefault(key, asyncio.Lock())
            async with lock:
                try:
                    return await _serialized_handler(turn)
                except asyncio.CancelledError:
                    # Cancellation can land after invoke() returns, while channel metadata
                    # or the normal terminal response is still awaiting publication. That
                    # bypasses the invoke-local cancellation handler above.
                    model = await get_channel_session(request)
                    emitter = getattr(model, "_response_emitter", None)
                    ledger = getattr(model, "_request_event_ledger", None)
                    terminal_events = (
                        ledger.actual_events(kind="control_transition", phase="request_terminal")
                        if callable(getattr(ledger, "actual_events", None)) else ()
                    )
                    if (
                        model is not None
                        and isinstance(emitter, ChatStreamEmitter)
                        and emitter._request is request
                        and not terminal_events
                    ):
                        async def finish_cancel() -> None:
                            await self._stop_and_close_request_lifecycles(
                                model, status="cancelled", reason="operator",
                            )
                            reconciler = getattr(model, "finalize_visibility_turn", None)
                            if callable(reconciler):
                                report = await reconciler(require_final=True)
                                if not report.get("ok", False):
                                    logger.error(
                                        "Cancelled request lifecycle reconciliation failed: %s",
                                        report,
                                    )
                            await drop_channel_session(request, expected_model=model)

                        cleanup = asyncio.create_task(finish_cancel())
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            await cleanup
                    raise

        await self.run_chat_turn(
            request,
            _handler,
            response_key=f"assistant:{request.RequestID}:turn",
            model=request.Model,
            complete_content="Completed.",
        )
