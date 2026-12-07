#!/usr/bin/env python3
"""Native check: a chat's `/model <name>` is authorized as the operator who sent it, not as the channel key's owner.

Steps share one run file (JSON, mode 0600). ``readiness`` and ``verify`` only read. ``prepare``, ``run`` and
``cleanup`` are authorized live activity in the current operation: chat rows and API keys only, no inference and no
target task. Key values never reach the run file or the output.

  prepare --run-file F --authorized-by TEXT
      The fixture. One normal API key owned by the logged-in admin, with the scopes of the bot's channel key. Two
      unlocked Sage conversation channels created by the admin: X backed by the bot's channel key (every active Sage
      channel's layout), Y backed by the admin's new key. Each is seeded with a known model, a nested config sibling
      and an unknown top-level key.
  readiness --run-file F
      Sage's container is the intended deployment and matches the checkout; Sage declares /model; no chat request is
      open; the fixture's creator, key owners, roles, lock state and key scopes are as above.
  run --run-file F --authorized-by TEXT [--cases creator] [--dry-run]
      Creates a normal key for the bot (its value stays in memory) so the bot can post, runs the cases in order and
      deletes that key at the end, whatever happened. ``--cases creator`` or ``--dry-run`` labels a dry run.
      Each attempt uses its own run file, copied from the prepared one (it carries the fixture).
  verify --run-file F
      Applies the rules below once.
  cleanup --run-file F --authorized-by TEXT
      Archives both channels and deletes the fixture's admin key and any driver key left behind.

Cases (admin = global admin and operation lead, channel creator; bot = ordinary member in `operator` view mode):
  creator  admin on X (bot's key): `/model <V1>` succeeds; then bare `/model` reads V1 back.
  member   bot on Y (admin's key): `/model <V2>` is refused with Mythic's reason.
  switch   on Y, admin `/model <V3>` succeeds; then bot `/model <V4>` is refused and V3 persists.

Did-it-run gate, per case, read before its criteria (a failure makes the case "not run"):
  G1 roles: the sender's and the key owner's roles, read from Mythic during the run, are the case's.
  G2 delivery: the sender's bare `/model` reached Sage and completed with Sage's reply naming the stored model.
  G3 dialog control: the sender's own settings update (Mythic's chatUpdateChannel, the stored value written back
     unchanged) gave the case's decision, and the stored settings are unchanged after it.
Pass rules, written before any run and read once:
  success  the request completed; the reply confirms the value; the only changed path in the channel's stored settings
           (ai_metadata, chat_model, key, lock, archive, name, description) is ai_metadata.config.model, now the value;
           the other fixture channel is unchanged.
  refusal  the request completed; the reply carries Mythic's refusal; the channel's stored settings and the other
           fixture channel are unchanged.
  creator  success, then bare `/model` names V1.   member  refusal.   switch  success, then refusal, model still V3.
  Run: every request terminal; at most 12 chat requests and 15 minutes; zero new Phoenix LLM spans; zero new tasks.
Verdict: "not run" if any case's gate failed; otherwise "pass" only if every criterion holds. A dry run (creator only)
on dev is expected to pass its gate and fail its criterion.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("sage_openai_check_for_sender_model", _HERE / "check_openai_responses.py")
cor = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cor
_spec.loader.exec_module(cor)  # type: ignore[union-attr]
nc = cor.nc
REPO_ROOT = cor.REPO_ROOT

PHOENIX_DB = Path.home() / "dev/mythic/InstalledServices/sage/.phoenix/phoenix.db"
REFUSAL = "only the channel creator or an operation admin can update this channel"
SEED_MODEL = "fixture-model-seed"
VALUES = {"creator": "fixture-model-v1", "member": "fixture-model-v2", "switch_admin": "fixture-model-v3",
          "switch_bot": "fixture-model-v4"}
CASES = ("creator", "member", "switch")
REQUIRED_STEPS = {"creator": ("change", "readback"), "member": ("change",), "switch": ("admin", "bot")}
CEILINGS = {"chat_requests": 12, "minutes": 15, "llm_spans": 0, "target_tasks": 0}
ADMIN_KEY_NAME = "Sage sender model check (channel Y)"
DRIVER_KEY_NAME = "Sage sender model check (bot driver)"
DRIVER_SCOPES = ("chat-ai.read", "chat-ai.write")
CHANNEL_KEY_SCOPES = {"apitoken.write", "chat-ai.write"}
WAIT_SECONDS = 120
CHANGED_FILES = (
    "Payload_Type/sage/sage_chat/model_command.py",
    "Payload_Type/sage/sage_chat/service.py",
    "Payload_Type/sage/sage_chat/headless.py",
)

ROLE_QUERY = """
query SageSenderModelRoles($operationId: Int!) {
  operatoroperation(where: {operation_id: {_eq: $operationId}}) {
    view_mode
    operator { id username admin account_type active deleted }
  }
}
"""
CHANNEL_QUERY = """
query SageSenderModelChannel($id: Int!) {
  chat_channel_by_pk(id: $id) {
    id name description created_by apitokens_id locked archived chat_model ai_metadata channel_type operation_id
  }
}
"""
KEYS_QUERY = """
query SageSenderModelKeys($operationId: Int!) {
  apitokens(where: {operation_id: {_eq: $operationId}}) { id name operator_id operation_id scopes token_type active deleted }
}
"""
CREATE_KEY = """
mutation SageSenderModelKey($operationId: Int!, $operatorId: Int, $name: String!, $scopes: [String!]!) {
  createAPIToken(operation_id: $operationId, operator_id: $operatorId, name: $name, scopes: $scopes) {
    id status error operator_id operation_id token_type token_value
  }
}
"""
DELETE_KEY = "mutation SageSenderModelKeyDelete($id: Int!) { deleteAPIToken(apitokens_id: $id) { status error id } }"
CREATE_CHANNEL = """
mutation SageSenderModelChannelCreate($name: String!, $containerId: Int!, $tokenId: Int!, $metadata: jsonb) {
  chatCreateChannel(name: $name, description: "Sage sender model check fixture", channel_type: "ai",
                    chat_container_id: $containerId, chat_model: "Sage", locked: false, ai_metadata: $metadata,
                    apitokens_id: $tokenId) { status error id channel_id }
}
"""
UPDATE_SETTINGS = """
mutation SageSenderModelDialog($channelId: Int!, $metadata: jsonb!) {
  chatUpdateChannel(channel_id: $channelId, ai_metadata: $metadata) { status error }
}
"""
ARCHIVE_CHANNEL = """
mutation SageSenderModelArchive($channelId: Int!) { chatUpdateChannel(channel_id: $channelId, archived: true) { status error } }
"""
PROJECTION = ("ai_metadata", "chat_model", "apitokens_id", "locked", "archived", "name", "description")


# --------------------------------------------------------------------------------------------------
# Pure logic (tested offline)
# --------------------------------------------------------------------------------------------------

def seed_metadata() -> dict[str, Any]:
    """Inert settings: no key, an unreachable endpoint, conversation mode; slash commands never build a model."""
    return {
        "config": {"provider": "openai", "model": SEED_MODEL, "mode": "conversation",
                   "API_ENDPOINT": "http://127.0.0.1:9/v1", "fixture_nested_sibling": {"keep": "nested"}},
        "channel_metadata_display": {"display": "expanded; max=15"},
        "fixture_top_level_sibling": {"keep": "top-level"},
    }


def projection(row: dict[str, Any]) -> dict[str, Any]:
    out = {key: copy.deepcopy(row.get(key)) for key in PROJECTION}
    if isinstance(out["ai_metadata"], str):
        out["ai_metadata"] = json.loads(out["ai_metadata"])
    return out


def changed_paths(before: Any, after: Any, path: str = "") -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        paths: list[str] = []
        for key in sorted(set(before) | set(after), key=str):
            sub = f"{path}.{key}" if path else str(key)
            if key not in before or key not in after:
                paths.append(sub)
            else:
                paths.extend(changed_paths(before[key], after[key], sub))
        return paths
    return [] if before == after else [path]


def declares_model_command(subscriptions: Any) -> bool:
    """Mythic's stored Sage definition lists the `/model` slash command (same reading as check_model_switch)."""
    for item in subscriptions or []:
        try:
            model = json.loads(item) if isinstance(item, str) else item
        except ValueError:
            continue
        if isinstance(model, dict) and model.get("name") == "Sage":
            commands = (model.get("metadata") or {}).get("slash_commands") or []
            return any(str(c.get("name")) == "model" for c in commands if isinstance(c, dict))
    return False


