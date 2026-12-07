"""`/model`: show or change this chat's model through Mythic's own channel setting.

The chat's **Model** setting in Mythic stays the single source of the model: `/model <name>` writes that setting and
the next request carries it into the ordinary settings-change path, so the displayed and invoked model are the same
value. The write goes through the SDK's channel-settings RPC under the current request's auth context, so Mythic
decides it for the operator who sent the command (channel creator, global admin or operation lead), exactly as the
settings dialog does. Sage holds no operator credential and makes no role decision of its own. Mythic replaces the
stored ``config`` with the one sent and keeps every other stored key, so Sage sends the freshly read ``config`` with
only ``model`` changed.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from mythic import mythic

USAGE = (
    "Usage: `/model` shows this chat's model · `/model <name>` changes it, for example `/model gpt-5.6-sol`. "
    "The name is one value with no spaces (Bedrock ARNs and Ollama tags are fine)."
)
# One token: no whitespace or control characters. `:`, `/`, `.` and `@` are allowed.
_MODEL_VALUE = re.compile(r"[^\s\x00-\x1f\x7f]+")

CHANNEL_SETTINGS_QUERY = """
query SageChannelSettings($channel_id: Int!, $operation_id: Int!) {
  chat_channel(where: {id: {_eq: $channel_id}, operation_id: {_eq: $operation_id}}, limit: 2) {
    id
    ai_metadata
  }
}
"""


def parse_model_argument(argument: Any) -> tuple[str, str]:
    """``(value, error)``: an empty value with no error means "show the current model"."""
    text = str(argument or "").strip()
    if not text:
        return "", ""
    if not _MODEL_VALUE.fullmatch(text):
        return "", USAGE
    return text, ""


async def read_channel_config(client: Any, operation_id: int, channel_id: int) -> tuple[dict[str, Any], str]:
    """``(config, failure)``: the channel's stored ``config`` object, read fresh through the channel key's client."""
    result = await mythic.execute_custom_query(
        client, CHANNEL_SETTINGS_QUERY, {"channel_id": int(channel_id), "operation_id": int(operation_id)}
    )
    rows = (result or {}).get("chat_channel") or []
    if len(rows) != 1:
        return {}, "Mythic did not return exactly one row for this chat channel"
    metadata = rows[0].get("ai_metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return {}, "this chat channel's stored settings are not valid JSON"
    config = metadata.get("config") if isinstance(metadata, dict) else None
    return (copy.deepcopy(config) if isinstance(config, dict) else {}), ""


def _safe_reason(text: Any) -> str:
    return " ".join(str(text or "").split())[:300]


async def write_channel_model(chat: Any, request: Any, client: Any, value: str) -> str:
    """Set only ``config.model`` as the request's sender; ``""`` on success, else Mythic's reason.

    ``chat.update_channel_metadata`` must run inside this request's handler: the SDK attaches the request's
    auth-context header from its context, and Mythic authorizes the change for the sender in that header.
    """
    config, failure = await read_channel_config(client, int(request.OperationID), int(request.ChannelID))
    if failure:
        return failure
    response = await chat.update_channel_metadata(request, channel_config={**config, "model": value})
    if getattr(response, "Success", False) is True:
        return ""
    return _safe_reason(getattr(response, "Error", "")) or "Mythic did not confirm the change"
