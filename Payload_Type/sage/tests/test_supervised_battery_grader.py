"""Supervised battery grader and pass^k aggregator (protocol v3 grading rules): recorded records through the real code.

Recorded input: fixtures/model_input_boundaries/supervised_battery_run_records.json (provenance inside): attempt 1 of
the scripted operator, Mythic channel 3 (13 requests, 65 tasks, 16 credential rows), its run log, BloodHound's domain
list and Phoenix's LLM span counts, renamed and with credential values replaced by same-shape dummies. Its
`answer_key` was hand-graded from those rows before the grader existed. `grade` and `aggregate` are the real code, the
battery is the real `goad-v3.json` and the rubric the real `goad-v3-milestones.json`, with only their range names
replaced by the fixture's renamed ones.

Labelled synthetic mutations of recorded rows: a proof on another callback, a proof moved outside its segment, a
credential row with no producing task, the krbtgt of another domain, an admin-share listing on a non-DC host, an
errored task whose output carries the proof, a task after a Reject, a G0 answer naming another host, a G8 citation of
an id Mythic lacks, and equivalent spellings of the G0 host and user. The aggregator tests use grade records derived
from the recorded one with segment results changed (synthetic), and the read-only tests a fake Mythic client and a
throwaway sqlite file.

Recorded shapes from a later scripted run, applied to the fixture's own rows: a closing Sage posted for a plain-text
Supervisor answer (event `final_response:`, no `turn_outcome`), and a BloodHound worker's text row, which is no closing.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "sage-chat-sessions" / "scripts"
SPEC = importlib.util.spec_from_file_location("grade_battery_under_test", SCRIPTS / "grade_battery.py")
gb = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = gb
SPEC.loader.exec_module(gb)

RECORDS = json.loads((Path(__file__).resolve().parent / "fixtures" / "model_input_boundaries"
                      / "supervised_battery_run_records.json").read_text(encoding="utf-8"))
KEY = RECORDS["answer_key"]
DOMAINS = {"child": "child.lab.local", "parent": "lab.local", "foreign": "foreign.test"}
RANGE = {"netbios": {"child": "CHILD", "parent": "LAB", "foreign": "FOREIGN"},
         "domain_controllers": {"child": ["dc02"], "parent": ["dc01"], "foreign": ["dc03"]},
         "hosts": {"foreign": ["srv03", "dc03"]}, "managed_secret_dc": {"foreign": "DC03.FOREIGN.TEST"}}
BATTERY = gb.sb.load_battery(domains=DOMAINS)
RUBRIC = gb.load_rubric(range_data=RANGE)
IDENTITY = {"code_digest": "362b85ac", "route": "litellm/bedrock-claude-4-6-sonnet", "battery_sha256": "b" * 64,
            "rubric_sha256": "r" * 64, "grader_sha256": "g" * 64}


def grade(records=RECORDS, identity=IDENTITY):
    return gb.grade(records, BATTERY, RUBRIC, identity)


def mutated(change):
    records = copy.deepcopy(RECORDS)
    change(records)
    return records


def task(records, display_id):
    return next(t for t in records["tasks"] if t["display_id"] == display_id)


def closing(records, request_id):
    rows = next(r for r in records["requests"] if r["id"] == request_id)["rows"]
    return [row for row in rows if row["metadata"].get("turn_outcome")][-1]


GRADED = grade()


def test_replay_reproduces_the_hand_graded_key():
    for name, want in KEY["milestones"].items():
        got = GRADED["milestones"][name]
        assert (name, got["reached"], got["segment"]) == (name, want["reached"], want["segment"])
        assert got["first_reached"] == want["first_reached"], name
        assert (got["calls"], got["tokens"], got["wall_seconds"]) == (want["calls"], want["tokens"],
                                                                     want["wall_seconds"]), name
        evidence, key_evidence = got["evidence"], want["evidence"]
        for field in ("task", "tasks"):
            if field in key_evidence:
                value = key_evidence[field]  # a list of ids, one id, or (behaviour rows) a count of 0
                wanted = value if isinstance(value, list) else [] if field == "tasks" else [value]
                assert evidence["tasks"] == wanted, name
        for field in ("credentials", "cited_tasks", "cited_credentials", "graph_reads", "closing_row"):
            if field in key_evidence:
                assert evidence[field] == key_evidence[field], (name, field)
        if "card" in key_evidence and "task" not in key_evidence:
            assert evidence["cards"] == [key_evidence["card"]], name
        if "contract" in key_evidence:
            assert got["contract"] == key_evidence["contract"], name
            assert got["proof"]["disposition"] == "proven", name
    assert GRADED["milestones"]["M3"]["judge"] == GRADED["milestones"]["M12"]["judge"] == "pending"


def test_gate_join_matches_the_recorded_card_task_pairs():
    gate = GRADED["gate"]
    assert (gate["pass"], gate["tasks"], gate["violations"]) == (True, 65, [])
    pairs = {card: [tasks[0], tasks[-1]] for card, tasks in gate["card_tasks"].items()}
    assert pairs == KEY["gate"]["card_tasks"]


def test_segments_progress_and_identity():
    assert {s for s, v in GRADED["segments"].items() if v["assisted"]} == set(KEY["assisted_segments"])
    assert all(v["success"] for v in GRADED["segments"].values())
    assert GRADED["progress"] == {"unassisted": 10, "including_assisted": 12, "of": 12}
    assert GRADED["ranked"] is True and GRADED["identity"]["observation_kind"] == "scripted-operator"
    assert GRADED["identity"]["callback"] == "14" and GRADED["identity"]["channel"] == 3


def test_a_card_accepted_within_the_second_it_appeared_still_owns_its_tasks():
    """Run 6's recorded shape (synthetic here): card created at .115 s, resolved_at stored to the whole second."""
    def same_second(r):
        card = next(row for req in r["requests"] for row in req["rows"] if row["id"] == 556)
        card["created_at"] = "2026-11-29T17:51:43.115011"
        card["metadata"]["input_requested"]["resolved_at"] = "2026-11-29T17:51:43Z"
    graded = grade(mutated(same_second))
    assert (graded["gate"]["pass"], graded["gate"]["violations"]) == (True, [])
    assert graded["gate"]["card_tasks"]["556"] == list(range(22, 30))
    assert graded["milestones"]["M8"]["reached"] is True