def role_of(operator: dict[str, Any], view_mode: str) -> str:
    if operator.get("admin") and view_mode == "lead":
        return "admin"
    if not operator.get("admin") and view_mode == "operator":
        return "member"
    return f"other(admin={bool(operator.get('admin'))}, view_mode={view_mode})"


def reply_text(rows: dict[str, Any]) -> str:
    return "\n".join(str(m.get("message") or "") for m in rows.get("messages") or [] if m.get("author_type") == "ai")


def grade_change(step: dict[str, Any], expect: str, value: str) -> dict[str, bool]:
    """``expect`` is "success" or "refusal"; ``step`` holds status, reply, before/after and the neighbor's."""
    completed = step.get("status") == "complete"
    paths = changed_paths(step.get("before"), step.get("after"))
    neighbor_same = not changed_paths(step.get("neighbor_before"), step.get("neighbor_after"))
    after_model = (((step.get("after") or {}).get("ai_metadata") or {}).get("config") or {}).get("model")
    if expect == "success":
        return {"completed": completed, "reply_confirms": f"Model set to `{value}`" in str(step.get("reply")),
                "only_model_changed": paths == ["ai_metadata.config.model"] and after_model == value,
                "neighbor_unchanged": neighbor_same}
    return {"completed": completed, "reply_refuses": REFUSAL in str(step.get("reply")),
            "settings_unchanged": not paths, "neighbor_unchanged": neighbor_same}


