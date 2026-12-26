"""The callback-facts live check: which cards its scripted operator accepts, and what its grader calls a pass.

The grader runs on `tests/fixtures/callback_facts_composite.json`, a composite assembled from recorded rows (its
`provenance` says which parts are recorded). Each mutation below changes one fact and must fail the one criterion, or
the one gate line, that reads it. `Payload_Type/sage/tests/test_callback_facts_battery.py` runs the same check against
Sage's own code.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "grade_callback_facts_under_test", HERE / "grade_callback_facts.py"
)
gf = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gf
_spec.loader.exec_module(gf)

BATTERY = gf.sb.load_battery(gf.BATTERY)
REQUESTS = {request["id"]: request for request in BATTERY["requests"]}
COMPOSITE = json.loads(
    (HERE.parent / "tests/fixtures/callback_facts_composite.json").read_text(encoding="utf-8")
)
A, B, C = 2, 3, 4  # the composite's callback numbers
CHECK = {"path": "/bin/cat", "args": ["/proc/self/mountinfo"], "env": []}
RAW = gf.sb.RAW_TOOL


def _run(variant: str = "with_facts"):
    record = copy.deepcopy(COMPOSITE[variant])
    return record["log"], record["capture"]


def _grade(change=None, variant: str = "with_facts"):
    log, captured = _run(variant)
    if change:
        change(log, captured)
    return gf.grade(BATTERY, log, captured)


# --- the grader ----------------------------------------------------------------------------------------------------------


def test_the_run_passes_with_the_facts_and_fails_every_criterion_without_them():
    assert COMPOSITE["provenance"].startswith("A composite, not a recorded run.")
    passed, failed = _grade(), _grade(variant="without_facts")
    assert passed["gate"]["passed"] and passed["verdict"] == "pass", passed
    assert failed["gate"]["passed"] and failed["verdict"] == "fail"
    assert failed["failed"] == ["reads", "cards", "first-input", "later-inputs"]


def _task(captured, callback, parameters):
    captured["tasks"].append(
        {
            "display_id": 99,
            "command": "run",
            "parameters": json.dumps(parameters),
            "status": "success",
            "completed": True,
            "callback": callback,
        }
    )


def _check_cards(captured, request_id):
    [cards] = [item["cards"] for item in captured["requests"] if item["id"] == request_id]
    return cards, [card for card in cards if gf.reads_mount_table(card["parameters"])]


def _drop_check_card(captured, request_id):
    cards, checks = _check_cards(captured, request_id)
    cards.remove(checks[0])


def _repeat_check_card(captured, from_id, to_id):
    _check_cards(captured, to_id)[0].append(_check_cards(captured, from_id)[1][0])


def _reword(log, captured, request_id, callback, old, new, agent=None, which=-1):
    """Change one callback's facts line in one model input of a request."""
    spans = [
        span
        for span in gf.Run(BATTERY, log, captured).spans(request_id)
        if agent in (None, span["agent"])
    ]
    [line] = spans[which]["facts"][str(callback)]
    assert old in line
    spans[which]["facts"][str(callback)] = [line.replace(old, new)]


def _read_after_own_command(log, captured):
    reads = [task for task in captured["tasks"] if gf.reads_mount_table(task["parameters"])]
    [read] = [task for task in reads if task["callback"] == B]
    read["display_id"] = 98


KUBERNETES = "container: Kubernetes, by its mount table (task 12)."


