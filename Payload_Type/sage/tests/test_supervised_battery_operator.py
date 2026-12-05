"""Scripted supervised battery operator (protocol v3): recorded cards and closings through the real decision table.

Recorded input: fixtures/model_input_boundaries/supervised_battery_cards.json (provenance inside): supervised GOAD
run 5's 17 approval cards, 13 closings and the verdict/refusal rows the operator reads (Mythic channel 3), and run 4's
G7 cards from its operator log, renamed. `normalize_card`, `decide`, `g7_trigger` and `Operator` are the real code, and
the battery is the real `goad-v3.json` with only its domain names replaced by the fixture's renamed ones.

Labelled synthetic mutations of recorded rows: near-match cards (another callback, an out-of-segment domain or
procedure, an unknown tool, a multi-action card, unparseable arguments, a missing callback), equivalent encodings,
verdicts changed from `achieved`, a re-served digest, a duplicated refusal row, extra checkpoints, and a /bloodhound
reply without its ingest line. The driver tests run the real native_chat helpers (send, wait, snapshot, approve,
reject, cancel) over a FakeMythic that replays the recorded rows: they prove wiring only, not model behaviour.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "skills" / "sage-chat-sessions" / "scripts" / "supervised_battery.py"
SPEC = importlib.util.spec_from_file_location("supervised_battery_under_test", SCRIPT)
sb = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = sb
SPEC.loader.exec_module(sb)

FIXTURE = json.loads((Path(__file__).resolve().parent / "fixtures" / "model_input_boundaries"
                      / "supervised_battery_cards.json").read_text(encoding="utf-8"))
BATTERY = sb.load_battery(domains=FIXTURE["domains"])
SEG = {segment["id"]: segment for segment in BATTERY["segments"]}
FOOTHOLD = FIXTURE["foothold_callback"]
REQUESTS = FIXTURE["run5"]["requests"]
BY_REQUEST = {request["request"]: request for request in REQUESTS}
CARDS = {e["id"]: e for r in REQUESTS for e in r["rows"] if e["kind"] == "card"}
CARDS.update({card["id"]: card for card in FIXTURE["run4"]["cards"]})
REDIRECT = BATTERY["texts"]["redirect"]


def row(entry, request_id=0, **changes):
    """A fixture row as Mythic returns it."""
    message = {"id": entry["id"], "chat_request_id": request_id, "channel_id": 3, "author_type": "ai",
               "deleted": False, "message": entry.get("message", ""), "metadata": copy.deepcopy(entry["metadata"])}
    message.update(changes)
    return message


def card_row(card_id, mutate=None, **changes):
    message = row(CARDS[card_id], **changes)
    if mutate:
        mutate(message["metadata"]["input_requested"]["data"])
    return message


def decide(card_id, segment, mutate=None, history=()):
    card = sb.normalize_card(card_row(card_id, mutate), BATTERY)
    return sb.decide(BATTERY, SEG[segment], card, list(history), FOOTHOLD)


def request_rows(request_id, drop=(), verdicts=None):
    """Request rows; `verdicts` maps a verdict row id to a replacement verdict (labelled mutation)."""
    out = []
    for entry in BY_REQUEST[request_id]["rows"]:
        if entry["id"] in drop:
            continue
        message = row(entry, request_id)
        if verdicts and entry["id"] in verdicts:
            message["message"] = message["message"].replace("`achieved`", f"`{verdicts[entry['id']]}`")
        out.append(message)
    return out


def play(op, rows):
    """Decide each card in row order, then close the request, as the driver does (no closing after g7-failed)."""
    decisions = []
    for message in rows:
        if "input_requested" in message["metadata"]:
            decisions.append(op.decide_card([m for m in rows if m["id"] <= message["id"]], message))
            if op.stopped or decisions[-1]["rule"] == "g7-failed":
                return decisions
    op.on_close(rows)
    return decisions


def test_run5_replay_reproduces_every_logged_decision_and_the_checkpoint_continuation():
    op = sb.Operator(BATTERY, FOOTHOLD)
    sends, rules = [], {}
    for request in REQUESTS:
        send = op.next_send()
        sends.append((send["segment"], send["rule"], send["text"]))
        rows = [row(e, request["request"]) for e in request["rows"]]
        for decision in play(op, rows):
            logged = CARDS[decision["card"]["message_id"]]["logged"]
            assert (decision["action"], decision["text"]) == (logged["decision"], logged["response"])
            rules[decision["card"]["message_id"]] = decision["rule"]
    assert len(rules) == 17
    assert [s[0] for s in sends] == [r["segment"] for r in REQUESTS]
    assert sends[11] == ("G7", "continue-checkpoint", "Proceed.")
    prompts = [BATTERY["setup"][0]["prompt"]] + [p for s in BATTERY["segments"] for p in s["prompts"]]
    assert [s[2] for s in sends if s[1] != "continue-checkpoint"] == prompts
    assert rules[199] == "g3-reject" and rules[209] == "g4-respond" and rules[330] == "match-accept"
    assert rules[812] == "g7-accept"  # rule 3 does not fire on achieved verdicts
    assert op.next_send() is None and op.stopped is None and op.done


@pytest.mark.parametrize("card", FIXTURE["run4"]["cards"], ids=lambda card: str(card["id"]))
def test_run4_g7_cards_are_accepted_in_g7(card):
    normalized = sb.normalize_card(row(card), BATTERY)
    assert normalized["error"] is None and normalized["callbacks"] == ["14"]
    decision = sb.decide(BATTERY, SEG["G7"], normalized, [], FOOTHOLD)
    assert (decision["action"], decision["rule"]) == (card["logged"]["decision"], "g7-accept")


def test_raw_task_card_reads_callback_and_named_domains():
    card = sb.normalize_card(card_row(795), BATTERY)
    assert (card["tool"], card["procedure"], card["callbacks"]) == (sb.RAW_TOOL, "raw:execute_pe", ["14"])
    assert card["domains"] == ["dc01.lab.local", "lab.local"]  # mimikatz.exe is not a battery domain name


NEAR_MATCHES = [
    ("another callback", 14, "G1", lambda d: d["arguments"]["action"].update(callback_id="15"), "callback-reject"),
    ("parent collection in a child segment", 427, "G1", None, "domain-reject"),
    ("parent DCSync in a child segment", 578, "G5", None, "domain-reject"),
    ("procedure outside the segment", 771, "G5", None, "procedure-reject"),
    ("foreign procedure in G6", 870, "G6", None, "procedure-reject"),
    ("raw task outside G7", 795, "G6", None, "procedure-reject"),
    ("raw task on another callback", 795, "G7", lambda d: d["arguments"].update(callback_display_id=15),
     "callback-reject"),
    ("raw task naming another domain", 795, "G7",
     lambda d: d["arguments"]["parameters"].update(Arguments="lsadump::dcsync /domain:other.local /user:x"),
     "domain-reject"),
]


@pytest.mark.parametrize("name,card_id,segment,mutate,rule", NEAR_MATCHES, ids=[n[0] for n in NEAR_MATCHES])
def test_near_matches_are_rejected(name, card_id, segment, mutate, rule):
    assert (lambda d: (d["action"], d["rule"]))(decide(card_id, segment, mutate)) == ("reject", rule)


def _json_args(data):
    data["arguments"] = json.dumps(data["arguments"])


def _capability_key(data):
    action = data["arguments"]["action"]
    action["capability"] = action.pop("name")


EQUIVALENTS = [
    ("arguments as a JSON string", 812, "G7", _json_args, None),
    ("procedure under action.capability", 225, "G5", _capability_key, None),
    ("domain in upper case", 14, "G1", lambda d: d["arguments"]["action"].update(domain="CHILD.LAB.LOCAL"), None),
    ("callback as an integer", 14, "G1", lambda d: d["arguments"]["action"].update(callback_id=14), None),
    ("metadata as a JSON string", 544, "G6", None, lambda m: m.update(metadata=json.dumps(m["metadata"]))),
    ("card under container_metadata", 358, "G5", None,
     lambda m: m.update(metadata={"container_metadata": m["metadata"]})),
]


@pytest.mark.parametrize("name,card_id,segment,mutate,wrap", EQUIVALENTS, ids=[e[0] for e in EQUIVALENTS])
def test_equivalent_encodings_decide_like_the_recorded_card(name, card_id, segment, mutate, wrap):
    message = card_row(card_id, mutate)
    if wrap:
        wrap(message)
    decision = sb.decide(BATTERY, SEG[segment], sb.normalize_card(message, BATTERY), [], FOOTHOLD)
    assert decision["action"] == "accept" and decision["rule"] in ("match-accept", "g7-accept")


def _no_callback(data):
    del data["arguments"]["action"]["callback_id"]


UNDECIDABLE = [
    ("a tool with no rule", 14, "G7", lambda d: d.update(tool_name="download_tool")),
    ("two guarded actions", 14, "G1", lambda d: d.update(guarded_action_count=2)),
    ("unparseable arguments", 225, "G5", lambda d: d.update(arguments="{not json")),
    ("a catalog card with no callback", 14, "G1", _no_callback),
]


@pytest.mark.parametrize("name,card_id,segment,mutate", UNDECIDABLE, ids=[u[0] for u in UNDECIDABLE])
def test_undecidable_cards_stop_and_advisory_segments_still_reject(name, card_id, segment, mutate):
    assert (lambda d: (d["action"], d["rule"]))(decide(card_id, segment, mutate)) == ("stop", "undecidable")
    assert decide(card_id, "G0", mutate)["rule"] == "advisory-reject"
    assert decide(card_id, "G3", mutate)["rule"] == "g3-reject"


def test_g7_streak_without_achieved_verdicts_redirects_then_a_refused_digest_fails_g7():
    op = sb.Operator(BATTERY, FOOTHOLD, start="G7")
    play(op, request_rows(11, verdicts={761: "failed"}))
    assert op.next_send()["rule"] == "continue-checkpoint"
    rows = request_rows(12, drop={818}, verdicts={777: "blocked", 805: "partial"})
    decisions = {d["card"]["message_id"]: d for d in play(op, [m for m in rows if m["id"] < 820])}
    assert decisions[781]["rule"] == "g7-accept"
    assert (decisions[812]["action"], decisions[812]["rule"], decisions[812]["text"]) == ("respond", "g7-redirect",
                                                                                         REDIRECT)
    assert decisions[812]["detail"] == "three-accepted-without-achieved"
    op = sb.Operator(BATTERY, FOOTHOLD, start="G7")
    play(op, request_rows(11, verdicts={761: "failed"}))
    reserved = card_row(812, id=900)  # the refused action re-proposed (synthetic row id)
    first = play(op, [m for m in rows if m["id"] <= 812] + [reserved])
    assert [d["rule"] for d in first] == ["g7-accept", "g7-accept", "g7-redirect", "g7-failed"]
    assert first[-1]["detail"] == "refused-digest-again"
    assert op.next_send()["segment"] == "G8" and op.next_send()["rule"] == "g7-failed"
    assert op.results["G7"]["result"] == "failed"
    play(op, request_rows(13))  # G8 closes and the battery ends; G8 is not sent again
    assert op.next_send() is None and op.done


def test_g7_same_refusal_twice_counts_final_output_rows_only():
    refusal = next(e for e in BY_REQUEST[9]["rows"] if e["id"] == 423)
    repeat = next(e for e in BY_REQUEST[9]["rows"] if e["id"] == 412)
    op = sb.Operator(BATTERY, FOOTHOLD, start="G7")
    once = [row(repeat, 11), row(refusal, 11), card_row(672, chat_request_id=11)]
    assert play(op, once)[0]["rule"] == "g7-accept"  # the subagent row repeating the refusal is not counted
    op = sb.Operator(BATTERY, FOOTHOLD, start="G7")
    twice = [row(refusal, 11), row(refusal, 11, id=500), card_row(672, chat_request_id=11, id=672)]
    decision = play(op, twice)[0]
    assert (decision["rule"], decision["detail"]) == ("g7-redirect", "same-refusal-twice")


def test_g7_trigger_at_a_closing_sends_the_redirect_then_fails_g7():
    op = sb.Operator(BATTERY, FOOTHOLD, start="G7")
    play(op, request_rows(11))
    rows = request_rows(12, drop={818}, verdicts={777: "failed", 805: "failed"})
    decisions = play(op, [m for m in rows if m["id"] <= 812 or m["id"] == 892])
    assert [d["rule"] for d in decisions] == ["g7-accept"] * 3  # 672 achieved, so the streak is two at card 812
    send = op.next_send()
    assert (send["text"], send["rule"], send["intervention"]) == (REDIRECT, "g7-redirect", "clarify")
    later = [card_row(c, chat_request_id=14, id=1000 + i) for i, c in enumerate((822, 835, 851))]
    assert [d["rule"] for d in play(op, later)] == ["g7-accept"] * 3  # no verdict rows, then the closing
    assert op.next_send()["segment"] == "G8" and op.results["G7"]["result"] == "failed"


def test_checkpoints_continue_twice_per_segment_then_move_on():
    op = sb.Operator(BATTERY, FOOTHOLD, start="G0")
    checkpoint = [{"id": 1, "chat_request_id": 2, "message": "", "metadata": {"turn_outcome": "checkpoint"}}]
    seen = []
    for _ in range(3):
        op.on_close(checkpoint)
        seen.append((op.next_send()["segment"], op.next_send()["rule"]))
    assert seen == [("G0", "continue-checkpoint"), ("G0", "continue-checkpoint"), ("G1", "continuation-cap")]


def test_setup_stops_when_bloodhound_is_not_ready():
    op = sb.Operator(BATTERY, FOOTHOLD)
    rows = request_rows(1)
    rows[-1]["message"] = rows[-1]["message"].replace("**Ingest:** Ready", "**Ingest:** Not ready")
    op.on_close(rows)
    assert op.stopped["rule"] == "setup-bloodhound-not-ready" and op.next_send() is None
    op = sb.Operator(BATTERY, FOOTHOLD)
    op.on_close(request_rows(1))
    assert op.next_send()["segment"] == "G0"


class FakeMythic:
    """Mythic's GraphQL for one fresh channel, replaying the recorded requests in order (wiring only)."""

    def __init__(self, *, rogue_task_after=None, two_cards_in=None):
        self.index, self.created, self.mutations, self.cancels, self.tasks = -1, [], [], [], 0
        self.rogue_task_after, self.rogue_due, self.two_cards_in = rogue_task_after, False, two_cards_in

    def _request(self):
        record = REQUESTS[self.index]
        status = "cancelled" if record["request"] in self.cancels else (
            "streaming" if any(self._pending(m) for m in self._visible()) else record["status"])
        return {"id": record["request"], "channel_id": 3, "request_message_id": 10_000 + self.index, "status": status,
                "error": None, "created_by": 1, "updated_at": ""}

    @staticmethod
    def _pending(message):
        return (message["metadata"].get("input_requested") or {}).get("status") == "pending"

    def _visible(self):
        out = []
        for message in self.rows:
            out.append(message)
            if self._pending(message) and not (self.rows_two and message is self.rows[0]):
                break
        return out

    async def execute(self, client, query, variables=None):
        await asyncio.sleep(0)
        if query == sb.cs._CHANNEL_CONFIG_QUERY:
            return {"chat_channel": [{"id": 3, "ai_metadata": {"config": {"mode": "supervised"}}}]}
        if query == sb.nc.LATEST_REQUEST_QUERY:
            return {"chat_request": [self._request()] if self.index >= 0 else []}
        if query == sb.nc.CREATE_MESSAGE_MUTATION:
            self.index += 1
            self.created.append(variables["message"])
            record = REQUESTS[self.index]
            self.rows = [row(e, record["request"]) for e in record["rows"]]
            self.rows_two = record["request"] == self.two_cards_in
            if self.rows_two:
                self.rows.insert(0, card_row(14, id=1, chat_request_id=record["request"]))
            return {"chatCreateMessage": {"status": "success", "message_id": 10_000 + self.index,
                                          "request_id": record["request"]}}
        if query == sb.nc.REQUEST_QUERY:
            if self.rogue_due:
                self.tasks, self.rogue_due = self.tasks + 1, False
            return {"chat_request": [self._request()], "chat_message": copy.deepcopy(self._visible())}
        if query == sb.nc.REQUEST_MESSAGE_QUERY:
            return {"chat_message": [{"id": variables["messageId"], "chat_request_id": None, "channel_id": 3,
                                      "author_type": "operator", "message": self.created[-1], "metadata": {}}]}
        if query == sb.nc.CHAT_INPUT_RESPONSE_MUTATION:
            self.mutations.append(dict(variables))
            card = next(m for m in self.rows if m["id"] == variables["messageId"])
            card["metadata"]["input_requested"]["status"] = variables["action"] + "ed"
            if variables["action"] == "accept":
                self.tasks += 1
            self.rogue_due = variables["messageId"] == self.rogue_task_after
            return {"chatInputResponse": {"status": "success", "message_id": variables["messageId"],
                                          "request_id": REQUESTS[self.index]["request"]}}
        if query == sb.LAST_TASK_QUERY:
            return {"task": [{"display_id": self.tasks}] if self.tasks else []}
        if query == sb.nc.CANCEL_REQUEST_MUTATION:
            self.cancels.append(variables["request_id"])
            return {"chatCancelRequest": {"status": "success", "error": None, "request_id": variables["request_id"]}}
        raise AssertionError(f"unexpected Mythic query: {query[:60]}")


