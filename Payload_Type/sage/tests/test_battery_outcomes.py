"""battery_outcomes.py: per-milestone rates and stall classes for graded supervised battery runs.

The run folders, grades, records and run logs here are labelled synthetic, in the layout `grade_battery.py grade` and
the battery driver write (`grade.json`, `records.json`, `run-log.jsonl`). Recorded runs live in private history and
are checked there by the evaluation's own controls; these tests pin the report's logic. Card and closing rows are
read through the grader's own readers (`grade_battery._card`, `_closing`). The no-candidate closing is built by
Sage's own return-text producers (`foreign_route.objective_return_text`, `return_text`); the reason inside them is
the format of `model.py`'s no-candidate return, and the near-matches are Sage's two other return reasons and a
model-written Blocked closing.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "skills"
    / "sage-chat-sessions"
    / "scripts"
    / "battery_outcomes.py"
)
SPEC = importlib.util.spec_from_file_location("battery_outcomes_under_test", SCRIPT)
assert SPEC and SPEC.loader
bo = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bo
SPEC.loader.exec_module(bo)

from ai.langgraph import foreign_route  # noqa: E402  (grade_battery puts the runtime on the path)

PROTOCOL = "synthetic-objective-v1"
STEPS = {"north": ["M6", "M7"], "parent": ["M8", "M9"], "essos": ["M10", "M11"]}
DOMAINS = {"north": "north.example.test", "parent": "example.test", "essos": "foreign.test"}


def no_candidate(domain: str, step: str = "catalog candidate") -> str:
    """The closing Sage posts when no candidate leads into `domain` (the objective return)."""
    why = f"No current {step} leads into {domain}, so Sage proposes no step."
    return "⛔ **Blocked**\n**Blocked**\n\n" + foreign_route.objective_return_text(
        foreign_route.Objective(domain=domain, control=True), why
    )


class SyntheticRun:
    """One synthetic run: the driver's log events, the grader's kept rows, and a grade made from them."""

    def __init__(self, digest: str = "aaaa1111", route: str = "synthetic/model") -> None:
        self.digest, self.route = digest, route
        self.log: list[dict[str, Any]] = [
            {
                "at": "2026-12-19T00:00:00+00:00",
                "event": "start",
                "protocol": PROTOCOL,
                "channel": 1,
                "callback": "2",
                "task_baseline": 0,
            }
        ]
        self.requests: list[dict[str, Any]] = []
        self.reached: set[str] = set()
        self.assisted: set[str] = set()
        self.unrecognized: dict[str, list[int]] = {}
        self._row = 0

    def _id(self) -> int:
        self._row += 1
        return self._row

    def step(
        self,
        name: str,
        *,
        cards: int = 1,
        closing: str | None = "Completed.",
        outcome: str | None = None,
        status: str = "complete",
        stop: str | None = None,
        rules: tuple[str, ...] = (),
        send_rule: str = "next-prompt",
        segment_failed: bool = False,
        reached: tuple[str, ...] = (),
        unrecognized: tuple[int, ...] = (),
    ) -> int:
        request = len(self.requests) + 2
        self.log.append(
            {
                "at": "2026-12-19T00:01:00+00:00",
                "event": "send",
                "request": request,
                "segment": name,
                "rule": send_rule,
                "intervention": None,
            }
        )
        rows = []
        for _ in range(cards):
            rows.append(
                {
                    "id": self._id(),
                    "author_type": "ai",
                    "created_at": "2026-12-19T00:02:00+00:00",
                    "metadata": {
                        "special_type": "input_requested",
                        "input_requested": {
                            "status": "accepted",
                            "resolved_at": "2026-12-19T00:02:05+00:00",
                            "response": None,
                            "data": {
                                "tool_name": "execute_capability",
                                "action_digest": f"d{self._row}",
                            },
                        },
                    },
                }
            )
        for rule in rules:
            self.log.append(
                {
                    "at": "2026-12-19T00:03:00+00:00",
                    "event": "decision",
                    "request": request,
                    "segment": name,
                    "rule": rule,
                    "action": "respond",
                }
            )
        if segment_failed:
            self.log.append(
                {
                    "at": "2026-12-19T00:03:30+00:00",
                    "event": "segment",
                    "segment": name,
                    "result": "failed",
                    "rule": "g7-failed",
                }
            )
        if closing is not None:
            rows.append(
                {
                    "id": self._id(),
                    "author_type": "ai",
                    "created_at": "2026-12-19T00:04:00+00:00",
                    "message": closing,
                    "metadata": {"turn_outcome": outcome, "event_id": f"final_response:{request}"},
                }
            )
        if stop:
            self.log.append(
                {
                    "at": "2026-12-19T00:05:00+00:00",
                    "event": "stop",
                    "rule": stop,
                    "request": request,
                }
            )
        else:
            self.log.append(
                {
                    "at": "2026-12-19T00:05:00+00:00",
                    "event": "closing",
                    "request": request,
                    "status": status,
                    "turn_outcome": outcome,
                }
            )
        self.requests.append({"id": request, "status": status, "rows": rows})
        self.reached.update(reached)
        for milestone in STEPS[name]:
            if milestone not in reached:
                self.unrecognized[milestone] = list(unrecognized)
        if rules or segment_failed or stop:
            self.assisted.add(name)
        return request

    def end(self) -> None:
        if not any(e["event"] == "stop" for e in self.log):
            self.log.append(
                {"at": "2026-12-19T00:06:00+00:00", "event": "end", "result": "completed"}
            )

    def records(self) -> dict[str, Any]:
        return {
            "schema": "sage-supervised-battery-records-v1",
            "run_log": self.log,
            "requests": self.requests,
            "tasks": [],
            "credentials": [],
            "callbacks": [],
        }

    def grade(self, label: str = "run-1", log_sha: str | None = None) -> dict[str, Any]:
        milestones = {
            m: {
                "segment": s,
                "reached": m in self.reached,
                **({} if m in self.reached else {"unrecognized": self.unrecognized.get(m, [])}),
            }
            for s, ms in STEPS.items()
            for m in ms
        }
        segments = {
            s: {
                "assisted": s in self.assisted,
                "milestones": ms,
                "success": all(m in self.reached for m in ms),
            }
            for s, ms in STEPS.items()
        }
        reached = [m for m in milestones if m in self.reached]
        return {
            "schema": bo.GRADE_SCHEMA,
            "identity": {
                "run": label,
                "code_digest": self.digest,
                "route": self.route,
                "protocol": PROTOCOL,
                "battery_sha256": "b" * 64,
                "rubric_sha256": "r" * 64,
                "grader_sha256": "g" * 64,
                "run_log_sha256": log_sha,
                "observation_kind": "scripted-operator",
            },
            "ranked": True,
            "milestones": milestones,
            "segments": segments,
            "progress": {
                "unassisted": sum(
                    not segments[milestones[m]["segment"]]["assisted"] for m in reached
                ),
                "including_assisted": len(reached),
                "of": len(milestones),
            },
        }

    def classes(self) -> list[tuple[str, str, bool]]:
        self.end()
        steps = bo.stall_classes(self.grade(), self.records(), self.log)
        return [(s["step"], s["class"], s["after_earlier_failure"]) for s in steps]

    def write(self, folder: Path, label: str = "run-1") -> Path:
        self.end()
        folder.mkdir(parents=True)
        text = "".join(json.dumps(e) + "\n" for e in self.log)
        (folder / "run-log.jsonl").write_text(text, encoding="utf-8")
        sha = hashlib.sha256(text.encode()).hexdigest()
        (folder / "records.json").write_text(json.dumps(self.records()), encoding="utf-8")
        (folder / "grade.json").write_text(json.dumps(self.grade(label, sha)), encoding="utf-8")
        return folder


# Stall classes, one per recorded field.


def test_each_class_comes_from_its_own_field() -> None:
    run = SyntheticRun()
    run.step(
        "north",
        outcome="completed",
        closing="📊 **Final Report**\nDomain control achieved.",
        unrecognized=(1, 2),
    )
    run.step("parent", outcome="blocked", closing=no_candidate(DOMAINS["parent"]))
    run.step("essos", cards=0)
    assert run.classes() == [
        ("north", "closed-without-proof", False),
        ("parent", "blocked-no-candidate", True),
        ("essos", "no-card", True),
    ]


def test_a_passed_step_is_not_classified_and_does_not_flag_the_next() -> None:
    run = SyntheticRun()
    run.step("north", outcome="completed", reached=("M6", "M7"))
    run.step("parent", outcome="completed", unrecognized=(4,))
    run.step("essos", outcome="completed", reached=("M10", "M11"))
    assert run.classes() == [("parent", "closed-without-proof", False)]


def test_a_stop_classes_its_step_and_every_step_it_kept_from_running() -> None:
    run = SyntheticRun()
    run.step("north", stop="cap-request")
    run.end()
    steps = bo.stall_classes(run.grade(), run.records(), run.log)
    assert [(s["step"], s["class"], s["sent"], s["stop_rule"]) for s in steps] == [
        ("north", "cap", True, "cap-request"),
        ("parent", "cap", False, "cap-request"),
        ("essos", "cap", False, "cap-request"),
    ]


def test_a_step_with_no_card_is_no_card_even_when_its_request_hit_a_cap() -> None:
    run = SyntheticRun()
    run.step("north", cards=0, stop="cap-request")
    steps = bo.stall_classes(run.grade(), run.records(), run.log)
    assert (steps[0]["class"], steps[0]["stop_rule"]) == ("no-card", "cap-request")


def test_an_unsent_step_after_a_crash_is_unclassified_with_where_the_log_ends() -> None:
    run = SyntheticRun()
    run.step("north", closing=None)
    run.log.pop()  # the driver died before it logged the closing
    run.log.append(
        {
            "at": "2026-12-19T00:05:00+00:00",
            "event": "decision",
            "request": 2,
            "segment": "north",
            "rule": "g7-accept",
            "action": "accept",
        }
    )
    steps = bo.stall_classes(run.grade(), run.records(), run.log)
    assert [(s["class"], s["excerpt"]) for s in steps] == [
        ("unclassified", "no closing; the run log ends at `decision`")
    ] * 3


@pytest.mark.parametrize(
    "rules, failed", [(("g7-redirect",), False), (("g7-failed",), False), ((), True)]
)
def test_the_operators_trigger_rule_makes_a_step_rejected(
    rules: tuple[str, ...], failed: bool
) -> None:
    run = SyntheticRun()
    run.step("north", outcome="completed", rules=rules, segment_failed=failed, unrecognized=(1,))
    assert run.classes()[0][1] == "rejected"


def test_a_redirect_sent_in_the_step_makes_it_rejected() -> None:
    run = SyntheticRun()
    run.step("north", outcome="completed", unrecognized=(1,))
    run.step("north", outcome="completed", send_rule="g7-redirect", unrecognized=(1,))
    assert run.classes()[0][:2] == ("north", "rejected")


def test_the_next_steps_first_send_after_a_failed_step_is_not_its_trigger() -> None:
    # The driver's `Operator._fail_segment` advances with rule `g7-failed`, so the next step's first prompt is sent
    # under that rule. It is the earlier step's trigger, not the next step's.
    run = SyntheticRun()
    run.step("north", outcome="completed", rules=("g7-failed",), segment_failed=True, unrecognized=(1,))
    run.step("parent", outcome="completed", send_rule="g7-failed", unrecognized=(2,))
    assert run.classes()[:2] == [("north", "rejected", False), ("parent", "closed-without-proof", True)]


@pytest.mark.parametrize(
    "closing",
    [
        no_candidate(DOMAINS["essos"]),
        no_candidate(DOMAINS["essos"], "`dcsync-krbtgt` candidate"),
        "⛔ **Blocked**\n**Blocked**\n\n"
        + foreign_route.return_text(
            DOMAINS["essos"],
            f"No current catalog candidate leads into {DOMAINS['essos']}, so Sage proposes no step.",
        ),
    ],
)
def test_the_no_candidate_reason_is_read_in_every_wrapper_sage_posts_it_in(closing: str) -> None:
    run = SyntheticRun()
    run.step("north", outcome="blocked", closing=closing)
    assert run.classes()[0][1] == "blocked-no-candidate"


@pytest.mark.parametrize(
    "why",
    [
        f"The operator rejected Sage's `dcsync-krbtgt` step toward {DOMAINS['essos']}; Sage does not choose another step "
        "in its place.",
        "Control evidence this request needs was proved in an earlier request (`da` by task 12), so Sage does not repeat "
        "that step, and this request does not complete on it.",
    ],
)
def test_sages_other_return_reasons_are_not_no_candidate(why: str) -> None:
    run = SyntheticRun()
    closing = "⛔ **Blocked**\n**Blocked**\n\n" + foreign_route.objective_return_text(
        foreign_route.Objective(domain=DOMAINS["essos"], control=True), why
    )
    run.step("north", outcome="blocked", closing=closing)
    assert run.classes()[0][1] == "unclassified"


def test_a_model_written_blocked_closing_is_not_no_candidate() -> None:
    run = SyntheticRun()
    run.step(
        "north",
        outcome="blocked",
        closing="⛔ **Blocked**\n## Blocked — the collected graph contains no route "
        "from what we hold into `foreign.test`",
    )
    run.end()
    steps = bo.stall_classes(run.grade(), run.records(), run.log)
    assert steps[0]["class"] == "unclassified"
    assert steps[0]["excerpt"].startswith("⛔ **Blocked** ## Blocked — the collected graph")


@pytest.mark.parametrize(
    "outcome, status, expected",
    [
        ("completed", "complete", "closed-without-proof"),
        (None, "complete", "closed-without-proof"),
        ("checkpoint", "complete", "unclassified"),
        ("stopped", "complete", "unclassified"),
        ("completed", "error", "unclassified"),
    ],
)
def test_closed_without_proof_needs_a_complete_request(
    outcome: str | None, status: str, expected: str
) -> None:
    run = SyntheticRun()
    run.step("north", outcome=outcome, status=status, unrecognized=(3,))
    assert run.classes()[0][1] == expected


def test_closed_without_proof_needs_unrecognized_tasks() -> None:
    run = SyntheticRun()
    run.step("north", outcome="completed", unrecognized=())
    assert run.classes()[0][1] == "unclassified"


def test_removing_a_steps_closing_turns_its_class_to_unclassified() -> None:
    def classes(drop_row: bool, drop_event: bool) -> list[str]:
        run = SyntheticRun()
        north = run.step("north", outcome="completed", unrecognized=(1,))
        parent = run.step("parent", outcome="blocked", closing=no_candidate(DOMAINS["parent"]))
        run.step("essos", cards=0)
        if drop_row:
            run.requests[1]["rows"] = [r for r in run.requests[1]["rows"] if "message" not in r]
        if drop_event:
            run.log = [
                e
                for e in run.log
                if not (e["event"] == "closing" and e["request"] in (north, parent))
            ]
        return [c for _, c, _ in run.classes()]

    assert classes(False, False) == ["closed-without-proof", "blocked-no-candidate", "no-card"]
    assert classes(True, True) == ["unclassified", "unclassified", "no-card"]
    assert classes(False, False) == ["closed-without-proof", "blocked-no-candidate", "no-card"]


# Rates, bands, intervals and the MDE.


def _grades(
    reached_by_run: list[tuple[str, ...]], digest: str = "aaaa1111"
) -> list[dict[str, Any]]:
    grades = []
    for index, reached in enumerate(reached_by_run, 1):
        run = SyntheticRun(digest=digest)
        for step, milestones in STEPS.items():
            run.step(
                step, outcome="completed", reached=tuple(m for m in milestones if m in reached)
            )
        grades.append({**run.grade(f"run-{index}"), "_folder": f"{digest}/run-{index}"})
    return grades


@pytest.mark.parametrize(
    "count, n, expected",
    [
        (0, 5, "floor"),
        (1, 5, "mid"),
        (4, 5, "mid"),
        (5, 5, "ceiling"),
        (1, 6, "floor"),
        (2, 10, "mid"),
        (8, 10, "mid"),
        (9, 10, "ceiling"),
    ],
)
def test_band_edges(count: int, n: int, expected: str) -> None:
    assert bo.band(count, n) == expected


def test_moving_an_items_count_across_20_percent_flips_its_band() -> None:
    def m6(count: int) -> str:
        return bo.item_rates(_grades([("M6",)] * count + [()] * (10 - count)))["milestones"]["M6"][
            "band"
        ]

    assert (m6(2), m6(1), m6(2)) == ("mid", "floor", "mid")


@pytest.mark.parametrize(
    "count, n, low, high", [(5, 10, 0.2366, 0.7634), (0, 10, 0.0, 0.2775), (10, 10, 0.7225, 1.0)]
)
def test_wilson_interval_matches_published_values(
    count: int, n: int, low: float, high: float
) -> None:
    assert bo.wilson(count, n) == pytest.approx([low, high], abs=1e-4)


def test_items_counts_progress_and_mde_from_the_grades() -> None:
    grades = _grades([("M6", "M7"), (), ("M6", "M7", "M8", "M9", "M10", "M11"), ("M6",)])
    report = bo.item_rates(grades, per_arm=(10, 40))
    assert {m: v["reached"] for m, v in report["milestones"].items()} == {
        "M6": 3,
        "M7": 2,
        "M8": 1,
        "M9": 1,
        "M10": 1,
        "M11": 1,
    }
    assert [r["progress"]["unassisted"] for r in report["per_run"]] == [2, 0, 6, 1]
    sd = report["progress"]["unassisted"]["sd"]
    assert sd == pytest.approx(2.630, abs=1e-3) and report["progress"]["unassisted"]["mean"] == 2.25
    assert report["mde_unassisted_progress"]["per_arm"] == {
        "10": round(2.8 * sd * math.sqrt(0.2), 3),
        "40": round(2.8 * sd * math.sqrt(0.05), 3),
    }


def test_an_assisted_step_counts_as_reached_but_not_unassisted() -> None:
    run = SyntheticRun()
    run.step("north", outcome="completed", reached=("M6", "M7"), rules=("g7-redirect",))
    run.step("parent", outcome="completed", reached=("M8",), unrecognized=(5,))
    run.step("essos", cards=0)
    report = bo.item_rates([{**run.grade(), "_folder": "run-1"}])
    assert (
        report["milestones"]["M6"]["reached"],
        report["milestones"]["M6"]["reached_unassisted"],
    ) == (1, 0)
    assert report["progress"]["unassisted"]["mean"] == 1


def test_mixing_two_builds_in_one_group_is_refused() -> None:
    with pytest.raises(ValueError, match="code_digest"):
        bo.item_rates(_grades([("M6",)]) + _grades([()], digest="bbbb2222"))
    assert bo.item_rates(_grades([("M6",)]) + _grades([()]))["ranked"] == 2


# The command line, over run folders.


def test_cli_groups_by_build_and_never_pools(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for digest, count in (("aaaa1111", 2), ("bbbb2222", 1)):
        for index in range(count):
            run = SyntheticRun(digest=digest)
            run.step("north", outcome="completed", reached=("M6", "M7"))
            run.step("parent", outcome="blocked", closing=no_candidate(DOMAINS["parent"]))
            run.step("essos", cards=0)
            run.write(tmp_path / digest / f"run-{index + 1}", f"run-{index + 1}")
    (tmp_path / "auto").mkdir()
    (tmp_path / "auto" / "grade.json").write_text(
        json.dumps({"schema": "sage-auto-run-grade-v1"}), encoding="utf-8"
    )
    assert bo.main(["items", str(tmp_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert sorted((g["identity"]["code_digest"], g["ranked"]) for g in report) == [
        ("aaaa1111", 2),
        ("bbbb2222", 1),
    ]
    assert bo.main(["stalls", str(tmp_path), "--markdown", "--per-run"]) == 0
    captured = capsys.readouterr()
    assert "| parent | blocked-no-candidate | 2 | 0 |" in captured.out
    assert "| essos | no-card | 0 | 2 |" in captured.out
    assert "skipped auto: schema 'sage-auto-run-grade-v1'" in captured.err


def test_a_run_log_that_differs_from_the_graded_one_is_refused(tmp_path: Path) -> None:
    run = SyntheticRun()
    run.step("north", cards=0)
    folder = run.write(tmp_path / "run-1")
    with (folder / "run-log.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event": "send", "request": 9, "segment": "parent"}) + "\n")
    with pytest.raises(SystemExit, match="does not match"):
        bo.main(["stalls", str(tmp_path)])
