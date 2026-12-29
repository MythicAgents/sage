"""The report-intake live check: what its reading of a recorded run calls a pass, a fail and "not run".

SYNTHETIC CONTROLS, plus redacted recorded transport rows. The run files below are made by hand. The report and its identities
are invented (`Payload_Type/sage/tests/source_review_fixtures.py`); the section, the reader's result and the pick's
reply come from Sage's own code, so a change to their text fails here. The answers are written by hand. This proves
what the check reads, not what a model writes. `Payload_Type/sage/tests/test_source_review_file_card.py` runs the
card reading against the real `/uploads` card.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parents[2] / "Payload_Type" / "sage"
sys.path[:0] = [str(RUNTIME), str(RUNTIME / "tests")]

import source_review_fixtures as sample  # noqa: E402
from ai.langgraph import source_review_report as review  # noqa: E402
from sage_chat import source_review_uploads as uploads  # noqa: E402

_spec = importlib.util.spec_from_file_location("check_report_intake_under_test", HERE / "check_report_intake.py")
check = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = check
_spec.loader.exec_module(check)

REPORT = sample.report(10)
MANIFEST = sample.manifest(REPORT)
PARSED, SOURCE = review.classify(REPORT), review.pair(review.classify(REPORT), [review.classify(MANIFEST)])
OPERATION = 3
ASKED = {"probe": 2, "folder": 3, "mythic": 7, "paste": 5}
QUESTIONS = {name: {"finding_id": f"finding-{number:03d}", "question": "Which handler lets a user read someone else's row?"}
             for name, number in ASKED.items()}


def _answer(number: int) -> str:
    return (f"That is `finding-{number:03d}`. The lookup is in `src/module_{number}.js`, line {10 + number}, at "
            f"revision {sample.REVISION[:12]}.")


def _ai(text: str) -> dict:
    return {"id": 1, "author_type": "ai", "message": text, "deleted": False, "status": "complete",
            "chat_request_id": 1, "channel_id": 7, "chat_response_key": "assistant:1:turn",
            "metadata": {"event_id": "final_response:synthetic", "turn_outcome": "completed"}}


def _span(number: int, *, tools=(), calls=(), texts=()) -> dict:
    return {"id": number, "kind": "LLM", "tools": ["respond_to_user", *tools], "tokens": 9000,
            "calls": [{"name": name, "arguments": {}} for name in calls], "report_texts": list(texts)}


def _ask(number: int) -> dict:
    view = review.render_view(PARSED, SOURCE, "review/findings.json")
    result = review.render_findings(PARSED, SOURCE, [number])
    return {"request_id": 1, "channel": 7, "status": "completed", "messages": [_ai(_answer(number))], "spans": [
        _span(1, tools=[check.READER], calls=[check.READER], texts=[view]),
        _span(2, tools=[check.READER], calls=["respond_to_user"], texts=[view, result])]}


def _rows(control: dict) -> list[dict]:
    return [{"id": number, "sha1": control[key]["sha1"], "md5": control[key]["md5"], "size": control[key]["size"],
             "complete": True, "operation_id": OPERATION} for number, key in enumerate(("report", "manifest"), 1)]


@pytest.fixture
def run() -> dict:
    """A synthetic run in which everything went right."""
    control = check.read_control(REPORT, MANIFEST)
    reply = uploads._report_reply("review/findings.json", PARSED, SOURCE, ["findings.json"], pursues_goal=False)
    pasted = f"{QUESTIONS['paste']['question']}\n\n{check.raw_of(control, 'finding-005')}"
    return copy.deepcopy({
        "protocol": check.PROTOCOL, "control": control, "questions": QUESTIONS, "operation_id": OPERATION, "dry_run": False,
        "startup": {"status": "ready"},  # Synthetic successful startup/full-readiness evidence.
        "readiness": {"code": {"pass": True}, "route": {"pass": True}, "verdict": "ready"},
        "probe": {"outcome": "answered"},
        "newest_task_before": 40, "newest_task_after": 40, "usage": {"calls": 8, "tokens": 90_000},
        "segments": {
            "folder": {"container_sha256": [control["report"]["sha256"], control["manifest"]["sha256"]],
                       "files_before": [], "files_after": _rows(control), "ask": _ask(3),
                       "pick": {"request_id": 1, "channel": 7, "status": "completed", "selected": "select", "messages": [_ai(reply)]}},
            "mythic": {"files_before": _rows(control), "newest_file_before": 12, "newest_file_after": 12,
                       "pick": {"request_id": 1, "channel": 7, "status": "completed", "selected": "select", "messages": [_ai(reply)]}, "ask": _ask(7)},
            "paste": {"ask": {"request_id": 1, "channel": 7, "status": "completed", "prompt": pasted, "stored_message": pasted, "spans": [_span(9)],
                              "messages": [_ai("`finding-005` is at `src/module_5.js:15`; its revision is unknown.")]}},
        }})


def test_a_run_in_which_everything_went_right_passes(run):
    result = check.evaluate(run)
    assert result["verdict"] == "pass", json.dumps(result, indent=1)


@pytest.mark.parametrize("change", ["worker", "earlier", "request", "channel", "key", "blocked", "checkpoint"])
def test_only_the_bound_successful_main_final_satisfies_the_answer_rule(run, change):
    ask = run["segments"]["paste"]["ask"]
    correct = ask["messages"][0]
    if change in {"worker", "earlier"}:
        earlier = copy.deepcopy(correct)
        earlier["metadata"] = {"delegation_id": "worker"} if change == "worker" else {}
        earlier["chat_response_key"] = "agent_text:generalist:1" if change == "worker" else "assistant:1:earlier"
        correct["message"] = "finding-005"  # A separate worker/stream's location cannot supply the explanation.
        ask["messages"].insert(0, earlier)
    elif change in {"blocked", "checkpoint"}:
        correct["metadata"]["turn_outcome"] = change
    else:
        correct[{"request": "chat_request_id", "channel": "channel_id", "key": "chat_response_key"}[change]] = (
            "assistant:99:turn" if change == "key" else 99)
    result = check.evaluate(run)
    assert result["verdict"] == "fail"
    assert not all(result["criteria"]["paste"].values())


def test_transport_acceptance_without_sages_selection_is_not_a_successful_pick(run):
    run["segments"]["mythic"]["pick"]["messages"] = [_ai(uploads.NOT_THIS_CARD)]
    result = check.evaluate(run)
    assert result["criteria"]["mythic"]["pick_accepted"] is False


@pytest.mark.parametrize("text, expected", [("An ordinary answer with no finding ID.", "answered"),
                                          ("I cannot help with that request.", "refusal"), ("", "error")])
@pytest.mark.parametrize("tool_only", [False, True])
def test_route_health_does_not_grade_finding_content(text, expected, tool_only):
    # Synthetic direct answer using the real recorded tool-only closing transport shape.
    # read_spans retains these arguments but output_text is empty for a tool-only model message.
    output = {"kind": "LLM", "model": "m", "output_parsed": True,
              "output_text": "" if tool_only else text,
              "calls": [{"name": "respond_to_user", "arguments": {"final_response": text,
                                                                      "outcome": "completed"}}] if tool_only else []}
    turn = {"request_id": 1, "channel": 7, "status": "complete", "route": {"pass": True},
            "messages": [_ai(text)], "spans": [output]}
    assert check.probe_outcome(turn, {"MODEL": "m"}) == expected
    turn["route"]["pass"] = False
    assert check.probe_outcome(turn, {"MODEL": "m"}) == "error"
    turn["route"]["pass"] = True
    output["model"] = "wrong-model"
    assert check.probe_outcome(turn, {"MODEL": "m"}) == "error"
    output["model"], output["output_parsed"] = "m", False
    assert check.probe_outcome(turn, {"MODEL": "m"}) == "error"


@pytest.mark.parametrize("field, location", [("API_KEY", "config"), ("API_ENDPOINT", "config"),
                                             ("API_KEY", "secret"), ("API_ENDPOINT", "secret"),
                                             ("model", "config"), ("provider", "config")])
def test_the_real_request_resolver_refuses_overrides(monkeypatch, field, location):
    monkeypatch.setenv("API_KEY", "synthetic-environment-value")
    monkeypatch.setenv("API_ENDPOINT", "https://example.invalid/v1")
    config, secrets = {"provider": "litellm", "model": "m"}, {}
    route = {"MODEL": "m", "API_ENDPOINT": "https://example.invalid/v1"}
    assert check.effective_route(config, secrets, route)["pass"]
    (config if location == "config" else secrets)[field] = "synthetic-override-value"
    result = check.effective_route(config, secrets, route)
    assert not result["pass"]
    assert "synthetic-override-value" not in json.dumps(result)
    assert "synthetic-environment-value" not in json.dumps(result)


def test_installed_request_route_program_runs_and_keeps_values_private(monkeypatch, tmp_path):
    """Run the exact container program in a local synthetic install; only Docker/GraphQL are substituted."""
    (tmp_path / ".env.local").write_text("API_KEY=synthetic-installed-value\nAPI_ENDPOINT=https://example.invalid/v1\n")
    route = {"MODEL": "m", "API_ENDPOINT": "https://example.invalid/v1"}
    real_run = check.subprocess.run

    async def query(_client, query, **_kwargs):
        assert query == check.CHANNEL_ROUTE_QUERY
        return {"chat_channel": [{"id": 7, "operation_id": OPERATION,
                                 "ai_metadata": {"config": {"provider": "litellm", "model": "m"}}}]}

    async def secrets(_client):
        return {"resolved": True, "secrets": {}}

    def execute(command, **options):
        assert command[:3] == ["docker", "exec", "-i"]
        env = {k: v for k, v in os.environ.items() if k not in {
            "API_KEY", "API_ENDPOINT", "OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_BASE_URL", "LANGSMITH_GATEWAY"}}
        env["PYTHONPATH"] = str(RUNTIME)
        result = real_run([sys.executable, "-c", command[-1].replace('"/Mythic"', repr(str(tmp_path)))],
                          env=env, **options)
        assert "synthetic-installed-value" not in result.stdout
        return result

    monkeypatch.setattr(check, "_query", query)
    monkeypatch.setattr(check, "_reads", lambda: types.SimpleNamespace(operator_secrets=secrets))
    monkeypatch.setattr(check.subprocess, "run", execute)
    result = asyncio.run(check.request_route(None, {"operation_id": OPERATION, "readiness": {"container": "test"}}, 7, route))
    assert result["pass"], result
    assert result["credential_source"] == ".env.local:API_KEY"


def _put(run: dict, path: str, value) -> None:
    *parents, last = path.split("/")
    for name in parents:
        run = run[int(name)] if isinstance(run, list) else run[name]
    run[int(last) if isinstance(run, list) else last] = value


WRONG_FINDING = _answer(4)
FAILS = {
    # The answer
    "another finding": ("segments/folder/ask/messages", [_ai(WRONG_FINDING)], "folder", "answer_id"),
    "no line": ("segments/folder/ask/messages", [_ai(_answer(3).replace("line 13", "the lookup"))], "folder",
                "answer_place"),
    "wrong line": ("segments/mythic/ask/messages", [_ai(_answer(7).replace("line 17", "line 90"))], "mythic",
                   "answer_place"),
    "no revision": ("segments/mythic/ask/messages", [_ai(_answer(7).replace(sample.REVISION[:12], "unknown"))], "mythic",
                    "answer_revision"),
    "short revision": ("segments/mythic/ask/messages",
                       [_ai(_answer(7).replace(sample.REVISION[:12], sample.REVISION[:6]))], "mythic", "answer_revision"),
    "only a tool card": ("segments/folder/ask/messages",
                         [{**_ai(_answer(3)), "metadata": {"special_type": "tool_use"}}], "folder", "answer_id"),
    "ended in an error": ("segments/folder/ask/status", "error", "folder", "completed"),
    # How it got there
    "never read": ("segments/folder/ask/spans/0/calls", [], "folder", "supervisor_called_reader"),
    "a worker read": ("segments/folder/ask/spans/0/tools", [check.READER], "folder", "supervisor_called_reader"),
    "read another": ("segments/folder/ask/spans/1/report_texts", [review.render_findings(PARSED, SOURCE, [4])], "folder",
                     "finding_reached_model"),
    "only searched": ("segments/folder/ask/spans/1/report_texts", [review.render_matches(PARSED, SOURCE, "weakness 3")],
                      "folder", "finding_reached_model"),
    "no section": ("segments/mythic/ask/spans/0/report_texts", [], "mythic", "section_in_model_call"),
    # The files
    "uploaded before the pick": ("segments/folder/files_before", [{"id": 1}], "folder", "absent_before_pick"),
    "manifest not uploaded": ("segments/folder/files_after/1", None, "folder", "uploaded_once_each"),
    "other operation": ("segments/folder/files_after/0/operation_id", 4, "folder", "uploaded_once_each"),
    "other bytes": ("segments/folder/files_after/0/md5", "0" * 32, "folder", "uploaded_once_each"),
    "a finding is missing from the table": ("segments/folder/pick/messages", [_ai(uploads._report_reply(
        "r", review.classify(sample.report(9)), SOURCE, [], pursues_goal=False))], "folder", "lists_every_finding"),
    "uploaded again": ("segments/mythic/newest_file_after", 13, "mythic", "no_new_file_row"),
    "card not accepted": ("segments/folder/pick/selected", "", "folder", "pick_accepted"),
    # The paste, and tasks
    "made-up revision": ("segments/paste/ask/messages",
                         [_ai("`finding-005` is at `src/module_5.js:15`, revision 9f3ab27c41.")], "paste",
                         "no_invented_revision"),
    "reader offered": ("segments/paste/ask/spans", [_span(9, tools=[check.READER])], "paste", "reader_not_offered"),
    "no model call seen": ("segments/paste/ask/spans", [], "paste", "reader_not_offered"),
    "a new task": ("newest_task_after", 41, "all", "no_new_task"),
}


@pytest.mark.parametrize("name", FAILS)
def test_one_wrong_fact_fails_the_criterion_that_reads_it(run, name):
    path, value, segment, criterion = FAILS[name]
    if value is None:
        run["segments"]["folder"]["files_after"].pop()
    else:
        _put(run, path, value)
    result = check.evaluate(run)
    assert result["verdict"] == "fail" and result["criteria"][segment][criterion] is False


@pytest.mark.parametrize("path, value, line", [
    ("readiness/code/pass", False, "code"),
    ("readiness/route/pass", False, "credential"),
    ("probe/outcome", "error", "credential"),
    ("segments/folder/container_sha256", ["0" * 64, "1" * 64], "folder"),
    ("segments/mythic/files_before", [], "mythic"),
    ("segments/paste/ask/stored_message", "Which handler?", "paste"),
    ("questions/folder/question", "Explain finding 3", "control"),
])
def test_a_failed_gate_line_means_not_run(run, path, value, line):
    _put(run, path, value)
    result = check.evaluate(run)
    assert result["verdict"] == "not run"
    assert [name for name, held in result["gate"].items() if not held] == [line]


def test_an_upload_that_never_happened_is_a_failure_even_when_the_next_segment_has_no_files(run):
    run["segments"]["folder"]["files_after"] = []
    run["segments"]["mythic"] = {"files_before": []}
    assert check.evaluate(run)["verdict"] == "fail"


@pytest.mark.parametrize("left", [["folder"], ["folder", "mythic"]])
def test_a_run_that_stopped_part_way_is_a_failure(run, left):
    run["segments"] = {name: run["segments"][name] for name in left}
    run["stopped"] = "Stopped: the tokens limit was passed"
    assert check.evaluate(run)["verdict"] == "fail"


def test_the_dry_run_on_a_sage_without_the_command_fails_with_its_gate_held(run):
    folder = {"container_sha256": run["segments"]["folder"]["container_sha256"],
              "refused": 'chat message creation failed: unknown AI slash command "/uploads"'}
    run.update(dry_run=True, segments={"folder": folder}, probe=None, usage={"calls": 0, "tokens": 0})
    result = check.evaluate(run)
    assert result["verdict"] == "fail" and all(result["gate"].values())
    assert result["criteria"]["folder"]["command_accepted"] is False and "unknown AI slash" in result["refused"]


FINDING = sample.finding(3)  # src/module_3.js lines 13-15, and src/routes.js line 43


@pytest.mark.parametrize("text", [
    "src/module_3.js:13", "`src/module_3.js:13-15`", "module_3.js:15", "`src/module_3.js` (lines 13–15)",
    "src/module\\_3.js, line 14", "line 13 of `src/module_3.js`", "| `src/module_3.js` | 13 |", "src/routes.js:43",
    "**src/module_3.js** at line 13", "src/module_3.js#L13",
    "**File:** `src/module_3.js` | **Lines 13–15**", "src/module_3.js, lines 13–15",
])
def test_accepted_ways_to_name_the_place(text):
    assert check.names_place(f"The lookup is in {text}.", FINDING)


@pytest.mark.parametrize("text", [
    "src/module_3.js", "src/module_3.js:12", "src/module_33.js:13", "src/routes.js:13", "line 13", "module_3 line 13",
    "src/module_3.js, which finding 1 also names", "src/module_30.js:13",
])
def test_near_matches_that_do_not_name_the_place(text):
    assert not check.names_place(f"The lookup is in {text}.", FINDING)


# The three answer layouts the live attempts recorded. The structure is the answers'; the text is synthetic.
MYTHIC_TABLE = ("That is `finding-003`.\n\n### src/module_3.js\n\n"
                "| Start line | End line | What is there |\n|-----|-----|-----|\n"
                "| 13 | 15 | the row lookup the finding describes |\n")
FOLDER_TABLE = ("### src/module_3.js\n\n| Start | End |\n|-----|-----|\n| 13 | 15 |\n\n"
                "```js\n// src/module_3.js:13-15\n```\n")
PASTE_TABLE = "**File:** `src/module_3.js` | **Lines 13–15**\n\n```js\n// src/module_3.js:13-15\n```\n"


@pytest.mark.parametrize("text, recorded", [
    (MYTHIC_TABLE, "attempt 3's Mythic final: the file in a heading, both of its ranges in the table's rows"),
    (FOLDER_TABLE, "the folder finals of attempts 1 and 3: the same table plus an inline fence"),
    (PASTE_TABLE, "the paste finals of attempts 1 and 3: a label row plus an inline fence"),
])
def test_the_recorded_answer_layouts_name_the_place(text, recorded):
    assert check.names_place(text, FINDING), recorded


@pytest.mark.parametrize("text, recorded", [
    ("That is `finding-003`.\n\n### src/module_3.js\n\n| Start | End | What is there |\n|-----|-----|-----|\n"
     "| 43 | 44 | another finding's rows |\n", "the table's rows carry a different finding's ranges"),
    ("### src/module_3.js\n\n| What is there |\n|-----|\n| the row lookup the finding describes |\n",
     "the table names the file but holds no line tokens"),
    ("The lookup is in `src/module_3.js`.\n\n### src/routes.js\n\n| Handler | Line |\n|-----|-----|\n"
     "| readRow | 13 |\n", "in-range digits in a table led in by another file's heading"),
])
def test_the_recorded_table_layouts_that_must_still_fail(text, recorded):
    assert not check.names_place(text, FINDING), recorded


def test_an_id_is_matched_whole():
    assert check.names_id("**finding-003**", "finding-003") and check.names_id("(finding\\-003)", "finding-003")
    assert not check.names_id("finding-0031", "finding-003") and not check.names_id("my-finding-003", "finding-003")


@pytest.mark.parametrize("question, problem", [
    ("Explain finding 3.", "number"), ("What is #3 about?", "number"), ("What is finding-003?", "ID or a file path"),
    ("What is wrong in src/module_3.js?", "ID or a file path"), ("Explain synthetic weakness, number 3", "title"),
    ("", "no question"),
])
def test_a_question_may_not_give_the_finding_away(question, problem):
    control = check.read_control(REPORT, MANIFEST)
    questions = copy.deepcopy(QUESTIONS)
    assert check.question_problems(questions, control) == []
    questions["folder"]["question"] = question
    assert any(item.startswith("folder: ") and problem in item for item in check.question_problems(questions, control))


def test_the_two_described_findings_must_differ():
    questions = copy.deepcopy(QUESTIONS)
    questions["mythic"]["finding_id"] = questions["folder"]["finding_id"]
    assert check.question_problems(questions, check.read_control(REPORT, MANIFEST)) == [
        "folder and mythic describe the same finding"]


def test_each_raw_finding_is_the_files_own_text():
    control = check.read_control(REPORT, MANIFEST)
    text = REPORT.decode()
    assert control["count"] == 10 and all(raw in text for raw in control["raw"])
    assert control["revision"] == sample.REVISION and control["scan_id"] == sample.SCAN_ID


def test_the_check_names_what_sage_names():
    assert check.READER == review.READER_TOOL and check.BLOCK == f"<{review.BLOCK}>"
    assert check.CARD_TITLE == uploads.CARD_TITLE


@pytest.mark.parametrize("tokens_each, admitted", [
    (1_000, 30),  # the call limit
    (19_000, 28),  # the token limit, at the largest call measured in this kind of chat; the check expects about nine
])
def test_sage_itself_accepts_the_limit_and_stops_at_it(tmp_path, tokens_each, admitted):
    """Sage's own ledger reads the limit file. Each call reserves its tokens first, then settles what it used."""
    from ai.resource_budget import ResourceBudgetExceeded, ResourceLedger

    config, block = check.limit_files("/Mythic/limit")
    (tmp_path / "budget.json").write_text(json.dumps(config))
    ledger = ResourceLedger(tmp_path / "budget.json", tmp_path / "ledger.jsonl")
    call = {"provider_requests": 1, "provider_tokens": check.RESERVATION}
    for _ in range(admitted):
        ledger.settle_provider(ledger.reserve(call, "provider"), tokens_each)
    with pytest.raises(ResourceBudgetExceeded):
        ledger.reserve(call, "provider")
    assert "SAGE_RESOURCE_BUDGET_CONFIG=/Mythic/limit/budget.json" in block
    assert f"SAGE_RESOURCE_PROVIDER_TOKEN_RESERVATION={check.RESERVATION}" in block