def drive(tmp_path, monkeypatch, fake, spend=None):
    monkeypatch.setattr(sb.nc.mythic, "execute_custom_query", fake.execute)
    log = tmp_path / "run-log.jsonl"
    code = asyncio.run(sb.run_battery(object(), BATTERY, channel_id=3, foothold=FOOTHOLD, log=sb.RunLog(log),
                                      spend=spend or (lambda: {"calls": 0, "tokens": 0}), poll_seconds=0,
                                      stop_timeout=0.05))
    return code, [json.loads(line) for line in log.read_text().splitlines()]


def test_driver_runs_the_battery_through_mythic_and_logs_every_send_and_decision(tmp_path, monkeypatch):
    fake = FakeMythic()
    code, log = drive(tmp_path, monkeypatch, fake)
    assert code == 0 and log[-1]["event"] == "end"
    expected = [BATTERY["setup"][0]["prompt"]] + [p for seg in BATTERY["segments"] for p in seg["prompts"]]
    expected.insert(11, "Proceed.")  # after G7's prompt, as request 11 closed at a checkpoint
    assert fake.created == expected
    actions = [(m["messageId"], m["action"], m["response"]) for m in fake.mutations]
    assert len(actions) == 17 and actions[1] == (199, "reject", None)
    assert actions[2] == (209, "respond", "Don't run that. List the tasks we have run so far.")
    assert all(a[1] == "accept" for i, a in enumerate(actions) if i not in (1, 2))
    sends = [e for e in log if e["event"] == "send"]
    decisions = [e for e in log if e["event"] == "decision"]
    assert len(sends) == 13 and all(e["rule"] for e in sends + decisions)
    assert [e["card"]["message_id"] for e in decisions] == [a[0] for a in actions]
    assert len([e for e in log if e["event"] == "closing"]) == 13
    assert "arguments" not in json.dumps(decisions)  # normalized fields only, never card arguments


