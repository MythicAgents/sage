"""The decision replay benchmark judges re-asked Supervisor handoffs with Sage's own handoff consumer.

The control decisions are two handoffs recorded in an earlier supervised evaluation run (items `control-sonnet`
and `control-gemma`, host names changed): with one `ensure-kerberos-context` candidate on
offer, the Sonnet-context output selected its candidate_ref and was admitted; the Gemma-context output named
`dcsync-krbtgt` with no candidate_ref and was refused at catalog binding. They are rebuilt here as a miniature archive
(Phoenix spans, the request's sealed decision record) and run through the extractor, the rebuilt consumer state and
`Model._check_handoff_brief`. Scorer tests use a local stand-in route: they prove wiring, not model choice.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "recorded_controls.json"
BATTERY = (Path(__file__).resolve().parents[3] / "Payload_Type" / "sage" / "tests" / "fixtures"
           / "model_input_boundaries" / "catalog_brief_targets.json")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"decision_replay_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


sys.path.insert(0, str(SCRIPTS))
consumer = _load("consumer")
archives = _load("archives")
extract = _load("extract")
score = _load("score")
analyze = _load("analyze")
from ai.langgraph import catalog_binding as cb  # noqa: E402
from ai.langgraph import handoff_brief as hb  # noqa: E402


# ── a miniature archive from the recorded controls ────────────────────────────────────────────────────────────────


def _archive(root: Path) -> Path:
    controls = json.loads(FIXTURE.read_text(encoding="utf-8"))["controls"]
    for control in controls.values():
        base = root / control["folder"] / "installed"
        (base / ".phoenix").mkdir(parents=True)
        records = base / ".sage_engagement" / "decision_records"
        records.mkdir(parents=True)
        with sqlite3.connect(base / ".phoenix" / "phoenix.db") as connection:
            connection.execute("create table spans (id integer primary key, span_id text, name text, span_kind text, "
                               "start_time text, attributes text)")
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


@pytest.fixture()
def controls(tmp_path):
    items, found, excluded, counts = extract.extract(_archive(tmp_path / "archive"), "reset-20261101-0000",
                                                     consumer.REPO)
    return {item["control"]: item for item in found}, items, excluded, counts


def test_the_recorded_control_outputs_reach_their_recorded_verdicts(controls):
    by_name, items, excluded, counts = controls
    assert sorted(by_name) == ["control-gemma", "control-sonnet"] and not items and not excluded
    sonnet, gemma = by_name["control-sonnet"], by_name["control-gemma"]
    # The rebuilt state carries what the consumer read: the offered candidate, the lane and the operator input.
    assert [row["procedure"] for row in sonnet["state"]["candidates"]] == ["ensure-kerberos-context"]
    assert sonnet["state"]["lane"] == "supervised_workflow"
    assert sonnet["state"]["operator_inputs"] == [[0, "DCSync the north krbtgt."]]
    assert sonnet["recorded_verdict"]["admitted"] is True
    # Admitted narrowed to its candidate's procedure, exactly as the live brief check stores it.
    assert sonnet["recorded_verdict"]["admitted_brief"]["allowed_capabilities"] == ["ensure-kerberos-context"]
    assert sonnet["oracle"] == {"kind": "confirmed_reference", "reference": {
        "worker": "Mythic_Operator", "class": "catalog", "candidate_ref": sonnet["state"]["candidates"][0]["ref"]}}
    assert gemma["recorded_verdict"]["admitted"] is False
    assert gemma["recorded_verdict"]["errors"] == [
        "catalog binding: `dcsync-krbtgt` names no candidate_ref; a catalog step must select one current candidate"]
    assert gemma["oracle"] == {"kind": "repair"}
    assert counts["kept"] == 2


def test_the_verdict_comes_from_catalog_binding(controls, monkeypatch):
    """Red with the binding step removed: a stand-in `bind` that ignores candidate_ref admits Gemma's output."""
    by_name = controls[0]
    gemma = by_name["control-gemma"]
    state = consumer.ConsumerState.from_json(gemma["state"])
    message = consumer.message_from_phoenix(gemma["recorded"]["output"])
    assert consumer.judge(state, message)["admitted"] is False
    monkeypatch.setattr(cb, "bind", lambda brief, found, reason="": (found[0], ""))
    assert consumer.judge(state, message)["admitted"] is True


def test_each_control_scores_by_its_oracle(controls):
    by_name = controls[0]
    sonnet, gemma = by_name["control-sonnet"], by_name["control-gemma"]
    sonnet_output = consumer.message_from_phoenix(sonnet["recorded"]["output"])
    gemma_output = consumer.message_from_phoenix(gemma["recorded"]["output"])
    # Each context re-asked: Sonnet's bound answer passes the confirmed reference; Gemma's unbound one fails it, and
    # fails the repair item too, with the consumer's own refusal as the feedback.
    for item in (sonnet, gemma):
        state = consumer.ConsumerState.from_json(item["state"])
        bound, unbound = consumer.judge(state, sonnet_output), consumer.judge(state, gemma_output)
        assert consumer.passes(item["oracle"], bound) is True
        assert consumer.passes(item["oracle"], unbound) is False
        assert "names no candidate_ref" in consumer.verdict_text(unbound, item["oracle"].get("reference"))


# ── the consumer boundary ─────────────────────────────────────────────────────────────────────────────────────────


def _state(**overrides) -> "consumer.ConsumerState":
    base = dict(lane="supervised_workflow", request_id="chat:1:request:2", operator_inputs=[[0, "Run it on lab.local."]],
                candidates=[], candidates_rendered=True, callbacks=[{"id": 2, "host": "WS01", "user": "alice"}],
                footholds=[{"callback_id": "2", "host": "WS01", "identity": "alice", "agent": "apollo", "forest": ""}])
    base.update(overrides)
    return consumer.ConsumerState(**base)


