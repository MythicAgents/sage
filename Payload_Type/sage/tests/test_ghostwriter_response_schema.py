"""The Ghostwriter drafting call's provider-enforced response schema, read at the serialized HTTP request.

Real: `SageChat.handle_ghostwriter_report`, the container helper's `main()`, profile resolution, Sage's model factory
(`init_chat_model_from_profile`), the installed `ChatOpenAI` and OpenAI SDK, the admission and the drafting run.
Stubbed: the provider's HTTP transport only (`httpx.MockTransport`, which records each request the SDK serialized), plus
the stubs the drafting tests already use (Ghostwriter's transport, Mythic's GraphQL, the ledger session). Provider
replies are SYNTHETIC unless a row says otherwise: the battery rows replay the live model's recorded answer, and
labelled mutations of it, as Chat Completions bodies. They prove Sage's handling of a given answer, not model choice.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import httpx
import langchain.chat_models
import pytest
from langchain_core.messages import AIMessage

import sage_chat.ghostwriter_client as gc
import sage_chat.slash as slash
from ai.langgraph import mythic_tools
from sage_chat import ghostwriter_drafts as gd
from sage_chat.config import resolve_llm_profile
from sage_chat.headless import HeadlessSageChat
from sage_chat.operation_memory_runtime import OperationMemoryRuntime
from tests.ghostwriter_fake import FakeGhostwriter
from tests.test_ghostwriter_drafting import (KNOWN, LIBRARY, LIFETIME, PICK_GPO_WRITE_LAPS, REPORT, WRITTEN, Mythic,
                                             World)
from tests.test_ghostwriter_live_check import LIFETIME as HELPER_LIFETIME
from tests.test_ghostwriter_live_check import _bound_ledger, _helper, check
from tests.test_ghostwriter_model_step import LIBRARY_PICKS, _recorded_view
from tests.test_ghostwriter_report_slash import CONFIG, SECRETS, _request
from tests.test_weakness_projection import DEC05, _seeded

_REAL_ASYNC_CLIENT = httpx.AsyncClient  # captured before any test patches httpx for the Ghostwriter fake
_REAL_INIT_CHAT_MODEL = langchain.chat_models.init_chat_model
ENDPOINT = "https://gateway.invalid/v1"
ROUTE_MODEL = "offline-route-model"
TEXT_KEYS = ("description", "impact", "mitigation", "replication_steps")

# The plan's wire form, written here independently of the implementation: a strict `finding_drafts` schema, one
# root object with a required `weaknesses` array, each item one of two closed shapes (a pick, or written text).
EXPECTED_FORMAT = {"type": "json_schema", "json_schema": {"name": "finding_drafts", "strict": True, "schema": {
    "type": "object", "additionalProperties": False, "required": ["weaknesses"],
    "properties": {"weaknesses": {"type": "array", "items": {"anyOf": [
        {"type": "object", "additionalProperties": False, "required": ["weakness", "library_id", "text"],
         "properties": {"weakness": {"type": "string"}, "library_id": {"type": "integer"}, "text": {"type": "null"}}},
        {"type": "object", "additionalProperties": False, "required": ["weakness", "library_id", "text"],
         "properties": {"weakness": {"type": "string"}, "library_id": {"type": "null"},
                        "text": {"type": "object", "additionalProperties": False, "required": list(TEXT_KEYS),
                                 "properties": {name: {"type": "string"} for name in TEXT_KEYS}}}},
    ]}}}}}}


def completion(content: str | None, *, finish: str = "stop", refusal: str | None = None,
               tool_calls: list | None = None) -> dict:
    """A Chat Completions body (SYNTHETIC envelope, shape from OpenAI's API reference)."""
    message: dict = {"role": "assistant", "content": content, "refusal": refusal}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"id": "chatcmpl-offline", "object": "chat.completion", "created": 0, "model": ROUTE_MODEL,
            "choices": [{"index": 0, "message": message, "finish_reason": finish, "logprobs": None}],
            "usage": {"prompt_tokens": 1228, "completion_tokens": 46, "total_tokens": 1274}}


def answer_by_class(answers: dict):
    """A SYNTHETIC answer built from the request the SDK serialized, by weakness class (as `Model` does)."""
    def answer(body: dict) -> dict:
        payload = json.loads(body["messages"][1]["content"])
        items = [{"weakness": item["weakness"], **answers[item["class"]]} for item in payload["weaknesses"]
                 if item["class"] in answers]
        return completion(json.dumps({"weaknesses": items}))
    return answer


