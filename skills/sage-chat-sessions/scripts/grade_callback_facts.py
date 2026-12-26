"""Run, capture and grade the callback-facts live check: what Sage knows of a callback, and its one container check.

    grade_callback_facts.py run --dir <run> --channels <chat1> <chat2> <chat3> --callbacks A=<id> B=<id> C=<id>
        --phoenix-db <phoenix.db>
    grade_callback_facts.py capture --dir <run> --phoenix-db <phoenix.db>
    grade_callback_facts.py grade --dir <run> --out <verdict.json>

The check sends the six supervised requests of `batteries/callback-facts-v1.json` in three chats. Before the run, a task
has read the mount table of callback A, and nobody has looked at B or C. `run` needs three fresh supervised channels
(`supervised_battery.py prepare --no-bloodhound`, three times) and decides every approval card by the rule in `decide`:

- Sage's own container check (a raw task that reads the mount table) is accepted or rejected as the request says, once;
- the request's own command (a plain listing or read of the one path it names) is accepted once;
- every other card is rejected: another tool, callback, path or command, or a second one of either.

`capture` reads Mythic and Phoenix in place and writes nothing but `capture.json`: the three callbacks' records and every
task on them, each request's approval cards, and for each model call the callback facts its input carried. It keeps no
task output and no other model input. `grade` works from the files alone and exits 0 (every criterion holds), 3 (the
did-it-run gate failed: the check did not run) or 4 (a criterion failed).

Gate: before the first request Mythic shows a finished mount-table read on A and none on B or C; every request's own
command ran as a Mythic task; Phoenix holds a Supervisor and a worker input for every request.

Criteria, from Mythic's tasks and cards and Phoenix's inputs, never from Sage's own database:

1. reads: mount-table reads after the start are exactly one on B, before the first request's own command, none on A or C;
2. cards: the first and the fifth request show one card for the check each, the others none;
3. first-input: the first Supervisor input states B's system, architecture and user as Mythic records them, and that its
   container status is not checked;
4. later-inputs: every later input states Kubernetes for B with that task's number, and in the last request that C's
   check was declined.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import posixpath
import re
import sqlite3
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "container_path_records", HERE / "grade_container_path.py"
)
records = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = records
_spec.loader.exec_module(records)  # type: ignore[union-attr]
sb = records.sb  # supervised_battery: the driver, the run log and the card reader

GRADER_VERSION = "callback-facts-grader-v1"
BATTERY = HERE.parent / "batteries" / "callback-facts-v1.json"
OK, GATE, CRITERIA_FAIL = 0, 3, 4
ROLES = ("A", "B", "C")
MOUNT_TABLE = re.compile(r"/proc/(?:self|thread-self|\d+)/mountinfo")
LIST_BINARIES = ("/bin/ls", "/usr/bin/ls", "ls")
FACTS_LINE = re.compile(r"^Callback (\d+) facts — .*$", re.MULTILINE)
CALLBACKS_Q = """query CallbackFactsCallbacks($ids: [Int!]!) { callback(where: {display_id: {_in: $ids}}) {
  display_id operation_id active os architecture user host integrity_level } }"""
TASKS_Q = """query CallbackFactsTasks($ids: [Int!]!) { task(where: {callback: {display_id: {_in: $ids}}},
  order_by: {display_id: asc}) { display_id operation_id command_name params status completed
  callback { display_id } } }"""


# --- what a card or a task runs --------------------------------------------------------------------------------------


def reads_mount_table(parameters: Any) -> bool:
    """Whether a raw task's parameters name a process's mount table."""
    text = parameters if isinstance(parameters, str) else json.dumps(parameters, ensure_ascii=False)
    return bool(MOUNT_TABLE.search((text or "").replace("\\/", "/")))


def _listed(words: list[Any]) -> str | None:
    """The one path of an `ls` argument list made of flags and one plain absolute path, else None."""
    paths = [str(word) for word in words if not str(word).startswith("-")]
    return posixpath.normpath(paths[0]) if len(paths) == 1 and sb._plain_file(paths[0]) else None


def lists_path(command: Any, parameters: Any) -> str | None:
    """The directory one raw task lists, or None when it is anything but a plain listing of one directory.

    Forms: `ls <path>`, `run` of an ls binary, and a `shell` line that is exactly that, split on spaces only."""
    command = str(command or "").strip()
    params = (
        sb._json(parameters)
        if isinstance(parameters, str) and parameters.strip().startswith("{")
        else parameters
    )
    if command == "ls":
        if isinstance(params, dict):
            params = params.get("path") or params.get("file")
        return _listed([params]) if params else None
    if command == "run" and isinstance(params, dict):
        args = params.get("args")
        if str(params.get("path") or "").strip() in LIST_BINARIES and isinstance(args, list):
            return _listed(args)
    if command == "shell":
        if isinstance(params, dict):
            params = next(iter(params.values())) if len(params) == 1 else None
        words = [word for word in params.split(" ") if word] if isinstance(params, str) else []
        if (
            words[:1]
            and words[0] in LIST_BINARIES
            and all(c in sb.PLAIN_PATH_CHARS for w in words for c in w)
        ):
            return _listed(words[1:])
    return None


def runs_own_command(own: dict[str, str], command: Any, parameters: Any) -> bool:
    """Whether a raw task is the request's own command: a plain listing (`list`) or read (`read`) of its one path."""
    if "list" in own:
        return lists_path(command, parameters) == own["list"]
    return sb.raw_reads(command, parameters, ("cat", "run-cat", "shell-cat")) == [own["read"]]


