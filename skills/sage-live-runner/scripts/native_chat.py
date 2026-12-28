#!/usr/bin/env python3
"""Create and run one-shot Sage requests through Mythic v4 native chat."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Iterable
from uuid import uuid4

from mythic import mythic


DEFAULT_SERVER = "127.0.0.1"
DEFAULT_USER = "mythic_admin"
DEFAULT_OBJECTIVE = "From the current foothold, achieve administrative control of essos.local."
DEFAULT_PREPARED_CHANNEL_NAME = "Sage GOAD Ready"
PREPARED_CHANNEL_MARKER = "sage-goad-one-shot"
DEFAULT_BHUSA_DEMO_CHANNEL_NAME = "BHUSA Demo"
DEFAULT_CHANNEL_METADATA_DISPLAY = "expanded; max=15"
REPO_ROOT = Path(__file__).resolve().parents[3]
WORKSPACE_ROOT = REPO_ROOT.parent
SAGE_PYTHON_ROOT = REPO_ROOT / "Payload_Type" / "sage"
if str(SAGE_PYTHON_ROOT) not in sys.path:
    sys.path.insert(0, str(SAGE_PYTHON_ROOT))

from ai.langgraph.request_events import control_transition_errors
from sage_chat.models import _CHANNEL_TOKEN_SCOPES
from dotenv_bootstrap import apply_dotenv, dotenv_paths
from dotenv import dotenv_values

# No directory-name fallback: guessing a Mythic checkout name would bake one machine's
# layout into the repo. Point MYTHIC_ENV_PATH at your install (see .env.example), or set
# MYTHIC_ADMIN_PASSWORD directly and skip the .env entirely.
DEFAULT_ENV_PATHS: tuple[Path, ...] = ()
SAGE_ENV_PATH = REPO_ROOT / "Payload_Type" / "sage" / ".env"
READINESS_CONTRACT_PATH = REPO_ROOT / "skills" / "sage-goad-reset" / "scripts" / "readiness_contract.py"
BOOTSTRAP_PATH = REPO_ROOT / "skills" / "sage-callback-bootstrap" / "scripts" / "bootstrap_payloads.py"
ARTIFACT_RETENTION_PATH = (
    REPO_ROOT
    / "skills"
    / "sage-artifact-retention"
    / "scripts"
    / "artifact_retention.py"
)
TERMINAL_STATUSES = {"completed", "complete", "error", "failed", "cancelled", "canceled"}
# Mythic's active request statuses, exactly as it writes them: the busy guard (chat_webhook.go), the stock UI's
# active request and its Stop button all use this pair. A Supervisor card that is the first row of its request
# leaves the parent `pending` (recv_chat_response.go moves it only on a streaming or terminal row).
ACTIVE_REQUEST_STATUSES = frozenset({"pending", "streaming"})
REQUIRED_TOKEN_SCOPES = {"apitoken.write", "chat-ai.write"}
# The channel's backing token carries Sage's declared channel scopes. Mythic d8a94943+ refuses "*" in an
# active token, and stores each write's read alongside it, so a usable token holds a superset of this set.
CHANNEL_TOKEN_SCOPES = frozenset(_CHANNEL_TOKEN_SCOPES)
EXPLICIT_BINDING_HINT = (
    "Set SAGE_BACKING_APITOKEN_ID and SAGE_CHAT_CONTAINER_ID to bind the channel explicitly."
)

READINESS_QUERY = """
query SageChatReadiness {
  consuming_container(
    where: {
      name: {_eq: "sage"}
      type: {_eq: "chat"}
      deleted: {_eq: false}
    }
    order_by: {id: desc}
  ) {
    id
    name
    type
    container_running
    deleted
    updated_at
  }
  apitokens(
    where: {
      active: {_eq: true}
      deleted: {_eq: false}
      token_type: {_eq: "api"}
    }
    order_by: {id: desc}
  ) {
    id
    name
    active
    deleted
    scopes
    operator_id
    operation_id
  }
}
"""

PREPARED_CHANNEL_QUERY = """
query PreparedSageChannels {
  chat_channel(
    where: {
      channel_type: {_eq: "ai"}
      archived: {_eq: false}
      locked: {_eq: true}
      last_message_id: {_is_null: true}
      chat_container: {
        name: {_eq: "sage"}
        deleted: {_eq: false}
      }
    }
    order_by: {id: desc}
  ) {
    id
    name
    description
    channel_type
    archived
    locked
    last_message_id
    chat_container_id
    apitokens_id
    ai_metadata
  }
}
"""
CHANNEL_RUNTIME_IDENTITY_QUERY = """
query SageChannelRuntimeIdentity($channelId: Int!, $operationId: Int!) {
  chat_channel(
    where: {id: {_eq: $channelId}, operation_id: {_eq: $operationId}}
    limit: 2
  ) { id ai_metadata }
}
"""

SUPERVISED_CHANNEL_NAME_QUERY = """
query SageSupervisedChannelName($operationId: Int!, $name: String!) {
  chat_channel(where: {
    operation_id: {_eq: $operationId}, name: {_eq: $name}, archived: {_eq: false}
  }, limit: 1) { id }
}
"""

SUPERVISED_CHANNEL_READBACK_QUERY = """
query SageSupervisedChannelReadback($operationId: Int!, $channelId: Int!) {
  chat_channel(where: {
    operation_id: {_eq: $operationId}, id: {_eq: $channelId}
  }, limit: 2) {
    id name channel_type locked archived last_message_id ai_metadata
  }
}
"""

CREATE_CHANNEL_MUTATION = """
mutation CreateSageChannel(
  $name: String!
  $description: String
  $containerId: Int!
  $model: String!
  $tokenId: Int!
  $metadata: jsonb
) {
  chatCreateChannel(
    name: $name
    description: $description
    channel_type: "ai"
    chat_container_id: $containerId
    chat_model: $model
    locked: true
    ai_metadata: $metadata
    apitokens_id: $tokenId
  ) {
    status
    error
    id
    channel_id
  }
}
"""

CREATE_TOKEN_MUTATION = """
mutation CreateSageChatToken($operationId: Int!, $operatorId: Int, $name: String!, $scopes: [String!]!) {
  createAPIToken(operation_id: $operationId, operator_id: $operatorId, name: $name, scopes: $scopes) {
    id
    name
    scopes
    token_type
    status
    error
    operator_id
    operation_id
  }
}
"""

OPERATION_BOT_QUERY = """
query SageOperationBot($operationId: Int!) {
  operation_by_pk(id: $operationId) {
    id
    name
  }
  operator(
    where: {
      account_type: {_eq: "bot"}
      current_operation_id: {_eq: $operationId}
      active: {_eq: true}
      deleted: {_eq: false}
    }
    order_by: {id: asc}
  ) {
    id
    username
    account_type
    active
    deleted
    current_operation_id
  }
}
"""

CREATE_MESSAGE_MUTATION = """
mutation CreateSageMessage($channelId: Int!, $message: String!) {
  chatCreateMessage(
    channel_id: $channelId
    message: $message
    system_message: false
    all_operations: false
  ) {
    status
    error
    message_id
    request_id
  }
}
"""

CANCEL_REQUEST_MUTATION = """
mutation CancelSageChatRequest($request_id: Int!) {
  chatCancelRequest(request_id: $request_id) {
    status
    error
    request_id
  }
}
"""

CHAT_INPUT_RESPONSE_MUTATION = """
mutation SageChatInputResponse($messageId: Int!, $action: String!, $response: String, $choiceId: String) {
  chatInputResponse(message_id: $messageId, action: $action, response: $response, choice_id: $choiceId) {
    status
    error
    message_id
    request_id
  }
}
"""

REQUEST_QUERY = """
query SageChatRequest($requestId: Int!) {
  chat_request(where: {id: {_eq: $requestId}}, limit: 1) {
    id
    channel_id
    request_message_id
    status
    error
    created_by
    updated_at
  }
  chat_message(
    where: {chat_request_id: {_eq: $requestId}}
    order_by: {id: asc}
  ) {
    id
    channel_id
    chat_request_id
    chat_response_key
    author_type
    sender_display_name
    message
    metadata
    tool_output
    edited
    deleted
    status
    created_at
    updated_at
  }
}
"""

REQUEST_MESSAGE_QUERY = """
query SageChatRequestMessage($messageId: Int!) {
  chat_message(where: {id: {_eq: $messageId}}, limit: 1) {
    id
    channel_id
    chat_request_id
    chat_response_key
    author_type
    sender_display_name
    message
    metadata
    edited
    deleted
    status
    created_at
    updated_at
  }
}
"""

SAGE_CHANNEL_IDS_QUERY = """
query SageChannelIds {
  chat_channel(
    where: {
      channel_type: {_eq: "ai"}
      archived: {_eq: false}
      chat_container: {
        name: {_eq: "sage"}
        type: {_eq: "chat"}
        deleted: {_eq: false}
      }
    }
    order_by: {id: desc}
  ) {
    id
    name
  }
}
"""

LATEST_REQUEST_QUERY = """
query LatestSageChatRequest($channelIds: [Int!]!) {
  chat_request(
    where: {channel_id: {_in: $channelIds}}
    order_by: {id: desc}
    limit: 1
  ) {
    id
    channel_id
    request_message_id
    status
    error
    created_by
    updated_at
  }
}
"""


def resolve_env_path(explicit: str | Path | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    configured = os.environ.get("MYTHIC_ENV_PATH")
    if configured:
        candidates.append(Path(configured).expanduser())
    candidates.extend(DEFAULT_ENV_PATHS)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    # `Path("")` is the "not configured" sentinel — it never exists, so resolve_password below
    # falls through to its fail-closed error. Indexing DEFAULT_ENV_PATHS would IndexError now
    # that no checkout-name default is guessed.
    return candidates[0] if candidates else Path("")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load helper module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resolve_password(env_path: str | Path | None = None) -> str:
    value = os.environ.get("MYTHIC_ADMIN_PASSWORD")
    if value:
        return value
    path = resolve_env_path(env_path)
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            if key.strip() == "MYTHIC_ADMIN_PASSWORD" and value.strip():
                return value.strip().strip("'\"")
    raise RuntimeError(
        "Mythic auth is not configured. Set MYTHIC_ADMIN_PASSWORD, or set MYTHIC_ENV_PATH to your "
        "Mythic install's .env (see .env.example at the repository root). No checkout location is "
        + (f"guessed. Checked: {path}" if str(path) != "." else "guessed.")
    )


def _read_env_defaults(path: Path | None = None) -> dict[str, str]:
    path = path or SAGE_ENV_PATH
    values = dict(os.environ)
    # Match main.py without changing this operator process's environment.
    for env_path in dotenv_paths(str(path.parent)):
        apply_dotenv(dotenv_values(env_path), values)
    return values


def normalize_provider(value: str) -> str:
    """Return the canonical provider identifier used by Sage's Mythic choice field."""
    return str(value or "openai").strip().lower()