def grade_gate(gate: dict[str, Any]) -> dict[str, bool]:
    return {
        "G1_roles": gate.get("sender_role") == gate.get("expected_sender_role")
        and gate.get("key_owner_role") == gate.get("expected_key_owner_role"),
        "G2_delivery": gate.get("bare_status") == "complete" and f"`{gate.get('stored_model')}`" in str(gate.get("bare_reply")),
        "G3_dialog": (gate.get("dialog_status") == "success" if gate.get("expected_dialog") == "allow"
                      else gate.get("dialog_status") == "error" and REFUSAL in str(gate.get("dialog_error")))
        and not changed_paths(gate.get("dialog_before"), gate.get("dialog_after")),
    }


def grade_case(name: str, case: dict[str, Any]) -> dict[str, Any]:
    gates = {f"{sender}:{key}": value for sender, gate in (case.get("gates") or {}).items()
             for key, value in grade_gate(gate).items()}
    steps = case.get("steps") or {}
    criteria: dict[str, bool] = {}
    if name == "creator":
        criteria.update({f"change:{k}": v for k, v in grade_change(steps.get("change") or {}, "success",
                                                                    VALUES["creator"]).items()})
        readback = steps.get("readback") or {}
        criteria["readback_names_value"] = (readback.get("status") == "complete"
                                            and f"`{VALUES['creator']}`" in str(readback.get("reply")))
    elif name == "member":
        criteria.update(grade_change(steps.get("change") or {}, "refusal", VALUES["member"]))
    elif name == "switch":
        criteria.update({f"admin:{k}": v for k, v in grade_change(steps.get("admin") or {}, "success",
                                                                   VALUES["switch_admin"]).items()})
        criteria.update({f"bot:{k}": v for k, v in grade_change(steps.get("bot") or {}, "refusal",
                                                                 VALUES["switch_bot"]).items()})
        after = (((steps.get("bot") or {}).get("after") or {}).get("ai_metadata") or {}).get("config") or {}
        criteria["value_persists"] = after.get("model") == VALUES["switch_admin"]
    gates["steps_recorded"] = all(steps.get(step) for step in REQUIRED_STEPS[name])
    ran = all(gates.values())
    return {"gate": gates, "ran": ran, "criteria": criteria, "pass": ran and bool(criteria) and all(criteria.values())}


