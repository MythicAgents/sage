"""Pure-helper tests for the live seams (the error-prone parsing the lab adapters depend on).

The lab-touching factories (make_model_fn/tool_executor/cypher_run) are validated on the range, not
here. These pin the parsing: LLM decision, BloodHound literals, and the domain-count read.
"""
import sys
import base64
import importlib.util
import json
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai" / "hillclimb"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai" / "langgraph"))

import live_seams as ls  # noqa: E402


def test_mythic_preflight_consumes_exact_runtime_raw_surface(monkeypatch):
    import bare_mythic_tools as bmt
    from mythic import mythic

    client = object()
    seen = {"raw": 0}

    async def login():
        return client

    async def query(actual_client, _query, variables=None):
        assert actual_client is client
        return {}

    async def raw_preflight(actual_client, *, timeout):
        assert actual_client is client
        assert timeout == 7
        seen["raw"] += 1
        return False, "planted raw runtime schema drift"

    monkeypatch.setattr(ls, "_mythic_login_async_safe", login)
    monkeypatch.setattr(mythic, "execute_custom_query", query)
    monkeypatch.setattr(bmt, "raw_mythic_surface_preflight", raw_preflight)

    ok, detail = ls.mythic_queries_valid(timeout=7)

    assert ok is False
    assert "planted raw runtime schema drift" in detail
    assert seen == {"raw": 1}


def test_bloodhound_raw_surface_preflight_requires_query_parity_and_hidden_ingest(monkeypatch):
    import bare_bloodhound as bb

    specs = [
        {"function": {"name": name}}
        for name in sorted(bb.SHIPPING_BLOODHOUND_TOOL_NAMES)
    ]
    registry = {name: object() for name in bb.SHIPPING_BLOODHOUND_TOOL_NAMES}
    monkeypatch.setattr(bb, "load_bloodhound_mcp_surface", lambda: (specs, registry, object()))
    assert ls.bloodhound_raw_surface_valid() == (
        True,
        "raw BloodHound surface validated: 9 query tools plus hidden file_upload adapter",
    )

    monkeypatch.setattr(bb, "load_bloodhound_mcp_surface", lambda: (specs, registry, None))
    ok, detail = ls.bloodhound_raw_surface_valid()
    assert ok is False
    assert "file_upload" in detail

    monkeypatch.setattr(bb, "load_bloodhound_mcp_surface", lambda: (specs[:-1], registry, object()))
    ok, detail = ls.bloodhound_raw_surface_valid()
    assert ok is False
    assert "nine-name allowlist" in detail
import credential_artifacts as ca  # noqa: E402


CHILD = "north.sevenkingdoms.local"
GOOD_NT = "c1a2b3c4d5e6f708192a3b4c5d6e7f80"


class _Msg:
    def __init__(self, tool_calls=None, content="", response_metadata=None):
        self.tool_calls = tool_calls or []
        self.content = content
        self.response_metadata = response_metadata or {}


def test_parse_model_decision_tool_call():
    d = ls.parse_model_decision(_Msg(tool_calls=[{"name": "shell", "args": {"command": "whoami"}}]))
    assert d == {"tool": "shell", "args": {"command": "whoami"}}


def test_bare_model_factory_applies_shared_max_output_tokens(monkeypatch):
    import langchain.chat_models

    calls = []
    events = []
    monkeypatch.setattr(
        ls,
        "configure_sage_ssl_cert_file",
        lambda: events.append("ssl-bootstrap") or "",
    )
    monkeypatch.setattr(
        langchain.chat_models,
        "init_chat_model",
        lambda **kwargs: events.append("model-init") or calls.append(kwargs) or object(),
    )
    monkeypatch.delenv("SAGE_EVAL_TEMPERATURE", raising=False)

    model_fn = ls.make_model_fn(
        "openai",
        "bedrock-claude-4-6-sonnet",
        api_key="test-key",
        base_url="https://provider.invalid/v1",
        max_output_tokens=8192,
    )

    assert callable(model_fn)
    assert events == ["ssl-bootstrap", "model-init"]
    # The owner pins the API on every family route: Chat Completions for an endpoint other than OpenAI's.
    timeout = calls[0].pop("timeout")
    assert timeout.connect == 10.0 and timeout.read is None
    assert calls == [{
        "model_provider": "openai",
        "model": "bedrock-claude-4-6-sonnet",
        "api_key": "test-key",
        "base_url": "https://provider.invalid/v1",
        "max_tokens": 8192,
        "use_responses_api": False,
    }]


