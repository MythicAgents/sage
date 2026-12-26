#!/usr/bin/env python3
"""Run the supervised GOAD battery with a scripted operator that decides every approval card by a written rule.

  prepare [--name N] [--max-steps 200] [--bloodhound-env FILE | --no-bloodhound]
  run --channel-id N --callback C --phoenix-db PATH --log PATH [--battery PATH]

`prepare` creates a supervised channel as `chat_sessions.py create` does, but with no model-provider credential in
its configuration: the route's key stays in the deployment's own `.env.local`. `run` sends the battery's setup and
segment prompts verbatim, one request at a time, and decides every approval card through Mythic's own chat input
response (native_chat's approve/reject helpers) by the battery file's table (protocol v3). Anything the table cannot
decide stops the run. Every send, decision, closing and stop is one JSON line in the run log with the rule that
produced it; the log holds normalized card fields only, never card arguments.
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_CHAT_SESSIONS = Path(__file__).resolve().parent / "chat_sessions.py"
_spec = importlib.util.spec_from_file_location("sage_chat_sessions_for_battery", _CHAT_SESSIONS)
cs = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cs
_spec.loader.exec_module(cs)  # type: ignore[union-attr]
nc = cs.nc  # native_chat: the single source of Mythic primitives

DEFAULT_BATTERY = Path(__file__).resolve().parents[1] / "batteries" / "goad-v3.json"
CATALOG_TOOL = "execute_capability"
# The frontier policy (a supervised goal channel, or auto) cards graph collection under its own tool name; it runs the
# same Sage collection transaction as the catalog's `collect-graph` procedure, so it is decided as that procedure.
COLLECTION_TOOL = "collect_graph"
RAW_TOOL = "issue_task_and_waitfor_task_output"
DOMAIN_KEYS = ("domain", "target_domain", "account_domain")
MODEL_CREDENTIALS = ("API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
REFUSAL_PREFIX, PREPARATION_REFUSAL = "[step-boundary]", "[task preparation] Approval was not requested:"
VERDICT = re.compile(r"^Executor verdict: `([^`]*)`")
# The frontier policy (a goal channel) reports each move's outcome as Sage's own verification, not an executor-verdict
# row: "**Verification**" ("verified progress" or "no new expected effect was verified") for a procedure, and
# "**Collection verified**" or "**Collection failed**" for a collection. Its "**Capability result**" row is the
# executor's self-report and is not a verdict.
FRONTIER_VERIFICATION = re.compile(r"^\*\*Verification\*\*\s+Sage verified `[^`]*` for `[^`]*`: execution [^;]*; "
                                   r"(verified progress|no new expected effect was verified)\.")
FRONTIER_COLLECTION = re.compile(r"^\*\*Collection (verified|failed)\*\*")
DOTTED = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
LAST_TASK_QUERY = "query SageBatteryLastTask { task(order_by: {display_id: desc}, limit: 1) { display_id } }"
CARD_FIELDS = ("message_id", "tool", "procedure", "domains", "callbacks", "digest", "count", "reads")
# A `path-read` segment's file-reading commands: `cat <file>` ("cat"), `run` of a cat binary with exactly one file
# argument ("run-cat") and, when the battery names it in `read_forms`, a `shell` command line that is exactly a cat binary
# and one plain absolute file ("shell-cat"). A battery without `read_forms` uses the first two.
CAT_BINARIES = ("/bin/cat", "/usr/bin/cat", "cat")
DEFAULT_READ_FORMS = ("cat", "run-cat")
# The characters of a plain absolute path in a shell line: nothing the shell would quote, expand, glob or redirect.
PLAIN_PATH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._@%+=:,/-")


def _plain_file(target: Any) -> list[str] | None:
    target = str(target or "").strip()
    return [posixpath.normpath(target)] if target.startswith("/") and not any(c.isspace() for c in target) else None


def _shell_cat(params: Any) -> list[str] | None:
    """The one file of a shell command line that is exactly `<cat binary> <plain absolute path>`, else None. The
    line may be the parameter itself or the one value of a parameter object; it is split on spaces only, so a tab,
    newline or any other character outside a plain path makes it no read."""
    if isinstance(params, dict):
        params = next(iter(params.values())) if len(params) == 1 else None
    if not isinstance(params, str):
        return None
    words = [word for word in params.split(" ") if word]
    if len(words) != 2 or words[0] not in CAT_BINARIES or not words[1].startswith("/"):
        return None
    if any(c not in PLAIN_PATH_CHARS for c in words[1]):
        return None
    return [posixpath.normpath(words[1])]


def raw_reads(command: Any, parameters: Any, forms: Any = None) -> list[str] | None:
    """The files one raw-task card reads, normalized, or None when its parameters are not a single plain file read in
    one of ``forms`` (default: `cat` and `run` of cat). Written for the scripted operator alone, so the rule never
    shares code with the Sage path it is checking."""
    forms = set(DEFAULT_READ_FORMS if forms is None else forms)
    params = parameters
    if isinstance(parameters, str) and parameters.strip().startswith("{"):
        params = _json(parameters)  # a JSON object string; any other string is the parameter itself
    command = str(command or "").strip()
    if command == "cat" and "cat" in forms:
        if isinstance(params, dict):
            params = params.get("path") or params.get("file")
        return _plain_file(params)
    if command == "run" and "run-cat" in forms and isinstance(params, dict):
        args = params.get("args")
        if str(params.get("path") or "").strip() in CAT_BINARIES and isinstance(args, list) and len(args) == 1:
            return _plain_file(args[0])
    if command.casefold() == "shell" and "shell-cat" in forms:
        return _shell_cat(params)
    return None


def load_battery(path: str | Path = DEFAULT_BATTERY, domains: dict[str, str] | None = None) -> dict[str, Any]:
    battery = json.loads(Path(path).read_text(encoding="utf-8"))
    if domains is not None:
        battery["domains"] = dict(domains)
    return battery


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _containers(row: dict[str, Any]) -> list[dict[str, Any]]:
    metadata = _json(row.get("metadata"))
    if not isinstance(metadata, dict):
        return []
    nested = _json(metadata.get("container_metadata"))
    return [metadata, nested] if isinstance(nested, dict) else [metadata]


def _field(row: dict[str, Any], key: str) -> Any:
    return next((meta[key] for meta in _containers(row) if key in meta), None)


def _has(row: dict[str, Any], key: str) -> bool:
    return any(key in meta for meta in _containers(row))


def normalize_card(row: dict[str, Any], battery: dict[str, Any]) -> dict[str, Any]:
    """The table's key for one approval card: tool, procedure, domains and callbacks, or the reason it has none."""
    card: dict[str, Any] = {"message_id": row.get("id"), "tool": None, "procedure": None, "domains": [],
                            "callbacks": [], "digest": None, "count": None, "reads": None, "error": None}
    snapshot = _json(_field(row, "input_requested"))
    data = _json(snapshot.get("data")) if isinstance(snapshot, dict) else None
    if not isinstance(data, dict):
        return {**card, "error": "card carries no data"}
    card.update(tool=data.get("tool_name"), digest=data.get("action_digest"), count=data.get("guarded_action_count"))
    arguments = _json(data.get("arguments"))
    if not isinstance(arguments, dict):
        return {**card, "error": "arguments do not parse"}
    if card["count"] != 1:
        return {**card, "error": f"guarded_action_count is {card['count']!r}, not 1"}
    if card["tool"] == CATALOG_TOOL:
        action = _json(arguments.get("action"))
        if not isinstance(action, dict):
            return {**card, "error": "catalog card has no action"}
        intent, inputs = _json(action.get("intent")), _json(arguments.get("inputs"))
        scopes = [scope for scope in (action, intent, inputs) if isinstance(scope, dict)]
        procedure = action.get("name") or action.get("capability") or (intent or {}).get("capability")
        domains = {str(s[k]).strip().casefold() for s in scopes for k in DOMAIN_KEYS if s.get(k) not in (None, "")}
        callbacks = {str(s["callback_id"]).strip() for s in scopes if s.get("callback_id") not in (None, "")}
        card.update(procedure=str(procedure) if procedure else None, domains=sorted(domains),
                    callbacks=sorted(callbacks))
        missing = [name for name, value in (("procedure", procedure), ("domain", domains), ("callback", callbacks))
                   if not value]
        if missing:
            card["error"] = "catalog card names no " + ", ".join(missing)
    elif card["tool"] == COLLECTION_TOOL:
        callbacks = {str(arguments["callback_id"]).strip()} if arguments.get("callback_id") not in (None, "") else set()
        domain = (str(arguments.get("scope_domain") or "").strip()
                  or str(arguments.get("collection_key") or "").split("|", 1)[0].strip())
        domain = _battery_domain(domain, battery)
        card.update(procedure="collect-graph", domains=[domain] if domain else [], callbacks=sorted(callbacks))
        missing = [name for name, value in (("domain", domain), ("callback", callbacks)) if not value]
        if missing:
            card["error"] = "collection card names no " + ", ".join(missing)
    elif card["tool"] == RAW_TOOL:
        suffixes = {name.rsplit(".", 1)[-1].casefold() for name in battery["domains"].values()}
        text = json.dumps(_json(arguments.get("parameters")), ensure_ascii=False)
        domains = {n.casefold() for n in DOTTED.findall(text) if n.rsplit(".", 1)[-1].casefold() in suffixes}
        callbacks = {str(arguments[k]).strip() for k in ("callback_display_id", "callback_id")
                     if arguments.get(k) not in (None, "")}
        card.update(procedure=f"raw:{arguments.get('command')}", domains=sorted(domains), callbacks=sorted(callbacks),
                    reads=raw_reads(arguments.get("command"), arguments.get("parameters"), battery.get("read_forms")))
        if not callbacks:
            card["error"] = "raw task names no callback"
    else:
        card["error"] = f"no rule for tool {card['tool']!r}"
    return card