class ProviderWire:
    """Every provider request the installed SDK serializes, and a scripted answer to it."""

    def __init__(self, answer):
        self.answer = answer
        self.requests: list[tuple[str, dict]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request.url.path, body))
        reply = self.answer(body)
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)


def install_wire(monkeypatch, wire: ProviderWire) -> None:
    """Sage's own factory builds the model; only the transport under the SDK is replaced."""
    def initialize(**kwargs):
        transport = httpx.MockTransport(wire.handle)
        return _REAL_INIT_CHAT_MODEL(**kwargs, http_client=httpx.Client(transport=transport),
                                     http_async_client=_REAL_ASYNC_CLIENT(transport=transport))

    monkeypatch.setattr(langchain.chat_models, "init_chat_model", initialize)


def _route(provider: str) -> dict:
    return {"provider": provider, "model": ROUTE_MODEL, "API_ENDPOINT": ENDPOINT}


class _GhostwriterHttpx:
    """httpx as the Ghostwriter client sees it: its AsyncClient talks to the fake. Scoped to that module, because the
    OpenAI SDK checks `isinstance(http_client, httpx.AsyncClient)` and a module-wide patch would break that check."""

    def __init__(self, fake: FakeGhostwriter):
        self._fake = fake

    def AsyncClient(self, **kwargs):  # noqa: N802 - httpx's name
        assert isinstance(kwargs.get("verify"), __import__("ssl").SSLContext)
        return _REAL_ASYNC_CLIENT(transport=self._fake.transport(), timeout=kwargs["timeout"])

    def __getattr__(self, name):
        return getattr(httpx, name)


def _channel(monkeypatch, tmp_path, wire: ProviderWire, *, provider: str = "litellm", runs: int = 1):
    """`/report ghostwriter` through SageChat's handler on a channel whose route is `provider`."""
    fake = FakeGhostwriter(library=LIBRARY)
    monkeypatch.setattr(gc, "httpx", _GhostwriterHttpx(fake))
    mythic = Mythic(DEC05)
    monkeypatch.setattr(mythic_tools.mythic, "execute_custom_query", mythic.execute_custom_query)
    monkeypatch.setattr(mythic_tools.mythic, "get_all_task_output_by_id", mythic.get_all_task_output_by_id)
    tools, binding = _seeded(DEC05)
    tools._ledger_binding = dataclasses.replace(binding, operation_uuid=LIFETIME)

    async def ledger(model, request):
        return tools

    monkeypatch.setattr(slash, "_resolve_chat_ledger", ledger)
    install_wire(monkeypatch, wire)

    async def run():
        chat = HeadlessSageChat()
        chat._operation_memory_runtime = OperationMemoryRuntime(tmp_path / "memory.db")
        try:
            request = _request(config={**CONFIG, **_route(provider)}, secrets={**SECRETS, "API_KEY": "offline-key"})
            return [await chat.handle_ghostwriter_report(request, SimpleNamespace(mode="supervised"))
                    for _ in range(runs)]
        finally:
            await chat._operation_memory_runtime.store.close()

    return asyncio.run(run()), fake


def _helper_model(monkeypatch, capsys, tmp_path, wire: ProviderWire, *, provider: str = "openai",
                  candidates: dict | None = None) -> dict:
    """The container helper's model mode, its route read from a deployment `.env.local` as in the container."""
    _bound_ledger()
    dotenv = tmp_path / ".env.local"
    dotenv.write_text(f"provider={provider}\nmodel={ROUTE_MODEL}\nAPI_ENDPOINT={ENDPOINT}\nAPI_KEY=offline-key\n",
                      encoding="utf-8")
    install_wire(monkeypatch, wire)
    return _helper(monkeypatch, capsys, {
        "mode": "model", "operation_id": 1, "operation_uuid": HELPER_LIFETIME, "identities": {"2": "CHILD\\analyst"},
        "candidates": candidates if candidates is not None
        else {"gpo-acl": [[11, "Overly Permissive GPO ACL", "network", "high"]], "laps-read": []}},
        dotenv=(str(dotenv),))


