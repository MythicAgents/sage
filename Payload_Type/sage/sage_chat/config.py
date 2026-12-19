"""Config/secret resolution for the native chat container.

Maps a Mythic ``ChatRequest`` onto the exact keyword arguments the existing
``ai.langgraph.model.Model`` constructor already expects — so ``Model.__init__`` is
reused unchanged. This module builds the ``config["configurable"]`` dict from chat
primitives.

Precedence: ``ChatRequest.Config`` (per-chat UI) → ``ChatSecretView``
(Mythic user secret) → container environment variable. The first non-empty wins.

Caveat: ``Config`` and ``APITokenID`` can change on *any* request, so callers
re-resolve these every turn and never cache them across turns.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from mythic_container.ChatBase import ChatConfigView, ChatRequest, ChatSecretView
from ai.langgraph.policy import POLICY_DEFAULT, resolve_policy_mode
from ai.langgraph.task_output import DEFAULT_TASK_OUTPUT_LIMIT, parse_task_output_limit


def _resolve(
    config: ChatConfigView,
    secrets: ChatSecretView,
    key: str,
    *,
    env_key: str | None = None,
    default: str = "",
) -> str:
    """First non-empty of: per-chat Config → user Secret → env var → default."""
    for view in (config, secrets):
        if view.has(key):
            val = view.text(key, "")
            if val:
                return val
    if env_key:
        env_val = os.environ.get(env_key)
        if env_val:
            return env_val
    return default


_TRUE = {"1", "true", "yes", "y", "on"}
_FALSE = {"0", "false", "no", "n", "off"}


def _resolve_bool(
    config: ChatConfigView,
    secrets: ChatSecretView,
    key: str,
    *,
    env_key: str | None = None,
    default: bool = False,
) -> bool:
    """Boolean twin of ``_resolve`` — same Config → Secret → env → default order, parsed truthy.

    Mirrors ``ChatValueReader.boolean`` truthy/falsy tokens, but resolves across all three layers
    instead of a single view. Unrecognized tokens fall back to ``default`` rather than raising.
    """
    raw = _resolve(config, secrets, key, env_key=env_key, default="").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


try:
    from ai.bloodhound_config import (
        BLOODHOUND_CREDENTIAL_KEYS as BLOODHOUND_ENV_KEYS,
        BLOODHOUND_OPERATOR_CONFIG_KEYS,
        BLOODHOUND_URL_KEY,
        BloodHoundURLError,
        parse_bloodhound_url,
    )
except ImportError:  # pragma: no cover
    from ..ai.bloodhound_config import (  # type: ignore
        BLOODHOUND_CREDENTIAL_KEYS as BLOODHOUND_ENV_KEYS,
        BLOODHOUND_OPERATOR_CONFIG_KEYS,
        BLOODHOUND_URL_KEY,
        BloodHoundURLError,
        parse_bloodhound_url,
    )

logger = logging.getLogger(__name__)


SAGE_LLM_KEY_MAP = MappingProxyType(
    {
        "provider": "provider",
        "model": "model",
        "api_endpoint": "API_ENDPOINT",
        "api_key": "API_KEY",
        "aws_access_key_id": "AWS_ACCESS_KEY_ID",
        "aws_secret_access_key": "AWS_SECRET_ACCESS_KEY",
        "aws_session_token": "AWS_SESSION_TOKEN",
        "region": "AWS_DEFAULT_REGION",
        "reasoning_effort": "SAGE_REASONING_EFFORT",
        "provider_retry_policy": "SAGE_PROVIDER_RETRY_POLICY",
        "openai_api": "SAGE_OPENAI_API",
        "openai_access_program": "SAGE_OPENAI_ACCESS_PROGRAM",
        "openai_safety_identifier": "SAGE_OPENAI_SAFETY_IDENTIFIER",
    }
)
# The OpenAI route settings that may change on an idle channel without starting a new conversation
# generation (see ``core_config_signature`` in the service). Model, provider, endpoint and key are not here.
OPENAI_ROUTE_FIELDS = ("openai_api", "openai_access_program", "openai_safety_identifier")
WATCHER_LLM_KEY_MAP = MappingProxyType(
    {
        "provider": "SAGE_WATCHER_PROVIDER",
        "model": "SAGE_WATCHER_MODEL",
        "api_endpoint": "SAGE_WATCHER_API_ENDPOINT",
        "api_key": "SAGE_WATCHER_API_KEY",
        "aws_access_key_id": "SAGE_WATCHER_AWS_ACCESS_KEY_ID",
        "aws_secret_access_key": "SAGE_WATCHER_AWS_SECRET_ACCESS_KEY",
        "aws_session_token": "SAGE_WATCHER_AWS_SESSION_TOKEN",
        "region": "SAGE_WATCHER_AWS_DEFAULT_REGION",
    }
)
WATCHER_OPTIONAL_USER_SECRETS = (
    WATCHER_LLM_KEY_MAP["api_endpoint"],
    WATCHER_LLM_KEY_MAP["api_key"],
    WATCHER_LLM_KEY_MAP["aws_access_key_id"],
    WATCHER_LLM_KEY_MAP["aws_secret_access_key"],
    WATCHER_LLM_KEY_MAP["aws_session_token"],
    WATCHER_LLM_KEY_MAP["region"],
)


@dataclass(frozen=True)
class ResolvedLLMProfile:
    """One active-process LLM configuration with redaction-safe source labels."""

    provider: str
    model: str
    api_endpoint: str = ""
    api_key: str = ""
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_session_token: str = ""
    region: str = ""
    sources: tuple[tuple[str, str], ...] = ()
    reasoning_effort: str = ""
    provider_retry_policy: str = ""
    openai_api: str = ""
    openai_access_program: str = ""
    openai_safety_identifier: str = ""

    def configurable(self) -> dict[str, str]:
        if self.provider == "bedrock":
            values = {
                "aws_access_key_id": self.aws_access_key_id,
                "aws_secret_access_key": self.aws_secret_access_key,
                "aws_session_token": self.aws_session_token,
                "region": self.region,
            }
        else:
            values = {
                "api_key": self.api_key,
                "base_url": self.api_endpoint,
                "reasoning_effort": self.reasoning_effort,
                "provider_retry_policy": self.provider_retry_policy,
                "openai_api": self.openai_api,
                "openai_access_program": self.openai_access_program,
                "openai_safety_identifier": self.openai_safety_identifier,
            }
        return {key: value for key, value in values.items() if value}

    def openai_route(self) -> Any:
        from ai.openai_api import validate_route

        return validate_route(
            provider=self.provider,
            model=self.model,
            api=self.openai_api,
            access_program=self.openai_access_program,
            safety_identifier=self.openai_safety_identifier,
            endpoint=self.api_endpoint,
        )

    def init_chat_model_kwargs(self) -> dict[str, str]:
        from ai.openai_api import adapter_provider

        return {
            "model_provider": adapter_provider(self.provider),
            "model": self.model,
            **self.configurable(),
        }

    def source_for(self, logical_field: str) -> str:
        return dict(self.sources).get(logical_field, "default")


def _nonblank(value: Any) -> str:
    text = value if isinstance(value, str) else str(value or "")
    return text if text.strip() else ""


def _normalized_llm_profile(
    values: Mapping[str, str],
    sources: list[tuple[str, str]],
    *,
    validate_reasoning_effort: bool = True,
) -> ResolvedLLMProfile:
    normalized = dict(values)
    normalized["provider"] = normalized["provider"].strip().casefold() or "openai"
    normalized["model"] = normalized["model"].strip()
    normalized["api_endpoint"] = normalized["api_endpoint"].strip()
    from ai.openai_api import is_family

    effort = normalized.get("reasoning_effort", "").strip()
    if validate_reasoning_effort:
        if effort and effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}:
            raise ValueError("SAGE_REASONING_EFFORT must be one of none, minimal, low, medium, high, xhigh, max")
        if effort and not is_family(normalized["provider"]):
            raise ValueError(
                "SAGE_REASONING_EFFORT requires the OpenAI, LiteLLM Gateway or Custom (OpenAI-compatible) model "
                "provider"
            )
    normalized["reasoning_effort"] = effort
    retry_policy = normalized.get("provider_retry_policy", "").strip()
    if retry_policy and retry_policy != "off":
        from ai.provider_retry import parse_policy
        parse_policy(retry_policy)
        if not is_family(normalized["provider"]):
            raise ValueError(
                "SAGE_PROVIDER_RETRY_POLICY requires the OpenAI, LiteLLM Gateway or Custom (OpenAI-compatible) "
                "model provider"
            )
    normalized["provider_retry_policy"] = retry_policy
    for field in OPENAI_ROUTE_FIELDS:
        normalized[field] = str(normalized.get(field, "") or "").strip()
    if validate_reasoning_effort:
        # The environment-only projection skips this: a per-chat value may still complete it.
        from ai.openai_api import validate_route

        validate_route(
            provider=normalized["provider"],
            model=normalized["model"],
            api=normalized["openai_api"],
            access_program=normalized["openai_access_program"],
            safety_identifier=normalized["openai_safety_identifier"],
            endpoint=normalized["api_endpoint"],
        )
    return ResolvedLLMProfile(**normalized, sources=tuple(sources))


def resolve_environment_llm_profile(
    environ: Mapping[str, str] | None = None,
    *,
    key_map: Mapping[str, str] = SAGE_LLM_KEY_MAP,
    validate_reasoning_effort: bool = True,
) -> ResolvedLLMProfile:
    """Resolve the process-only projection used by shipping and evaluation paths.

    This is the canonical environment boundary.  ``resolve_llm_profile`` layers Mythic's
    per-request Config and Secret values over this exact projection; headless evaluators import
    it directly instead of maintaining another endpoint/key namespace.
    """
    source = os.environ if environ is None else environ
    resolved: dict[str, str] = {}
    sources: list[tuple[str, str]] = []
    for logical_field, env_key in key_map.items():
        value = _nonblank(source.get(env_key, ""))
        if value:
            resolved[logical_field] = value
            sources.append((logical_field, "environment"))
        else:
            resolved[logical_field] = "openai" if logical_field == "provider" else ""
            sources.append((logical_field, "default"))
    return _normalized_llm_profile(
        resolved, sources, validate_reasoning_effort=validate_reasoning_effort
    )


def _resolve_with_source(
    config: ChatConfigView,
    secrets: ChatSecretView,
    key: str,
    *,
    env_key: str,
    default: str = "",
    allow_secret: bool = True,
    include_secrets: bool = True,
) -> tuple[str, str]:
    if config.has(key):
        value = _nonblank(config.text(key, ""))
        if value:
            return value, "ui-config"
    if include_secrets and allow_secret and secrets.has(key):
        value = _nonblank(secrets.text(key, ""))
        if value:
            return value, "user-secret"
    value = _nonblank(os.environ.get(env_key, ""))
    if value:
        return value, "environment"
    return default, "default"


def resolve_llm_profile(
    request: ChatRequest,
    *,
    key_map: MappingProxyType[str, str] | dict[str, str] = SAGE_LLM_KEY_MAP,
    include_secrets: bool = True,
    provider_model_secrets: bool = True,
) -> ResolvedLLMProfile:
    """Resolve either role through one first-non-empty algorithm and field projection."""
    config = ChatConfigView.from_request(request)
    secrets = ChatSecretView.from_request(request)
    environment_profile = resolve_environment_llm_profile(
        key_map=key_map, validate_reasoning_effort=False
    )
    resolved: dict[str, str] = {}
    sources: list[tuple[str, str]] = []
    for logical_field, key in key_map.items():
        value, source = _resolve_with_source(
            config,
            secrets,
            key,
            env_key="",
            default=getattr(environment_profile, logical_field),
            allow_secret=(provider_model_secrets or logical_field not in {"provider", "model"}),
            include_secrets=include_secrets,
        )
        if source == "default":
            source = environment_profile.source_for(logical_field)
        resolved[logical_field] = value
        sources.append((logical_field, source))
    return _normalized_llm_profile(resolved, sources)


def resolve_watcher_llm_profile(
    request: ChatRequest,
    *,
    include_secrets: bool = True,
) -> ResolvedLLMProfile:
    return resolve_llm_profile(
        request,
        key_map=WATCHER_LLM_KEY_MAP,
        include_secrets=include_secrets,
        provider_model_secrets=False,
    )


def init_chat_model_from_profile(profile: ResolvedLLMProfile) -> Any:
    """Construct either role's base model from the shared normalized field projection."""
    if not profile.model:
        raise ValueError("model is not configured")
    from langchain.chat_models import init_chat_model

    kwargs = profile.init_chat_model_kwargs()
    for field in OPENAI_ROUTE_FIELDS:
        kwargs.pop(field, None)
    from ai.openai_api import adapter_options, install_choice_fold, is_family

    if is_family(profile.provider):
        kwargs.update(adapter_options(profile.openai_route()))
        install_choice_fold()
    if profile.provider == "bedrock":
        missing = tuple(
            field
            for field in (
                "aws_access_key_id",
                "aws_secret_access_key",
                "aws_session_token",
            )
            if not kwargs.get(field)
        )
        if missing:
            raise ValueError(
                "Bedrock model configuration is missing: " + ", ".join(missing)
            )
        kwargs.setdefault("region", "us-east-1")
    from ai.langgraph.operator_error import with_provider_error_log

    return with_provider_error_log(init_chat_model(**kwargs))