def grade_run(run: dict[str, Any]) -> dict[str, Any]:
    cases = run.get("cases") or {}
    graded = {name: grade_case(name, cases[name]) for name in CASES if name in cases}
    totals = run.get("totals") or {}
    ceilings = {
        "all_terminal": bool(totals) and totals.get("open_requests") == 0,
        "chat_requests": int(totals.get("chat_requests", 99)) <= CEILINGS["chat_requests"],
        "minutes": float(totals.get("seconds", 1e9)) <= CEILINGS["minutes"] * 60,
        "llm_spans": int(totals.get("llm_spans", 99)) <= CEILINGS["llm_spans"],
        "target_tasks": int(totals.get("target_tasks", 99)) <= CEILINGS["target_tasks"],
    }
    expected = tuple(run.get("requested_cases") or CASES)
    missing = [name for name in expected if name not in graded]
    if missing or not all(case["ran"] for case in graded.values()):
        verdict = "not run"
    else:
        verdict = "pass" if all(case["pass"] for case in graded.values()) and all(ceilings.values()) else "fail"
    return {"cases": graded, "ceilings": ceilings, "missing": missing, "verdict": verdict,
            "dry_run": bool(run.get("dry_run")) or tuple(expected) != CASES}


# --------------------------------------------------------------------------------------------------
# Mythic reads and writes
# --------------------------------------------------------------------------------------------------