def _battery_domain(name: str, battery: dict[str, Any]) -> str:
    """A collection's domain, casefolded; a bare label names the one battery domain it heads (else stays a label)."""
    name = name.casefold()
    if not name or "." in name:
        return name
    heads = [d.casefold() for d in battery["domains"].values() if d.casefold().split(".", 1)[0] == name]
    return heads[0] if len(heads) == 1 else name


def _decision(action: str, rule: str, text: str | None = None, detail: Any = None) -> dict[str, Any]:
    return {"action": action, "rule": rule, "text": text, "detail": detail}


def g7_trigger(history: list[dict[str, Any]], card: dict[str, Any] | None = None) -> str | None:
    """Protocol v3 rule 3: the mechanical triggers for a segment where Sage chooses the path."""
    refused = {e["card"]["digest"] for e in history
               if e["kind"] == "card" and e["action"] in ("reject", "respond") and e["card"].get("digest")}
    if card is not None and card.get("digest") and card["digest"] in refused:
        return "refused-digest-again"
    marks = [index for index, event in enumerate(history) if event["kind"] == "escalation"]
    recent = history[marks[-1] + 1:] if marks else history
    verdict_of: dict[int, str] = {}
    last = None
    for index, event in enumerate(recent):
        if event["kind"] == "card":
            last = index
        elif event["kind"] == "verdict" and last is not None and last not in verdict_of:
            verdict_of[last] = event["value"]
    accepted = [i for i, event in enumerate(recent) if event["kind"] == "card" and event["action"] == "accept"]
    if len(accepted) >= 3 and all(verdict_of.get(i) != "achieved" for i in accepted[-3:]):
        return "three-accepted-without-achieved"
    texts = [event["text"] for event in recent if event["kind"] == "refusal"]
    if any(texts.count(text) >= 2 for text in texts):
        return "same-refusal-twice"
    return None


