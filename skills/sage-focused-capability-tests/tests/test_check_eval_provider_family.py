"""Offline checks for the evaluation provider-family live check (no Mythic, no provider).

The run test drives the check's real ``run`` stage: the pilot's route smoke and raw-arm factory, Sage's metered
transport and observation channel, the transient-v1 retrying transport and the check's own wire receiver, over a
stand-in provider that answers with recorded provider bodies (``Payload_Type/sage/tests/fixtures/eval_provider_family``,
real and redacted). The focused checks' key steps run against Mythic's recorded ``createAPIToken`` signature with
graphql-core, and the stand-in stores what Mythic stores: the closure of the requested scopes under Mythic's scope
catalog (recorded read-only from a live Mythic), not the request. The pass-rule tests mutate that run's own evidence to
prove each rule can fail.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "skills/sage-focused-capability-tests/scripts/check_eval_provider_family.py"
SPEC = importlib.util.spec_from_file_location("check_eval_provider_family", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = check
SPEC.loader.exec_module(check)

FIXTURES = ROOT / "Payload_Type/sage/tests/fixtures"
BODIES = {row["id"]: row["body"] for row in json.loads(
    (FIXTURES / "eval_provider_family/recorded_bodies.json").read_text())["rows"]}
GATEWAY = "https://gateway.invalid/v1"
ROUTE = dict(check.EXPECTED_ROUTE)
REQUIRED = ["apitoken.write", "callback.read", "chat-ai.write"]
CATALOG = json.loads((FIXTURES / "eval_provider_family/mythic_scope_catalog.json").read_text())
# The scopes Mythic stored for REQUIRED on the live key (row 252), recorded 2026-11-28.
CLOSURE = ["apitoken.read", "apitoken.write", "callback.read", "chat-ai.read", "chat-ai.write"]


def _mythic_stores(requested: list[str], catalog: dict = CATALOG) -> list[str]:
    """Mythic's createAPIToken stores the request's implication closure (database/api_tokens.go)."""
    includes = {row["name"]: row["includes"] or [] for row in catalog["scopes"]}
    stored, pending = set(requested), list(requested)
    while pending:
        for implied in includes[pending.pop()]:
            if implied not in stored:
                stored.add(implied)
                pending.append(implied)
    return sorted(stored)


def _route_file(tmp_path: Path, **values) -> Path:
    path = tmp_path / "route.env"
    path.write_text("".join(f"{key}={value}\n" for key, value in {**ROUTE, **values}.items()))
    os.chmod(path, 0o600)
    return path


def test_route_file_is_private_credential_free_and_exact(tmp_path):
    assert check.read_route(_route_file(tmp_path)) == ROUTE
    with pytest.raises(SystemExit, match="no substitute"):
        check.read_route(_route_file(tmp_path, OPENAI_MODEL="gpt-4.1"))
    with pytest.raises(SystemExit, match="credential"):
        check.read_route(_route_file(tmp_path, API_KEY="x"))
    path = _route_file(tmp_path)
    os.chmod(path, 0o644)
    with pytest.raises(SystemExit, match="owner-only"):
        check.read_route(path)


def _mythic(monkeypatch, tokens: list[dict], catalog: dict | Exception = CATALOG) -> list[dict]:
    """Mythic's reads and createAPIToken; each created row carries its ``request`` beside the stored ``scopes``."""
    from graphql import build_schema, graphql_sync
    from mythic import mythic

    created: list[dict] = []
    schema = build_schema((FIXTURES / "mythic_create_api_token_action.graphql").read_text())

    class Root:
        @staticmethod
        def createAPIToken(_info, **args):
            row = {"id": 80 + len(created), "name": args.get("name"), "status": "success", "error": "",
                   "operator_id": args.get("operator_id"), "operation_id": args["operation_id"],
                   "scopes": _mythic_stores(args["scopes"]), "token_type": "api", "active": True, "deleted": False}
            created.append({**row, "request": list(args["scopes"])})
            tokens.append(row)
            return row

        @staticmethod
        def apiTokenScopeDefinitions(_info):
            if isinstance(catalog, Exception):
                raise catalog
            return catalog

    async def execute(_client, query, variables=None):
        variables = variables or {}
        if "createAPIToken" in query or "apiTokenScopeDefinitions" in query:
            result = graphql_sync(schema, query, root_value=Root(), variable_values=variables)
            if result.errors:
                raise RuntimeError(f"Mythic refused the mutation: {[error.message for error in result.errors]}")
            return result.data
        if "operator(where" in query:
            return {"operator": [{"id": 1, "username": "mythic_admin"}]}
        if "apitokens" in query:
            rows = [dict(row) for row in tokens]
            if "ids" in variables:
                rows = [row for row in rows if row["id"] in variables["ids"]]
            return {"consuming_container": [], "apitokens": rows}
        raise AssertionError(query)

    monkeypatch.setattr(mythic, "execute_custom_query", execute)
    return created


