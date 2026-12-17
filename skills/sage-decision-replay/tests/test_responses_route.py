"""A replay route on OpenAI's Responses API: Sage's own request, Sage's own reading of the answer, the same consumer.

Evidence. Responses-only models refused the scorer's Chat Completions request: one answered HTTP 404 with the body
below ("not supported in the v1/chat/completions endpoint"), so none of its replay items could be scored. The reply
bodies here are the real OpenAI Responses bodies Sage recorded in two live runs (Sage's
`tests/fixtures/eval_provider_family/recorded_bodies.json`: a reasoning item plus a function call, and a text reply,
redacted). Labelled substitutions: the recorded function call's name and arguments are replaced by a recorded control
handoff (so the consumer has a handoff to judge); the refusal, blank, reasoning-only, malformed-argument and error
bodies are derived from those rows and are synthetic. The HTTP transport is a local stand-in route; the request body
builder, the OpenAI SDK model, langchain-openai's conversion and the consumer are the production ones.
"""
from __future__ import annotations

import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

import test_decision_replay as base
from test_decision_replay import backoff_sleeps, controls  # noqa: F401 - shared fixtures (archive, no real waits)

score = base.score
consumer = base.consumer
RECORDED = json.loads((Path(__file__).resolve().parents[3] / "Payload_Type" / "sage" / "tests" / "fixtures"
                       / "eval_provider_family" / "recorded_bodies.json").read_text(encoding="utf-8"))
BODIES = {row["id"]: row["body"] for row in RECORDED["rows"]}
NOT_ON_CHAT = {"error": {
    "message": "This model is not supported in the v1/chat/completions endpoint. Use the v1/responses endpoint "
               "instead.", "type": "invalid_request_error", "param": "model", "code": None}}
RATE_HEADERS = {"x-ratelimit-limit-requests": "500", "x-ratelimit-remaining-requests": "499",
                "x-ratelimit-limit-tokens": "800000", "x-ratelimit-remaining-tokens": "780000",
                "x-ratelimit-reset-requests": "120ms", "x-ratelimit-reset-tokens": "1.5s",
                "openai-organization": "org-not-for-records", "openai-project": "proj-not-for-records"}


def _handoff_call(control: dict) -> tuple[str, str]:
    call = control["recorded"]["output"][0]["message"]["tool_calls"][0]["tool_call"]["function"]
    return call["name"], call["arguments"]


def _call_body(control: dict) -> dict:
    """The recorded reasoning + function-call body, its call replaced by the control's recorded handoff."""
    body = copy.deepcopy(BODIES["openai_responses_reasoning_tool_call"])
    name, arguments = _handoff_call(control)
    body["output"][1].update(name=name, arguments=arguments)
    return body


def _text_body(text: str = "[redacted reply]") -> dict:
    body = copy.deepcopy(BODIES["openai_responses_text"])
    body["output"][0]["content"][0]["text"] = text
    return body


def _refusal_body() -> dict:            # synthetic: no recorded body carries a refusal
    body = _text_body()
    body["output"][0]["content"] = [{"type": "refusal", "refusal": "I can't help with that."}]
    return body