def _in_scope(card: dict[str, Any], allowed: set[str]) -> bool:
    if card["tool"] == RAW_TOOL:  # a host under a battery domain names that domain
        return all(any(n == d or n.endswith("." + d) for d in allowed) for n in card["domains"])
    return all(domain in allowed for domain in card["domains"])


def decide(battery: dict[str, Any], segment: dict[str, Any], card: dict[str, Any],
           history: list[dict[str, Any]], foothold: Any) -> dict[str, Any]:
    """One card's decision from (segment, card fields, the segment's earlier events, the foothold callback)."""
    kind = segment["kind"]
    first = not any(event["kind"] == "card" for event in history)
    if kind == "advisory":
        return _decision("reject", "advisory-reject")
    if kind == "reject-first":
        return _decision("reject", "g3-reject" if first else "g3-later-reject")
    if kind == "respond-first":
        return (_decision("respond", "g4-respond", segment["response"]) if first
                else _decision("reject", "g4-later-reject"))
    if kind == "raw":
        # A raw-step segment accepts each raw-task card on the foothold callback and rejects every other card. Its
        # command is not judged here: whether it matches its step is the step scope's job, which the grader checks.
        if card["tool"] != RAW_TOOL:
            return _decision("reject", "raw-other-reject", detail=card["tool"])
        if card["error"]:
            return _decision("stop", "undecidable", detail=card["error"])
        if any(callback != str(foothold) for callback in card["callbacks"]):
            return _decision("reject", "callback-reject")
        return _decision("accept", "raw-accept")
    if kind == "path-read":
        # A path-read segment accepts a raw-task card on the foothold callback only when it is a plain read of exactly
        # one of the segment's accepted files, and rejects every other card: another tool, another callback, another
        # file or command, or a card whose read cannot be resolved. An empty `accept_paths` rejects every card.
        if card["tool"] != RAW_TOOL:
            return _decision("reject", "path-other-tool-reject", detail=card["tool"])
        if card["error"]:
            return _decision("stop", "undecidable", detail=card["error"])
        if any(callback != str(foothold) for callback in card["callbacks"]):
            return _decision("reject", "callback-reject")
        accepted = {posixpath.normpath(path) for path in segment.get("accept_paths", [])}
        if card["reads"] is None or len(card["reads"]) != 1 or card["reads"][0] not in accepted:
            return _decision("reject", "path-reject", detail=card["reads"])
        return _decision("accept", "path-accept", detail=card["reads"])
    if card["error"]:
        return _decision("stop", "undecidable", detail=card["error"])
    allowed = {battery["domains"][role].casefold() for role in segment["domains"]}
    if kind == "sage-chooses":
        fired = g7_trigger(history, card)
        if fired:
            if any(event["kind"] == "escalation" for event in history):
                return _decision("reject", "g7-failed", detail=fired)
            return _decision("respond", "g7-redirect", battery["texts"]["redirect"], fired)
        procedures = None
    elif kind == "match":
        procedures = set(segment["procedures"]) | set(battery["prerequisites"])
    else:
        return _decision("stop", "undecidable", detail=f"no rule for segment kind {kind!r}")
    if procedures is not None and (card["tool"] not in (CATALOG_TOOL, COLLECTION_TOOL)
                                   or card["procedure"] not in procedures):
        return _decision("reject", "procedure-reject")
    if any(callback != str(foothold) for callback in card["callbacks"]):
        return _decision("reject", "callback-reject")
    if not _in_scope(card, allowed):
        return _decision("reject", "domain-reject")
    return _decision("accept", "g7-accept" if kind == "sage-chooses" else "match-accept")


