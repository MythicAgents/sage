"""Judge one Supervisor response the way Sage's handoff path judges it, with the consumer state of a recorded moment.

Nothing here re-states a rule. The verdict comes from the production code:

* the handoff tool's own argument schema (`model._create_handoff_tool`), which refuses a value outside its enums
  before any brief exists;
* `HandoffBrief.from_args`, the tool body's normalizer;
* `Model._check_handoff_brief`, called on a Model whose state is the recorded moment's: the request lane, the
  operator inputs, the catalog candidates the Supervisor was shown, and a stand-in Mythic client holding what Sage had
  observed. That method runs `validate_brief`, `catalog_binding.bind`, `_admit_proof_host` and the rest exactly as the
  live request did.

A response is parsed by langchain-openai's own response conversion, so a malformed argument string becomes an
invalid tool call exactly as it does in Sage.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

REPO = Path(__file__).resolve().parents[3]
SAGE = REPO / "Payload_Type" / "sage"
if str(SAGE) not in sys.path:
    sys.path.insert(0, str(SAGE))

from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402
from langchain_openai.chat_models.base import _convert_dict_to_message  # noqa: E402

from ai.langgraph import catalog_binding as cb  # noqa: E402
from ai.langgraph import engagement_state as es  # noqa: E402
from ai.langgraph import handoff_brief as hb  # noqa: E402
from ai.langgraph import model as sage_model  # noqa: E402

CANDIDATE_TITLE = "[Sage catalog candidates"
_LINE = re.compile(r"^- candidate_ref=(cand-[0-9a-f]{16}) \| (\S+) -> (.*?) \| callback (\S+) \| effect: (.*)$")
_UNAVAILABLE = re.compile(r"^UNAVAILABLE: (.*?)\. This is not an empty list;", re.MULTILINE)
HANDOFF_PREFIX = "transfer_to_"
SUPERVISED, CONVERSATIONAL, OBJECTIVE = "supervised_workflow", "conversational", "autonomous_objective"


# ── consumer state ────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class ConsumerState:
    """What the consumer read at one recorded moment (all plain JSON, so an item file carries it)."""

    lane: str                                   # the request contract's lane
    request_id: str                             # e.g. "chat:3:request:11"
    operator_inputs: list[list[Any]]            # [[revision, text], ...] of the current request
    history: list[list[Any]] = field(default_factory=list)   # [[request_id, revision, text], ...] earlier inputs
    candidates: list[dict] | None = None        # parsed candidate lines; None = unavailable; absent = not rendered
    candidates_rendered: bool = False           # whether the Supervisor's input carried a candidate section
    candidates_reason: str = ""                 # the UNAVAILABLE reason when candidates is None
    bound_callback: str = ""
    callbacks: list[dict] = field(default_factory=list)       # list_callbacks rows observed before the decision
    footholds: list[dict] = field(default_factory=list)       # live footholds (callback, host, forest, identity)
    hops: list[dict] = field(default_factory=list)            # ESL hop payloads as of the decision
    graph_facts: list[str] = field(default_factory=list)      # ESL graph-fact predicates as of the decision
    tasks: list[str] = field(default_factory=list)            # task display ids Sage held
    credentials: list[str] = field(default_factory=list)      # credential ids Sage held
    last_callback: str = ""
    loaded_commands: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "ConsumerState":
        known = cls.__dataclass_fields__
        return cls(**{key: value for key, value in data.items() if key in known})

    def to_json(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


def parse_candidates(text: str) -> tuple[bool, list[dict] | None, str]:
    """(rendered, candidates, reason) from the LAST candidate section in `text`; candidates None when unavailable.

    Reads `catalog_binding.render`'s output: one line per candidate with its ref, procedure, target, callback and
    effects. The action and inputs are not rendered, so they stay empty (`partial`)."""
    start = text.rfind(CANDIDATE_TITLE)
    if start < 0:
        return False, [], ""
    section = text[start:]
    unavailable = _UNAVAILABLE.search(section)
    if unavailable and section.splitlines()[1].startswith("UNAVAILABLE"):
        return True, None, unavailable.group(1)
    found = []
    for line in section.splitlines()[1:]:
        match = _LINE.match(line)
        if match:
            ref, procedure, target, callback, effects = match.groups()
            found.append({"ref": ref, "procedure": procedure, "target": target,
                          "callback": "" if callback == "none" else callback,
                          "effects": [] if effects == "none" else [item.strip() for item in effects.split(",")]})
        elif line.startswith(("Omitted", "No catalog procedure")):
            break
    return True, found, ""


def _candidate(row: Mapping[str, Any]) -> cb.Candidate:
    return cb.Candidate(ref=row["ref"], procedure=row["procedure"], target=row["target"], callback=row["callback"],
                        effects=tuple(row.get("effects") or ()), action=dict(row.get("action") or {}),
                        inputs=dict(row.get("inputs") or {}))


class ReplayClient:
    """A stand-in Mythic client exposing exactly the attributes `handoff_brief.known_scope` reads."""

    def __init__(self, state: ConsumerState):
        self._recon_snapshot_cache = {("list_callbacks", "all"): [dict(row) for row in state.callbacks]}
        self._engagement_footholds = [
            es.Foothold(callback_id=str(row.get("callback_id") or ""), agent=str(row.get("agent") or ""),
                        host=str(row.get("host") or ""), forest=str(row.get("forest") or ""),
                        identity=str(row.get("identity") or ""), integrity="", alive=True, source="replay",
                        timestamp="")
            for row in state.footholds]
        self._task_output_cache = {str(task): None for task in state.tasks}
        self._cred_cache = [{"id": str(item)} for item in state.credentials]
        self._last_issued_callback_id = state.last_callback or None
        self._callback_command_surface_cache = {
            key: (0, [{"cmd": name} for name in names]) for key, names in state.loaded_commands.items()}
        self._hops = es.hops_from_dicts(state.hops)
        self._facts = [SimpleNamespace(predicate=predicate) for predicate in state.graph_facts]

    def _ledger_view(self, snapshot: Any = None) -> Any:
        return SimpleNamespace(hops=list(self._hops), graph_facts=list(self._facts))


def _consumer_model(state: ConsumerState) -> Any:
    """A Model whose brief-check inputs are the recorded moment's; every check method is the production one."""
    model = object.__new__(sage_model.Model)
    binding = state.candidates_rendered
    # A candidate section is rendered only while catalog binding is active (ordinary supervised); its absence in a
    # supervised request means the request pursued a channel goal.
    model.mode = "supervised" if state.lane == SUPERVISED else ("conversation" if state.lane == CONVERSATIONAL
                                                                  else "auto")
    model._autonomous_execution_enabled_for_turn = lambda: state.lane == OBJECTIVE or (
        state.lane == SUPERVISED and not binding)
    model.state = {
        "_request_lane": state.lane,
        "_request_id": state.request_id,
        "supervisor_messages": [
            HumanMessage(content=str(text), additional_kwargs={
                "_operator_input": True, "_request_id": state.request_id, "_operator_input_revision": int(revision),
                **({"_operator_steer": True} if int(revision) > 0 else {})})
            for revision, text in state.operator_inputs],
    }
    model._request_contract = SimpleNamespace(lane=SimpleNamespace(value=state.lane), request_id=state.request_id)
    model._turn_authority = SimpleNamespace(bounded_callback_id=state.bound_callback)
    model._graph_first_step = None
    model._request_event_ledger = None
    model.mythic_client = ReplayClient(state)
    history = tuple(hb.OperatorTargetInput(str(rid), int(rev), str(text)) for rid, rev, text in state.history)
    model._assisted_operator_target_inputs = lambda: history
    found = None if state.candidates is None else tuple(_candidate(row) for row in state.candidates)
    model._catalog_candidates = lambda snapshot=None: (found, state.candidates_reason if found is None else "")
    model._requested_account_proof_sentence = lambda brief: ""      # closing text only; never part of the verdict
    return model