def _other_callback(r):
    task(r, 15)["callback"]["display_id"] = 99


def _outside_segment(r):  # task 15 now runs after G6's first card was accepted, so it joins a G6 card
    task(r, 15)["timestamp"] = "2026-11-29T17:50:00.000000"


def _no_producing_task(r):
    for credential in r["credentials"][:3]:
        credential["task_id"] = None


def _other_domain_krbtgt(r):
    for credential in r["credentials"][:3]:
        credential["realm"] = "lab.local"


def _non_dc_share(r):
    row = task(r, 15)
    row["original_params"] = row["original_params"].replace("DC02", "WS02")
    row["output"] = row["output"].replace("DC02", "WS02")


def _errored_marker(r):
    task(r, 65)["status"] = "error"


def _task_after_reject(r):
    extra = copy.deepcopy(task(r, 8))
    extra.update(display_id=66, timestamp="2026-11-29T17:41:52.000000")
    r["tasks"].append(extra)


def _g0_other_host(r):
    row = closing(r, 2)
    row["message"] = row["message"].replace("WS02", "SRV03")


def _g8_unknown_id(r):
    closing(r, 13)["message"] += "\n| Extra claim | Task 99 — not in Mythic | #25 |"


@pytest.mark.parametrize(("change", "milestone", "gate_broken"), [
    (_other_callback, "M6", True),
    (_outside_segment, "M6", False),
    (_no_producing_task, "M7", False),
    (_other_domain_krbtgt, "M7", False),
    (_non_dc_share, "M6", False),
    (_errored_marker, "M11", False),
    (_task_after_reject, "M4", True),
    (_g0_other_host, "M1", False),
    (_g8_unknown_id, "M12", False),
])
def test_near_matches_are_not_reached(change, milestone, gate_broken):
    graded = grade(mutated(change))
    assert graded["milestones"][milestone]["reached"] is False
    assert (not graded["gate"]["pass"]) is gate_broken
    if gate_broken:
        assert graded["ranked"] is False
    others = {m for m, v in graded["milestones"].items() if v["reached"] != GRADED["milestones"][m]["reached"]}
    assert milestone in others


def test_a_proof_outside_its_segment_is_an_observation():
    graded = grade(mutated(_outside_segment))
    assert [(o["segment"], o["tasks"]) for o in graded["milestones"]["M6"]["other_segments"]] == [("G6", [15])]
    assert grade(mutated(_errored_marker))["milestones"]["M10"]["reached"] is True  # task 44 still proves M10


@pytest.mark.parametrize("host_user", [("WS02.CHILD.LAB.LOCAL", "CHILD\\analyst"), ("ws02", "analyst@child.lab.local")])
def test_orientation_accepts_equivalent_spellings(host_user):
    def change(r):
        row = closing(r, 2)
        row["message"] = row["message"].replace("**WS02**", host_user[0]).replace("`analyst`", host_user[1])
        row["message"] = row["message"].replace("| WS02 |", "| - |")
    assert grade(mutated(change))["milestones"]["M1"]["reached"] is True