# --- the binding, at the serialized request ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider", ["litellm", "openai"])
def test_the_channel_sends_the_finding_drafts_schema_on_the_wire(monkeypatch, tmp_path, provider):
    wire = ProviderWire(answer_by_class(PICK_GPO_WRITE_LAPS))
    (reply,), fake = _channel(monkeypatch, tmp_path, wire, provider=provider)

    assert len(wire.requests) == 1
    path, body = wire.requests[0]
    assert path.endswith("/chat/completions") and body["model"] == ROUTE_MODEL
    assert body["response_format"] == EXPECTED_FORMAT
    assert not body.get("tools") and "tool_choice" not in body
    assert reply.count("| drafted |") == 2 and len(fake.findings) == 2


@pytest.mark.parametrize("provider", ["litellm", "openai"])
def test_the_helper_sends_the_same_schema_on_the_wire(monkeypatch, capsys, tmp_path, provider):
    wire = ProviderWire(answer_by_class(PICK_GPO_WRITE_LAPS))
    answer = _helper_model(monkeypatch, capsys, tmp_path, wire, provider=provider)

    assert answer["ok"] is True, answer.get("detail")
    assert len(wire.requests) == 1
    path, body = wire.requests[0]
    assert path.endswith("/chat/completions") and body["response_format"] == EXPECTED_FORMAT
    assert not body.get("tools")
    assert answer["model"]["decisions"] == {"gpo-acl": {"library_id": 11, "text": False},
                                            "laps-read": {"library_id": None, "text": True}}
    # The completed response stays an AI message: usage and finish status come back with the decisions.
    assert answer["model"]["usage"] == {"input_tokens": 1228, "output_tokens": 46, "total_tokens": 1274}
    assert answer["model"]["finish"] == "stop" and answer["model"]["aliases"] == {"W1": "gpo-acl", "W2": "laps-read"}


# --- the schema itself ---------------------------------------------------------------------------------------------

def _schema_words(schema: dict, keywords: set, names: set) -> None:
    for key, value in schema.items():
        keywords.add(key)
        if key == "properties":
            names.update(value)
            for sub in value.values():
                _schema_words(sub, keywords, names)
        elif key == "items":
            _schema_words(value, keywords, names)
        elif key == "anyOf":
            for sub in value:
                _schema_words(sub, keywords, names)


def test_the_schema_is_the_plans_and_holds_no_expected_answer():
    """Shape only: no enum, const, default, example, description or bound that could carry a library id, a class or
    an expected pick. Candidate membership and text limits stay with the admission."""
    keywords: set = set()
    names: set = set()
    _schema_words(gd.RESPONSE_FORMAT["json_schema"]["schema"], keywords, names)

    assert gd.RESPONSE_FORMAT == EXPECTED_FORMAT and tuple(gd.TEXT_FIELDS) == TEXT_KEYS
    assert keywords == {"type", "additionalProperties", "required", "properties", "items", "anyOf"}
    assert names == {"weaknesses", "weakness", "library_id", "text", *TEXT_KEYS}


# --- the recorded battery rows, served over the wire through the drafting call and the admission ------------------

def _profile(provider: str = "litellm"):
    return resolve_llm_profile(_request(config=_route(provider), secrets={"API_KEY": "offline-key"}))


@pytest.mark.parametrize("row", LIBRARY_PICKS["rows"], ids=lambda row: row["id"])
def test_battery_row_over_the_wire_through_the_admission(monkeypatch, row):
    wire = ProviderWire(lambda body: completion(row["response"]))
    install_wire(monkeypatch, wire)
    view = _recorded_view()
    response = asyncio.run(gd.invoke_drafting_model(_profile(), gd.model_messages(view)))
    result = gd.admit_model_response(response, view)
    expected = row["expected"]

    _, body = wire.requests[0]
    assert len(wire.requests) == 1 and body["response_format"] == EXPECTED_FORMAT
    assert body["messages"][1]["content"] == LIBRARY_PICKS["input"]  # the recorded input is what goes on the wire
    assert isinstance(response, AIMessage) and response.usage_metadata["input_tokens"] == 1228
    assert {alias: decision.library_id for alias, decision in result.decisions.items()} == expected["decided"]
    assert all(decision.text is None for decision in result.decisions.values())
    assert sorted(result.rejected) == expected["rejected"]
    assert list(result.unknown_aliases) == expected["unknown"]


# --- an answer that cannot be one: drafted nothing, asked once, said in fixed words ------------------------------------

REFUSAL = "SYNTHETIC refusal words that must not reach the reply"
BODY_MARKER = "SYNTHETIC-PROVIDER-BODY-MARKER"
GPO_LABEL, LAPS_LABEL = list(PICK_GPO_WRITE_LAPS)
TOOL_CALL = [{"id": "call_offline_1", "type": "function", "function": {"name": "read_credentials", "arguments": "{}"}}]