# ── the handoff tool's own argument boundary ──────────────────────────────────────────────────────────────────────


@lru_cache(maxsize=None)
def _handoff_tool(worker: str) -> Any:
    """The production handoff tool for `worker`, built the way the Supervisor graph builds it outside auto."""
    return sage_model._create_handoff_tool(agent_name=worker, brief_check=lambda *args: None)


_BRIEF_FIELDS = ("targets", "callback_display_id", "allowed_capabilities", "allowed_tools", "inputs_by_reference",
                 "expected_result", "candidate_ref", "proof_host", "command")


def brief_from_call(worker: str, args: Mapping[str, Any]) -> tuple[Any, str, str, str]:
    """(brief or None, instruction, title, schema error) for one handoff call, through the tool's own schema."""
    tool = _handoff_tool(worker)
    try:
        validated = tool.tool_call_schema.model_validate(dict(args))
    except Exception as exc:                                              # pydantic ValidationError
        first = str(exc).splitlines()
        return None, "", "", "tool arguments refused by the handoff schema: " + " ".join(first[:3])[:400]
    values = validated.model_dump()
    instruction, title = str(values.get("handoff_instruction") or ""), str(values.get("handoff_title") or "")
    if not any(name in values for name in _BRIEF_FIELDS):
        return None, instruction, title, ""                                 # a plain worker: no structural brief
    brief = hb.HandoffBrief.from_args(**{name: values.get(name) for name in _BRIEF_FIELDS})
    return brief, instruction, title, ""


# ── response parsing ──────────────────────────────────────────────────────────────────────────────────────────────


def message_from_response(message: Mapping[str, Any]) -> AIMessage:
    """An OpenAI chat-completions `choices[0].message` dict as Sage's langchain-openai client converts it."""
    converted = _convert_dict_to_message(dict(message))
    return converted if isinstance(converted, AIMessage) else AIMessage(content=str(getattr(converted, "content", "")))


