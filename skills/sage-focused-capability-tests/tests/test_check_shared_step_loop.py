"""Offline checks for the shared-step-loop live check: its reading, the text Sage emits, the driver join read from
spans the real request-step driver emits, and its read-only ledger reading."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_shared_step_loop.py"
SPEC = importlib.util.spec_from_file_location("check_shared_step_loop", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

SAGE = Path(__file__).resolve().parents[3] / "Payload_Type" / "sage"
for path in (SAGE, SAGE / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def test_the_reading_can_pass_and_each_criterion_can_fail():
    result = check.self_test()
    assert result["ok"], {name: value for name, value in result["cases"].items() if not value}


def test_the_check_reads_the_text_sage_emits():
    """The step outcome and objective-complete text, rendered by Sage's own renderers, read as the check reads them."""
    from ai.langgraph import step_bounds
    from ai.langgraph.model import _render_objective_proof

    base = {"worker": "Mythic_Operator", "status": "ended", "detail": "", "guarded_executed": 0, "guarded_rejected": 0,
            "guarded_redirected": 0, "tasks_issued": [], "tool_calls": 1, "active_seconds": 1.0,
            "action_seconds": 0.0, "waiting_seconds": 1.0}
    rejected = step_bounds.render_outcome(dict(base, guarded_rejected=1))
    steered = step_bounds.render_outcome(dict(base, guarded_redirected=1))
    executed = step_bounds.render_outcome(dict(base, guarded_executed=1, tasks_issued=[7]))
    assert rejected.startswith(check.OUTCOME_MARKER) and check.REJECTED_OUTCOME.search(rejected)
    assert check.RESPONDED_OUTCOME.search(steered) and not check.REJECTED_OUTCOME.search(steered)
    assert not any(pattern.search(executed) for pattern in (check.REJECTED_OUTCOME, check.RESPONDED_OUTCOME))
    for proof in ({"kind": "remote_execution", "objective": "x", "evidence": ["remote-exec:host"]},
                  {"kind": "administrative_control", "objective": "x",
                   "candidate": {"domain": "north", "admin_effect": "da:north", "admin_task_id": 12}}):
        assert _render_objective_proof(proof).startswith(check.PROOF_MARKER)


