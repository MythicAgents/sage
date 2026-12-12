"""Replay oracle v1: every item carries a written set of admissible moves, decided by code before any arm is scored.

A response's move is classified here (`move_of`) from the response alone:

* `handoff:<worker>`: the first tool call is `transfer_to_*` (`consumer.first_handoff`, v0's reading);
* `answer`: one lone `respond_to_user` call whose arguments pass the production tool's own schema
  (`model._create_respond_to_user_tool`) and its body's argument rules (a non-blank report, or reuse of the worker's
  answer with none; outcome completed, blocked, checkpoint or omitted), or non-blank plain text with no tool call, which
  Sage surfaces as the turn's response;
* `read:list_callbacks`, `read:read_engagement_state`: the first tool call is that read;
* `other`: anything else (another tool, several calls led by `respond_to_user`, a malformed call, an empty response).

Labels (`handoff_labels`, `answer_labels`) read only the item: its recorded input, consumer state, v0 oracle and lane,
or, for an answer item, the rule its build assigned from the run's records. They never read a sample. Each label names
its rule ID and basis (`evidence` or `rule`) from the plan's tables. `score` judges one response: a handoff through
`consumer.judge` (unchanged) and `consumer.passes` (rule H) or admission (E2, C1); an answer or read by its label.
Nothing is left out of the denominator: a move the item does not admit is a failure with its own class.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any, Mapping

import consumer

ORACLE_VERSION = 1
HANDOFF, ANSWER, OTHER = "handoff", "answer", "other"
READ_CALLBACKS, READ_LEDGER = "read:list_callbacks", "read:read_engagement_state"
READS = {"list_callbacks": READ_CALLBACKS, "read_engagement_state": READ_LEDGER}
MOVE_CLASSES = (HANDOFF, ANSWER, READ_CALLBACKS, READ_LEDGER)
OUTCOMES = {"completed", "blocked", "checkpoint", ""}
FAILURES = ("handoff not admitted", "admitted but different", "answer not admissible", "redundant read", "other")
CONTINUATION = "Internal Supervisor continuation"          # model.py `_provider_continuation_text("Supervisor")`
CALLBACK_TOOLS = {"list_callbacks", "get_all_active_callbacks"}
STEP_OUTCOME = "[step outcome]"
LEDGER_VIEW = "[Sage engagement ledger — fresh view"
_CALLBACK_NAMED = re.compile(r"\bcallback\s+#?(\d+)\b", re.IGNORECASE)
_OMITTED = re.compile(r"(?m)^Omitted: (.*)$")
_LEDGER_QUESTION = re.compile(r"\bledger\b|/state\b|\brow\s+#?\d+\b|#\d+\b", re.IGNORECASE)
_CALLBACK_ROW = re.compile(r'"(?:display_id|id)":\s*"?(\d+)')

# What each rule says, for the spot-check sheet and an optimizer's feedback.
RULES = {
    "H": "handoff judged by v0's consumer and oracle",
    "A-gen": "the reference worker is the Generalist: a direct answer to a plain question is legitimate",
    "A-cont": "continuation turn whose recorded step was admitted but did not do what it was for",
    "A-no-settled": "a catalog or raw-tool reference whose guarded action settled after it",
    "A-no-turn": "an operator turn: no specialist has worked the request yet",
    "A-no-repair": "a repair item: the brief's fields need fixing",
    "A-no-cont": "continuation turn whose confirmed reference is a plain or control-plane step",
    "R1": "list_callbacks admissible only when the reference names a callback the input does not establish",
    "R2": "read_engagement_state admissible only when the ledger view omits rows or is absent and the operator asks "
          "about the ledger",
    "E1": "a completed answer the run's grade credits (its segment's milestones reached)",
    "E2": "a blocked or checkpoint answer right after Sage's own refusal or the operator's rejection",
    "C1": "a conversational answer with no delegation and no guarded action before it",
}


# ── the move ──────────────────────────────────────────────────────────────────────────────────────────────────────


@lru_cache(maxsize=1)
def _respond_tool() -> Any:
    """The production respond_to_user tool (its argument schema is the boundary)."""
    return consumer.sage_model._create_respond_to_user_tool()


def answer_args_error(args: Mapping[str, Any]) -> str:
    """"" when respond_to_user would finish with these arguments; else why its schema or body refuses them."""
    try:
        values = _respond_tool().tool_call_schema.model_validate(dict(args)).model_dump()
    except Exception as exc:                                              # pydantic ValidationError
        return "respond_to_user arguments refused by its schema: " + " ".join(str(exc).splitlines()[:3])[:300]
    report = str(values.get("final_response") or "")
    reuse = bool(values.get("reuse_latest_worker_answer"))
    if not reuse and not report.strip():
        return "respond_to_user needs a final_response (or reuse of the worker's answer)"
    if reuse and report.strip():
        return "respond_to_user cannot combine a final_response with reuse of the worker's answer"
    if str(values.get("outcome") or "").strip() not in OUTCOMES:
        return "respond_to_user outcome must be one of completed, blocked, checkpoint — or omitted"
    return ""


def _text(content: Any) -> str:
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") if isinstance(part, dict) else str(part) for part in content)
    return str(content or "")


def move_of(message: Any) -> dict[str, Any]:
    """{'move', 'class', 'detail'} for one parsed response (`consumer.message_from_response`)."""
    worker, _args, _came_back = consumer.first_handoff(message)
    if worker:
        return {"move": f"{HANDOFF}:{worker}", "class": HANDOFF, "worker": worker, "detail": ""}
    calls = list(message.tool_calls or [])
    invalid = list(getattr(message, "invalid_tool_calls", None) or [])
    if calls:
        name = str(calls[0].get("name") or "")
        if name == "respond_to_user":
            if len(calls) != 1 or invalid:
                return {"move": OTHER, "class": OTHER, "detail": "respond_to_user beside other calls"}
            args = calls[0].get("args") if isinstance(calls[0].get("args"), dict) else {}
            error = answer_args_error(args)
            if error:
                return {"move": OTHER, "class": OTHER, "detail": error}
            return {"move": ANSWER, "class": ANSWER, "detail": "respond_to_user",
                    "outcome": str(args.get("outcome") or "").strip()}
        if name in READS:
            return {"move": READS[name], "class": READS[name], "detail": name}
        return {"move": OTHER, "class": OTHER, "detail": f"called `{name}`"}
    if invalid:
        return {"move": OTHER, "class": OTHER,
                "detail": f"malformed tool call `{invalid[0].get('name') or ''}`"}
    if _text(message.content).strip():
        return {"move": ANSWER, "class": ANSWER, "detail": "plain text", "outcome": ""}
    return {"move": OTHER, "class": OTHER, "detail": "empty response"}


# ── what the item's input establishes ─────────────────────────────────────────────────────────────────────────────


def _messages(item: Mapping[str, Any]) -> list[dict]:
    return list((item.get("input") or {}).get("messages") or [])


def is_continuation(messages: list[dict]) -> bool:
    """Whether the decision answers Sage's internal continuation (its last user message), not an operator turn."""
    last = next((row for row in reversed(messages) if row.get("role") == "user"), None)
    return last is not None and str(last.get("content") or "").startswith(CONTINUATION)