def build_bloodhound_env(request: ChatRequest) -> dict[str, str]:
    """Resolve BloodHound MCP credentials through the standard Config → Secret → env chain.

    These are forwarded into the MCP server subprocess rather than read by Sage itself. The
    forwarding is not optional plumbing: the MCP stdio client inherits only a safe subset of the
    parent environment (``HOME``/``LOGNAME``/``PATH``/``SHELL``/``TERM``/``USER`` on POSIX — see
    ``mcp.client.stdio.DEFAULT_INHERITED_ENV_VARS``), so a ``BLOODHOUND_*`` variable set on the Sage
    container never reaches the server on its own. The SDK merges what we pass over that safe set
    (``stdio/__init__.py``: ``{**get_default_environment(), **server.env}``), so supplying a partial
    dict adds to the defaults instead of replacing them.

    Only non-empty values are returned, so an unset key stays unset in the subprocess and the MCP
    server falls back to its own directory ``.env`` — which is what keeps the file-based workflow
    working unchanged for operators who prefer it.
    """
    config = ChatConfigView.from_request(request)
    secrets = ChatSecretView.from_request(request)
    resolved: dict[str, str] = {}

    # The operator configures ONE address, `BLOODHOUND_URL`, and it is expanded here — at the
    # subprocess-env boundary and nowhere else — into the three keys the MCP server actually reads.
    # Parsing at the edge means nothing downstream learns about the new shape: the allowlist, the
    # canonical-config guard and the server all keep seeing exactly what they saw before.
    url = _resolve(config, secrets, BLOODHOUND_URL_KEY, env_key=BLOODHOUND_URL_KEY, default="")
    if url:
        try:
            resolved.update(parse_bloodhound_url(url))
        except BloodHoundURLError as exc:
            # Deliberately not swallowed into an empty dict: an unparseable URL is a configuration
            # error the operator can fix in seconds, and dropping it here would surface later as
            # "credentials are unset", which sends them looking for the wrong thing entirely.
            logger.warning(f"{BLOODHOUND_URL_KEY} could not be used: {exc}")

    for key in (k for k in BLOODHOUND_OPERATOR_CONFIG_KEYS if k != BLOODHOUND_URL_KEY):
        value = _resolve(config, secrets, key, env_key=key, default="")
        if value:
            resolved[key] = value
    return resolved