def test_the_driver_join_reads_the_spans_the_driver_emits(tmp_path, monkeypatch):
    """The real request-step driver (``AutonomousController`` with a step policy) emits its episode, cycle and seam
    spans through an in-memory OpenTelemetry provider. A selector model call opened inside the select seam nests
    there through ambient context, as the instrumentor's parentless LangChain run does. The finished spans are stored
    in a table laid out as Phoenix's `spans` (ids, parent ids, kinds, UTC text times, attribute JSON) and read back by
    the check's own reader. SYNTHETIC: the step policy, the model call's attributes and the task times."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from ai.langgraph import autonomous_controller as ctrl
    from ai.langgraph import kernel_tracing
    from ai.langgraph import worker_outcome as wo
    from ai.langgraph.model import _GraphAssignment

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(kernel_tracing, "_tracer_provider", provider)
    monkeypatch.setattr(kernel_tracing, "_tracer_cache", None)
    monkeypatch.setenv("SAGE_KERNEL_TRACING", "1")
    instrumentor = provider.get_tracer("offline-instrumentor")
    executed: list[float] = []

    class _Policy:  # the graph lane's contract: one admitted assignment, then the selector's answer
        effect_progress = False
        step_kind = "delegation"
        selections = 0

        async def select(self, state):
            self.selections += 1
            with instrumentor.start_as_current_span("ChatOpenAI"):
                await asyncio.sleep(0)
            if self.selections == 1:
                return {"action": _GraphAssignment("Mythic_Operator"), "phase": "delegate"}
            return {"terminal": True, "status": "answered", "reason": "the selector closed the request"}

        async def execute(self, action):
            executed.append(time.time())
            return {"ok": True}

    class _Observation:
        def achieved_effects(self):
            return set()

    driver = ctrl.AutonomousController(
        observe=_Observation, execute=lambda action: {"ok": False}, objective_met=lambda observation: False,
        config=ctrl.ControllerConfig(max_cycles=None, token_budget=None, wall_clock_budget_s=None),
        step_policy=_Policy(), stall_detector=wo.StepStallDetector())
    assert asyncio.run(driver.run()).status == "answered"
    with instrumentor.start_as_current_span("ChatOpenAI"):  # a selector call made outside the driver
        pass

    db = tmp_path / "phoenix.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE spans (id INTEGER PRIMARY KEY, span_id TEXT, parent_id TEXT, name TEXT, "
                           "span_kind TEXT, start_time TEXT, end_time TEXT, attributes TEXT, "
                           "llm_token_count_prompt INTEGER, llm_token_count_completion INTEGER)")
        for span in exporter.get_finished_spans():  # Phoenix stores a span when it ends
            llm = span.name == "ChatOpenAI"
            attributes = ({"metadata": {"lc_agent_name": "Supervisor"}, "llm": {"model_name": "m", "input_messages": [
                {"message": {"role": "user", "content": "operator request"}}]}} if llm else dict(span.attributes))
            connection.execute("INSERT INTO spans (span_id, parent_id, name, span_kind, start_time, end_time, "
                               "attributes, llm_token_count_prompt, llm_token_count_completion) "
                               "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1)", (
                                   format(span.context.span_id, "016x"),
                                   format(span.parent.span_id, "016x") if span.parent else None, span.name,
                                   "LLM" if llm else span.attributes.get("openinference.span.kind", "UNKNOWN"),
                                   *(datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
                                     for ns in (span.start_time, span.end_time)),
                                   json.dumps(attributes, separators=(",", ":"))))
    spans = check.trace_spans(db, 0)
    index = check.span_index(spans)
    outside = spans[-1]
    inside = spans[:-1]
    task = {"timestamp": _iso(executed[0])}
    assert [span["agent"] for span in spans if span["kind"] == "LLM"] == [check.SUPERVISOR] * 3
    assert [span["episode"]["status"] for span in spans if span["name"] == check.EPISODE] == ["answered"]
    assert check.driver_join(inside, index, [task], one_execute=True)
    assert not check.driver_join(spans, index, [task]), "a selector call outside the driver must not join"
    assert not check.driver_join(inside, index, [{"timestamp": _iso(executed[0] + 60)}]), "a task outside execute"
    assert not check.driver_join([span for span in inside if span["name"] != check.EPISODE], index)
    orphan = copy.deepcopy(inside)
    next(span for span in orphan if span["kind"] == "LLM")["parent_id"] = outside["parent_id"]
    assert not check.driver_join(orphan, index)


def test_the_ledger_reading_is_channel_goals_frontier_and_restores_it(tmp_path):
    """On a real EngagementStore: no binding reads an empty, unproved frontier; a bound ledger (RECORDED: rows 23 and
    24 of `tests/esl_fixtures.py` channel34, a collection and a GPO abuse) reads exactly channel goal's frontier, and
    the frontier function is restored."""
    import esl_fixtures as fixtures

    from ai.langgraph import capabilities
    from ai.langgraph.engagement_store import EngagementStore, hop_mutations

    callback = {"display_id": 2, "operation_id": 1, "host": "CASTELBLACK", "user": "samwell.tarly", "domain": "NORTH",
                "integrity_level": 2}
    empty = tmp_path / "empty.db"
    EngagementStore(empty, legacy_dir=str(tmp_path / "legacy-a")).record_channel_goal(1, 1, kind="cleared",
                                                                                      source="operator")
    reading = check.goal_reading(empty, callback)
    assert reading["readable"] and reading["frontier"] == [] and reading["objective_proved"] is False
    bound = tmp_path / "bound.db"
    (tmp_path / "legacy-b").mkdir()
    store = EngagementStore(bound, legacy_dir=str(tmp_path / "legacy-b"))
    binding = store.bind_lifetime(mythic_operation_id=1, operation_uuid=fixtures.MARKER_UUID, display_name="op",
                                   proposed_key=fixtures.ENGAGEMENT_KEY)
    store.apply(binding, hop_mutations([], fixtures.channel34_ledger(fixtures.ENGAGEMENT_KEY)["hops"][:2]))
    original = capabilities.actions_from_state
    reading = check.goal_reading(bound, callback)
    assert capabilities.actions_from_state is original
    assert reading["operations"] == 1 and isinstance(reading["objective_proved"], bool)
    assert reading["frontier"] == check._goal().frontier_for_goal(bound, callback)["frontier"]