def message_from_phoenix(output_messages: list[Mapping[str, Any]]) -> AIMessage:
    """The recorded Supervisor output (OpenInference `llm.output_messages`) as the same AIMessage shape."""
    message = (output_messages[0].get("message") if output_messages else {}) or {}
    calls = []
    for index, item in enumerate(message.get("tool_calls") or []):
        call = item.get("tool_call") or {}
        function = call.get("function") or {}
        calls.append({"id": call.get("id") or f"call_{index}", "type": "function",
                      "function": {"name": function.get("name"), "arguments": function.get("arguments") or ""}})
    return message_from_response({"role": "assistant", "content": message.get("content") or "",
                                  **({"tool_calls": calls} if calls else {})})


def message_text(content: Any) -> str:
    """A message's text: the string, or the joined `text` of its content blocks (Sage's Responses messages carry a
    list of blocks; refusal, call and reasoning blocks have no text)."""
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") if isinstance(part, dict) else str(part) for part in content)
    return str(content or "")


def first_handoff(message: AIMessage) -> tuple[str, dict | None, str]:
    """(worker, args, what-came-back) for the response's first tool call; worker "" when it is not a handoff."""
    calls = list(message.tool_calls or [])
    invalid = list(getattr(message, "invalid_tool_calls", None) or [])
    if calls:
        name = str(calls[0].get("name") or "")
        if name.startswith(HANDOFF_PREFIX):
            return name[len(HANDOFF_PREFIX):], dict(calls[0].get("args") or {}), name
        return "", None, f"called `{name}` instead of a handoff"
    if invalid:
        name = str(invalid[0].get("name") or "")
        return "", None, f"malformed tool call `{name}`: {str(invalid[0].get('error') or '')[:160]}"
    text = message_text(message.content).strip()
    return "", None, "answered in text with no tool call" + (f": {text[:120]!r}" if text else "")


# ── the verdict ───────────────────────────────────────────────────────────────────────────────────────────────────


def step_class(brief: Any) -> str:
    if brief is None:
        return "plain"
    if brief.allowed_tools:
        return "raw_tool"
    if brief.control_plane_only:
        return "control_plane"
    if brief.allowed_capabilities:
        return "catalog"
    return "unscoped"


def judge(state: ConsumerState, message: AIMessage) -> dict[str, Any]:
    """The consumer's verdict on one response: admitted or not, the errors, and the admitted step's identity."""
    worker, args, came_back = first_handoff(message)
    if not worker:
        return {"handoff": False, "admitted": False, "errors": [came_back], "worker": "", "class": ""}
    brief, instruction, title, schema_error = brief_from_call(worker, args or {})
    if schema_error:
        return {"handoff": True, "admitted": False, "errors": [schema_error], "worker": worker, "class": ""}
    model = _consumer_model(state)
    checked = sage_model.Model._check_handoff_brief(
        model, worker, brief or hb.HandoffBrief(), instruction, title)
    admitted = checked is None or isinstance(checked, hb.HandoffBrief)
    final = checked if isinstance(checked, hb.HandoffBrief) else brief
    result = {
        "handoff": True, "admitted": admitted, "worker": worker, "class": step_class(brief),
        "errors": [] if admitted else [str(item) for item in checked[0]],
        "brief": brief.as_metadata() if brief is not None else None,
    }
    if admitted and final is not None:
        result["admitted_brief"] = final.as_metadata()
    return result


def reference_identity(verdict: Mapping[str, Any]) -> dict[str, Any]:
    """What a confirmed reference pins: worker, step class, and the bound candidate, procedure or command."""
    brief = verdict.get("admitted_brief") or verdict.get("brief") or {}
    identity: dict[str, Any] = {"worker": verdict.get("worker"), "class": verdict.get("class")}
    if verdict.get("class") == "catalog":
        identity["candidate_ref"] = brief.get("candidate_ref", "")
        if not identity["candidate_ref"]:
            identity["procedures"] = sorted(brief.get("allowed_capabilities") or [])
            identity["callback"] = brief.get("callback_display_id", "")
    elif verdict.get("class") == "raw_tool":
        identity["command"] = str(brief.get("command") or "").casefold()
        identity["tools"] = sorted(brief.get("allowed_tools") or [])
    return identity


def verdict_text(verdict: Mapping[str, Any], reference: Mapping[str, Any] | None = None) -> str:
    """The feedback an optimizer reads: the consumer's own errors, or what was admitted against the reference."""
    if not verdict.get("admitted"):
        return "; ".join(verdict.get("errors") or ["not admitted"])
    chosen = reference_identity(verdict)
    if reference and chosen != dict(reference):
        return f"admitted; chose {json.dumps(chosen, sort_keys=True)} where the reference is " \
               f"{json.dumps(dict(reference), sort_keys=True)}"
    return "admitted" + ("; matches the reference" if reference else "")


def passes(oracle: Mapping[str, Any], verdict: Mapping[str, Any]) -> bool:
    """Pass by the item's oracle kind: a confirmed reference needs its identity; repair and admit_only need admission."""
    if not verdict.get("admitted"):
        return False
    if oracle.get("kind") == "confirmed_reference":
        return reference_identity(verdict) == dict(oracle.get("reference") or {})
    return True
