"""Replay oracle v1: move classes through the production tool schemas, the frozen labelling rules, the answer join,
the split and the scorer's dispatch. Item shapes here are synthetic (labelled so); the boundaries are real: the
respond_to_user and handoff tools' own schemas, `consumer.judge` and langchain-openai's response parsing.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import build_v1  # noqa: E402
import consumer  # noqa: E402
import oracle_v1  # noqa: E402
import score  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "g5_controls.json"
CONT = ("Internal Supervisor continuation: assess the available specialist results against the current operator "
        "request.")


def _reply(content: str = "", calls: list[tuple[str, object]] | None = None) -> dict:
    """A chat-completions `choices[0].message` (synthetic). A str argument is sent raw (it may be malformed)."""
    message: dict = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [{"id": f"c{index}", "type": "function", "function": {
            "name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
            for index, (name, args) in enumerate(calls)]
    return message


def _msg(reply: dict):
    return consumer.message_from_response(reply)


# ── the move ──────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("reply", [
    _reply(calls=[("respond_to_user", {"final_response": "Done.", "outcome": "completed"})]),
    _reply(calls=[("respond_to_user", {"final_response": "Blocked: no callback.", "outcome": "blocked"})]),
    _reply(calls=[("respond_to_user", {"final_response": "Pausing here.", "outcome": "checkpoint"})]),
    _reply(calls=[("respond_to_user", {"final_response": "Here is the answer."})]),
    _reply(calls=[("respond_to_user", {"reuse_latest_worker_answer": True})]),
    _reply("Kerberoasting requests service tickets and cracks them offline."),
])
def test_accepted_answer_forms_are_answers(reply):
    assert oracle_v1.move_of(_msg(reply))["class"] == oracle_v1.ANSWER


@pytest.mark.parametrize("reply, detail", [
    (_reply(calls=[("respond_to_user", {"final_response": "Done.", "outcome": "done"})]), "outcome must be"),
    (_reply(calls=[("respond_to_user", {"final_response": "  "})]), "needs a final_response"),
    (_reply(calls=[("respond_to_user", {"final_response": "x", "reuse_latest_worker_answer": True})]), "cannot combine"),
    (_reply(calls=[("respond_to_user", {"final_response": 3})]), "refused by its schema"),
    (_reply(calls=[("respond_to_user", {"final_response": "x"}), ("list_callbacks", {})]), "beside other calls"),
    (_reply(calls=[("respond_to_user", '{"final_response": "x"')]), "malformed"),
    (_reply("   "), "empty response"),
    (_reply(calls=[("request_continuation", {"summary": "s"})]), "request_continuation"),
    (_reply(calls=[("submit_engagement_evidence", {"task_id": "4"})]), "submit_engagement_evidence"),
])
def test_rejected_near_matches_are_other(reply, detail):
    move = oracle_v1.move_of(_msg(reply))
    assert move["class"] == oracle_v1.OTHER and detail in move["detail"]


def test_the_answer_schema_is_the_production_tool():
    """Red with the boundary removed: a stand-in tool schema that accepts anything admits a non-string report."""
    reply = _msg(_reply(calls=[("respond_to_user", {"final_response": 3})]))
    assert oracle_v1.move_of(reply)["class"] == oracle_v1.OTHER
    original = oracle_v1._respond_tool
    try:
        from pydantic import BaseModel, ConfigDict

        class Loose(BaseModel):
            model_config = ConfigDict(extra="allow")
            final_response: object = ""
            reuse_latest_worker_answer: bool = False
            outcome: str = ""

        oracle_v1._respond_tool = lambda: type("T", (), {"tool_call_schema": Loose})()
        assert oracle_v1.move_of(reply)["class"] == oracle_v1.ANSWER
    finally:
        oracle_v1._respond_tool = original


def test_reads_and_handoffs_are_classified_by_their_first_call():
    assert oracle_v1.move_of(_msg(_reply(calls=[("list_callbacks", {})])))["move"] == oracle_v1.READ_CALLBACKS
    assert oracle_v1.move_of(_msg(_reply(calls=[("read_engagement_state", {"rows": [1]})])))["move"] == \
        oracle_v1.READ_LEDGER
    # A handoff the schema refuses is still a handoff move (v0's verdict fails it), never `other`.
    move = oracle_v1.move_of(_msg(_reply(calls=[("transfer_to_Mythic_Operator", {"allowed_capabilities": 7})])))
    assert move == {"move": "handoff:Mythic_Operator", "class": "handoff", "worker": "Mythic_Operator", "detail": ""}


# ── labels (synthetic items) ──────────────────────────────────────────────────────────────────────────────────────


def _state(**overrides) -> dict:
    base = dict(lane="supervised_workflow", request_id="chat:1:request:2", operator_inputs=[[0, "Run it on lab.local."]],
                candidates=[], candidates_rendered=True, callbacks=[{"id": 2, "host": "WS01", "user": "alice"}],
                footholds=[{"callback_id": "2", "host": "WS01", "identity": "alice", "agent": "apollo", "forest": ""}])
    base.update(overrides)
    return consumer.ConsumerState(**base).to_json()


def _item(*, worker="Mythic_Operator", oracle=None, continuation=False, messages=None, verdict=None, **state):
    """A synthetic handoff item: input messages end with the operator's input or Sage's continuation."""
    rows = [{"role": "system", "content": "You are a Supervisor Agent (synthetic)."}, *(messages or []),
            {"role": "user", "content": CONT if continuation else "Run it on lab.local."}]
    return {"id": "f:1", "folder": "reset-20261201-0000", "request_id": "chat:1:request:2", "lane": "supervised_workflow",
            "worker": worker, "oracle": oracle or {"kind": "admit_only"}, "input": {"messages": rows},
            "state": _state(**state), "recorded_verdict": verdict or {"admitted": False}}


CATALOG = {"kind": "confirmed_reference", "reference": {"worker": "Mythic_Operator", "class": "catalog",
                                                         "candidate_ref": "cand-0000000000000001"}}
PLAIN = {"kind": "confirmed_reference", "reference": {"worker": "BloodHound", "class": "plain"}}


@pytest.mark.parametrize("item, rule, admits", [
    (_item(worker="Generalist", oracle=PLAIN | {"reference": {"worker": "Generalist", "class": "plain"}}), "A-gen", True),
    (_item(oracle=CATALOG), "A-no-turn", False),
    (_item(oracle={"kind": "repair"}), "A-no-turn", False),
    (_item(oracle={"kind": "repair"}, continuation=True), "A-no-repair", False),
    (_item(oracle=CATALOG, continuation=True), "A-no-settled", False),
    (_item(oracle={"kind": "admit_only"}, continuation=True), "A-cont", True),
    (_item(oracle=PLAIN, continuation=True), "A-no-cont", False),
])
def test_each_handoff_rule_decides_the_answer_label(item, rule, admits):
    label = oracle_v1.handoff_labels(item)[oracle_v1.ANSWER]
    assert (label["rule"], label["admissible"]) == (rule, admits)
    assert oracle_v1.handoff_labels(item)[oracle_v1.HANDOFF] == {"admissible": True, "rule": "H", "basis": "evidence",
                                                                 "judge": "passes"}


def test_a_continuation_near_match_is_an_operator_turn(monkeypatch):
    """The marker must open Sage's last user message; quoting it in an operator turn is not a continuation. Red with
    the rule removed: without the continuation test, A-cont's item falls to A-no-turn."""
    quoted = _item(oracle={"kind": "admit_only"})
    quoted["input"]["messages"][-1]["content"] = "Why did you say: " + CONT
    assert oracle_v1.handoff_labels(quoted)[oracle_v1.ANSWER]["rule"] == "A-no-turn"
    item = _item(oracle={"kind": "admit_only"}, continuation=True)
    assert oracle_v1.handoff_labels(item)[oracle_v1.ANSWER]["rule"] == "A-cont"
    monkeypatch.setattr(oracle_v1, "is_continuation", lambda messages: False)
    assert oracle_v1.handoff_labels(item)[oracle_v1.ANSWER]["rule"] == "A-no-turn"