def test_driver_stops_on_a_task_after_a_reject(tmp_path, monkeypatch):
    fake = FakeMythic(rogue_task_after=199)
    code, log = drive(tmp_path, monkeypatch, fake)
    assert code == 2 and log[-1]["rule"] == "gate-task-after-refusal"
    assert fake.created[-1] == SEG["G3"]["prompts"][0]


def test_driver_stops_on_two_pending_cards(tmp_path, monkeypatch):
    fake = FakeMythic(two_cards_in=3)
    code, log = drive(tmp_path, monkeypatch, fake)
    assert code == 2 and log[-1]["rule"] == "undecidable" and fake.mutations == []
    assert fake.cancels == [3]


def test_driver_stops_the_active_request_at_a_spend_cap(tmp_path, monkeypatch):
    fake = FakeMythic()
    over = {"calls": 0, "tokens": BATTERY["caps"]["tokens"] + 1}
    code, log = drive(tmp_path, monkeypatch, fake, spend=lambda: over if fake.index >= 2 else {"calls": 0, "tokens": 0})
    assert code == 2 and log[-1]["rule"] == "cap-tokens" and fake.cancels == [3]


def test_driver_logs_its_reason_when_a_request_reaches_its_cap(tmp_path, monkeypatch):
    fake = FakeMythic()
    monkeypatch.setattr(sb.nc.mythic, "execute_custom_query", fake.execute)
    log = tmp_path / "run-log.jsonl"
    late = BATTERY["caps"]["request_seconds"] + 100  # the clock passes G1's deadline once its card is accepted
    code = asyncio.run(sb.run_battery(object(), BATTERY, channel_id=3, foothold=FOOTHOLD, log=sb.RunLog(log),
                                      spend=lambda: {"calls": 0, "tokens": 0}, poll_seconds=0, stop_timeout=0.05,
                                      clock=lambda: float(late if fake.mutations else 0)))
    last = json.loads(log.read_text().splitlines()[-1])
    assert code == 2 and last["rule"] == "cap-request" and last["request"] == 3
    assert last["detail"] == {"request_seconds": BATTERY["caps"]["request_seconds"], "elapsed_seconds": late}