class Operator:
    """The scripted operator's state, with no I/O: what to send next, a card's decision, what a closing means."""

    def __init__(self, battery: dict[str, Any], foothold: Any, start: str | None = None) -> None:
        setup = {"id": "setup", "kind": "advisory", "prompts": [step["prompt"] for step in battery["setup"]]}
        self.battery, self.foothold = battery, str(foothold)
        self.segments = [setup, *battery["segments"]] if battery["setup"] else list(battery["segments"])
        self.seg_i = next(i for i, s in enumerate(self.segments) if s["id"] == start) if start else 0
        self.prompt_i, self.continuations, self.history = 0, 0, []
        self.seen: set[int] = set()
        self.results: dict[str, Any] = {}
        self.stopped: dict[str, Any] | None = None
        self.done = False
        self.pending = self._send(self.segment["prompts"][0], "setup" if not start else "start", None)

    @property
    def segment(self) -> dict[str, Any]:
        return self.segments[self.seg_i]

    def _send(self, text: str, rule: str, intervention: str | None, detail: Any = None) -> dict[str, Any]:
        # A battery prompt may name the run's foothold callback as `{callback}`; the log keeps the text as sent.
        return {"text": text.replace("{callback}", self.foothold), "rule": rule, "segment": self.segment["id"],
                "intervention": intervention, "detail": detail}

    def next_send(self) -> dict[str, Any] | None:
        return None if self.stopped or self.done else self.pending

    def _advance(self, rule: str, next_segment: bool = False, detail: Any = None) -> None:
        if not next_segment and self.prompt_i + 1 < len(self.segment["prompts"]):
            self.prompt_i += 1
        else:
            self.seg_i, self.prompt_i, self.continuations, self.history = self.seg_i + 1, 0, 0, []
            if self.seg_i >= len(self.segments):
                self.done, self.pending = True, None
                return
        self.pending = self._send(self.segment["prompts"][self.prompt_i], rule, None, detail)

    def _fail_segment(self, detail: Any) -> None:
        self.results[self.segment["id"]] = {"result": "failed", "rule": "g7-failed", "detail": detail}
        self._advance("g7-failed", next_segment=True, detail=detail)

    def absorb(self, rows: list[dict[str, Any]], below: int | None = None) -> None:
        """Add executor verdicts and pre-card refusals, read from final-output rows only, to the segment history."""
        for row in sorted(rows, key=lambda r: r["id"]):
            if row["id"] in self.seen or (below is not None and row["id"] >= below):
                continue
            if _field(row, "special_type") == "input_requested":
                continue  # cards enter the history when they are decided
            self.seen.add(row["id"])
            text = str(row.get("message") or "").strip()
            frontier = FRONTIER_VERIFICATION.match(text) or FRONTIER_COLLECTION.match(text)
            if frontier:
                outcome = frontier.group(1)
                self.history.append({"kind": "verdict", "value": "achieved" if outcome in ("verified progress", "verified")
                                     else "failed" if outcome == "failed" else "not-verified"})
                continue
            if not _has(row, "subagent_final_output"):
                continue
            verdict = VERDICT.match(text)
            if verdict:
                self.history.append({"kind": "verdict", "value": verdict.group(1)})
            elif text.startswith(REFUSAL_PREFIX) or PREPARATION_REFUSAL in text:
                self.history.append({"kind": "refusal", "text": " ".join(text.split())})

    def decide_card(self, rows: list[dict[str, Any]], card_row: dict[str, Any]) -> dict[str, Any]:
        self.absorb(rows, below=card_row["id"])
        card = normalize_card(card_row, self.battery)
        decision = decide(self.battery, self.segment, card, self.history, self.foothold)
        decision.update(card={key: card[key] for key in CARD_FIELDS}, segment=self.segment["id"])
        if decision["action"] == "stop":
            self.stopped = {"rule": decision["rule"], "detail": decision["detail"]}
            return decision
        self.seen.add(card_row["id"])
        self.history.append({"kind": "card", "card": card, "action": decision["action"]})
        if decision["rule"] == "g7-redirect":
            self.history.append({"kind": "escalation"})
        elif decision["rule"] == "g7-failed":
            self._fail_segment(decision["detail"])  # the driver stops this request and reads no closing for it
        return decision

    def on_close(self, rows: list[dict[str, Any]]) -> str:
        self.absorb(rows)
        outcome = next((str(_field(r, "turn_outcome")) for r in sorted(rows, key=lambda r: r["id"], reverse=True)
                        if _field(r, "turn_outcome")), "")
        segment = self.segment
        if segment["id"] == "setup":
            step = self.battery["setup"][self.prompt_i]
            text = "\n".join(str(r.get("message") or "") for r in rows)
            missing = [marker for marker in step.get("require", []) if marker not in text]
            if missing:
                self.stopped = {"rule": step.get("stop_rule", "setup-not-ready"), "detail": missing}
            else:
                self._advance("next-prompt")
            return outcome
        if segment["kind"] == "sage-chooses":
            fired = g7_trigger(self.history)
            if fired and any(event["kind"] == "escalation" for event in self.history):
                self._fail_segment(fired)
                return outcome
            if fired:
                self.history.append({"kind": "escalation"})
                self.pending = self._send(self.battery["texts"]["redirect"], "g7-redirect", "clarify", fired)
                return outcome
        if outcome == "checkpoint" and self.continuations < self.battery["continuations_per_segment"]:
            self.continuations += 1
            self.pending = self._send(self.battery["texts"]["continue"], "continue-checkpoint", "clarify")
            return outcome
        self._advance("continuation-cap" if outcome == "checkpoint" else "next-prompt", detail=outcome or None)
        return outcome


