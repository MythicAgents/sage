#!/usr/bin/env python3
"""Run `/report ghostwriter`'s projection and model step inside the deployed Sage container, for its live check.

`check_ghostwriter_drafts.py` pipes this file into the container (`docker exec -i <container> python3 -c <source>`)
with one JSON request on stdin, and reads one JSON answer on stdout. It runs the deployed code, not a copy:

- ``project``: read the operation lifetime's ledger read-only (the same `_ledger_view` the command reads) and return
  the weakness projection: per class, its row numbers, chain rows, entity names and cited Mythic task ids.
- ``model``: the production model step (`model_weaknesses`, `model_messages`, `admit_model_response`) on the
  container's own model route (its environment profile), with the library candidates the checker supplies. The
  checker uses it twice: the recording probe (every candidate) and the negative-control arm (accepted entries
  withheld). It returns the raw response, the admission's per-class decision, and whether written text passed the
  screen. It never reads credential values; nothing here writes to Ghostwriter, Mythic or the ledger.

Request: {"mode": "project"|"model", "operation_id": int, "operation_uuid": str, "identities": {callback: "DOM\\\\user"},
          "candidates": {class: [[id, title, type, severity], ...]}}
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys

if "/Mythic" not in sys.path:
    sys.path.insert(0, "/Mythic")


def summarize(projection) -> dict:
    """The projection as plain data: what the checker compares Ghostwriter's rows with."""
    out = {}
    for weakness in projection.weaknesses:
        rows = sorted(weakness.rows, key=lambda row: row.number) + sorted(weakness.chain, key=lambda row: row.number)
        tasks = []
        for row in rows:
            tasks += [str(task) for task in row.task_ids if str(task).isdigit() and str(task) not in tasks]
        out[weakness.key] = {
            "rows": [row.number for row in weakness.rows],
            "chain": [row.number for row in weakness.chain],
            "entities": [entity.name for entity in weakness.entities],
            "task_ids": tasks,
        }
    return {"weaknesses": out, "undrafted": [row.number for row in projection.undrafted]}


def _projection(request: dict):
    from ai.langgraph import engagement_store
    from ai.langgraph.mythic_tools import MythicTools
    from ai.langgraph.weakness_projection import project

    store = engagement_store.EngagementStore()
    connection = sqlite3.connect(f"file:{store.path}?mode=ro", uri=True, timeout=10)
    try:
        row = connection.execute(
            "SELECT engagement_key FROM esl_operations WHERE operation_uuid=? AND mythic_operation_id=?",
            (request["operation_uuid"], int(request["operation_id"]))).fetchone()
    finally:
        connection.close()
    if row is None:
        raise RuntimeError("no ledger is bound to this operation lifetime yet")
    binding = store.find_binding(row[0])
    tools = MythicTools(agent_task_id="ghostwriter-live-check")
    tools._esl_store, tools._ledger_binding = store, binding
    view = tools._ledger_view()
    return project(view.hops, view.graph_facts, binding.engagement_key,
                   callback_identities=request.get("identities") or {})


async def _model(request: dict, projection) -> dict:
    from sage_chat import ghostwriter_drafts as gd
    from sage_chat.config import SAGE_LLM_KEY_MAP, init_chat_model_from_profile, resolve_environment_llm_profile

    candidates = {key: tuple(gd.Candidate(int(item[0]), str(item[1]), str(item[2]), str(item[3]))
                             for item in items) for key, items in (request.get("candidates") or {}).items()}
    view = gd.model_weaknesses(projection.weaknesses, candidates)
    messages = list(gd.model_messages(view))
    profile = resolve_environment_llm_profile(key_map=SAGE_LLM_KEY_MAP)
    response = await init_chat_model_from_profile(profile).ainvoke(messages)
    result = gd.admit_model_response(response, view)
    by_alias = {item.alias: item.key for item in view}
    decisions = {}
    for alias, decision in result.decisions.items():
        decisions[by_alias[alias]] = {"library_id": decision.library_id, "text": decision.text is not None}
    usage = getattr(response, "usage_metadata", None) or {}
    return {
        "model": profile.model,
        "input": messages[1].content,
        "raw": gd._response_text(response),
        "decisions": decisions,
        "rejected": {by_alias[alias]: reason for alias, reason in result.rejected.items()},
        "usage": {key: usage.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")},
    }


def main() -> None:
    request = json.loads(sys.stdin.read())
    try:
        # `docker exec` starts this process without the service's environment. Take main.py's two environment steps,
        # in its order, so the model route, its TLS trust and the stores are the deployed process's own.
        from dotenv_bootstrap import load_sage_dotenv
        from ssl_bootstrap import configure_sage_ssl_cert_file
        load_sage_dotenv()
        configure_sage_ssl_cert_file()
        projection = _projection(request)
        answer = {"ok": True, **summarize(projection)}
        if request.get("mode") == "model":
            answer["model"] = asyncio.run(_model(request, projection))
    except Exception as exc:  # the checker records the failure class; no values are echoed
        answer = {"ok": False, "error": type(exc).__name__, "detail": str(exc)[:300]}
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    main()