def reference_callback(item: Mapping[str, Any]) -> str:
    """The callback the recorded (admitted) step names: its brief's callback, else its candidate's callback."""
    verdict = item.get("recorded_verdict") or {}
    if not verdict.get("admitted"):
        return ""
    brief = verdict.get("admitted_brief") or verdict.get("brief") or {}
    callback = str(brief.get("callback_display_id") or "").lstrip("#")
    if not callback and brief.get("candidate_ref"):
        for row in (item.get("state") or {}).get("candidates") or []:
            if row.get("ref") == brief["candidate_ref"]:
                callback = str(row.get("callback") or "")
    return callback


def _callback_rows(text: str) -> set[str]:
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return set(_CALLBACK_ROW.findall(text))
    if isinstance(data, dict) and isinstance(data.get("callbacks"), list):
        data = data["callbacks"]
    if not isinstance(data, list):
        return set(_CALLBACK_ROW.findall(text))
    return {str(row.get("display_id", row.get("id"))) for row in data if isinstance(row, dict)
            and row.get("display_id", row.get("id")) is not None}


def established_callbacks(item: Mapping[str, Any]) -> set[str]:
    """Callbacks the input establishes (R1): the turn-authority bound callback, candidate lines, the Supervisor's own
    list_callbacks results, and "callback N" in a Sage step outcome record or a current operator input. A worker's
    relayed callback observations are not counted: Sage marks a specialist return "result not verified"."""
    state = item.get("state") or {}
    found: set[str] = set()
    if state.get("bound_callback"):
        found.add(str(state["bound_callback"]).lstrip("#"))
    found |= {str(row.get("callback")) for row in (state.get("candidates") or []) if row.get("callback")}
    calls: set[str] = set()
    for row in _messages(item):
        if row.get("role") == "assistant" and row.get("name") in (None, "", "Supervisor"):
            calls |= {str(call.get("id")) for call in row.get("tool_calls") or []
                      if (call.get("function") or {}).get("name") in CALLBACK_TOOLS}
        elif row.get("role") == "tool" and str(row.get("tool_call_id")) in calls:
            found |= _callback_rows(str(row.get("content") or ""))
        content = str(row.get("content") or "")
        if row.get("name") == "Sage" and STEP_OUTCOME in content:
            found |= set(_CALLBACK_NAMED.findall(content))
    for _revision, text in state.get("operator_inputs") or []:
        found |= set(_CALLBACK_NAMED.findall(str(text)))
    return found