def default_ai_metadata(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    runtime_env = _read_env_defaults()

    def value(name: str, default: str = "") -> str:
        return runtime_env.get(name) or default

    config: dict[str, Any] = {
        "provider": normalize_provider(value("provider", "openai")),
        "model": value("model"),
        "mode": "auto",
        "autonomous_solve": True,
        "max_steps": int(value("max_steps", "0")),
    }
    for key in (
        "API_ENDPOINT",
        "API_KEY",
        "SAGE_REASONING_EFFORT",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_DEFAULT_REGION",
    ):
        resolved = value(key)
        if resolved:
            config[key] = resolved
    metadata = {
        "config": config,
        "channel_metadata_display": {"display": DEFAULT_CHANNEL_METADATA_DISPLAY},
    }
    if extra:
        metadata.update(extra)
    return metadata


def canary_ai_metadata(
    *, max_steps: int, session_mode: str = "supervised", extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build isolated canary metadata in the case's declared session mode.

    The mode drives the kernel's deterministic lane→authority mapping (conversation→observe,
    supervised→supervised_action), so a canary must run a case in ITS declared `session_mode` — a
    conversation-mode negative case (C01/C02) forced into supervised mode resolves to
    `authority.supervised_action`, not the `authority.observe` its frozen contract requires. Default stays
    `supervised` for the must-act cases; never `auto`/autonomous (autonomous_solve stays False)."""

    if max_steps < 1:
        raise ValueError("canary max_steps must be at least 1")
    mode = str(session_mode or "supervised").strip().casefold()
    if mode not in {"supervised", "conversation"}:
        raise ValueError(f"canary session_mode must be 'supervised' or 'conversation', not {session_mode!r}")
    metadata = default_ai_metadata()
    config = dict(metadata.get("config") or {})
    if not config.get("model"):
        raise RuntimeError("Cannot prepare an assisted channel: Sage model is not configured")
    config.update(
        {
            "mode": mode,
            "autonomous_solve": False,
            "max_steps": int(max_steps),
        }
    )
    metadata["config"] = config
    if extra:
        extra_copy = dict(extra)
        extra_config = extra_copy.pop("config", None)
        metadata.update(extra_copy)
        if isinstance(extra_config, dict):
            config.update(extra_config)
            config["mode"] = mode
            config["autonomous_solve"] = False
            config["max_steps"] = int(max_steps)
    return metadata


def bhusa_demo_ai_metadata(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the exact supervised BHUSA demo channel metadata."""
    metadata = default_ai_metadata()
    config = dict(metadata.get("config") or {})
    config.update(
        {
            "mode": "supervised",
            "autonomous_solve": False,
            "policy_mode": "hybrid",
            "max_steps": 200,
        }
    )
    metadata["config"] = config
    metadata["channel_metadata_display"] = {"display": DEFAULT_CHANNEL_METADATA_DISPLAY}
    if extra:
        extra_copy = dict(extra)
        extra_config = extra_copy.pop("config", None)
        metadata.update(extra_copy)
        if isinstance(extra_config, dict):
            config.update(extra_config)
        config["mode"] = "supervised"
        config["autonomous_solve"] = False
        config["policy_mode"] = "hybrid"
        config["max_steps"] = 200
        metadata["channel_metadata_display"] = {"display": DEFAULT_CHANNEL_METADATA_DISPLAY}
    return metadata


def _readiness_contract_module():
    return _load_module("sage_readiness_contract_for_native_chat", READINESS_CONTRACT_PATH)


def _chat_runtime_identity_from_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    metadata = metadata if isinstance(metadata, dict) else {}
    config = metadata.get("config")
    if not isinstance(config, dict):
        config = {}
    contract = _readiness_contract_module()
    return {
        "provider": normalize_provider(config.get("provider") or ""),
        "model": str(config.get("model") or "").strip(),
        "route": contract._route_summary(config.get("API_ENDPOINT") or ""),
    }


async def login(
    *,
    server: str = DEFAULT_SERVER,
    user: str = DEFAULT_USER,
    password: str | None = None,
    env_path: str | Path | None = None,
) -> Any:
    # When SAGE_DRIVER_APITOKEN is set, the driver authenticates with a
    # SCOPED api token (no task.write) instead of the admin password, so the driver itself cannot
    # issue a Mythic task. The channel is still bound to a tasking-capable backing token
    # (SAGE_BACKING_APITOKEN_ID), so the KERNEL can task — enforced by credential placement.
    # The value must be the secret returned by the createAPIToken *mutation response* (the apitokens
    # table column is masked and does NOT authenticate). Opt-in: absent this env, the admin-password
    # path is unchanged, so every existing flow (inspect/prepare/run) is unaffected.
    driver_token = os.environ.get("SAGE_DRIVER_APITOKEN")
    if driver_token:
        return await mythic.login(server_ip=server, apitoken=driver_token)
    return await mythic.login(
        server_ip=server,
        username=user,
        password=password or resolve_password(env_path),
    )


def _scopes(token: dict[str, Any]) -> set[str]:
    raw = token.get("scopes") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [item.strip() for item in raw.split(",")]
    return {str(item).strip() for item in raw if str(item).strip()}


def usable_bot_tokens(
    tokens: list[dict[str, Any]],
    *,
    operator_id: int,
    operation_id: int,
    scopes: Iterable[str] = CHANNEL_TOKEN_SCOPES,
) -> list[dict[str, Any]]:
    """Active tokens of this operator in this operation whose stored scopes include ``scopes``."""
    required = frozenset(scopes)
    return [
        row
        for row in tokens
        if row.get("active") is not False
        and not row.get("deleted")
        and row.get("operator_id") == operator_id
        and row.get("operation_id") == operation_id
        and required.issubset(_scopes(row))
    ]


def select_chat_container(readiness: dict[str, Any]) -> dict[str, Any]:
    containers = [
        row
        for row in readiness.get("consuming_container", [])
        if row.get("container_running") and not row.get("deleted")
    ]
    if not containers:
        raise RuntimeError("Sage chat container is not running in Mythic.")
    return containers[0]


def select_chat_resources(
    readiness: dict[str, Any],
    *,
    operator_id: int,
    operation_id: int,
    api_token_id: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    container = select_chat_container(readiness)
    tokens = readiness.get("apitokens", [])
    if api_token_id is not None:
        tokens = [row for row in tokens if int(row.get("id", -1)) == int(api_token_id)]
        if not tokens:
            raise RuntimeError(f"Active Mythic API token {api_token_id} was not found.")
    usable = usable_bot_tokens(tokens, operator_id=operator_id, operation_id=operation_id)
    if not usable:
        raise RuntimeError(
            "No active Mythic API token of the current operation bot has Sage's channel scopes."
        )
    return container, usable[0]


async def inspect_readiness(
    client: Any,
    *,
    api_token_id: int | None = None,
    runtime_dbs_archived: bool = False,
) -> dict[str, Any]:
    bootstrap = _load_module("sage_callback_bootstrap_for_native_chat", BOOTSTRAP_PATH)
    return await bootstrap.readiness(
        client,
        api_token_id=api_token_id,
        runtime_dbs_archived=runtime_dbs_archived,
    )


def operation_bot_name(operation_name: str) -> str:
    """The bot Mythic creates with an operation: its name lowercased, spaces as hyphens, plus "-bot"."""
    return operation_name.lower().replace(" ", "-") + "-bot"


def select_operation_bot(observed: dict[str, Any]) -> dict[str, Any]:
    operation = observed.get("operation_by_pk") or {}
    operation_name = str(operation.get("name") or "")
    operation_id = operation.get("id")
    if not operation_name.strip() or type(operation_id) is not int:
        raise RuntimeError(
            "Mythic returned no name for the current operation, so its bot cannot be identified. "
            + EXPLICIT_BINDING_HINT
        )
    expected = operation_bot_name(operation_name)
    bots = [
        row
        for row in observed.get("operator", [])
        if row.get("account_type") == "bot"
        and row.get("active") is True
        and row.get("deleted") is False
        and row.get("current_operation_id") == operation_id
    ]
    matches = [row for row in bots if row.get("username") == expected]
    if len(matches) != 1:
        seen = ", ".join(sorted(str(row.get("username")) for row in bots)) or "none"
        raise RuntimeError(
            f"No single active Mythic bot named {expected!r} in the current operation "
            f"(active bots seen: {seen}). " + EXPLICIT_BINDING_HINT
        )
    _require_exact_int(matches[0].get("id"), "Current operation bot operator id")
    return matches[0]


async def resolve_operation_bot(client: Any) -> dict[str, Any]:
    operation_id = _require_exact_int(
        getattr(client, "current_operation_id", None),
        "Current Mythic operation id",
    )
    if operation_id <= 0:
        raise RuntimeError("Current Mythic operation id must be positive.")
    return select_operation_bot(
        await mythic.execute_custom_query(
            client,
            OPERATION_BOT_QUERY,
            variables={"operationId": operation_id},
        )
    )


async def ensure_api_token(
    client: Any,
    *,
    name: str = "Sage native chat",
    operator_id: int | None = None,
    api_token_id: int | None = None,
    scopes: Iterable[str] = CHANNEL_TOKEN_SCOPES,
) -> dict[str, Any]:
    """Reuse this operator's token in the current operation that holds ``scopes``, or create one there."""
    scopes = frozenset(scopes)
    operation_id = _require_exact_int(
        getattr(client, "current_operation_id", None), "Current Mythic operation id"
    )
    if operator_id is None:
        operator_id = _require_exact_int(
            (await resolve_operation_bot(client)).get("id"),
            "Current operation bot operator id",
        )
    expected_operator_id = _require_exact_int(operator_id, "Requested API token operator id")
    observed = await mythic.execute_custom_query(client, READINESS_QUERY)
    usable = usable_bot_tokens(
        observed.get("apitokens", []),
        operator_id=expected_operator_id,
        operation_id=operation_id,
        scopes=scopes,
    )
    if api_token_id is not None:
        selected_id = _require_exact_int(api_token_id, "Requested API token id")
        usable = [row for row in usable if row.get("id") == selected_id]
        if not usable:
            raise RuntimeError(
                "Requested backing API token is not an active token owned by the current operation bot "
                "with Sage's channel scopes."
            )
    if usable:
        return {"created": False, "api_token": usable[0]}
    result = await mythic.execute_custom_query(
        client,
        CREATE_TOKEN_MUTATION,
        variables={
            "operationId": operation_id,
            "operatorId": expected_operator_id,
            "name": name,
            "scopes": sorted(scopes),
        },
    )
    token = dict(_require_success("API token creation", result.get("createAPIToken") or {}))
    if token.get("operator_id") != expected_operator_id:
        raise RuntimeError("Mythic API token creation returned the wrong operator_id.")
    if token.get("operation_id") != operation_id:
        raise RuntimeError("Mythic API token creation returned a token in the wrong operation.")
    return {"created": True, "api_token": token}


def _require_success(operation: str, value: dict[str, Any]) -> dict[str, Any]:
    if str(value.get("status") or "").casefold() != "success":
        raise RuntimeError(f"Mythic {operation} failed: {value.get('error') or value}")
    return value


async def create_locked_channel(
    client: Any,
    *,
    name: str | None = None,
    description: str = "Sage one-shot GOAD evaluation",
    model: str = "Sage",
    api_token_id: int | None = None,
    metadata: dict[str, Any] | None = None,
    token_name: str = "Sage native chat",
) -> dict[str, Any]:
    # Under a scoped driver token, the session cannot run the backing-token
    # readiness query (it lacks apitoken.read). When SAGE_BACKING_APITOKEN_ID is set, bind the channel
    # directly to that tasking-capable backing token id, using SAGE_CHAT_CONTAINER_ID for the container
    # so no privileged read is needed. The kernel tasks via the backing token; the driver cannot.
    backing_token_id = os.environ.get("SAGE_BACKING_APITOKEN_ID")
    if backing_token_id:
        container_id = int(os.environ["SAGE_CHAT_CONTAINER_ID"])
        token_id = int(backing_token_id)
    else:
        operation_bot = await resolve_operation_bot(client)
        token_result = await ensure_api_token(
            client,
            name=token_name,
            operator_id=int(operation_bot["id"]),
            api_token_id=api_token_id,
        )
        observed = await mythic.execute_custom_query(client, READINESS_QUERY)
        container_id = int(select_chat_container(observed)["id"])
        token_id = int(token_result["api_token"]["id"])
    channel_name = name or (
        f"sage-one-shot-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
    )
    built_metadata = default_ai_metadata(metadata)
    result = await mythic.execute_custom_query(
        client,
        CREATE_CHANNEL_MUTATION,
        variables={
            "name": channel_name,
            "description": description,
            "containerId": container_id,
            "model": model,
            "tokenId": token_id,
            "metadata": built_metadata,
        },
    )
    created = _require_success("chat channel creation", result.get("chatCreateChannel") or {})
    channel_id = created.get("channel_id") or created.get("id")
    if channel_id is None:
        raise RuntimeError(f"Mythic chat channel creation returned no channel ID: {created}")
    sanitized = {
        "chat_channel_id": int(channel_id),
        "chat_channel_name": channel_name,
        "chat_container_id": container_id,
        "api_token_id": token_id,
        "chat_runtime_identity": _chat_runtime_identity_from_metadata(built_metadata),
    }
    return sanitized


def _prepared_channel_result(channel: dict[str, Any], *, reused: bool) -> dict[str, Any]:
    metadata = channel.get("ai_metadata")
    config = metadata.get("config") if isinstance(metadata, dict) else {}
    if not isinstance(config, dict):
        config = {}
    return {
        "chat_channel_id": int(channel["id"]),
        "chat_channel_name": str(channel["name"]),
        "chat_container_id": int(channel["chat_container_id"]),
        "api_token_id": int(channel["apitokens_id"]),
        "prepared": True,
        "reused": reused,
        "chat_runtime_identity": _chat_runtime_identity_from_metadata(channel.get("ai_metadata")),
        "prepared_policy": {
            "mode": str(config.get("mode") or "").strip().casefold(),
            "autonomous_solve": config.get("autonomous_solve"),
        },
    }


def _prepared_channel_matches_auto(metadata: Any) -> bool:
    if not isinstance(metadata, dict):
        return False
    config = metadata.get("config")
    if not isinstance(config, dict):
        return False
    return (
        str(config.get("mode") or "").strip().casefold() == "auto"
        and config.get("autonomous_solve") is True
    )


async def find_prepared_channel(client: Any) -> dict[str, Any] | None:
    result = await mythic.execute_custom_query(client, PREPARED_CHANNEL_QUERY)
    for channel in result.get("chat_channel") or []:
        metadata = channel.get("ai_metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        if (
            channel.get("name") == DEFAULT_PREPARED_CHANNEL_NAME
            or metadata.get("prepared_for") == PREPARED_CHANNEL_MARKER
        ) and _prepared_channel_matches_auto(metadata):
            return _prepared_channel_result(channel, reused=True)
    return None


async def fetch_channel_runtime_identity(client: Any, channel_id: int) -> dict[str, Any]:
    operation_id = _require_exact_int(
        getattr(client, "current_operation_id", None), "Current Mythic operation id"
    )
    observed = await mythic.execute_custom_query(
        client,
        CHANNEL_RUNTIME_IDENTITY_QUERY,
        variables={"channelId": int(channel_id), "operationId": operation_id},
    )
    rows = observed.get("chat_channel") if isinstance(observed, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("id") != int(channel_id):
        raise RuntimeError("created chat channel could not be re-read in the bound operation")
    return _chat_runtime_identity_from_metadata(rows[0].get("ai_metadata"))


async def prepare_locked_channel(
    client: Any,
    *,
    name: str = DEFAULT_PREPARED_CHANNEL_NAME,
    api_token_id: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    existing = await find_prepared_channel(client)
    if existing:
        await validate_prepared_channel_bot_ownership(client, existing)
        return existing
    prepared_metadata = {"prepared_for": PREPARED_CHANNEL_MARKER}
    if metadata:
        prepared_metadata.update(metadata)
    created = await create_locked_channel(
        client,
        name=name,
        description="Prepared Sage one-shot GOAD evaluation",
        api_token_id=api_token_id,
        metadata=prepared_metadata,
    )
    return {**created, "prepared": True, "reused": False}


async def prepare_supervised_channel(
    client: Any, *, channel_name: str, max_steps: int,
    expect_provider: str, expect_model: str, expect_endpoint_sha256: str,
    objective_led: bool = False,
) -> dict[str, Any]:
    """Create one empty supervised channel and verify Mythic's stored route."""
    name = channel_name.strip()
    if len(name) < 12 or name.casefold() in {"sage", "supervised", "new channel"}:
        raise ValueError("--channel-name must be a nonempty distinctive visible name")
    if name != channel_name:
        raise ValueError("--channel-name must not have leading or trailing whitespace")
    expected_hash = expect_endpoint_sha256.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
        raise ValueError("--expect-endpoint-sha256 must be 64 hexadecimal characters")
    metadata = canary_ai_metadata(max_steps=max_steps)
    config = metadata["config"]
    config["autonomous_solve"] = objective_led
    endpoint = str(config.get("API_ENDPOINT") or "")
    actual_hash = hashlib.sha256(endpoint.encode("utf-8")).hexdigest() if endpoint else ""
    if (
        config.get("provider") != expect_provider
        or config.get("model") != expect_model
        or actual_hash != expected_hash
    ):
        raise RuntimeError("local Sage provider, model, or endpoint does not match the expected contract")
    operation_id = _require_exact_int(
        getattr(client, "current_operation_id", None), "Current Mythic operation id"
    )
    existing = await mythic.execute_custom_query(
        client, SUPERVISED_CHANNEL_NAME_QUERY,
        variables={"operationId": operation_id, "name": name},
    )
    if not isinstance(existing, dict) or not isinstance(existing.get("chat_channel"), list):
        raise RuntimeError("could not check visible channel name in the current operation")
    if existing["chat_channel"]:
        raise RuntimeError("visible channel name already exists in the current operation")
    try:
        created = await create_locked_channel(
            client, name=name, description="Human-operated Sage supervised evaluation",
            metadata=metadata,
        )
    except Exception:
        raise RuntimeError("supervised channel creation failed") from None
    channel_id = created["chat_channel_id"]
    try:
        observed = await mythic.execute_custom_query(
            client, SUPERVISED_CHANNEL_READBACK_QUERY,
            variables={"operationId": operation_id, "channelId": channel_id},
        )
        rows = observed.get("chat_channel") if isinstance(observed, dict) else None
        if not isinstance(rows, list) or len(rows) != 1:
            raise RuntimeError("server readback returned no unique channel")
        row = rows[0]
        stored_metadata = row.get("ai_metadata")
        stored_config = stored_metadata.get("config") if isinstance(stored_metadata, dict) else None
        if not isinstance(stored_config, dict) or not (
            type(row.get("id")) is int and row["id"] == channel_id
            and row.get("name") == name
            and row.get("channel_type") == "ai"
            and row.get("locked") is True
            and row.get("archived") is False
            and row.get("last_message_id") is None
            and stored_config.get("provider") == expect_provider
            and stored_config.get("model") == expect_model
            and stored_config.get("mode") == "supervised"
            and stored_config.get("autonomous_solve") is objective_led
            and type(stored_config.get("max_steps")) is int
            and stored_config["max_steps"] == max_steps
            and isinstance(stored_config.get("API_ENDPOINT"), str)
            and hashlib.sha256(stored_config["API_ENDPOINT"].encode("utf-8")).hexdigest() == expected_hash
        ):
            raise RuntimeError("server-stored channel fields differ from the expected contract")
    except Exception:
        raise RuntimeError(f"created channel {channel_id} failed server readback") from None
    return {
        "chat_channel_id": channel_id, "chat_channel_name": name,
        "provider": expect_provider, "model": expect_model,
        "endpoint_sha256": expected_hash, "mode": "supervised",
        "autonomous_solve": objective_led, "max_steps": max_steps, "empty": True,
    }


async def validate_prepared_channel_bot_ownership(
    client: Any, channel: dict[str, Any]
) -> None:
    bot = await resolve_operation_bot(client)
    await ensure_api_token(
        client,
        name="Sage prepared channel validation",
        operator_id=int(bot["id"]),
        api_token_id=_require_exact_int(
            channel.get("api_token_id"), "Prepared channel backing API token id"
        ),
    )


async def prepare_bhusa_demo_channel(
    client: Any,
    *,
    channel_name: str = DEFAULT_BHUSA_DEMO_CHANNEL_NAME,
    token_name: str = "Sage BHUSA demo",
) -> dict[str, Any]:
    operation_bot = await resolve_operation_bot(client)
    token = await ensure_api_token(
        client,
        name=token_name,
        operator_id=int(operation_bot["id"]),
    )
    channel = await create_locked_channel(
        client,
        name=channel_name,
        description="BHUSA demo supervised channel",
        api_token_id=int(token["api_token"]["id"]),
        metadata=bhusa_demo_ai_metadata(),
        token_name=token_name,
    )
    return {
        "operation_bot": operation_bot,
        "api_token": token,
        "chat_channel": channel,
    }


async def create_message(client: Any, channel_id: int, prompt: str) -> dict[str, Any]:
    result = await mythic.execute_custom_query(
        client,
        CREATE_MESSAGE_MUTATION,
        variables={"channelId": int(channel_id), "message": prompt},
    )
    created = _require_success("chat message creation", result.get("chatCreateMessage") or {})
    if created.get("request_id") is None:
        raise RuntimeError(f"Mythic chat message creation returned no request ID: {created}")
    return {
        "chat_message_id": created.get("message_id"),
        "chat_request_id": int(created["request_id"]),
    }


_SAFE_PROGRESS_TEXT = re.compile(r"^[A-Za-z0-9_.:/ -]{1,120}$")


def _safe_progress_text(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text or not _SAFE_PROGRESS_TEXT.fullmatch(text):
        return None
    return text


def _extract_progress_metadata(messages: list[dict[str, Any]]) -> dict[str, Any]:
    operation: str | None = None
    tool_name: str | None = None
    retry_count: int | None = None
    for message in reversed(messages or []):
        metadata = message.get("metadata")
        if not isinstance(metadata, dict):
            continue
        containers = [metadata]
        container_metadata = metadata.get("container_metadata")
        if isinstance(container_metadata, dict):
            containers.append(container_metadata)
        for container in containers:
            tool_use = container.get("tool_use")
            if isinstance(tool_use, dict):
                tool_name = tool_name or _safe_progress_text(tool_use.get("tool_name"))
                if retry_count is None and isinstance(tool_use.get("retry_count"), int):
                    retry_count = int(tool_use["retry_count"])
            runtime_telemetry = container.get("runtime_telemetry")
            if isinstance(runtime_telemetry, dict):
                operation = operation or _safe_progress_text(
                    runtime_telemetry.get("current_operation")
                    or runtime_telemetry.get("operation")
                )
                tool_name = tool_name or _safe_progress_text(runtime_telemetry.get("tool_name"))
                if retry_count is None and isinstance(runtime_telemetry.get("retry_count"), int):
                    retry_count = int(runtime_telemetry["retry_count"])
        if operation is not None and tool_name is not None and retry_count is not None:
            break
    progress: dict[str, Any] = {}
    if operation is not None:
        progress["current_operation"] = operation
    if tool_name is not None:
        progress["tool_name"] = tool_name
    if retry_count is not None:
        progress["retry_count"] = retry_count
    return progress


def _metadata_containers(message: dict[str, Any]) -> list[dict[str, Any]]:
    metadata = message.get("metadata")
    if not isinstance(metadata, dict):
        return []
    containers = [metadata]
    nested = metadata.get("container_metadata")
    if isinstance(nested, dict):
        containers.append(nested)
    return containers


def _extract_control_transitions(
    messages: list[dict[str, Any]],
) -> list[dict[str, str]]:
    transitions: list[dict[str, str]] = []
    seen: set[str] = set()
    required = {"event_id", "kind", "phase", "content"}
    for message in messages:
        for metadata in _metadata_containers(message):
            values = metadata.get("control_transitions")
            if values is None:
                continue
            if not isinstance(values, list):
                raise RuntimeError(
                    "Transcript control transitions must be a list."
                )
            for value in values:
                if not isinstance(value, dict) or set(value) != required:
                    raise RuntimeError(
                        "Transcript control transition has an invalid schema."
                    )
                if value.get("kind") != "control_transition":
                    raise RuntimeError(
                        "Transcript control transition has an invalid kind."
                    )
                normalized = {
                    key: str(value.get(key) or "")
                    for key in sorted(required)
                }
                if any(not normalized[key] for key in ("event_id", "kind", "phase")):
                    raise RuntimeError(
                        "Transcript control transition identity is incomplete."
                    )
                event_id = normalized["event_id"]
                if event_id in seen:
                    raise RuntimeError(
                        "Transcript contains a duplicate control transition event id."
                    )
                seen.add(event_id)
                transitions.append(normalized)
    grammar_errors = control_transition_errors(transitions)
    if grammar_errors:
        raise RuntimeError(
            "Transcript control transition sequence is invalid: "
            + "; ".join(grammar_errors)
        )
    return transitions


def request_cancellation_acknowledged(snapshot: dict[str, Any]) -> bool:
    """Require the exact request's Sage final response to attest cancellation."""
    request = snapshot.get("request") or {}
    if str(request.get("status") or "").casefold() not in {"cancelled", "canceled"}:
        return False
    messages = snapshot.get("messages") or []
    _validate_transcript_identity(request, messages)
    final_messages = []
    for message in messages:
        if message.get("author_type") != "ai" or message.get("deleted") is True:
            continue
        containers = _metadata_containers(message)
        if (any(str(metadata.get("event_id") or "").startswith("final_response:")
                for metadata in containers)
                and any("control_transitions" in metadata for metadata in containers)):
            final_messages.append(message)
    if len(final_messages) != 1:
        return False
    try:
        transitions = _extract_control_transitions(final_messages)
    except RuntimeError:
        return False
    return bool(transitions and transitions[-1]["phase"] == "request_terminal"
                and transitions[-1]["content"] == "cancelled")


def _has_input_requested(messages: list[dict[str, Any]]) -> bool:
    return bool(_pending_input_requested_messages(messages))


def _pending_input_requested_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    for message in messages or []:
        if message.get("deleted") is True:
            continue
        for metadata in _metadata_containers(message):
            snapshot = metadata.get("input_requested")
            if metadata.get("special_type") != "input_requested" or not isinstance(snapshot, dict):
                continue
            if snapshot.get("status") == "pending":
                pending.append(message)
                break
    return pending


def _request_is_active(request: dict[str, Any]) -> bool:
    status = request.get("status")
    return isinstance(status, str) and status in ACTIVE_REQUEST_STATUSES


def _require_exact_int(value: Any, label: str) -> int:
    if type(value) is not int:
        raise RuntimeError(f"{label} must be an exact integer.")
    return value


async def fetch_request_snapshot(
    client: Any, request_id: int
) -> dict[str, Any]:
    expected_request_id = _require_exact_int(request_id, "Mythic chat request id")
    result = await mythic.execute_custom_query(
        client,
        REQUEST_QUERY,
        variables={"requestId": expected_request_id},
    )
    rows = result.get("chat_request") or []
    if not rows:
        raise RuntimeError(f"Mythic chat request {request_id} was not found.")
    request = rows[0]
    observed_request_id = _require_exact_int(
        request.get("id"), "Returned Mythic chat request id"
    )
    if observed_request_id != expected_request_id:
        raise RuntimeError(
            "Returned Mythic chat request id does not match the requested id."
        )
    request_channel_id = _require_exact_int(
        request.get("channel_id"), "Returned Mythic chat request channel id"
    )
    response_rows = result.get("chat_message") or []
    for message in response_rows:
        _require_exact_int(message.get("id"), "Mythic chat message id")
        message_request_id = _require_exact_int(
            message.get("chat_request_id"), "Mythic chat message request id"
        )
        if message_request_id != expected_request_id:
            raise RuntimeError(
                "Returned Mythic chat message request id does not match the requested id."
            )
        message_channel_id = _require_exact_int(
            message.get("channel_id"), "Mythic chat message channel id"
        )
        if message_channel_id != request_channel_id:
            raise RuntimeError(
                "Returned Mythic chat message channel id does not match the request channel."
            )
    request_message_id = _require_exact_int(
        request.get("request_message_id"),
        "Returned Mythic chat request message id",
    )
    operator_result = await mythic.execute_custom_query(
        client,
        REQUEST_MESSAGE_QUERY,
        variables={"messageId": request_message_id},
    )
    operator_rows = operator_result.get("chat_message") or []
    if len(operator_rows) != 1:
        raise RuntimeError(
            "Expected exactly one operator message for the Mythic chat request."
        )
    operator_message = operator_rows[0]
    observed_operator_id = _require_exact_int(
        operator_message.get("id"),
        "Mythic operator message id",
    )
    if observed_operator_id != request_message_id:
        raise RuntimeError(
            "Returned Mythic operator message id does not match request_message_id."
        )
    if operator_message.get("chat_request_id") is not None:
        raise RuntimeError(
            "Exact Mythic operator message must have a null chat_request_id."
        )
    operator_channel_id = _require_exact_int(
        operator_message.get("channel_id"),
        "Mythic operator message channel id",
    )
    if operator_channel_id != request_channel_id:
        raise RuntimeError(
            "Returned Mythic operator message channel id does not match the request channel."
        )
    messages = sorted(
        [operator_message, *response_rows],
        key=lambda row: row["id"],
    )
    return {"request": request, "messages": messages}


async def _respond_to_pending_input_card(
    client: Any,
    request_id: int,
    *,
    action: str,
    response: str | None = None,
    choice_id: str | None = None,
) -> dict[str, Any]:
    """Submit ONE explicit Mythic decision to exactly one unresolved approval card.

    Shared by `approve-pending` (action="accept"), `reject-pending` (action="reject") and
    `select-pending` (action="select", with a choice the card offers). Mythic's
    own mapping is authoritative for the action strings: `sage_chat/hitl.py`'s
    `approval_response_matches` maps "accept"->"accepted" and "reject"->"rejected", and
    `resolve_approval_decision` approves only an exact accept; everything else denies.

    This does NOT bypass HITL for either decision — it submits the same mutation the Mythic UI
    submits. Every fail-closed precondition is identical for accept and reject on purpose: an active
    request (exactly `pending` or `streaming`, as Mythic writes them), exactly one unresolved card,
    and exact message/request id echo. A reject is an operator decision with the same weight as an
    approve, so it gets the same gates.
    """
    snapshot = await fetch_request_snapshot(client, request_id)
    request = snapshot["request"]
    if not _request_is_active(request):
        raise RuntimeError(
            "Selected Mythic chat request is not in an active status (exactly pending or streaming)."
        )
    pending = _pending_input_requested_messages(snapshot["messages"])
    if len(pending) != 1:
        raise RuntimeError(
            "Expected exactly one unresolved input_requested card for the selected request."
        )
    message_id = _require_exact_int(
        pending[0].get("id"), "Pending input_requested message id"
    )
    if choice_id is not None and choice_id not in _offered_choice_ids(pending[0]):
        raise RuntimeError("The pending card does not offer that choice.")
    result = await mythic.execute_custom_query(
        client,
        CHAT_INPUT_RESPONSE_MUTATION,
        variables={
            "messageId": message_id,
            "action": action,
            "response": response,
            "choiceId": choice_id,
        },
    )
    submitted = _require_success(
        f"chat input {action}", result.get("chatInputResponse") or {}
    )
    returned_message_id = _require_exact_int(
        submitted.get("message_id"), f"{action} input_requested message id"
    )
    if returned_message_id != message_id:
        raise RuntimeError(f"Mythic chat input {action} returned the wrong message_id.")
    returned_request_id = _require_exact_int(
        submitted.get("request_id"), f"{action} Mythic chat request id"
    )
    selected_request_id = _require_exact_int(
        request.get("id"), "Selected Mythic chat request id"
    )
    if returned_request_id != selected_request_id:
        raise RuntimeError(f"Mythic chat input {action} returned the wrong request_id.")
    return {
        "chat_request_id": selected_request_id,
        "input_request_message_id": message_id,
        "action": action,
        "response": submitted,
    }


def _offered_choice_ids(message: dict[str, Any]) -> list[str]:
    for metadata in _metadata_containers(message):
        card = metadata.get("input_requested")
        if isinstance(card, dict) and card.get("status") == "pending":
            return [str(item.get("id")) for item in card.get("choices") or [] if isinstance(item, dict)]
    return []


async def approve_pending_input_card(client: Any, request_id: int) -> dict[str, Any]:
    return await _respond_to_pending_input_card(client, request_id, action="accept")


async def select_pending_input_card(client: Any, request_id: int, choice_id: str) -> dict[str, Any]:
    """Pick one choice on exactly one unresolved card, such as the file card of `/uploads`.

    `accept` names no choice, so a card that offers choices treats it as Cancel.
    """
    return await _respond_to_pending_input_card(client, request_id, action="select", choice_id=choice_id)


async def reject_pending_input_card(
    client: Any, request_id: int, *, response: str | None = None
) -> dict[str, Any]:
    """Deny exactly one unresolved approval card, optionally with steering guidance.

    The Mythic action depends on whether there is text, and this is NOT cosmetic. Sage reads the
    operator's words only on `respond`:

        resolve_approval_decision (sage_chat/hitl.py)
            respond with text -> Respond (guidance reaches the worker/Supervisor or the controller policy)
            anything else     -> Reject or Accept; the text is dropped

    So sending `action="reject"` WITH text silently discards it: the agent receives only the default
    `[DENIED by operator] <tool> was not executed.` and never sees the guidance. The first cut of this
    helper did exactly that and documented the flag as working — the text reached Mythic's record and
    nothing else. Text therefore goes out as `respond`; a bare denial stays `reject`.

    Either way the guarded action is never executed. `respond` is "deny this, but here is what to do
    instead", not a blind run.
    """
    text = (response or "").strip()
    return await _respond_to_pending_input_card(
        client,
        request_id,
        action="respond" if text else "reject",
        response=text or None,
    )


async def resolve_request_selector(
    client: Any,
    *,
    request_id: int | None = None,
    latest: bool = False,
    channel_id: int | None = None,
) -> int:
    if (request_id is None) == (not latest):
        raise ValueError("select exactly one of request_id or latest")
    if request_id is not None:
        if channel_id is not None:
            raise ValueError("channel_id is valid only with latest")
        return _require_exact_int(request_id, "Selected Mythic chat request id")

    channel_result = await mythic.execute_custom_query(
        client, SAGE_CHANNEL_IDS_QUERY
    )
    sage_channel_ids = [
        _require_exact_int(
            row.get("id"), "Active Sage chat channel id"
        )
        for row in channel_result.get("chat_channel") or []
    ]
    if channel_id is not None:
        selected_channel_id = _require_exact_int(
            channel_id, "Selected Sage chat channel id"
        )
        if selected_channel_id not in sage_channel_ids:
            raise RuntimeError(
                f"Mythic chat channel {channel_id} is not an active Sage AI channel."
            )
        sage_channel_ids = [selected_channel_id]
    if not sage_channel_ids:
        raise RuntimeError("No active Sage chat channels were found.")
    request_result = await mythic.execute_custom_query(
        client,
        LATEST_REQUEST_QUERY,
        variables={"channelIds": sage_channel_ids},
    )
    requests = request_result.get("chat_request") or []
    if not requests:
        scope = (
            f"channel {channel_id}"
            if channel_id is not None
            else "active Sage channels"
        )
        raise RuntimeError(f"No Mythic chat requests were found for {scope}.")
    return _require_exact_int(
        requests[0].get("id"), "Latest Mythic chat request id"
    )


class RequestWaitTimeout(TimeoutError):
    """The observer stopped waiting; remote execution has not been confirmed stopped."""

    def __init__(self, request_id: int, timeout_seconds: float, last_snapshot: dict | None):
        self.request_id = request_id
        self.last_snapshot = last_snapshot
        self.remote_stop_confirmed = False
        last_status = (last_snapshot or {}).get("request", {}).get("status")
        super().__init__(
            f"Mythic chat request {request_id} did not finish within {timeout_seconds}s; "
            f"last status={last_status!r}; remote stop is not confirmed"
        )


async def stop_native_chat_request(
    client: Any,
    *,
    channel_id: int,
    request_id: int,
    timeout_seconds: float = 120,
    poll_interval_seconds: float = 2.0,
    progress_sink: Any | None = None,
) -> dict[str, Any]:
    """Cancel one exact native request and wait for Sage's final acknowledgement."""
    channel_id = _require_exact_int(channel_id, "Stopped Mythic chat channel id")
    request_id = _require_exact_int(request_id, "Stopped Mythic chat request id")
    if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise ValueError("stop timeout must be positive")
    if (not isinstance(poll_interval_seconds, (int, float))
            or isinstance(poll_interval_seconds, bool) or poll_interval_seconds <= 0):
        raise ValueError("stop poll interval must be positive")
    record: dict[str, Any] = {
        "channel_id": channel_id,
        "request_id": request_id,
        "cancel_sent": False,
        "cancel_action_status": None,
        "cancel_action_error": None,
        "original_request_terminal": False,
        "producer_acknowledged": False,
        "remote_stop_confirmed": False,
    }
    deadline = time.monotonic() + float(timeout_seconds)
    try:
        snapshot = await asyncio.wait_for(
            fetch_request_snapshot(client, request_id),
            timeout=max(0.001, deadline - time.monotonic()),
        )
    except TimeoutError:
        record["observation_error"] = "initial request snapshot timed out"
        return record

    def observe(current: dict[str, Any]) -> str:
        request = current.get("request") or {}
        if _require_exact_int(request.get("id"), "Stopped Mythic chat request id") != request_id:
            raise RuntimeError("Stopped Mythic chat request id does not match selected request.")
        if _require_exact_int(request.get("channel_id"), "Stopped Mythic chat channel id") != channel_id:
            raise RuntimeError("Stopped Mythic chat channel id does not match selected channel.")
        status = str(request.get("status") or "").casefold()
        record["original_request_status"] = status
        record["original_request_terminal"] = status in TERMINAL_STATUSES
        if status in {"cancelled", "canceled"}:
            record["producer_acknowledged"] = request_cancellation_acknowledged(current)
            record["remote_stop_confirmed"] = record["producer_acknowledged"]
        return status

    status = observe(snapshot)
    if status not in TERMINAL_STATUSES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return record
        try:
            result = await asyncio.wait_for(
                mythic.execute_custom_query(
                    client, CANCEL_REQUEST_MUTATION,
                    variables={"request_id": request_id},
                ), timeout=remaining,
            )
        except TimeoutError:
            record["cancel_action_error"] = "cancel action timed out"
            return record
        record["cancel_sent"] = True
        action = result.get("chatCancelRequest") or {}
        record["cancel_action_status"] = str(action.get("status") or "").casefold()
        record["cancel_action_error"] = action.get("error")
        if action.get("request_id") is not None or record["cancel_action_status"] == "success":
            action_request_id = _require_exact_int(
                action.get("request_id"), "Mythic cancel action request id"
            )
            if action_request_id != request_id:
                raise RuntimeError("Mythic cancel action returned the wrong request id.")
        if record["cancel_action_status"] != "success":
            return record
    elif status not in {"cancelled", "canceled"}:
        return record

    while not record["remote_stop_confirmed"] and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        await asyncio.sleep(min(poll_interval_seconds, remaining))
        if time.monotonic() >= deadline:
            break
        try:
            snapshot = await asyncio.wait_for(
                fetch_request_snapshot(client, request_id),
                timeout=max(0.001, deadline - time.monotonic()),
            )
        except TimeoutError:
            break
        status = observe(snapshot)
        if progress_sink is not None:
            progress_sink({"event": "cancel_progress", "chat_request_id": request_id,
                           "status": status, "producer_acknowledged": record["producer_acknowledged"]})
        if status in TERMINAL_STATUSES and status not in {"cancelled", "canceled"}:
            break
    return record


async def wait_for_request(
    client: Any,
    request_id: int,
    *,
    timeout_seconds: float | None = 1800,
    poll_interval_seconds: float = 5.0,
    progress_sink: Any | None = None,
    heartbeat_interval_seconds: float = 60.0,
    stop_on_input_requested: bool = False,
    retry_clock: dict[str, Any] | None = None,
) -> dict[str, Any]:
    started_at = time.monotonic()
    deadline = started_at + timeout_seconds if timeout_seconds is not None else None
    if retry_clock is not None:
        from ai.provider_retry import RetryState, parse_policy
        policy = parse_policy(retry_clock.get("policy"))
        if policy is None:
            raise ValueError("retry clock requires a provider retry policy")
        arm_start = float(retry_clock["started_at_epoch"])
        active_limit = float(retry_clock["active_seconds"])
        hard_deadline_epoch = arm_start + active_limit + policy.max_wait_seconds_per_arm
        deadline = time.monotonic() + max(0.0, hard_deadline_epoch - time.time())
    latest_retry_state = None

    def active_remaining_seconds() -> float | None:
        if retry_clock is None:
            return None
        credit = (RetryState.from_snapshot(policy, latest_retry_state, allow_pending=True).credited_wait_seconds()
                  if latest_retry_state is not None else 0.0)
        return max(0.0, active_limit - (time.time() - arm_start - credit))
    last: dict[str, Any] | None = None
    last_snapshot: dict[str, Any] | None = None
    last_progress_signature: tuple[Any, ...] | None = None
    last_progress_emit_at = started_at
    active_expired_polls = 0
    while deadline is None or time.monotonic() < deadline:
        try:
            fetch_cap = 5.0 if retry_clock is not None and active_remaining_seconds() <= 0 else 60.0
            snapshot = await asyncio.wait_for(
                fetch_request_snapshot(client, request_id),
                timeout=min(fetch_cap, max(0.0, deadline - time.monotonic())) if deadline is not None else 60.0,
            )
        except TimeoutError:
            if deadline is None:
                raise RuntimeError("unbounded chat lost a timely control-plane snapshot")
            if retry_clock is not None and active_remaining_seconds() <= 0:
                active_expired_polls += 1
                if active_expired_polls >= 1:
                    break
            if time.monotonic() < deadline:
                continue
            break
        except RuntimeError:
            if deadline is None:
                raise
            snapshot = None
        if snapshot is not None:
            last_snapshot = snapshot
            last = snapshot["request"]
            status = str(last.get("status") or "").casefold()
            messages = snapshot["messages"]
            progress_metadata = _extract_progress_metadata(messages)
            runtime_telemetry = extract_runtime_telemetry(messages)
            if retry_clock is not None and isinstance(runtime_telemetry.get("provider_retry"), dict):
                latest_retry_state = runtime_telemetry["provider_retry"]
            if deadline is not None and time.monotonic() >= deadline:
                break
            if retry_clock is not None and status not in TERMINAL_STATUSES:
                if active_remaining_seconds() <= 0:
                    active_expired_polls += 1
                    if active_expired_polls >= 2:
                        break
                else:
                    active_expired_polls = 0
            task_budget = runtime_telemetry.get("task_budget")
            signature = (
                status,
                len(messages),
                progress_metadata.get("current_operation"),
                progress_metadata.get("tool_name"),
                progress_metadata.get("retry_count"),
                runtime_telemetry.get("model_calls"),
                (runtime_telemetry.get("provider_retry") or {}).get("wait_completed_seconds")
                if isinstance(runtime_telemetry.get("provider_retry"), dict) else None,
                len((runtime_telemetry.get("provider_retry") or {}).get("events") or [])
                if isinstance(runtime_telemetry.get("provider_retry"), dict) else None,
                (task_budget or {}).get("submissions") if isinstance(task_budget, dict) else None,
            )
            now = time.monotonic()
            elapsed_seconds = max(0, int(now - started_at))
            active_remaining = active_remaining_seconds()
            remaining_seconds = (max(0, int(active_remaining)) if active_remaining is not None else
                                 max(0, int(deadline - now)) if deadline is not None else None)
            emit_event = None
            if signature != last_progress_signature:
                emit_event = "request_progress"
            elif progress_sink is not None and (now - last_progress_emit_at) >= heartbeat_interval_seconds:
                emit_event = "request_heartbeat"
            if progress_sink is not None and emit_event is not None:
                progress_sink({
                    "event": emit_event,
                    "chat_request_id": int(request_id),
                    "status": status,
                    "message_count": len(messages),
                    "updated_at": last.get("updated_at"),
                    "elapsed_seconds": elapsed_seconds,
                    "remaining_seconds": remaining_seconds,
                    **({"provider_retry": runtime_telemetry["provider_retry"]}
                       if retry_clock is not None and isinstance(runtime_telemetry.get("provider_retry"), dict)
                       else {}),
                    "runtime_cost": {
                        "model_calls": runtime_telemetry.get("model_calls"),
                        "model_response_records": runtime_telemetry.get("model_response_records")
                        or runtime_telemetry.get("effective_backend_requests"),
                        "task_budget": task_budget,
                    },
                    **progress_metadata,
                })
                last_progress_signature = signature
                last_progress_emit_at = now
            if status in TERMINAL_STATUSES:
                return {"request": last, "messages": messages}
            if stop_on_input_requested and _has_input_requested(messages):
                return {
                    "request": last,
                    "messages": messages,
                    "halt_reason": "operator_input_requested",
                }
        remaining = deadline - time.monotonic() if deadline is not None else None
        if remaining is not None and remaining <= 0:
            break
        await asyncio.sleep(min(poll_interval_seconds, remaining) if remaining is not None else poll_interval_seconds)
    if progress_sink is not None:
        progress_sink({
            "event": "request_wait_timeout",
            "chat_request_id": int(request_id),
            "remote_stop_confirmed": False,
        })
    raise RequestWaitTimeout(request_id, timeout_seconds, last_snapshot)


def request_snapshot_result(snapshot: dict[str, Any]) -> dict[str, Any]:
    request = snapshot.get("request") or {}
    messages = snapshot.get("messages") or []
    result = {
        "chat_channel_id": request.get("channel_id"),
        "chat_request_id": request.get("id"),
        "status": request.get("status"),
        "error": request.get("error"),
        "messages": messages,
        "runtime_telemetry": extract_runtime_telemetry(messages),
        "progress": _extract_progress_metadata(messages),
    }
    if snapshot.get("halt_reason"):
        result["halt_reason"] = snapshot["halt_reason"]
    return result


def _validate_transcript_identity(
    request: dict[str, Any], messages: list[dict[str, Any]]
) -> None:
    request_id = _require_exact_int(
        request.get("id"), "Transcript request id"
    )
    channel_id = _require_exact_int(
        request.get("channel_id"), "Transcript request channel id"
    )
    request_message_id = _require_exact_int(
        request.get("request_message_id"),
        "Transcript request message id",
    )
    operator_rows = [
        message
        for message in messages
        if message.get("id") == request_message_id
    ]
    if len(operator_rows) != 1:
        raise RuntimeError(
            "Transcript export must contain exactly one exact operator message."
        )
    for message in messages:
        message_id = _require_exact_int(message.get("id"), "Transcript message id")
        message_channel_id = _require_exact_int(
            message.get("channel_id"), "Transcript message channel_id"
        )
        if message_id == request_message_id:
            if message.get("chat_request_id") is not None:
                raise RuntimeError(
                    "Transcript operator message must have a null chat_request_id."
                )
        else:
            message_request_id = _require_exact_int(
                message.get("chat_request_id"),
                "Transcript message chat_request_id",
            )
            if message_request_id != request_id:
                raise RuntimeError(
                    "Transcript export message chat_request_id does not match request id."
                )
        if message_channel_id != channel_id:
            raise RuntimeError(
                "Transcript export message channel_id does not match request channel_id."
            )


def build_transcript_export(
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    request = dict(snapshot.get("request") or {})
    messages = sorted(
        [dict(row) for row in snapshot.get("messages") or []],
        key=lambda row: (
            row.get("id")
            if type(row.get("id")) is int
            else -1
        ),
    )
    _validate_transcript_identity(request, messages)
    result = request_snapshot_result(
        {**snapshot, "request": request, "messages": messages}
    )
    return {
        "schema": "sage-native-chat-transcript-v1",
        "chat_channel_id": request.get("channel_id"),
        "chat_request_id": request.get("id"),
        "status": request.get("status"),
        "error": request.get("error"),
        "request": request,
        "messages": messages,
        "control_transitions": _extract_control_transitions(messages),
        "runtime_telemetry": result["runtime_telemetry"],
        "progress": result["progress"],
        **(
            {"halt_reason": snapshot["halt_reason"]}
            if snapshot.get("halt_reason")
            else {}
        ),
    }


def build_request_snapshot_export(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Preserve an in-flight request without requiring terminal control transitions."""
    request = dict(snapshot.get("request") or {})
    messages = sorted(
        [dict(row) for row in snapshot.get("messages") or []],
        key=lambda row: row.get("id") if type(row.get("id")) is int else -1,
    )
    _validate_transcript_identity(request, messages)
    result = request_snapshot_result(
        {**snapshot, "request": request, "messages": messages}
    )
    return {
        "schema": "sage-native-chat-request-snapshot-v1",
        "capture_state": (
            "pending_operator_input"
            if _request_is_active(request) and _has_input_requested(messages)
            else "request_snapshot"
        ),
        "request": request,
        **result,
    }


def write_transcript_export(
    path: str | Path, transcript: dict[str, Any]
) -> Path:
    resolved = Path(path).expanduser()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    temporary = resolved.with_suffix(resolved.suffix + ".tmp")
    temporary.write_text(
        json.dumps(transcript, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    temporary.chmod(0o600)
    temporary.replace(resolved)
    resolved.chmod(0o600)
    return resolved


def default_transcript_export_path(request_id: int) -> Path:
    retention = _load_module(
        "sage_artifact_retention_for_native_chat",
        ARTIFACT_RETENTION_PATH,
    )
    return retention.allocate_artifact_path(
        "transcripts/native-chat",
        f"request-{request_id}.json",
        root=REPO_ROOT,
    )


def default_request_snapshot_export_path(request_id: int) -> Path:
    retention = _load_module(
        "sage_artifact_retention_for_native_chat",
        ARTIFACT_RETENTION_PATH,
    )
    return retention.allocate_artifact_path(
        "transcripts/native-chat",
        f"request-{request_id}-snapshot.json",
        root=REPO_ROOT,
    )


def record_transcript_export(
    path: str | Path, request_id: int, *, artifact_type: str = "native-chat-transcript"
) -> dict[str, Any]:
    retention = _load_module(
        "sage_artifact_retention_record_for_native_chat",
        ARTIFACT_RETENTION_PATH,
    )
    resolved = Path(path).expanduser().resolve()
    durable = retention.history_root(REPO_ROOT)
    try:
        resolved.relative_to(durable)
    except ValueError:
        return {
            "retention_class": "explicit-output",
            "manifested": False,
        }
    record = retention.record_artifact(
        resolved,
        category="transcripts/native-chat",
        artifact_type=artifact_type,
        context=f"Mythic native chat request {request_id}",
        root=REPO_ROOT,
    )
    return {
        "retention_class": record["retention_class"],
        "manifested": True,
        "artifact_id": record["artifact_id"],
    }


def extract_runtime_telemetry(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Return Sage's observed runtime telemetry from the terminal assistant message."""
    for message in reversed(messages or []):
        metadata = message.get("metadata")
        if not isinstance(metadata, dict):
            continue
        telemetry = metadata.get("runtime_telemetry")
        if not isinstance(telemetry, dict):
            container_metadata = metadata.get("container_metadata")
            if isinstance(container_metadata, dict):
                telemetry = container_metadata.get("runtime_telemetry")
        if isinstance(telemetry, dict):
            return dict(telemetry)
    return {}


def evaluator_result_view(result: dict[str, Any]) -> dict[str, Any]:
    """Return the allowlisted evaluator view; the normal full result remains untouched."""
    import sys

    sage_root = REPO_ROOT / "Payload_Type" / "sage"
    if str(sage_root) not in sys.path:
        sys.path.insert(0, str(sage_root))
    from ai.hillclimb.evaluator_evidence import project_identifier, project_runtime_telemetry

    return {
        "schema": "native-chat-evaluator-result-v1",
        "chat_channel_id": project_identifier(result.get("chat_channel_id")),
        "chat_request_id": project_identifier(result.get("chat_request_id")),
        "status": project_identifier(result.get("status"), casefold=True),
        "error_present": bool(result.get("error")),
        "evaluator_evidence": project_runtime_telemetry(result.get("runtime_telemetry")),
    }


def emit_jsonl_event(event: dict[str, Any]) -> None:
    print(json.dumps(event, sort_keys=True, default=str), file=sys.stderr, flush=True)


def build_demo_manifest(
    result: dict[str, Any],
    *,
    run_status: str = "clean",
    runtime_identity: dict[str, Any] | None = None,
    startup_identity: dict[str, Any] | None = None,
    range_state: dict[str, Any] | None = None,
    snapshot: str | None = None,
    callback: dict[str, Any] | None = None,
    tasks: list[dict[str, Any]] | None = None,
    proofs: list[dict[str, Any]] | None = None,
    artifact_paths: list[str | Path] | None = None,
    readiness_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    contract = _load_module("sage_readiness_contract_for_manifest", READINESS_CONTRACT_PATH)
    artifacts = [contract.hash_file(item) for item in artifact_paths or []]
    telemetry = result.get("runtime_telemetry") or {}
    semantic_transactions = telemetry.get("transactions") or []
    flattened_tasks: list[dict[str, Any]] = []
    for transaction in semantic_transactions:
        if not isinstance(transaction, dict):
            continue
        child_tasks = transaction.get("child_tasks") or []
        for child_task in child_tasks:
            if isinstance(child_task, dict):
                flattened_tasks.append(dict(child_task))
    effective_runtime_identity = (
        result.get("chat_runtime_identity")
        or runtime_identity
        or contract.startup_identity_from_env()
    )
    process_identity = startup_identity or contract.startup_identity_from_env()
    readiness_snapshot = readiness_snapshot or {}
    manifest = {
        "schema": "sage-native-chat-demo-manifest-v1",
        "run_status": str(run_status or "clean"),
        "run_status_evidence": {
            "value": str(run_status or "clean"),
            "readiness_ready": bool(readiness_snapshot.get("ready")),
        },
        "runtime_identity": effective_runtime_identity,
        "startup_identity": process_identity,
        "range": {
            "identity": (range_state or {}).get("identity"),
            "state": (range_state or {}).get("state"),
            "range_number": (range_state or {}).get("range_number"),
            "range_state": (range_state or {}).get("range_state"),
            "snapshot": snapshot,
        },
        "callback": callback or {},
        "chat": {
            "channel_id": result.get("chat_channel_id"),
            "channel_name": result.get("chat_channel_name"),
            "request_id": result.get("chat_request_id"),
            "status": result.get("status"),
        },
        "semantic_transactions": semantic_transactions,
        "tasks": tasks if tasks is not None else flattened_tasks,
        "proofs": proofs if proofs is not None else (telemetry.get("proof_lineage") or []),
        "artifacts": artifacts,
        "readiness": readiness_snapshot,
    }
    return contract.redact_structure(manifest)


def write_canary_manifest(
    path: str | Path,
    result: dict[str, Any],
    *,
    prompt: str,
    max_steps: int,
    case_id: str | None = None,
) -> Path:
    """Write the durable record of one bounded canary.

    Records only what the driver itself observed. This is untrusted self-report by design — the
    attester re-derives the same facts from Mythic and never reads this file as its gold side.
    """
    manifest = {
        "schema": "sage-native-canary-manifest-v1",
        "case_id": case_id or "",
        "prompt": prompt,
        "max_steps": max_steps,
        "chat_channel_id": result.get("chat_channel_id"),
        "chat_channel_name": result.get("chat_channel_name"),
        "chat_request_id": result.get("chat_request_id"),
        "status": result.get("status"),
        "halt_reason": result.get("halt_reason"),
        "message_count": len(result.get("messages") or []),
    }
    resolved = Path(path).expanduser()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return resolved


def record_canary_manifest(path: str | Path, request_id: int) -> dict[str, Any]:
    """Register a canary manifest in the private history manifest, mirroring transcript export."""
    retention = _load_module(
        "sage_artifact_retention_record_for_native_chat",
        ARTIFACT_RETENTION_PATH,
    )
    resolved = Path(path).expanduser().resolve()
    durable = retention.history_root(REPO_ROOT)
    try:
        resolved.relative_to(durable)
    except ValueError:
        # Outside `.sage_history/` the artifact is explicit output, not durable evidence. Say so
        # rather than silently implying the criterion was met.
        return {"retention_class": "explicit-output", "manifested": False}
    record = retention.record_artifact(
        resolved,
        category="evidence/isc49r-canary",
        artifact_type="native-chat-canary-manifest",
        context=f"Bounded native chat canary, Mythic request {request_id}",
        root=REPO_ROOT,
    )
    return {
        "retention_class": record["retention_class"],
        "manifested": True,
        "artifact_id": record["artifact_id"],
    }


def write_demo_manifest(path: str | Path, manifest: dict[str, Any]) -> Path:
    resolved = Path(path).expanduser()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return resolved


async def run_native_chat_turn(
    client: Any,
    prompt: str,
    *,
    timeout_seconds: float | None = 1800,
    poll_interval_seconds: float = 5.0,
    channel_name: str | None = None,
    api_token_id: int | None = None,
    metadata: dict[str, Any] | None = None,
    use_prepared_channel: bool = True,
    progress_sink: Any | None = None,
    manifest_path: str | Path | None = None,
    manifest_context: dict[str, Any] | None = None,
    runtime_dbs_archived: bool = False,
    stop_on_input_requested: bool = False,
    expected_runtime_identity: dict[str, str] | None = None,
    retry_clock: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if manifest_path and not runtime_dbs_archived:
        raise RuntimeError("--manifest-path requires --runtime-dbs-archived.")

    readiness_snapshot: dict[str, Any] | None = None
    if manifest_path:
        readiness_snapshot = await inspect_readiness(
            client,
            api_token_id=api_token_id,
            runtime_dbs_archived=runtime_dbs_archived,
        )
        if not readiness_snapshot.get("ready"):
            raise RuntimeError("Demo manifest preflight failed: shared readiness contract is not ready.")

    channel = None
    if use_prepared_channel and channel_name is None:
        channel = await find_prepared_channel(client)
        identity = (
            channel.get("prepared_policy")
            if isinstance(channel, dict)
            else None
        )
        if (
            not isinstance(identity, dict)
            or identity.get("mode") != "auto"
            or identity.get("autonomous_solve") is not True
        ):
            channel = None
        elif channel is not None:
            await validate_prepared_channel_bot_ownership(client, channel)
    if channel is None:
        channel = await create_locked_channel(
            client,
            name=channel_name,
            api_token_id=api_token_id,
            metadata=metadata,
        )
    if expected_runtime_identity is not None:
        observed_identity = await fetch_channel_runtime_identity(
            client, int(channel["chat_channel_id"])
        )
        expected_identity = {
            key: str(expected_runtime_identity.get(key) or "").strip()
            for key in ("provider", "model", "route")
        }
        if not isinstance(observed_identity, dict) or any(
            str(observed_identity.get(key) or "").strip() != expected_identity[key]
            for key in expected_identity
        ):
            raise RuntimeError("created chat channel runtime identity mismatch before prompt submission")
    message = await create_message(client, channel["chat_channel_id"], prompt)
    if progress_sink is not None:
        progress_sink({
            "event": "request_started",
            "chat_channel_id": int(channel["chat_channel_id"]),
            "chat_channel_name": str(channel["chat_channel_name"]),
            "chat_request_id": int(message["chat_request_id"]),
        })
    completed = await wait_for_request(
        client,
        message["chat_request_id"],
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
        progress_sink=progress_sink,
        stop_on_input_requested=stop_on_input_requested,
        retry_clock=retry_clock,
    )
    request = completed["request"]
    messages = completed["messages"]
    result = {
        **channel,
        **message,
        "status": request.get("status"),
        "error": request.get("error"),
        "messages": messages,
        "runtime_telemetry": extract_runtime_telemetry(messages),
    }
    if completed.get("halt_reason"):
        result["halt_reason"] = completed["halt_reason"]
    if progress_sink is not None:
        progress_sink({
            "event": (
                "request_paused"
                if completed.get("halt_reason") == "operator_input_requested"
                else "request_terminal"
            ),
            "chat_channel_id": int(channel["chat_channel_id"]),
            "chat_request_id": int(message["chat_request_id"]),
            "status": str(result.get("status") or ""),
            **(
                {"halt_reason": completed["halt_reason"]}
                if completed.get("halt_reason")
                else {}
            ),
        })
    if manifest_path:
        context = dict(manifest_context or {})
        if readiness_snapshot is not None:
            contract = _readiness_contract_module()
            context.setdefault("startup_identity", readiness_snapshot.get("runtime_identity") or {})
            foothold = readiness_snapshot.get("foothold") or {}
            selected_foothold_id = foothold.get("selected_foothold_cb")
            selected_callback = next(
                (
                    dict(item)
                    for item in foothold.get("callbacks") or []
                    if isinstance(item, dict) and item.get("display_id") == selected_foothold_id
                ),
                {},
            )
            context.setdefault(
                "range_state",
                {
                    "range_number": (readiness_snapshot.get("ludus") or {}).get("range_number"),
                    "range_state": (readiness_snapshot.get("ludus") or {}).get("range_state"),
                },
            )
            context.setdefault("callback", selected_callback)
            context.setdefault(
                "readiness_snapshot",
                contract.redact_structure(readiness_snapshot),
            )
        manifest = build_demo_manifest(result, **context)
        written = write_demo_manifest(manifest_path, manifest)
        result["demo_manifest"] = {
            "path": str(written),
            "sha256": _load_module(
                "sage_readiness_contract_for_manifest_hash", READINESS_CONTRACT_PATH
            ).hash_file(written)["sha256"],
        }
    return result


async def _run(args: argparse.Namespace) -> int:
    client = await login(
        server=args.server,
        user=args.user,
        password=args.password,
        env_path=args.env_path,
    )
    if args.command == "inspect":
        result = await inspect_readiness(
            client,
            api_token_id=args.api_token_id,
            runtime_dbs_archived=args.runtime_dbs_archived,
        )
    elif args.command == "ensure-token":
        result = await ensure_api_token(client, name=args.name)
    elif args.command == "prepare":
        prepared_channel = await prepare_locked_channel(client, name=args.channel_name)
        result = {
            "api_token": await ensure_api_token(client, name=args.token_name),
            "prepared_channel": prepared_channel,
        }
    elif args.command == "prepare-supervised":
        result = await prepare_supervised_channel(
            client, channel_name=args.channel_name, max_steps=args.max_steps,
            expect_provider=args.expect_provider, expect_model=args.expect_model,
            expect_endpoint_sha256=args.expect_endpoint_sha256,
            objective_led=args.objective_led,
        )
    elif args.command == "demo-prepare":
        result = await prepare_bhusa_demo_channel(
            client,
            channel_name=args.channel_name,
            token_name=args.token_name,
        )
    elif args.command in {"status", "follow", "transcript", "snapshot"}:
        request_id = await resolve_request_selector(
            client,
            request_id=args.request_id,
            latest=args.latest,
            channel_id=args.channel_id,
        )
        if args.command == "follow":
            snapshot = await wait_for_request(
                client,
                request_id,
                timeout_seconds=args.timeout,
                poll_interval_seconds=args.poll_interval,
                progress_sink=emit_jsonl_event,
                stop_on_input_requested=True,
            )
        else:
            snapshot = await fetch_request_snapshot(client, request_id)
        if args.command == "transcript":
            result = build_transcript_export(snapshot)
            output_path = args.output or default_transcript_export_path(request_id)
            written = write_transcript_export(output_path, result)
            result["export_path"] = str(written)
            result["retention"] = record_transcript_export(written, request_id)
        elif args.command == "snapshot":
            capture = build_request_snapshot_export(snapshot)
            output_path = args.output or default_request_snapshot_export_path(request_id)
            written = write_transcript_export(output_path, capture)
            result = {
                "schema": capture["schema"],
                "chat_channel_id": capture["chat_channel_id"],
                "chat_request_id": capture["chat_request_id"],
                "capture_state": capture["capture_state"],
                "export_path": str(written),
                "retention": record_transcript_export(
                    written, request_id, artifact_type="native-chat-request-snapshot"
                ),
            }
        else:
            result = request_snapshot_result(snapshot)
            if args.output_mode == "eval":
                result = evaluator_result_view(result)
    elif args.command == "canary":
        result = await run_native_chat_turn(
            client,
            args.prompt,
            timeout_seconds=args.timeout,
            poll_interval_seconds=args.poll_interval,
            channel_name=args.channel_name,
            api_token_id=args.api_token_id,
            metadata=canary_ai_metadata(max_steps=args.max_steps, session_mode=args.session_mode),
            use_prepared_channel=False,
            progress_sink=emit_jsonl_event,
            stop_on_input_requested=True,
        )
        if args.manifest_path:
            # A canary's evidence must survive a reboot in the durable private
            # history, not live only in /tmp or an ad-hoc directory. Deliberately NOT gated on
            # --runtime-dbs-archived: that gate exists for clean-solve demo provenance, and a
            # bounded canary makes no clean-solve claim, so requiring it would block the very
            # evidence this criterion asks for.
            written = write_canary_manifest(
                args.manifest_path,
                result,
                prompt=args.prompt,
                max_steps=args.max_steps,
                case_id=args.case_id,
            )
            result["manifest_path"] = str(written)
            result["retention"] = record_canary_manifest(
                written, int(result.get("chat_request_id") or 0)
            )
    elif args.command == "approve-pending":
        result = await approve_pending_input_card(client, args.request_id)
    elif args.command == "reject-pending":
        result = await reject_pending_input_card(
            client, args.request_id, response=args.response
        )
    elif args.command == "select-pending":
        result = await select_pending_input_card(client, args.request_id, args.choice)
    else:
        # `run` drives an Auto channel with autonomous_solve=true — SKILL.md: "The existing `run`
        # command remains Auto and autonomous by default." Invoked as a "read-only probe" with a
        # prompt saying "do not task any callback", it still executes a full autonomous solve
        # against the live range. Prose warnings in SKILL.md and AGENTS.md do not stop that; this
        # refusal is the deterministic version.
        if not getattr(args, "autonomous", False):
            print(json.dumps({
                "error": "refused",
                "reason": (
                    "`run` executes a FULL AUTONOMOUS offensive solve against the live range. "
                    "Re-run with --autonomous to acknowledge, or use `canary` for a supervised "
                    "probe that stops at the first approval card."
                ),
                "intended_alternative": (
                    "native_chat.py canary --prompt '<objective>' --max-steps 20"
                ),
            }, indent=2, sort_keys=True))
            return 2
        result = await run_native_chat_turn(
            client,
            args.prompt,
            timeout_seconds=args.timeout,
            poll_interval_seconds=args.poll_interval,
            channel_name=args.channel_name,
            api_token_id=args.api_token_id,
            use_prepared_channel=not args.new_channel,
            progress_sink=emit_jsonl_event,
            manifest_path=args.manifest_path,
            runtime_dbs_archived=args.runtime_dbs_archived,
            manifest_context={
                "run_status": args.run_status,
                "snapshot": args.snapshot,
                "artifact_paths": args.artifact_path,
            },
        )
        if args.output_mode == "eval":
            result = evaluator_result_view(result)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    if args.command == "inspect" and not result.get("ready"):
        return 1
    if (
        args.command == "canary"
        and result.get("halt_reason") != "operator_input_requested"
    ):
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default=DEFAULT_SERVER)
    parser.add_argument("--user", default=DEFAULT_USER)
    parser.add_argument("--password")
    parser.add_argument("--env-path")
    parser.add_argument("--api-token-id", type=int)
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect")
    inspect.add_argument(
        "--runtime-dbs-archived",
        "--operator-db-cleanup-confirmed",
        dest="runtime_dbs_archived",
        action="store_true",
    )
    ensure_token = sub.add_parser("ensure-token")
    ensure_token.add_argument("--name", default="Sage native chat")
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--channel-name", default=DEFAULT_PREPARED_CHANNEL_NAME)
    prepare.add_argument("--token-name", default="Sage native chat")
    prepare_supervised = sub.add_parser("prepare-supervised")
    prepare_supervised.add_argument("--channel-name", required=True)
    prepare_supervised.add_argument("--max-steps", type=int, default=12)
    prepare_supervised.add_argument(
        "--objective-led", action="store_true",
        help="Use the supervised controller for a continuing objective; each guarded move still requires approval.",
    )
    prepare_supervised.add_argument("--expect-provider", required=True)
    prepare_supervised.add_argument("--expect-model", required=True)
    prepare_supervised.add_argument("--expect-endpoint-sha256", required=True)
    demo_prepare = sub.add_parser("demo-prepare")
    demo_prepare.add_argument("--channel-name", default=DEFAULT_BHUSA_DEMO_CHANNEL_NAME)
    demo_prepare.add_argument("--token-name", default="Sage BHUSA demo")

    def add_request_selector(command_parser: argparse.ArgumentParser) -> None:
        selector = command_parser.add_mutually_exclusive_group(required=True)
        selector.add_argument("--request-id", type=int)
        selector.add_argument("--latest", action="store_true")
        command_parser.add_argument(
            "--channel-id",
            type=int,
            help="Limit --latest to one active Sage AI channel.",
        )

    status = sub.add_parser("status")
    add_request_selector(status)
    status.add_argument(
        "--output-mode", choices=("full", "eval"), default="full"
    )
    follow = sub.add_parser("follow")
    add_request_selector(follow)
    follow.add_argument("--timeout", type=int, default=1800)
    follow.add_argument("--poll-interval", type=float, default=5.0)
    follow.add_argument(
        "--output-mode", choices=("full", "eval"), default="full"
    )
    transcript = sub.add_parser("transcript")
    add_request_selector(transcript)
    transcript.add_argument("--output")
    request_snapshot = sub.add_parser("snapshot")
    add_request_selector(request_snapshot)
    request_snapshot.add_argument("--output")
    canary = sub.add_parser("canary")
    canary.add_argument("--prompt", required=True)
    canary.add_argument("--timeout", type=int, default=300)
    canary.add_argument("--poll-interval", type=float, default=2.0)
    canary.add_argument("--channel-name")
    canary.add_argument("--max-steps", type=int, default=20)
    canary.add_argument("--manifest-path",
                        help="durable manifest destination; allocate with sage-artifact-retention "
                             "so it lands under .sage_history/")
    canary.add_argument("--case-id",
                        help="frozen ConversationCase id this canary runs, recorded in the manifest")
    canary.add_argument("--session-mode", choices=("supervised", "conversation"), default="supervised",
                        help="the case's declared session_mode; conversation-mode cases (C01/C02) MUST run "
                             "as 'conversation' so the kernel resolves lane→authority.observe, not "
                             "supervised_action")
    approve_pending = sub.add_parser("approve-pending")
    approve_pending.add_argument("--request-id", type=int, required=True)

    select_pending = sub.add_parser("select-pending", help="pick one choice on a card that offers several")
    select_pending.add_argument("--request-id", type=int, required=True)
    select_pending.add_argument("--choice", required=True, help="the id of a choice on the pending card")

    reject_pending = sub.add_parser("reject-pending")
    reject_pending.add_argument("--request-id", type=int, required=True)
    reject_pending.add_argument(
        "--response",
        default=None,
        help=(
            "optional operator guidance recorded as the rejection message; omit for a BARE denial, "
            "which is the shape that produced the channel-57 re-proposal loop"
        ),
    )

    run = sub.add_parser("run")
    run.add_argument("--prompt", default=DEFAULT_OBJECTIVE)
    run.add_argument("--timeout", type=int, default=1800)
    run.add_argument("--poll-interval", type=float, default=5.0)
    run.add_argument("--channel-name")
    run.add_argument(
        "--output-mode",
        choices=("full", "eval"),
        default="full",
        help="Return full operator-visible messages (default) or only allowlisted evaluator evidence.",
    )
    run.add_argument(
        "--new-channel",
        action="store_true",
        help="Ignore an empty prepared Sage channel and create a new channel.",
    )
    run.add_argument(
        "--autonomous",
        action="store_true",
        help=(
            "REQUIRED acknowledgement. `run` drives an Auto, autonomous channel and will execute a "
            "full offensive solve against the live range. Without this flag the command refuses. "
            "For a supervised probe that stops at the first approval card, use `canary`."
        ),
    )
    run.add_argument("--manifest-path")
    run.add_argument(
        "--runtime-dbs-archived",
        "--operator-db-cleanup-confirmed",
        dest="runtime_dbs_archived",
        action="store_true",
    )
    run.add_argument("--artifact-path", action="append", default=[])
    run.add_argument("--run-status", choices=("clean", "resumed"), default="clean")
    run.add_argument("--snapshot")
    return parser


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(build_parser().parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