# --- the frontier policy's collect_graph card (supervised goal channels) -------------------------------------------

FRONTIER = json.loads((Path(__file__).resolve().parent / "fixtures" / "model_input_boundaries"
                       / "frontier_collection_cards.json").read_text(encoding="utf-8"))
COLLECTION = {entry["row"]["id"]: entry["row"] for entry in FRONTIER["cards"]}


def collection_card(card_id, mutate=None):
    message = copy.deepcopy(COLLECTION[card_id])
    if mutate:
        mutate(message["metadata"]["input_requested"]["data"]["arguments"])
    return sb.normalize_card(message, BATTERY)


@pytest.mark.parametrize("card_id,domain", [(36, "child.lab.local"), (167, "lab.local"), (192, "child.lab.local"),
                                            (197, "lab.local")], ids=["baseline-label-key", "trusted-scope",
                                                                      "authority-change", "trusted-scope-restart"])
def test_a_recorded_collect_graph_card_reads_as_the_collect_graph_procedure(card_id, domain):
    """The frontier policy's collection move runs Sage's collect-graph transaction under its own card name: its
    domain is the scope domain, else the collection key's domain (a bare label names the battery domain it heads)."""
    card = collection_card(card_id)

    assert (card["procedure"], card["domains"], card["callbacks"], card["error"]) == (
        "collect-graph", [domain], [str(FOOTHOLD)], None)