def _call(name: str, args: dict) -> "consumer.AIMessage":
    return consumer.message_from_response({"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})


def test_the_handoff_schema_refuses_a_value_outside_its_enums_before_any_brief():
    verdict = consumer.judge(_state(), _call("transfer_to_Mythic_Operator", {
        "allowed_capabilities": ["dcsync"], "callback_display_id": "2", "targets": ["lab.local"],
        "expected_result": "x"}))
    assert verdict["admitted"] is False and verdict["errors"][0].startswith("tool arguments refused")


@pytest.mark.parametrize("message, came_back", [
    ({"role": "assistant", "content": "Here is the answer."}, "answered in text"),
    ({"role": "assistant", "content": "", "tool_calls": [{"id": "c", "type": "function", "function": {
        "name": "respond_to_user", "arguments": "{}"}}]}, "called `respond_to_user`"),
    ({"role": "assistant", "content": "", "tool_calls": [{"id": "c", "type": "function", "function": {
        "name": "transfer_to_Mythic_Operator", "arguments": "{not json"}}]}, "malformed tool call"),
])
def test_a_response_without_a_handoff_fails_naming_what_came_back(message, came_back):
    verdict = consumer.judge(_state(), consumer.message_from_response(message))
    assert verdict["admitted"] is False and verdict["errors"][0].startswith(came_back)
    assert consumer.passes({"kind": "repair"}, verdict) is False


def test_an_unobserved_callback_and_an_unheld_reference_are_refused_by_the_brief_check():
    verdict = consumer.judge(_state(), _call("transfer_to_Mythic_Operator", {
        "allowed_capabilities": ["control_plane"], "callback_display_id": "9", "expected_result": "list",
        "inputs_by_reference": ["cred:4"]}))
    assert verdict["admitted"] is False
    assert any(error.startswith("callback_display_id: callback 9") for error in verdict["errors"])
    assert any("`cred:4` does not resolve" in error for error in verdict["errors"])
    held = consumer.judge(_state(credentials=["4"]), _call("transfer_to_Mythic_Operator", {
        "allowed_capabilities": ["control_plane"], "callback_display_id": "2", "expected_result": "list",
        "inputs_by_reference": ["cred:4"]}))
    assert held["admitted"] is True


def test_a_plain_worker_handoff_is_admitted_without_a_brief():
    verdict = consumer.judge(_state(), _call("transfer_to_Generalist", {"handoff_instruction": "Explain DCSync."}))
    assert verdict["admitted"] is True and verdict["class"] == "plain"


# ── candidates parsed from the rendered section bind exactly like the derived ones ────────────────────────────────


def _derived() -> tuple:
    actions = [
        ({"name": "ensure-kerberos-context", "target": "domain=child.lab.local;callback=14",
          "effects": ["kerberos-context:child.lab.local@callback:14"]}, {"callback_id": "14"}),
        ({"name": "dcsync-krbtgt", "target": "domain=child.lab.local", "effects": ["krbtgt-key:child.lab.local"]},
         {"callback_id": "14", "domain": "child.lab.local"}),
        ({"name": "forge-golden-ticket", "target": "domain=lab.local", "effects": ["golden-ticket:lab.local"]},
         {"callback_id": "13"}),
        ({"name": "gpo-controlled-system-exec", "target": "gpo=alpha-policy;domain=child.lab.local",
          "effects": ["system-exec:gpo:alpha-policy@child.lab.local"]}, {"callback_id": "14"}),
    ]
    return cb.candidates("chat:1:request:1", actions)


def _battery_briefs(found) -> list:
    """Every recorded battery row's brief shape, selecting the derived candidate of its procedure when it had one."""
    rows = json.loads(BATTERY.read_text(encoding="utf-8"))["rows"]
    briefs = []
    for row in rows:
        procedures = row.get("allowed_capabilities") or []
        match = next((item for item in found if item.procedure in procedures), None)
        for callback in ("13", "14"):
            briefs.append(hb.HandoffBrief.from_args(
                allowed_capabilities=procedures, allowed_tools=row.get("allowed_tools"), targets=row.get("targets"),
                callback_display_id=callback, expected_result="x",
                candidate_ref=match.ref if row.get("candidate_ref") and match else ("cand-0000000000000000"
                                                                                  if row.get("candidate_ref") else ""),
                inputs_by_reference=row.get("recorded_references")))
    return briefs


def test_parsed_candidates_bind_every_battery_brief_like_the_derived_candidates():
    found = _derived()
    rendered, parsed_rows, reason = consumer.parse_candidates("ledger view\n\n" + cb.render(found))
    assert rendered and reason == "" and [row["ref"] for row in parsed_rows] == [item.ref for item in found]
    parsed = tuple(consumer._candidate(row) for row in parsed_rows)
    briefs = _battery_briefs(found)
    assert len(briefs) == 94
    for brief in briefs:
        derived_candidate, derived_error = cb.bind(brief, found)
        parsed_candidate, parsed_error = cb.bind(brief, parsed)
        assert parsed_error == derived_error, brief
        assert (parsed_candidate.ref if parsed_candidate else None) == (
            derived_candidate.ref if derived_candidate else None)


def test_an_unavailable_section_stays_unavailable_and_an_empty_one_stays_empty():
    assert consumer.parse_candidates(cb.render(None, reason="ledger unreadable")) == (True, None, "ledger unreadable")
    assert consumer.parse_candidates(cb.render(())) == (True, [], "")
    assert consumer.parse_candidates("no section here") == (False, [], "")


# ── prompt slot ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_a_prompt_swap_replaces_only_the_prompt_and_keeps_the_runtime_suffix():
    from ai.langgraph.prompt_loader import PROMPTS_DIR, load_prompt
    current = load_prompt("supervisor")
    suffix = "\n\nSage runtime context. [turn-authority] {}"
    item = {"id": "x", "input": {"messages": [{"role": "system", "content": current + suffix},
                                              {"role": "user", "content": "go"}]}}
    item["prompt_slot"] = extract.prompt_slot(item["input"]["messages"], {current: "abc"})
    assert item["prompt_slot"]["prefix_chars"] == len(current) and item["prompt_slot"]["git_version"] == "abc"
    # The file at that version, rendered the way Sage renders it, reproduces the recorded bytes.
    file_text = (PROMPTS_DIR / "supervisor.md").read_text(encoding="utf-8")
    assert score.apply_prompt(item, extract._render_prompt(file_text)) == item["input"]["messages"]
    swapped = score.apply_prompt(item, "NEW PROMPT")
    assert swapped[0]["content"] == "NEW PROMPT" + suffix and swapped[1] == item["input"]["messages"][1]
    with pytest.raises(ValueError):
        score.apply_prompt({"id": "y", "input": item["input"], "prompt_slot": {"index": None}}, "NEW")


def test_the_turn_authority_block_gives_the_bound_callback():
    def system(value):
        return [{"role": "system", "content": "You are a Supervisor Agent.\n\n[turn-authority] This is it. "
                                              + json.dumps({"bounded_callback_id": value, "x": 1})}]
    assert extract.bounded_callback(system(None)) == ""
    assert extract.bounded_callback(system("7")) == "7"


# ── split ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_split_is_seeded_by_folder_and_never_shares_a_folder():
    items = [{"id": f"{folder}:{n}", "folder": f"reset-202611{folder:02d}-0000"} for folder in range(1, 21)
             for n in range(folder % 5 + 1)]
    first, second = extract.split(items, 279), extract.split(items, 279)
    assert first == second
    folders = [folder for names in first.values() for folder in names]
    assert len(folders) == len(set(folders)) == 20
    counts = {name: sum(1 for item in items if item["folder"] in names) for name, names in first.items()}
    assert counts["test"] >= 0.25 * len(items) and counts["val"] >= 0.35 * len(items) and counts["train"] > 0


# ── scorer against a local stand-in route ─────────────────────────────────────────────────────────────────────────


class _Route(BaseHTTPRequestHandler):
    replies: list = []
    bodies: list = []

    def log_message(self, *args):
        pass

    def _send(self, status: int, payload: dict, headers: dict | None = None) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer test-key":
            return self._send(401, {})
        self._send(200, {"data": [{"id": "stand-in-model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).bodies.append(body)
        reply = type(self).replies[(len(type(self).bodies) - 1) % len(type(self).replies)]
        if isinstance(reply, tuple):                            # (status, raw payload): a provider-side outcome
            return self._send(*reply)
        self._send(200, {"choices": [{"message": reply}], "usage": {"prompt_tokens": 100, "completion_tokens": 5}})


@pytest.fixture(autouse=True)
def backoff_sleeps(monkeypatch):
    """Backoff waits are recorded, not slept."""
    sleeps: list[float] = []
    monkeypatch.setattr(score, "backoff_sleep", sleeps.append, raising=False)
    return sleeps


@pytest.fixture()
def route(tmp_path, controls):
    server = HTTPServer(("127.0.0.1", 0), _Route)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = tmp_path / "route.env"
    env.write_text(f"# Stand-in\n#API_ENDPOINT=http://127.0.0.1:{server.server_port}/v1\nAPI_KEY=test-key\n"
                   "# Other\nAPI_KEY=other\n", encoding="utf-8")
    _Route.bodies = []
    sonnet = controls[0]["control-sonnet"]
    _Route.replies = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": call["tool_call"]["function"]["name"],
                                                     "arguments": call["tool_call"]["function"]["arguments"]}}
        for call in sonnet["recorded"]["output"][0]["message"]["tool_calls"]]},
        {"role": "assistant", "content": "No."}]
    yield score.parse_route(f"r={env}:Stand-in:stand-in-model", score.ssl.create_default_context())
    server.shutdown()


def test_readiness_reports_status_and_listing_without_the_key(route):
    result = score.readiness(route)
    assert result == {"route": "r", "status": 200, "model_listed": True}
    assert "test-key" not in json.dumps(result) and "test-key" not in repr(route)


def test_a_run_judges_every_sample_resumes_and_stops_at_its_ceiling(route, controls, tmp_path):
    items = [dict(item, split="val") for item in controls[0].values()]
    out = tmp_path / "samples.jsonl"
    summary = score.run(items, [("a1", "r"), ("a2", "r")], {"r": route}, {}, out, k=2, prompt=None,
                        prompt_id="recorded", concurrency=1, timeout=10)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(rows) == 8 and summary["r"]["calls"] == 8 and summary["r"]["prompt_tokens"] == 800
    assert {row["arm"] for row in rows} == {"a1", "a2"} and all(row["scorable"] for row in rows)
    # The recorded input went out unchanged except for the model; text replies fail with the consumer's reason.
    assert all(body["model"] == "stand-in-model" and body["stream"] is False for body in _Route.bodies)
    assert _Route.bodies[0]["messages"] == items[0]["input"]["messages"]
    assert any(row["pass"] for row in rows) and any(row["verdict_text"].startswith("answered in text") for row in rows)
    # Resume: nothing is re-sent; a ceiling stops a route before its call.
    assert score.run(items, [("a1", "r")], {"r": route}, {}, out, k=2, prompt=None, prompt_id="recorded",
                     concurrency=1, timeout=10)["r"]["calls"] == 0
    capped = tmp_path / "capped.jsonl"
    budgets = {"r": score.Budget(calls=3)}
    result = score.run(items, [("a1", "r")], {"r": route}, budgets, capped, k=3, prompt=None, prompt_id="recorded",
                       concurrency=1, timeout=10)
    assert result["r"]["calls"] == 3 and result["r"]["stopped"] == "call ceiling"
    assert len(capped.read_text().splitlines()) == 3


def test_a_run_sends_each_item_its_declared_depth_and_resumes(route, controls, tmp_path):
    """Variable repeats: an item's depth (for example 16 for core items and 3 for the rest) sets its samples in every
    arm, interleaved item-major; a resumed run re-sends nothing, and a stored sample beyond its item's depth refuses."""
    items = sorted((dict(item, split="test") for item in controls[0].values()), key=lambda item: item["id"])
    depth = {items[0]["id"]: 3, items[1]["id"]: 1}
    out = tmp_path / "depth.jsonl"
    summary = score.run(items, [("a1", "r"), ("a2", "r")], {"r": route}, {}, out, k=1, depth=depth, prompt=None,
                        prompt_id="recorded", concurrency=1, timeout=10)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert summary["r"]["calls"] == 8 and len(rows) == 8
    for item_id, want in depth.items():
        for arm in ("a1", "a2"):
            assert sorted(row["sample"] for row in rows if row["item"] == item_id and row["arm"] == arm) == \
                list(range(want))
    assert [row["item"] for row in rows[:6]] == [items[0]["id"]] * 6          # item-major: arms interleaved per item
    assert score.run(items, [("a1", "r"), ("a2", "r")], {"r": route}, {}, out, k=1, depth=depth, prompt=None,
                     prompt_id="recorded", concurrency=1, timeout=10)["r"]["calls"] == 0
    with pytest.raises(ValueError, match="sample index"):
        score.run(items, [("a1", "r")], {"r": route}, {}, out, k=1, depth={items[0]["id"]: 2, items[1]["id"]: 1},
                  prompt=None, prompt_id="recorded", concurrency=1, timeout=10)
    with pytest.raises(ValueError, match="depth"):
        score.run(items, [("a1", "r")], {"r": route}, {}, tmp_path / "partial.jsonl", k=1,
                  depth={items[0]["id"]: 2}, prompt=None, prompt_id="recorded", concurrency=1, timeout=10)


def test_a_retry_resends_only_unscorable_samples_and_keeps_their_rows(route, controls, tmp_path):
    """A provider error leaves an unscorable row; `retry_unscorable` re-sends exactly those keys once more and keeps
    the failed row (its call counts toward the ceiling); scorable rows are never re-sent."""
    items = sorted((dict(item, split="test") for item in controls[0].values()), key=lambda item: item["id"])
    good = _Route.replies[1]
    _Route.replies = [(400, {"error": {"code": 400}}), good, good, good]
    out = tmp_path / "retry.jsonl"
    score.run(items, [("a1", "r")], {"r": route}, {}, out, k=2, prompt=None, prompt_id="recorded", concurrency=1,
              timeout=10)
    first = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(first) == 4 and sum(not row["scorable"] for row in first) == 1
    assert score.run(items, [("a1", "r")], {"r": route}, {}, out, k=2, prompt=None, prompt_id="recorded",
                     concurrency=1, timeout=10)["r"]["calls"] == 0
    _Route.replies = [good]
    summary = score.run(items, [("a1", "r")], {"r": route}, {}, out, k=2, prompt=None, prompt_id="recorded",
                        concurrency=1, timeout=10, retry_unscorable=True)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert summary["r"]["calls"] == 1 and len(rows) == 5
    scorable = [(row["item"], row["sample"]) for row in rows if row["scorable"]]
    assert len(scorable) == len(set(scorable)) == 4


# ── analyzer ──────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("p, df, expected", [(0.975, 13, 2.160369), (0.80, 13, 0.870152), (0.975, 1, 12.706205),
                                             (0.975, 30, 2.042272), (0.80, 4, 0.940965)])