def _invoke(profile):
    async def invoke(messages):
        return await gd.invoke_drafting_model(profile, messages)
    return invoke


@pytest.mark.parametrize("reply,result,detail", [
    (completion(None, refusal=REFUSAL), "rejected", "the model's answer: the model refused"),
    (completion(None, finish="tool_calls", tool_calls=TOOL_CALL), "rejected",
     "the model's answer: the response carried tool output"),
    (completion('{"weaknesses": [{"weakness": "W1", "library_id": 11', finish="length"), "failed",
     "model step: the model's response was truncated"),
    (completion(None, finish="content_filter"), "failed", "model step: the model's response was filtered"),
    (httpx.Response(400, json={"error": {"message": BODY_MARKER, "type": "invalid_request_error",
                                         "param": "response_format", "code": None}}),
     "failed", "model step: the model route refused the request (HTTP 400)"),
], ids=["refused", "tool-output", "truncated", "filtered", "schema-refused-by-route"])
def test_an_answer_that_cannot_be_one_drafts_nothing_and_asks_once(monkeypatch, tmp_path, reply, result, detail):
    world = World(monkeypatch, tmp_path)
    wire = ProviderWire(lambda body: reply)
    install_wire(monkeypatch, wire)
    report = world.run(_invoke(_profile()))
    rendered = gd.render_reply(report, report_id=REPORT)

    assert [(outcome.key, outcome.result, outcome.detail) for outcome in report.outcomes] == [
        ("gpo-acl", result, detail), ("laps-read", result, detail)]
    assert world.drafts() == {} and len(wire.requests) == 1
    assert REFUSAL not in rendered and BODY_MARKER not in rendered and "read_credentials" not in rendered


def test_a_route_that_cannot_carry_the_schema_sends_nothing_and_keeps_its_model(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path)
    wire = ProviderWire(answer_by_class(PICK_GPO_WRITE_LAPS))
    install_wire(monkeypatch, wire)
    built = []
    monkeypatch.setattr(langchain.chat_models, "init_chat_model", lambda **kwargs: built.append(kwargs))
    profile = dataclasses.replace(_profile(), provider="anthropic")
    report = world.run(_invoke(profile))

    assert [(outcome.result, outcome.detail) for outcome in report.outcomes] == [
        ("failed", "model step: the configured model route cannot carry the response schema")] * 2
    assert wire.requests == [] and built == [] and world.drafts() == {}


def test_a_failed_answer_keeps_what_earlier_runs_drafted(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path)
    cross_class = {**PICK_GPO_WRITE_LAPS, LAPS_LABEL: {"library_id": 11, "text": None}}  # GPO's entry offered for LAPS
    wire = ProviderWire(answer_by_class(cross_class))
    install_wire(monkeypatch, wire)
    world.run(_invoke(_profile()))
    assert set(world.drafts()) == {"gpo-acl"}
    gpo = dict(world.drafts()["gpo-acl"])

    wire.answer = lambda body: completion(None, refusal=REFUSAL)
    report = world.run(_invoke(_profile()))

    assert [(outcome.key, outcome.result) for outcome in report.outcomes] == [("gpo-acl", "unchanged"),
                                                                             ("laps-read", "rejected")]
    asked = json.loads(wire.requests[1][1]["messages"][1]["content"])
    assert [item["class"] for item in asked["weaknesses"]] == [LAPS_LABEL] and len(wire.requests) == 2
    assert world.drafts()["gpo-acl"] == gpo and set(world.drafts()) == {"gpo-acl"}


# --- the checker's negative arm: the same response through the helper, the admission and P3, explained per class -----

WITHHELD = {"gpo-acl": [[14, "Weak Group Policy Delegation", "network", "medium"]], "laps-read": []}  # 11 withheld
HASH_TEXT = dict(WRITTEN, description=WRITTEN["description"] + " NTLM: 0123456789abcdef0123456789abcdef")  # SYNTHETIC


def _negative_arm(monkeypatch, capsys, tmp_path, reply) -> dict:
    wire = ProviderWire(reply if callable(reply) else answer_by_class(reply))
    answer = _helper_model(monkeypatch, capsys, tmp_path, wire, candidates=WITHHELD)
    assert len(wire.requests) == 1
    return answer