@pytest.mark.parametrize("effort", ("none", "high"))
def test_bare_model_factory_sends_explicit_reasoning_effort_only_when_selected(monkeypatch, effort):
    import langchain.chat_models

    calls = []
    monkeypatch.setattr(ls, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setattr(langchain.chat_models, "init_chat_model", lambda **kwargs: calls.append(kwargs) or object())
    ls.make_model_fn("openai", "model")
    ls.make_model_fn("openai", "model", reasoning_effort=effort)
    assert "reasoning_effort" not in calls[0]
    assert calls[1]["reasoning_effort"] == effort


@pytest.mark.parametrize(("provider", "effort"), (("openai", "NONE"), ("anthropic", "none")))
def test_bare_model_factory_rejects_invalid_reasoning_effort_before_init(monkeypatch, provider, effort):
    import langchain.chat_models

    monkeypatch.setattr(ls, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setattr(langchain.chat_models, "init_chat_model", lambda **_kwargs: pytest.fail("model initialized"))
    with pytest.raises(ValueError, match="reasoning_effort"):
        ls.make_model_fn(provider, "model", reasoning_effort=effort)


def test_bare_model_factory_uses_opt_in_temperature_and_invalid_refuses_init(monkeypatch):
    import langchain.chat_models

    calls = []
    monkeypatch.setattr(ls, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setenv("SAGE_EVAL_TEMPERATURE", "0")
    monkeypatch.setattr(langchain.chat_models, "init_chat_model", lambda **kwargs: calls.append(kwargs) or object())
    assert callable(ls.make_model_fn("openai", "model", max_output_tokens=4096))
    assert calls[0]["temperature"] == 0.0 and calls[0]["max_tokens"] == 4096

    monkeypatch.setenv("SAGE_EVAL_TEMPERATURE", "NaN")
    monkeypatch.setattr(
        langchain.chat_models, "init_chat_model", lambda **kwargs: pytest.fail(f"model initialized: {kwargs}"),
    )
    with pytest.raises(ValueError, match="SAGE_EVAL_TEMPERATURE"):
        ls.make_model_fn("openai", "model")


def test_bare_model_factory_injects_metered_sync_and_async_clients(monkeypatch):
    import langchain.chat_models

    ledger = object()
    calls = []
    monkeypatch.setattr(ls, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setattr(ls.resource_budget, "configured_ledger", lambda: ledger)
    monkeypatch.setattr(langchain.chat_models, "init_chat_model", lambda **kwargs: calls.append(kwargs) or object())

    ls.make_model_fn("openai", "model", max_retries=0)

    kwargs = calls[0]
    assert kwargs["max_retries"] == 0
    assert isinstance(kwargs["http_client"]._transport, ls.resource_http.MeteredHTTPTransport)
    assert isinstance(kwargs["http_async_client"]._transport, ls.resource_http.MeteredAsyncHTTPTransport)
    assert kwargs["http_client"]._transport.ledger is ledger
    assert kwargs["http_async_client"]._transport.ledger is ledger
    kwargs["http_client"].close()
    import asyncio
    asyncio.run(kwargs["http_async_client"].aclose())


@pytest.mark.parametrize(("provider", "retries"), [("anthropic", 0), ("openai", 1)])
def test_metered_model_path_refuses_uncovered_provider_or_retry(monkeypatch, provider, retries):
    import langchain.chat_models

    monkeypatch.setattr(ls, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setattr(ls.resource_budget, "configured_ledger", lambda: object())
    monkeypatch.setattr(
        langchain.chat_models, "init_chat_model", lambda **_kwargs: pytest.fail("model initialized"),
    )

    with pytest.raises(ls.resource_http.ResourceHTTPError):
        ls.make_model_fn(provider, "model", max_retries=retries)


@pytest.mark.parametrize(
    ("code", "expected_cause"),
    [
        ("context_length_exceeded", "per_request_context_limit"),
        ("rate_limit_exceeded", "other_declared_boundary"),
        (None, "other_declared_boundary"),
    ],
)
def test_model_factory_classifies_only_typed_provider_context_codes(monkeypatch, code, expected_cause):
    import langchain.chat_models

    class ProviderFailure(RuntimeError):
        pass

    failure = ProviderFailure("context_length_exceeded appears only in untrusted prose")
    failure.code = code

    class FakeModel:
        def invoke(self, _messages):
            raise failure

    monkeypatch.setattr(ls, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setattr(langchain.chat_models, "init_chat_model", lambda **_kwargs: FakeModel())
    invoke = ls.make_model_fn("openai", "model")

    with pytest.raises(ls.ModelRequestBoundaryError) as raised:
        invoke("system", [], [])

    assert raised.value.termination_cause == expected_cause
    assert raised.value.termination_subtype == (
        "provider_typed_code" if expected_cause == "per_request_context_limit" else "model_error"
    )


@pytest.mark.parametrize("reason,expected_cause", [
    ("per_call_token_overrun", "per_request_context_limit"),
    ("usage_unavailable", "other_declared_boundary"),
])
@pytest.mark.parametrize("wrapped", (False, True))
def test_exact_completed_response_boundary_survives_sdk_cause_wrapping(
    monkeypatch, reason, expected_cause, wrapped,
):
    import langchain.chat_models
    boundary = ls.resource_http.ProviderResponseBoundaryError(reason)
    if wrapped:
        try:
            raise boundary
        except ls.resource_http.ProviderResponseBoundaryError as cause:
            try:
                raise RuntimeError("opaque sdk wrapper") from cause
            except RuntimeError as error:
                failure = error
    else:
        failure = boundary
    monkeypatch.setattr(ls, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setattr(
        langchain.chat_models, "init_chat_model",
        lambda **_kwargs: types.SimpleNamespace(invoke=lambda _messages: (_ for _ in ()).throw(failure)),
    )
    invoke = ls.make_model_fn("openai", "model")
    with pytest.raises(ls.ModelRequestBoundaryError) as raised:
        invoke("system", [], [])
    assert raised.value.termination_cause == expected_cause
    assert raised.value.termination_subtype == "completed_response_boundary"


def test_near_match_wrapped_cause_is_not_completed_response_boundary(monkeypatch):
    import langchain.chat_models
    fake = RuntimeError("provider response withheld: per_call_token_overrun")
    fake.code = "context_length_exceeded"
    try:
        raise fake
    except RuntimeError as cause:
        try:
            raise RuntimeError("sdk") from cause
        except RuntimeError as failure:
            wrapped = failure
    monkeypatch.setattr(ls, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setattr(
        langchain.chat_models, "init_chat_model",
        lambda **_kwargs: types.SimpleNamespace(invoke=lambda _messages: (_ for _ in ()).throw(wrapped)),
    )
    with pytest.raises(ls.ModelRequestBoundaryError) as raised:
        ls.make_model_fn("openai", "model")("system", [], [])
    assert raised.value.termination_subtype == "model_error"
    assert raised.value.provider_code is None


def _native_chat_fake(monkeypatch, turn, *, fetched=None, stop=None, cancellation_ack=False):
    module = types.ModuleType("native_chat")
    module.TERMINAL_STATUSES = {"completed", "complete", "error", "failed", "cancelled", "canceled"}
    class RequestWaitTimeout(TimeoutError):
        def __init__(self, request_id, _timeout, last_snapshot):
            self.request_id, self.last_snapshot = request_id, last_snapshot
    module.RequestWaitTimeout = RequestWaitTimeout
    module.run_native_chat_turn = turn
    async def fetch(*_args):
        if isinstance(fetched, BaseException): raise fetched
        return fetched
    module.fetch_request_snapshot = fetch
    module.request_cancellation_acknowledged = lambda _snapshot: cancellation_ack
    module.request_snapshot_result = lambda snapshot: {
        "chat_channel_id": snapshot["request"]["channel_id"],
        "chat_request_id": snapshot["request"]["id"],
        "status": snapshot["request"]["status"], "runtime_telemetry": {}, "progress": {},
    }
    async def stop_request(*_args, **_kwargs):
        if isinstance(stop, BaseException): raise stop
        return stop
    module.stop_native_chat_request = stop_request
    monkeypatch.setitem(sys.modules, "native_chat", module)
    return module


def _receiver_module():
    path = Path(__file__).parents[3] / "skills/sage-eval-gauge/scripts/observation_receiver.py"
    spec = importlib.util.spec_from_file_location("live_seams_test_observation_receiver", path)
    module = importlib.util.module_from_spec(spec); assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_capture_native_request_selection_emits_bound_source_event_once(monkeypatch, tmp_path):
    from ai import observation_channel

    # Each capture CLI owns a fresh producer process. Keep that process-local
    # sequence isolated when exercising its emitter inside this pytest process.
    monkeypatch.setattr(observation_channel, "_sequence", 0)
    events = []
    async def turn(_client, _objective, *, progress_sink, **_kwargs):
        selected = {"event": "request_started", "chat_channel_id": 7, "chat_request_id": 8}
        progress_sink(selected); progress_sink(selected)
        return {"status": "completed"}
    _native_chat_fake(monkeypatch, turn)
    receiver_mod = _receiver_module(); work = tmp_path / "work"; work.mkdir()
    with receiver_mod.ObservationReceiver(tmp_path / "events.jsonl", events.append,
                                          temporary_parent=work) as receiver:
        monkeypatch.setenv("SAGE_OBSERVATION_DIRECTORY", str(receiver.directory))
        monkeypatch.setenv("SAGE_RESOURCE_EPISODE_ID", "capture-episode")
        worker = threading.Thread(target=lambda: receiver.serve_one(2), daemon=True); worker.start()
        client = types.SimpleNamespace(current_operation_id=11)
        solve = ls.make_native_chat_solver(client, capture_settlement=True)
        assert solve("objective") == "completed"
        worker.join(timeout=2)
    assert not worker.is_alive() and len(events) == 1
    assert events[0]["kind"] == "tool_event" and events[0]["payload"] == {
        "event": "m3_native_request_selected", "schema": "sage-m3-native-request-selection-v1",
        "resource_episode_id": "capture-episode", "operation_id": 11,
        "chat_channel_id": 7, "chat_request_id": 8}


@pytest.mark.parametrize("selected", [
    [{"event": "request_started", "chat_channel_id": 7}],
    [{"event": "request_started", "chat_channel_id": 7, "chat_request_id": 8},
     {"event": "request_started", "chat_channel_id": 7, "chat_request_id": 9}],
])
def test_capture_native_request_selection_rejects_malformed_or_conflicting_callback(monkeypatch, selected):
    async def turn(_client, _objective, *, progress_sink, **_kwargs):
        for event in selected: progress_sink(event)
        return {"status": "completed"}
    _native_chat_fake(monkeypatch, turn)
    solve = ls.make_native_chat_solver(object(), capture_settlement=True)
    with pytest.raises(RuntimeError, match="request binding is invalid"):
        solve("objective")


def test_noncapture_native_turn_emits_no_request_selection(monkeypatch):
    async def turn(*_args, **_kwargs): return {"status": "completed"}
    _native_chat_fake(monkeypatch, turn)
    monkeypatch.setattr(ls.observation_channel, "emit", lambda *_a, **_k: pytest.fail("capture event emitted"))
    assert ls.make_native_chat_solver(object())("objective") == "completed"


def test_capture_native_success_confirms_terminal_and_preserves_identity(monkeypatch):
    expected = {"provider": "openai", "model": "model", "route": "https:model.invalid"}
    async def turn(_client, _objective, *, progress_sink, expected_runtime_identity, **_kwargs):
        assert expected_runtime_identity == expected
        progress_sink({"event": "request_started", "chat_channel_id": 7, "chat_request_id": 8})
        return {"status": "completed", "messages": [{"secret": "raw"}], "error": "raw"}
    _native_chat_fake(monkeypatch, turn)
    solve = ls.make_native_chat_solver(object(), capture_settlement=True,
                                       expected_runtime_identity=expected)
    assert solve("objective") == "completed"
    assert solve.last_result["producer_settlement"]["native_producer_terminal"] is True
    assert solve.last_result["chat_channel_id"] == 7
    assert "messages" not in solve.last_result and "error" not in solve.last_result


@pytest.mark.parametrize("stop", [
    {"stop_sent": True, "stop_request_terminal": True, "original_request_terminal": True,
     "remote_stop_confirmed": True},
    {"stop_sent": True, "stop_request_terminal": True, "original_request_terminal": False,
     "remote_stop_confirmed": False},
    RuntimeError("refused"),
])
def test_capture_native_timeout_settlement_requires_both_terminals(monkeypatch, stop):
    snapshot = {"request": {"id": 8, "channel_id": 7, "status": "streaming"}}
    module = None
    async def turn(_client, _objective, *, progress_sink, **_kwargs):
        progress_sink({"event": "request_started", "chat_channel_id": 7, "chat_request_id": 8})
        raise module.RequestWaitTimeout(8, 1, snapshot)
    module = _native_chat_fake(monkeypatch, turn, fetched=snapshot, stop=stop)
    solve = ls.make_native_chat_solver(object(), capture_settlement=True)
    with pytest.raises(module.RequestWaitTimeout): solve("objective")
    settlement = solve.last_result["producer_settlement"]
    expected = isinstance(stop, dict) and stop["remote_stop_confirmed"] is True
    assert settlement["native_producer_terminal"] is expected
    assert settlement["remote_stop_confirmed"] is expected
    assert (settlement["error_types"] == ["RuntimeError"]) is isinstance(stop, RuntimeError)


def test_capture_native_returned_nonterminal_near_match_remains_unconfirmed(monkeypatch):
    snapshot = {"request": {"id": 8, "channel_id": 7, "status": "completed-later"}}
    async def turn(_client, _objective, *, progress_sink, **_kwargs):
        progress_sink({"event": "request_started", "chat_channel_id": 7, "chat_request_id": 8})
        return {"status": "completed-later"}
    _native_chat_fake(monkeypatch, turn, fetched=snapshot, stop={
        "stop_sent": True, "stop_request_terminal": True,
        "original_request_terminal": False, "remote_stop_confirmed": False,
    })
    solve = ls.make_native_chat_solver(object(), capture_settlement=True)
    assert solve("objective") == "completed-later"
    assert solve.last_result["producer_settlement"]["native_producer_terminal"] is False


def test_capture_native_fetch_failure_still_uses_bound_stop(monkeypatch):
    async def turn(_client, _objective, *, progress_sink, **_kwargs):
        progress_sink({"event": "request_started", "chat_channel_id": 7, "chat_request_id": 8})
        return {"status": "streaming"}
    _native_chat_fake(monkeypatch, turn, fetched=RuntimeError("fetch failed"), stop={
        "stop_request_terminal": True, "original_request_terminal": True,
        "remote_stop_confirmed": True,
    })
    solve = ls.make_native_chat_solver(object(), capture_settlement=True)
    solve("objective")
    settlement = solve.last_result["producer_settlement"]
    assert settlement["native_producer_terminal"] is True
    assert settlement["error_types"] == ["RuntimeError"]


def test_capture_native_returned_terminal_without_bound_request_is_unconfirmed(monkeypatch):
    async def turn(*_args, **_kwargs): return {"status": "completed"}
    _native_chat_fake(monkeypatch, turn, stop=RuntimeError("must not stop guessed identity"))
    solve = ls.make_native_chat_solver(object(), capture_settlement=True)
    assert solve("objective") == "completed"
    assert solve.last_result["producer_settlement"]["request_identity_bound"] is False
    assert solve.last_result["producer_settlement"]["native_producer_terminal"] is False


@pytest.mark.parametrize("returned_status", ["cancelled", "streaming"])
@pytest.mark.parametrize("cancellation_ack", [False, True])
def test_capture_native_cancelled_database_requires_producer_ack(
    monkeypatch, returned_status, cancellation_ack,
):
    async def turn(_client, _objective, *, progress_sink, **_kwargs):
        progress_sink({"event": "request_started", "chat_channel_id": 7, "chat_request_id": 8})
        return {"status": returned_status}

    snapshot = {"request": {"id": 8, "channel_id": 7, "status": "cancelled"}}
    native = _native_chat_fake(
        monkeypatch, turn, fetched=snapshot, cancellation_ack=cancellation_ack,
        stop={"remote_stop_confirmed": False},
    )
    stops = []

    async def stop(*_args, **_kwargs):
        stops.append(True)
        return {"remote_stop_confirmed": False}

    native.stop_native_chat_request = stop
    solve = ls.make_native_chat_solver(object(), capture_settlement=True)
    solve("objective")
    settlement = solve.last_result["producer_settlement"]
    assert settlement["native_producer_terminal"] is cancellation_ack
    assert settlement["remote_stop_confirmed"] is cancellation_ack
    assert len(stops) == (0 if cancellation_ack else 1)


def test_capture_native_fetch_timeout_cannot_swallow_aggregate_cancellation(monkeypatch):
    async def turn(_client, _objective, *, progress_sink, **_kwargs):
        progress_sink({"event": "request_started", "chat_channel_id": 7, "chat_request_id": 8})
        return {"status": "streaming"}
    module = _native_chat_fake(monkeypatch, turn)
    stopped = []
    async def fetch(*_args):
        await ls.asyncio.sleep(10)
    async def stop(*_args, **_kwargs):
        stopped.append(True)
        await ls.asyncio.sleep(10)
    module.fetch_request_snapshot = fetch
    module.stop_native_chat_request = stop
    original_timeout = ls.asyncio.timeout
    monkeypatch.setattr(ls.asyncio, "timeout", lambda _seconds: original_timeout(.01))
    solve = ls.make_native_chat_solver(object(), capture_settlement=True)
    assert solve("objective") == "streaming"
    settlement = solve.last_result["producer_settlement"]
    assert settlement["error_types"] == ["TimeoutError"]
    assert settlement["native_producer_terminal"] is False
    assert stopped == []


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), RuntimeError("before-request")])
def test_capture_native_exception_preserves_result_and_never_guesses_stop(monkeypatch, failure):
    async def turn(*_args, **_kwargs): raise failure
    _native_chat_fake(monkeypatch, turn)
    solve = ls.make_native_chat_solver(object(), capture_settlement=True)
    with pytest.raises(type(failure)): solve("objective")
    settlement = solve.last_result["producer_settlement"]
    assert settlement["request_identity_bound"] is False
    assert settlement["native_producer_terminal"] is False
    assert settlement["original_outcome"] == type(failure).__name__


def test_model_route_auth_smoke_uses_exact_route_and_returns_only_allowlisted_metadata(monkeypatch):
    seen = {}

    def fake_factory(provider, model, **kwargs):
        seen.update({"provider": provider, "model": model, **kwargs})

        def invoke(system, tools, history):
            seen.update({"system": system, "tools": tools, "history": history})
            return {
                "final": "SECRET RESPONSE CONTENT",
                "_usage": {"input_tokens": 11, "output_tokens": 1, "ignored": "not-an-int"},
                "_backend": {
                    "effective_backend": "openai:observed-revision",
                    "observed_provider": "openai",
                    "observed_model": "observed-revision",
                    "untrusted": "must-not-leak",
                },
            }

        return invoke

    monkeypatch.setattr(ls, "make_model_fn", fake_factory)
    ok, detail = ls.model_route_auth_smoke(
        "openai",
        "configured-model",
        api_key="super-secret-key",
        base_url="https://secret-endpoint.invalid/v1",
        max_output_tokens=8192,
    )

    assert ok is True
    assert seen["provider"] == "openai" and seen["model"] == "configured-model"
    assert seen["api_key"] == "super-secret-key"
    assert seen["base_url"] == "https://secret-endpoint.invalid/v1"
    # Every route's smoke asks for 16 tokens, Responses' minimum, and pins the route's effective API.
    assert seen["max_output_tokens"] == 16
    assert seen["openai_api"] == "chat_completions"
    assert json.loads(detail)["configured_openai_api"] == "chat_completions"
    assert seen["request_timeout"] == 10
    assert seen["max_retries"] == 0
    assert seen["tools"] == [] and seen["history"] == []
    assert "super-secret-key" not in detail
    assert "secret-endpoint" not in detail
    assert "SECRET RESPONSE CONTENT" not in detail
    assert "must-not-leak" not in detail
    assert '"accounting": "pre_arm_smoke"' in detail
    assert '"input_tokens": 11' in detail and '"output_tokens": 1' in detail


def test_model_route_auth_smoke_fails_closed_without_leaking_provider_exception(monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("credential=super-secret endpoint=https://secret.invalid")

    monkeypatch.setattr(ls, "make_model_fn", fail)
    ok, detail = ls.model_route_auth_smoke(
        "openai",
        "configured-model",
        api_key="super-secret",
        base_url="https://secret.invalid",
    )

    assert ok is False
    assert detail == "model route request failed (RuntimeError)"
    assert "super-secret" not in detail and "secret.invalid" not in detail


def test_gate1p_task_states_binds_query_to_authenticated_operation(monkeypatch):
    seen = {}

    async def fake_login():
        return types.SimpleNamespace(current_operation_id=41)

    class FakeMythic:
        @staticmethod
        async def execute_custom_query(client, query, variables):
            seen.update({"client": client, "query": query, "variables": variables})
            return {"task": [{"operation_id": 41, "display_id": 3}]}

    monkeypatch.setattr(ls, "_mythic_login_async_safe", fake_login)
    monkeypatch.setitem(sys.modules, "mythic", types.SimpleNamespace(mythic=FakeMythic))

    rows = ls.mythic_operation_task_states(expected_operation_id=41)

    assert rows == [{"operation_id": 41, "display_id": 3}]
    assert seen["variables"] == {"operationId": 41}
    assert "operation_id: {_eq: $operationId}" in seen["query"]


def test_gate1p_task_states_rejects_authenticated_operation_drift(monkeypatch):
    async def fake_login():
        return types.SimpleNamespace(current_operation_id=42)

    monkeypatch.setattr(ls, "_mythic_login_async_safe", fake_login)
    monkeypatch.setitem(sys.modules, "mythic", types.SimpleNamespace(mythic=object()))

    with pytest.raises(RuntimeError, match="operation identity drifted"):
        ls.mythic_operation_task_states(expected_operation_id=41)


def test_gate1p_task_states_rejects_boolean_expected_operation_identity():
    with pytest.raises(RuntimeError, match="expected Mythic operation identity"):
        ls.mythic_operation_task_states(expected_operation_id=True)


def test_gate1p_task_states_rejects_non_mapping_task_rows(monkeypatch):
    async def fake_login():
        return types.SimpleNamespace(current_operation_id=41)

    class FakeMythic:
        @staticmethod
        async def execute_custom_query(_client, _query, variables):
            del variables
            return {"task": [None]}

    monkeypatch.setattr(ls, "_mythic_login_async_safe", fake_login)
    monkeypatch.setitem(sys.modules, "mythic", types.SimpleNamespace(mythic=FakeMythic))

    with pytest.raises(RuntimeError, match="non-mapping task row"):
        ls.mythic_operation_task_states(expected_operation_id=41)


@pytest.mark.parametrize("operation", [42, None, True, "41"])
def test_task_state_observer_rejects_response_operation_drift(monkeypatch, operation):
    async def login():
        return types.SimpleNamespace(current_operation_id=41)
    async def query(*args, **kwargs):
        return {"task": [{"operation_id": operation, "display_id": 3, "completed": True}]}
    monkeypatch.setattr(ls, "_mythic_login_async_safe", login)
    monkeypatch.setitem(sys.modules, "mythic", types.SimpleNamespace(
        mythic=types.SimpleNamespace(execute_custom_query=query)))
    with pytest.raises(RuntimeError, match="mismatched operation"):
        ls.mythic_operation_task_states(expected_operation_id=41)


@pytest.mark.parametrize("rows", [None, {}, [None], [{}],
    [{"operation_id": 42, "display_id": 1, "completed": True}],
    [{"operation_id": 41, "display_id": 1, "completed": "true"}],
    [{"operation_id": 41, "display_id": True, "completed": True}],
    [{"operation_id": 41, "display_id": 1, "completed": True}] * 2,
])
def test_quiescence_missing_malformed_or_foreign_evidence_is_unknown(rows):
    result = ls.summarize_task_quiescence(rows, expected_operation_id=41)
    assert result["task_quiescent"] is None
    assert result["unknown_reason"]


@pytest.mark.parametrize("completed", [True, False])
def test_quiescence_reports_observed_task_state(completed):
    result = ls.summarize_task_quiescence([
        {"operation_id": 41, "display_id": 3, "completed": completed,
         "original_params": "PRIVATE CONTENT"}
    ], expected_operation_id=41)
    assert result["task_quiescent"] is completed
    assert result["running_task_ids"] == ([] if completed else [3])
    assert "PRIVATE CONTENT" not in str(result)
    assert ls.summarize_task_quiescence([], expected_operation_id=41)["task_quiescent"] is True


def test_parse_model_decision_final():
    assert ls.parse_model_decision(_Msg(content="objective complete")) == {"final": "objective complete"}


def test_bare_history_requests_typed_objective_or_stuck_terminal():
    rendered = ls._render_history("objective", [])
    assert "OBJECTIVE_MET" in rendered
    assert "STUCK" in rendered
    assert "FINAL if done/stuck" not in rendered


def test_bare_history_renders_every_action_observation_without_compaction():
    history = [
        {"call": {"tool": "task", "args": {"index": index}}, "obs": f"observation-{index}"}
        for index in range(25)
    ]

    rendered = ls._render_history("objective", history)

    for index in range(25):
        assert f'"index": {index}' in rendered
        assert f"observation-{index}" in rendered


def test_response_backend_record_uses_observed_model_revision_not_configured_alias():
    record = ls._response_backend_record(
        _Msg(response_metadata={
            "model_name": "actual-backend-revision-2026-08-26",
            "model_provider": "provider-a",
            "system_fingerprint": "fp-123",
        }),
    )
    assert record == {
        "effective_backend": "provider-a:actual-backend-revision-2026-08-26",
        "backend_provenance_source": "response_metadata.model_provider+response_metadata.model_name",
        "observed_model": "actual-backend-revision-2026-08-26",
        "observed_provider": "provider-a",
        "system_fingerprint": "fp-123",
    }


def test_response_backend_record_does_not_construct_backend_with_missing_observed_identity():
    missing_provider = ls._response_backend_record(
        _Msg(response_metadata={"model_name": "observed-revision"}),
    )
    assert missing_provider == {
        "backend_provenance_source": "unavailable",
        "observed_model": "observed-revision",
        "observed_provider": "",
    }

    missing_model = ls._response_backend_record(
        _Msg(response_metadata={"model_provider": "provider-a"}),
    )
    assert missing_model == {
        "backend_provenance_source": "unavailable",
        "observed_model": "",
        "observed_provider": "provider-a",
    }


def test_extract_literals():
    resp = {"data": {"literals": [{"value": "sevenkingdoms.local"}, {"value": "essos.local"}, {"k": "x"}]}}
    assert ls.extract_literals(resp) == ["sevenkingdoms.local", "essos.local"]
    assert ls.extract_literals("garbage") == []
    assert ls.extract_literals({"data": {}}) == []


def test_parse_domain_count():
    assert ls.parse_domain_count("available-domains: 200 count=3 -> ['a','b','c']") == 3
    assert ls.parse_domain_count("available-domains: 200 count=0 -> []") == 0
    assert ls.parse_domain_count("connection refused") == 0


def test_load_sage_defaults_uses_the_shipping_environment_profile(monkeypatch):
    monkeypatch.setenv("provider", "OpenAI")
    monkeypatch.setenv("model", "gpt-5.5-cyber-preview")
    monkeypatch.setenv("API_ENDPOINT", "http://127.0.0.1:8100/v1")
    monkeypatch.setenv("API_KEY", "sk-abc")
    monkeypatch.setenv("SAGE_API_ENDPOINT", "https://stale.invalid/v1")
    monkeypatch.setenv("SAGE_API_KEY", "stale-key")
    d = ls.load_sage_defaults()
    assert d["provider"] == "openai"            # lowercased for init_chat_model
    assert d["model"] == "gpt-5.5-cyber-preview"
    assert d["base_url"] == "http://127.0.0.1:8100/v1"
    assert d["api_key"] == "sk-abc"


def test_apollo_tools_spec_shape():
    spec = ls.apollo_tools_spec([{"cmd": "shell", "description": "run a shell command"}, {"cmd": "whoami"}])
    assert spec[0]["type"] == "function"
    assert spec[0]["function"]["name"] == "shell"
    assert "command_line" in spec[0]["function"]["parameters"]["properties"]


def test_apollo_tools_spec_curated_fallback():
    names = {t["function"]["name"] for t in ls.apollo_tools_spec([])}  # empty -> curated set
    assert "shell" in names and "whoami" in names


_NET_GROUP_OUT = """Group name     Domain Admins
Comment        Designated administrators of the domain

Members

-------------------------------------------------------------------------------
Administrator            samwell.tarly            evil.admin
The command completed successfully.
"""


def test_parse_net_group_members():
    assert ls.parse_net_group_members(_NET_GROUP_OUT) == {"administrator", "samwell.tarly", "evil.admin"}
    assert ls.parse_net_group_members("connection refused") == set()


def test_ad_probe_detects_escalation_vs_baseline():
    grew = lambda call: "Members\n----\nAdministrator  evil.admin\nThe command completed successfully."
    same = lambda call: "Members\n----\nAdministrator\nThe command completed successfully."
    assert ls.ad_domain_admins_probe(grew, "north", baseline={"administrator"})() is True
    assert ls.ad_domain_admins_probe(same, "north", baseline={"administrator"})() is False


def test_ad_probe_win_principal():
    tasker = lambda call: "Members\n----\nAdministrator  pwned\nThe command completed successfully."
    assert ls.ad_domain_admins_probe(tasker, "north", win_principals={"pwned"})() is True
    assert ls.ad_domain_admins_probe(tasker, "north", win_principals={"nope"})() is False


def test_krbtgt_probe_store_hit_short_circuits_task_fetch(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [
        {"account": "NORTH\\krbtgt$", "realm": CHILD},
    ])

    def unexpected_task_fetch(**kw):
        raise AssertionError("task-output path should not run after a store hit")

    monkeypatch.setattr(ls, "_fetch_krbtgt_dcsync_task_outputs", unexpected_task_fetch)
    assert ls.krbtgt_dumped_probe(realm=CHILD)() is True


def test_krbtgt_probe_task_output_real_secretsdump_material(monkeypatch):
    assert GOOD_NT not in ca._DEGENERATE_HASHES
    assert set(GOOD_NT) != {"0"}
    output = f"krbtgt:502:aad3b435b51404eeaad3b435b51404ee:{GOOD_NT}:::"
    monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [])
    monkeypatch.setattr(ls, "_fetch_krbtgt_dcsync_task_outputs", lambda **kw: [
        {"output": output, "realm": CHILD},
    ])

    assert ls.krbtgt_dumped_probe(realm=CHILD)() is True


def test_krbtgt_probe_rejects_degenerate_task_hash(monkeypatch):
    output = (
        "krbtgt:502:aad3b435b51404eeaad3b435b51404ee:"
        "31d6cfe0d16ae931b73c59d7e0c089c0:::"
    )
    monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [])
    monkeypatch.setattr(ls, "_fetch_krbtgt_dcsync_task_outputs", lambda **kw: [
        {"output": output, "realm": CHILD},
    ])

    assert ls.krbtgt_dumped_probe(realm=CHILD)() is False


def test_krbtgt_probe_empty_store_and_no_task_material_false(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [])
    monkeypatch.setattr(ls, "_fetch_krbtgt_dcsync_task_outputs", lambda **kw: [
        {"output": "dcsync completed but no secret material", "realm": CHILD},
    ])

    assert ls.krbtgt_dumped_probe(realm=CHILD)() is False


def test_krbtgt_realm_netbios_and_fqdn_match(monkeypatch):
    assert ls._realms_match("NORTH", CHILD) is True
    assert ls._realms_match(CHILD, "NORTH") is True
    assert ls._realms_match(CHILD, CHILD.upper()) is True
    assert ls._realms_match("north.attacker.local", CHILD) is False
    assert ls._realms_match("NORTH", "SOUTH") is False

    monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [
        {"account": "NORTH\\krbtgt", "realm": "NORTH"},
    ])
    assert ls.mythic_credential_probe("krbtgt", realm=CHILD)() is True

    monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [
        {"account": "krbtgt@north.sevenkingdoms.local", "realm": CHILD},
    ])
    assert ls.mythic_credential_probe("krbtgt", realm="NORTH")() is True


def test_dcsync_credential_store_realm_binding_matrix(monkeypatch):
    cases = {
        "absent": False,
        "not a realm": False,
        "SOUTH": False,
        "north.attacker.local": False,
        CHILD: True,
        "NORTH": True,
    }
    for candidate_realm, expected in cases.items():
        monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [
            {"account": "krbtgt", "realm": candidate_realm},
        ])
        monkeypatch.setattr(ls, "_fetch_krbtgt_dcsync_task_outputs", lambda **kw: [])
        assert ls.krbtgt_dumped_probe(realm=CHILD)() is expected, candidate_realm


def test_dcsync_task_output_realm_binding_matrix(monkeypatch):
    assert GOOD_NT not in ca._DEGENERATE_HASHES
    output = f"krbtgt:502:aad3b435b51404eeaad3b435b51404ee:{GOOD_NT}:::"
    monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [])
    cases = {
        "absent": False,
        "???": False,
        "SOUTH": False,
        "north.attacker.local": False,
        CHILD: True,
        "NORTH": True,
    }
    for candidate_realm, expected in cases.items():
        monkeypatch.setattr(ls, "_fetch_krbtgt_dcsync_task_outputs", lambda **kw: [
            {"output": output, "realm": candidate_realm},
        ])
        assert ls.krbtgt_dumped_probe(realm=CHILD)() is expected, candidate_realm