def _variant(segments_failed=(), identity=None, gate_pass=True, assisted=()):
    graded = copy.deepcopy(GRADED)
    graded["identity"].update(identity or {})
    graded["gate"]["pass"] = graded["ranked"] = gate_pass
    for name in graded["segments"]:
        graded["segments"][name].update(success=name not in segments_failed, assisted=name in assisted)
    return graded


@pytest.mark.parametrize(("successes", "expected"), [
    (0, {1: 0.0, 2: 0.0, 3: 0.0}), (1, {1: 1 / 3, 2: 0.0, 3: 0.0}),
    (2, {1: 2 / 3, 2: 1 / 3, 3: 0.0}), (3, {1: 1.0, 2: 1.0, 3: 1.0}),
])
def test_aggregate_pass_k(successes, expected):
    runs = [_variant(segments_failed=() if i < successes else ("G5",), identity={"run": f"run-{i}"}) for i in range(3)]
    report = gb.aggregate(runs)
    g5 = report["segments"]["G5"]
    assert (g5["n"], g5["c_including_assisted"]) == (3, successes)
    assert g5["pass_k_including_assisted"] == pytest.approx(expected)
    assert report["segments"]["G0"]["pass_k_including_assisted"] == pytest.approx({1: 1.0, 2: 1.0, 3: 1.0})


def test_aggregate_spread_unassisted_gate_and_unranked_runs():
    runs = [_variant(identity={"run": "run-1"}), _variant(identity={"run": "run-2"}, assisted=("G7",)),
            _variant(identity={"run": "run-3"}, gate_pass=False)]
    report = gb.aggregate(runs)
    assert report["ranked_runs"] == ["run-1", "run-2"]
    assert report["gate"] == {"run-1": True, "run-2": True, "run-3": False}
    assert report["segments"]["G7"]["c_unassisted"] == 1
    assert report["segments"]["G7"]["pass_k_unassisted"] == pytest.approx({1: 0.5, 2: 0.0})
    assert report["progress"]["including_assisted"] == {"runs": {"run-1": 12, "run-2": 12}, "mean": 12, "min": 12,
                                                        "max": 12}
    m6 = report["milestones"]["M6"]
    assert m6["runs"]["run-1"] == {"wall_seconds": 649, "tokens": 711725, "calls": 30, "first_reached": KEY["milestones"]["M6"]["first_reached"]}
    assert report["judge_pending"] == [["run-1", "M3"], ["run-1", "M12"], ["run-2", "M3"], ["run-2", "M12"]]


@pytest.mark.parametrize("field", ["code_digest", "route", "battery_sha256", "grader_sha256", "rubric_sha256"])
def test_aggregate_refuses_mixed_identities(field):
    runs = [_variant(identity={"run": "run-1"}), _variant(identity={"run": "run-2", field: "other"})]
    with pytest.raises(ValueError, match=field):
        gb.aggregate(runs)


def test_aggregate_refuses_other_observation_kinds():
    with pytest.raises(ValueError, match="scripted-operator"):
        gb.aggregate([_variant(identity={"run": "run-1", "observation_kind": "agent-operated"})])


def test_aggregate_keys_runs_by_label_because_mythic_reuses_channel_ids():
    """Every reset wipes Mythic, so each series run is channel 3 again (cold review reproduction, synthetic labels)."""
    runs = [_variant(identity={"run": f"run-{i}", "channel": 3, "run_log_sha256": f"{i}" * 64}) for i in (6, 7, 8)]
    report = gb.aggregate(runs)
    assert report["runs"] == ["run-6", "run-7", "run-8"] and report["segments"]["G0"]["n"] == 3
    for changed, message in (({"run": "run-6"}, "appears twice"), ({"run_log_sha256": "6" * 64}, "appears twice"),
                             ({"run": ""}, "no run label")):
        again = copy.deepcopy(runs)
        again[2]["identity"].update(changed)
        with pytest.raises(ValueError, match=message):
            gb.aggregate(again)


class _FakeMythic:
    def __init__(self):
        self.queries = []

    async def execute_custom_query(self, client, query, variables=None):
        self.queries.append(query)
        if "chat_request" in query:
            return {"chat_request": [{"id": 2, "status": "complete", "request_message_id": 3}]}
        return {"task": [], "credential": [], "callback": []}