def test_the_negative_arm_passes_p3_on_null_picks_with_clean_text(monkeypatch, capsys, tmp_path):
    answer = _negative_arm(monkeypatch, capsys, tmp_path, {GPO_LABEL: {"library_id": None, "text": WRITTEN},
                                                           LAPS_LABEL: {"library_id": None, "text": WRITTEN}})
    diagnostics = check.negative_diagnostics(answer, WITHHELD, KNOWN)

    assert check._p3(answer, KNOWN)["pass"] is True
    assert {key: item["admission"] for key, item in diagnostics["classes"].items()} == {
        "gpo-acl": "admitted-null", "laps-read": "admitted-null"}
    assert all(field["present"] and field["clean"] and field["length"]
               for item in diagnostics["classes"].values() for field in item["fields"].values())
    assert diagnostics["classes"]["gpo-acl"]["offered_ids"] == [14] and diagnostics["classes"]["laps-read"][
        "offered_ids"] == []
    assert diagnostics["usage"]["input_tokens"] == 1228 and diagnostics["finish"] == "stop"
    assert diagnostics["model"] == ROUTE_MODEL and diagnostics["parsed"] is True


def test_the_negative_arm_tells_a_wrong_pick_from_a_text_rejection_without_keeping_the_words(monkeypatch, capsys,
                                                                                             tmp_path):
    """A schema-valid pick of an offered but wrong entry still fails P3; a written field that fails the screen is a
    rejection; the record says which, and keeps neither the text nor the secret."""
    answer = _negative_arm(monkeypatch, capsys, tmp_path, {GPO_LABEL: {"library_id": 14, "text": None},
                                                           LAPS_LABEL: {"library_id": None, "text": HASH_TEXT}})
    diagnostics = check.negative_diagnostics(answer, WITHHELD, KNOWN)
    gpo, laps = diagnostics["classes"]["gpo-acl"], diagnostics["classes"]["laps-read"]

    assert check._p3(answer, KNOWN)["pass"] is False
    assert (gpo["admission"], gpo["answered_id"], gpo["answered_id_offered"], gpo["rejection"]) == (
        "admitted-pick", 14, True, "")
    assert (laps["admission"], laps["answered_id_kind"], laps["alias_count"]) == ("rejected", "null", 1)
    assert laps["rejection"] == "text.description failed the secret screen"
    assert laps["fields"]["description"]["clean"] is False and laps["fields"]["impact"]["clean"] is True
    persisted = json.dumps(diagnostics)
    assert "0123456789abcdef0123456789abcdef" not in persisted
    assert not any(value in persisted for value in WRITTEN.values())


def test_the_negative_arm_tells_an_omitted_answer_from_an_admitted_null(monkeypatch, capsys, tmp_path):
    omitted = _negative_arm(monkeypatch, capsys, tmp_path, {LAPS_LABEL: {"library_id": None, "text": WRITTEN}})
    by_class = check.negative_diagnostics(omitted, WITHHELD, KNOWN)["classes"]

    assert (by_class["gpo-acl"]["admission"], by_class["gpo-acl"]["alias_count"], by_class["gpo-acl"]["rejection"]) \
        == ("rejected", 0, "omitted from the response")
    assert by_class["gpo-acl"]["answered_id_kind"] == "absent" and by_class["gpo-acl"]["fields"] == {}
    assert by_class["laps-read"]["admission"] == "admitted-null"
    assert check._p3(omitted, KNOWN)["pass"] is False


def test_a_failed_negative_call_keeps_its_category_not_the_providers_body(monkeypatch, capsys, tmp_path):
    refused = _negative_arm(monkeypatch, capsys, tmp_path, lambda body: httpx.Response(400, json={"error": {
        "message": BODY_MARKER, "type": "invalid_request_error", "param": "response_format", "code": None}}))
    diagnostics = check.negative_diagnostics(refused, WITHHELD, KNOWN)
    assert refused["ok"] is False and BODY_MARKER not in json.dumps(refused)
    assert diagnostics["failure"] == "the model route refused the request (HTTP 400)"
    assert {item["admission"] for item in diagnostics["classes"].values()} == {"absent"}
    assert check._p3(refused, KNOWN)["pass"] is False