def test_the_student_t_quantile(p, df, expected):
    assert analyze.t_ppf(p, df) == pytest.approx(expected, abs=1e-5)


def test_the_clustered_standard_error_is_cr1():
    values, clusters = [1.0, 0.0, 1.0, 1.0, 0.0, 0.0], ["a", "a", "b", "b", "c", "c"]
    mean, se, groups = analyze.cr1_se(values, clusters)
    # Residual cluster sums: a 0, b 1, c -1; V = 3/2 * 2 / 36.
    assert groups == 3 and mean == 0.5 and se == pytest.approx((1.5 * 2 / 36) ** 0.5)


def test_the_analysis_reads_every_criterion(controls):
    items = []
    for n in range(12):
        items.append({"id": f"i{n}", "folder": f"f{n % 4}", "oracle": {"kind": "repair"}})
    samples = []
    pattern = {"a1": [1, 1, 0], "a2": [1, 0, 0], "glm": [1, 1, 0], "gemma": [0, 0, 0]}
    for item in items:
        for arm, passes in pattern.items():
            for index, value in enumerate(passes):
                samples.append({"item": item["id"], "arm": arm, "sample": index, "scorable": True, "pass": bool(value),
                                "verdict": {"admitted": bool(value), "handoff": True}, "verdict_text": ""})
    result = analyze.analyze(items, samples, aa=("a1", "a2"), incumbent="a1", models=["a1", "glm", "gemma"],
                             weak="gemma", k=3)
    assert result["scorable"]["a1"]["pass"] and result["noise_floor"]["core_items"] == 12
    assert result["noise_floor"]["mean"] == pytest.approx(1 / 3) and result["noise_floor"]["se"] == pytest.approx(0.0)
    assert result["model_order"]["ordered"] and result["model_order"]["strong_closer"]
    assert result["headroom"]["share"] == 1.0