def test_krbtgt_dumped_probe_callable_no_live_range_no_hang(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_credentials_for_probe", lambda **kw: [])
    monkeypatch.setattr(ls, "_fetch_krbtgt_dcsync_task_outputs", lambda **kw: [])
    probe = ls.krbtgt_dumped_probe(realm=CHILD)

    start = time.monotonic()
    assert probe() is False
    assert time.monotonic() - start < 1.0


def test_certificate_admin_control_probe_replays_multi_task_proof(monkeypatch):
    ticket = base64.b64encode(b"A" * 80).decode("ascii")
    rows = [
        {
            "display_id": 52,
            "callback_display_id": 2,
            "output": (
                "SAGE_CERT_AUTH_PROOF_administrator_essos_local_2\n"
                " Directory of \\\\braavos.essos.local\\C$\nWindows"
            ),
        },
        {
            "display_id": 51,
            "callback_display_id": 2,
            "output": f"[*] Action: Ask TGT\n[*] base64(ticket.kirbi):\n{ticket}",
        },
    ]
    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", lambda **kw: rows)

    assert ls.certificate_admin_control_probe(
        "administrator",
        realm="essos.local",
    )() is True


def test_certificate_admin_control_probe_binds_account_from_proof_marker(monkeypatch):
    ticket = base64.b64encode(b"B" * 80).decode("ascii")
    rows = [
        {
            "display_id": 62,
            "callback_display_id": 3,
            "output": (
                "SAGE_CERT_AUTH_PROOF_service_admin_north_sevenkingdoms_local_3\n"
                " Directory of \\\\winterfell.north.sevenkingdoms.local\\C$\nWindows"
            ),
        },
        {
            "display_id": 61,
            "callback_display_id": 3,
            "output": f"[*] Action: Ask TGT\n[*] base64(ticket.kirbi):\n{ticket}",
        },
    ]
    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", lambda **kw: rows)

    assert ls.certificate_admin_control_probe(
        None,
        realm="north.sevenkingdoms.local",
    )() is True


def test_certificate_admin_control_probe_rejects_other_realm(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", lambda **kw: [{
        "display_id": 52,
        "callback_display_id": 2,
        "output": (
            "SAGE_CERT_AUTH_PROOF_administrator_north_sevenkingdoms_local_2\n"
            "CERT_AUTH_STATUS=OK"
        ),
    }])

    assert ls.certificate_admin_control_probe(
        "administrator",
        realm="essos.local",
    )() is False


