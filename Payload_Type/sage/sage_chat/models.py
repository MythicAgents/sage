"""``ChatModelDefinition`` list exposed by the Sage chat container.

Mirrors the legacy ``ChatArguments`` (``container/agent_functions/chat.py``) as typed,
operator-facing chat config: provider/model/mode/max_steps/system_prompt move from CLI args to
UI fields. A single ``Sage`` model carries a ``mode`` Choice
(supervised/auto) rather than shipping two near-identical models.
"""

from __future__ import annotations

from mythic_container.ChatBase import (
    ChatModelConfigurationOption,
    ChatModelConfigurationOptionChoice,
    ChatModelConfigurationOptionType as OptType,
    ChatModelDefinition,
    ChatModelMetadata,
)

from .config import WATCHER_OPTIONAL_USER_SECRETS
from .slash import SAGE_SLASH_COMMANDS, WATCHER_SLASH_COMMANDS

# Backward-compatible ordinary-Sage export used by assembled command tests and external callers.
# The Watcher role has its own explicit inventory below; this alias must never become a union.
SLASH_COMMANDS = SAGE_SLASH_COMMANDS

# Declarative: the channel bot-token scopes a fully working Sage uses. Mythic stores this list but does
# not enforce or read it; it tells the operator what to grant. Mythic itself requires `apitoken.write`
# and `chat-ai.write` on any AI channel token, and Sage's per-session token inherits the channel token's
# scopes. Each `.write` also grants its `.read`. The `whoami` scope preflight disables guarded tools whose
# scope isn't granted, so a narrower token still runs with those tools off.
_CHANNEL_TOKEN_SCOPES = [
    "chat-ai.write",
    "apitoken.write",
    "callback.read",
    "response.read",
    "operation.read",
    "operator.read",
    "task.write",
    "file.write",
    "payload.write",
    "credential.write",
    "eventlog.write",
]
_WATCHER_CHANNEL_TOKEN_SCOPES = ["chat-ai.write", "apitoken.write"]