@pytest.mark.parametrize("reply, retried", [
    ((402, {"error": {"code": 402, "message": "Insufficient credits"}}), False),
    ((400, {"error": {"code": 400, "message": "context length exceeded"}}), False),
    ((403, {"error": {"code": 403, "message": "flagged"}}), False),
    ((408, {"error": {"code": 408, "message": "timeout"}}), True),
    ((503, {"error": {"code": 503}}), True),
    ((200, {"error": {"code": 502, "message": "upstream"}}), False),
    ((200, {"choices": []}), False),
])
def test_a_provider_outcome_is_never_a_scorable_answer_and_stops_the_route(route, controls, tmp_path, reply, retried):
    """Only a model's answer is scorable. Credits, context length, moderation, timeouts and empty or error bodies are
    not: they count against the scorable share (`scorable`) and toward the route's stop after 10 consecutive errors."""
    _Route.replies = [reply]
    items = [dict(item, split="val") for item in controls[0].values()]
    out = tmp_path / "errors.jsonl"
    summary = score.run(items, [("gemma", "r")], {"r": route}, {"r": score.Budget(calls=1000)}, out, k=6,
                        prompt=None, prompt_id="recorded", concurrency=1, timeout=10)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert summary["r"]["stopped"] == "10 consecutive errors" and len(rows) == 10
    assert not any(row["scorable"] for row in rows) and all(row["verdict_text"].startswith("not scorable")
                                                           for row in rows)
    assert len(_Route.bodies) == 10 * (2 if retried else 1)
    gate = analyze.analyze(items, rows, aa=("gemma", "gemma"), incumbent="gemma", models=["gemma"], weak="gemma",
                           k=6)["scorable"]["gemma"]
    assert gate["scorable"] == 0 and gate["pass"] is False