def legacy_autonomous_solve_requested(request: ChatRequest) -> bool:
    """Whether the retired Autonomous Solve setting resolves on (config, secret, env), in a mode it acted in.

    Read only by the one-time migration to a channel goal. The setting is no longer declared: Mythic's settings
    dialog drops it on the next save, so a channel keeps its behaviour only through the migrated goal entry.
    Conversation never acted on it, so it never migrates.
    """
    config = ChatConfigView.from_request(request)
    secrets = ChatSecretView.from_request(request)
    mode = _resolve(config, secrets, "mode", env_key="mode", default="conversation").lower()
    if mode not in ("supervised", "auto"):
        return False
    return _resolve_bool(config, secrets, "autonomous_solve", env_key="autonomous_solve", default=False)


def build_model_kwargs(request: ChatRequest) -> dict[str, Any]:
    """Produce the kwargs for ``Model(**kwargs)`` from a ``ChatRequest``.

    A chat request has no task, so ``task_id``/``agent_task_id`` are neutral placeholders
    (0 / "") — the streaming egress is redirected through ``response_emitter`` and the
    checkpointer thread key through ``_thread_id_override``, so neither placeholder is used
    for I/O. ``operation_id`` is threaded explicitly.
    """
    config = ChatConfigView.from_request(request)
    secrets = ChatSecretView.from_request(request)
    llm_profile = resolve_llm_profile(request)

    # A local-test env may supply provider/model under those
    # exact lowercase keys plus API_ENDPOINT/API_KEY — resolve under the same names the legacy
    # get_secret path used so the local loopback endpoint keeps working with no ChatRequest.
    provider = llm_profile.provider
    model = llm_profile.model
    system_prompt = _resolve(config, secrets, "system_prompt", env_key="system_prompt", default="")

    mode = _resolve(config, secrets, "mode", env_key="mode", default="conversation").lower()
    if mode not in ("conversation", "supervised", "auto"):
        mode = "conversation"
    # Mode answers authority only. When a request stops comes from the channel goal (`/goal`), per request.
    policy_mode_requested = _resolve(
        config,
        secrets,
        "policy_mode",
        env_key="SAGE_POLICY_MODE",
        default="",
    )
    policy_mode, policy_mode_resolution = resolve_policy_mode(
        policy_mode_requested,
        default=POLICY_DEFAULT,
    )
    eval_force_capability_prefix_json = _resolve(
        config,
        secrets,
        "SAGE_EVAL_FORCE_CAPABILITY_PREFIX_JSON",
        env_key="SAGE_EVAL_FORCE_CAPABILITY_PREFIX_JSON",
        default="",
    ) or None
    eval_arm_deadline_epoch_raw = _resolve(
        config,
        secrets,
        "SAGE_EVAL_ARM_DEADLINE_EPOCH",
        env_key="SAGE_EVAL_ARM_DEADLINE_EPOCH",
        default="",
    )
    try:
        eval_arm_deadline_epoch = float(eval_arm_deadline_epoch_raw) if eval_arm_deadline_epoch_raw else None
    except (TypeError, ValueError):
        eval_arm_deadline_epoch = None

    max_steps_raw = _resolve(config, secrets, "max_steps", env_key="max_steps", default="")
    try:
        max_steps = int(max_steps_raw) if max_steps_raw else 200
    except (TypeError, ValueError):
        max_steps = 200

    configurable: dict[str, Any] = llm_profile.configurable()
    task_output_limit = parse_task_output_limit(
        config.text("task_output_limit", str(DEFAULT_TASK_OUTPUT_LIMIT))
        or str(DEFAULT_TASK_OUTPUT_LIMIT)
    )

    return {
        "provider": provider,
        "model": model,
        "system_prompt": system_prompt,
        "config": {"configurable": configurable},
        "task_id": 0,
        "agent_task_id": "",
        "mode": mode,
        "policy_mode": policy_mode,
        "policy_mode_requested": policy_mode_requested,
        "policy_mode_resolution": policy_mode_resolution,
        "eval_force_capability_prefix_json": eval_force_capability_prefix_json,
        "eval_arm_deadline_epoch": eval_arm_deadline_epoch,
        "max_steps": max_steps,
        **({"task_output_limit": task_output_limit} if task_output_limit != DEFAULT_TASK_OUTPUT_LIMIT else {}),
        "operation_id": request.OperationID,
        # Chat auth context: MythicTools mints a channel-scoped bot token from these.
        "channel_id": request.ChannelID,
        "apitoken_id": request.APITokenID,
    }