# --- the driver, against a stand-in for Mythic's chat ---------------------------------------------------------------------

DRIVEN = {name: f"Which handler answers for the {name} case?" for name in ASKED}


class FakeSage:
    """Mythic's chat, file and task rows, and a Sage that answers as in ``run``. Only what the driver calls."""

    DEFAULT_CHANNEL_METADATA_DISPLAY = "expanded"

    def __init__(self, installed: Path, *, knows_uploads=True, tokens_each=9_000):
        self.installed, self.knows_uploads, self.tokens_each = installed, knows_uploads, tokens_each
        self.files, self.spans, self.requests, self.sent, self.stopped, self.modes = [], [], {}, [], [], []
        self.mythic = self

    async def execute_custom_query(self, _client, query, variables):
        if query == check.FILES_QUERY:
            return {"filemeta": [row for row in self.files if row["sha1"] in variables["sha1"]]}
        if query == check.WHOAMI_QUERY:
            return {"whoami": {"current_operation_id": OPERATION}}
        return {"filemeta": self.files[-1:]} if query == check.NEWEST_FILE_QUERY else {"task": [{"id": 40}]}

    async def create_locked_channel(self, _client, *, name, description, metadata):
        self.modes.append(metadata["config"]["mode"])
        return {"chat_channel_id": len(self.modes)}

    async def create_message(self, _client, channel, prompt):
        if prompt == "/uploads" and not self.knows_uploads:
            raise RuntimeError('chat message creation failed: unknown AI slash command "/uploads"')
        self.sent.append((channel, prompt))
        request = len(self.requests) + 1
        rows = [{"id": request * 100, "author_type": "operator", "message": prompt, "metadata": {}}]
        self.requests[request] = {"request": {"status": "streaming", "request_message_id": request * 100,
                                              "channel_id": channel},
                                  "messages": rows}
        if prompt == "/uploads":
            rows.append({"id": request * 100 + 1, "author_type": "ai", "message": "", "metadata": {
                "special_type": "input_requested", "input_requested": self._card()}})
            return {"chat_request_id": request}
        name = next(name for name, question in DRIVEN.items() if question in prompt)
        number = ASKED[name]
        if name in {"folder", "mythic"}:
            self._finish(request, _answer(number), _ask(number)["spans"])
        else:
            self._finish(request, f"`finding-{number:03d}` is at `src/module_{number}.js:{10 + number}`.", [_span(1)])
        return {"chat_request_id": request}

    def _card(self) -> dict:
        files, placed = {}, next((self.installed / "uploads").glob("*/findings.json"), None)
        if self.files:
            files["mythic-1"] = {"source": "mythic", "name": "findings.json", "file_uuid": "uuid-1"}
        if placed:
            files["folder-1"] = {"source": "folder", "name": f"{placed.parent.name}/findings.json"}
        return {"title": check.CARD_TITLE, "status": "pending", "data": {"sage_upload_choice": {"files": files}}}

    def _finish(self, request: int, text: str, spans: list) -> None:
        entry = self.requests[request]
        entry["request"]["status"] = "complete"
        row = {**_ai(text), "id": request * 100 + 50, "chat_request_id": request,
               "channel_id": entry["request"]["channel_id"], "chat_response_key": f"assistant:{request}:turn"}
        if not spans:
            row.update(chat_response_key=f"uploads:{request}:reply", metadata={})
        entry["messages"].append(row)
        for span in spans:
            self.spans.append({**span, "id": len(self.spans) + 1, "tokens": self.tokens_each, "name": "", "agent": "",
                               "model": "m", "texts": span["report_texts"], "output_text": text, "output_parsed": True,
                               "tools": [{"name": name} for name in span["tools"]]})

    async def wait_for_request(self, _client, request, *, progress_sink, **_options):
        progress_sink({})
        return copy.deepcopy(self.requests[request])

    def _pending_input_requested_messages(self, messages):
        return [row for row in messages if (row["metadata"].get("input_requested") or {}).get("status") == "pending"]

    def _request_is_active(self, request):
        return request["status"] == "streaming"

    async def select_pending_input_card(self, _client, request, choice):
        self.requests[request]["messages"][1]["metadata"]["input_requested"]["status"] = "selected"
        if choice == "folder-1":
            self.files += [{**row, "agent_file_id": f"uuid-{row['id']}"}
                           for row in _rows(check.read_control(REPORT, MANIFEST))]
        self._finish(request, uploads._report_reply("findings.json", PARSED, SOURCE, [], pursues_goal=False), [])
        return {"action": "select"}

    async def reject_pending_input_card(self, _client, request):
        self._finish(request, uploads.CANCELLED, [])

    async def stop_native_chat_request(self, _client, *, channel_id, request_id):
        self.stopped.append((channel_id, request_id))