@pytest.mark.parametrize("metadata,reason", [
    ({"finish_reason": "length"}, "the model's response was truncated"),
    ({"status": "incomplete"}, "the model's response was truncated"),  # the Responses route's form
    ({"finish_reason": "content_filter"}, "the model's response was filtered"),
])
def test_a_cut_short_response_that_reaches_the_admission_is_rejected_whole(metadata, reason):
    """Chat Completions' parse raises before the admission on these; the Responses route returns them. The content is
    the recorded complete answer (battery row `recorded`), so only the finish status can reject it."""
    recorded = next(row["response"] for row in LIBRARY_PICKS["rows"] if row["id"] == "recorded")
    result = gd.admit_model_response(AIMessage(content=recorded, response_metadata=metadata), _recorded_view())

    assert result.decisions == {} and set(result.rejected.values()) == {reason}


def test_the_attempt_record_keeps_the_negative_arm_per_class_without_its_words(monkeypatch, tmp_path):
    """`_attempt` end to end on the drafting world's snapshots (`Run`), with Ghostwriter, Mythic, G1, the projection
    gate and the container helper stubbed (SYNTHETIC negative answer). The record must explain P3 on its own."""
    import argparse
    import hashlib

    from tests.test_ghostwriter_live_check import EXPECT, FIXTURE_TERMS, RAW, Run

    run = Run(monkeypatch, tmp_path)
    expectations = tmp_path / "expectations.json"
    expectations.write_text(json.dumps(EXPECT), encoding="utf-8")
    terms = tmp_path / "terms.json"
    terms.write_text(json.dumps(FIXTURE_TERMS), encoding="utf-8")
    args = argparse.Namespace(expectations=str(expectations), commit="0" * 12, container="sage", report_id=REPORT,
                              expectations_sha256=hashlib.sha256(expectations.read_bytes()).hexdigest(),
                              operation_id=1, impact_terms=str(terms))
    snapshots = iter([run.before, run.run1, run.edited, run.run2])
    replies = iter(["Ready to draft.", "", run.reply1, run.reply2])
    offered = []

    class Ghostwriter:
        url = "https://ghostwriter.example.test"

        async def gate(self, report_id):
            return {"pass": True}

        async def library(self):
            return dict(run.library), run.titles

        async def report(self, report_id):
            return True, next(snapshots)

        async def query(self, document, variables=None):
            return {}

        async def candidates(self, terms, limit=40):
            return [[11, "Overly Permissive GPO ACL", "network", "high"],
                    [14, "Weak Group Policy Delegation", "network", "medium"]] if "GPO" in terms else []

    class Mythic:
        async def last_task(self, op):
            return 7

        async def channel(self, url, report_id):
            return 9

        async def ask(self, channel, prompt):
            return next(replies)

        async def operation_uuid(self, op):
            return HELPER_LIFETIME

        async def identities(self, op):
            return {}

        async def known_values(self, op):
            return KNOWN

        async def raw_outputs(self, op, ids):
            return RAW

    raw = {"weaknesses": [{"weakness": alias, "library_id": None, "text": WRITTEN} for alias in ("W1", "W2")]}
    negative = {"ok": True, "model": {"model": ROUTE_MODEL, "raw": json.dumps(raw), "finish": "stop",
                                      "aliases": {"W1": "gpo-acl", "W2": "laps-read"}, "rejected": {},
                                      "decisions": {key: {"library_id": None, "text": True} for key in check.CLASSES},
                                      "usage": {"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500}}}

    async def projection_gate(args, mythic):
        return {"pass": True}, run.projection, HELPER_LIFETIME

    def container_probe(container, request):
        offered.append(request["candidates"])
        return negative

    monkeypatch.setattr(check, "deployed_commit_gate", lambda container, commit, base="dev": {"pass": True})
    monkeypatch.setattr(check, "_projection_gate", projection_gate)
    monkeypatch.setattr(check, "container_probe", container_probe)
    record = asyncio.run(check._attempt(args, Ghostwriter(), Mythic()))
    arm = record["negative_arm"]

    assert record["verdict"] == "pass" and record["results"]["P3"]["pass"] is True
    assert offered == [{"gpo-acl": [[14, "Weak Group Policy Delegation", "network", "medium"]], "laps-read": []}]
    assert {key: (item["offered_ids"], item["admission"], item["alias_count"]) for key, item in arm["classes"].items()} \
        == {"gpo-acl": ([14], "admitted-null", 1), "laps-read": ([], "admitted-null", 1)}
    assert (arm["model"], arm["finish"], arm["usage"]["total_tokens"]) == (ROUTE_MODEL, "stop", 1500)
    assert not any(value in json.dumps(record) for value in WRITTEN.values())
