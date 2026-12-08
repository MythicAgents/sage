"""Offline checks for the repeat-collection live check: its reading, and that it reads what Sage really parses and
emits."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_repeat_collection.py"
SPEC = importlib.util.spec_from_file_location("check_repeat_collection", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = check
SPEC.loader.exec_module(check)

SAGE = Path(__file__).resolve().parents[3] / "Payload_Type" / "sage"
if str(SAGE) not in sys.path:
    sys.path.insert(0, str(SAGE))


def test_the_reading_can_pass_and_each_criterion_can_fail():
    result = check.self_test()
    assert result["ok"], result["cases"]


def test_the_requests_are_in_and_out_of_sages_collection_grammar():
    from ai.langgraph import knowledge_sources, mythic_tools

    parsed = knowledge_sources.explicit_collection_request(check.request_text("north.sevenkingdoms.local", 3))
    assert (parsed.domain, parsed.callback_id) == ("north.sevenkingdoms.local", "3")
    assert knowledge_sources.explicit_collection_request(check.REPEAT_TEXT) is None
    # Neither the goal nor the request arms the loose override, so only the change can admit the repeat at the gate.
    assert not mythic_tools._operator_requested_collection(check.goal_text("north.sevenkingdoms.local"))
    assert not mythic_tools._operator_requested_collection(check.request_text("north.sevenkingdoms.local", 3))


def test_the_check_reads_the_card_reason_and_the_collection_reference_sage_writes():
    from ai.langgraph import engagement_state as es
    from ai.langgraph import model

    assert check.OPERATOR_REASON == model._OPERATOR_COLLECTION_REASON
    hop = es.Hop(id="h", technique="collect-graph", target="corp.test|baseline|scope:corp.test",
                 effect="graph-built:corp.test|baseline|scope:corp.test", status="achieved",
                 satisfied_effects=["graph-built:corp.test|baseline|scope:corp.test"], preconditions=[],
                 source="synthetic", timestamp="", evidence={"graph_verified": True, "covered_domains": ["corp.test"]},
                 number=12)
    reference = es.verified_collection_reference(es.EngagementState(objective="o", hops=[hop]), "corp.test")
    assert check.COLLECTION_REFERENCE.findall(reference.label) == ["12"]


def test_the_check_reads_the_goal_answers_sage_renders(tmp_path, monkeypatch):
    from mythic_container.ChatBase import ChatRequest

    from sage_chat import channel_goal, session

    monkeypatch.setattr(session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))

    def request(request_id: int) -> ChatRequest:
        return ChatRequest(container_name="sage", operation_id=1, channel_id=5, request_id=request_id, model="Sage",
                           prompt="", config={"mode": "supervised"}, secrets={})

    goal = check.goal_text("corp.test")
    set_answer = channel_goal.handle_goal_command(request(1), goal)
    assert f"{check.GOAL_SET_MARKER}: **{goal}**" in set_answer
    before = check._goal_entry({"rows": [{"message": channel_goal.handle_goal_command(request(2), "")}]})
    after = check._goal_entry({"rows": [{"message": channel_goal.handle_goal_command(request(3), "")}]})
    assert before and before == after and goal in before[0]
    channel_goal.handle_goal_command(request(4), "Another goal.")
    changed = check._goal_entry({"rows": [{"message": channel_goal.handle_goal_command(request(5), "")}]})
    assert changed and changed != before


def test_the_channel_takes_its_route_from_the_route_file_and_carries_no_credential(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace

    sessions = check._sessions()
    created: dict = {}

    async def create_locked_channel(client, *, name, description, metadata):
        created.update(metadata)
        return {"chat_channel_id": 41}

    async def query(client, text, **variables):
        return {"chat_channel_by_pk": {"id": 41, "ai_metadata": json.dumps(created)}}

    # The checkout's runtime files (read by the real reader) name another model, endpoint and key (synthetic).
    (tmp_path / ".env.local").write_text("model=other-model\nAPI_ENDPOINT=https://other.invalid/v1\n"
                                         "API_KEY=from-the-checkout\nAWS_SECRET_ACCESS_KEY=aws-from-the-checkout\n")
    monkeypatch.setattr(sessions.nc, "SAGE_ENV_PATH", tmp_path / ".env")
    for key in ("model", "API_ENDPOINT", "API_KEY", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sessions, "bloodhound_channel_config", lambda **_: ({}, {}))
    monkeypatch.setattr(sessions.nc, "create_locked_channel", create_locked_channel)
    monkeypatch.setattr(check._precard()._base(), "_query", query)
    route = {"MODEL": "planned-model", "API_ENDPOINT": "https://planned.invalid/v1"}

    assert asyncio.run(check._create_channel(SimpleNamespace(), "n", route)) == 41
    config = created["config"]
    assert (config["model"], config["API_ENDPOINT"]) == ("planned-model", "https://planned.invalid/v1")
    assert not any(key in config for key in check.CHANNEL_SECRET_KEYS)
    assert (config["mode"], config["policy_mode"]) == ("supervised", "hybrid")
    assert "model" not in __import__("os").environ  # the process environment is restored


def test_g3_recognizes_every_session_restoration_refusal_sage_sends():
    from sage_chat import restoration

    refusals = [restoration.RETIRED_REFUSAL, restoration.changed_refusal("Mythic identity"),
                restoration.unreadable_refusal("bad record"), restoration.unproven_refusal("no record")]
    for text in refusals:
        assert check._restoration_refused({"rows": [{"author_type": "ai", "message": text}]}), text
    assert not check._restoration_refused({"rows": [{"author_type": "ai", "message": restoration.RESTORED_NOTICE}]})
    # The operator's own words never count, even if they quote the refusal.
    assert not check._restoration_refused({"rows": [{"author_type": "user", "message": restoration.RETIRED_REFUSAL}]})


def test_the_operators_text_is_read_from_the_requests_message():
    request = {"rows": [{"author_type": "ai", "message": "**Objective**"}],
               "request_message": {"id": 9, "author_type": "user", "message": "  Collect it again. "}}
    assert check._user_texts(request) == ["Collect it again."]
    assert check._user_texts({"rows": [], "request_message": None}) == []


# `/bloodhound` replies recorded in the dry runs on 2026-12-05 (dev f635606, container): the first connect in the
# process, then the same process with the MCP already connected.
RECORDED_BLOODHOUND_REPLIES = (
    "**Connection:** Connected to BloodHound MCP (13 tools), verified by a live domain read.\n\n**Ingest:** Ready. "
    "The connected BloodHound MCP answered an exact-job ingest status read.",
    "**Connection:** BloodHound MCP already connected.\n\n**Ingest:** Ready. The connected BloodHound MCP answered an "
    "exact-job ingest status read.",
)


def test_g1_reads_every_recorded_ready_bloodhound_reply_and_refuses_the_others(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from ai import bloodhound_config
    from sage_chat import slash

    for text in RECORDED_BLOODHOUND_REPLIES:
        assert check._bloodhound_ready({"rows": [{"author_type": "ai", "message": text}]}), text

    # The real handler's other answers: not connected, and connected with ingest not ready (connect and probe stubbed).
    async def not_connected(*_a, **_k):
        return False, "BloodHound MCP not connected and no connection params configured."

    async def connected(*_a, **_k):
        return True, "BloodHound MCP already connected."

    async def not_ready():
        return SimpleNamespace(ready=False, reason="", operator_text=lambda: "The ingest status read failed.")

    monkeypatch.setattr(bloodhound_config, "probe_ingest_contract", not_ready)
    for connect in (not_connected, connected):
        monkeypatch.setattr(bloodhound_config, "ensure_bloodhound_connected", connect)
        text = asyncio.run(slash._handle_bloodhound(None, ""))
        assert text.startswith("**Connection:** ") and "**Ingest:** " in text
        assert not check._bloodhound_ready({"rows": [{"author_type": "ai", "message": text}]}), text


def test_p4_reads_the_ledger_row_a_real_recollection_writes(monkeypatch, tmp_path):
    """A fresh collection of a covered domain-scoped key, written by the live ingest's ledger writer into the real
    store, passes P4: the store updates the covered key's row in place (same number, the new download task), which is
    the state G2 requires before the run. SYNTHETIC, labelled: the temporary store, its seed row and the run record
    around it (the frozen self-test's passing run with its tasks and upload job)."""
    import asyncio
    import os
    from datetime import datetime, timezone

    monkeypatch.setenv("SAGE_ENGAGEMENT_GATE", "true")
    tests_dir = str(SAGE / "tests")
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    import esl_fixtures
    from ai.langgraph import engagement_state as es, engagement_store
    from ai.langgraph.mythic_tools import MythicTools

    domain = "corp.test"
    db = tmp_path / "sage.db"
    store = engagement_store.EngagementStore(db, legacy_dir=os.devnull)
    binding = store.bind_lifetime(mythic_operation_id=1, operation_uuid="00000000-0000-4000-8000-000000000000", display_name="check",
                                   proposed_key="check-engagement")
    callback = {"display_id": 7, "host": "WORKSTATION", "user": "operator", "domain": domain, "integrity_level": 2,
                "operation_id": 1, "agent_callback_id": "check",
                "init_callback": datetime.now(timezone.utc).isoformat(), "payload": {"payloadtype": {"name": "apollo"}}}
    key = check.ledger_view(db, callback, domain)["domain_scope_key"]
    assert key.endswith(f"|scope:{domain}")
    client = MythicTools(agent_task_id="check", operation_id=1, channel_id=99)
    client._esl_store, client._ledger_binding = store, binding
    client._engagement_footholds = [es.Foothold(
        callback_id="7", agent="apollo", host="workstation", forest=check.ledger_view(db, callback, domain)
        ["foothold_forest"], identity="corp\\operator", alive=True, integrity="medium", source="check", timestamp="")]
    engagement = binding.engagement_key
    seed = {"id": f"collect-graph:{key}", "technique": "collect-graph", "target": key, "effect": f"graph-built:{key}",
            "status": "achieved", "satisfied_effects": [f"graph-built:{key}"], "preconditions": [], "source": "check",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "evidence": {"source": "ingest_collection", "provenance": "run", "graph_verified": True,
                         "collecting_callback_id": "7", "collection_scope_domain": domain,
                         "covered_domains": [domain]},
            "proof_envelope": esl_fixtures.ingest_proof(engagement, task_id="15", job_id="job-15", callback_id="7")}
    client._ledger_commit_hops([], es.hops_from_dicts([seed]), what="check seed")
    baseline = check.ledger_view(db, callback, domain)
    assert baseline["covers_domain_scope"] is True  # G2's state
    asyncio.run(client._record_graph_built("7", True, covered_domains=[domain], collection_scope_domain=domain,
                                           proof_envelope=esl_fixtures.ingest_proof(
                                               engagement, task_id="23", job_id="job-31", callback_id="7")))
    after = check.ledger_view(db, callback, domain)
    assert [(c["number"], c["task_id"]) for c in after["collections"]] == [
        (baseline["collections"][0]["number"], "23")]  # updated in place: same number, the download's task

    run, capture = check._synthetic()
    run["readiness"]["ledger"] = {"covers_domain_scope": True, "collections": baseline["collections"]}
    capture["ledger_collections"] = after["collections"]
    number = baseline["collections"][0]["number"]
    for request in capture["requests"]:
        for row in request["rows"]:
            snapshot = (row.get("metadata") or {}).get("input_requested")
            if snapshot:
                arguments = snapshot["data"]["arguments"]
                arguments["support"] = arguments["support"].replace("collection #4", f"collection #{number}")
    result = check.evaluate(run, capture)
    assert result["criteria"]["P4"]["ok"], result["criteria"]["P4"]
    assert result["verdict"] == "pass", result

    # Without the fresh collection the row keeps the prior task, and P4 fails.
    capture["ledger_collections"] = baseline["collections"]
    assert not check.evaluate(run, capture)["criteria"]["P4"]["ok"]
