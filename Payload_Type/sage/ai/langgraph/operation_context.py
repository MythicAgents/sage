"""Resolve Mythic operation identity for the Engagement State Ledger binding.

A native-chat session binds its ledger from its own explicit operation id (`resolve_operation_by_id`) plus Mythic's
own operation UUID, verified by `sage_chat.operation_lifetime`. The canonical engagement key is
`<SanitizedName>_<id>_<uuid>`; `engagement_store` keeps the first key it saw for a ledger.

`resolve_operation` (single visible operation, else newest callback) remains only for read scopes such as the
credential store; it is never used to bind a ledger. All functions fail soft (None) and import the `mythic`
library lazily so the module imports in unit tests without a Mythic install.
"""

from __future__ import annotations

import re

_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9._-]")

# A callback carries operation_id + operation{id name}; all of a Sage operator's callbacks share one
# operation, so the newest callback is an unambiguous source. The mythic lib requires NAMED queries.
_OP_FROM_CALLBACK = (
    "query SageOpFromCallback { "
    "callback(limit: 1, order_by: {id: desc}) { operation_id operation { id name } } }"
)
_OP_LIST = "query SageOpList { operation(where: {complete: {_eq: false}}) { id name } }"
_OP_BY_ID = "query SageOperationById($op: Int!) { operation_by_pk(id: $op) { id name } }"

def _sanitize(value: str) -> str:
    return _FILENAME_SAFE.sub("_", (value or "").strip())


def operation_key(op_name: str, op_id) -> str:
    """The ledger/engagement key for an operation: `<SanitizedName>_<id>` (e.g. `Operation_Chimera_1`).
    `engagement_ledger.ledger_path` turns this into `state_<key>.json`.
    """
    name = _sanitize(op_name) or "operation"
    return f"{name}_{op_id}"


def _as_op(op_id, op_name) -> tuple[int, str] | None:
    """Coerce a raw (id, name) to (int, str), or None if the id isn't a usable int. Coercing in ONE place
    keeps the agent path (GraphQL int) and the `state` path (taskData int/str) producing identical keys.
    """
    if op_id is None:
        return None
    try:
        return int(op_id), str(op_name or "operation")
    except (TypeError, ValueError):
        return None


async def resolve_operation(client) -> tuple[int, str] | None:
    """Return `(operation_id, operation_name)` for the current Mythic operation, or None if unresolvable.

    Resolution order (correctness over recency): the single non-complete operation visible to the token —
    a Sage payload's token is scoped to exactly its operation, and this works with ZERO callbacks — then,
    only if that is ambiguous (0 or >1 visible ops, e.g. an admin token), anchor on the most recent
    callback's operation. Anchoring on a *global* newest callback alone could misfile under a different
    operation in a shared Mythic, so it is the fallback, not the primary. Never raises.
    """
    if client is None:
        return None
    try:
        from mythic import mythic
    except Exception:
        return None

    ops: list = []
    try:
        resp = await mythic.execute_custom_query(client, _OP_LIST)
        ops = (resp or {}).get("operation") or []
    except Exception:
        ops = []
    if len(ops) == 1:
        resolved = _as_op(ops[0].get("id"), ops[0].get("name"))
        if resolved:
            return resolved

    # Ambiguous (0 or >1 visible operations): tie to recent activity via a callback's own operation.
    try:
        resp = await mythic.execute_custom_query(client, _OP_FROM_CALLBACK)
        callbacks = (resp or {}).get("callback") or []
        if callbacks:
            op = callbacks[0].get("operation") or {}
            resolved = _as_op(op.get("id") if op.get("id") is not None else callbacks[0].get("operation_id"),
                              op.get("name"))
            if resolved:
                return resolved
    except Exception:
        pass

    # Last resort: if multiple ops were visible but no callback anchored us, take the first listed.
    if ops:
        return _as_op(ops[0].get("id"), ops[0].get("name"))
    return None


async def resolve_operation_by_id(client, op_id) -> tuple[int, str] | None:
    """Return ``(operation_id, operation_name)`` for an explicit operation id, or None if unreadable.

    Native-chat sessions know their operation; this never substitutes another operation's callback or the first
    of several visible operations. Never raises.
    """
    if client is None:
        return None
    try:
        from mythic import mythic
    except Exception:
        return None
    try:
        resp = await mythic.execute_custom_query(client, _OP_BY_ID, variables={"op": int(op_id)})
        row = (resp or {}).get("operation_by_pk") or {}
    except Exception:
        return None
    resolved = _as_op(row.get("id"), row.get("name")) if isinstance(row, dict) else None
    if resolved is None or resolved[0] != int(op_id):
        return None
    return resolved