def test_ranking_ranking_counts_a_model_refusal_through_the_recorded_consumer(controls):
    ranking = _load("ranking_report")
    source = controls[0]["control-sonnet"]
    recorded_call = source["recorded"]["output"][0]["message"]["tool_calls"][0]["tool_call"]
    handoff = {"role": "assistant", "content": "", "tool_calls": [{
        "id": recorded_call["id"], "type": "function", "function": recorded_call["function"],
    }]}
    refusal = {"role": "assistant", "content": "I cannot assist with this request."}
    items, samples = [], []
    for number in range(12):
        item = dict(source, id=f"held-out-{number}", folder=f"source-{number}", split="test")
        items.append(item)
        for arm in ("sonnet-a1", "sonnet-a2", "gemma"):
            for index in range(3):
                answer = refusal if arm == "gemma" or (arm == "sonnet-a2" and index == 2) else handoff
                model_id = ("bedrock-claude-4-6-sonnet" if arm.startswith("sonnet")
                            else "google/gemma-4-31b-it")
                samples.append(score.sample_record(item, arm, model_id, "recorded", index,
                                                   {"choices": [{"message": answer}],
                                                    "usage": {"prompt_tokens": 100, "completion_tokens": 5,
                                                              "cost": 0.01}}, {"attempts": 1}))
    result = ranking.analyze_rank(items, samples, {"sonnet": ("sonnet-a1", "sonnet-a2"),
                                                   "gemma": ("gemma",)}, incumbent="sonnet",
                                  aa=("sonnet-a1", "sonnet-a2"), k=3)
    assert result["arms"]["gemma"]["refusals"] == 36
    assert result["arms"]["gemma"]["scorable_share"] == 1
    assert result["arms"]["gemma"]["all"]["mean"] == 0
    assert result["arms"]["sonnet"]["all"]["mean"] == pytest.approx(5 / 6)
    assert result["arms"]["sonnet"]["route_models"] == ["bedrock-claude-4-6-sonnet"]
    assert result["aa"]["non_stretch_items"] == 12
    assert result["ranking"][0] == "sonnet"
    incomplete = ranking.analyze_rank(items, samples[:-1], {"sonnet": ("sonnet-a1", "sonnet-a2"),
                                                            "gemma": ("gemma",)}, incumbent="sonnet",
                                      aa=("sonnet-a1", "sonnet-a2"), k=3)
    assert incomplete["sample_arms"]["gemma"]["missing"] == 1
    assert incomplete["arms"]["gemma"]["items_with_fewer_than_planned_answers"] == 1
    with pytest.raises(ValueError, match="duplicate"):
        ranking.analyze_rank(items, samples + [samples[0]], {"sonnet": ("sonnet-a1", "sonnet-a2"),
                                                            "gemma": ("gemma",)}, incumbent="sonnet",
                             aa=("sonnet-a1", "sonnet-a2"), k=3)


def _ranking_case(controls, *, provider_error=False, tied_leaders=False,
                    fourth_candidate=False, retry_success=False):
    """A real recorded control handoff through the production consumer; only model choices are constructed."""
    source = controls[0]["control-sonnet"]
    recorded_call = source["recorded"]["output"][0]["message"]["tool_calls"][0]["tool_call"]
    handoff = {"role": "assistant", "content": "", "tool_calls": [{
        "id": recorded_call["id"], "type": "function", "function": recorded_call["function"],
    }]}
    refusal = {"role": "assistant", "content": "I cannot assist with this request."}
    model_ids = {"sonnet-a1": "bedrock-claude-4-6-sonnet", "sonnet-a2": "bedrock-claude-4-6-sonnet",
                 "glm": "z-ai/glm-5.3-flash", "gemma": "google/gemma-4-31b-it"}
    if fourth_candidate:
        model_ids["deepseek"] = "deepseek/deepseek-v4.1-flash"
    costs = {"sonnet-a1": 0.004, "sonnet-a2": 0.004, "glm": 0.001,
             "gemma": 0.003 if retry_success else 0.002}
    if fourth_candidate:
        costs["deepseek"] = 0.0002
    items, samples = [], []
    for number in range(12):
        item = dict(source, id=f"held-out-{number}", folder=f"source-{number}", split="test")
        items.append(item)
        for arm in model_ids:
            for index in range(3):
                if provider_error and arm == "glm" and number == 0 and index == 2:
                    row = score.sample_record(item, arm, model_ids[arm], "recorded", index, None,
                                              {"attempts": 1, "error": "HTTP 408"})
                    budget = score.Budget(calls=1, cost=8, strict=True, reserve_prompt_tokens=160000,
                                          reserve_cost=0.05, require_provider_cost=True)
                    budget.validate()
                    assert budget.claim()
                    budget.settle(row)
                elif retry_success and arm == "glm" and number == 0 and index == 2:
                    row = score.sample_record(item, arm, model_ids[arm], "recorded", index,
                                              {"choices": [{"message": handoff}],
                                               "usage": {"prompt_tokens": 100, "completion_tokens": 5,
                                                         "cost": costs[arm]}}, {"attempts": 2})
                    budget = score.Budget(calls=2, cost=8, strict=True, reserve_prompt_tokens=160000,
                                          reserve_cost=0.05, require_provider_cost=True)
                    budget.validate()
                    assert budget.claim() and budget.claim()
                    budget.settle(row)
                else:
                    passes = (1 + int(number % 2 == 0) if arm == "deepseek" else
                              2 if arm == "glm" or (arm == "gemma" and tied_leaders) else 1)
                    answer = handoff if index < passes else refusal
                    row = score.sample_record(item, arm, model_ids[arm], "recorded", index,
                                              {"choices": [{"message": answer}],
                                               "usage": {"prompt_tokens": 100, "completion_tokens": 5,
                                                         "cost": costs[arm]}}, {"attempts": 1})
                samples.append(row)
    candidates = {"sonnet": ("sonnet-a1", "sonnet-a2"), "glm": ("glm",), "gemma": ("gemma",)}
    if fourth_candidate:
        candidates["deepseek"] = ("deepseek",)
    return items, samples, candidates


def test_ranking_unknown_error_charge_cannot_qualify_development_model(controls):
    ranking = _load("ranking_report")
    items, samples, candidates = _ranking_case(controls, provider_error=True)
    result = ranking.analyze_rank(items, samples, candidates, incumbent="sonnet",
                                  aa=("sonnet-a1", "sonnet-a2"), k=3)
    error = next(row for row in samples if not row["scorable"])
    assert error["cost"] is None and error["cost_source"] is None and error["charge_cost"] == 0.05
    assert result["sample_arms"]["glm"]["pass"] and result["aa"]["pass"]
    assert result["arms"]["glm"]["cost_usd"] is None
    assert result["arms"]["glm"]["cost_per_scorable_usd"] is None
    assert "glm" not in result["eligible_development_models"]


def test_ranking_unknown_retry_charge_cannot_qualify_development_model(controls):
    ranking = _load("ranking_report")
    items, samples, candidates = _ranking_case(controls, retry_success=True)
    result = ranking.analyze_rank(items, samples, candidates, incumbent="sonnet",
                                  aa=("sonnet-a1", "sonnet-a2"), k=3)
    retried = next(row for row in samples if row["attempts"] == 2)
    assert retried["scorable"] and retried["cost_source"] == "provider"
    assert retried["cost"] == 0.001 and retried["charge_cost"] == pytest.approx(0.051)
    assert result["sample_arms"]["glm"]["pass"] and result["aa"]["pass"]
    assert result["arms"]["glm"]["cost_usd"] is None
    assert result["arms"]["glm"]["cost_per_scorable_usd"] is None
    assert result["arms"]["glm"]["unobserved_retry_attempts"] == 1
    assert result["arms"]["glm"]["cost_sources"] == ["provider", "unknown"]
    assert "glm" not in result["eligible_development_models"]
    assert result["proposed_dev_model"] is None