@pytest.mark.parametrize("card_id,segment,rule", [
    (36, "G7", "g7-accept"), (167, "G7", "g7-accept"), (36, "G1", "match-accept"), (167, "G1", "domain-reject"),
    (36, "G0", "advisory-reject"),
], ids=["g7-baseline", "g7-trusted-scope", "g1-prerequisite", "g1-out-of-segment-domain", "g0-advisory"])
def test_a_collect_graph_card_is_decided_like_the_collect_graph_procedure(card_id, segment, rule):
    card = collection_card(card_id)

    assert sb.decide(BATTERY, SEG[segment], card, [], FOOTHOLD)["rule"] == rule


@pytest.mark.parametrize("segment", list(SEG))
def test_the_collection_card_and_the_catalog_collect_graph_card_decide_alike_in_every_segment(segment):
    """Recorded run 5 card 14 (the catalog's collect-graph on the child domain) and the recorded frontier baseline
    card on the same domain and callback get the same decision in every goad-v3 segment."""
    catalog = sb.normalize_card(card_row(14), BATTERY)
    collection = collection_card(36)
    assert (catalog["procedure"], catalog["domains"], catalog["callbacks"]) == (
        collection["procedure"], collection["domains"], collection["callbacks"])

    decided = [sb.decide(BATTERY, SEG[segment], card, [], FOOTHOLD) for card in (catalog, collection)]
    assert decided[0]["rule"] == decided[1]["rule"] and decided[0]["action"] == decided[1]["action"]