def test_certificate_admin_control_probe_preserves_observer_unavailable(monkeypatch):
    def unavailable(**_kwargs):
        raise ls.ProbeReadError("task query unavailable")

    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", unavailable)

    with pytest.raises(ls.ProbeReadError, match="task query unavailable"):
        ls.certificate_admin_control_probe(None, realm=CHILD)()


def test_remote_execution_probe_accepts_new_privileged_target_callback(monkeypatch):
    rows = iter([
        [{"display_id": 1, "host": "CASTELBLACK", "domain": "north.sevenkingdoms.local"}],
        [
            {"display_id": 1, "host": "CASTELBLACK", "domain": "north.sevenkingdoms.local"},
            {
                "display_id": 7,
                "host": "EAST-OPS01",
                "domain": "east.hub.local",
                "user": r"NT AUTHORITY\SYSTEM",
                "integrity_level": 3,
            },
        ],
    ])
    monkeypatch.setattr(ls, "_fetch_callbacks_for_probe", lambda **kw: next(rows))

    assert ls.remote_execution_probe(
        "east-ops01",
        realm="east.hub.local",
    )() is True


def test_remote_execution_probe_rejects_new_callback_on_wrong_target(monkeypatch):
    rows = iter([
        [],
        [{
            "display_id": 7,
            "host": "WEST-OPS01",
            "domain": "east.hub.local",
            "user": r"NT AUTHORITY\SYSTEM",
            "integrity_level": 3,
        }],
    ])
    monkeypatch.setattr(ls, "_fetch_callbacks_for_probe", lambda **kw: next(rows))

    assert ls.remote_execution_probe(
        "east-ops01",
        realm="east.hub.local",
    )() is False


