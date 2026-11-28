"""Evaluation tooling on the OpenAI-adapter family: labels, the effective API, check keys and docs.

The Trust Walker matrix path must accept every OpenAI-adapter provider label (OpenAI, LiteLLM Gateway, Custom)
through the runtime's own owner, pin and record the OpenAI API each route sends, and create the focused checks'
API keys in the current Mythic operation.

Provider bodies come from ``fixtures/eval_provider_family/recorded_bodies.json`` (real, redacted; provenance inside)
and go through the real ``ChatOpenAI`` parsers over an ``httpx.MockTransport``. Mythic's ``createAPIToken`` runs on
Mythic's recorded action signature with graphql-core. Inputs that no recording holds are labelled synthetic.
"""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx
import langchain.chat_models
import pytest

from ai import provider_retry
from ai.hillclimb import live_seams
from ai.hillclimb import trust_walker_pilot as pair
from ai.langgraph import policy as policy_module

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).parent / "fixtures"
BODIES = {row["id"]: row for row in json.loads(
    (FIXTURES / "eval_provider_family" / "recorded_bodies.json").read_text())["rows"]}
GATEWAY = "https://gateway.invalid/v1"
OPENAI = "https://api.openai.com/v1"
SONNET = "bedrock-claude-4-6-sonnet"
FAMILY = ("openai", "litellm", "openai_compatible", " LiteLLM ")
NOT_FAMILY = ("anthropic", "bedrock", "ollama", "openai-compatible")


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


smoke = _load("epf_matrix_route_smoke", "skills/sage-eval-gauge/scripts/matrix_route_smoke.py")
pilot_cli = smoke.pilot
cohort = _load("epf_matrix_cohort", "skills/sage-eval-gauge/scripts/run_matrix_cohort.py")
SCRIPTS = "skills/sage-focused-capability-tests/scripts/"
model_switch = _load("epf_check_model_switch", SCRIPTS + "check_model_switch.py")
bloodhound_status = _load("epf_check_bloodhound_quiet_status", SCRIPTS + "check_bloodhound_quiet_status.py")
acp_connection = _load("epf_check_acp_connection", SCRIPTS + "check_acp_connection.py")
mcp_phoenix = _load("epf_check_mcp_client_phoenix", SCRIPTS + "check_mcp_client_phoenix.py")


def _body(name: str) -> dict:
    return copy.deepcopy(BODIES[name]["body"])