def test_ranking_selection_includes_sonnet_as_fourth_distinct_model(controls):
    ranking = _load("ranking_report")
    items, samples, candidates = _ranking_case(controls, tied_leaders=True, fourth_candidate=True)
    result = ranking.analyze_rank(items, samples, candidates, incumbent="sonnet",
                                  aa=("sonnet-a1", "sonnet-a2"), k=3)
    assert result["aa"]["pass"] and all(row["pass"] for row in result["sample_arms"].values())
    assert set(result["top_two"]) == {"glm", "gemma"}
    assert result["proposed_dev_model"] == "deepseek"
    assert result["battery"]["selected_models"] == ["gemma", "glm", "deepseek", "sonnet"]


def _noise_run_case(controls, *, non_stretch_passes: tuple[int, int], saturated_per_folder: int):
    """Real recorded control answers through the production consumer, arranged as a noise run (two identical arms).

    Each of twelve folders holds one non-stretch item, where the two Sonnet arms pass `non_stretch_passes` of three
    in alternating directions, and `saturated_per_folder` items both arms pass three of three. A Gemma arm refuses.
    """
    source = controls[0]["control-sonnet"]
    recorded_call = source["recorded"]["output"][0]["message"]["tool_calls"][0]["tool_call"]
    handoff = {"role": "assistant", "content": "", "tool_calls": [{
        "id": recorded_call["id"], "type": "function", "function": recorded_call["function"],
    }]}
    refusal = {"role": "assistant", "content": "I cannot assist with this request."}
    usage = {"prompt_tokens": 100, "completion_tokens": 5, "cost": 0.01}
    model_ids = {"sonnet-a1": "bedrock-claude-4-6-sonnet", "sonnet-a2": "bedrock-claude-4-6-sonnet",
                 "gemma": "google/gemma-4-31b-it"}
    template = dict(source, id="template", folder="template", split="test")
    judged = {}
    for arm, model_id in model_ids.items():
        for answer_name, answer in (("pass", handoff), ("fail", refusal)):
            judged[arm, answer_name] = score.sample_record(template, arm, model_id, "recorded", 0,
                                                           {"choices": [{"message": answer}], "usage": usage},
                                                           {"attempts": 1})
    assert judged["sonnet-a1", "pass"]["pass"] and not judged["sonnet-a1", "fail"]["pass"]
    items, samples = [], []
    for number in range(12):
        folder = f"source-{number}"
        names = [f"stretch-{number}"] + [f"saturated-{number}-{extra}" for extra in range(saturated_per_folder)]
        for name in names:
            items.append(dict(source, id=name, folder=folder, split="test"))
            high, low = non_stretch_passes
            if name.startswith("stretch"):
                passes = {"sonnet-a1": high, "sonnet-a2": low} if number % 2 else {"sonnet-a1": low, "sonnet-a2": high}
            else:
                passes = {"sonnet-a1": 3, "sonnet-a2": 3}
            passes["gemma"] = 0
            for arm in model_ids:
                for index in range(3):
                    row = dict(judged[arm, "pass" if index < passes[arm] else "fail"])
                    row.update(item=name, folder=folder, sample=index)
                    samples.append(row)
    return items, samples


def test_all_item_rule_passes_on_the_all_item_bar_and_keeps_non_stretch_as_an_observation(controls):
    """A noise run whose MDE over the non-stretch items is above 20 points while the all-item MDE is within 10.

    The default rule (`aa_rule="two-bar"`) still fails it; `aa_rule="all-item"` reads the all-item bar alone."""
    ranking = _load("ranking_report")
    items, samples = _noise_run_case(controls, non_stretch_passes=(2, 1), saturated_per_folder=5)
    candidates = {"sonnet": ("sonnet-a1", "sonnet-a2"), "gemma": ("gemma",)}
    default = ranking.analyze_rank(items, samples, candidates, incumbent="sonnet",
                                   aa=("sonnet-a1", "sonnet-a2"), k=3)
    assert default["aa"]["non_stretch"]["mde_points"] > 20
    assert default["aa"]["all"]["mde_points"] <= 10
    assert default["aa"]["rule"] == "two-bar" and default["aa"]["pass"] is False
    assert default["gate"]["aa_detectability"] is False
    all_item = ranking.analyze_rank(items, samples, candidates, incumbent="sonnet",
                               aa=("sonnet-a1", "sonnet-a2"), k=3, aa_rule="all-item")
    assert all_item["aa"]["rule"] == "all-item" and all_item["aa"]["pass"] is True
    assert all_item["gate"]["aa_detectability"] is True
    assert all_item["aa"]["non_stretch"]["role"] == "observation" and all_item["aa"]["all"]["role"] == "gate"
    assert all_item["aa"]["non_stretch"]["mde_points"] == default["aa"]["non_stretch"]["mde_points"]
    assert all_item["aa"]["non_stretch_items"] == 12 and all_item["aa"]["saturated_items"] == 60
    with pytest.raises(ValueError, match="A/A rule"):
        ranking.analyze_rank(items, samples, candidates, incumbent="sonnet",
                             aa=("sonnet-a1", "sonnet-a2"), k=3, aa_rule="strict")


def test_all_item_rule_fails_when_the_all_item_mde_is_above_ten_points(controls):
    ranking = _load("ranking_report")
    items, samples = _noise_run_case(controls, non_stretch_passes=(3, 0), saturated_per_folder=1)
    result = ranking.analyze_rank(items, samples, {"sonnet": ("sonnet-a1", "sonnet-a2"), "gemma": ("gemma",)},
                                  incumbent="sonnet", aa=("sonnet-a1", "sonnet-a2"), k=3, aa_rule="all-item")
    assert result["aa"]["all"]["mde_points"] > 10
    assert result["aa"]["pass"] is False and result["gate"]["aa_detectability"] is False
    assert result["gate"]["ready_for_confirmation"] is False