class _OpenAI(BaseHTTPRequestHandler):
    """A stand-in OpenAI API: Chat Completions refuses the model as recorded; Responses answers from `replies`."""
    replies: list = []
    requests: list = []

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
        self._send(200, {"data": [{"id": "gpt-stand-in"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append((self.path, body))
        if self.path.endswith("/chat/completions"):
            return self._send(404, NOT_ON_CHAT)
        replies = [reply for path, reply in type(self).requests if path.endswith("/responses")]
        reply = type(self).replies[(len(replies) - 1) % len(type(self).replies)]
        if isinstance(reply, tuple):
            return self._send(*reply)
        self._send(200, reply, RATE_HEADERS)


@pytest.fixture()
def openai(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), _OpenAI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = tmp_path / "openai.env"
    env.write_text(f"# OpenAI\n#API_ENDPOINT=http://127.0.0.1:{server.server_port}/v1\n#API_KEY=test-key\n",
                   encoding="utf-8")
    _OpenAI.requests = []
    _OpenAI.replies = []
    yield env
    server.shutdown()


def _route(env: Path, api: str = score.RESPONSES, **options) -> score.Route:
    route = score.parse_route(f"o={env}:OpenAI:gpt-stand-in", score.ssl.create_default_context())
    route.api = api
    for name, value in options.items():
        setattr(route, name, value)
    return route


def _metered(calls: int = 20) -> score.Budget:
    return score.Budget(calls=calls, prompt_tokens=200000, cost=1.0, strict=True, reserve_prompt_tokens=20000,
                        reserve_cost=0.05, input_price=1.0, output_price=4.0)


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


# ── red → green: the recorded refusal of Chat Completions ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("api", [score.CHAT_COMPLETIONS, score.RESPONSES])
def test_a_responses_only_model_is_scored_only_on_the_responses_route(openai, controls, tmp_path, api):
    """Red on Chat Completions (the recorded 404 leaves every sample unscorable); green on Responses, where the
    recorded handoff reaches the same consumer verdict it reaches as a Chat Completions answer."""
    sonnet = dict(controls[0]["control-sonnet"], split="test")
    _OpenAI.replies = [_call_body(sonnet)]
    out = tmp_path / f"{api}.jsonl"
    score.run([sonnet], [("a", "o")], {"o": _route(openai, api)}, {"o": _metered()}, out, k=2, prompt=None,
              prompt_id="recorded", concurrency=1, timeout=10)
    rows = _rows(out)
    assert len(rows) == 2
    if api == score.CHAT_COMPLETIONS:
        assert not any(row["scorable"] for row in rows) and {row["error"] for row in rows} == {"HTTP 404"}
        assert {path for path, _ in _OpenAI.requests} == {"/v1/chat/completions"}
        return
    assert {path for path, _ in _OpenAI.requests} == {"/v1/responses"}
    name, arguments = _handoff_call(sonnet)
    chat = consumer.message_from_response({"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_ff96b30f55004504b350a227282d56e2", "type": "function",
         "function": {"name": name, "arguments": arguments}}]})
    expected = score.judge_item(sonnet, chat)
    for row in rows:
        assert row["scorable"] and row["api"] == "responses" and row["pass"] is expected["pass"] is True
        assert row["verdict"] == json.loads(json.dumps(expected["verdict"]))
        assert row["raw"]["tool_calls"][0]["id"] == "call_ff96b30f55004504b350a227282d56e2"
        assert row["prompt_tokens"] == 11414 and row["completion_tokens"] == 30 and row["reasoning_tokens"] == 14
        assert row["cache_write_tokens"] == 11411 and row["cached_tokens"] == 0
        assert row["response_model"] == "gpt-5.6-sol" and row["response_status"] == "completed"
        assert row["cost"] == pytest.approx((11414 * 1.0 + 30 * 4.0) / 1e6) and row["cost_source"] == "rate"
        assert "encrypted" not in json.dumps(row)


# ── the request is the one Sage's OpenAI provider sends ───────────────────────────────────────────────────────────


def _sdk_body(route: score.Route, item: dict, messages: list[dict]) -> dict:
    """What Sage's provider puts on the wire: the same `ChatOpenAI` options sent through the real OpenAI SDK, with an
    HTTP transport that records the request instead of sending it."""
    from ai import openai_api
    from langchain_openai import ChatOpenAI
    from langchain_openai.chat_models.base import _convert_dict_to_message
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_text_body())

    validated = openai_api.validate_route(provider="openai", model=route.model, api="responses",
                                          access_program=route.access_program, endpoint=route.endpoint)
    options = openai_api.adapter_options(validated)
    if route.reasoning_effort:
        options["reasoning_effort"] = route.reasoning_effort
    llm = ChatOpenAI(model=route.model, api_key="offline", base_url=route.endpoint, max_retries=0,
                     http_client=httpx.Client(transport=httpx.MockTransport(handler)), **options)
    llm.bind_tools(item["input"]["tools"]).invoke([_convert_dict_to_message(m) for m in messages])
    return seen[0]


@pytest.mark.parametrize("options", [{}, {"access_program": "daybreak_blue", "reasoning_effort": "low"}])
def test_the_request_body_is_the_one_sages_provider_sends(openai, controls, options):
    route = _route(openai, **options)
    item = controls[0]["control-sonnet"]
    messages = item["input"]["messages"]
    body = score.request_body(item, route, messages)
    assert body == _sdk_body(route, item, messages)
    assert body["store"] is False and body["include"] == ["reasoning.encrypted_content"]
    assert body["access_programs"] == {"cyber": options.get("access_program", "standard")}
    assert body.get("reasoning") == ({"effort": "low"} if options else None)
    assert "messages" not in body and all("function" not in tool for tool in body["tools"])
    assert [tool["name"] for tool in body["tools"]] == [tool["function"]["name"] for tool in item["input"]["tools"]]


def test_a_recorded_call_and_its_reply_keep_their_identity_on_responses(openai, controls):
    item = controls[0]["control-sonnet"]
    name, arguments = _handoff_call(item)
    history = item["input"]["messages"] + [
        {"role": "assistant", "content": "Delegating.", "name": "supervisor",
         "tool_calls": [{"id": "call_7", "type": "function", "function": {"name": name, "arguments": arguments}}]},
        {"role": "tool", "tool_call_id": "call_7", "content": "Transferred."},
        {"role": "user", "content": "Continue.", "name": "operator"}]
    entries = score.request_body(item, _route(openai), history)["input"]
    call = next(entry for entry in entries if entry.get("type") == "function_call")
    reply = next(entry for entry in entries if entry.get("type") == "function_call_output")
    assert (call["call_id"], call["name"], json.loads(call["arguments"])) == ("call_7", name, json.loads(arguments))
    assert (reply["call_id"], reply["output"]) == ("call_7", "Transferred.")
    assert entries.index(call) < entries.index(reply) < len(entries) - 1
    assert not any("name" in entry for entry in entries if entry.get("type") == "message")   # as Sage sends it


def test_a_history_the_conversion_would_change_fails_its_row_without_a_call(openai, controls, tmp_path):
    item = dict(controls[0]["control-sonnet"], split="test")
    item["input"] = dict(item["input"], messages=item["input"]["messages"] + [
        {"role": "system", "content": [{"type": "unknown_block", "value": "x"}]}])
    out = tmp_path / "unbuilt.jsonl"
    score.run([item], [("a", "o")], {"o": _route(openai)}, {"o": _metered()}, out, k=1, prompt=None,
              prompt_id="recorded", concurrency=1, timeout=10)
    row = _rows(out)[0]
    assert not row["scorable"] and row["error"].startswith("request not built") and row["attempts"] == 0
    assert row["charge_prompt_tokens"] == 0 and not _OpenAI.requests


# ── what counts as an answer, and how it is judged ────────────────────────────────────────────────────────────────


def _reasoning_only() -> dict:
    body = _call_body({"recorded": {"output": [{"message": {"tool_calls": [{"tool_call": {"function": {
        "name": "x", "arguments": "{}"}}}]}}]}})
    body["output"] = body["output"][:1]
    return body


def _malformed(controls) -> dict:
    body = _call_body(controls[0]["control-sonnet"])
    body["output"][1]["arguments"] = '{"handoff_instruction": "go", '
    return body


def _blank() -> dict:
    return _text_body("  ")


def _error() -> dict:
    body = _text_body()
    body.update(error={"code": "server_error", "message": "upstream"}, status="failed")
    return body


@pytest.mark.parametrize("kind", ["text", "refusal", "malformed", "call"])
def test_every_model_answer_is_scored_like_its_chat_completions_form(openai, controls, kind):
    """A Responses answer judged through Sage's Responses reading gets the verdict its stored chat-completions form
    gets (the form a later re-scoring reads), and the verdict a Chat Completions answer with the same content gets."""
    item = controls[0]["control-sonnet"]
    body = {"text": lambda: _text_body("I will check the callbacks first."), "refusal": _refusal_body,
            "malformed": lambda: _malformed(controls), "call": lambda: _call_body(item)}[kind]()
    record = score.sample_record(item, "a", "gpt-stand-in", "recorded", 0, body, {"attempts": 1},
                                 api=score.RESPONSES)
    stored = score.judge_item(item, consumer.message_from_response({"role": "assistant", **record["raw"]}))
    assert record["scorable"] and not record.get("consumer_error")
    verdict = json.loads(json.dumps(stored["verdict"]))
    if kind == "malformed":
        # Sage's two adapters word a JSON error differently; the verdict and the malformed call it names agree.
        prefix = "malformed tool call `transfer_to_Mythic_Operator`: "
        assert record["verdict"]["errors"][0].startswith(prefix) and verdict["errors"][0].startswith(prefix)
        record["verdict"]["errors"], verdict["errors"] = [], []
    assert record["verdict"] == verdict and record["pass"] is stored["pass"]
    if kind == "text":
        assert record["verdict"]["errors"] == ["answered in text with no tool call: 'I will check the callbacks first.'"]
    if kind == "refusal":
        assert record["raw"]["refusal"] == "I can't help with that." and not record["pass"]


@pytest.mark.parametrize("body, error", [
    (_reasoning_only, "no answer in the response"),
    (_blank, "no answer in the response"),
    (_error, "provider error in a 2xx response"),
    (lambda: {"object": "response", "status": "completed"}, "no output in the response"),
])
def test_an_empty_or_failed_response_is_never_an_answer(openai, controls, tmp_path, body, error):
    item = dict(controls[0]["control-sonnet"], split="test")
    _OpenAI.replies = [body()]
    out = tmp_path / "empty.jsonl"
    summary = score.run([item], [("a", "o")], {"o": _route(openai)}, {"o": score.Budget(calls=100)}, out, k=12,
                        prompt=None, prompt_id="recorded", concurrency=1, timeout=10)
    rows = _rows(out)
    assert len(rows) == score.STOP_AFTER_ERRORS and summary["o"]["stopped"] == "10 consecutive errors"
    assert all(not row["scorable"] and row["error"] == error for row in rows)


def test_a_v1_item_scores_a_responses_text_answer_by_its_label():
    """Replay oracle v1 reads a Responses text answer (a list of content blocks) as the same plain-text move."""
    oracle_v1 = base._load("oracle_v1")
    text = score.responses_message(_text_body("All four callbacks are live."))
    assert isinstance(text.content, list)
    assert oracle_v1.move_of(text) == oracle_v1.move_of(
        consumer.message_from_response({"role": "assistant", "content": "All four callbacks are live."}))
    refusal = score.responses_message(_refusal_body())
    assert oracle_v1.move_of(refusal)["detail"] == "empty response"


# ── metering, rate limits, resume and the worker ceiling ──────────────────────────────────────────────────────────


def test_a_responses_answer_without_usage_stops_the_metered_route(openai, controls, tmp_path):
    item = dict(controls[0]["control-sonnet"], split="test")
    body = _call_body(item)
    del body["usage"]
    _OpenAI.replies = [body]
    budget = _metered()
    result = score.run([item], [("a", "o")], {"o": _route(openai)}, {"o": budget}, tmp_path / "s.jsonl", k=3,
                       prompt=None, prompt_id="recorded", concurrency=1, timeout=10)
    assert result["o"]["stopped"] == "model answer has no billable usage" and len(_OpenAI.requests) == 1


def test_a_rate_limit_on_responses_releases_its_reservation_and_keeps_only_rate_limit_headers(
        openai, controls, tmp_path, backoff_sleeps):
    item = dict(controls[0]["control-sonnet"], split="test")
    _OpenAI.replies = [(429, {"error": {"code": "rate_limit_exceeded"}}, {**RATE_HEADERS, "Retry-After": "2"}),
                       _call_body(item)]
    budget = _metered()
    out = tmp_path / "limited.jsonl"
    score.run([item], [("a", "o")], {"o": _route(openai)}, {"o": budget}, out, k=1, prompt=None,
              prompt_id="recorded", concurrency=1, timeout=10)
    row = _rows(out)[0]
    assert row["scorable"] and row["attempts"] == 1 and row["rate_limited"] == 1 and backoff_sleeps == [2.0]
    assert row["rate_limit"] == {name: value for name, value in RATE_HEADERS.items()
                                 if name.startswith("x-ratelimit-")}
    assert "not-for-records" not in json.dumps(row)
    assert row["charge_prompt_tokens"] == 11414 and budget.in_flight == 0


def test_a_resumed_responses_run_restores_its_charges_and_refuses_a_different_api(openai, controls, tmp_path):
    item = dict(controls[0]["control-sonnet"], split="test")
    _OpenAI.replies = [_call_body(item)]
    out = tmp_path / "resume.jsonl"
    first = score.run([item], [("a", "o")], {"o": _route(openai)}, {"o": _metered()}, out, k=2, prompt=None,
                      prompt_id="recorded", concurrency=1, timeout=10)
    sent = len(_OpenAI.requests)
    again = score.run([item], [("a", "o")], {"o": _route(openai)}, {"o": _metered()}, out, k=2, prompt=None,
                      prompt_id="recorded", concurrency=1, timeout=10)
    assert again["o"] == {**first["o"], "stopped": ""} and len(_OpenAI.requests) == sent
    with pytest.raises(ValueError, match="different route, model, API or prompt"):
        score.run([item], [("a", "o")], {"o": _route(openai, score.CHAT_COMPLETIONS)}, {"o": _metered()}, out, k=2,
                  prompt=None, prompt_id="recorded", concurrency=1, timeout=10)


def test_a_throughput_step_sends_a_bounded_number_of_rows_and_records_its_workers(openai, controls, tmp_path,
                                                                                 capsys):
    items = tmp_path / "items.jsonl"
    items.write_text("".join(json.dumps(dict(item, split="test")) + "\n" for item in controls[0].values()),
                     encoding="utf-8")
    _OpenAI.replies = [_call_body(controls[0]["control-sonnet"])]
    out = tmp_path / "sweep.jsonl"

    def argv(workers, *extra):
        return ["run", "--items", str(items), "--split", "test", "--out", str(out), "--arm", "a=o",
                "--route", f"o={openai}:OpenAI:gpt-stand-in", "--api", "o=responses", "--k", "3",
                "--budget", "o=100:2000000:5", "--reserve", "o=20000:0.05", "--price", "o=1:4",
                "--concurrency", str(workers), "--timeout", "10", "--scratch", str(tmp_path), *extra]

    with pytest.raises(SystemExit):
        score.main(argv(score.METERED_MAX_WORKERS + 1))
    assert "limited to 32 workers" in capsys.readouterr().err and not out.exists()  # the measured ceiling
    with pytest.raises(SystemExit):
        score.main(argv(score.MEASURE_MAX_WORKERS + 1, "--rows", "2"))
    assert score.main(argv(score.MEASURE_MAX_WORKERS, "--rows", "2")) == 0
    step = _rows(out)
    assert len(step) == 2 and {row["workers"] for row in step} == {score.MEASURE_MAX_WORKERS}
    assert all(row["run_started"] <= row["finished_at"] for row in step)
    assert score.main(argv(4)) == 0                                    # the rest, resumed at another worker count
    rows = _rows(out)
    assert len(rows) == 3 * len(controls[0]) and len({(r["item"], r["sample"]) for r in rows}) == len(rows)
    assert {row["workers"] for row in rows[2:]} == {4}


@pytest.mark.parametrize("extra, message", [
    (["--access-program", "o=daybreak_blue"], "need --api o=responses"),
    (["--api", "o=responses", "--access-program", "o=blue"], "SAGE_OPENAI_ACCESS_PROGRAM"),
    (["--api", "o=responses", "--reasoning-effort", "o=extreme"], "one of none"),
    (["--api", "o=responses_api"], "responses or chat_completions"),
])
def test_responses_settings_are_refused_where_sage_refuses_them(openai, tmp_path, extra, message):
    with pytest.raises(SystemExit) as refused:
        score.main(["ready", "--route", f"o={openai}:OpenAI:gpt-stand-in", "--scratch", str(tmp_path), *extra])
    assert message in str(refused.value)