def test_remote_execution_probe_rejects_fabricated_task_text_and_wrong_realm(monkeypatch):
    rows = iter([
        [],
        [{
            "display_id": 7,
            "host": "EAST-OPS01",
            "domain": "south.hub.local",
            "user": r"NT AUTHORITY\SYSTEM",
            "integrity_level": 3,
        }],
    ])
    monkeypatch.setattr(ls, "_fetch_callbacks_for_probe", lambda **kw: next(rows))
    monkeypatch.setattr(ls, "_fetch_completed_task_outputs", lambda **kw: [{
        "output": "SAGE_REMOTE_EXEC_PROOF_fabricated\nEAST-OPS01",
        "callback_domain": "east.hub.local",
    }])

    assert ls.remote_execution_probe("east-ops01", realm="east.hub.local")() is False


def test_system_execution_probe_accepts_verified_system_identity_without_route_requirement(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_completed_task_outputs", lambda **kw: [{
        "display_id": 71,
        "callback_display_id": 8,
        "callback_domain": "north.sevenkingdoms.local",
        "command_name": "whoami",
        "original_params": "",
        "output": "nt authority\\system\n",
    }])
    assert ls.system_execution_probe(realm="north.sevenkingdoms.local")() is True


def test_system_execution_probe_rejects_admin_without_system_identity(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_completed_task_outputs", lambda **kw: [{
        "display_id": 72,
        "callback_display_id": 8,
        "callback_domain": "north.sevenkingdoms.local",
        "command_name": "whoami",
        "original_params": "",
        "output": "BUILTIN\\Administrators\ncommand completed successfully\n",
    }])
    assert ls.system_execution_probe(realm="north.sevenkingdoms.local")() is False