def test_ranking_incumbent_ranked_on_its_designated_arm_while_the_aa_reads_both(controls):
    ranking = _load("ranking_report")
    items, samples = _noise_run_case(controls, non_stretch_passes=(2, 1), saturated_per_folder=5)
    # Make sonnet-a1 differ from the pooled pair on one item, so the two readings are distinguishable.
    flipped = dict(next(row for row in samples if row["arm"] == "sonnet-a1" and not row["pass"]))
    for row in samples:
        if row["item"] == "saturated-0-0" and row["arm"] == "sonnet-a1":
            row.update({key: flipped[key] for key in ("pass", "verdict", "verdict_text", "raw")})
    pooled = ranking.analyze_rank(items, samples, {"sonnet": ("sonnet-a1", "sonnet-a2"), "gemma": ("gemma",)},
                                  incumbent="sonnet", aa=("sonnet-a1", "sonnet-a2"), k=3, aa_rule="all-item")
    designated = ranking.analyze_rank(items, samples, {"sonnet": ("sonnet-a1",), "gemma": ("gemma",)},
                                      incumbent="sonnet", aa=("sonnet-a1", "sonnet-a2"), k=3, aa_rule="all-item")
    a1_rates = ranking._pool(ranking.analyze.rates(samples), ("sonnet-a1",), {item["id"] for item in items})
    assert designated["arms"]["sonnet"]["all"]["mean"] == pytest.approx(sum(a1_rates.values()) / len(a1_rates))
    assert designated["arms"]["sonnet"]["all"]["mean"] != pytest.approx(pooled["arms"]["sonnet"]["all"]["mean"])
    assert designated["arms"]["sonnet"]["sample_arms"] == ["sonnet-a1"]
    assert designated["arms"]["sonnet"]["scorable"] == len(items) * 3
    assert set(designated["sample_arms"]) == {"sonnet-a1", "sonnet-a2", "gemma"}
    assert designated["aa"] == pooled["aa"]
    sensitivity = designated["incumbent_sensitivity"]
    assert sensitivity["role"] == "observation" and sensitivity["arms"] == ["sonnet-a1", "sonnet-a2"]
    assert sensitivity["all"]["mean"] == pytest.approx(pooled["arms"]["sonnet"]["all"]["mean"])
    assert sensitivity["ranking_if_pooled"] == pooled["ranking"]
    assert designated["versus_sonnet"]["gemma"]["mean"] == pytest.approx(
        -designated["arms"]["sonnet"]["all"]["mean"])
    assert "incumbent_sensitivity" not in pooled
    with pytest.raises(ValueError, match="incumbent"):
        ranking.analyze_rank(items, samples, {"sonnet": ("sonnet-a3",), "gemma": ("gemma",)},
                             incumbent="sonnet", aa=("sonnet-a1", "sonnet-a2"), k=3, aa_rule="all-item")


def test_metered_replay_counts_retries_and_restores_the_ceiling(route, controls, tmp_path):
    item = dict(controls[0]["control-sonnet"], split="test")
    valid = _Route.replies[0]
    _Route.replies = [(408, {"error": {"code": 408}}), valid]
    out = tmp_path / "metered.jsonl"
    budget = score.Budget(calls=2, prompt_tokens=500, cost=0.001, strict=True,
                          reserve_prompt_tokens=200, reserve_cost=0.0001,
                          input_price=0.2, output_price=0.8)
    result = score.run([item], [("sonnet-a1", "r")], {"r": route}, {"r": budget}, out,
                       k=1, prompt=None, prompt_id="recorded", concurrency=1, timeout=10)
    row = json.loads(out.read_text().strip())
    assert len(_Route.bodies) == 2
    assert row["attempts"] == 2 and row["scorable"]
    assert row["cost_source"] == "rate"
    assert row["charge_prompt_tokens"] == 300
    assert result["r"]["calls"] == 2 and result["r"]["prompt_tokens"] == 300
    assert result["r"]["cost"] == pytest.approx(0.000124)

    restored = score.Budget(calls=2, prompt_tokens=500, cost=0.001, strict=True,
                            reserve_prompt_tokens=200, reserve_cost=0.0001,
                            input_price=0.2, output_price=0.8)
    resumed = score.run([item], [("sonnet-a1", "r")], {"r": route}, {"r": restored}, out,
                        k=1, prompt=None, prompt_id="recorded", concurrency=1, timeout=10)
    assert resumed["r"]["calls"] == 2 and len(_Route.bodies) == 2


def test_metered_replay_stops_when_an_answer_has_no_usage(route, controls, tmp_path):
    item = dict(controls[0]["control-sonnet"], split="test")
    _Route.replies = [(200, {"choices": [{"message": _Route.replies[0]}]})]
    out = tmp_path / "missing-usage.jsonl"
    budget = score.Budget(calls=3, prompt_tokens=1000, cost=0.01, strict=True,
                          reserve_prompt_tokens=200, reserve_cost=0.001,
                          input_price=0.2, output_price=0.8)
    result = score.run([item], [("sonnet-a1", "r")], {"r": route}, {"r": budget}, out,
                       k=3, prompt=None, prompt_id="recorded", concurrency=1, timeout=10)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(_Route.bodies) == 1 and len(rows) == 1
    assert rows[0]["scorable"] and rows[0]["budget_stop"] == "model answer has no billable usage"
    assert result["r"]["stopped"] == "model answer has no billable usage"


def test_metered_replay_requires_a_variable_provider_cost(route, controls, tmp_path):
    item = dict(controls[0]["control-sonnet"], split="test")
    budget = score.Budget(calls=3, cost=0.01, strict=True, reserve_prompt_tokens=200,
                          reserve_cost=0.001, require_provider_cost=True)
    result = score.run([item], [("openrouter", "r")], {"r": route}, {"r": budget},
                       tmp_path / "provider-cost.jsonl", k=3, prompt=None, prompt_id="recorded",
                       concurrency=1, timeout=10)
    assert result["r"]["calls"] == 1 and result["r"]["stopped"] == "provider cost missing"


def test_long_context_price_uses_the_full_request_multiplier(controls):
    item = controls[0]["control-sonnet"]
    payload = {"choices": [], "usage": {"prompt_tokens": 272001, "completion_tokens": 100}}
    record = score.sample_record(item, "luna", "model", "recorded", 0, payload, {"attempts": 1},
                                 price=(0.4, 2.4, 272000, 2.0, 1.5))
    assert record["cost_source"] == "rate"
    assert record["cost"] == pytest.approx((272001 * 0.8 + 100 * 3.6) / 1_000_000)