@pytest.fixture
def offline(monkeypatch):
    for name in ("SAGE_EVAL_TEMPERATURE", "OPENAI_API_BASE", "OPENAI_BASE_URL", "LANGSMITH_GATEWAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(live_seams, "configure_sage_ssl_cert_file", lambda: "")
    monkeypatch.setattr(live_seams.resource_budget, "configured_ledger", lambda: None)


@pytest.fixture
def provider(monkeypatch, offline):
    """A real ChatOpenAI client whose HTTP goes to a queue of recorded bodies; returns the captured requests."""
    queue: list[dict] = []
    seen: list[dict] = []

    def respond(request):
        seen.append({"path": request.url.path, "body": json.loads(request.content)})
        return httpx.Response(200, json=queue.pop(0))

    client = httpx.Client(transport=httpx.MockTransport(respond))
    original = langchain.chat_models.init_chat_model
    monkeypatch.setattr(langchain.chat_models, "init_chat_model",
                        lambda **kwargs: original(**{"http_client": client, **kwargs}))
    yield SimpleNamespace(queue=queue, seen=seen)
    client.close()


def _capture_init(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(langchain.chat_models, "init_chat_model", lambda **kwargs: calls.append(kwargs) or object())
    return calls


# --- A1: the whole family is accepted through the owner; other providers keep their refusals ---------------------

@pytest.mark.parametrize("label", FAMILY)
def test_raw_factory_accepts_the_family_with_effort_retry_and_metering(monkeypatch, offline, label):
    calls = _capture_init(monkeypatch)
    state = provider_retry.RetryState(provider_retry.parse_policy("transient-v1"))
    live_seams.make_model_fn(label, SONNET, api_key="k", base_url=GATEWAY, reasoning_effort="low",
                             max_retries=0, retry_state=state)
    monkeypatch.setattr(live_seams.resource_budget, "configured_ledger", lambda: object())
    live_seams.make_model_fn(label, SONNET, api_key="k", base_url=GATEWAY, max_retries=0, retry_state=state)
    for kwargs in calls:
        assert kwargs["model_provider"] == "openai"
        assert kwargs["use_responses_api"] is False
        assert isinstance(kwargs["http_client"]._transport, provider_retry.RetryingHTTPTransport)
    assert calls[0]["reasoning_effort"] == "low"
    assert isinstance(calls[1]["http_client"]._transport.transport, live_seams.resource_http.MeteredHTTPTransport)


@pytest.mark.parametrize("label", NOT_FAMILY)
def test_raw_factory_keeps_refusing_providers_outside_the_family(monkeypatch, offline, label):
    monkeypatch.setattr(langchain.chat_models, "init_chat_model", lambda **_: pytest.fail("model initialized"))
    state = provider_retry.RetryState(provider_retry.parse_policy("transient-v1"))
    with pytest.raises(ValueError, match="reasoning_effort"):
        live_seams.make_model_fn(label, "m", base_url=GATEWAY, reasoning_effort="low")
    with pytest.raises(ValueError, match="provider retry"):
        live_seams.make_model_fn(label, "m", base_url=GATEWAY, max_retries=0, retry_state=state)
    monkeypatch.setattr(live_seams.resource_budget, "configured_ledger", lambda: object())
    with pytest.raises(live_seams.resource_http.ResourceHTTPError):
        live_seams.make_model_fn(label, "m", base_url=GATEWAY, max_retries=0)


def test_litellm_raw_arm_retries_through_the_real_sdk(monkeypatch, offline):
    requests = []

    def respond(request):
        requests.append(request.url.path)
        if len(requests) == 1:
            return httpx.Response(429, headers={"retry-after": "0.01"}, json={"error": {"code": "rate_limit_exceeded"}})
        return httpx.Response(200, json=_body("gateway_chat_tool_call"))

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *args, **kwargs: httpx.MockTransport(respond))
    state = provider_retry.RetryState(provider_retry.parse_policy("transient-v1"))
    model = live_seams.make_model_fn("litellm", SONNET, api_key="k", base_url=GATEWAY, max_retries=0,
                                     retry_state=state)
    decision = model("system", [], [])
    assert decision["tool"] == "list_callbacks"
    assert decision["_backend"]["observed_provider"] == "openai"
    assert requests == ["/v1/chat/completions", "/v1/chat/completions"]


def _matrix(label: str, endpoint: str = GATEWAY, model: str = SONNET) -> pair.MatrixContract:
    return pair.MatrixContract(schema=pair.MATRIX_SCHEMA, routes=(
        pair.MatrixRoute(route_id="route", provider=label, model=model, api_endpoint=endpoint),))


def _pair_contract(label: str, **extra) -> pair.MatrixPairContract:
    return pair.MatrixPairContract.for_route(
        _matrix(label), "route", start_case="samwell-castelblack", wall_seconds=3600,
        provider_retry_policy=provider_retry.parse_policy("transient-v1").to_record(),
        raw_reasoning_effort="low", sage_reasoning_effort="low", **extra)


@pytest.mark.parametrize("label", ("openai", "litellm", "openai_compatible", "LiteLLM"))
def test_pair_contract_accepts_the_family_and_expects_the_adapter_provider(label):
    contract = _pair_contract(label)
    environment = pair.arm_environment(contract)
    assert environment["SAGE_EVAL_EXPECTED_RESPONSE_PROVIDER"] == "openai"
    assert environment["SAGE_EVAL_EXPECTED_RESPONSE_MODEL"] == SONNET
    assert environment["SAGE_PROVIDER_RETRY_POLICY"] == "transient-v1"


@pytest.mark.parametrize("label", NOT_FAMILY)
def test_pair_contract_keeps_refusing_providers_outside_the_family(label):
    with pytest.raises(pair.PilotError, match="OpenAI-compatible"):
        _pair_contract(label)


def test_pair_contract_keeps_refusing_a_padded_provider_label():
    with pytest.raises(pair.PilotError, match="provider is malformed"):
        _matrix(" LiteLLM ").validate()


def _smoke_receipt(directory: Path, *, label: str, model: str, api: str, endpoint: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "route-smoke.json").write_text(json.dumps({"ok": True, "detail": {
        "configured_provider": label, "configured_model": model, "configured_openai_api": api,
        "observed_backend": {"effective_backend": f"openai:{model}", "observed_provider": "openai",
                             "observed_model": model},
        "usage": {"total_tokens": 10},
    }}))
    parsed = httpx.URL(endpoint)
    (directory / "matrix-runtime-route-probe.json").write_text(json.dumps({
        "provider": label, "model": model, "endpoint_host": parsed.host, "endpoint_port": 443,
        "endpoint_path": parsed.path, "reachable": True, "listed": True, "inference_calls": 0,
    }))
    return directory / "route-smoke.json"


# The operator's profile spelling goes through Sage's own loader (dotenv off), which normalizes it; the contract
# names the normalized provider. A contract spelled ``LiteLLM`` is refused by the unchanged exact-match guard, as
# ``OpenAI`` was before this change.
@pytest.mark.parametrize(("label", "profile_label"), (("litellm", "litellm"), ("openai_compatible", "openai_compatible"),
                                                      ("litellm", "LiteLLM")))
def test_cohort_prepare_accepts_a_family_route_with_retries(tmp_path, monkeypatch, label, profile_label):
    import dotenv_bootstrap

    monkeypatch.setattr(dotenv_bootstrap, "load_sage_dotenv", lambda *_: [])
    monkeypatch.delenv("SAGE_OPENAI_API", raising=False)
    for key, value in {"provider": profile_label, "model": SONNET, "API_ENDPOINT": GATEWAY,
                       "API_KEY": "private-test-key"}.items():
        monkeypatch.setenv(key, value)
    loaded = cohort._pair_module()
    monkeypatch.setattr(cohort, "_pair_module", lambda: loaded)
    monkeypatch.setattr(cohort, "_private_work_dir", lambda path: path.resolve())
    monkeypatch.setattr(loaded, "_fixture_at", lambda *args: {"ready": True})
    monkeypatch.setattr(loaded, "_orchestrate", lambda: smoke.orchestrate)
    catalog = tmp_path / "matrix.json"
    catalog.write_text(json.dumps({"schema": pair.MATRIX_SCHEMA, "routes": [{
        "route_id": "test-route", "provider": label, "model": SONNET, "api_endpoint": GATEWAY}]}))
    receipt = _smoke_receipt(tmp_path / "smoke", label=label, model=SONNET, api="chat_completions",
                             endpoint=GATEWAY)
    argv = ["prepare", "--cohort-id", "test-cohort", "--route-id", "test-route", "--contract-file", str(catalog),
            "--pairs", "2", "--case", "samwell", "--route-smoke", str(receipt),
            "--output-dir", str(tmp_path / "prepared"), "--provider-retry-policy", "transient-v1"]
    assert cohort.main(argv) == 0


def _configured(monkeypatch, label: str, *, endpoint: str = GATEWAY, model: str = SONNET, api: str = ""):
    selected = pair.MatrixRoute("route", label, model, endpoint)
    monkeypatch.setattr(smoke.pilot, "load_matrix_contract", lambda *_: SimpleNamespace(route_for=lambda _: selected))
    environment = {"provider": label, "model": model, "API_ENDPOINT": endpoint, "API_KEY": "private-test-key"}
    if api:
        environment["openai_api"] = api
    monkeypatch.setattr(smoke.orchestrate, "_load_sage_model_environment", lambda: dict(environment))
    return selected


@pytest.mark.parametrize("label", ("litellm", "openai_compatible"))
def test_route_smoke_accepts_a_family_route(monkeypatch, label):
    _configured(monkeypatch, label)
    selected, route = smoke.configured_route(Path("unused"), "route")
    assert route["provider"] == label and route["openai_api"] == "chat_completions"


@pytest.mark.parametrize("label", ("anthropic", "ollama"))
def test_route_smoke_keeps_refusing_providers_outside_the_family(monkeypatch, label):
    _configured(monkeypatch, label)
    with pytest.raises(smoke.RouteSmokeError, match="OpenAI-compatible"):
        smoke.configured_route(Path("unused"), "route")


# --- A2: recorded bodies through the real parsers are accepted on a litellm route ---------------------------------

def test_recorded_gateway_bodies_pass_smoke_records_and_policy_on_a_litellm_route(tmp_path, provider):
    selected = pair.MatrixRoute("route", "litellm", SONNET, GATEWAY)
    route = {"provider": "litellm", "model": SONNET, "api_endpoint": GATEWAY, "api_key": "k",
             "openai_api": "chat_completions"}

    provider.queue.append(_body("gateway_chat_text"))
    ok, detail = live_seams.model_route_auth_smoke("litellm", SONNET, api_key="k", base_url=GATEWAY,
                                                   openai_api="chat_completions")
    assert ok, detail
    receipt = _smoke_receipt(tmp_path, label="litellm", model=SONNET, api="chat_completions", endpoint=GATEWAY)
    receipt.write_text(json.dumps({"ok": True, "detail": json.loads(detail)}))
    assert pilot_cli._validate_route_smoke(receipt, route, selected)["effective_backend"] == f"openai:{SONNET}"

    provider.queue.append(_body("gateway_chat_tool_call"))
    decision = live_seams.make_model_fn("litellm", SONNET, api_key="k", base_url=GATEWAY,
                                        openai_api="chat_completions")("system", [], [])
    record = {**decision["_backend"], **decision["_usage"]}
    total, _safe, complete = pilot_cli._inspect_response_records([record], model_calls=1, selected=selected)
    assert total == 14102 and complete is True

    environment = pair.arm_environment(pair.MatrixPairContract.for_route(
        _matrix("litellm"), "route", start_case="samwell-castelblack"))
    provider.queue.append(_body("gateway_chat_tool_call"))
    message = langchain.chat_models.init_chat_model(model_provider="openai", model=SONNET, api_key="k",
                                                    base_url=GATEWAY, use_responses_api=False).invoke("x")
    backend = policy_module.LLMPolicy(
        lambda _request: message, catalog=[{"name": "test-action", "description": "test"}],
        expected_response_provider=environment["SAGE_EVAL_EXPECTED_RESPONSE_PROVIDER"],
        expected_response_model=environment["SAGE_EVAL_EXPECTED_RESPONSE_MODEL"])
    import asyncio
    candidate = SimpleNamespace(name="test-action", target="target", preconditions=[], effects=["e"], reason="")
    chosen = asyncio.run(backend.select(episode_id="episode", objective="test",
                                        state=SimpleNamespace(achieved_effects=lambda: set()),
                                        candidates=[candidate], history=[]))
    assert "route mismatch" not in chosen.rationale
    assert chosen.effective_model_provider == "openai" and chosen.effective_model_id == SONNET


# --- A3: the API is pinned, the reply text is read, and the API is part of the route identity --------------------

def test_direct_openai_with_blank_api_sends_responses_with_sage_settings(provider):
    provider.queue.append(_body("openai_responses_text"))
    decision = live_seams.make_model_fn("openai", "gpt-6.1-sol", api_key="k", base_url=OPENAI,
                                        max_output_tokens=64)("system", [], [])
    assert decision["final"] == "[redacted reply]"
    assert decision["_backend"]["observed_provider"] == "openai"
    request = provider.seen[0]
    assert request["path"] == "/v1/responses"
    assert request["body"]["store"] is False
    assert request["body"]["include"] == ["reasoning.encrypted_content"]
    assert request["body"]["access_programs"] == {"cyber": "standard"}
    assert request["body"]["max_output_tokens"] == 64


def test_responses_tool_call_and_reasoning_blocks_reach_the_decision(provider):
    provider.queue.append(_body("openai_responses_reasoning_tool_call"))
    decision = live_seams.make_model_fn("openai", "gpt-5.6-sol", api_key="k", base_url=OPENAI)("system", [], [])
    assert decision["tool"] == "list_callbacks" and decision["args"] == {}


def test_responses_reasoning_without_text_is_an_empty_final(provider):
    # Synthetic: the recorded reasoning + function-call body with its function call removed.
    body = _body("openai_responses_reasoning_tool_call")
    body["output"] = [item for item in body["output"] if item["type"] == "reasoning"]
    provider.queue.append(body)
    decision = live_seams.make_model_fn("openai", "gpt-5.6-sol", api_key="k", base_url=OPENAI)("system", [], [])
    assert decision["final"] == ""


def test_responses_refusal_takes_the_refusal_path(provider):
    # Synthetic: no recording holds a refusal; the recorded text body with its text part made a refusal part.
    body = _body("openai_responses_text")
    body["output"][0]["content"] = [{"type": "refusal", "refusal": "I can't help with that."}]
    provider.queue.append(body)
    decision = live_seams.make_model_fn("openai", "gpt-6.1-sol", api_key="k", base_url=OPENAI)("system", [], [])
    assert decision["final"] == "I can't help with that." and "_refusal" in decision


@pytest.mark.parametrize(("label", "endpoint", "api"), (
    ("openai", GATEWAY, ""), ("litellm", GATEWAY, ""), ("openai", OPENAI, "chat_completions")))
def test_gateways_and_an_explicit_chat_completions_send_chat_completions(provider, label, endpoint, api):
    provider.queue.append(_body("gateway_chat_text"))
    decision = live_seams.make_model_fn(label, SONNET, api_key="k", base_url=endpoint, openai_api=api)("s", [], [])
    assert decision["final"] == "[redacted reply]"
    assert provider.seen[0]["path"] == "/v1/chat/completions"
    assert "store" not in provider.seen[0]["body"] and "access_programs" not in provider.seen[0]["body"]


def test_route_smoke_records_the_effective_api_and_asks_for_sixteen_tokens(provider):
    provider.queue.append(_body("openai_responses_text"))
    ok, detail = live_seams.model_route_auth_smoke("openai", "gpt-6.1-sol", api_key="k", base_url=OPENAI)
    assert ok, detail
    assert json.loads(detail)["configured_openai_api"] == "responses"
    assert provider.seen[0]["body"]["max_output_tokens"] == 16


@pytest.mark.parametrize(("label", "endpoint", "api", "expected"), (
    ("openai", OPENAI, "", "responses"),
    ("openai", OPENAI, "chat_completions", "chat_completions"),
    ("openai", GATEWAY, "", "chat_completions"),
    ("litellm", GATEWAY, "", "chat_completions"),
    ("litellm", GATEWAY, "responses", "responses"),
))
def test_pilot_route_carries_the_effective_api(monkeypatch, label, endpoint, api, expected):
    selected = _configured(monkeypatch, label, endpoint=endpoint, api=api)
    assert pilot_cli._route(smoke.orchestrate, selected)["openai_api"] == expected


def test_sage_model_environment_returns_the_profile_openai_api(monkeypatch):
    import dotenv_bootstrap

    monkeypatch.setattr(dotenv_bootstrap, "load_sage_dotenv", lambda *_: [])
    for key, value in {"provider": "openai", "model": "gpt-5.6-sol", "API_ENDPOINT": OPENAI, "API_KEY": "k",
                       "SAGE_OPENAI_API": "chat_completions"}.items():
        monkeypatch.setenv(key, value)
    assert smoke.orchestrate._load_sage_model_environment()["openai_api"] == "chat_completions"


def test_start_manifests_differing_only_in_the_api_do_not_match():
    contract = pair.MatrixPairContract.for_route(_matrix("openai", endpoint=OPENAI), "route",
                                                 start_case="samwell-castelblack")
    route = {"provider": "openai", "model": SONNET, "api_endpoint": OPENAI, "api_key": "k"}
    identities = [pilot_cli._safe_route_identity({**route, "openai_api": api})
                  for api in ("responses", "chat_completions")]
    starts = [{
        "snapshot": pair.SNAPSHOT, "range_profile": pair.RANGE_PROFILE, "inventory": list(pair.CANONICAL_INVENTORY),
        "clock_ready": True, "mythic_clean": True, "bloodhound_clean": True,
        "foothold": {"count": 1, "principal": r"NORTH\samwell.tarly", "host": "CASTELBLACK",
                     "payload_type": "apollo"},
        "route": identity, "objective_sha256": contract.to_record()["objective_sha256"],
        "source_identity": "s", "tool_contract": "t", "dependency_identity": "d",
    } for identity in identities]
    assert pair.compare_start_manifests(*starts, matrix_pair=contract) == (False, ["route"])


def test_a_smoke_recorded_on_another_api_is_refused(tmp_path):
    selected = pair.MatrixRoute("route", "openai", SONNET, OPENAI)
    receipt = _smoke_receipt(tmp_path, label="openai", model=SONNET, api="chat_completions", endpoint=OPENAI)
    route = {"provider": "openai", "model": SONNET, "api_endpoint": OPENAI, "api_key": "k", "openai_api": "responses"}
    with pytest.raises(pilot_cli.PilotError, match="effective backend"):
        pilot_cli._validate_route_smoke(receipt, route, selected)
    assert pilot_cli._validate_route_smoke(receipt, {**route, "openai_api": "chat_completions"}, selected)


def test_raw_arm_passes_the_routes_api_to_the_factory(monkeypatch):
    runtime = object.__new__(pilot_cli.RuntimePilot)
    runtime.selected_route = pair.MatrixRoute("route", "openai", "gpt-5.6-sol", OPENAI)
    runtime.route = {"provider": "openai", "model": "gpt-5.6-sol", "api_endpoint": OPENAI, "api_key": "k",
                     "openai_api": "responses"}
    captured = {}
    monkeypatch.setattr(pilot_cli.live_seams, "make_model_fn",
                        lambda provider, model, **kwargs: captured.update(kwargs) or (lambda *_: {"final": "STUCK"}))
    runtime._deadline_model(None)("system", [], [])
    assert captured["openai_api"] == "responses"


# --- A4: the focused checks resolve their key in the current operation -------------------------------------------

OPERATOR = {"id": 1, "username": "mythic_admin"}
REQUIRED = ["apitoken.write", "callback.read", "chat-ai.write"]
# What Mythic stored for REQUIRED on the live key (row 252), recorded 2026-11-28: the closure, never the bare request.
CLOSURE = ["apitoken.read", "apitoken.write", "callback.read", "chat-ai.read", "chat-ai.write"]


def _mythic_stores(requested: list[str]) -> list[str]:
    """Mythic's createAPIToken stores the request's implication closure under its scope catalog (api_tokens.go)."""
    catalog = json.loads((FIXTURES / "eval_provider_family/mythic_scope_catalog.json").read_text())
    includes = {row["name"]: row["includes"] or [] for row in catalog["scopes"]}
    stored, pending = set(requested), list(requested)
    while pending:
        for implied in includes[pending.pop()]:
            if implied not in stored:
                stored.add(implied)
                pending.append(implied)
    return sorted(stored)


def _token(token_id: int, *, operation_id: int = 1, operator_id: int = 1, scopes=CLOSURE) -> dict:
    return {"id": token_id, "name": "existing", "active": True, "deleted": False, "token_type": "api",
            "scopes": list(scopes), "operator_id": operator_id, "operation_id": operation_id}


def _mythic(monkeypatch, module, tokens: list[dict]) -> list[dict]:
    """Answer the check's reads from rows, and run createAPIToken on Mythic's recorded action signature."""
    from graphql import build_schema, graphql_sync

    created: list[dict] = []
    schema = build_schema((FIXTURES / "mythic_create_api_token_action.graphql").read_text())

    class Root:
        @staticmethod
        def createAPIToken(_info, **args):
            row = {"id": 80 + len(created), "name": args.get("name"), "status": "success", "error": "",
                   "operator_id": args.get("operator_id"), "operation_id": args["operation_id"],
                   "scopes": _mythic_stores(args["scopes"]), "token_type": "api"}
            created.append({**row, "request": list(args["scopes"])})
            return row

    async def execute(_client, query, variables=None):
        variables = variables or {}
        if "createAPIToken" in query:
            result = graphql_sync(schema, query, root_value=Root(), variable_values=variables)
            if result.errors:
                raise RuntimeError(f"Mythic refused the mutation: {[error.message for error in result.errors]}")
            return result.data
        if "operator(where" in query:
            return {"operator": [dict(OPERATOR)]}
        if "apitokens" in query:
            rows = [dict(row) for row in tokens if row["active"] and not row["deleted"]]
            if "operatorId" in variables:
                rows = [row for row in rows if row["operator_id"] == variables["operatorId"]]
            return {"consuming_container": [], "apitokens": rows}
        raise AssertionError(query)

    monkeypatch.setattr(module.nc.mythic, "execute_custom_query", execute)
    return created


CLIENT = SimpleNamespace(current_operation_id=1, username="mythic_admin")


async def _resolve(module):
    if module is bloodhound_status:
        return await module._key(CLIENT, create=True)
    return await module._key(CLIENT)


CHECKS = (model_switch, bloodhound_status, acp_connection)


@pytest.mark.parametrize("module", CHECKS, ids=lambda module: module.__name__)
def test_check_creates_its_key_in_the_current_operation(monkeypatch, module):
    import asyncio

    created = _mythic(monkeypatch, module, [])
    key = asyncio.run(_resolve(module))
    assert len(created) == 1 and key["id"] == created[0]["id"] and key["created"] is True
    assert created[0]["operation_id"] == 1 and created[0]["operator_id"] == 1
    # The check asks for exactly its three scopes; Mythic's row holds their closure.
    assert sorted(created[0]["request"]) == REQUIRED and created[0]["scopes"] == CLOSURE


@pytest.mark.parametrize("module", CHECKS, ids=lambda module: module.__name__)
def test_check_does_not_reuse_a_key_of_another_operation_or_a_star_key(monkeypatch, module):
    import asyncio

    created = _mythic(monkeypatch, module, [_token(7, operation_id=2), _token(8, scopes=["*"])])
    key = asyncio.run(_resolve(module))
    assert [row["operation_id"] for row in created] == [1] and key["id"] == created[0]["id"]


@pytest.mark.parametrize("module", CHECKS, ids=lambda module: module.__name__)
def test_check_reuses_a_usable_key_of_the_current_operation(monkeypatch, module):
    import asyncio

    created = _mythic(monkeypatch, module, [_token(7, operation_id=2), _token(9, operator_id=2), _token(11)])
    key = asyncio.run(_resolve(module))
    assert created == [] and key["id"] == 11 and key["created"] is False


def test_bloodhound_readiness_reads_without_creating(monkeypatch):
    import asyncio

    created = _mythic(monkeypatch, bloodhound_status, [_token(7, operation_id=2)])
    assert asyncio.run(bloodhound_status._key(CLIENT, create=False)) is None and created == []


def test_model_switch_readiness_uses_the_current_operation():
    rows = [_token(7, operation_id=2), _token(8, scopes=["*"]), _token(12)]
    assert model_switch.usable_key(CLIENT, rows, 1)["id"] == 12
    assert model_switch.usable_key(CLIENT, rows[:2], 1) is None


# --- A5: the checks are documented and the package check reads the constraints pins -------------------------------

def test_focused_capability_skill_lists_the_provider_checks():
    text = (ROOT / "skills/sage-focused-capability-tests/SKILL.md").read_text()
    assert "`check_provider_split.py" in text
    assert "`check_eval_provider_family.py" in text


def _pins() -> dict[str, str]:
    pins = {}
    for line in (ROOT / "Payload_Type/sage/constraints.txt").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "==" in line:
            name, version = line.split("==", 1)
            pins[mcp_phoenix._name(name)] = version.strip()
    return pins


def test_package_check_expects_the_constraints_pins(monkeypatch):
    pins = _pins()

    def freeze(changed: str | None = None):
        lines = [f"{name}=={'0.0.0' if name == changed else version}" for name, version in pins.items()]
        return lambda *_args: "\n".join(lines)

    monkeypatch.setattr(mcp_phoenix, "_docker", freeze())
    packages = mcp_phoenix.container_packages()
    assert packages["expected"] and all(packages["expected"].values())
    assert set(packages["expected"]) >= {"strawberry-graphql", "arize-phoenix", "mcp", "langchain", "langgraph"}
    monkeypatch.setattr(mcp_phoenix, "_docker", freeze("langgraph"))
    assert mcp_phoenix.container_packages()["expected"]["langgraph"] is False