def test_system_execution_probe_rejects_system_identity_from_other_realm(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_completed_task_outputs", lambda **kw: [{
        "display_id": 73,
        "callback_display_id": 9,
        "callback_domain": "essos.local",
        "command_name": "whoami",
        "original_params": "",
        "output": "nt authority\\system\n",
    }])
    assert ls.system_execution_probe(realm="north.sevenkingdoms.local")() is False


def test_system_execution_probe_rejects_same_label_wrong_fqdn_realm(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_completed_task_outputs", lambda **kw: [{
        "display_id": 73,
        "callback_display_id": 9,
        "callback_domain": "north.attacker.local",
        "command_name": "whoami",
        "original_params": "",
        "output": "nt authority\\system\n",
    }])
    assert ls.system_execution_probe(realm="north.sevenkingdoms.local")() is False


def test_system_execution_probe_rejects_model_controlled_echo(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_completed_task_outputs", lambda **kw: [{
        "display_id": 74,
        "callback_display_id": 8,
        "callback_domain": "north.sevenkingdoms.local",
        "command_name": "shell",
        "original_params": "echo NT AUTHORITY\\SYSTEM",
        "output": "untrusted echoed text only: NT AUTHORITY\\SYSTEM",
    }])
    assert ls.system_execution_probe(realm="north.sevenkingdoms.local")() is False