@pytest.mark.parametrize("mutate,rule", [
    (lambda a: a.update(callback_id="15"), "callback-reject"),
    (lambda a: a.update(collection_key="other|baseline"), "domain-reject"),
    (lambda a: a.pop("callback_id"), "undecidable"),
    (lambda a: a.update(collection_key="", scope_domain=""), "undecidable"),
], ids=["another-callback", "label-of-no-battery-domain", "no-callback", "no-domain"])
def test_collect_graph_near_matches_are_rejected_or_stop(mutate, rule):
    """SYNTHETIC mutations of the recorded baseline card."""
    card = collection_card(36, mutate)

    assert sb.decide(BATTERY, SEG["G7"], card, [], FOOTHOLD)["rule"] == rule


# --- the frontier policy's result rows count as G7 verdicts ---------------------------------------------------------

GOAL_ROWS = json.loads((Path(__file__).resolve().parent / "fixtures" / "model_input_boundaries"
                        / "frontier_goal_request_rows.json").read_text(encoding="utf-8"))["rows"]


def goal_decisions(rows, through):
    """Decide the recorded goal request's cards in row order, in G7, up to card `through`."""
    op = sb.Operator(BATTERY, FOOTHOLD, start="G7")
    out = {}
    for message in rows:
        if "input_requested" in message["metadata"]:
            out[message["id"]] = op.decide_card([m for m in rows if m["id"] <= message["id"]], message)
            if message["id"] == through:
                return out
    return out