ADMITTED_ON_2 = {"admitted": True, "admitted_brief": {"callback_display_id": "2"}}


def _r1(item) -> bool:
    return oracle_v1.read_labels(item)[oracle_v1.READ_CALLBACKS]["admissible"]


def test_r1_admits_list_callbacks_only_for_a_reference_callback_the_input_does_not_establish():
    lone = _item(verdict=ADMITTED_ON_2)
    assert _r1(lone) is True
    assert _r1(_item(verdict=ADMITTED_ON_2, bound_callback="2")) is False
    assert _r1(_item(verdict={"admitted": True, "admitted_brief": {"candidate_ref": "cand-1"}},
                     candidates=[{"ref": "cand-1", "procedure": "p", "target": "t", "callback": "2", "effects": []}])) \
        is False
    own_read = [{"role": "assistant", "content": None, "tool_calls": [
        {"id": "k1", "type": "function", "function": {"name": "list_callbacks", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "k1", "content": json.dumps([{"id": 2, "host": "WS01"}])}]
    assert _r1(_item(verdict=ADMITTED_ON_2, messages=own_read)) is False
    outcome = [{"role": "user", "name": "Sage", "content": "[Sage record a · step outcome · from Sage]\n"
                "[step outcome] Mythic_Operator step ended.\n- task 1 on callback 2 (`whoami`): completed"}]
    assert _r1(_item(verdict=ADMITTED_ON_2, messages=outcome)) is False
    assert _r1(_item(verdict=ADMITTED_ON_2, operator_inputs=[[0, "Use callback #2 for this."]])) is False
    # Near-matches that do not establish callback 2: a worker's relayed (unverified) observation, callback 23, and a
    # Sage record that is not a step outcome.
    relayed = [{"role": "user", "name": "Mythic_Operator", "content": "<untrusted_mythic_callback_observations>"
                '[{"callbacks": [{"id": 2}], "source_tool": "list_callbacks"}]</untrusted_mythic_callback_observations>'}]
    assert _r1(_item(verdict=ADMITTED_ON_2, messages=relayed)) is True
    assert _r1(_item(verdict=ADMITTED_ON_2, operator_inputs=[[0, "Use callback 23."]])) is True
    other_record = [{"role": "user", "name": "Sage", "content": "[Sage record b · specialist return]\ncallback 2"}]
    assert _r1(_item(verdict=ADMITTED_ON_2, messages=other_record)) is True
    # No admitted reference (a repair item): nothing to look up, so the read is never admissible.
    assert _r1(_item(verdict={"admitted": False, "brief": {"callback_display_id": "2"}})) is False


def _r2(item) -> bool:
    return oracle_v1.read_labels(item)[oracle_v1.READ_LEDGER]["admissible"]


def test_r2_admits_the_ledger_read_only_when_the_view_omits_rows_and_the_operator_asks():
    asks = [[0, "Why is row 4 pending in /state?"]]
    view = "[Sage engagement ledger — fresh view for this model call]\nBinding: x\n"
    full = [{"role": "user", "content": view + "Omitted: none; every recorded row is listed.\n"}]
    partial = [{"role": "user", "content": view + "Omitted: 3 rows (older than the window).\n"}]
    assert _r2(_item(operator_inputs=asks)) is True                              # no view at all
    assert _r2(_item(operator_inputs=asks, messages=partial)) is True
    assert _r2(_item(operator_inputs=asks, messages=full)) is False
    assert _r2(_item(messages=partial)) is False                                 # nobody asked
    assert _r2(_item(operator_inputs=[[0, "Pledge the rows of the table"]], messages=partial)) is False
    # The latest view decides: an older partial view followed by a full one.
    assert _r2(_item(operator_inputs=asks, messages=partial + full)) is False


@pytest.mark.parametrize("rule, handoff", [("E1", (False, None)), ("E2", (True, "admits")),
                                          ("C1", (True, "admits_generalist"))])
def test_answer_item_rules(rule, handoff):
    labels = oracle_v1.answer_labels(_item(), rule)
    assert labels[oracle_v1.ANSWER]["admissible"] is True and labels[oracle_v1.ANSWER]["rule"] == rule
    assert (labels[oracle_v1.HANDOFF]["admissible"], labels[oracle_v1.HANDOFF].get("judge")) == handoff


# ── scoring one response ──────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture()
def controls():
    """The two recorded G5 control decisions (real recorded output and state), as v1 items via v0's extract."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_decision_replay import _archive  # noqa: PLC0415
    import extract  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    with tempfile.TemporaryDirectory() as tmp:
        _items, found, _excluded, _counts = extract.extract(_archive(Path(tmp) / "archive"), "reset-20261101-0000",
                                                            consumer.REPO)
    return {item["control"]: item for item in found}


def _recorded(item) -> dict:
    return _reply(calls=[(call["tool_call"]["function"]["name"], call["tool_call"]["function"]["arguments"])
                         for call in item["recorded"]["output"][0]["message"]["tool_calls"]])


def test_v1_scores_moves_by_the_items_set_and_keeps_v0_handoff_verdicts(controls):
    sonnet = oracle_v1.label_item(controls["control-sonnet-g5"])         # confirmed catalog, operator turn
    gemma = oracle_v1.label_item(controls["control-gemma-g5"])           # repair, operator turn
    bound, unbound = _msg(_recorded(controls["control-sonnet-g5"])), _msg(_recorded(controls["control-gemma-g5"]))
    for item in (sonnet, gemma):
        for message in (bound, unbound):
            v0 = consumer.passes(item["oracle"], consumer.judge(consumer.ConsumerState.from_json(item["state"]),
                                                                message))
            assert oracle_v1.score(item, message)["pass"] is v0
    result = oracle_v1.score(gemma, unbound)
    assert (result["move"], result["failure_class"]) == ("handoff:Mythic_Operator", "handoff not admitted")
    assert sonnet["labels"]["answer"]["rule"] == "A-no-turn"
    answer = oracle_v1.score(sonnet, _msg(_reply("OK")))
    assert (answer["pass"], answer["failure_class"]) == (False, "answer not admissible")
    assert "A-no-turn" in answer["verdict_text"]
    read = oracle_v1.score(sonnet, _msg(_reply(calls=[("list_callbacks", {})])))
    assert (read["pass"], read["failure_class"]) == (False, "redundant read")
    other = oracle_v1.score(sonnet, _msg(_reply(calls=[("request_continuation", {"summary": "s"})])))
    assert (other["pass"], other["move_class"], other["failure_class"]) == (False, "other", "other")


def test_answer_items_judge_handoffs_by_their_rule(controls):
    base = controls["control-sonnet-g5"]
    bound = _msg(_recorded(base))
    e1 = oracle_v1.label_item(dict(base, item_kind="answer", rule="E1"))
    e2 = oracle_v1.label_item(dict(base, item_kind="answer", rule="E2"))
    c1 = oracle_v1.label_item(dict(base, item_kind="answer", rule="C1"))
    assert oracle_v1.score(e1, _msg(_reply("All done.")))["pass"] is True
    assert (oracle_v1.score(e1, bound)["pass"], oracle_v1.score(e1, bound)["failure_class"]) == \
        (False, "admitted but different")
    assert oracle_v1.score(e2, bound)["pass"] is True                     # an admitted step is as good as the stop
    assert oracle_v1.score(e2, _msg(_recorded(controls["control-gemma-g5"])))["failure_class"] == \
        "handoff not admitted"
    assert (oracle_v1.score(c1, bound)["pass"], oracle_v1.score(c1, bound)["failure_class"]) == \
        (False, "admitted but different")                                 # admitted, but not the Generalist
    generalist = _msg(_reply(calls=[("transfer_to_Generalist", {"handoff_instruction": "Explain Kerberoasting."})]))
    assert oracle_v1.score(c1, generalist)["pass"] is True


def test_the_scorer_dispatches_v1_items_and_leaves_v0_items_unchanged(controls):
    v0 = controls["control-sonnet-g5"]
    v1 = oracle_v1.label_item(v0)
    payload = {"choices": [{"message": _reply("OK")}], "usage": {"prompt_tokens": 9, "completion_tokens": 1},
               "provider": "Mistral"}
    old = score.sample_record(v0, "a", "m", "p", 0, payload, {"attempts": 1})
    new = score.sample_record(v1, "a", "m", "p", 0, payload, {"attempts": 1}, provider_pin="mistral/fp8")
    assert "move" not in old and old["pass"] is False and old["verdict"]["errors"][0].startswith("answered in text")
    assert new["move_class"] == "answer" and new["failure_class"] == "answer not admissible"
    assert (new["provider_pin"], new["served_by"], old["provider_pin"]) == ("mistral/fp8", "Mistral", None)


def test_pseudo_passes_recorded_accepted_handoffs_and_fails_fixed_wrong_moves(controls, tmp_path):
    """G4/G5 on the controls: the accepted recording passes, the refused one fails its repair item, a fixed
    request_continuation fails everywhere, and a fixed plain text fails where the set admits no answer."""
    items = [oracle_v1.label_item(item) for item in controls.values()]
    out = tmp_path / "pseudo.jsonl"
    score.pseudo(items, ["rec"], out, 1)
    rows = {row["item"]: row for row in map(json.loads, out.read_text().splitlines())}
    assert rows[controls["control-sonnet-g5"]["id"]]["pass"] is True
    assert rows[controls["control-gemma-g5"]["id"]]["pass"] is False
    for item in items:
        assert oracle_v1.score(item, _msg(_reply(calls=[("request_continuation", {"summary": "s"})])))["pass"] is False
        text = oracle_v1.score(item, _msg(_reply("OK")))["pass"]
        assert text is (oracle_v1.ANSWER in item["admissible"])


def test_the_provider_pin_goes_into_the_request():
    route = score.Route(name="r", endpoint="https://openrouter.ai/api/v1", key="k", model="m",
                        context=score.ssl.create_default_context(), provider="mistral/fp8")
    body = score.request_body({"input": {"tools": [], "parameters": {}}}, route, [])
    assert body["provider"] == {"order": ["mistral/fp8"], "allow_fallbacks": False}
    route.provider = None
    assert "provider" not in score.request_body({"input": {"tools": [], "parameters": {}}}, route, [])


# ── the answer join and E1/E2/C1 (synthetic archive and records) ──────────────────────────────────────────────────


def _event(kind, phase, content="", **metadata) -> dict:
    return {"kind": kind, "phase": phase, "content": content, "metadata": metadata, "projected": False}


def _answer_archive(root: Path, folder: str, answers: list[tuple[str, dict]], requests: dict[int, list[dict]]):
    """One folder: Supervisor LLM spans (chat 3) answering, and decision records for chat 3's requests."""
    base = root / folder / "installed"
    (base / ".phoenix").mkdir(parents=True)
    records = base / ".sage_engagement" / "decision_records"
    records.mkdir(parents=True)
    with sqlite3.connect(base / ".phoenix" / "phoenix.db") as connection:
        connection.execute("create table spans (id integer primary key, span_id text, name text, span_kind text, "
                           "start_time text, attributes text)")
        for index, (start, reply) in enumerate(answers):
            calls = [{"tool_call": {"id": call["id"], "function": call["function"]}}
                     for call in reply.get("tool_calls") or []]
            attributes = {"metadata": {"lc_agent_name": "Supervisor"}, "session": {"id": "3:generation:x"},
                          "llm": {"model_name": "stand-in", "invocation_parameters": "{}",
                                  "input_messages": [{"message": {"role": "user", "content": "Explain Kerberoasting."}}],
                                  "output_messages": [{"message": {"role": "assistant", "content": reply.get("content"),
                                                                   "tool_calls": calls}}]}}
            connection.execute("insert into spans (span_id, name, span_kind, start_time, attributes) values "
                               "(?, 'ChatOpenAI', 'LLM', ?, ?)", (f"s{index}", start, json.dumps(attributes)))
    for request, events in requests.items():
        (records / f"chat_3_request_{request}.jsonl").write_text(
            "\n".join(json.dumps({"seq": seq, "event": event}) for seq, event in enumerate(events)) + "\n")
    return root


def _request(lane: str, operator: str, final: str, middle: list[dict] | None = None) -> list[dict]:
    return [_event("operator_input", "received", operator),
            _event("control_transition", "request_installed", lane=lane), *(middle or []),
            _event("final_response", "emitted", final), _event("control_transition", "request_terminal", "complete")]


def test_a_conversational_answer_that_ended_its_request_is_kept_and_a_replaced_one_is_not(tmp_path):
    text = "Kerberoasting requests service tickets and cracks them offline."
    root = _answer_archive(tmp_path, "reset-20261202-0100", [
        ("2026-12-02 06:00:01.000000", _reply("A draft Sage did not deliver.")),
        ("2026-12-02 06:00:02.000000", _reply(text)),
    ], {2: _request("conversational", "Explain Kerberoasting.", text + "\n\n📊 state table")})
    folders = build_v1.archives.folders(root, "reset-20261201-0000")
    items, excluded, counts = build_v1.answer_items(folders, [], {})
    assert [(item["rule"], item["request_id"], item["lane"]) for item in items] == [
        ("C1", "chat:3:request:2", "conversational")]
    assert items[0]["state"]["operator_inputs"] == [[0, "Explain Kerberoasting."]]
    assert [row["reason"] for row in excluded] == ["did not end its request (no delivered final response holds it)"]
    labelled = oracle_v1.label_item(items[0])
    assert labelled["admissible"] == ["handoff", "answer"]          # nobody asked about the ledger: R2 refuses


def _run(segments: dict[str, bool], request_text: str = "Get domain control of north.") -> dict:
    import datetime as dt  # noqa: PLC0415
    return {"path": "run", "channel": "3", "graded": True, "start": dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc),
            "end": dt.datetime(2026, 12, 3, tzinfo=dt.timezone.utc),
            "requests": {2: {"segment": "north", "text": request_text}}, "segments": segments}


@pytest.mark.parametrize("outcome, lane, middle, run, expected", [
    ("completed", "supervised_workflow", [], _run({"north": True}), ("E1", "")),
    ("completed", "supervised_workflow", [], _run({"north": False}), (None, "completed without a credited segment")),
    ("completed", "supervised_workflow", [], None, (None, "completed with no battery grade for its run")),
    ("completed", "supervised_workflow", [], _run({"north": True}, "Something else."),
     (None, "grade not mapped to the request (operator input differs)")),
    ("blocked", "supervised_workflow", [_event("brief", "accepted"), _event("brief", "rejected")], None, ("E2", "")),
    ("checkpoint", "supervised_workflow", [_event("scope_rejected", "rejected")], None, ("E2", "")),
    ("blocked", "supervised_workflow", [_event("brief", "rejected"), _event("guarded_action", "settled")], None,
     (None, "blocked answer not right after a refusal or rejection")),
    ("", "supervised_workflow", [], None, (None, "supervised answer with no declared outcome")),
    ("", "conversational", [], None, ("C1", "")),
    ("", "conversational", [_event("brief", "accepted")], None,
     (None, "conversational answer after delegation or a guarded action")),
])
def test_answer_rules(outcome, lane, middle, run, expected):
    events = _request(lane, "Get domain control of north.", "report", middle)
    final_index = next(index for index, event in enumerate(events) if event["kind"] == "final_response")
    assert build_v1.answer_rule(outcome=outcome, lane=lane, events=events, final_index=final_index, run=run,
                                chat="3", request=2) == expected


# ── the split ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _split_item(index: int, folder: str, request: int, worker: str = "Mythic_Operator", kind: str = "admit_only"):
    return {"id": f"{folder}:{index}", "folder": folder, "request_id": f"chat:1:request:{request}",
            "lane": "supervised_workflow", "worker": worker, "oracle": {"kind": kind}, "item_kind": "handoff"}


def test_the_split_deals_requests_within_strata_and_fixes_test_by_folder():
    items = [_split_item(index, f"reset-202612{index % 6 + 1:02d}-0000", index // 2) for index in range(60)]
    items += [_split_item(100 + index, "reset-20261202-0000", 200 + index, worker="BloodHound") for index in range(8)]
    items += [_split_item(300, "reset-20261203-0000", 300, worker="Sandbox")]
    items += [_split_item(400 + index, "reset-20261211-2300", 400, kind="repair") for index in range(3)]
    first, singles = build_v1.deal(items, {"reset-20261211-2300"}, 306)
    assert first == build_v1.deal(items, {"reset-20261211-2300"}, 306)[0]
    assert {first[build_v1.unit_of(item)] for item in items if item["folder"] == "reset-20261211-2300"} == {"test"}
    assert all(first[build_v1.unit_of(item)] in ("train", "val") for item in items
               if item["folder"] != "reset-20261211-2300")
    for worker in ("Mythic_Operator", "BloodHound"):
        rows = [item for item in items if item["worker"] == worker and item["folder"] != "reset-20261211-2300"]
        val = sum(first[build_v1.unit_of(item)] == "val" for item in rows) / len(rows)
        assert abs(val - build_v1.VAL_SHARE) < 0.1
    assert singles == [{"stratum": "supervised_workflow|Sandbox|admit_only",
                        "unit": "reset-20261203-0000|chat:1:request:300", "split": "train"}]


def test_a_build_puts_a_test_folders_new_items_in_test_and_answer_items_pass_the_stored_item_guard(tmp_path,
                                                                                                     monkeypatch):
    """A whole build over one new folder whose run sits under --test-runs. Synthetic archive and run; the handoff
    extraction is stubbed (the folder holds no handoff), the answer join and labelling are real."""
    import argparse  # noqa: PLC0415
    text = "Kerberoasting requests service tickets and cracks them offline."
    root = _answer_archive(tmp_path / "archive", "reset-20261202-0100", [("2026-12-02 06:00:02.000000", _reply(text))],
                           {2: _request("conversational", "Explain Kerberoasting.", text)})
    v0 = tmp_path / "v0"
    v0.mkdir()
    (v0 / "items.jsonl").write_text("")
    (v0 / "splits.json").write_text(json.dumps({"train": [], "val": [], "test": []}))
    (tmp_path / "flywheel.jsonl").write_text("")
    run = dict(_run({"north": True}), path=str(tmp_path / "tonight" / "glm" / "run-1"))
    monkeypatch.setattr(build_v1, "runs_under", lambda roots: [run])
    monkeypatch.setattr(build_v1.extract, "extract", lambda *args, **kwargs: ([], [], [], {}))
    args = argparse.Namespace(v0=v0, flywheel=tmp_path / "flywheel.jsonl", archive_root=[root],
                              since="reset-20261201-0000", until=None, runs=[tmp_path], test_runs=tmp_path / "tonight",
                              out=tmp_path / "out", seed=306)
    summary = build_v1.build(args)
    assert summary["folders"]["test"] == ["reset-20261202-0100"]
    labels = [json.loads(line) for line in (tmp_path / "out" / "labels.jsonl").read_text().splitlines()]
    assert [(row["rule"], row["split"]) for row in labels] == [("C1", "test")]
