"""Offline checks for the completion-handler check's evaluator parser and grading (no Mythic, no container).

Every row here is synthetic: hand-built in the shape Mythic 4.0.12 writes (`taskCompletionMessage`,
`mythic-docker/src/rabbitmq/utils.go:805` at d8a94943), labelled per test. They prove the verifier's branches, not
Mythic's or Sage's behavior.
"""

from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_completion_handler_state.py"
SPEC = importlib.util.spec_from_file_location("check_completion_handler_state", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

FN = "parse_credentials_dcsync"
STARTED = f"\n[Mythic task completion: {FN}; task 31] started\n"
FINISHED = f"\n[Mythic task completion: {FN}; task 31] finished\n"
DISPATCH = (f"\n[Mythic task completion: {FN}; task 31] dispatch failed: failed 3 times to send to queue "
            "apollo_pt_task_completion_function; retry the handler.\n")


def _row(stdout: str, stderr: str = "", *, started=True, done=True, status="success", fn=FN) -> dict:
    """Synthetic task row in the evaluator's SELECT shape."""
    return {"id": 77, "display_id": 31, "status": status, "completed": True, "fn": fn, "started": started,
            "done": done, "sfn": "", "gfn": "", "stdout": stdout, "stderr": stderr, "responses": 2}


def _control() -> dict:
    return check.bracket({"id": 80, "display_id": 40, "status": "success", "completed": True, "fn": "", "sfn": "",
                          "gfn": "", "stdout": "", "stderr": "", "responses": 1})


def test_lines_count_mythic_lines_only_and_drop_handler_text():
    # Synthetic: a finished attempt whose handler appended its own text, then a retry in flight.
    stdout = STARTED + FINISHED + "handler says [Mythic task completion: x; task 31] finished\n" + STARTED
    read = check.bracket(_row(stdout, done=False))
    assert read["counts"] == {"started": 2, "finished": 1, "failed": 0}
    assert all("handler says" not in line for line in read["lines"]["stdout"])


def test_lines_reject_another_task_and_another_function():
    # Synthetic near-matches: a line for task 32, and one for another function on task 31.
    other = f"\n[Mythic task completion: {FN}; task 32] finished\n[Mythic task completion: other; task 31] finished\n"
    read = check.bracket(_row(STARTED + other, done=False))
    assert read["counts"] == {"started": 1, "finished": 0, "failed": 0}


def test_restart_line_naming_the_database_id_counts_as_a_failure():
    # Synthetic: Mythic's restart line names the row's database id (utils.go:821-836), here 77.
    stderr = f"\n[Mythic task completion: {FN}; task 77] incomplete after server restart; retry the handler.\n"
    read = check.bracket(_row(STARTED, stderr, done=False))
    assert read["counts"] == {"started": 1, "finished": 0, "failed": 1}


def test_failure_line_keeps_only_mythic_text():
    stderr = DISPATCH + "handler stderr that must not be kept\n"
    read = check.bracket(_row(STARTED, stderr, done=False))
    assert read["lines"]["stderr"] == [DISPATCH.strip()]


def test_phase_gates():
    p0 = check.bracket(_row(STARTED + FINISHED))
    p1 = check.bracket(_row(STARTED + FINISHED + STARTED, done=False))
    p2 = check.bracket(_row(STARTED + FINISHED + STARTED, DISPATCH, done=False))
    assert all(check.gate_t("P0", p0).values())
    assert all(check.gate_t("P1", p1).values())
    assert all(check.gate_t("P2", p2, previous_failures=0).values())
    assert not all(check.gate_t("P1", p2).values())  # attempt already closed
    assert not all(check.gate_t("P2", p1, previous_failures=0).values())  # no failure yet
    assert not all(check.gate_t("P2", p2, previous_failures=1).values())  # a stale failure only
    assert not all(check.gate_t("P1", check.bracket(_row(STARTED + STARTED, done=False, status="error"))).values())
    assert all(check.gate_c(_control()).values())
    assert not all(check.gate_c(check.bracket(_row(STARTED + FINISHED))).values())


def _phase(phase: str, t_read: dict, measured_t: dict, *, reconcile: str = "") -> dict:
    record = {"task_id": 31, "brackets": [{"T": t_read, "C": _control()}] * 2,
              "measured": {"T": measured_t, "C": copy.deepcopy(check.FINISHED)}}
    if phase == "P1":
        record["reconcile"] = {"status": "complete", "reply": reconcile}
    return record


def _run(*, p1=None, p2=None, totals=None) -> dict:
    p0 = check.bracket(_row(STARTED + FINISHED))
    in_flight = check.bracket(_row(STARTED + FINISHED + STARTED, done=False))
    failed = check.bracket(_row(STARTED + FINISHED + STARTED, DISPATCH, done=False))
    p3 = check.bracket(_row(STARTED + FINISHED + STARTED + STARTED + FINISHED, DISPATCH))
    return {"phases": {
        "P0": _phase("P0", p0, copy.deepcopy(check.FINISHED)),
        "P1": _phase("P1", in_flight, p1 if p1 is not None else copy.deepcopy(check.IN_FLIGHT),
                     reconcile="- 31: not added, task not terminal."),
        "P2": _phase("P2", failed, p2 if p2 is not None else copy.deepcopy(check.FAILED)),
        "P3": _phase("P3", p3, copy.deepcopy(check.FINISHED)),
    }, "totals": totals or {"reissues": 2, "apollo_stopped_seconds": 70, "seconds": 200, "llm_spans": 0,
                            "new_tasks": 0}}


def test_branch_shaped_run_passes():
    assert check.grade_run(_run())["verdict"] == "pass"


def test_dev_shaped_run_fails_only_p1_and_p2():
    # Synthetic dev readings: status text says success, so every reader reports a finished task in P1 and P2.
    graded = check.grade_run(_run(p1=copy.deepcopy(check.FINISHED), p2=copy.deepcopy(check.FINISHED)))
    assert graded["verdict"] == "fail"
    assert all(graded["phases"]["P0"]["criteria"].values()) and all(graded["phases"]["P3"]["criteria"].values())
    assert not any(v for k, v in graded["phases"]["P1"]["criteria"].items() if k in check.READERS and k != "r2")
    assert not graded["phases"]["P2"]["criteria"]["r1"]


def test_missing_phase_or_failed_control_is_not_run():
    run = _run()
    del run["phases"]["P3"]
    assert check.grade_run(run)["verdict"] == "not run"
    run = _run()
    run["phases"]["P2"]["measured"]["C"]["r1"] = {"class": "unknown", "settling": True}
    assert check.grade_run(run)["verdict"] == "not run"


def test_reconcile_line_and_ceilings():
    run = _run()
    run["phases"]["P1"]["reconcile"]["reply"] = "- 31: already recorded (row #4)."
    assert check.grade_run(run)["phases"]["P1"]["criteria"]["reconcile_refuses_in_flight"] is False
    run = _run(totals={"reissues": 2, "apollo_stopped_seconds": 70, "seconds": 200, "llm_spans": 1, "new_tasks": 0})
    assert check.grade_run(run)["verdict"] == "fail"
    run = _run()
    run["phases"]["P1"]["reconcile"]["status"] = "error"
    assert check.grade_run(run)["verdict"] == "not run"


def test_reader_error_is_not_a_match():
    run = _run(p1={**copy.deepcopy(check.IN_FLIGHT), "r6": {"error": "TimeoutError"}})
    assert check.grade_run(run)["phases"]["P1"]["criteria"]["r6"] is False