# Near-parity with the legacy PayloadType `ChatArguments` (container/agent_functions/chat.py): the
# operator-facing options from "creating Sage" as an agent are restored here as chat config fields.
# Two deliberate omissions: the legacy `prompt` arg is the operator's per-turn message
# (ChatRequest.Prompt), not a config field; and `verbose` is dropped entirely — the collapsible tool
# cards ARE the detailed view now, so the chat container always runs at full detail with no toggle.
# `system_prompt` is a chat-era addition kept alongside.
# Each field resolves Config → Secret → env → default in config.py, so the sensitive fields below
# (API_KEY / API_ENDPOINT / AWS quad) can be filled here OR left blank to fall back to a user secret /
# container env — they are ALSO declared as OptionalUserSecrets on the model metadata.
_CONFIG_OPTIONS = [
    ChatModelConfigurationOption(
        Name="provider",
        DisplayName="Provider",
        DisplayAsChip=True,
        Type=OptType.Choice,
        Description=(
            "The model provider. OpenAI calls OpenAI's API (API Endpoint optional). LiteLLM Gateway calls your "
            "LiteLLM gateway: put the gateway URL in API Endpoint, the gateway key in API Key and the gateway's model "
            "alias in Model. Custom (OpenAI-compatible) calls any other OpenAI-compatible server the same way. "
            "Both need API Endpoint. AWS Bedrock uses the AWS values below; Anthropic and Ollama use API Key and API "
            "Endpoint. Changing the provider starts a new chat."
        ),
        Required=False,
        DefaultValue="openai",
        Choices=[
            ChatModelConfigurationOptionChoice(Label="OpenAI", Value="openai"),
            ChatModelConfigurationOptionChoice(Label="LiteLLM Gateway", Value="litellm"),
            ChatModelConfigurationOptionChoice(Label="Custom (OpenAI-compatible)", Value="openai_compatible"),
            ChatModelConfigurationOptionChoice(Label="AWS Bedrock", Value="bedrock"),
            ChatModelConfigurationOptionChoice(Label="Anthropic", Value="anthropic"),
            ChatModelConfigurationOptionChoice(Label="Ollama", Value="ollama"),
        ],
    ),
    ChatModelConfigurationOption(
        Name="model",
        DisplayName="Model",
        Type=OptType.String,
        Description=(
            "The model to use for inference from the selected provider, e.g. gpt-5.5-cyber-preview or "
            "claude-sonnet-5; for LiteLLM Gateway, the gateway's model alias. Changing it (or running "
            "/model <name>) continues this chat with the new model."
        ),
        Required=False,
    ),
    ChatModelConfigurationOption(
        Name="SAGE_OPENAI_API",
        DisplayName="OpenAI API",
        Type=OptType.Choice,
        Description=(
            "Which OpenAI API this chat calls; applies to OpenAI, LiteLLM Gateway and Custom. Use configured "
            "default falls back to the SAGE_OPENAI_API user secret, then the container environment; with neither, "
            "OpenAI's own API (api.openai.com) uses Responses, and a gateway, a custom server or OpenAI pointed at "
            "any other endpoint uses Chat Completions. OpenAI's -cyber models (GPT-5.6 Cyber and later) need "
            "Responses. Not every gateway or server supports every Responses field."
        ),
        Required=False,
        DefaultValue="",
        Choices=[
            ChatModelConfigurationOptionChoice(Label="Use configured default", Value=""),
            ChatModelConfigurationOptionChoice(Label="Chat Completions", Value="chat_completions"),
            ChatModelConfigurationOptionChoice(Label="Responses", Value="responses"),
        ],
        HelpText=(
            "Resolution order: this field → the SAGE_OPENAI_API user secret → the container environment. "
            "API Endpoint stays the base URL (for example https://api.openai.com/v1); Sage adds /responses or "
            "/chat/completions itself."
        ),
    ),
    ChatModelConfigurationOption(
        Name="SAGE_OPENAI_ACCESS_PROGRAM",
        DisplayName="OpenAI Daybreak",
        Type=OptType.Choice,
        Description=(
            "OpenAI Daybreak access program for Responses requests; applies to OpenAI, LiteLLM Gateway and Custom. "
            "Off explicitly requests standard safeguards. Use configured default falls back to the "
            "SAGE_OPENAI_ACCESS_PROGRAM user secret, then the container environment; with neither, a Responses "
            "request carries Off, never a project's own default program. Any value, Off included, whether chosen "
            "here or inherited from the user secret or environment, requires the Responses API (OpenAI API = "
            "Responses, or Use configured default on OpenAI's own API). Blue or Red "
            "also needs an approved project; OpenAI's -cyber models use Red. Learn more: https://developers.openai.com/api/docs/guides/daybreak"
        ),
        Required=False,
        DefaultValue="",
        Choices=[
            ChatModelConfigurationOptionChoice(Label="Use configured default", Value=""),
            ChatModelConfigurationOptionChoice(Label="Off", Value="standard"),
            ChatModelConfigurationOptionChoice(Label="Blue", Value="daybreak_blue"),
            ChatModelConfigurationOptionChoice(Label="Red", Value="daybreak_red"),
        ],
        HelpText=(
            "Resolution order: this field → the SAGE_OPENAI_ACCESS_PROGRAM user secret → the container "
            "environment → Off (standard safeguards) on Responses. A value from any of these layers, Off included, "
            "requires OpenAI API = Responses; with none, nothing is sent on Chat Completions."
        ),
    ),
    ChatModelConfigurationOption(
        Name="SAGE_OPENAI_SAFETY_IDENTIFIER",
        DisplayName="OpenAI Safety Identifier",
        Type=OptType.String,
        Description=(
            "[OPTIONAL] A stable pseudonym for the person using this chat, sent to OpenAI as safety_identifier; "
            "applies to OpenAI, LiteLLM Gateway and Custom. Recommended, not required: with one, OpenAI can act on a single "
            "user instead of the whole organization. Learn more: https://developers.openai.com/api/docs/guides/safety-best-practices#implement-safety-identifiers"
        ),
        Required=False,
        HelpText=(
            "Use the same pseudonymous value for the same person every time, never a username or email "
            "address. Resolution order: this field → the SAGE_OPENAI_SAFETY_IDENTIFIER user secret → the "
            "container environment."
        ),
    ),
    ChatModelConfigurationOption(
        Name="SAGE_REASONING_EFFORT",
        DisplayName="Reasoning Effort",
        Type=OptType.Choice,
        Description=(
            "Optional; applies to OpenAI, LiteLLM Gateway and Custom. Use configured default falls back to the "
            "SAGE_REASONING_EFFORT user secret, then the container environment; with neither, Sage sends no "
            "effort and the provider's default for the model applies. A value chosen here, None included, is "
            "sent as chosen. Supported values depend on the model: some models reject None, and some accept "
            "function tools with reasoning only on the Responses API (OpenAI API = Responses, the default on "
            "OpenAI's own API). Changing it continues this chat."
        ),
        Required=False,
        DefaultValue="",
        Choices=[
            ChatModelConfigurationOptionChoice(Label="Use configured default", Value=""),
            ChatModelConfigurationOptionChoice(Label="None", Value="none"),
            ChatModelConfigurationOptionChoice(Label="Minimal", Value="minimal"),
            ChatModelConfigurationOptionChoice(Label="Low", Value="low"),
            ChatModelConfigurationOptionChoice(Label="Medium", Value="medium"),
            ChatModelConfigurationOptionChoice(Label="High", Value="high"),
            ChatModelConfigurationOptionChoice(Label="Extra high", Value="xhigh"),
            ChatModelConfigurationOptionChoice(Label="Maximum", Value="max"),
        ],
        HelpText=(
            "Resolution order: this field → the SAGE_REASONING_EFFORT user secret → the container environment → "
            "not sent (the provider's default for the model)."
        ),
    ),
    ChatModelConfigurationOption(
        Name="SAGE_PROVIDER_RETRY_POLICY",
        DisplayName="Provider Retry Policy",
        Type=OptType.Choice,
        Description="Optional retry preset for OpenAI, LiteLLM Gateway and Custom. Blank uses SAGE_PROVIDER_RETRY_POLICY from the environment if set. Off uses the provider SDK defaults. Transient v1 retries confirmed temporary 429 and 503 responses with bounded waits.",
        Required=False,
        DefaultValue="",
        Choices=[
            ChatModelConfigurationOptionChoice(Label="Use environment/default", Value=""),
            ChatModelConfigurationOptionChoice(Label="Provider SDK default", Value="off"),
            ChatModelConfigurationOptionChoice(Label="Transient v1", Value="transient-v1"),
        ],
    ),
    ChatModelConfigurationOption(
        Name="mode",
        DisplayName="Mode",
        Type=OptType.Choice,
        Description=(
            "Whether actions need approval. Conversation is read-only and runs no external actions. Supervised "
            "runs each guarded action only after you approve it. Autonomous runs actions without approval and "
            "pursues its prompt as the objective. A channel goal, set with /goal, decides when a request stops."
        ),
        Required=False,
        DefaultValue="conversation",
        Choices=[
            ChatModelConfigurationOptionChoice(Label="Conversation", Value="conversation"),
            ChatModelConfigurationOptionChoice(Label="Supervised", Value="supervised"),
            ChatModelConfigurationOptionChoice(Label="Autonomous", Value="auto"),
        ],
    ),
    ChatModelConfigurationOption(
        Name="policy_mode",
        DisplayName="Policy",
        Type=OptType.Choice,
        Description=(
            "Hybrid is the default and has the model select from the complete deterministic admissible frontier "
            "at real branches or after supervised Respond guidance. Symbolic keeps deterministic "
            "first-admissible selection and cannot interpret Respond guidance. LLM calls the model "
            "on every nonempty frontier."
        ),
        Required=False,
        DefaultValue="hybrid",
        Choices=[
            ChatModelConfigurationOptionChoice(Label="LLM", Value="llm"),
            ChatModelConfigurationOptionChoice(Label="Hybrid", Value="hybrid"),
            ChatModelConfigurationOptionChoice(Label="Symbolic Baseline", Value="symbolic"),
        ],
    ),
    ChatModelConfigurationOption(
        Name="task_output_limit",
        DisplayName="Task Output Limit",
        Type=OptType.Number,
        Description=(
            "Characters per task for explicitly read Mythic output and its handoff. With -1, "
            "the handoff defaults to 4,096 in Conversation and Autonomous, or 24,000 in Supervised. "
            "Use 1–96,000 for a custom cutoff "
            "or 0 for full output with continuation pages for long results."
        ),
        Required=False,
        DefaultValue=-1,
    ),
    ChatModelConfigurationOption(
        Name="max_steps",
        DisplayName="Max Steps",
        DisplayAsChip=True,
        Type=OptType.Number,
        Description="Cap on model steps for each chat request; halts a runaway loop. 0 = unlimited.",
        Required=False,
        DefaultValue=200,
    ),
    ChatModelConfigurationOption(
        Name="system_prompt",
        DisplayName="System Prompt Override",
        Type=OptType.String,
        Description="Optional override for Sage's default operator-assistant system prompt.",
        Required=False,
        MinRows=4,
    ),
    ChatModelConfigurationOption(
        Name="API_ENDPOINT",
        DisplayName="API Endpoint",
        Type=OptType.String,
        Description=(
            "The base URL for the selected provider. Required for LiteLLM Gateway (the gateway URL) and Custom "
            "(the server URL); optional for OpenAI, where blank means https://api.openai.com/v1."
        ),
        Required=False,
        HelpText="Resolution order: this field → the API_ENDPOINT user secret → the container's API_ENDPOINT env var.",
    ),
    ChatModelConfigurationOption(
        Name="API_KEY",
        DisplayName="API Key",
        Type=OptType.String,
        Description=(
            "[OPTIONAL] The API key for the selected provider; for LiteLLM Gateway, the gateway key, not an "
            "upstream vendor key."
        ),
        Required=False,
        HelpText=(
            "Stored in plaintext channel config. To keep it hidden, leave this blank and set the API_KEY "
            "user secret instead. Resolution order: this field → API_KEY user secret → container API_KEY env var."
        ),
    ),
    ChatModelConfigurationOption(
        Name="AWS_ACCESS_KEY_ID",
        DisplayName="AWS_ACCESS_KEY_ID",
        Type=OptType.String,
        Description="[OPTIONAL] The AWS Access Key ID (AWS_ACCESS_KEY_ID) to use for Bedrock.",
        Required=False,
    ),
    ChatModelConfigurationOption(
        Name="AWS_SECRET_ACCESS_KEY",
        DisplayName="AWS_SECRET_ACCESS_KEY",
        Type=OptType.String,
        Description="[OPTIONAL] The AWS Secret Access Key (AWS_SECRET_ACCESS_KEY) to use for Bedrock.",
        Required=False,
    ),
    ChatModelConfigurationOption(
        Name="AWS_SESSION_TOKEN",
        DisplayName="AWS_SESSION_TOKEN",
        Type=OptType.String,
        Description="[OPTIONAL] The AWS Session Token (AWS_SESSION_TOKEN) to use for Bedrock.",
        Required=False,
    ),
    ChatModelConfigurationOption(
        Name="AWS_DEFAULT_REGION",
        DisplayName="AWS_DEFAULT_REGION",
        Type=OptType.String,
        Description="[OPTIONAL] The AWS Region (AWS_DEFAULT_REGION) to use for Bedrock.",
        Required=False,
    ),
    # BloodHound MCP connection. Forwarded into the MCP server subprocess, which is why they must be
    # resolved here rather than left to the container environment: the MCP stdio client passes the
    # subprocess only a fixed safe subset of Sage's env (HOME/LOGNAME/PATH/SHELL/TERM/USER), so a
    # BLOODHOUND_* variable set on the container never reaches the server by inheritance.
    # Leave every field blank to keep the server's own directory .env as the source of truth.
    ChatModelConfigurationOption(
        Name="BLOODHOUND_URL",
        DisplayName="BloodHound URL",
        Type=OptType.String,
        Description="[OPTIONAL] Where BloodHound CE is, as one address: http://host:port",
        Required=False,
        HelpText=(
            "One value covering scheme, host and port — for example http://localhost:8080 for a "
            "stock BloodHound CE. Replaces the old BLOODHOUND_DOMAIN, BLOODHOUND_PORT and "
            "BLOODHOUND_SCHEME fields; note that BLOODHOUND_DOMAIN was a HOSTNAME, never an Active "
            "Directory domain, which is why it is gone. Scheme defaults to http and the port to the "
            "scheme's default when omitted. Must be an address only: a path, query, fragment or "
            "embedded credentials are refused rather than trimmed, so pasting a browser URL like "
            "http://host:8080/ui/login tells you what to remove. Resolution order: this field → the "
            "BLOODHOUND_URL user secret → the container's BLOODHOUND_URL env var (which Sage's .env "
            "can set, editable from the Mythic UI). Leave blank to use the BloodHound MCP server's "
            "own .env."
        ),
    ),
    # Ghostwriter report drafting (/report ghostwriter). The operator's own API token is a user secret only
    # (GHOSTWRITER_API_KEY), never a channel option, so it stays out of plaintext channel config.
    ChatModelConfigurationOption(
        Name="GHOSTWRITER_URL",
        DisplayName="Ghostwriter URL",
        Type=OptType.String,
        Description=(
            "[OPTIONAL] Ghostwriter's https address, e.g. https://ghostwriter.example, for /report ghostwriter. "
            "Your own Ghostwriter API token goes in Mythic under Settings, My Settings, Secrets, as "
            "GHOSTWRITER_API_KEY."
        ),
        Required=False,
    ),
    ChatModelConfigurationOption(
        Name="GHOSTWRITER_REPORT_ID",
        DisplayName="Ghostwriter Report ID",
        Type=OptType.String,
        Description="[OPTIONAL] The number of the Ghostwriter report that /report ghostwriter drafts findings into.",
        Required=False,
    ),
    ChatModelConfigurationOption(
        Name="BLOODHOUND_TOKEN_ID",
        DisplayName="BloodHound Token ID",
        Type=OptType.String,
        Description="[OPTIONAL] BloodHound CE API token ID.",
        Required=False,
        HelpText=(
            "Stored in plaintext channel config. To keep it hidden, leave this blank and set the "
            "BLOODHOUND_TOKEN_ID user secret instead."
        ),
    ),
    ChatModelConfigurationOption(
        Name="BLOODHOUND_TOKEN_KEY",
        DisplayName="BloodHound Token Key",
        Type=OptType.String,
        Description="[OPTIONAL] BloodHound CE API token key.",
        Required=False,
        HelpText=(
            "Stored in plaintext channel config. To keep it hidden, leave this blank and set the "
            "BLOODHOUND_TOKEN_KEY user secret instead."
        ),
    ),
]