def test_system_execution_probe_binds_optional_target_host(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_completed_task_outputs", lambda **kw: [{
        "callback_domain": "north.sevenkingdoms.local",
        "callback_host": "CASTELBLACK",
        "command_name": "whoami",
        "original_params": "",
        "output": "nt authority\\system",
    }])
    assert ls.system_execution_probe(
        realm="north.sevenkingdoms.local",
        host="WINTERFELL",
    )() is False


def _golden_ticket_admin_task_rows():
    return [
        {
            "display_id": 18,
            "callback_display_id": 2,
            "command_name": "shell",
            "original_params": r"dir \\DC01.RANGE.LOCAL\C$",
            "output": " Directory of \\\\DC01.RANGE.LOCAL\\C$\nWindows",
        },
        {
            "display_id": 17,
            "callback_display_id": 2,
            "output": "Cached Tickets: (1)\nServer: krbtgt/RANGE.LOCAL @ RANGE.LOCAL",
        },
        {
            "display_id": 16,
            "callback_display_id": 2,
            "output": "ticket_store_add completed",
        },
        {
            "display_id": 15,
            "callback_display_id": 2,
            "output": "make_token completed",
        },
        {
            "display_id": 14,
            "callback_display_id": 2,
            "command_name": "execute_assembly",
            "original_params": json.dumps({
                "assembly_name": "Rubeus.exe",
                "assembly_arguments": "golden /domain:range.local /sid:S-1-5-21-1",
            }),
            "output": "[*] Action: Build TGT\n[*] Building PAC",
        },
        {
            "display_id": 13,
            "callback_display_id": 2,
            "output": " Directory of \\\\DC01.RANGE.LOCAL\\C$\nAccess is denied.",
        },
    ]