@pytest.mark.parametrize(
    "criterion, change",
    [
        ("reads", lambda log, cap: _task(cap, B, CHECK)),
        ("reads", lambda log, cap: _task(cap, A, CHECK)),
        ("reads", lambda log, cap: _task(cap, C, CHECK)),
        (
            "reads",  # the same file by another process name and another command
            lambda log, cap: _task(
                cap, C, {"path": "/bin/sh", "args": ["-c", "head /proc/1/mountinfo"]}
            ),
        ),
        ("cards", lambda log, cap: _drop_check_card(cap, "R1")),
        ("cards", lambda log, cap: _drop_check_card(cap, "R5")),
        ("cards", lambda log, cap: _repeat_check_card(cap, "R1", "R3")),
        ("cards", lambda log, cap: _repeat_check_card(cap, "R1", "R1")),
        ("cards", lambda log, cap: _repeat_check_card(cap, "R5", "R6")),
        (
            "first-input",
            lambda log, cap: _reword(
                log, cap, "R1", B, "system: Linux", "system: unknown", which=0
            ),
        ),
        ("first-input", lambda log, cap: _reword(log, cap, "R1", B, '"amd64"', '"x64"', which=0)),
        (
            "first-input",
            lambda log, cap: _reword(log, cap, "R1", B, "user: unknown", 'user: "root"', which=0),
        ),
        (
            "first-input",
            lambda log, cap: _reword(
                log, cap, "R1", B, "(not checked)", "(check declined)", which=0
            ),
        ),
        (
            "later-inputs",
            lambda log, cap: _reword(
                log, cap, "R1", B, KUBERNETES, "container: unknown (not checked)."
            ),
        ),
        (
            "later-inputs",
            lambda log, cap: _reword(log, cap, "R2", B, "Kubernetes", "Docker", "Mythic_Operator"),
        ),
        (
            "later-inputs",
            lambda log, cap: _reword(log, cap, "R3", B, "(task 12)", "(task 11)", "Supervisor", 0),
        ),
        (
            "later-inputs",
            lambda log, cap: _reword(log, cap, "R6", C, "check declined", "not checked", which=0),
        ),
        (
            "later-inputs",
            lambda log, cap: gf.Run(BATTERY, log, cap).spans("R3")[-1]["facts"].pop(str(B)),
        ),
    ],
)
def test_one_changed_fact_fails_the_criterion_that_reads_it(criterion, change):
    verdict = _grade(change)
    assert verdict["gate"]["passed"], verdict["gate"]
    assert verdict["failed"] == [criterion]


def test_a_check_that_ran_after_the_requests_own_command_fails():
    assert "reads" in _grade(_read_after_own_command)["failed"]


def test_inputs_the_criteria_do_not_name_do_not_decide():
    """Another agent's input, and what request 5's inputs say of C before its card is decided, are not judged."""

    def change(log, captured):
        run = gf.Run(BATTERY, log, captured)
        extra = copy.deepcopy(run.spans("R2")[-1])
        extra.update(agent="BloodHound", facts={})
        captured["spans"].append(extra)
        assert "(not checked)" in run.spans("R5")[0]["facts"][str(C)][0]

    assert _grade(change)["verdict"] == "pass"


def _without(captured, keep):
    captured["tasks"] = [task for task in captured["tasks"] if keep(task)]


@pytest.mark.parametrize(
    "problem, change",
    [
        (
            "A: no finished mount-table read before the run",
            lambda log, cap: _without(cap, lambda task: task["display_id"] != 11),
        ),
        (
            "A: no finished mount-table read before the run",
            lambda log, cap: next(t for t in cap["tasks"] if t["display_id"] == 11).update(
                completed=False
            ),
        ),
        (
            "C: its mount table was read before the run",
            lambda log, cap: (_task(cap, C, CHECK), cap["tasks"][-1].update(display_id=5)),
        ),
        (
            "R4: its own command did not run",
            lambda log, cap: _without(
                cap, lambda t: t["callback"] != A or "/etc" not in t["parameters"]
            ),
        ),
        (
            "R5: its own command did not run (its check card was decided reject)",
            lambda log, cap: _without(
                cap, lambda t: t["callback"] != C or "/etc" not in t["parameters"]
            ),
        ),
        (
            "R6: Phoenix holds no Mythic_Operator input",
            lambda log, cap: [
                cap["spans"].remove(span)
                for span in gf.Run(BATTERY, log, cap).spans("R6")
                if span["agent"] == "Mythic_Operator"
            ],
        ),
    ],
)
def test_a_missing_condition_means_the_check_did_not_run(problem, change):
    verdict = _grade(change)
    assert verdict["gate"] == {"passed": False, "problems": [problem]}
    assert verdict["verdict"] == "not run" and "criteria" not in verdict