_WATCHER_CONFIG_OPTIONS = [
    ChatModelConfigurationOption(
        Name="SAGE_WATCHER_PROVIDER",
        DisplayName="Provider",
        DisplayAsChip=True,
        Type=OptType.Choice,
        Description="The provider used only by the operation-wide Sage Watcher.",
        Required=False,
        DefaultValue="openai",
        Choices=[
            ChatModelConfigurationOptionChoice(Label="OpenAI", Value="openai"),
            ChatModelConfigurationOptionChoice(Label="LiteLLM Gateway", Value="litellm"),
            ChatModelConfigurationOptionChoice(Label="Custom (OpenAI-compatible)", Value="openai_compatible"),
            ChatModelConfigurationOptionChoice(Label="AWS Bedrock", Value="bedrock"),
            ChatModelConfigurationOptionChoice(Label="Anthropic", Value="anthropic"),
            ChatModelConfigurationOptionChoice(Label="Ollama", Value="ollama"),
        ],
    ),
    ChatModelConfigurationOption(
        Name="SAGE_WATCHER_MODEL",
        DisplayName="Model",
        DisplayAsChip=True,
        Type=OptType.String,
        Description="The model used only by the Sage Watcher inference route.",
        Required=False,
    ),
    ChatModelConfigurationOption(
        Name="SAGE_WATCHER_API_ENDPOINT",
        DisplayName="API Endpoint",
        Type=OptType.String,
        Description=(
            "The base URL used only by Sage Watcher. Required for LiteLLM Gateway and Custom (OpenAI-compatible); "
            "optional for OpenAI, where blank means https://api.openai.com/v1 and the Responses API."
        ),
        Required=False,
        HelpText=(
            "Resolution order: this field → SAGE_WATCHER_API_ENDPOINT user secret → "
            "the container's SAGE_WATCHER_API_ENDPOINT environment value."
        ),
    ),
    ChatModelConfigurationOption(
        Name="SAGE_WATCHER_API_KEY",
        DisplayName="API Key",
        Type=OptType.String,
        Description="[OPTIONAL] The API key used only by Sage Watcher.",
        Required=False,
        HelpText=(
            "Stored in plaintext channel config when entered here. To keep it hidden, leave this "
            "blank and set the SAGE_WATCHER_API_KEY user secret. Watcher never falls back to API_KEY."
        ),
    ),
    *[
        ChatModelConfigurationOption(
            Name=name,
            DisplayName=name,
            Type=OptType.String,
            Description=f"[OPTIONAL] Watcher-only Bedrock value {name}.",
            Required=False,
        )
        for name in (
            "SAGE_WATCHER_AWS_ACCESS_KEY_ID",
            "SAGE_WATCHER_AWS_SECRET_ACCESS_KEY",
            "SAGE_WATCHER_AWS_SESSION_TOKEN",
            "SAGE_WATCHER_AWS_DEFAULT_REGION",
        )
    ],
    ChatModelConfigurationOption(
        Name="SAGE_WATCHER_INTERVAL_SECONDS",
        DisplayName="Scan Interval Seconds",
        DisplayAsChip=True,
        Type=OptType.Number,
        Description="Background scan cadence. Accepted range: 5 through 86400 seconds.",
        Required=False,
        DefaultValue=300,
    ),
]