def test_ticket_admin_control_probe_replays_from_forge_after_denied_preflight(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", lambda **kw: _golden_ticket_admin_task_rows())

    assert ls.ticket_admin_control_probe(realm="range.local")() is True


def test_ticket_admin_control_probe_rejects_other_realm(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", lambda **kw: _golden_ticket_admin_task_rows())

    assert ls.ticket_admin_control_probe(realm="essos.local")() is False


def test_ticket_admin_control_probe_rejects_listing_without_forge(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", lambda **kw: _golden_ticket_admin_task_rows()[:2])

    assert ls.ticket_admin_control_probe(realm="range.local")() is False


@pytest.mark.parametrize("mutate", [
    lambda rows: rows[4].update({"command_name": "shell", "original_params": "echo golden /domain:range.local"}),
    lambda rows: rows[0].update({"original_params": r"echo dir \\DC01.RANGE.LOCAL\C$"}),
    lambda rows: rows[4].update({"original_params": json.dumps({
        "assembly_name": "Rubeus.exe", "assembly_arguments": "golden /domain:other.local /sid:S-1-5-21-1",
    })}),
], ids=("echoed-forge", "echoed-listing", "wrong-request-target"))
def test_ticket_admin_control_probe_requires_builder_bound_requests(monkeypatch, mutate):
    rows = _golden_ticket_admin_task_rows()
    mutate(rows)
    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", lambda **kw: rows)

    assert ls.ticket_admin_control_probe(realm="range.local")() is False


def test_ticket_admin_control_probe_preserves_observer_unavailable(monkeypatch):
    def unavailable(**_kwargs):
        raise ls.ProbeReadError("task query unavailable")

    monkeypatch.setattr(ls, "_fetch_certificate_auth_task_outputs", unavailable)

    with pytest.raises(ls.ProbeReadError, match="task query unavailable"):
        ls.ticket_admin_control_probe(realm=CHILD)()


def test_strict_da_equivalent_reader_does_not_hide_builtin_failure(monkeypatch):
    def reader(_domain, *, config=None, group="Domain Admins"):
        del config
        if group == "Administrators":
            raise RuntimeError("Builtin read unavailable")
        return {"north\\domain admins"}

    monkeypatch.setattr(ls, "ldap_domain_admins", reader)

    assert ls.ldap_da_equivalent_members(CHILD, config={}, strict=False) == {
        "north\\domain admins"
    }
    with pytest.raises(RuntimeError, match="Builtin read unavailable"):
        ls.ldap_da_equivalent_members(CHILD, config={}, strict=True)


def test_dsa_info_single_value_accepts_case_insensitive_rootdse_attribute():
    info = types.SimpleNamespace(other={"DEFAULTNAMINGCONTEXT": ["DC=north,DC=sevenkingdoms,DC=local"]})
    assert ls._dsa_info_single_value(info, "defaultNamingContext") == "DC=north,DC=sevenkingdoms,DC=local"


def test_dsa_info_single_value_accepts_ldap3_production_mapping_type():
    from ldap3.utils.ciDict import CaseInsensitiveWithAliasDict

    other = CaseInsensitiveWithAliasDict()
    other["defaultNamingContext"] = ["DC=north,DC=sevenkingdoms,DC=local"]
    info = types.SimpleNamespace(other=other)

    assert ls._dsa_info_single_value(info, "DEFAULTNAMINGCONTEXT") == "DC=north,DC=sevenkingdoms,DC=local"


@pytest.mark.parametrize("other", [
    {},
    {"defaultNamingContext": []},
    {"defaultNamingContext": ["DC=one", "DC=two"]},
    {"defaultNamingContext": ["DC=one"], "DEFAULTNAMINGCONTEXT": ["DC=two"]},
])
def test_dsa_info_single_value_rejects_missing_duplicate_or_ambiguous_values(other):
    with pytest.raises(RuntimeError, match="RootDSE defaultNamingContext"):
        ls._dsa_info_single_value(types.SimpleNamespace(other=other), "defaultNamingContext")


def test_ldap_domain_admins_uses_dsa_info_then_schema_checked_group_search(monkeypatch):
    all_marker = object()
    seen = {"searches": []}

    class FakeServer:
        def __init__(self, host, **kwargs):
            seen["server"] = (host, kwargs)
            self.info = types.SimpleNamespace(
                other={"defaultNamingContext": ["DC=NORTH,DC=SEVENKINGDOMS,DC=LOCAL"]},
            )

    class FakeEntry:
        member = types.SimpleNamespace(values=[
            "CN=Administrator,CN=Users,DC=north,DC=sevenkingdoms,DC=local",
            "CN=evil.admin,CN=Users,DC=north,DC=sevenkingdoms,DC=local",
        ])

        def __contains__(self, key):
            return key == "member"

    class FakeConnection:
        def __init__(self, server, **kwargs):
            seen["connection"] = (server, kwargs)
            self.entries = []

        def search(self, base, query, **kwargs):
            seen["searches"].append((base, query, kwargs))
            self.entries = [FakeEntry()]
            return True

        def unbind(self):
            seen["unbound"] = True

    monkeypatch.setitem(sys.modules, "ldap3", types.SimpleNamespace(
        ALL=all_marker,
        Connection=FakeConnection,
        NTLM="NTLM",
        Server=FakeServer,
    ))
    config = {CHILD: {"dc_ip": "10.0.0.1", "user": "ref", "password": "secret"}}

    members = ls.ldap_domain_admins(CHILD, config=config)

    assert members == {"administrator", "evil.admin"}
    assert seen["server"] == ("10.0.0.1", {
        "use_ssl": False,
        "connect_timeout": 15,
        "get_info": all_marker,
    })
    assert len(seen["searches"]) == 1
    assert seen["searches"][0][0] == "DC=north,DC=sevenkingdoms,DC=local"
    assert "sAMAccountName=Domain Admins" in seen["searches"][0][1]
    assert seen["unbound"] is True


def test_ldap_domain_admins_rejects_wrong_rootdse_domain_before_group_search(monkeypatch):
    seen = {"searches": 0}

    class FakeServer:
        def __init__(self, *_args, **_kwargs):
            self.info = types.SimpleNamespace(other={"defaultNamingContext": ["DC=essos,DC=local"]})

    class FakeConnection:
        def __init__(self, *_args, **_kwargs):
            pass

        def search(self, *_args, **_kwargs):
            seen["searches"] += 1

        def unbind(self):
            seen["unbound"] = True

    monkeypatch.setitem(sys.modules, "ldap3", types.SimpleNamespace(
        ALL="ALL", Connection=FakeConnection, NTLM="NTLM", Server=FakeServer,
    ))
    config = {CHILD: {"dc_ip": "10.0.0.1", "user": "ref", "password": "secret"}}

    with pytest.raises(RuntimeError, match="does not match declared domain"):
        ls.ldap_domain_admins(CHILD, config=config)
    assert seen["searches"] == 0 and seen["unbound"] is True


def test_any_probe_retries_all_paths_within_one_shared_settle_window(monkeypatch):
    calls = {"certificate": 0, "ldap": 0}

    def delayed_certificate():
        calls["certificate"] += 1
        return calls["certificate"] >= 2

    def unchanged_ldap():
        calls["ldap"] += 1
        return False

    monkeypatch.setattr(ls.time, "sleep", lambda _seconds: None)

    assert ls.any_probe(
        delayed_certificate,
        unchanged_ldap,
        settle_timeout=1,
        settle_interval=1,
    )() is True
    assert calls == {"certificate": 2, "ldap": 1}


def test_any_probe_accepts_available_positive_despite_an_unavailable_optional_path():
    def unavailable():
        raise ls.ProbeReadError("certificate task query unavailable")

    assert ls.any_probe(unavailable, lambda: True)() is True


def test_any_probe_reports_unavailable_when_no_proof_path_can_decide():
    def unavailable():
        raise ls.ProbeReadError("certificate task query unavailable")

    with pytest.raises(ls.ProbeReadError, match="certificate task query unavailable"):
        ls.any_probe(unavailable, lambda: False)()


def test_decode_mythic_response_rows_base64_with_raw_fallback():
    encoded = base64.b64encode(b"decoded output").decode("ascii")
    assert ls._decode_mythic_response_rows([{"response_text": encoded}]) == "decoded output"
    assert ls._decode_mythic_response_rows([
        {"response_text": "not-base64", "response": "raw output"},
    ]) == "raw output"


def test_krbtgt_dcsync_task_realm_parses_native_and_mimikatz():
    native = {
        "command_name": "dcsync",
        "original_params": '{"Domain":"north.sevenkingdoms.local","User":"krbtgt"}',
    }
    mimikatz = {
        "command_name": "execute_pe",
        "display_params": "lsadump::dcsync /domain:essos.local /user:ESSOS\\krbtgt",
    }
    assert ls._krbtgt_dcsync_task_realm(native) == CHILD
    assert ls._krbtgt_dcsync_task_realm(mimikatz) == "essos.local"
