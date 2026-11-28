#!/usr/bin/env python3
"""Live check: the evaluation tooling on the OpenAI-adapter family, read from the wire, the ledger and Mythic.

The Trust Walker matrix path accepts every OpenAI-adapter provider label through the runtime's owner, pins and
records the OpenAI API each route sends, and the focused checks create their API key in the current Mythic
operation. This check exercises those paths against the real providers and the live Mythic, from the branch
checkout in the operator's own process. It needs no Sage deployment or callback and issues no target task.

One run file (JSON, owner-only) carries every stage. ``readiness`` and ``verify`` only read. ``run`` spends provider
tokens and may create one Mythic API token; it needs the operator's authorization.

  readiness --run-file F --route-file R
      Read-only. The route file; this process's environment carries no provider, model, endpoint, key or OpenAI API
      setting of its own. The gateway credential: the repo ``.env.local`` as Sage's dotenv bootstrap loads it here
      (provider ``litellm``, the route file's GATEWAY_MODEL, an API Endpoint that is not OpenAI's, an API key, no
      OpenAI API), proved by a keyed, verified-TLS ``GET /models`` listing GATEWAY_MODEL. The OpenAI credential: the
      ``# OpenAI`` block's ``API_KEY`` in the same file (commented), proved by a keyed, verified-TLS ``GET /models`` on
      OpenAI's endpoint listing OPENAI_MODEL. Mythic: the current operation, the logged-in operator, that operator's
      usable three-scope keys there (there must be none), and Mythic's API-token scope catalog (status ``success``,
      defining the three scopes), recorded in the run for P4. Names, booleans, ids and status codes only.
      Verdict: ``ready_for_live`` or ``not_ready``.
  run --run-file F --route-file R --plan PLAN --authorized-by TEXT
      Runs ``sage-line check-attempt PLAN`` and refuses on failure, then re-proves both credentials (a failure here is
      not an attempt). With a private resource ledger and wire capture in this process:
        E1  the pilot's route smoke (``matrix_route_smoke.execute``) on the ``litellm`` gateway route of a private
            two-route contract;
        E2  one raw-arm request (``live_seams.make_model_fn``) on that route with the transient-v1 retry policy on the
            metered path;
        E3  the route smoke on ``openai`` at ``https://api.openai.com/v1`` with the OpenAI API blank; the OpenAI key is
            set only in this process's environment, and no file is edited;
        T   the three focused checks' own key steps (model switch, BloodHound status, ACP connection), in that order,
            against the live Mythic, then each returned key's Mythic row.
      Stops at the first failed step or limit.
  verify --run-file F
      Applies P1-P4 once (``evaluate``) and records the verdict.

Pass rules (frozen with the plan's live check; read once):
  P1 E1 and E2 finish with no provider-label refusal; the pilot's smoke validator accepts E1 with the ``litellm``
     route selected; E2's response-derived provider is ``openai``.
  P2 The ledger settles E1 and E2 as one provider request each, with actual usage above 0, no unknown usage and no
     overrun. E2 went through the retrying transport.
  P3 Each route's recorded OpenAI API is ``chat_completions`` for E1/E2 and ``responses`` for E3, in both the route
     identity and the smoke detail. Every captured request in a step ends ``/chat/completions`` (resp.
     ``/responses``), and every response body's ``object`` is ``chat.completion`` (resp. ``response``). Every E3
     request carries Sage's Responses settings (``store`` false, the encrypted-reasoning include, access program
     ``standard``): LangChain alone already sends ``gpt-5.6-sol`` to ``/responses``, so the path cannot show the pin.
  P4 T raises no refusal. Each returned key's Mythic row has the current operation, the logged-in operator and
     stored scopes equal to the closure of the three scopes under the scope catalog readiness read in this run file
     (Mythic stores each requested scope's implications). Exactly one key is created; the other two steps reuse its id.
  Observations, not pass criteria: tokens and latency per step, E3's response status (``incomplete`` allowed).
  Not run (not an attempt): readiness did not pass, or a credential proof failed before E1.

Limits: 6 metered provider requests, 20,000 tokens, 10 minutes, at most 1 created API token.

The route file is KEY=VALUE, owner-only, with no credential: GATEWAY_MODEL, OPENAI_MODEL.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME = REPO_ROOT / "Payload_Type" / "sage"
SCRIPTS = Path(__file__).resolve().parent
EVAL_SCRIPTS = REPO_ROOT / "skills" / "sage-eval-gauge" / "scripts"
for _path in (RUNTIME, EVAL_SCRIPTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

EXPECTED_ROUTE = {"GATEWAY_MODEL": "bedrock-claude-4-6-sonnet", "OPENAI_MODEL": "gpt-5.6-sol"}
OPENAI_ENDPOINT = "https://api.openai.com/v1"
EVIDENCE_ROOT = REPO_ROOT / ".sage_history/2026/11/diagnostics/eval-provider-family"
GATEWAY_ROUTE, OPENAI_ROUTE = "gateway-litellm", "openai-direct"
STEP_API = {"E1": "chat_completions", "E2": "chat_completions", "E3": "responses"}
API_PATH = {"chat_completions": "/chat/completions", "responses": "/responses"}
API_OBJECT = {"chat_completions": "chat.completion", "responses": "response"}
REQUIRED_SCOPES = ["apitoken.write", "callback.read", "chat-ai.write"]
LIMITS = {"provider_requests": 6, "provider_tokens": 20_000, "seconds": 600, "created_tokens": 1}
TOKEN_RESERVATION = 3000  # per request, settled to actual usage; each step's prompt is a few dozen tokens
CONTROL_REQUEST_LIMIT = 1_000_000
SHADOWING_ENV = ("provider", "model", "API_ENDPOINT", "API_KEY", "SAGE_OPENAI_API", "OPENAI_API_BASE",
                 "OPENAI_BASE_URL", "LANGSMITH_GATEWAY", "SAGE_RESOURCE_BUDGET_CONFIG", "SAGE_RESOURCE_BUDGET_LEDGER",
                 "SAGE_OBSERVATION_DIRECTORY")
TOKEN_ROWS_QUERY = """
query SageEvalFamilyTokens($ids: [Int!]!) {
  apitokens(where: {id: {_in: $ids}}) { id active deleted scopes operator_id operation_id token_type }
}
"""
SCOPE_CATALOG_QUERY = """
query SageEvalFamilyScopeCatalog {
  apiTokenScopeDefinitions { status error scopes { name includes } }
}
"""


def _module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@functools.lru_cache(maxsize=None)
def _script(name: str):
    return _module(f"sage_eval_family_{name}", SCRIPTS / f"{name}.py")


@functools.lru_cache(maxsize=1)
def _smoke():
    return _module("sage_eval_family_route_smoke", EVAL_SCRIPTS / "matrix_route_smoke.py")


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text()) if path.exists() else {}


def _save(path: Path, run: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(run, indent=2, sort_keys=True, default=str) + "\n")
    os.chmod(path, 0o600)


def read_route(path: Path) -> dict[str, str]:
    """KEY=VALUE route file: owner-only, no credential, the plan's models exactly."""
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SystemExit(f"{path} must be owner-only (chmod 600)")
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    if any(word in key.upper() for key in values for word in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
        raise SystemExit(f"{path} must not contain a credential; the repo .env.local supplies it")
    for key, expected in EXPECTED_ROUTE.items():
        if values.get(key) != expected:
            raise SystemExit(f"{key} must be {expected}; no substitute")
    return values


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _identity() -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(REPO_ROOT), *args], check=True, capture_output=True,
                              text=True).stdout.strip()
    return {"branch": git("rev-parse", "--abbrev-ref", "HEAD"), "head": git("rev-parse", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--", "Payload_Type/sage", "skills"))}


# --------------------------------------------------------------------------------------------------
# Credentials (values never leave these functions)
# --------------------------------------------------------------------------------------------------

def _models(endpoint: str, key: str, model: str) -> dict[str, Any]:
    """Keyed, non-inference, verified-TLS ``GET /models``: status code and whether ``model`` is listed."""
    import httpx
    from ssl_bootstrap import configure_sage_ssl_cert_file

    configure_sage_ssl_cert_file()
    try:
        response = httpx.get(endpoint.rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"},
                             timeout=15, follow_redirects=False)
    except httpx.HTTPError as exc:
        return {"status": None, "listed": False, "error": type(exc).__name__}
    listed = False
    if response.status_code == 200:
        rows = (response.json() or {}).get("data") or []
        listed = any(isinstance(row, dict) and row.get("id") == model for row in rows)
    return {"status": response.status_code, "listed": listed}


def _gateway_profile() -> dict[str, str]:
    """The route E1/E2 read: Sage's dotenv bootstrap over the repo ``.env.local`` (the orchestrator's own read)."""
    return _smoke().orchestrate._load_sage_model_environment()


def _openai_key() -> str:
    return _script("check_provider_split").openai_block_key((RUNTIME / ".env.local").read_text())


def prove_credentials(route: dict[str, str]) -> dict[str, Any]:
    shadowing = sorted(name for name in SHADOWING_ENV if os.environ.get(name))
    profile = _gateway_profile()
    endpoint = profile.get("API_ENDPOINT", "")
    gateway = {"provider": profile.get("provider"), "model_matches": profile.get("model") == route["GATEWAY_MODEL"],
               "endpoint_present": bool(endpoint), "key_present": bool(profile.get("API_KEY")),
               "openai_api_set": bool(profile.get("openai_api")),
               "endpoint_is_openai": (urlsplit(endpoint).hostname or "").endswith("api.openai.com")}
    if gateway["endpoint_present"] and gateway["key_present"]:
        gateway.update(_models(endpoint, profile["API_KEY"], route["GATEWAY_MODEL"]))
    try:
        openai = {"key_present": True, **_models(OPENAI_ENDPOINT, _openai_key(), route["OPENAI_MODEL"])}
    except SystemExit:
        openai = {"key_present": False}
    blockers = [f"this process sets {name}" for name in shadowing]
    if (gateway["provider"] != "litellm" or not gateway["model_matches"] or gateway["openai_api_set"]
            or gateway["endpoint_is_openai"] or gateway.get("status") != 200 or not gateway.get("listed")):
        blockers.append("the LiteLLM block is not active with the gateway model, or its keyed model listing failed")
    if openai.get("status") != 200 or not openai.get("listed"):
        blockers.append("the OpenAI block's key did not list the OpenAI model")
    return {"gateway": gateway, "openai": openai, "shadowing_env": shadowing, "blockers": blockers,
            "passed": not blockers}


# --------------------------------------------------------------------------------------------------
# Wire and ledger evidence (pure, tested offline)
# --------------------------------------------------------------------------------------------------

def step_exchanges(records: list[dict[str, Any]], steps: dict[str, dict[str, Any]]) -> dict[str, list[dict]]:
    """Each captured provider exchange, assigned to the step whose window holds its request; unassigned under ``?``."""
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in steps}
    out["?"] = []
    for item in _script("check_provider_split").exchanges(records):
        owner = next((name for name, step in steps.items()
                      if step.get("started_ns", 0) <= item["time_ns"] <= step.get("ended_ns", 0)), "?")
        out[owner].append({"path": urlsplit(item["url"]).path, "status": item["status"],
                           "object": item["reply"].get("object"), "response_status": item["reply"].get("status"),
                           "store": item["store"], "include": item["include"],
                           "access_programs": item["access_programs"]})
    return out


def sage_responses_settings(row: dict[str, Any]) -> bool:
    """Sage's own Responses settings on a request; LangChain's model-name routing alone does not send them."""
    return (row.get("store") is False and "reasoning.encrypted_content" in (row.get("include") or [])
            and row.get("access_programs") == {"cyber": "standard"})


def ledger_reservations(events: list[dict[str, Any]], window: list[int]) -> list[dict[str, Any]]:
    """The provider reservations a step made (ledger sequence window) with their settled actual tokens."""
    settled = {e["reservation_id"]: e.get("actual_tokens") for e in events if e.get("type") == "provider_settlement"}
    low, high = window
    return [{"amounts": e.get("amounts"), "actual_tokens": settled.get(e["reservation_id"], "unsettled")}
            for e in events if e.get("type") == "reservation" and low <= e.get("seq", -1) < high
            and "provider_requests" in (e.get("amounts") or {})]


def scope_closure(scopes: list[str], includes: dict[str, list[str]]) -> list[str]:
    """The scopes Mythic stores for a request: each scope's ``includes``, followed once per newly found scope."""
    closure, pending = set(scopes), list(scopes)
    while pending:
        for implied in includes.get(pending.pop()) or []:
            if implied not in closure:
                closure.add(implied)
                pending.append(implied)
    return sorted(closure)


def evaluate(run: dict[str, Any], wire: list[dict[str, Any]], ledger: list[dict[str, Any]]) -> dict[str, Any]:
    if not (run.get("readiness") or {}).get("ready"):
        return {"verdict": "not_run", "reason": "readiness did not pass"}
    if not (run.get("credentials") or {}).get("passed"):
        return {"verdict": "not_run", "reason": "a credential proof failed before E1"}
    steps = run.get("steps") or {}
    criteria: dict[str, dict[str, Any]] = {}

    e1, e2, e3, keys = (steps.get(name) or {} for name in ("E1", "E2", "E3", "T"))
    criteria["P1"] = {"passed": bool(not e1.get("error") and not e2.get("error") and e1.get("result", {}).get("ok")
                                     and e1.get("validator_accepted") is True
                                     and e2.get("observed_provider") == "openai"),
                      "e1_error": e1.get("error"), "e2_error": e2.get("error"),
                      "validator_accepted": e1.get("validator_accepted"), "e2_observed": e2.get("observed_provider")}

    status = run.get("ledger_status") or {}
    settled = {name: ledger_reservations(ledger, (steps.get(name) or {}).get("ledger_window") or [0, 0])
               for name in ("E1", "E2")}
    retry_events = [event for event in e2.get("retry_events") or [] if event == "provider_response_observed"]
    criteria["P2"] = {"passed": bool(all(
        len(rows) == 1 and rows[0]["amounts"].get("provider_requests") == 1
        and type(rows[0]["actual_tokens"]) is int and rows[0]["actual_tokens"] > 0 for rows in settled.values())
        and status.get("unknown_provider_usage") is False and status.get("provider_overrun") is False
        and retry_events), "settled": settled, "unknown_provider_usage": status.get("unknown_provider_usage"),
        "provider_overrun": status.get("provider_overrun"), "retrying_transport_observed": len(retry_events)}

    exchanges = step_exchanges(wire, {name: steps.get(name) or {} for name in STEP_API})
    api_rows = {}
    for name, api in STEP_API.items():
        step = steps.get(name) or {}
        rows = exchanges[name]
        api_rows[name] = {
            "route_openai_api": (step.get("route_identity") or {}).get("openai_api"),
            # E2 is a raw-arm request on E1's route, so its smoke detail is E1's.
            "smoke_openai_api": (steps.get("E1") or {}).get("smoke_openai_api") if name == "E2"
            else step.get("smoke_openai_api"),
            "paths": [row["path"] for row in rows], "objects": [row["object"] for row in rows],
            "sage_responses_settings": [sage_responses_settings(row) for row in rows]}
    criteria["P3"] = {"passed": bool(all(
        row["route_openai_api"] == STEP_API[name] and row["smoke_openai_api"] == STEP_API[name] and row["paths"]
        and all(path.endswith(API_PATH[STEP_API[name]]) for path in row["paths"])
        and all(obj == API_OBJECT[STEP_API[name]] for obj in row["objects"])
        # The pinned Responses route carries Sage's settings; the model name alone would also reach /responses.
        and (STEP_API[name] != "responses" or all(row["sage_responses_settings"]))
        for name, row in api_rows.items()) and not exchanges["?"]), "steps": api_rows,
        "unassigned_exchanges": len(exchanges["?"])}

    results = keys.get("keys") or []
    rows = {row.get("id"): row for row in keys.get("rows") or []}
    expected_owner = (keys.get("operator_id"), keys.get("operation_id"))
    created = [bool(item.get("created")) for item in results]
    catalog = (run.get("readiness") or {}).get("scope_catalog") or {}
    includes = catalog.get("includes") or {}
    expected_scopes = (scope_closure(REQUIRED_SCOPES, includes) if catalog.get("status") == "success"
                       and all(scope in includes for scope in REQUIRED_SCOPES) else None)
    criteria["P4"] = {"passed": bool(
        not keys.get("error") and len(results) == 3 and created.count(True) == 1 and created[0]
        and len({item.get("id") for item in results}) == 1 and expected_scopes
        and all((rows.get(item.get("id")) or {}).get("operation_id") == expected_owner[1]
                and (rows.get(item.get("id")) or {}).get("operator_id") == expected_owner[0]
                and sorted((rows.get(item.get("id")) or {}).get("scopes") or []) == expected_scopes
                for item in results)),
        "error": keys.get("error"), "created": created, "ids": [item.get("id") for item in results],
        "catalog_status": catalog.get("status"), "expected_scopes": expected_scopes}

    observations = {name: {"tokens": (steps.get(name) or {}).get("tokens"),
                           "seconds": (steps.get(name) or {}).get("seconds")} for name in STEP_API}
    observations["E3_response_status"] = [row["response_status"] for row in exchanges["E3"]]
    verdict = "pass" if all(item["passed"] for item in criteria.values()) else "fail"
    return {"verdict": verdict, "criteria": criteria, "observations": observations}


# --------------------------------------------------------------------------------------------------
# Stages
# --------------------------------------------------------------------------------------------------

async def _key_state(client: Any) -> dict[str, Any]:
    model_switch = _script("check_model_switch")
    operator_id = await model_switch._operator_id(client)
    rows = (await model_switch.cor._query(client, model_switch.nc.READINESS_QUERY)).get("apitokens") or []
    usable = model_switch.usable_key(client, rows, operator_id)
    return {"operation_id": int(client.current_operation_id), "operator_id": operator_id,
            "usable_key_present": usable is not None}


async def _scope_catalog(client: Any) -> dict[str, Any]:
    """Mythic's API-token scope catalog, as ``name -> includes``; a refused query is recorded by its class."""
    try:
        catalog = (await _script("check_model_switch").cor._query(client, SCOPE_CATALOG_QUERY)
                   ).get("apiTokenScopeDefinitions") or {}
    except Exception as exc:  # noqa: BLE001 - a readiness blocker, recorded without Mythic's text
        return {"status": type(exc).__name__, "error": None, "includes": {}}
    return {"status": catalog.get("status"), "error": catalog.get("error"),
            "includes": {row["name"]: sorted(row.get("includes") or []) for row in catalog.get("scopes") or []}}


async def cmd_readiness(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    route = read_route(Path(args.route_file))
    credentials = prove_credentials(route)
    keys = await _key_state(client)
    catalog = await _scope_catalog(client)
    blockers = list(credentials["blockers"])
    if keys["usable_key_present"]:
        blockers.append("the logged-in operator already has a usable three-scope key in the current operation")
    if catalog["status"] != "success" or not set(REQUIRED_SCOPES) <= set(catalog["includes"]):
        blockers.append("Mythic's API-token scope catalog did not read, or it does not define the three scopes")
    report = {"identity": _identity(), "credentials": credentials, "mythic": keys, "scope_catalog": catalog,
              "blockers": blockers, "ready": not blockers,
              "verdict": "ready_for_live" if not blockers else "not_ready"}
    run["readiness"] = report
    return report


def _receive(record: Path, parent: Path, ready: Path) -> int:
    return _script("check_provider_split")._serve(record, parent, ready)


def _start_capture(evidence: Path) -> tuple[subprocess.Popen, dict[str, str]]:
    host = _private_dir(evidence / "capture")
    budget = {"schema": "sage-shared-resource-budget-v1",
              "resources": {"provider_requests": {"limit": LIMITS["provider_requests"] + 1, "cleanup_reserve": 1},
                            "provider_tokens": {"limit": LIMITS["provider_tokens"] + 1, "cleanup_reserve": 1},
                            "control_requests": {"limit": CONTROL_REQUEST_LIMIT, "cleanup_reserve": 1000}},
              "calendar_seconds": 3600, "cleanup_seconds": 300}
    (host / "budget.json").write_text(json.dumps(budget, sort_keys=True))
    os.chmod(host / "budget.json", 0o600)
    ready = host / "receiver-ready.json"
    receiver = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_receive", "--record", str(evidence / "wire.jsonl"),
         "--parent", str(host), "--ready", str(ready)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=open(evidence / "receiver.log", "ab"),
        start_new_session=True)
    deadline = time.monotonic() + 15
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    if not ready.exists():
        receiver.terminate()
        raise SystemExit("the wire receiver did not start")
    environment = {"SAGE_OBSERVATION_DIRECTORY": json.loads(ready.read_text())["directory"],
                   "SAGE_RESOURCE_BUDGET_CONFIG": str(host / "budget.json"),
                   "SAGE_RESOURCE_BUDGET_LEDGER": str(host / "ledger.jsonl"),
                   "SAGE_RESOURCE_PROVIDER_TOKEN_RESERVATION": str(TOKEN_RESERVATION)}
    return receiver, environment


def _ledger_events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def _contract(directory: Path, route: dict[str, str], gateway_endpoint: str) -> Path:
    from ai.hillclimb.trust_walker_pilot import MATRIX_SCHEMA

    path = directory / "matrix-contract.json"
    path.write_text(json.dumps({"schema": MATRIX_SCHEMA, "routes": [
        {"route_id": GATEWAY_ROUTE, "provider": "litellm", "model": route["GATEWAY_MODEL"],
         "api_endpoint": gateway_endpoint},
        {"route_id": OPENAI_ROUTE, "provider": "openai", "model": route["OPENAI_MODEL"],
         "api_endpoint": OPENAI_ENDPOINT}]}, sort_keys=True))
    os.chmod(path, 0o600)
    return path


def _smoke_step(step: dict[str, Any], contract: Path, route_id: str, output: Path) -> None:
    smoke = _smoke()
    selected, configured = smoke.configured_route(contract, route_id)
    step["route_identity"] = smoke.pilot._safe_route_identity(configured)
    step["route"] = {key: configured[key] for key in ("provider", "model", "api_endpoint", "openai_api")}
    step["result"] = smoke.execute(contract, route_id, output)
    detail = json.loads((output / smoke.RECEIPT_NAME).read_text()).get("detail") or {}
    step["smoke_openai_api"] = detail.get("configured_openai_api")
    step["tokens"] = (detail.get("usage") or {}).get("total_tokens")
    try:
        smoke.pilot._validate_route_smoke(output / smoke.RECEIPT_NAME, configured, selected)
        step["validator_accepted"] = True
    except smoke.pilot.PilotError as exc:
        step["validator_accepted"], step["validator_error"] = False, str(exc)


def _raw_step(step: dict[str, Any], contract: Path) -> None:
    from ai import provider_retry
    from ai.hillclimb import live_seams

    smoke = _smoke()
    _selected, configured = smoke.configured_route(contract, GATEWAY_ROUTE)
    step["route_identity"] = smoke.pilot._safe_route_identity(configured)
    events: list[dict[str, Any]] = []
    state = provider_retry.RetryState(provider_retry.parse_policy("transient-v1"), event_sink=events.append)
    model = live_seams.make_model_fn(
        configured["provider"], configured["model"], api_key=configured["api_key"],
        base_url=configured["api_endpoint"], openai_api=configured["openai_api"], max_output_tokens=16,
        request_timeout=60, max_retries=0, retry_state=state,
        objective="Live check: one raw-arm request on the LiteLLM route.")
    decision = model("Reply with READY only.", [], [])
    backend = decision.get("_backend") or {}
    step.update(observed_provider=backend.get("observed_provider"), observed_model=backend.get("observed_model"),
                tokens=(decision.get("_usage") or {}).get("total_tokens"),
                retry_events=[event.get("event") for event in state.snapshot().get("events") or []])


async def _keys_step(step: dict[str, Any], client: Any) -> None:
    resolved = []
    resolved.append(await _script("check_model_switch")._key(client))
    resolved.append(await _script("check_bloodhound_quiet_status")._key(client, create=True))
    resolved.append(await _script("check_acp_connection")._key(client))
    step["keys"] = [{"id": int(item["id"]), "created": bool(item.get("created"))} for item in resolved]
    model_switch = _script("check_model_switch")
    step["operator_id"] = await model_switch._operator_id(client)
    step["operation_id"] = int(client.current_operation_id)
    rows = (await model_switch.cor._query(client, TOKEN_ROWS_QUERY,
                                          ids=sorted({item["id"] for item in step["keys"]}))).get("apitokens") or []
    step["rows"] = [{key: row.get(key) for key in ("id", "active", "deleted", "scopes", "operator_id",
                                                     "operation_id", "token_type")} for row in rows]


async def cmd_run(client: Any, run: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if not (run.get("readiness") or {}).get("ready"):
        raise SystemExit("readiness has not passed in this run file")
    if run.get("steps"):
        raise SystemExit("this run file already holds an attempt; a new attempt needs a new run file")
    gate = subprocess.run(["sage-line", "check-attempt", args.plan], capture_output=True, text=True)
    if gate.returncode != 0:
        raise SystemExit(f"sage-line check-attempt refused: {gate.stdout.strip()} {gate.stderr.strip()}".strip())
    route = read_route(Path(args.route_file))
    run.update(authorized_by=args.authorized_by, plan=args.plan, started_at=time.time(), identity=_identity())
    run["credentials"] = prove_credentials(route)
    if not run["credentials"]["passed"]:
        return {"verdict": "not_run", "reason": "a credential proof failed before E1",
                "blockers": run["credentials"]["blockers"]}
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    evidence = _private_dir(EVIDENCE_ROOT / f"{stamp}-live-check")
    run["evidence_dir"] = str(evidence)
    gateway_endpoint = _gateway_profile()["API_ENDPOINT"]
    contract = _contract(evidence, route, gateway_endpoint)
    receiver, capture = _start_capture(evidence)
    ledger = Path(capture["SAGE_RESOURCE_BUDGET_LEDGER"])
    deadline = time.monotonic() + LIMITS["seconds"]
    run["steps"] = {}
    os.environ.update(capture)
    try:
        for name in ("E1", "E2", "E3"):
            if time.monotonic() > deadline:
                run["stopped"] = f"time limit before {name}"
                break
            step = run["steps"].setdefault(name, {})
            step["ledger_window"] = [len(_ledger_events(ledger)), None]
            step["started_ns"], started = time.time_ns(), time.monotonic()
            openai_env = {"provider": "openai", "model": route["OPENAI_MODEL"], "API_ENDPOINT": OPENAI_ENDPOINT,
                          "API_KEY": _openai_key()} if name == "E3" else {}
            os.environ.update(openai_env)
            try:
                if name == "E2":
                    _raw_step(step, contract)
                else:
                    route_id = GATEWAY_ROUTE if name == "E1" else OPENAI_ROUTE
                    _smoke_step(step, contract, route_id, _private_dir(evidence / name))
            except Exception as exc:  # noqa: BLE001 - recorded as the step's failure class, never provider text
                step["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            finally:
                for key in openai_env:
                    os.environ.pop(key, None)
                step["ended_ns"], step["seconds"] = time.time_ns(), round(time.monotonic() - started, 3)
                step["ledger_window"][1] = len(_ledger_events(ledger))
            if step.get("error") or (name != "E2" and not (step.get("result") or {}).get("ok")):
                run["stopped"] = f"{name} failed"
                break
        from ai import resource_budget
        run["ledger_status"] = {key: value for key, value in resource_budget.ResourceLedger(
            capture["SAGE_RESOURCE_BUDGET_CONFIG"], ledger).status().items()
            if key in ("effective_resource_charges", "outstanding_reservations", "unknown_provider_usage",
                       "provider_overrun")}
    finally:
        for key in capture:
            os.environ.pop(key, None)
        (Path(capture["SAGE_RESOURCE_BUDGET_LEDGER"]).parent / "stop").write_text("")
        try:
            receiver.wait(timeout=15)
        except subprocess.TimeoutExpired:
            receiver.terminate()
    if not run.get("stopped") and time.monotonic() <= deadline:
        step = run["steps"].setdefault("T", {})
        try:
            await _keys_step(step, client)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - the refusal is the recorded outcome
            step["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    run["ended_at"] = time.time()
    return {"steps": {name: {key: value for key, value in step.items() if key not in ("route", "rows")}
                      for name, step in run["steps"].items()}, "stopped": run.get("stopped")}


async def cmd_verify(_client: Any, run: dict[str, Any], _args: argparse.Namespace) -> dict[str, Any]:
    if run.get("verification"):
        raise SystemExit("this run file was already verified; the result is read once")
    evidence = Path(run.get("evidence_dir") or "/nonexistent")
    wire = _script("check_provider_split").read_wire(evidence / "wire.jsonl")
    result = evaluate(run, wire, _ledger_events(evidence / "capture" / "ledger.jsonl"))
    run["verification"] = result
    return result


async def _main(args: argparse.Namespace) -> int:
    run_path = Path(args.run_file)
    run = _load(run_path)
    client = await _script("check_model_switch").nc.login() if args.command in ("readiness", "run") else None
    handlers = {"readiness": cmd_readiness, "run": cmd_run, "verify": cmd_verify}
    try:
        result = await handlers[args.command](client, run, args)
    finally:
        _save(run_path, run)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("readiness", "run", "verify"):
        command = sub.add_parser(name)
        command.add_argument("--run-file", required=True)
        if name in {"readiness", "run"}:
            command.add_argument("--route-file", required=True)
        if name == "run":
            command.add_argument("--plan", required=True, help="the line's plan, for sage-line check-attempt")
            command.add_argument("--authorized-by", required=True,
                                 help="the operator's authorization for this bounded attempt")
    receive = sub.add_parser("_receive", help=argparse.SUPPRESS)
    receive.add_argument("--record", required=True)
    receive.add_argument("--parent", required=True)
    receive.add_argument("--ready", required=True)
    return parser


def main() -> None:
    args = _parser().parse_args()
    if args.command == "_receive":
        sys.exit(_receive(Path(args.record), Path(args.parent), Path(args.ready)))
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