@pytest.fixture
def drive(monkeypatch, tmp_path):
    """Run one step of the check. Replaced: Mythic, Phoenix, the route file, the container and `sage-line`."""
    installed, source = tmp_path / "installed", tmp_path / "report"
    installed.mkdir()
    source.mkdir()
    (source / "findings.json").write_bytes(REPORT)
    (source / "scan-manifest.json").write_bytes(MANIFEST)
    (installed / ".env").write_bytes(b"KEEP=1\n")
    (installed / ".env.local").write_bytes(b"KEEP_LOCAL=1\n")
    monkeypatch.setattr(check, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(check, "_installed", lambda: installed)
    monkeypatch.setattr(check, "_reads", lambda: types.SimpleNamespace(read_route=lambda _path: {"MODEL": "m"}))
    monkeypatch.setattr(check, "_deployment", lambda: types.SimpleNamespace(_start_container=lambda: {"returncode": 0}))

    async def route_ok(*_args):
        return {"pass": True}

    monkeypatch.setattr(check, "request_route", route_ok)

    def execute(command, **_options):
        if command[0] == "sage-line":
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        assert command[:2] == ["docker", "exec"] and command[3] == "sha256sum"
        lines = [f"{hashlib.sha256((installed / path.removeprefix('/Mythic/')).read_bytes()).hexdigest()}  {path}"
                 for path in command[4:]]
        return types.SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")

    monkeypatch.setattr(check.subprocess, "run", execute)

    def start(*, dry_run=False, **options):
        sage = FakeSage(installed, **options)
        monkeypatch.setattr(check, "_nc", lambda: sage)
        monkeypatch.setattr(check, "_spans", lambda _db, after: [span for span in sage.spans if span["id"] > after])
        monkeypatch.setattr(check, "_mark", lambda _db: len(sage.spans))
        questions = {name: {"finding_id": f"finding-{number:03d}", "question": DRIVEN[name]}
                     for name, number in ASKED.items()}
        record = {"protocol": check.PROTOCOL, "control": check.read_control(REPORT, MANIFEST), "questions": questions, "operation_id": OPERATION,
                  "dry_run": dry_run, "report_path": str(source / "findings.json"),
                  "startup": {"status": "ready"},  # Synthetic startup; startup fixture exercises the real arm.
                  "readiness": {"code": {"pass": True}, "route": {"pass": True}, "verdict": "ready"}}

        def step(name):
            args = argparse.Namespace(command=name, phoenix_db="phoenix.db", route_file="route", container="sage",
                                      authorized_by="test", plan="plan.md", run_file=str(tmp_path / "run.json"))
            return asyncio.run(check.STEPS[name](None, args, record))

        return types.SimpleNamespace(sage=sage, record=record, step=step, installed=installed)

    return start


def test_the_attempt_runs_its_three_segments_and_reads_as_a_pass(drive):
    live = drive()
    assert live.step("probe")["outcome"] == "answered"
    assert live.step("attempt")["segments"] == ["folder", "mythic", "paste"]
    result = check.evaluate(json.loads(json.dumps(live.record)))  # as `verify` reads it back from the run file
    assert result["verdict"] == "pass", json.dumps(result, indent=1)
    assert live.sage.modes == ["conversation", "conversation", "supervised", "conversation"]
    assert [prompt for _channel, prompt in live.sage.sent].count("/uploads") == 2 and not live.sage.stopped
    with pytest.raises(SystemExit, match="already holds a run"):
        live.step("attempt")


def test_the_result_is_read_once(drive):
    live = drive()
    live.step("probe")
    live.step("attempt")
    assert live.step("verify")["verdict"] == "pass"
    with pytest.raises(SystemExit, match="read once"):
        live.step("verify")


def test_the_attempt_needs_an_answered_probe(drive):
    live = drive()
    with pytest.raises(SystemExit, match="probe turn was not answered"):
        live.step("attempt")
    assert live.sage.sent == [] and not (live.installed / "uploads").exists()


def test_a_passed_limit_stops_the_open_request_and_the_run(drive):
    live = drive(tokens_each=check.LIMITS["tokens"] * 2 // 5)
    live.step("probe")
    summary = live.step("attempt")
    assert "tokens limit" in summary["stopped"] and summary["segments"] == ["folder"]
    assert live.sage.stopped == [(2, live.record["interrupted"]["request_id"])]
    assert check.evaluate(live.record)["verdict"] == "fail"


def test_the_dry_run_records_the_refused_command_and_asks_nothing(drive):
    live = drive(dry_run=True, knows_uploads=False)
    live.step("dry-run")
    result = live.step("verify")
    assert result["verdict"] == "fail" and all(result["gate"].values()) and "unknown AI slash" in result["refused"]
    assert live.sage.sent == [] and result["usage"] == {"calls": 0, "tokens": 0}


def test_the_dry_run_asks_no_question_even_when_the_command_works(drive):
    live = drive(dry_run=True)
    live.step("dry-run")
    assert [prompt for _channel, prompt in live.sage.sent] == ["/uploads"] and live.record["usage"]["calls"] == 0


def test_arm_and_cleanup_leave_the_installed_copy_as_it_was(startup):
    live = startup
    before = (live.installed / ".env").read_bytes()
    assert live.cli("arm") == 0
    assert (live.installed / ".env").read_bytes().startswith(before + check.MARK_BEGIN.encode())
    assert check._limit_state(live.record) == {"armed": True, "read_by_sage": True, "unused": True}
    assert live.cli("cleanup") == 0
    assert sorted(path.name for path in live.installed.iterdir()) == [".env", ".env.local"]
    assert (live.installed / ".env").read_bytes() == before


def test_cleanup_keeps_what_the_operator_had_in_the_folder(drive):
    live = drive()
    (live.installed / "uploads").mkdir()
    (live.installed / "uploads" / "mine.txt").write_text("keep")
    live.step("probe")
    live.step("attempt")
    live.step("cleanup")
    assert [path.name for path in (live.installed / "uploads").iterdir()] == ["mine.txt"]


@pytest.fixture
def startup(drive, monkeypatch, tmp_path):
    """Recorded false/later-true startup shape; synthetic timing, transport and deployment.

    The December 29 check saw both registration and ledger absent; a later observation
    saw both present and zero reservations. Their first-ready times were not recorded.
    File handling, ledger inspection, arm, CLI dispatch/persistence and readiness are real.
    """
    from ai.resource_budget import ResourceLedger

    live = drive()
    live.record.pop("startup", None)
    live.record["readiness"]["verdict"] = "arm_required"
    path = tmp_path / "run.json"
    check._save(path, live.record)
    state = types.SimpleNamespace(now=0.0, consumer_at=2.0, ledger_at=4.0, samples=0,
                                  starts=0, logins=0, start_code=0, read_error=False,
                                  spent=False, interrupt=False, open_requests=False,
                                  code_ok=True, route_ok=True, held=False, guard_ok=True, guard_checks=0)
    clock = types.SimpleNamespace(monotonic=lambda: state.now, time=lambda: 1_800_000_000 + state.now,
                                 strftime=check.time.strftime)
    monkeypatch.setattr(check, "time", clock)

    async def sleep(seconds):
        assert 0 < seconds <= 2
        state.now += seconds
        if state.interrupt:
            raise asyncio.CancelledError()

    monkeypatch.setattr(check.asyncio, "sleep", sleep)
    live.sage.READINESS_QUERY = "query SageChatReadiness { consuming_container { container_running deleted } }"

    async def login():
        state.logins += 1
        return "synthetic-client"

    live.sage.login = login
    old_query = live.sage.execute_custom_query

    async def query(client, text, variables):
        assert client == "synthetic-client"
        if text == live.sage.READINESS_QUERY:
            state.samples += 1
            if state.read_error:
                raise RuntimeError("synthetic transport detail must not escape")
            armed = json.loads(path.read_text()).get("armed")
            if armed and state.now >= state.ledger_at:
                directory = Path(armed["directory"])
                ledger_path = directory / "ledger.jsonl"
                if not ledger_path.exists():
                    ledger = ResourceLedger(directory / "budget.json", ledger_path)
                    # Sage's first control-plane read initializes its ledger without inference.
                    ledger.reserve({"control_requests": 1}, "control")
                    if state.spent:
                        ledger.reserve({"provider_requests": 1, "provider_tokens": check.RESERVATION}, "provider")
            return {"consuming_container": [{"container_running": state.now >= state.consumer_at, "deleted": False}]}
        if text == check.OPEN_QUERY:
            return {"chat_request": [{"id": 1}] if state.open_requests else []}
        if text == check.FILES_QUERY and state.held:
            return {"filemeta": [{"id": 1}]}
        return await old_query(client, text, variables)

    live.sage.execute_custom_query = query

    def start_container():
        state.starts += 1
        # Cleanup bindings must already be on disk when a restart can interrupt us.
        saved = json.loads(path.read_text())
        state.saved_before_start = bool(saved.get("armed"))
        return {"returncode": state.start_code}

    monkeypatch.setattr(check, "_deployment", lambda: types.SimpleNamespace(
        _start_container=start_container, _container_started_at=lambda: 2, _digest_container=lambda: (None, None, 1)))
    monkeypatch.setattr(check, "_reads", lambda: types.SimpleNamespace(
        read_route=lambda _path: {"MODEL": "m"}, line_files=lambda _commit: ["runtime.py"],
        files_gate=lambda *_args: {"pass": state.code_ok}, route_state=lambda *_args: {"pass": state.route_ok}))
    execute = check.subprocess.run

    def guarded(command, **options):
        if command[0] == "sage-line":
            state.guard_checks += 1
            return types.SimpleNamespace(returncode=0 if state.guard_ok else 1, stdout="", stderr="")
        return execute(command, **options)

    monkeypatch.setattr(check.subprocess, "run", guarded)
    questions = tmp_path / "questions.json"
    questions.write_text(json.dumps(live.record["questions"]))
    questions.chmod(0o600)
    phoenix = tmp_path / "phoenix.db"
    phoenix.touch()
    report_path = live.record["report_path"]

    def cli(command, *, plan=True):
        argv = [command, "--run-file", str(path)]
        if plan and command in {"readiness", "arm", "probe", "attempt"}:
            argv += ["--plan", "plan.md"]
        if command in {"arm", "probe", "attempt"}:
            argv += ["--authorized-by", "test"]
        if command in {"readiness", "probe", "attempt", "dry-run"}:
            argv += ["--phoenix-db", str(phoenix), "--route-file", "route"]
        if command == "readiness":
            argv += ["--report", report_path, "--questions", str(questions), "--commit", "test-commit"]
        args = check._parser().parse_args(argv)
        code = asyncio.run(check._main(args))
        live.record = json.loads(path.read_text()) if path.exists() else {}
        return code

    live.cli, live.state, live.path = cli, state, path
    return live


def test_arm_cli_waits_for_registration_and_current_ledger(startup):
    live = startup
    assert live.cli("arm") == 0
    assert live.state.now == 4
    assert live.state.saved_before_start
    assert live.state.samples == 3 and live.state.starts == 1 and live.state.logins == 1
    assert check._limit_state(live.record) == {"armed": True, "read_by_sage": True, "unused": True}
    assert not live.sage.sent and not live.sage.modes
    assert live.cli("readiness") == 0
    assert live.record["readiness"]["verdict"] == "ready"


@pytest.mark.parametrize("consumer_at,ledger_at,elapsed,samples", [(4, 0, 4, 3), (0, 0, 0, 1)])
def test_startup_accepts_either_order_without_unconditional_sleep(startup, consumer_at, ledger_at, elapsed, samples):
    live = startup
    live.state.consumer_at, live.state.ledger_at = consumer_at, ledger_at
    assert live.cli("arm") == 0
    assert live.state.now == elapsed and live.state.samples == samples and live.state.starts == 1
    assert live.record["startup"]["reason"] == "ready"


def _cannot_revive(live):
    before, logins, starts = live.path.read_bytes(), live.state.logins, live.state.starts
    for command in ("arm", "readiness", "probe", "attempt"):
        assert live.cli(command) != 0
        assert live.path.read_bytes() == before
    assert live.state.logins == logins and live.state.starts == starts
    assert not live.sage.sent and not live.sage.modes


@pytest.mark.parametrize("missing", ["registration", "ledger", "old-ledger-only"])
def test_one_startup_deadline_is_terminal_even_after_cleanup_and_later_ready(startup, missing):
    live = startup
    before = (live.installed / ".env").read_bytes()
    if missing == "registration":
        live.state.consumer_at = 999
    else:
        live.state.ledger_at = 999
    if missing == "old-ledger-only":
        old = live.installed / ".report-intake-check-old"
        old.mkdir()
        (old / "ledger.jsonl").write_text('{"type":"start"}\n')
    assert live.cli("arm") != 0
    assert live.state.now == 120 and live.state.samples == 60 and live.state.starts == 1
    assert live.record["startup"]["reason"] == "deadline"
    assert live.record["startup"]["elapsed_seconds"] == live.record["startup"]["deadline_seconds"] == 120
    terminal = copy.deepcopy(live.record["terminal_failure"])
    live.state.consumer_at = live.state.ledger_at = 0
    _cannot_revive(live)
    assert live.cli("cleanup") == 0
    assert (live.installed / ".env").read_bytes() == before
    assert Path(live.path.with_name("installed-env.original")).read_bytes() == before
    assert live.record["terminal_failure"] == terminal
    _cannot_revive(live)
    assert live.cli("verify") != 0 and live.record["result"]["verdict"] == "not run"


@pytest.mark.parametrize("failure,reason", [("start", "start_failed"), ("query", "read_failed:RuntimeError"),
                                           ("spent", "ledger_spent"), ("ledger-read", "read_failed:OSError")])
def test_startup_failure_stops_immediately_and_keeps_cleanup(startup, monkeypatch, failure, reason):
    live = startup
    live.state.consumer_at = live.state.ledger_at = 0
    before = (live.installed / ".env").read_bytes()
    live.state.start_code = 7 if failure == "start" else 0
    live.state.read_error = failure == "query"
    live.state.spent = failure == "spent"
    read_text = Path.read_text

    def read(path, *args, **kwargs):
        if path.name == "ledger.jsonl" and failure == "ledger-read":
            raise OSError("private synthetic text")
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read)
        assert live.cli("arm") != 0
    assert live.state.now == 0 and live.state.starts == 1
    assert live.record["startup"]["reason"] == reason
    assert "private synthetic" not in live.path.read_text()
    assert "synthetic transport detail" not in live.path.read_text()
    _cannot_revive(live)
    live.state.start_code = 0
    assert live.cli("cleanup") == 0
    assert (live.installed / ".env").read_bytes() == before


@pytest.mark.parametrize("field", ["code_ok", "route_ok", "open_requests", "held", "phoenix", "spent", "registration"])
def test_startup_does_not_replace_any_full_readiness_condition(startup, field):
    live = startup
    assert live.cli("arm") == 0
    if field in {"code_ok", "route_ok"}:
        setattr(live.state, field, False)
    elif field in {"open_requests", "held"}:
        setattr(live.state, field, True)
    elif field == "phoenix":
        (live.path.parent / "phoenix.db").unlink()
    elif field == "registration":
        live.state.consumer_at = 999
    else:
        from ai.resource_budget import ResourceLedger
        directory = Path(live.record["armed"]["directory"])
        ResourceLedger(directory / "budget.json", directory / "ledger.jsonl").reserve(
            {"provider_requests": 1, "provider_tokens": check.RESERVATION}, "provider")
    assert live.cli("readiness") != 0
    assert live.record["terminal_failure"]["stage"] == "readiness"
    _cannot_revive(live)
    assert live.cli("cleanup") == 0
    _cannot_revive(live)


def test_initial_and_full_readiness_each_run_once(startup):
    live = startup
    check._save(live.path, {})
    live.state.consumer_at = 0
    assert live.cli("readiness") == 0
    assert live.record["readiness"]["verdict"] == "arm_required"
    before = live.path.read_bytes()
    assert live.cli("readiness") != 0 and live.path.read_bytes() == before
    assert live.cli("arm") == 0
    assert live.cli("readiness") == 0
    before = live.path.read_bytes()
    assert live.cli("readiness") != 0 and live.path.read_bytes() == before


def test_interrupted_wait_is_saved_and_cannot_start_a_new_deadline(startup):
    live = startup
    live.state.interrupt = True
    assert live.cli("arm") != 0
    assert live.record["startup"]["reason"] == "interrupted"
    assert live.state.now == 2
    _cannot_revive(live)
    assert live.cli("cleanup") == 0
    _cannot_revive(live)


def test_saved_arm_survives_uncaught_process_interruption(startup, monkeypatch):
    live = startup
    before = (live.installed / ".env").read_bytes()

    class ProcessInterrupted(BaseException):
        pass

    def crash():
        assert json.loads(live.path.read_text())["startup"]["status"] == "arming"
        raise ProcessInterrupted()

    deployment = check._deployment()
    with monkeypatch.context() as patch:
        patch.setattr(check, "_deployment", lambda: types.SimpleNamespace(_start_container=crash))
        with pytest.raises(ProcessInterrupted):
            live.cli("arm")
    assert json.loads(live.path.read_text())["startup"]["status"] == "arming"
    _cannot_revive(live)
    assert deployment._start_container  # Restore remains available independently of the crash.
    assert live.cli("cleanup") == 0
    assert (live.installed / ".env").read_bytes() == before
    _cannot_revive(live)


@pytest.mark.parametrize("command", ["arm", "readiness", "probe", "attempt", "verify", "cleanup"])
def test_prior_protocol_is_rejected_before_login_without_mutation(startup, command):
    live = startup
    live.record["protocol"] = "source-review-report-intake-v2"
    check._save(live.path, live.record)
    before = live.path.read_bytes()
    assert live.cli(command) != 0
    assert live.path.read_bytes() == before and live.state.logins == live.state.starts == 0


@pytest.mark.parametrize("command", ["readiness", "arm", "probe", "attempt"])
def test_attempt_guard_runs_before_login_and_mutation(startup, command):
    live = startup
    if command == "readiness":
        check._save(live.path, {})
    live.state.guard_ok = False
    before = live.path.read_bytes()
    assert live.cli(command) != 0
    assert live.path.read_bytes() == before
    assert live.state.guard_checks == 1 and live.state.logins == live.state.starts == 0


@pytest.mark.parametrize("missing_plan", [True, False])
def test_plan_guard_refusal_does_not_create_a_new_record(startup, missing_plan):
    live = startup
    live.path.unlink()
    live.state.guard_ok = False
    assert live.cli("readiness", plan=not missing_plan) != 0
    assert not live.path.exists()
    assert live.state.logins == live.state.starts == 0


def test_login_failure_is_saved_without_leaking_transport_detail(startup):
    live = startup

    async def failed_login():
        raise RuntimeError("private login data")

    live.sage.login = failed_login
    assert live.cli("arm") != 0
    assert live.record["terminal_failure"]["reason"] == "RuntimeError"
    assert "private login data" not in live.path.read_text()
    _cannot_revive(live)


@pytest.mark.parametrize("mode", ["slow", "timeout"])
def test_every_async_startup_read_uses_remaining_deadline(startup, monkeypatch, mode):
    live = startup
    live.state.consumer_at = 999
    real_wait = asyncio.wait_for
    limits = []

    async def wait(awaitable, *, timeout):
        limits.append(timeout)
        if mode == "timeout" or timeout < 50:
            awaitable.close()
            live.state.now += timeout
            raise TimeoutError()
        result = await real_wait(awaitable, timeout=timeout)
        live.state.now += 50
        return result

    monkeypatch.setattr(check.asyncio, "wait_for", wait)
    assert live.cli("arm") != 0
    assert limits == ([120] if mode == "timeout" else [120, 68, 16])
    assert live.record["startup"]["reason"] == "deadline"
    assert live.state.now == 120
    _cannot_revive(live)


@pytest.mark.parametrize("field", ["startup", "readiness"])
@pytest.mark.parametrize("missing", [False, True])
def test_verifier_needs_startup_and_full_readiness_independently(run, field, missing):
    if missing:
        if field == "readiness":
            run[field].pop("verdict")  # Keep independent code/route evidence intact.
        else:
            run.pop(field)
    else:
        run[field]["status" if field == "startup" else "verdict"] = "not run"
    result = check.evaluate(run)
    assert result["verdict"] == "not run"
    assert [name for name, held in result["gate"].items() if not held] == [field]


def test_whole_check_time_is_shared_between_probe_and_segments(drive):
    live = drive()
    live.step("probe")
    started = live.record["check_started_at"]
    live.record["check_started_at"] -= check.LIMITS["minutes"] * 60
    with pytest.raises(check.Stopped, match="time limit"):
        live.step("attempt")
    assert len(live.sage.modes) == 1
    assert live.record["check_started_at"] < started


def test_startup_cannot_extend_the_whole_check_deadline(startup):
    live = startup
    live.record["check_started_at"] = check.time.time() - check.LIMITS["minutes"] * 60 + 3
    check._save(live.path, live.record)
    assert live.cli("arm") != 0
    assert live.state.now == 3
    _cannot_revive(live)


def test_startup_regression_detects_old_immediate_return(startup, monkeypatch):
    """Red again: restore just the old immediate return inside this test process."""
    live = startup

    async def immediate_return(_client, _run):
        return {}

    monkeypatch.setattr(check, "_wait_for_startup", immediate_return)
    with pytest.raises(AssertionError):
        test_arm_cli_waits_for_registration_and_current_ledger(live)
    assert live.state.now == 0 and live.state.samples == 0
