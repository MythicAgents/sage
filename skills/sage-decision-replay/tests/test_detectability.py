"""Replay detectability: the noise-run check (two identical arms) at mixed depth (checked against a hand
calculation), its check that the run happened as declared, span-identity source matching, the pilot's core rule and
dataset 1.1's candidate metadata. Archives, runs and samples here are synthetic (labelled so); the statistics are
checked by an independent calculation, and labels come from v1's own `oracle_v1.label_item`.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import build_v1  # noqa: E402
import detectability  # noqa: E402
import oracle_v1  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "recorded_controls.json"
IDENTITY = {"model": "m", "provider_pin": "p/fp8", "served_by": "P", "prompt": "inc.md"}


# ── the verifier at mixed 16/3 depth ──────────────────────────────────────────────────────────────────────────────

# (item, folder, depth, arm A passes, arm B passes): synthetic.
MIXED = [("i1", "f1", 16, 12, 8), ("i2", "f1", 3, 3, 2), ("i3", "f2", 16, 4, 6), ("i4", "f2", 3, 0, 1),
         ("i5", "f3", 3, 2, 2), ("i6", "f3", 16, 10, 9)]


def _samples(rows=MIXED, **override) -> list[dict]:
    out = []
    for item, folder, depth, a, b in rows:
        for arm, passes in (("a1", a), ("a2", b)):
            for index in range(depth):
                out.append({"item": item, "folder": folder, "arm": arm, "sample": index, "scorable": True,
                            "pass": index < passes, "move_class": "handoff", "cost": 0.001, "prompt_tokens": 10,
                            **IDENTITY, **override})
    return out


def _verify(samples, rows=MIXED, **kwargs):
    items = [{"id": item, "folder": folder, "labels": {}} for item, folder, *_ in rows]
    depth = {item: k for item, _folder, k, *_ in rows}
    return detectability.verify(items, samples, aa=("a1", "a2"), k_of=kwargs.pop("k_of", depth), max_mde=90.0,
                                **IDENTITY | {"provider_pin": IDENTITY["provider_pin"]}, **kwargs)


def test_the_mixed_depth_estimate_matches_a_hand_calculation():
    result = _verify(_samples())
    assert result["gate_pass"] and result["verdict"] == "pass"
    # By hand: per-item rate differences, their equal-weighted mean, CR1 over three folders, t quantiles at 2 df.
    d = {"i1": 12 / 16 - 8 / 16, "i2": 3 / 3 - 2 / 3, "i3": 4 / 16 - 6 / 16, "i4": 0 / 3 - 1 / 3, "i5": 0.0,
         "i6": 10 / 16 - 9 / 16}
    mean = sum(d.values()) / 6
    cluster = {"f1": ("i1", "i2"), "f2": ("i3", "i4"), "f3": ("i5", "i6")}
    sums = [sum(d[key] - mean for key in keys) for keys in cluster.values()]
    se = math.sqrt(3 / 2 * sum(value * value for value in sums) / 36)
    mde = (4.302653 + 1.060660) * se                   # t_0.975,2 and t_0.80,2 from a t table
    assert result["estimate"]["mean"] == pytest.approx(mean)
    assert result["estimate"]["se"] == pytest.approx(se)
    assert result["estimate"]["mde_points"] == pytest.approx(100 * mde, abs=1e-3)
    assert result["depth"] == {16: 3, 3: 3} and result["calls"] == {"a1": 57, "a2": 57}


def test_the_pass_rule_reads_the_mde_against_its_bar():
    result = detectability.verify(
        [{"id": item, "folder": folder, "labels": {}} for item, folder, *_ in MIXED], _samples(), aa=("a1", "a2"),
        k_of={item: k for item, _f, k, *_ in MIXED}, max_mde=1.6, **IDENTITY)
    assert result["gate_pass"] and result["verdict"] == "fail" and result["mde_pass"] is False


@pytest.mark.parametrize("mutate, failed", [
    (lambda rows: [row for row in rows if not (row["item"] == "i1" and row["arm"] == "a2" and row["sample"] == 15)],
     "complete_at_declared_depth"),
    (lambda rows: rows + [dict(rows[0])], "no_duplicate_samples"),
    (lambda rows: [dict(row, scorable=False) if row["item"] == "i5" and row["sample"] == 0 else row for row in rows],
     "complete_at_declared_depth"),
    (lambda rows: [dict(row, served_by="Other") if row["item"] == "i2" else row for row in rows], "pinned_identity"),
    (lambda rows: [row for row in rows if not (row["item"] == "i6" and row["arm"] == "a1")], "same_items_both_arms"),
])
def test_an_incomplete_or_unpinned_attempt_is_not_run(mutate, failed):
    result = _verify(mutate(_samples()))
    assert result["gate"][failed] is False and result["gate_pass"] is False
    assert result["verdict"] == "not run" and "estimate" not in result


def _failed(row: dict, **override) -> dict:
    """A failed call as `score.sample_record` writes it: no provider payload, so no backend, usage or cost."""
    return {**row, "scorable": False, "served_by": None, "cost": None, "prompt_tokens": None, "verdict": None,
            "move_class": None, "pass": False, **override}


def test_a_retried_failed_call_is_complete_but_two_scorable_rows_are_not():
    rows = _samples()
    retried = [_failed(rows[0])] + rows
    result = _verify(retried)
    assert result["gate_pass"] is True and result["verdict"] == "pass" and result["calls"]["a1"] == 58
    assert _verify(rows + [dict(rows[0])])["gate"]["no_duplicate_samples"] is False


@pytest.mark.parametrize("bad", [
    lambda rows: [dict(rows[0], served_by=None)] + rows[1:],                # a scorable sample with no backend
    lambda rows: [_failed(rows[0], served_by="Other")] + rows,               # a failed call on another backend
    lambda rows: [_failed(rows[0], model="other-model")] + rows,             # a failed call to another model
    lambda rows: [_failed(rows[0], prompt="other.md")] + rows,               # a failed call with another prompt
])
def test_the_pin_still_binds_every_scorable_sample_and_every_request(bad):
    result = _verify(bad(_samples()))
    assert result["gate"]["pinned_identity"] is False and result["verdict"] == "not run"


def test_the_frozen_folders_and_the_positive_control_gate_the_attempt():
    assert _verify(_samples(), folders=["f1", "f2", "f3"], control={"pass": True})["gate_pass"] is True
    assert _verify(_samples(), folders=["f1", "f2"])["gate"]["frozen_folders"] is False
    spare = _verify(_samples(), folders=["f1", "f2", "f3", "f4"])
    assert spare["gate_pass"] is True and spare["gate"]["frozen_folders_without_items"] == ["f4"]
    assert _verify(_samples(), control={"pass": False})["gate"]["positive_consumer_control"] is False
    assert _verify(_samples(), k_of={"i1": 16})["gate"]["depth_declared_for_every_item"] is False


# ── the independent pilot and depth ───────────────────────────────────────────────────────────────────────────────


def test_core_is_a_pilot_rate_strictly_between_0_2_and_0_8_and_needs_complete_pilots():
    items = [{"id": f"i{n}", "folder": "f"} for n in range(4)]
    pilot = [{"item": f"i{n}", "arm": "pilot", "sample": s, "scorable": True, "pass": s < n}
             for n in range(4) for s in range(3)]
    result = detectability.core(items, pilot, arm="pilot", k=3)
    assert result["complete"] and result["core"] == ["i1", "i2"] and result["core_share"] == 0.5
    assert detectability.core(items, pilot[1:], arm="pilot", k=3)["complete"] is False
    # A failed call kept beside its retry leaves the item complete; a failed call alone does not.
    failed = dict(pilot[0], scorable=False, served_by=None, **{"pass": False})
    assert detectability.core(items, [failed] + pilot, arm="pilot", k=3) == result
    assert detectability.core(items, [failed] + pilot[1:], arm="pilot", k=3)["incomplete"] == ["i0"]
    depth = detectability.depth(items, result["core"], k_core=16, k_other=3)
    assert depth == {"i0": 3, "i1": 16, "i2": 16, "i3": 3}
    with pytest.raises(ValueError):
        detectability.depth(items, ["i9"], k_core=16, k_other=3)


# ── sources: span identity, not the time window ───────────────────────────────────────────────────────────────────


def _phoenix(folder: Path, spans: list[tuple[int, str]]) -> None:
    base = folder / "installed" / ".phoenix"
    base.mkdir(parents=True)
    with sqlite3.connect(base / "phoenix.db") as connection:
        connection.execute("create table spans (id integer primary key, span_id text, name text, span_kind text, "
                           "start_time text, attributes text)")
        for row_id, start in spans:
            attributes = {"metadata": {"lc_agent_name": "Supervisor"}, "llm": {"model_name": "m"}}
            connection.execute("insert into spans values (?, ?, 'ChatOpenAI', 'LLM', ?, ?)",
                               (row_id, f"s{row_id}{start[-2:]}", start, json.dumps(attributes)))


def _records(folder: Path, chat: int, requests: list[int]) -> None:
    base = folder / "installed" / ".sage_engagement" / "decision_records"
    base.mkdir(parents=True)
    for request in requests:
        (base / f"chat_{chat}_request_{request}.jsonl").write_text("{}\n", encoding="utf-8")


def _run(directory: Path, *, start: str, end: str, channel: int, spans: list[tuple[int, str]],
         gate: bool = True) -> None:
    directory.mkdir(parents=True)
    rows = [{"at": start, "event": "start", "protocol": "supervised-goad-objective-v1", "channel": channel},
            {"at": start, "event": "send", "request": 1}, {"at": start, "event": "send", "request": 2},
            {"at": end, "event": "end"}]
    log = "\n".join(json.dumps(row) for row in rows) + "\n"
    (directory / "run-log.jsonl").write_text(log, encoding="utf-8")
    (directory / "grade.json").write_text(json.dumps({"identity": {
        "run_log_sha256": hashlib.sha256(log.encode()).hexdigest(), "route": "openrouter/m"},
        "gate": {"pass": gate}}), encoding="utf-8")
    (directory / "records.json").write_text(json.dumps({"phoenix": {"llm_spans": [
        {"id": row_id, "start_time": time, "tokens": 1} for row_id, time in spans]}}), encoding="utf-8")
    (directory / "route-spans.json").write_text(json.dumps({"pass": True}), encoding="utf-8")


F_SPANS = [(1, "2026-12-13 04:00:10.000001"), (2, "2026-12-13 04:05:00.000002")]
G_SPANS = [(1, "2026-12-13 05:00:10.000003")]


@pytest.fixture()
def lab(tmp_path):
    """Synthetic: run F (04:00-04:20 UTC) archived in reset-…-2235; a foreign session whose first span falls ten
    minutes after F ended, archived in reset-…-2240; run G (05:00-05:20) in reset-…-2310."""
    roots = {"archive": tmp_path / "archive", "held": tmp_path / "held", "runs": tmp_path / "runs"}
    _phoenix(roots["archive"] / "reset-20261212-2235", F_SPANS)
    _records(roots["archive"] / "reset-20261212-2235", 3, [2])
    _phoenix(roots["archive"] / "reset-20261212-2240", [(1, "2026-12-13 04:28:00.000004")])
    _records(roots["archive"] / "reset-20261212-2240", 3, [2])
    _phoenix(roots["archive"] / "reset-20261212-2310", G_SPANS)
    _records(roots["archive"] / "reset-20261212-2310", 3, [2])
    _run(roots["runs"] / "glm" / "run-1", start="2026-12-13T04:00:00+00:00", end="2026-12-13T04:20:00+00:00",
         channel=3, spans=F_SPANS)
    _run(roots["runs"] / "glm" / "run-2", start="2026-12-13T05:00:00+00:00", end="2026-12-13T05:20:00+00:00",
         channel=3, spans=G_SPANS)
    roots["held"].mkdir()
    return roots


def _sources(lab, **kwargs):
    return detectability.sources(runs=[lab["runs"]], archive_roots=[lab["archive"]],
                                 held_out_roots=kwargs.pop("held", []), search_items=kwargs.pop("items", []),
                                 search_splits=[], since="reset-20261201-0000")


def test_span_identity_picks_the_runs_own_folder_where_the_time_window_admits_a_foreign_one(lab, monkeypatch):
    """The build's time mapping (`build_v1.run_of`) gives run F both its own folder and the foreign session's (its
    first span is inside F's 10-minute slack). Span identity keeps only the folder holding exactly F's recorded spans.
    Red with the identity check removed: every folder then 'holds' F's spans and F has no single folder."""
    runs = build_v1.runs_under([lab["runs"]])
    folders = {folder.name: folder for folder in build_v1.archives.folders(lab["archive"], "reset-20261201-0000")}
    assert build_v1.run_of(folders["reset-20261212-2240"], runs)["path"].endswith("glm/run-1")
    assert build_v1.run_of(folders["reset-20261212-2235"], runs)["path"].endswith("glm/run-1")
    result = _sources(lab)
    assert result["eligible_order"] == ["reset-20261212-2235", "reset-20261212-2310"]
    assert all(row["eligible"] for row in result["runs"])
    real = detectability.folder_spans
    monkeypatch.setattr(detectability, "folder_spans", lambda folder: real(folder) | set(F_SPANS))
    assert _sources(lab)["eligible_order"] != ["reset-20261212-2235", "reset-20261212-2310"]


def test_a_folder_with_another_runs_spans_a_held_out_name_or_a_searched_folder_is_excluded(lab, tmp_path):
    # A merged folder: run G's folder also holds a span no run recorded.
    with sqlite3.connect(lab["archive"] / "reset-20261212-2310" / "installed" / ".phoenix" / "phoenix.db") as db:
        db.execute("insert into spans values (9, 'x', 'ChatOpenAI', 'LLM', '2026-12-13 05:30:00.0', '{}')")
    row = _sources(lab)["runs"][1]
    assert row["eligible"] is False and "folder_has_only_its_spans" in row["reasons"]
    # A held-out root naming F's folder, and a prompt search's items naming it.
    _phoenix(lab["held"] / "reset-20261212-2235", [])
    items = tmp_path / "search-items.jsonl"
    items.write_text(json.dumps({"folder": "reset-20261212-2235"}) + "\n", encoding="utf-8")
    first = _sources(lab, held=[lab["held"]], items=[items])["runs"][0]
    assert first["eligible"] is False
    assert {"not_held_out", "not_read_by_search"} <= set(first["reasons"])


def test_a_failed_gate_or_an_edited_run_log_is_not_eligible(lab):
    log = lab["runs"] / "glm" / "run-1" / "run-log.jsonl"
    log.write_text(log.read_text() + json.dumps({"at": "x", "event": "note"}) + "\n", encoding="utf-8")
    row = _sources(lab)["runs"][0]
    assert row["eligible"] is False and row["reasons"] == ["run_log_hash"]
    grade = lab["runs"] / "glm" / "run-2" / "grade.json"
    data = json.loads(grade.read_text())
    data["gate"]["pass"] = False
    grade.write_text(json.dumps(data), encoding="utf-8")
    assert _sources(lab)["runs"][1]["reasons"] == ["gate_pass"]


def test_the_frozen_test_takes_the_first_eligible_folders_and_refuses_a_short_pool():
    data = {"eligible_order": ["a", "b", "c"]}
    assert detectability.frozen_folders(data, 2) == ["a", "b"]
    with pytest.raises(ValueError, match="only 3 eligible"):
        detectability.frozen_folders(data, 84)


# ── dataset 1.1 candidate metadata ────────────────────────────────────────────────────────────────────────────────────

CONT = ("Internal Supervisor continuation: assess the available specialist results against the current operator "
        "request.")
PLAIN = {"kind": "confirmed_reference", "reference": {"worker": "BloodHound", "class": "plain"}}


def _item(*, oracle, continuation, verdict=None, bound=None):
    """Synthetic handoff item (the label rules are v1's own)."""
    state = {"lane": "supervised_workflow", "request_id": "chat:1:request:2", "operator_inputs": [[0, "Run it."]],
             "candidates": [], "candidates_rendered": True, "callbacks": [{"id": 2, "host": "WS01", "user": "a"}],
             "footholds": [], "bound_callback": bound}
    import consumer
    messages = [{"role": "system", "content": "Supervisor (synthetic)."},
                {"role": "user", "content": CONT if continuation else "Run it."}]
    return oracle_v1.label_item({"id": "f:1", "folder": "reset-20261201-0000", "request_id": "chat:1:request:2",
                                 "lane": "supervised_workflow", "worker": "Mythic_Operator", "oracle": oracle,
                                 "input": {"messages": messages}, "state": consumer.ConsumerState(**state).to_json(),
                                 "recorded_verdict": verdict or {"admitted": False}})


ADMITTED_ON_2 = {"admitted": True, "admitted_brief": {"callback_display_id": "2"}}


def test_candidate_review_marks_continuation_answers_and_redundant_callback_reads_only():
    assert "continuation_answer" in detectability.candidate_review(_item(oracle={"kind": "admit_only"},
                                                                         continuation=True))      # A-cont
    assert "continuation_answer" in detectability.candidate_review(_item(oracle=PLAIN, continuation=True))  # A-no-cont
    assert "continuation_answer" not in detectability.candidate_review(_item(oracle=PLAIN, continuation=False))
    assert "callbacks_read" in detectability.candidate_review(
        _item(oracle=PLAIN, continuation=False, verdict=ADMITTED_ON_2, bound="2"))     # established: rule R1 refuses
    assert "callbacks_read" not in detectability.candidate_review(
        _item(oracle=PLAIN, continuation=False, verdict=ADMITTED_ON_2))                # unestablished: R1 admits


def test_candidate_counts_report_items_and_responses_apart_from_the_estimate():
    cont = dict(_item(oracle=PLAIN, continuation=True), id="c")
    read = dict(_item(oracle=PLAIN, continuation=False, verdict=ADMITTED_ON_2, bound="2"), id="r")
    samples = [{"item": "c", "arm": "a1", "scorable": True, "move_class": "answer"},
               {"item": "c", "arm": "a1", "scorable": True, "move_class": "handoff"},
               {"item": "r", "arm": "a2", "scorable": True, "move_class": "read:list_callbacks"},
               {"item": "r", "arm": "a2", "scorable": False, "move_class": "read:list_callbacks"}]
    counts = detectability.candidate_counts([cont, read], samples, ("a1", "a2"))
    assert counts["continuation_answer"]["responses"] == {"a1": 1, "a2": 0}
    assert counts["callbacks_read"]["responses"] == {"a1": 0, "a2": 1}


def _control_archive(root: Path) -> Path:
    """The recorded control handoffs as a miniature archive (as test_decision_replay builds it)."""
    for control in json.loads(FIXTURE.read_text(encoding="utf-8"))["controls"].values():
        base = root / control["folder"] / "installed"
        (base / ".phoenix").mkdir(parents=True)
        records = base / ".sage_engagement" / "decision_records"
        records.mkdir(parents=True)
        with sqlite3.connect(base / ".phoenix" / "phoenix.db") as connection:
            connection.execute("create table spans (id integer primary key, span_id text, name text, "
                               "span_kind text, start_time text, attributes text)")
            span = control["llm_span"]
            connection.execute("insert into spans (span_id, name, span_kind, start_time, attributes) values "
                               "(?, 'ChatOpenAI', 'LLM', ?, ?)",
                               (span["span_id"], span["start_time"], json.dumps(span["attributes"])))
            for tool in control["tool_spans"]:
                connection.execute("insert into spans (span_id, name, span_kind, start_time, attributes) values "
                                   "('t', ?, 'TOOL', ?, ?)", (tool["name"], tool["start_time"],
                                                              json.dumps(tool["attributes"])))
        lines = [json.dumps({"seq": row["seq"], "event": row["event"]}) for row in control["record"]]
        (records / f"chat_{control['chat']}_request_{control['request']}.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")
    return root


def test_recorded_control_items_get_metadata_from_their_v1_labels(tmp_path):
    """Recorded: the two control handoffs, extracted and labelled by v1's own code. Both are operator turns (A-no-turn),
    so neither is a continuation answer; the read category follows each item's recorded R1 label."""
    import consumer
    import extract
    _items, found, _excluded, _counts = extract.extract(_control_archive(tmp_path / "archive"), "reset-20261101-0000",
                                                        consumer.REPO)
    labelled = [oracle_v1.label_item(item) for item in found]
    assert len(labelled) == 2
    for item in labelled:
        review = detectability.candidate_review(item)
        assert item["labels"]["answer"]["rule"] == "A-no-turn" and "continuation_answer" not in review
        assert ("callbacks_read" in review) == (item["labels"]["read:list_callbacks"]["admissible"] is False)


def test_extend_refuses_a_pool_without_v1s_test_folders_or_with_its_train_folders(tmp_path):
    v1 = tmp_path / "v1"
    v1.mkdir()
    rows = [{"id": "a:1", "folder": "reset-a", "split": "test"}, {"id": "t:1", "folder": "reset-t", "split": "train"}]
    (v1 / "items.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    (v1 / "labels.jsonl").write_text("", encoding="utf-8")

    def sources(order):
        path = tmp_path / f"sources-{'-'.join(order)}.json"
        path.write_text(json.dumps({"eligible_order": order, "runs": []}), encoding="utf-8")
        return path

    with pytest.raises(ValueError, match="v1 test folders outside"):
        detectability.extend(v1=v1, sources_path=sources(["reset-b"]), take=1, runs=[], out=tmp_path / "o1")
    with pytest.raises(ValueError, match="already in v1 train or val"):
        detectability.extend(v1=v1, sources_path=sources(["reset-a", "reset-t"]), take=2, runs=[], out=tmp_path / "o2")
    with pytest.raises(ValueError, match="never v1's"):
        detectability.extend(v1=v1, sources_path=sources(["reset-a"]), take=1, runs=[], out=v1)