SAGE_MODELS = [
    ChatModelDefinition(
        Name="Sage",
        Description="Sage — AI red-team operator assistant fronting the LangGraph multi-agent runtime.",
        Metadata=ChatModelMetadata(
            Provider="litellm",
            ConfigurationOptions=_CONFIG_OPTIONS,
            # Nothing is a *required* secret: API_KEY/API_ENDPOINT/AWS are now first-class config options
            # (above), so requiring the secret too would force double-entry and fight the Config-first
            # resolution order. They stay declared as OPTIONAL secrets so the secret store remains a valid
            # fallback layer (Config → Secret → env → default) for operators who prefer to hide them.
            RequiredUserSecrets=[],
            OptionalUserSecrets=[
                "API_KEY",
                "API_ENDPOINT",
                "SAGE_OPENAI_API",
                "SAGE_OPENAI_ACCESS_PROGRAM",
                "SAGE_OPENAI_SAFETY_IDENTIFIER",
                "SAGE_REASONING_EFFORT",
                "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN",
                "AWS_DEFAULT_REGION",
                # BloodHound MCP credentials. Declared here as well as in ConfigurationOptions for the
                # same reason as API_KEY: the config field is convenient, the secret keeps the token
                # out of plaintext channel config, and the resolution order lets either win.
                "BLOODHOUND_URL",
                "BLOODHOUND_TOKEN_ID",
                "BLOODHOUND_TOKEN_KEY",
                "GHOSTWRITER_URL",
                "GHOSTWRITER_REPORT_ID",
                "GHOSTWRITER_API_KEY",
            ],
            RequiredChannelAPITokenScopes=_CHANNEL_TOKEN_SCOPES,
            SlashCommands=SAGE_SLASH_COMMANDS,
        ),
    ),
    ChatModelDefinition(
        Name="Sage Watcher",
        Description=(
            "Sage Watcher — locked operation-wide findings profile and explanation-only console. "
            "It cannot issue callback tasks or enter supervised/auto execution."
        ),
        Metadata=ChatModelMetadata(
            Provider="litellm",
            ConfigurationOptions=_WATCHER_CONFIG_OPTIONS,
            RequiredUserSecrets=[],
            OptionalUserSecrets=list(WATCHER_OPTIONAL_USER_SECRETS),
            RequiredChannelAPITokenScopes=_WATCHER_CHANNEL_TOKEN_SCOPES,
            SlashCommands=WATCHER_SLASH_COMMANDS,
        ),
    ),
]