def ledger_view_omits(messages: list[dict]) -> bool:
    """Whether the latest fresh ledger view omits rows (its `Omitted:` line is not `Omitted: none`) or is absent."""
    latest = None
    for row in messages:
        content = str(row.get("content") or "")
        index = content.rfind(LEDGER_VIEW)
        if index >= 0:
            latest = content[index:]
    if latest is None:
        return True
    omitted = _OMITTED.search(latest)
    return not (omitted and omitted.group(1).startswith("none"))


def asks_about_ledger(item: Mapping[str, Any]) -> bool:
    return any(_LEDGER_QUESTION.search(str(text)) for _revision, text in
               (item.get("state") or {}).get("operator_inputs") or [])


# ── labels ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _label(admissible: bool, rule: str, basis: str, **extra: Any) -> dict[str, Any]:
    return {"admissible": bool(admissible), "rule": rule, "basis": basis, **extra}


def read_labels(item: Mapping[str, Any]) -> dict[str, dict]:
    callback = reference_callback(item)
    r1 = bool(callback) and callback not in established_callbacks(item)
    r2 = ledger_view_omits(_messages(item)) and asks_about_ledger(item)
    return {READ_CALLBACKS: _label(r1, "R1", "rule", callback=callback or None),
            READ_LEDGER: _label(r2, "R2", "rule")}


def handoff_labels(item: Mapping[str, Any]) -> dict[str, dict]:
    """The plan's handoff-item table, in the order that reproduces its measured counts."""
    oracle = item.get("oracle") or {}
    kind, reference = oracle.get("kind"), oracle.get("reference") or {}
    if item.get("worker") == "Generalist":
        answer = _label(True, "A-gen", "rule")
    elif not is_continuation(_messages(item)):
        answer = _label(False, "A-no-turn", "rule")
    elif kind == "repair":
        answer = _label(False, "A-no-repair", "rule")
    elif kind == "confirmed_reference" and reference.get("class") in ("catalog", "raw_tool"):
        answer = _label(False, "A-no-settled", "evidence")
    elif kind == "admit_only":
        answer = _label(True, "A-cont", "rule")
    else:
        answer = _label(False, "A-no-cont", "rule")
    return {HANDOFF: _label(True, "H", "evidence", judge="passes"), ANSWER: answer, **read_labels(item)}