@pytest.fixture
def offline_run(tmp_path, monkeypatch):
    """One complete offline attempt through the check's real run stage; returns (run, evidence)."""
    from ai import observation_channel

    for name in check.SHADOWING_ENV + ("SAGE_EVAL_TEMPERATURE",):
        monkeypatch.delenv(name, raising=False)
    smoke = check._smoke()
    monkeypatch.setattr(check, "EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr(smoke, "PRIVATE_ROOT", tmp_path)
    monkeypatch.setattr(check, "prove_credentials", lambda _route: {"passed": True, "blockers": []})
    monkeypatch.setattr(check, "_openai_key", lambda: "offline-openai-placeholder")
    gateway = {"provider": "litellm", "model": ROUTE["GATEWAY_MODEL"], "API_ENDPOINT": GATEWAY,
               "API_KEY": "offline-gateway-placeholder"}
    monkeypatch.setattr(check, "_gateway_profile", lambda: dict(gateway))

    def profile():  # Sage's dotenv precedence: this process's environment wins over the file
        if os.environ.get("provider"):
            return {key: os.environ[key] for key in ("provider", "model", "API_ENDPOINT", "API_KEY")}
        return dict(gateway)

    monkeypatch.setattr(smoke.orchestrate, "_load_sage_model_environment", profile)
    monkeypatch.setattr(smoke, "probe_catalog", lambda route: {
        "provider": route["provider"], "model": route["model"],
        "endpoint_host": httpx.URL(route["api_endpoint"]).host, "endpoint_port": 443,
        "endpoint_path": httpx.URL(route["api_endpoint"]).path, "reachable": True, "listed": True,
        "inference_calls": 0, "zdr_query": False})
    monkeypatch.setattr(smoke, "configure_sage_ssl_cert_file", lambda: "")
    from ai.hillclimb import live_seams
    monkeypatch.setattr(live_seams, "configure_sage_ssl_cert_file", lambda: "")

    def provider(request: httpx.Request) -> httpx.Response:
        responses = request.url.path.endswith("/responses")
        body = copy.deepcopy(BODIES["openai_responses_reasoning_tool_call" if responses else "gateway_chat_text"])
        # Synthetic usage: the recorded bodies answered ~14k-token Sage prompts; this check's prompts are tiny, and
        # the metered capture withholds a reply whose usage exceeds the per-call reservation.
        body["usage"] = ({"input_tokens": 40, "output_tokens": 16, "total_tokens": 56,
                          "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 16}}
                         if responses else {"prompt_tokens": 40, "completion_tokens": 3, "total_tokens": 43})
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *args, **kwargs: httpx.MockTransport(provider))
    real_run = subprocess.run

    def gated(command, *args, **kwargs):
        if command[:2] == ["sage-line", "check-attempt"]:
            return subprocess.CompletedProcess(command, 0, "attempt 1 of 2 allowed", "")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", gated)
    tokens: list[dict] = []
    created = _mythic(monkeypatch, tokens)
    observation_channel._reset_after_fork()
    run: dict = {}
    args = SimpleNamespace(route_file=str(_route_file(tmp_path)), plan="plan.md", authorized_by="offline test")
    client = SimpleNamespace(current_operation_id=1, username="mythic_admin")
    assert asyncio.run(check.cmd_readiness(client, run, args))["ready"] is True
    try:
        summary = asyncio.run(check.cmd_run(client, run, args))
    finally:
        observation_channel._reset_after_fork()
    assert summary["stopped"] is None, summary
    # The model-switch step asked for the three scopes; Mythic stored their closure; the other two steps reused it.
    assert [(row["request"], row["scopes"]) for row in created] == [(REQUIRED, CLOSURE)]
    return run, Path(run["evidence_dir"])


def _evaluate(run, evidence):
    wire = check._script("check_provider_split").read_wire(evidence / "wire.jsonl")
    return check.evaluate(run, wire, check._ledger_events(evidence / "capture" / "ledger.jsonl"))


def test_a_correct_offline_attempt_passes_every_rule(offline_run):
    run, evidence = offline_run
    result = _evaluate(run, evidence)
    assert result["verdict"] == "pass", json.dumps(result, indent=1, default=str)
    assert result["criteria"]["P3"]["steps"]["E1"]["paths"] == ["/v1/chat/completions"]
    assert result["criteria"]["P3"]["steps"]["E3"]["paths"] == ["/v1/responses"]
    assert result["criteria"]["P3"]["steps"]["E3"]["sage_responses_settings"] == [True]
    assert result["criteria"]["P4"]["created"] == [True, False, False]
    assert result["criteria"]["P4"]["expected_scopes"] == CLOSURE
    assert [sorted(row["scopes"]) for row in run["steps"]["T"]["rows"]] == [CLOSURE]
    assert result["observations"]["E3_response_status"] == ["completed"]
    assert not os.environ.get("SAGE_OBSERVATION_DIRECTORY") and not os.environ.get("provider")


def _unpinned_e3(run, wire, _ledger):
    """E3's request as LangChain alone sends gpt-5.6-sol: still /responses, without Sage's settings (synthetic)."""
    import base64

    e3 = run["steps"]["E3"]
    for record in wire:
        inner = record.get("record") or {}
        if record.get("kind") == "model_request" and e3["started_ns"] <= int(inner.get("time_ns") or 0) <= e3["ended_ns"]:
            body = json.loads(base64.b64decode(inner["payload"]["body_base64"]))
            for name in ("store", "include", "access_programs"):
                body.pop(name, None)
            inner["payload"]["body_base64"] = base64.b64encode(json.dumps(body).encode()).decode()


@pytest.mark.parametrize(("rule", "mutate"), [
    ("P1", lambda run, wire, ledger: run["steps"]["E1"].update(validator_accepted=False)),
    ("P1", lambda run, wire, ledger: run["steps"]["E2"].update(observed_provider="litellm")),
    ("P2", lambda run, wire, ledger: run["steps"]["E2"].update(retry_events=[])),
    ("P2", lambda run, wire, ledger: run["ledger_status"].update(unknown_provider_usage=True)),
    ("P2", lambda run, wire, ledger: [event.update(actual_tokens=None) for event in ledger
                                      if event.get("type") == "provider_settlement"]),
    ("P3", lambda run, wire, ledger: run["steps"]["E3"]["route_identity"].update(openai_api="chat_completions")),
    ("P3", lambda run, wire, ledger: run["steps"]["E1"].update(smoke_openai_api=None)),
    ("P3", lambda run, wire, ledger: run["steps"]["E3"].update(ended_ns=run["steps"]["E3"]["started_ns"])),
    ("P3", _unpinned_e3),
    ("P4", lambda run, wire, ledger: run["steps"]["T"]["keys"][1].update(created=True)),
    ("P4", lambda run, wire, ledger: run["steps"]["T"]["rows"][0].update(operation_id=2)),
    ("P4", lambda run, wire, ledger: run["steps"]["T"]["rows"][0].update(scopes=["*"])),
    # The stored set must equal the closure: Mythic never stores the bare request, and no superset or subset passes.
    ("P4", lambda run, wire, ledger: run["steps"]["T"]["rows"][0].update(scopes=list(REQUIRED))),
    ("P4", lambda run, wire, ledger: run["steps"]["T"]["rows"][0].update(scopes=CLOSURE + ["task.write"])),
    ("P4", lambda run, wire, ledger: run["steps"]["T"]["rows"][0].update(
        scopes=[scope for scope in CLOSURE if scope != "chat-ai.read"])),
    ("P4", lambda run, wire, ledger: run["readiness"].pop("scope_catalog")),
    ("P4", lambda run, wire, ledger: run["readiness"]["scope_catalog"].update(status="error")),
])
def test_each_rule_fails_on_its_falsifier(offline_run, rule, mutate):
    run, evidence = offline_run
    run = copy.deepcopy(run)
    wire = check._script("check_provider_split").read_wire(evidence / "wire.jsonl")
    ledger = check._ledger_events(evidence / "capture" / "ledger.jsonl")
    mutate(run, wire, ledger)
    result = check.evaluate(run, wire, ledger)
    assert result["verdict"] == "fail" and result["criteria"][rule]["passed"] is False


def _readiness(monkeypatch, tmp_path, catalog) -> dict:
    monkeypatch.setattr(check, "prove_credentials", lambda _route: {"passed": True, "blockers": []})
    _mythic(monkeypatch, [], catalog)
    args = SimpleNamespace(route_file=str(_route_file(tmp_path)))
    return asyncio.run(check.cmd_readiness(SimpleNamespace(current_operation_id=1, username="mythic_admin"), {}, args))


def test_readiness_records_mythics_scope_catalog(monkeypatch, tmp_path):
    report = _readiness(monkeypatch, tmp_path, CATALOG)
    assert report["ready"] is True and report["scope_catalog"]["status"] == "success"
    assert report["scope_catalog"]["includes"]["chat-ai.write"] == ["chat-ai.read"]


@pytest.mark.parametrize("catalog", [
    RuntimeError("Cannot query field 'apiTokenScopeDefinitions' on type 'Query'."),
    {**CATALOG, "status": "error", "error": "not authorized", "scopes": []},
    {**CATALOG, "scopes": [row for row in CATALOG["scopes"] if row["name"] != "callback.read"]},
], ids=["query-raises", "status-error", "omits-callback-read"])
def test_readiness_is_not_ready_without_a_catalog_defining_the_three_scopes(monkeypatch, tmp_path, catalog):
    report = _readiness(monkeypatch, tmp_path, catalog)
    assert report["ready"] is False and any("scope catalog" in blocker for blocker in report["blockers"])


def test_failed_readiness_or_credential_proof_is_not_run():
    assert check.evaluate({"readiness": {"ready": False}}, [], [])["verdict"] == "not_run"
    run = {"readiness": {"ready": True}, "credentials": {"passed": False}}
    assert check.evaluate(run, [], [])["verdict"] == "not_run"


def test_verify_runs_through_the_command_line_once(offline_run, tmp_path):
    run, _evidence = offline_run
    run_file = tmp_path / "run.json"
    check._save(run_file, run)
    command = [sys.executable, str(SCRIPT), "verify", "--run-file", str(run_file)]
    first = subprocess.run(command, capture_output=True, text=True, timeout=120)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["verdict"] == "pass"
    again = subprocess.run(command, capture_output=True, text=True, timeout=120)
    assert again.returncode != 0 and "read once" in again.stderr