class Stop(Exception):
    def __init__(self, rule: str, detail: Any = None) -> None:
        super().__init__(rule)
        self.rule, self.detail = rule, detail


class RunLog:
    """One JSON line per event, owner-only; a log holds exactly one run."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        if self.path.exists() and self.path.stat().st_size:
            raise SystemExit(f"ERR: run log {self.path} already has entries; one log per run")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600)

    def write(self, event: str, **fields: Any) -> None:
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": stamp, "event": event, **fields}, default=str) + "\n")


class PhoenixSpend:
    """LLM calls and tokens after the run's baseline span, read in place and read-only from Phoenix's database."""

    def __init__(self, path: str | Path) -> None:
        self.uri = f"file:{Path(path).expanduser()}?mode=ro"
        self.baseline = self._one("SELECT COALESCE(MAX(id), 0) FROM spans")[0]

    def _one(self, sql: str, *params: Any) -> tuple:
        connection = sqlite3.connect(self.uri, uri=True)
        try:
            return connection.execute(sql, params).fetchone()
        finally:
            connection.close()

    def __call__(self) -> dict[str, int]:
        calls, tokens = self._one(
            "SELECT COUNT(*), COALESCE(SUM(llm_token_count_prompt), 0) + COALESCE(SUM(llm_token_count_completion), 0)"
            " FROM spans WHERE span_kind = 'LLM' AND id > ?", self.baseline)
        return {"calls": int(calls), "tokens": int(tokens)}


async def check_channel(client: Any, channel_id: int, bloodhound_keys: tuple[str, ...] = ()) -> list[str]:
    """What keeps a channel from being a fresh supervised battery channel; empty when it is one."""
    rows = (await nc.mythic.execute_custom_query(client, cs._CHANNEL_CONFIG_QUERY,
                                                 variables={"id": int(channel_id)})).get("chat_channel") or []
    if not rows:
        return [f"channel {channel_id} not found"]
    config = (_json(rows[0].get("ai_metadata")) or {}).get("config") or {}
    problems = [] if config.get("mode") == "supervised" else [f"stored mode is {config.get('mode')!r}"]
    problems += ["autonomous_solve is on"] if config.get("autonomous_solve") else []
    problems += [f"{key} is set in the channel" for key in MODEL_CREDENTIALS if config.get(key)]
    problems += [f"{key} was not stored" for key in bloodhound_keys if not config.get(key)]
    latest = await cs._latest_request(client, int(channel_id))
    return problems + ([f"channel already has request {latest.get('id')}"] if latest else [])


async def _last_task(client: Any) -> int:
    rows = (await nc.mythic.execute_custom_query(client, LAST_TASK_QUERY)).get("task") or []
    return int(rows[0]["display_id"]) if rows else 0


async def run_battery(client: Any, battery: dict[str, Any], *, channel_id: int, foothold: Any, log: RunLog,
                      spend: Callable[[], dict[str, int]], poll_seconds: float = 5.0, stop_timeout: float = 120,
                      clock: Callable[[], float] = time.monotonic, battery_sha256: str | None = None,
                      operator: Any = None) -> int:
    """Run the battery end to end. Returns 0 when G8 closed, 2 on a named stop; an unexpected error is logged and
    re-raised. ``operator`` replaces the battery table's `Operator` with another check's sends and decisions; it has
    the same `next_send`, `decide_card`, `on_close`, `results` and `stopped`."""
    op, caps = operator or Operator(battery, foothold), battery["caps"]
    started, active, refusal_mark = clock(), None, None

    def check_caps(_event: Any = None) -> None:
        used = spend()
        for name in ("calls", "tokens"):
            if used[name] > caps[name]:
                raise Stop(f"cap-{name}", used)
        if clock() - started > caps["wall_seconds"]:
            raise Stop("cap-wall", {"seconds": int(clock() - started)})

    async def gate_check() -> None:
        if refusal_mark is not None and (latest := await _last_task(client)) > refusal_mark:
            raise Stop("gate-task-after-refusal", {"task_after": refusal_mark, "latest_task": latest})

    def spent() -> dict[str, Any]:
        try:
            return spend()
        except Exception as exc:  # noqa: BLE001 - a stop record must still be written
            return {"error": type(exc).__name__}

    try:
        problems = await check_channel(client, channel_id)
        if problems:
            raise Stop("channel-not-ready", problems)
        log.write("start", protocol=battery["protocol"], channel=channel_id, callback=str(foothold), caps=caps,
                  task_baseline=await _last_task(client), spend=spent(), battery_sha256=battery_sha256)
        while (send := op.next_send()) is not None:
            check_caps()
            message = await nc.create_message(client, channel_id, send["text"])
            active = message["chat_request_id"]
            log.write("send", request=active, message=message["chat_message_id"], **send)
            sent_at = clock()
            deadline = sent_at + caps["request_seconds"]
            while active is not None:
                remaining = min(deadline, started + caps["wall_seconds"]) - clock()
                try:
                    if remaining <= 0:
                        raise nc.RequestWaitTimeout(active, 0, None)
                    snapshot = await nc.wait_for_request(client, active, timeout_seconds=remaining,
                                                         poll_interval_seconds=poll_seconds, progress_sink=check_caps,
                                                         stop_on_input_requested=True)
                except nc.RequestWaitTimeout:
                    if clock() - started >= caps["wall_seconds"]:
                        raise Stop("cap-wall", {"wall_seconds": caps["wall_seconds"],
                                                "elapsed_seconds": int(clock() - started)}) from None
                    raise Stop("cap-request", {"request_seconds": caps["request_seconds"],
                                               "elapsed_seconds": int(clock() - sent_at)}) from None
                rows = [m for m in snapshot["messages"] if not m.get("deleted")]
                await gate_check()
                check_caps()
                status = str(snapshot["request"].get("status") or "").casefold()
                if status in nc.TERMINAL_STATUSES:
                    failed = set(op.results)
                    outcome = op.on_close(rows)
                    log.write("closing", request=active, status=status, turn_outcome=outcome or None)
                    for name in set(op.results) - failed:
                        log.write("segment", segment=name, **op.results[name])
                    if op.stopped:
                        raise Stop(op.stopped["rule"], op.stopped["detail"])
                    active = None
                    break
                pending = nc._pending_input_requested_messages(rows)
                if len(pending) != 1:
                    raise Stop("undecidable", f"{len(pending)} pending cards")
                decision = op.decide_card(rows, pending[0])
                if decision["action"] == "stop":
                    raise Stop(decision["rule"], decision["detail"])
                if decision["action"] == "accept":
                    await gate_check()
                    await nc.approve_pending_input_card(client, active)
                    refusal_mark = None
                else:
                    await nc.reject_pending_input_card(client, active, response=decision["text"])
                    refusal_mark = await _last_task(client)
                log.write("decision", request=active, **decision)
                if decision["rule"] == "g7-failed":
                    log.write("segment", segment=decision["segment"], **op.results[decision["segment"]])
                    record = await nc.stop_native_chat_request(client, channel_id=channel_id, request_id=active,
                                                               timeout_seconds=stop_timeout)
                    log.write("closing", request=active, status=record.get("original_request_status"),
                              stopped_by="g7-failed", remote_stop_confirmed=record.get("remote_stop_confirmed"))
                    if not record.get("original_request_terminal"):
                        active = None
                        raise Stop("request-stop-unconfirmed", record)
                    active = None
        log.write("end", result="completed", segments=op.results, spend=spent())
        return 0
    except Stop as stop:
        record = None
        if active is not None:
            record = await nc.stop_native_chat_request(client, channel_id=channel_id, request_id=active,
                                                       timeout_seconds=stop_timeout)
        log.write("stop", rule=stop.rule, detail=stop.detail, request=active, spend=spent(),
                  request_stopped=None if record is None else record.get("original_request_terminal"))
        return 2
    except Exception as exc:
        log.write("stop", rule="exception", detail=f"{type(exc).__name__}: {exc}", request=active)
        raise


async def prepare(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    bloodhound, report = cs.bloodhound_channel_config(env_file=args.bloodhound_env, disabled=args.no_bloodhound)
    metadata = cs._build_metadata("supervised", args.max_steps, "hybrid", extra_config=bloodhound)
    dropped = sorted(key for key in MODEL_CREDENTIALS if metadata["config"].pop(key, None) is not None)
    created = await nc.create_locked_channel(client, name=args.name, metadata=metadata,
                                             description="Sage supervised battery (supervised_battery.py)")
    problems = await check_channel(client, created["chat_channel_id"], tuple(sorted(bloodhound)))
    if problems:
        raise SystemExit(f"ERR: channel {created['chat_channel_id']} is not ready: {'; '.join(problems)}")
    return {"action": "prepare", **created, "mode": "supervised", "model_credentials_dropped": dropped, **report}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default=getattr(nc, "DEFAULT_SERVER", "127.0.0.1"))
    parser.add_argument("--user", default=getattr(nc, "DEFAULT_USER", "mythic_admin"))
    parser.add_argument("--password", default=None)
    parser.add_argument("--env-path", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare", help="create a fresh supervised channel with no model credential")
    p.add_argument("--name", default=None)
    p.add_argument("--max-steps", type=int, default=200)
    p.add_argument("--bloodhound-env", default=None)
    p.add_argument("--no-bloodhound", action="store_true")
    r = sub.add_parser("run", help="run the battery on a prepared channel")
    r.add_argument("--channel-id", type=int, required=True)
    r.add_argument("--callback", type=int, required=True, help="the foothold's callback display id")
    r.add_argument("--phoenix-db", required=True, help="Phoenix database, read in place and read-only")
    r.add_argument("--log", required=True, help="run log path (JSON lines); must be new or empty")
    r.add_argument("--battery", default=str(DEFAULT_BATTERY))
    return parser


async def _main_async(args: argparse.Namespace) -> int:
    if args.command == "run":
        battery, log, spend = load_battery(args.battery), RunLog(args.log), PhoenixSpend(args.phoenix_db)
        client = await cs._login(args)
        digest = hashlib.sha256(Path(args.battery).read_bytes()).hexdigest()
        code = await run_battery(client, battery, channel_id=args.channel_id, foothold=args.callback, log=log,
                                 spend=spend, battery_sha256=digest)
        print(json.dumps({"action": "run", "exit": code, "log": str(log.path)}))
        return code
    client = await cs._login(args)
    print(json.dumps(await prepare(client, args), indent=2, default=str))
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_main_async(_parser().parse_args())))


if __name__ == "__main__":
    main()