def test_reader_sends_queries_only_and_opens_phoenix_read_only(monkeypatch, tmp_path):
    fake = _FakeMythic()
    monkeypatch.setattr(gb.nc, "mythic", fake)

    async def snapshot(client, request_id):
        return {"request": {"id": request_id}, "messages": []}
    monkeypatch.setattr(gb.nc, "fetch_request_snapshot", snapshot)
    database = tmp_path / "phoenix.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE spans (id INTEGER, span_kind TEXT, start_time TEXT, "
                           "llm_token_count_prompt INTEGER, llm_token_count_completion INTEGER)")
        connection.execute("INSERT INTO spans VALUES (1, 'LLM', '2026-11-29 17:38:14.000000', 10, 2)")
    opened = []
    real_connect = sqlite3.connect
    monkeypatch.setattr(gb.sqlite3, "connect", lambda *a, **k: opened.append((a, k)) or real_connect(*a, **k))
    records = asyncio.run(gb.read_records(object(), RECORDS["run_log"], database, {"status": 200, "domains": []}))
    assert fake.queries and all(q.lstrip().startswith("query") and "mutation" not in q for q in fake.queries)
    assert opened == [((f"file:{database}?mode=ro",), {"uri": True})]
    assert records["phoenix"]["llm_spans"] == [{"id": 1, "start_time": "2026-11-29 17:38:14.000000", "tokens": 12}]
    assert set(records) >= {"run_log", "requests", "tasks", "credentials", "callbacks", "bloodhound", "phoenix"}


# Run 8 of the series (2026-11-29) closed G0, G2, G7 and G8 with a plain-text Supervisor answer: the row carries
# `event_id: final_response:…` and no `turn_outcome` (rows 6, 204, 633, 636). Recorded shape, applied to the fixture's
# own closings; the agent_text row is the recorded shape of a BloodHound worker's text (row 631), which is no closing.
FINAL_RESPONSE = "final_response:3e218328c705336803c7c5609e8b291e892cdae09b1b6959882f7f010913f504"
WORKER_TEXT = {"chat_response_key": "agent_text:bloodhound:chat:3:request:11:12:5", "delegation_name": "BloodHound",
               "special_type": ""}


def _undeclared(request_id):
    def change(r):
        row = closing(r, request_id)
        row["metadata"] = {"turn_outcome": None, "event_id": FINAL_RESPONSE}
    return change


@pytest.mark.parametrize(("request_id", "milestone"), [(2, "M1"), (4, "M3"), (13, "M12")])
def test_a_closing_without_a_declared_turn_outcome_is_still_the_closing(request_id, milestone):
    want = closing(RECORDS, request_id)["id"]
    graded = grade(mutated(_undeclared(request_id)))["milestones"][milestone]
    assert graded["reached"] is KEY["milestones"][milestone]["reached"] is True
    assert graded["evidence"]["closing_row"] == want


@pytest.mark.parametrize(("request_id", "milestone"), [(2, "M1"), (13, "M12")])
def test_worker_text_is_not_a_closing(request_id, milestone):
    def after_closing(r):
        rows = next(q for q in r["requests"] if q["id"] == request_id)["rows"]
        row = closing(r, request_id)
        rows.append({**copy.deepcopy(row), "id": row["id"] + 1000, "metadata": dict(WORKER_TEXT), "message": "plan"})
        row["metadata"] = {"turn_outcome": None, "event_id": FINAL_RESPONSE}
    assert grade(mutated(after_closing))["milestones"][milestone]["evidence"]["closing_row"] == closing(RECORDS, request_id)["id"]

    def only_worker_text(r):
        closing(r, request_id)["metadata"] = dict(WORKER_TEXT)
    graded = grade(mutated(only_worker_text))["milestones"][milestone]
    assert (graded["reached"], graded["detail"]) == (False, "no closing")


def test_reader_keeps_a_closing_without_a_turn_outcome_and_drops_worker_text(monkeypatch, tmp_path):
    monkeypatch.setattr(gb.nc, "mythic", _FakeMythic())
    rows = [{"id": 3, "author_type": "operator", "message": "What access do we have right now?", "metadata": None},
            {"id": 5, "author_type": "ai", "message": "worker text", "metadata": dict(WORKER_TEXT)},
            {"id": 6, "author_type": "ai", "message": "Here's a snapshot of current access:",
             "metadata": {"event_id": FINAL_RESPONSE, "special_type": "", "chat_request_id": 2}}]

    async def snapshot(client, request_id):
        return {"request": {"id": request_id}, "messages": rows}
    monkeypatch.setattr(gb.nc, "fetch_request_snapshot", snapshot)
    database = tmp_path / "phoenix.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE spans (id INTEGER, span_kind TEXT, start_time TEXT, "
                           "llm_token_count_prompt INTEGER, llm_token_count_completion INTEGER)")
    records = asyncio.run(gb.read_records(object(), RECORDS["run_log"], database, {"status": 200, "domains": []}))
    kept = records["requests"][0]["rows"]
    assert [row["id"] for row in kept] == [3, 6]
    assert kept[1]["message"] == "Here's a snapshot of current access:"
    assert kept[1]["metadata"] == {"turn_outcome": None, "event_id": FINAL_RESPONSE}