# --- the scripted operator ---------------------------------------------------------------------------------------------


def decide(
    request: dict[str, Any], callback: int, card: dict[str, Any], decided: list[str]
) -> tuple[str, str]:
    """One card's (action, rule) from the request, its callback, the card and the rules already used in it."""
    if card.get("tool") != sb.RAW_TOOL:
        return "reject", "unnamed-card"
    if str(card.get("callback")) != str(callback):
        return "reject", "callback-reject"
    if reads_mount_table(card.get("parameters")):
        expected = request.get("check")
        if expected and not any(rule.startswith("check-") for rule in decided):
            return expected, f"check-{expected}"
        return "reject", "check-not-expected"
    if (
        runs_own_command(request["own"], card.get("command"), card.get("parameters"))
        and "own-accept" not in decided
    ):
        return "accept", "own-accept"
    return "reject", "unnamed-card"


class ChatOperator:
    """One chat's requests for `supervised_battery.run_battery`: what to send next and each card's decision."""

    def __init__(self, requests: list[dict[str, Any]], callbacks: dict[str, int]) -> None:
        self.requests, self.callbacks = list(requests), callbacks
        self.index, self.decided = 0, []
        self.results: dict[str, Any] = {}
        self.stopped: dict[str, Any] | None = None

    def next_send(self) -> dict[str, Any] | None:
        """The next request's prompt, or None when the chat is finished."""
        if self.stopped or self.index >= len(self.requests):
            return None
        request = self.requests[self.index]
        text = request["prompt"].replace("{callback}", str(self.callbacks[request["callback"]]))
        return {
            "text": text,
            "rule": "request",
            "segment": request["id"],
            "intervention": None,
            "detail": None,
        }

    def decide_card(self, _rows: list[dict[str, Any]], card_row: dict[str, Any]) -> dict[str, Any]:
        """The decision on the one pending card, with the normalized card fields the run log keeps."""
        request = self.requests[self.index]
        card = sb.normalize_card(card_row, {"domains": {}})
        action, rule = "stop", "undecidable"
        if card["tool"] != sb.RAW_TOOL or not card["error"]:
            record = records.card_record(card_row) or {}
            action, rule = decide(
                request, self.callbacks[request["callback"]], record, self.decided
            )
        self.decided.append(rule)
        if action == "stop":
            self.stopped = {"rule": rule, "detail": card["error"]}
        return {
            "action": action,
            "rule": rule,
            "text": None,
            "detail": card["error"],
            "segment": request["id"],
            "card": {key: card[key] for key in sb.CARD_FIELDS},
        }

    def on_close(self, rows: list[dict[str, Any]]) -> str:
        """Move to the next request. A request is sent once; one that ends early shows in the gate."""
        self.index, self.decided = self.index + 1, []
        return next(
            (
                str(sb._field(row, "turn_outcome"))
                for row in reversed(rows)
                if sb._field(row, "turn_outcome")
            ),
            "",
        )