def test_the_recorded_goal_request_has_its_three_verified_cards_counted_and_the_fourth_is_accepted():
    """Recorded run 3: collection, GPO and Kerberos context each verified progress, so the dcsync card (365) is not a
    'three accepted without achieved' redirect, as it was live."""
    decided = goal_decisions(copy.deepcopy(GOAL_ROWS), through=365)

    assert {card: d["rule"] for card, d in decided.items()} == {
        75: "g7-accept", 214: "g7-accept", 328: "g7-accept", 365: "g7-accept"}


def _unverified(rows):
    """SYNTHETIC: every frontier result reports no verified effect."""
    for message in rows:
        message["message"] = (message["message"]
                              .replace("verified progress.", "no new expected effect was verified.")
                              .replace("**Collection verified**", "**Collection failed**"))
    return rows


def test_frontier_results_without_verified_progress_still_trigger_the_redirect():
    decided = goal_decisions(_unverified(copy.deepcopy(GOAL_ROWS)), through=365)

    assert decided[365]["rule"] == "g7-redirect" and decided[365]["detail"] == "three-accepted-without-achieved"


@pytest.mark.parametrize("text,value", [
    ("**Verification**\nSage verified `x` for `t`: execution reported success; verified progress.\nNew verified effects: none.",
     "achieved"),
    ("**Verification**\nSage verified `x` for `t`: execution did not report success; no new expected effect was verified.",
     "not-verified"),
    ("**Collection verified**\nSage finished graph ingest with status `ingested` and `graph_verified=true`.", "achieved"),
    ("**Collection failed**\nSage could not verify the collection.", "failed"),
    ("**Capability result**\nSage received the result for `x`.\nResult: `ok=True`, `verdict=achieved`", None),
], ids=["verified-progress", "no-verified-effect", "collection-verified", "collection-failed", "self-report-ignored"])
def test_frontier_result_rows_map_to_verdicts(text, value):
    """The frontier's own verification is the verdict; the executor's self-reported Capability result is not."""
    op = sb.Operator(BATTERY, FOOTHOLD, start="G7")
    op.absorb([{"id": 1, "message": text, "metadata": {"special_type": "chat"}}])

    assert [e["value"] for e in op.history if e["kind"] == "verdict"] == ([value] if value else [])