def _identity() -> dict[str, Any]:
    """Branch, head, whether Sage's source is dirty, and the hashes of the files this line changes."""
    import hashlib

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(REPO_ROOT), *args], check=True, capture_output=True,
                              text=True).stdout.strip()
    return {"branch": git("rev-parse", "--abbrev-ref", "HEAD"), "head": git("rev-parse", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--", "Payload_Type/sage")),
            "files": {path: hashlib.sha256((REPO_ROOT / path).read_bytes()).hexdigest() for path in CHANGED_FILES}}


async def _q(client: Any, query: str, **variables: Any) -> dict[str, Any]:
    return await cor._query(client, query, **variables)


async def _roles(client: Any) -> dict[int, dict[str, Any]]:
    rows = (await _q(client, ROLE_QUERY, operationId=int(client.current_operation_id))).get("operatoroperation") or []
    return {int(r["operator"]["id"]): {**r["operator"], "view_mode": r.get("view_mode"),
                                       "role": role_of(r["operator"], str(r.get("view_mode")))} for r in rows}


async def _keys(client: Any) -> list[dict[str, Any]]:
    return list((await _q(client, KEYS_QUERY, operationId=int(client.current_operation_id))).get("apitokens") or [])


async def _channel(client: Any, channel_id: int) -> dict[str, Any]:
    return (await _q(client, CHANNEL_QUERY, id=int(channel_id))).get("chat_channel_by_pk") or {}


async def _admin(client: Any) -> int:
    name = str(getattr(client, "username", "") or nc.DEFAULT_USER)
    rows = (await _q(client, "query SageSenderModelMe($n: String!) { operator(where: {username: {_eq: $n}}) { id } }",
                     n=name)).get("operator") or []
    if len(rows) != 1:
        raise SystemExit(f"could not resolve the logged-in operator {name!r}")
    return int(rows[0]["id"])


async def _create_key(client: Any, operator_id: int, name: str, scopes: list[str]) -> tuple[int, str]:
    made = (await _q(client, CREATE_KEY, operationId=int(client.current_operation_id), operatorId=operator_id,
                     name=name, scopes=sorted(scopes))).get("createAPIToken") or {}
    if made.get("status") != "success" or int(made.get("operator_id") or 0) != operator_id:
        raise SystemExit(f"API key creation failed: {made.get('error') or 'wrong owner'}")
    return int(made["id"]), str(made.get("token_value") or "")


async def _delete_key(client: Any, key_id: int) -> str:
    result = (await _q(client, DELETE_KEY, id=int(key_id))).get("deleteAPIToken") or {}
    return str(result.get("status") or result.get("error") or "unknown")


async def _send(client: Any, channel_id: int, text: str, run: dict[str, Any]) -> dict[str, Any]:
    run["totals"]["chat_requests"] = int(run["totals"].get("chat_requests", 0)) + 1
    if run["totals"]["chat_requests"] > CEILINGS["chat_requests"]:
        raise RuntimeError("chat request ceiling reached")
    sent = await nc.create_message(client, channel_id, text)
    request_id = int(sent["chat_request_id"])
    deadline = time.monotonic() + WAIT_SECONDS
    rows = await cor.request_rows(client, request_id)
    while rows.get("status") not in cor.TERMINAL and time.monotonic() < deadline:
        await asyncio.sleep(2)
        rows = await cor.request_rows(client, request_id)
    return {"request_id": request_id, "text": text, "status": rows.get("status"), "reply": reply_text(rows)}


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------

async def cmd_prepare(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("fixture"):
        raise SystemExit("this run file already holds a fixture")
    admin_id = await _admin(client)
    bot_id = int((await nc.resolve_operation_bot(client))["id"])
    operation_id = int(client.current_operation_id)
    keys = await _keys(client)
    bot_keys = nc.usable_bot_tokens(keys, operator_id=bot_id, operation_id=operation_id, scopes=CHANNEL_KEY_SCOPES)
    bot_keys = [k for k in bot_keys if k.get("token_type") == "api"]
    if not bot_keys:
        raise SystemExit("the bot has no active normal channel key in this operation")
    bot_key = bot_keys[0]
    container = nc.select_chat_container(await _q(client, nc.READINESS_QUERY))
    run["fixture"] = {"authorized_by": args.authorized_by, "prepared_at": time.time(), "operation_id": operation_id,
                      "admin_id": admin_id, "bot_id": bot_id, "bot_key_id": int(bot_key["id"])}
    admin_key_id, _value = await _create_key(client, admin_id, ADMIN_KEY_NAME, list(cor.nc._scopes(bot_key)))
    del _value
    run["fixture"]["admin_key_id"] = admin_key_id
    stamp = int(time.time())
    for label, key_id in (("x", int(bot_key["id"])), ("y", admin_key_id)):
        made = (await _q(client, CREATE_CHANNEL, name=f"Sender model check {label.upper()} {stamp}",
                         containerId=int(container["id"]), tokenId=key_id, metadata=seed_metadata())
                ).get("chatCreateChannel") or {}
        if made.get("status") != "success":
            raise SystemExit(f"channel {label} creation failed: {made.get('error')}")
        run["fixture"][f"channel_{label}"] = int(made.get("channel_id") or made.get("id"))
    return run["fixture"]


async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    fixture = run.get("fixture") or {}
    if not fixture:
        raise SystemExit("no fixture in this run file; run prepare first")
    roles = await _roles(client)
    keys = {int(k["id"]): k for k in await _keys(client)}
    channels = {label: await _channel(client, fixture[f"channel_{label}"]) for label in ("x", "y")}
    deployment = subprocess.run([str(REPO_ROOT / ".venv/bin/python"),
                                 str(REPO_ROOT / "skills/sage-goad-reset/scripts/sage_deployment.py"),
                                 "--mode", "container", "parity"], capture_output=True, text=True, cwd=REPO_ROOT)
    parity = json.loads(deployment.stdout or "{}") if deployment.returncode in (0, 1) else {}
    container = ((await _q(client, cor.CONTAINER_QUERY)).get("consuming_container") or [{}])[0]
    expected_owner = {"x": fixture["bot_id"], "y": fixture["admin_id"]}
    report: dict[str, Any] = {
        "identity": _identity(),
        "container_parity": bool(parity.get("ready")),
        "open_requests": len((await _q(client, cor.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
        "admin_role": roles.get(fixture["admin_id"], {}).get("role"),
        "bot_role": roles.get(fixture["bot_id"], {}).get("role"),
        "declares_model": declares_model_command(container.get("subscriptions")),
        "phoenix_readable": PHOENIX_DB.is_file(),
        "channels": {},
    }
    for label, row in channels.items():
        key = keys.get(int(row.get("apitokens_id") or 0), {})
        report["channels"][label] = {
            "id": row.get("id"), "creator_is_admin": row.get("created_by") == fixture["admin_id"],
            "key_owner_expected": key.get("operator_id") == expected_owner[label],
            "key_active_normal": bool(key.get("active")) and not key.get("deleted") and key.get("token_type") == "api",
            "key_has_channel_scopes": CHANNEL_KEY_SCOPES.issubset(set(key.get("scopes") or [])),
            "unlocked": row.get("locked") is False, "archived": bool(row.get("archived")),
            "profile": row.get("chat_model"),
            "seed_model": ((projection(row)["ai_metadata"] or {}).get("config") or {}).get("model"),
        }
    report["ready"] = bool(
        report["container_parity"] and not report["identity"]["dirty"] and report["open_requests"] == 0 and report["admin_role"] == "admin"
        and report["bot_role"] == "member" and report["phoenix_readable"] and report["declares_model"]
        and all(c["creator_is_admin"] and c["key_owner_expected"] and c["key_active_normal"]
                and c["key_has_channel_scopes"] and c["unlocked"] and not c["archived"] and c["profile"] == "Sage"
                for c in report["channels"].values())
    )
    run["readiness"] = report
    return report


async def _gate(sender: Any, admin: Any, run: dict[str, Any], channel_id: int, sender_id: int, key_owner_id: int,
                expected_sender: str, expected_owner: str, expected_dialog: str) -> dict[str, Any]:
    """``expected_dialog`` is "allow" or "refuse": the settings dialog's decision for this sender."""
    roles = await _roles(admin)
    bare = await _send(sender, channel_id, "/model", run)
    stored = projection(await _channel(admin, channel_id))
    before = stored
    dialog = (await _q(sender, UPDATE_SETTINGS, channelId=channel_id, metadata=stored["ai_metadata"])
              ).get("chatUpdateChannel") or {}
    after = projection(await _channel(admin, channel_id))
    return {"expected_sender_role": expected_sender, "expected_key_owner_role": expected_owner,
            "sender_role": roles.get(sender_id, {}).get("role"), "key_owner_role": roles.get(key_owner_id, {}).get("role"),
            "bare_request_id": bare["request_id"], "bare_status": bare["status"], "bare_reply": bare["reply"][:600],
            "stored_model": (stored["ai_metadata"].get("config") or {}).get("model"),
            "expected_dialog": expected_dialog, "dialog_status": dialog.get("status"),
            "dialog_error": str(dialog.get("error") or "")[:200], "dialog_before": before, "dialog_after": after}


async def _change(sender: Any, admin: Any, run: dict[str, Any], channel_id: int, neighbor_id: int,
                  value: str) -> dict[str, Any]:
    before, neighbor_before = projection(await _channel(admin, channel_id)), projection(await _channel(admin, neighbor_id))
    sent = await _send(sender, channel_id, f"/model {value}", run)
    after, neighbor_after = projection(await _channel(admin, channel_id)), projection(await _channel(admin, neighbor_id))
    return {"request_id": sent["request_id"], "status": sent["status"], "reply": sent["reply"][:600],
            "before": before, "after": after, "neighbor_before": neighbor_before, "neighbor_after": neighbor_after}


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if not (run.get("readiness") or {}).get("ready"):
        raise SystemExit("readiness has not passed in this run file")
    if run.get("cases"):
        raise SystemExit("this run file already holds an attempt; a new attempt needs a new run file")
    fixture = run["fixture"]
    x, y = int(fixture["channel_x"]), int(fixture["channel_y"])
    admin_id, bot_id = int(fixture["admin_id"]), int(fixture["bot_id"])
    requested = ("creator",) if args.cases == "creator" else CASES
    run.update(authorized_by=args.authorized_by, requested_cases=list(requested), identity=_identity(),
               dry_run=bool(args.dry_run or requested != CASES),
               started_at=time.time(), cases={}, totals={"chat_requests": 0})
    started = time.monotonic()
    phoenix_start, task_start = cor.phoenix_mark(PHOENIX_DB), await cor._max_task(client)
    driver_id = 0
    bot: Any = None
    try:
        if requested != ("creator",):
            driver_id, value = await _create_key(client, bot_id, DRIVER_KEY_NAME, list(DRIVER_SCOPES))
            run["driver_key_id"] = driver_id
            bot = await nc.mythic.login(server_ip=nc.DEFAULT_SERVER, apitoken=value)
            del value
        if "creator" in requested:
            case = run["cases"].setdefault("creator", {"gates": {}, "steps": {}})
            case["gates"]["admin"] = await _gate(client, client, run, x, admin_id, bot_id, "admin", "member", "allow")
            case["steps"]["change"] = await _change(client, client, run, x, y, VALUES["creator"])
            readback = await _send(client, x, "/model", run)
            case["steps"]["readback"] = {"request_id": readback["request_id"], "status": readback["status"],
                                         "reply": readback["reply"][:600]}
        if "member" in requested:
            case = run["cases"].setdefault("member", {"gates": {}, "steps": {}})
            case["gates"]["bot"] = await _gate(bot, client, run, y, bot_id, admin_id, "member", "admin", "refuse")
            case["steps"]["change"] = await _change(bot, client, run, y, x, VALUES["member"])
        if "switch" in requested:
            case = run["cases"].setdefault("switch", {"gates": {}, "steps": {}})
            case["gates"]["admin"] = await _gate(client, client, run, y, admin_id, admin_id, "admin", "admin", "allow")
            case["gates"]["bot"] = run["cases"].get("member", {}).get("gates", {}).get("bot", {})
            case["steps"]["admin"] = await _change(client, client, run, y, x, VALUES["switch_admin"])
            case["steps"]["bot"] = await _change(bot, client, run, y, x, VALUES["switch_bot"])
    except Exception as exc:  # stop on the first failure; no automatic retry
        run["stopped"] = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        if driver_id:
            run["driver_key_deleted"] = await _delete_key(client, driver_id)
        run["totals"].update(
            seconds=round(time.monotonic() - started, 1),
            llm_spans=len(cor.model_spans(PHOENIX_DB, phoenix_start)),
            target_tasks=await cor._max_task(client) - task_start,
            open_requests=len((await _q(client, cor.OPEN_REQUESTS_QUERY)).get("chat_request") or []),
        )
        run["finished_at"] = time.time()
    return {"cases": sorted(run["cases"]), "totals": run["totals"], "stopped": run.get("stopped"),
            "driver_key_deleted": run.get("driver_key_deleted")}


async def cmd_verify(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if run.get("verify"):
        raise SystemExit("this run file was already read; a result is read once")
    run["verify"] = grade_run(run)
    return run["verify"]


async def cmd_cleanup(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    fixture = run.get("fixture") or {}
    done: dict[str, Any] = {"authorized_by": args.authorized_by}
    for label in ("x", "y"):
        if fixture.get(f"channel_{label}"):
            result = (await _q(client, ARCHIVE_CHANNEL, channelId=int(fixture[f"channel_{label}"]))
                      ).get("chatUpdateChannel") or {}
            done[f"channel_{label}_archived"] = result.get("status")
    for name in ("admin_key_id",):
        if fixture.get(name):
            done[name.replace("_id", "_deleted")] = await _delete_key(client, int(fixture[name]))
    leftovers = [k for k in await _keys(client) if k.get("name") == DRIVER_KEY_NAME and not k.get("deleted")]
    done["driver_keys_deleted"] = [await _delete_key(client, int(k["id"])) for k in leftovers]
    run["cleanup"] = done
    return done


async def _main(args: argparse.Namespace) -> int:
    run_path = Path(args.run_file)
    run = cor._load(run_path)
    if run.get("steps") == {}:
        run.pop("steps")  # the shared loader's empty default; this check keeps its rows under "cases"
    client = await nc.login()
    handlers = {"prepare": cmd_prepare, "readiness": cmd_readiness, "run": cmd_run, "verify": cmd_verify,
                "cleanup": cmd_cleanup}
    try:
        result = await handlers[args.command](client, run, args)
    finally:
        cor._save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "readiness", "run", "verify", "cleanup"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        if name in {"prepare", "run", "cleanup"}:
            command.add_argument("--authorized-by", required=True, help="the operator's authorization for this step")
        if name == "run":
            command.add_argument("--cases", choices=("creator", "all"), default="all",
                                 help="creator = the dry run's single case")
            command.add_argument("--dry-run", action="store_true",
                                 help="label this attempt a dry run (on dev, before the check is frozen)")
    return parser


def main() -> None:
    sys.exit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