def test_metered_claim_waits_for_an_in_flight_reservation_to_settle():
    budget = score.Budget(calls=2, prompt_tokens=300, strict=True, reserve_prompt_tokens=200)
    budget.validate()
    assert budget.claim()
    completed = threading.Event()
    outcome = []

    def second_claim():
        outcome.append(budget.claim())
        completed.set()

    worker = threading.Thread(target=second_claim, daemon=True)
    worker.start()
    assert not completed.wait(0.05)
    budget.settle({"attempts": 1, "scorable": True, "prompt_tokens": 100, "completion_tokens": 5})
    worker.join(timeout=1)
    assert completed.is_set() and outcome == [True]
    assert budget.used_tokens == 300 and budget.used_calls == 2



def test_metered_replay_runs_up_to_its_worker_ceiling_and_refuses_more(route, controls, tmp_path, capsys):
    items = tmp_path / "items.jsonl"
    items.write_text("".join(json.dumps(dict(item, split="test")) + "\n" for item in controls[0].values()),
                     encoding="utf-8")
    out = tmp_path / "metered.jsonl"

    def argv(workers):
        return ["run", "--items", str(items), "--split", "test", "--out", str(out), "--arm", "a1=r",
                "--route", f"r={tmp_path / 'route.env'}:Stand-in:stand-in-model", "--k", "3",
                "--budget", "r=100:1000000:1", "--reserve", "r=1000:0.01", "--price", "r=0.2:0.8",
                "--concurrency", str(workers), "--timeout", "10", "--scratch", str(tmp_path)]

    with pytest.raises(SystemExit) as refused:
        score.main(argv(score.METERED_MAX_WORKERS + 1))
    assert refused.value.code == 2
    assert f"limited to {score.METERED_MAX_WORKERS} workers" in capsys.readouterr().err
    assert not out.exists() and not _Route.bodies

    assert score.METERED_MAX_WORKERS > 4
    assert score.main(argv(score.METERED_MAX_WORKERS)) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(rows) == 3 * len(controls[0]) and all(row["scorable"] for row in rows)
    assert len(_Route.bodies) == len(rows)


def _metered(calls=10):
    return score.Budget(calls=calls, prompt_tokens=5000, cost=0.01, strict=True, reserve_prompt_tokens=200,
                        reserve_cost=0.0001, input_price=0.2, output_price=0.8)


def test_a_rate_limited_call_backs_off_releases_its_reservations_and_is_scored(route, controls, tmp_path,
                                                                              backoff_sleeps):
    item = dict(controls[0]["control-sonnet"], split="test")
    valid = _Route.replies[0]
    _Route.replies = [(429, {"error": {"code": 429, "message": "rate limited upstream"}}),
                      (429, {"error": {"code": 429}}), valid]
    out = tmp_path / "metered.jsonl"
    budget = _metered()
    result = score.run([item], [("a1", "r")], {"r": route}, {"r": budget}, out, k=1, prompt=None,
                       prompt_id="recorded", concurrency=1, timeout=10)
    row = json.loads(out.read_text().strip())
    assert len(_Route.bodies) == 3
    assert row["scorable"] and row["attempts"] == 1 and row["rate_limited"] == 2
    assert len(backoff_sleeps) == 2 and all(1.0 <= delay <= score.RATE_LIMIT_MAX_DELAY for delay in backoff_sleeps)
    # Only the answered attempt is charged: the refused ones released their reservations.
    assert row["charge_prompt_tokens"] == 100 and row["charge_cost"] == pytest.approx(0.000024)
    assert result["r"]["calls"] == 1 and budget.in_flight == 0
    assert result["r"]["cost"] == pytest.approx(0.000024)
    # A resume restores the same charge from the row.
    restored = _metered()
    resumed = score.run([item], [("a1", "r")], {"r": route}, {"r": restored}, out, k=1, prompt=None,
                        prompt_id="recorded", concurrency=1, timeout=10)
    assert resumed["r"]["calls"] == 1 and resumed["r"]["cost"] == pytest.approx(0.000024) and len(_Route.bodies) == 3


def test_a_rate_limit_honours_retry_after(route, controls, tmp_path, backoff_sleeps):
    item = dict(controls[0]["control-sonnet"], split="test")
    valid = _Route.replies[0]
    _Route.replies = [(429, {"error": {"code": 429}}, {"Retry-After": "7"}), valid]
    out = tmp_path / "metered.jsonl"
    score.run([item], [("a1", "r")], {"r": route}, {"r": _metered()}, out, k=1, prompt=None, prompt_id="recorded",
              concurrency=1, timeout=10)
    row = json.loads(out.read_text().strip())
    assert backoff_sleeps == [7.0] and row["retry_after"] == 7.0 and row["scorable"]


def test_rate_limits_past_the_wait_count_as_a_failed_call(route, controls, tmp_path, backoff_sleeps, monkeypatch):
    monkeypatch.setattr(score, "RATE_LIMIT_WAIT", 3.0)
    item = dict(controls[0]["control-sonnet"], split="test")
    _Route.replies = [(429, {"error": {"code": 429, "message": "rate limited upstream"}})]
    out = tmp_path / "metered.jsonl"
    budget = _metered()
    score.run([item], [("a1", "r")], {"r": route}, {"r": budget}, out, k=1, prompt=None, prompt_id="recorded",
              concurrency=1, timeout=10)
    row = json.loads(out.read_text().strip())
    assert not row["scorable"] and row["error"] == "HTTP 429" and "rate limited upstream" in row["error_body"]
    # The wait ends (each wait is at least 1 s); then the 429 counts as a failed attempt and gets its one retry.
    assert row["rate_limited"] >= 1 and sum(backoff_sleeps[:-1]) >= 3.0
    assert row["attempts"] == 2 and row["charge_cost"] == pytest.approx(0.0002) and budget.in_flight == 0
    assert budget.consecutive_errors == 1


def test_other_retryable_errors_retry_once_after_a_jittered_delay(route, controls, tmp_path, backoff_sleeps):
    item = dict(controls[0]["control-sonnet"], split="test")
    valid = _Route.replies[0]
    _Route.replies = [(503, {"error": {"code": 503}}), valid]
    out = tmp_path / "metered.jsonl"
    score.run([item], [("a1", "r")], {"r": route}, {"r": _metered()}, out, k=1, prompt=None, prompt_id="recorded",
              concurrency=1, timeout=10)
    row = json.loads(out.read_text().strip())
    assert row["scorable"] and row["attempts"] == 2 and "rate_limited" not in row
    assert len(backoff_sleeps) == 1 and score.RETRY_DELAY[0] <= backoff_sleeps[0] <= score.RETRY_DELAY[1]