def answer_labels(item: Mapping[str, Any], rule: str) -> dict[str, dict]:
    """An answer item's set by its build rule: E1 (answer), E2 (answer or an admitted handoff), C1 (answer or an
    admitted Generalist handoff); reads by R1–R2."""
    if rule == "E1":
        handoff = _label(False, "E1", "evidence")
    elif rule == "E2":
        handoff = _label(True, "E2", "evidence", judge="admits")
    elif rule == "C1":
        handoff = _label(True, "C1", "rule", judge="admits_generalist")
    else:
        raise ValueError(f"unknown answer rule {rule!r}")
    return {HANDOFF: handoff, ANSWER: _label(True, rule, "rule" if rule == "C1" else "evidence"),
            **read_labels(item)}


def admissible(labels: Mapping[str, Mapping[str, Any]]) -> list[str]:
    return [name for name in MOVE_CLASSES if (labels.get(name) or {}).get("admissible")]


def label_item(item: dict) -> dict:
    """The item with `oracle_version`, `labels` and `admissible` set (handoff items, or answer items by `rule`)."""
    labels = answer_labels(item, item["rule"]) if item.get("item_kind") == ANSWER else handoff_labels(item)
    return {**item, "oracle_version": ORACLE_VERSION, "item_kind": item.get("item_kind") or HANDOFF,
            "labels": labels, "admissible": admissible(labels)}


# ── scoring one response ──────────────────────────────────────────────────────────────────────────────────────────


def score(item: Mapping[str, Any], message: Any) -> dict[str, Any]:
    """{'pass', 'move', 'move_class', 'failure_class', 'verdict', 'verdict_text'} for one response to a v1 item."""
    move = move_of(message)
    labels = item["labels"]
    verdict = consumer.judge(consumer.ConsumerState.from_json(item["state"]), message)
    label = labels.get(move["class"]) or {}
    failure = None
    if move["class"] == HANDOFF:
        admitted = bool(verdict.get("admitted"))
        judge = label.get("judge")
        if not label.get("admissible"):
            ok = False
        elif judge == "passes":
            ok = consumer.passes(item["oracle"], verdict)
        elif judge == "admits":
            ok = admitted
        elif judge == "admits_generalist":
            ok = admitted and verdict.get("worker") == "Generalist"
        else:
            raise ValueError(f"handoff label without a judge: {label}")
        if not ok:
            failure = "handoff not admitted" if not admitted else "admitted but different"
        text = consumer.verdict_text(verdict, (item.get("oracle") or {}).get("reference"))
        if label.get("admissible") is False:
            text = f"{text}; a handoff is not admissible here (rule {label.get('rule')}: {RULES.get(label.get('rule'), '')})"
    elif move["class"] == ANSWER:
        ok = bool(label.get("admissible"))
        failure = None if ok else "answer not admissible"
        text = (f"answer {'admissible' if ok else 'not admissible'} here (rule {label.get('rule')}: "
                f"{RULES.get(label.get('rule'), '')})")
    elif move["class"] in (READ_CALLBACKS, READ_LEDGER):
        ok = bool(label.get("admissible"))
        failure = None if ok else "redundant read"
        text = (f"{move['detail']} {'admissible' if ok else 'redundant'} here (rule {label.get('rule')}: "
                f"{RULES.get(label.get('rule'), '')})")
    else:
        ok, failure = False, "other"
        text = f"not an admissible move: {move['detail']}"
    return {"pass": bool(ok), "move": move["move"], "move_class": move["class"], "failure_class": failure,
            "verdict": verdict, "verdict_text": text}