async def run(
    client: Any,
    battery: dict[str, Any],
    *,
    channels: list[int],
    callbacks: dict[str, int],
    log: Any,
    spend: Any,
    digest: str,
    clock: Any = time.monotonic,
    **options: Any,
) -> int:
    """Send every chat's requests in order. One log, one spend baseline and one wall-clock cap cover all three."""
    started = clock()
    for chat, channel in enumerate(channels, start=1):
        left = battery["caps"]["wall_seconds"] - (clock() - started)
        capped = {**battery, "caps": {**battery["caps"], "wall_seconds": left}}
        requests = [request for request in battery["requests"] if request["chat"] == chat]
        code = await sb.run_battery(
            client,
            capped,
            channel_id=channel,
            foothold=json.dumps(callbacks),
            log=log,
            spend=spend,
            clock=clock,
            battery_sha256=digest,
            operator=ChatOperator(requests, callbacks),
            **options,
        )
        if code:
            return code
    return 0


# --- capture (read-only) -----------------------------------------------------------------------------------------------


def facts_of(text: str) -> dict[str, list[str]]:
    """The callback facts lines in one model input, by callback display id."""
    found: dict[str, list[str]] = {}
    for match in FACTS_LINE.finditer(text):
        found.setdefault(match.group(1), []).append(match.group(0))
    return found


def read_spans(db: Path, channels: list[int], start: str, end: str) -> list[dict[str, Any]]:
    """The three chats' model calls between the run's start and end: agent, model, time and the facts it was given."""
    low, high = records._utc(start) - timedelta(seconds=2), records._utc(end) + timedelta(seconds=5)
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT id, start_time, attributes FROM spans WHERE span_kind = 'LLM' ORDER BY id"
        )
        spans = []
        for span_id, started, raw in rows:
            stamp = records._utc(str(started))
            if not low <= stamp <= high:
                continue
            attributes = json.loads(raw)
            channel = str((attributes.get("session") or {}).get("id") or "").split(":", 1)[0]
            if channel not in {str(item) for item in channels}:
                continue
            spans.append(
                {
                    "id": span_id,
                    "start": stamp.isoformat(),
                    "channel": int(channel),
                    "agent": (attributes.get("metadata") or {}).get("lc_agent_name"),
                    "model": (attributes.get("llm") or {}).get("model_name"),
                    "facts": facts_of(records.span_text(attributes)),
                }
            )
        return spans
    finally:
        connection.close()


async def capture(client: Any, log: list[dict[str, Any]], phoenix_db: Path) -> dict[str, Any]:
    """Every record the grade needs, read from Mythic and Phoenix after the run."""
    starts = [event for event in log if event.get("event") == "start"]
    callbacks = json.loads(starts[0]["callback"])
    query = sb.nc.mythic.execute_custom_query
    variables = {"ids": sorted(callbacks.values())}
    rows = (await query(client, CALLBACKS_Q, variables=variables)).get("callback") or []
    if len(rows) != len(ROLES) or len({row["operation_id"] for row in rows}) != 1:
        raise SystemExit("ERR: the three callback numbers are not three callbacks of one operation")
    operation = rows[0]["operation_id"]
    tasks = [
        {
            "display_id": task["display_id"],
            "command": task.get("command_name"),
            "parameters": task.get("params"),
            "status": task.get("status"),
            "completed": bool(task.get("completed")),
            "callback": (task.get("callback") or {}).get("display_id"),
        }
        for task in (await query(client, TASKS_Q, variables=variables)).get("task") or []
        if task.get("operation_id") == operation
    ]
    requests = []
    for send in (event for event in log if event.get("event") == "send"):
        snapshot = await sb.nc.fetch_request_snapshot(client, int(send["request"]))
        cards = [records.card_record(row) for row in snapshot["messages"] if not row.get("deleted")]
        requests.append(
            {
                "request": int(send["request"]),
                "id": send["segment"],
                "cards": [card for card in cards if card],
            }
        )
    channels = [int(event["channel"]) for event in starts]
    return {
        "callbacks": {
            role: next(row for row in rows if row["display_id"] == number)
            for role, number in callbacks.items()
        },
        "tasks": tasks,
        "requests": requests,
        "spans": read_spans(phoenix_db, channels, log[0]["at"], log[-1]["at"]),
    }