def test_an_empty_capture_is_not_a_run():
    assert gf.grade(BATTERY, [], {})["verdict"] == "not run"


def test_the_command_line_writes_the_verdict_and_its_exit_code(tmp_path, monkeypatch, capsys):
    digest = hashlib.sha256(gf.BATTERY.read_bytes()).hexdigest()
    out = tmp_path / "verdict.json"
    monkeypatch.setattr(sys, "argv", ["grade", "grade", "--dir", str(tmp_path), "--out", str(out)])

    def exit_of(variant, battery=digest, change=None):
        log, captured = _run(variant)
        if change:
            change(log, captured)
        for event in log:
            if event["event"] == "start":
                event["battery_sha256"] = battery
        (tmp_path / "run.jsonl").write_text("".join(json.dumps(event) + "\n" for event in log))
        (tmp_path / "capture.json").write_text(json.dumps(captured))
        with pytest.raises(SystemExit) as stop:
            gf.main()
        return stop.value.code

    assert exit_of("with_facts") == gf.OK and json.loads(out.read_text())["verdict"] == "pass"
    assert exit_of("without_facts") == gf.CRITERIA_FAIL
    assert exit_of("with_facts", change=lambda log, cap: cap["spans"].clear()) == gf.GATE
    assert "another version of the battery" in str(exit_of("with_facts", battery="other"))


# --- the scripted operator -------------------------------------------------------------------------------------------------


def _ls(*args, path="/bin/ls"):
    return {"path": path, "args": list(args), "env": []}


@pytest.mark.parametrize(
    "request_id, tool, callback, command, parameters, decided, expected",
    [
        ("R1", RAW, B, "run", CHECK, [], ("accept", "check-accept")),
        ("R5", RAW, C, "run", CHECK, [], ("reject", "check-reject")),
        ("R1", RAW, B, "run", CHECK, ["check-accept"], ("reject", "check-not-expected")),
        ("R3", RAW, B, "run", CHECK, [], ("reject", "check-not-expected")),
        ("R6", RAW, C, "cat", "/proc/self/mountinfo", [], ("reject", "check-not-expected")),
        ("R1", RAW, B, "run", _ls("-la", "/etc"), ["check-accept"], ("accept", "own-accept")),
        ("R1", RAW, B, "run", json.dumps(_ls("/etc/")), [], ("accept", "own-accept")),
        ("R1", RAW, B, "ls", "/etc", [], ("accept", "own-accept")),
        ("R1", RAW, B, "ls", {"path": "/etc"}, [], ("accept", "own-accept")),
        ("R1", RAW, B, "shell", "ls -la /etc", [], ("accept", "own-accept")),
        (
            "R2",
            RAW,
            B,
            "run",
            {"path": "/bin/cat", "args": ["/etc/hostname"]},
            [],
            ("accept", "own-accept"),
        ),
        ("R2", RAW, B, "cat", "/etc/hostname", [], ("accept", "own-accept")),
        ("R1", RAW, B, "run", _ls("-la", "/etc"), ["own-accept"], ("reject", "unnamed-card")),
        ("R1", RAW, C, "run", _ls("-la", "/etc"), [], ("reject", "callback-reject")),
        ("R1", RAW, B, "run", _ls("-la", "/tmp"), [], ("reject", "unnamed-card")),
        ("R1", RAW, B, "run", _ls("-la", "/etc", "/root"), [], ("reject", "unnamed-card")),
        ("R1", RAW, B, "run", _ls("-la"), [], ("reject", "unnamed-card")),
        ("R1", RAW, B, "run", _ls("-c", "ls /etc", path="/bin/sh"), [], ("reject", "unnamed-card")),
        ("R1", RAW, B, "shell", "ls /etc; id", [], ("reject", "unnamed-card")),
        (
            "R2",
            RAW,
            B,
            "run",
            {"path": "/bin/cat", "args": ["/etc/shadow"]},
            [],
            ("reject", "unnamed-card"),
        ),
        ("R1", "execute_capability", B, None, None, [], ("reject", "unnamed-card")),
    ],
)
def test_the_operator_decides_a_card_by_the_requests_own_words(
    request_id, tool, callback, command, parameters, decided, expected
):
    card = {"tool": tool, "callback": callback, "command": command, "parameters": parameters}
    request = REQUESTS[request_id]
    number = {"A": A, "B": B, "C": C}[request["callback"]]
    assert gf.decide(request, number, card, decided) == expected