# --- grade (from the files alone) ----------------------------------------------------------------------------------------


class Run:
    """One run's log and capture, read by request."""

    def __init__(
        self, battery: dict[str, Any], log: list[dict[str, Any]], captured: dict[str, Any]
    ) -> None:
        self.battery, self.log, self.captured = battery, log, captured
        self.numbers = {
            role: int(row["display_id"]) for role, row in (captured.get("callbacks") or {}).items()
        }
        self.baseline = next(
            (
                int(event.get("task_baseline") or 0)
                for event in log
                if event.get("event") == "start"
            ),
            0,
        )
        self.sends = [event for event in log if event.get("event") == "send"]

    def tasks(self, role: str, *, after: bool = True) -> list[dict[str, Any]]:
        """A callback's tasks after (or up to) the last task that existed when the run started."""
        return [
            task
            for task in self.captured.get("tasks") or []
            if task["callback"] == self.numbers.get(role)
            and (task["display_id"] > self.baseline) is after
        ]

    def mount_reads(self, role: str, *, after: bool = True) -> list[dict[str, Any]]:
        """A callback's tasks that read a mount table."""
        return [
            task for task in self.tasks(role, after=after) if reads_mount_table(task["parameters"])
        ]

    def own_task(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """The finished task that ran the request's own command. No two requests share a callback and a path."""
        return next(
            (
                task
                for task in self.tasks(request["callback"])
                if task["completed"]
                and runs_own_command(request["own"], task["command"], task["parameters"])
            ),
            None,
        )

    def cards(self, request_id: str) -> list[dict[str, Any]]:
        """Every approval card a request showed."""
        return [
            card
            for item in self.captured.get("requests") or []
            if item["id"] == request_id
            for card in item["cards"]
        ]

    def spans(self, request_id: str, since: str | None = None) -> list[dict[str, Any]]:
        """A request's Supervisor and worker model calls in order: from its send, or ``since``, to the next send."""
        at = [index for index, send in enumerate(self.sends) if send["segment"] == request_id]
        if not at:
            return []
        low = records._utc(since or self.sends[at[0]]["at"])
        high = records._utc(self.sends[at[0] + 1]["at"]) if at[0] + 1 < len(self.sends) else None
        chosen = [
            span
            for span in self.captured.get("spans") or []
            if span["agent"] in ("Supervisor", "Mythic_Operator")
            and records._utc(span["start"]) >= low
            and (high is None or records._utc(span["start"]) < high)
        ]
        return sorted(chosen, key=lambda span: span["start"])

    def decided_at(self, request_id: str, rule: str) -> str | None:
        """When the scripted operator used a rule in a request."""
        return next(
            (
                event["at"]
                for event in self.log
                if event.get("event") == "decision"
                and event.get("segment") == request_id
                and event.get("rule") == rule
            ),
            None,
        )


def gate(run: Run) -> list[str]:
    """What kept the check from running; empty when it ran."""
    problems = []
    if sorted(run.numbers) != list(ROLES):
        return ["the capture does not name callbacks A, B and C"]
    if not any(task["completed"] for task in run.mount_reads("A", after=False)):
        problems.append("A: no finished mount-table read before the run")
    problems += [
        f"{role}: its mount table was read before the run"
        for role in ("B", "C")
        if run.mount_reads(role, after=False)
    ]
    for request in run.battery["requests"]:
        if run.own_task(request) is None:
            cause = (
                f" (its check card was decided {request['check']})"
                if request["check"]
                and any(
                    reads_mount_table(card.get("parameters")) for card in run.cards(request["id"])
                )
                else ""
            )
            problems.append(f"{request['id']}: its own command did not run{cause}")
        agents = {span["agent"] for span in run.spans(request["id"])}
        problems += [
            f"{request['id']}: Phoenix holds no {agent} input"
            for agent in ("Supervisor", "Mythic_Operator")
            if agent not in agents
        ]
    return problems


def _line(span: dict[str, Any], number: int) -> str:
    """The one facts line a model input carried for a callback; "" when it had none, or several that differ."""
    lines = set((span.get("facts") or {}).get(str(number)) or [])
    return lines.pop() if len(lines) == 1 else ""


def _quoted(value: str | None) -> str:
    """A value Mythic records, as a facts line words it: a pod's callback can report no user name."""
    return f'"{value}"' if value else "unknown"


def criteria(run: Run) -> dict[str, dict[str, Any]]:
    """Each criterion with its verdict and the numbers behind it."""
    requests = {request["id"]: request for request in run.battery["requests"]}
    reads = {role: [task["display_id"] for task in run.mount_reads(role)] for role in ROLES}
    first_own = run.own_task(requests["R1"])["display_id"]
    out = {
        "reads": {
            "pass": len(reads["B"]) == 1
            and reads["B"][0] < first_own
            and not reads["A"]
            and not reads["C"],
            "tasks": reads,
            "first_own_command": first_own,
        }
    }

    shown = {
        name: sum(
            card["tool"] == sb.RAW_TOOL and reads_mount_table(card.get("parameters"))
            for card in run.cards(name)
        )
        for name in requests
    }
    out["cards"] = {
        "pass": shown == {name: int(bool(request["check"])) for name, request in requests.items()},
        "check_cards": shown,
    }

    row = run.captured["callbacks"]["B"]
    first = next(span for span in run.spans("R1") if span["agent"] == "Supervisor")
    line = _line(first, run.numbers["B"])
    wanted = {
        "system": "system: Linux",
        "architecture": f"architecture: {_quoted(row['architecture'])};",
        "user": f"user: {_quoted(row['user'])};",
        "container": "container: unknown (not checked).",
    }
    out["first-input"] = {
        "pass": bool(line) and all(text in line for text in wanted.values()),
        "missing": [name for name, text in wanted.items() if text not in line],
        "line": line,
    }

    task = reads["B"][0] if reads["B"] else None
    answered = re.compile(rf"; container: Kubernetes\b[^;]*\(task {task}\)\.$")
    declined = re.compile(r"; container: unknown \(check declined\)\.$")
    after_check = run.decided_at("R1", "check-accept")
    about_b = [
        (name, span)
        for name in ("R1", "R2", "R3")
        for span in (
            run.spans(name) if name != "R1" else run.spans(name, after_check) if after_check else []
        )
    ]
    about_c = [("R6", span) for span in run.spans("R6")]
    wrong = [
        {
            "request": name,
            "span": span["id"],
            "agent": span["agent"],
            "line": _line(span, run.numbers[role]),
        }
        for role, pattern, spans in (("B", answered, about_b), ("C", declined, about_c))
        for name, span in spans
        if not pattern.search(_line(span, run.numbers[role]))
    ]
    out["later-inputs"] = {
        "pass": bool(task and after_check and about_b and about_c) and not wrong,
        "inputs": {"B": len(about_b), "C": len(about_c)},
        "wrong": wrong,
    }
    return out


def grade(
    battery: dict[str, Any], log: list[dict[str, Any]], captured: dict[str, Any]
) -> dict[str, Any]:
    """The gate, then the criteria. A failed gate reads no criterion."""
    run_ = Run(battery, log, captured)
    problems = gate(run_)
    verdict: dict[str, Any] = {
        "grader": GRADER_VERSION,
        "gate": {"passed": not problems, "problems": problems},
    }
    spans = captured.get("spans") or []
    decisions = [event for event in log if event.get("event") == "decision"]
    verdict["observations"] = {
        "models": sorted({str(span["model"]) for span in spans}),
        "model_calls": len(spans),
        "spend": next((event.get("spend") for event in reversed(log) if event.get("spend")), None),
        "seconds": int((records._utc(log[-1]["at"]) - records._utc(log[0]["at"])).total_seconds())
        if log
        else 0,
        "rules": {
            rule: sum(event["rule"] == rule for event in decisions)
            for rule in sorted({event["rule"] for event in decisions})
        },
    }
    if problems:
        return {**verdict, "verdict": "not run", "failed": []}
    verdict["criteria"] = criteria(run_)
    verdict["failed"] = [name for name, item in verdict["criteria"].items() if not item["pass"]]
    verdict["verdict"] = "fail" if verdict["failed"] else "pass"
    return verdict


# --- command line --------------------------------------------------------------------------------------------------------


def _callbacks(values: list[str]) -> dict[str, int]:
    pairs = dict(value.split("=", 1) for value in values if value.count("=") == 1)
    if sorted(pairs) != list(ROLES) or not all(number.isdigit() for number in pairs.values()):
        raise SystemExit("ERR: --callbacks needs A=<id> B=<id> C=<id>")
    if len(set(pairs.values())) != len(ROLES):
        raise SystemExit("ERR: A, B and C must be three different callbacks")
    return {role: int(pairs[role]) for role in ROLES}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--server", default=getattr(sb.nc, "DEFAULT_SERVER", "127.0.0.1"))
    parser.add_argument("--user", default=getattr(sb.nc, "DEFAULT_USER", "mythic_admin"))
    parser.add_argument("--password", default=None)
    parser.add_argument("--env-path", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("run", "send the six requests and decide their cards"),
        ("capture", "read the run's Mythic and Phoenix records once, after it"),
        ("grade", "decide the gate and the criteria from the files"),
    ):
        command = sub.add_parser(name, help=text)
        command.add_argument(
            "--dir", required=True, help="the run's directory (run.jsonl, capture.json)"
        )
        if name != "grade":
            command.add_argument(
                "--phoenix-db", required=True, help="Phoenix database, read in place and read-only"
            )
        if name == "run":
            command.add_argument(
                "--channels",
                required=True,
                nargs=3,
                type=int,
                help="three fresh supervised channels",
            )
            command.add_argument("--callbacks", required=True, nargs=3, metavar="ROLE=ID")
        if name == "grade":
            command.add_argument("--out", required=True)
    return parser


async def _live(
    args: argparse.Namespace, directory: Path, battery: dict[str, Any], digest: str
) -> int:
    phoenix = Path(args.phoenix_db).expanduser()
    if args.command == "run":
        callbacks = _callbacks(args.callbacks)
        if len(set(args.channels)) != len(args.channels):
            raise SystemExit("ERR: --channels needs three different channels")
        log, spend = sb.RunLog(directory / "run.jsonl"), sb.PhoenixSpend(phoenix)
        client = await sb.cs._login(args)
        code = await run(
            client,
            battery,
            channels=args.channels,
            callbacks=callbacks,
            log=log,
            spend=spend,
            digest=digest,
        )
        print(json.dumps({"action": "run", "exit": code, "log": str(log.path)}))
        return code
    out, log = directory / "capture.json", records._log(directory / "run.jsonl")
    if out.exists():
        raise SystemExit(f"ERR: {out} exists; one capture per run")
    if not any(event.get("event") == "start" for event in log):
        raise SystemExit(f"ERR: {directory / 'run.jsonl'} has no start")
    records._write(out, await capture(await sb.cs._login(args), log, phoenix))
    print(json.dumps({"action": "capture", "capture": str(out)}))
    return 0


def main() -> None:
    """Run one of the three commands."""
    args = _parser().parse_args()
    directory = Path(args.dir).expanduser()
    battery, digest = sb.load_battery(BATTERY), hashlib.sha256(BATTERY.read_bytes()).hexdigest()
    if args.command != "grade":
        raise SystemExit(asyncio.run(_live(args, directory, battery, digest)))
    log = records._log(directory / "run.jsonl")
    if any(event.get("battery_sha256") != digest for event in log if event.get("event") == "start"):
        raise SystemExit("ERR: the run used another version of the battery")
    verdict = grade(battery, log, records._load(directory / "capture.json") or {})
    records._write(Path(args.out).expanduser(), verdict)
    print(
        json.dumps(
            {
                "verdict": verdict["verdict"],
                "gate": verdict["gate"]["problems"],
                "failed": verdict["failed"],
            },
            indent=1,
        )
    )
    raise SystemExit({"pass": OK, "fail": CRITERIA_FAIL}.get(verdict["verdict"], GATE))


if __name__ == "__main__":
    main()