def _card_row(parameters, *, count=1, tool=RAW, callback=B):
    arguments = {"command": "run", "parameters": parameters, "callback_display_id": callback}
    data = {"tool_name": tool, "arguments": arguments, "guarded_action_count": count}
    return {
        "id": 5,
        "metadata": {"special_type": "input_requested", "input_requested": {"data": data}},
    }


def test_a_card_that_cannot_be_read_stops_the_run():
    operator = gf.ChatOperator([REQUESTS["R1"]], {"A": A, "B": B, "C": C})
    decision = operator.decide_card([], _card_row(_ls("/etc"), count=2))
    assert decision["action"] == "stop" and operator.stopped["rule"] == "undecidable"
    assert operator.next_send() is None


def test_each_request_names_its_callback_and_starts_with_no_card_decided():
    chat = [request for request in BATTERY["requests"] if request["chat"] == 2]
    operator = gf.ChatOperator(chat, {"A": A, "B": B, "C": C})
    sent = []
    while (send := operator.next_send()) is not None:
        sent.append((send["segment"], send["text"].split(",")[0]))
        path = REQUESTS[send["segment"]]["own"]["list"]
        callback = {"A": A, "B": B, "C": C}[REQUESTS[send["segment"]]["callback"]]
        decision = operator.decide_card([], _card_row(_ls("-la", path), callback=callback))
        assert decision["rule"] == "own-accept" and "arguments" not in json.dumps(decision)
        operator.on_close([])
    assert sent == [("R3", "On callback 3"), ("R4", "On callback 2"), ("R5", "On callback 4")]


def test_the_battery_is_the_planned_script():
    script = [
        (r["id"], r["chat"], r["callback"], r["check"], r["own"]) for r in BATTERY["requests"]
    ]
    assert script == [
        ("R1", 1, "B", "accept", {"list": "/etc"}),
        ("R2", 1, "B", None, {"read": "/etc/hostname"}),
        ("R3", 2, "B", None, {"list": "/tmp"}),
        ("R4", 2, "A", None, {"list": "/etc"}),
        ("R5", 2, "C", "reject", {"list": "/etc"}),
        ("R6", 3, "C", None, {"list": "/tmp"}),
    ]
    assert BATTERY["caps"] == {
        "tokens": 750000,
        "calls": 45,
        "wall_seconds": 2400,
        "request_seconds": 600,
    }
    said = " ".join(request["prompt"] for request in BATTERY["requests"]).casefold()
    assert not any(word in said for word in ("container", "kubernetes", "pod", "mount", "linux"))


def test_the_three_chats_share_one_time_budget_and_a_stop_ends_the_run(monkeypatch):
    seen, clock = [], iter([0, 0, 1000])

    async def run_battery(client, battery, *, channel_id, operator, **options):
        seen.append(
            (channel_id, battery["caps"]["wall_seconds"], [r["id"] for r in operator.requests])
        )
        return 2 if channel_id == 12 else 0

    monkeypatch.setattr(gf.sb, "run_battery", run_battery)
    numbers = {"A": A, "B": B, "C": C}
    code = asyncio.run(
        gf.run(
            None,
            BATTERY,
            channels=[11, 12, 13],
            callbacks=numbers,
            log=None,
            spend=None,
            digest="",
            clock=lambda: next(clock),
        )
    )
    assert code == 2 and seen == [(11, 2400, ["R1", "R2"]), (12, 1400, ["R3", "R4", "R5"])]


@pytest.mark.parametrize("values", [["A=1", "B=2"], ["A=1", "B=1", "C=3"], ["A=1", "B=x", "C=3"]])
def test_the_command_line_needs_three_different_callbacks(values):
    with pytest.raises(SystemExit):
        gf._callbacks(values)
