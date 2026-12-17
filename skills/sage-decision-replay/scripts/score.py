#!/usr/bin/env python3
"""Score decision replay items against model routes, through Sage's own handoff consumer.

  score.py ready  --route NAME=ENV_FILE:BLOCK:MODEL [...] [--certs-dir DIR]
  score.py run    --items items.jsonl --out samples.jsonl --arm ARM=ROUTE [...] --route ... [--split val]
                  [--k 3 | --depth depth.json] [--retry-unscorable] [--prompt supervisor=FILE]
                  [--budget ROUTE=CALLS:PROMPT_TOKENS:COST_USD ...]
                  [--reserve ROUTE=PROMPT_TOKENS:COST_USD ...] [--price ROUTE=INPUT:OUTPUT ...]
                  [--require-provider-cost ROUTE ...] [--concurrency 4] [--timeout 120] [--rows N]
                  [--api ROUTE=responses] [--access-program ROUTE=PROGRAM] [--reasoning-effort ROUTE=EFFORT]
  score.py pseudo --items items.jsonl --out samples.jsonl --arm ARM [...] [--split val] [--k 3]

`ready` proves each route with a keyed `GET <endpoint>/models` (status code and whether the model is listed; never
a key). `run` re-sends each item's recorded input (only `model` replaced) k times per arm, judges every response
with `consumer.judge` and writes one JSON line per sample. Arms are interleaved by item, so a stop leaves comparable
partial arms; an existing sample line is never re-sent. `pseudo` writes the recorded output as every sample (no
calls), which exercises the analyzer end to end. An item marked `oracle_version: 1` (replay oracle v1, `build_v1.py`)
is judged by its admissible set (`oracle_v1.score`); every other item by v0's consumer and oracle, unchanged.
`--provider-pin ROUTE=TAG` pins an OpenRouter route to one endpoint tag with fallbacks off and records `served_by`.
`--api ROUTE=responses` sends that route on OpenAI's Responses API, with the request body built by Sage's own OpenAI
provider (`ai/openai_api.adapter_options` on the pinned `ChatOpenAI`) and the answer read by the same adapter's
Responses conversion before the same consumer judges it. `--access-program` and `--reasoning-effort` set the two
Responses options Sage takes from its environment (`SAGE_OPENAI_ACCESS_PROGRAM`, `SAGE_REASONING_EFFORT`).

A route is `ENV_FILE:BLOCK:MODEL`: the provider block's `API_ENDPOINT` and `API_KEY` are read from that env file
(keys may be commented out within the block). Paths come from the operator; none is written here.
`--reserve` activates metered accounting for that route. Its per-HTTP-attempt prompt and dollar reservations cover
concurrent calls and retries before they start; returned usage settles them. An answer without usable usage stops the
route. `--price` supplies uncached per-million input/output rates when the provider returns token counts but no cost.
Variable-price routes use `--require-provider-cost` to require their returned `usage.cost`. A resumed metered run
restores the prior charges before accepting another call.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import consumer  # noqa: E402
import oracle_v1  # noqa: E402

RETRY_STATUSES = {408, 429, 500, 502, 503, 504}       # 408 is a timeout
STOP_AFTER_ERRORS = 10
# Metered replay's ceiling on concurrent calls per route. Each in-flight call holds its reservation, and the worker
# count that a pinned provider serves without rate limiting is measured per run (start low and step up). It is the
# highest count a measured sweep chose: on OpenAI's Responses API one model still gained throughput at 32 workers (the
# largest step tested) without a rate-limit wait, while others chose 4 and 8.
METERED_MAX_WORKERS = 32
# A throughput measurement step (`--rows`: a bounded number of new samples per route) may test worker counts above
# the open-ended cap, up to this many; its reservations bound spend exactly as in an open-ended run.
MEASURE_MAX_WORKERS = 32
CHAT_COMPLETIONS, RESPONSES = "chat_completions", "responses"
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")     # Sage's SAGE_REASONING_EFFORT
# The only response headers a sample keeps: OpenAI's documented rate-limit state, never the rest of the response.
RATE_LIMIT_HEADERS = ("x-ratelimit-limit-requests", "x-ratelimit-limit-tokens", "x-ratelimit-remaining-requests",
                      "x-ratelimit-remaining-tokens", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens")
# HTTP 429: the provider refused the request without running the model. A call backs off (honouring Retry-After, at
# most RATE_LIMIT_MAX_DELAY per wait) for up to RATE_LIMIT_WAIT seconds in all before a 429 counts as a failed
# attempt; a refused attempt's metered reservation is released, so waiting spends nothing. Other retryable errors keep
# one retry, after a jittered delay that spreads a simultaneous outage across workers instead of settling one failed
# row per worker at once.
RATE_LIMIT_WAIT = 1800.0
RATE_LIMIT_MAX_DELAY = 60.0
RETRY_DELAY = (2.0, 20.0)


def backoff_sleep(seconds: float) -> None:  # tests replace this
    time.sleep(seconds)


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    try:
        value = float(exc.headers.get("Retry-After"))
    except (TypeError, ValueError, AttributeError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


# ── routes ────────────────────────────────────────────────────────────────────────────────────────────────────────


def read_block(path: Path, name: str) -> dict[str, str]:
    """The KEY=value pairs under the comment header `# <name>` in an env file; commented keys count."""
    section = None
    values: dict[str, str] = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("#") and "=" not in line and re.match(r"#+\s*[A-Za-z]", line):
            section = line.lstrip("#").strip()
            continue
        match = re.match(r"#?\s*([A-Za-z0-9_]+)\s*=\s*(.*)", line)
        if match and section == name:
            values[match.group(1).upper()] = match.group(2).strip().strip('"').strip("'")
    return values


@dataclass
class Route:
    name: str
    endpoint: str
    key: str = field(repr=False)
    model: str
    context: ssl.SSLContext = field(repr=False)
    # An OpenRouter endpoint tag (e.g. `mistral/fp8`) every request is pinned to, with fallbacks off: one model ID is
    # served by many backends (quantizations, tokenizers) whose answers differ, so a comparison needs one of them.
    provider: str | None = None
    # The API the route speaks. Responses takes Sage's two Responses settings: the access program (blank means Sage's
    # default, `standard`) and the reasoning effort (blank sends none, as Sage does when it is unset).
    api: str = CHAT_COMPLETIONS
    access_program: str = ""
    reasoning_effort: str = ""
    _adapter: Any = field(default=None, repr=False, compare=False)
    _adapter_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def path(self) -> str:
        return "/responses" if self.api == RESPONSES else "/chat/completions"

    def responses_adapter(self) -> Any:
        """Sage's OpenAI provider for this route on Responses: `ChatOpenAI` with `openai_api.adapter_options` of the
        validated route (Sage's own validation, so a setting Sage refuses is refused here). It only builds request
        bodies and reads answers; it holds a placeholder key and never sends anything."""
        with self._adapter_lock:
            if self._adapter is None:
                from ai import openai_api
                from langchain_openai import ChatOpenAI
                validated = openai_api.validate_route(
                    provider=openai_api.OPENAI if "api.openai.com" in self.endpoint else openai_api.OPENAI_COMPATIBLE,
                    model=self.model, api=openai_api.RESPONSES, access_program=self.access_program,
                    endpoint=self.endpoint)
                options = openai_api.adapter_options(validated)
                options.pop("timeout", None)                     # a client setting, not part of the request body
                if self.reasoning_effort:
                    options["reasoning_effort"] = self.reasoning_effort
                self._adapter = ChatOpenAI(model=self.model, api_key="request-body-only", base_url=self.endpoint,
                                           **options)
            return self._adapter


def ssl_context(certs_dir: Path | None, scratch: Path) -> ssl.SSLContext:
    """Sage's trust selection (`ssl_bootstrap.configure_sage_ssl_cert_file`) as an explicit verified context; the
    combined bundle is written to `scratch`, never into the certs directory."""
    if certs_dir is None:
        return ssl.create_default_context()
    import ssl_bootstrap
    selected = ssl_bootstrap.configure_sage_ssl_cert_file(
        certs_dir=certs_dir, combined_bundle_path=scratch / "combined-bundle.pem", environ={})
    return ssl.create_default_context(cafile=selected) if selected else ssl.create_default_context()


def parse_route(spec: str, context: ssl.SSLContext) -> Route:
    name, _, rest = spec.partition("=")
    env_file, block, model = rest.split(":", 2)
    values = read_block(Path(env_file), block)
    if not values.get("API_ENDPOINT") or not values.get("API_KEY"):
        raise SystemExit(f"route {name}: block {block!r} has no API_ENDPOINT/API_KEY")
    return Route(name=name, endpoint=values["API_ENDPOINT"].rstrip("/"), key=values["API_KEY"], model=model,
                 context=context)


def readiness(route: Route) -> dict[str, Any]:
    """Keyed `GET /models`: status code and whether the route's model is listed. No key is returned."""
    request = urllib.request.Request(route.endpoint + "/models", headers={"Authorization": "Bearer " + route.key})
    try:
        with urllib.request.urlopen(request, context=route.context, timeout=30) as response:
            body = json.load(response)
            status = response.status
    except urllib.error.HTTPError as exc:
        return {"route": route.name, "status": exc.code, "model_listed": False}
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return {"route": route.name, "status": None, "error": type(exc).__name__, "model_listed": False}
    ids = {str(row.get("id")) for row in (body.get("data") or []) if isinstance(row, dict)}
    return {"route": route.name, "status": status, "model_listed": route.model in ids}


# ── requests ──────────────────────────────────────────────────────────────────────────────────────────────────────


def apply_prompt(item: dict, rendered: str | None) -> list[dict]:
    """The item's messages with the Supervisor prompt (the slot's prefix) replaced by `rendered`; Sage's runtime
    suffix after it is kept. None keeps the recorded prompt; an item without a known slot refuses a swap."""
    messages = json.loads(json.dumps(item["input"]["messages"]))
    if rendered is None:
        return messages
    slot = item.get("prompt_slot") or {}
    if slot.get("index") is None or slot.get("prefix_chars") is None:
        raise ValueError(f"item {item['id']} has no known prompt slot")
    content = str(messages[slot["index"]]["content"])
    messages[slot["index"]]["content"] = rendered + content[slot["prefix_chars"]:]
    return messages


def _history(messages: list[dict]) -> list[tuple]:
    """The recorded history's identity, in order: each message's role and text, each call's id, name and arguments,
    each tool reply's call id and text. Arguments compare as parsed JSON (a re-serialized argument string is the same
    call)."""
    rows: list[tuple] = []
    for message in messages:
        if message.get("role") == "tool":
            rows.append(("reply", message.get("tool_call_id"), message.get("content") or ""))
            continue
        calls = message.get("tool_calls") or []
        if message.get("content") or not calls:
            rows.append(("message", message.get("role"), message.get("content") or ""))
        for call in calls:
            function = call.get("function") or {}
            rows.append(("call", call.get("id"), function.get("name"), json.loads(function.get("arguments") or "{}")))
    return rows


def _responses_history(items: list[dict]) -> list[tuple]:
    rows: list[tuple] = []
    for entry in items:
        kind = entry.get("type")
        if kind == "message":
            content = entry.get("content")
            text = content if isinstance(content, str) else "".join(
                str(block.get("text") or "") for block in content or [] if isinstance(block, dict))
            rows.append(("message", entry.get("role"), text))
        elif kind == "function_call":
            rows.append(("call", entry.get("call_id"), entry.get("name"), json.loads(entry.get("arguments") or "{}")))
        elif kind == "function_call_output":
            rows.append(("reply", entry.get("call_id"), entry.get("output")))
        else:
            rows.append((str(kind),))
    return rows


def responses_body(item: dict, route: Route, messages: list[dict]) -> dict:
    """The Responses request Sage's OpenAI provider sends for this history and these tools: the adapter's own
    conversion (`ChatOpenAI._get_request_payload`), with `extra_body` merged into the body as the OpenAI SDK merges
    it. Raises ValueError when the conversion would not carry every recorded message, call and reply unchanged."""
    from langchain_openai.chat_models.base import _convert_dict_to_message
    adapter = route.responses_adapter()
    tools = adapter.bind_tools(item["input"]["tools"]).kwargs["tools"]
    body = adapter._get_request_payload([_convert_dict_to_message(message) for message in messages], tools=tools,
                                        **item["input"].get("parameters", {}))
    body.update(body.pop("extra_body", None) or {})
    body["stream"] = False
    if _responses_history(body["input"]) != _history(messages):
        raise ValueError("the Responses conversion does not carry the recorded history unchanged")
    return body


def request_body(item: dict, route: Route, messages: list[dict]) -> dict:
    if route.api == RESPONSES:
        return responses_body(item, route, messages)
    body = {"model": route.model, "messages": messages, "tools": item["input"]["tools"], "stream": False,
            **item["input"].get("parameters", {})}
    if "openrouter.ai" in route.endpoint:
        body["usage"] = {"include": True}                       # OpenRouter reports the call's cost
    if route.provider:
        body["provider"] = {"order": [route.provider], "allow_fallbacks": False}
    return body


def _keep_rate_limit(meta: dict, headers: Any) -> None:
    """The last attempt's rate-limit headers (`RATE_LIMIT_HEADERS` only), when the provider sent any."""
    kept = {name: str(headers.get(name)) for name in RATE_LIMIT_HEADERS
            if headers is not None and headers.get(name) is not None}
    if kept:
        meta["rate_limit"] = kept
    else:
        meta.pop("rate_limit", None)


def send(route: Route, body: dict, timeout: float, retry_claim: Any = None,
         release: Any = None) -> tuple[dict | None, dict]:
    """(response json or None, meta). A 429 is backed off and retried for up to RATE_LIMIT_WAIT seconds; its
    attempt is released (`release`) and not counted in `attempts`. A transport error, timeout (408) or 5xx gets one
    retry after a jittered delay, as does a 429 once the wait is spent. Any HTTP error returns None: only a model's
    answer is scorable, never a provider's refusal of the request. `retry_claim` claims each attempt after the first."""
    data = json.dumps(body).encode()
    meta: dict[str, Any] = {"attempts": 0}
    sent = failures = limited = 0
    waited = 0.0
    while True:
        if sent and retry_claim is not None and not retry_claim():
            meta["error"] = "budget exhausted before retry"
            return None, meta
        sent += 1
        meta["attempts"] += 1
        request = urllib.request.Request(route.endpoint + route.path, data=data, headers={
            "Authorization": "Bearer " + route.key, "Content-Type": "application/json"})
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, context=route.context, timeout=timeout) as response:
                _keep_rate_limit(meta, response.headers)
                payload = json.load(response)
            meta["latency_ms"] = int((time.monotonic() - started) * 1000)
            return payload, meta
        except urllib.error.HTTPError as exc:
            _keep_rate_limit(meta, exc.headers)
            meta.update({"error": f"HTTP {exc.code}", "latency_ms": int((time.monotonic() - started) * 1000)})
            try:
                meta["error_body"] = exc.read()[:300].decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            if exc.code == 429 and waited < RATE_LIMIT_WAIT:
                # Refused, not run: release the attempt's reservation and wait it out.
                meta["attempts"] -= 1
                if release is not None:
                    release()
                limited += 1
                hint = _retry_after(exc)
                delay = hint if hint is not None else min(RATE_LIMIT_MAX_DELAY, 2.0 ** min(limited, 6)) * \
                    random.uniform(0.5, 1.0)
                delay = min(max(delay, 1.0), RATE_LIMIT_MAX_DELAY)  # at least 1 s, so the wait always ends
                if hint is not None:
                    meta["retry_after"] = hint
                meta["rate_limited"] = limited
                meta["rate_limited_seconds"] = round(waited + delay, 1)
                backoff_sleep(delay)
                waited += delay
                continue
            if exc.code not in RETRY_STATUSES:
                # Credits, context length, moderation, a bad request: the provider never asked the model.
                return None, meta
        except Exception as exc:  # noqa: BLE001 - transport error or timeout
            meta.update({"error": type(exc).__name__, "latency_ms": int((time.monotonic() - started) * 1000)})
        failures += 1
        if failures >= 2:
            return None, meta
        backoff_sleep(random.uniform(*RETRY_DELAY))


def judge_item(item: dict, message: Any) -> dict:
    """{'verdict', 'pass', 'verdict_text'} by the item's oracle: replay oracle v1's admissible set when the item says
    `oracle_version: 1` (plus its move and failure class), else v0's consumer verdict and oracle, unchanged."""
    if item.get("oracle_version") == oracle_v1.ORACLE_VERSION:
        return oracle_v1.score(item, message)
    verdict = consumer.judge(consumer.ConsumerState.from_json(item["state"]), message)
    return {"verdict": verdict, "pass": consumer.passes(item["oracle"], verdict),
            "verdict_text": consumer.verdict_text(verdict, (item["oracle"] or {}).get("reference"))}


def responses_answer(payload: dict) -> tuple[dict | None, str]:
    """(raw, "") when a Responses body carries the model's answer, else (None, why not). An answer is a function
    call, non-blank output text or a refusal; reasoning alone, blank text, no output or an error is not. `raw` keeps
    the answer in chat-completions form (text, calls with their ids and argument strings, refusal), so a stored sample
    can be re-judged later the way a Chat Completions sample is; encrypted reasoning is never kept."""
    if payload.get("error"):
        return None, "provider error in a 2xx response"
    output = payload.get("output")
    if not isinstance(output, list):
        return None, "no output in the response"
    texts: list[str] = []
    refusals: list[str] = []
    calls: list[dict] = []
    for entry in output:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "function_call":
            calls.append({"id": entry.get("call_id"), "type": "function",
                          "function": {"name": entry.get("name"), "arguments": entry.get("arguments")}})
        elif entry.get("type") == "message":
            for block in entry.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "output_text":
                    texts.append(str(block.get("text") or ""))
                elif isinstance(block, dict) and block.get("type") == "refusal":
                    refusals.append(str(block.get("refusal") or ""))
    text, refusal = "".join(texts), "".join(refusals)
    if not calls and not text.strip() and not refusal.strip():
        return None, "no answer in the response"
    return {"content": text, "tool_calls": calls or None, "refusal": refusal or None}, ""


def responses_message(payload: dict) -> Any:
    """The AIMessage Sage's OpenAI provider makes of a Responses body: the OpenAI SDK's lenient model construction
    (as it builds a `Response` from the HTTP body) and langchain-openai's Responses conversion, in Sage's output
    version."""
    from langchain_openai.chat_models.base import _construct_lc_result_from_responses_api
    from openai.types.responses import Response
    result = _construct_lc_result_from_responses_api(Response.construct(**payload), output_version="responses/v1")
    return result.generations[0].message


def sample_record(item: dict, arm: str, model: str, prompt_id: str, index: int, payload: dict | None,
                  meta: dict, price: tuple[float, float, int | None, float, float] | None = None,
                  provider_pin: str | None = None, api: str = CHAT_COMPLETIONS) -> dict:
    """One sample: the raw answer, the consumer's verdict, pass/fail and accounting. Never raises."""
    record: dict[str, Any] = {"item": item["id"], "folder": item["folder"], "arm": arm, "model": model,
                              "prompt": prompt_id, "sample": index, "latency_ms": meta.get("latency_ms"),
                              "attempts": meta.get("attempts")}
    for key in ("rate_limited", "rate_limited_seconds", "retry_after", "rate_limit"):
        if meta.get(key) is not None:
            record[key] = meta[key]
    payload = payload if isinstance(payload, dict) else {}
    record["provider_pin"] = provider_pin
    record["served_by"] = payload.get("provider") if isinstance(payload.get("provider"), str) else None
    if isinstance(payload.get("model"), str):
        record["response_model"] = payload["model"]
    usage = payload.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    prompt_name, completion_name = (("input_tokens", "output_tokens") if api == RESPONSES
                                    else ("prompt_tokens", "completion_tokens"))
    if api == RESPONSES:
        record["api"] = RESPONSES
        record["response_status"] = payload.get("status") if isinstance(payload.get("status"), str) else None
        details = payload.get("incomplete_details")
        if isinstance(details, dict) and details.get("reason"):
            record["incomplete_reason"] = str(details["reason"])
        for name, section, key in (("cached_tokens", "input_tokens_details", "cached_tokens"),
                                   ("cache_write_tokens", "input_tokens_details", "cache_write_tokens"),
                                   ("reasoning_tokens", "output_tokens_details", "reasoning_tokens")):
            value = (usage.get(section) or {}).get(key) if isinstance(usage.get(section), dict) else None
            if isinstance(value, int) and not isinstance(value, bool):
                record[name] = value
    try:
        prompt_tokens = int(usage[prompt_name]) if usage.get(prompt_name) is not None else None
        completion_tokens = int(usage[completion_name]) if usage.get(completion_name) is not None else None
        cost = float(usage["cost"]) if usage.get("cost") is not None else None
        if prompt_tokens is not None and prompt_tokens < 0 or completion_tokens is not None and completion_tokens < 0:
            raise ValueError("negative token usage")
        if cost is not None and (cost < 0 or not math.isfinite(cost)):
            raise ValueError("invalid cost")
    except (TypeError, ValueError):
        prompt_tokens = completion_tokens = cost = None
    cost_source = "provider" if cost is not None else None
    if cost is None and price is not None and prompt_tokens is not None and completion_tokens is not None:
        input_rate, output_rate, long_threshold, input_multiplier, output_multiplier = price
        if long_threshold is not None and prompt_tokens > long_threshold:
            input_rate *= input_multiplier
            output_rate *= output_multiplier
        cost = (prompt_tokens * input_rate + completion_tokens * output_rate) / 1_000_000
        cost_source = "rate"
    record.update({"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                   "cost": cost, "cost_source": cost_source})
    if api == RESPONSES:
        raw, missing = responses_answer(payload) if payload else (None, "no response")
        choice = raw
    else:
        choices = payload.get("choices")
        choice = choices[0].get("message") if isinstance(choices, list) and choices and isinstance(choices[0], dict) \
            else None
        missing = "provider error in a 2xx response" if payload.get("error") else "no choice in the response"
        if payload.get("error"):
            choice = None
    if not isinstance(choice, dict):
        # Scorable means the model answered: a 2xx response carrying a choice (on Responses, an answer item). Anything
        # else counts toward the route's consecutive-error stop and against analyze.py's scorable share (`scorable`).
        error = meta.get("error") or missing
        record.update({"scorable": False, "pass": False, "verdict": {"admitted": False, "errors": [error]},
                       "verdict_text": f"not scorable: {error}", "error": error})
        if meta.get("error_body"):
            record["error_body"] = meta["error_body"]
        return record
    try:
        record["raw"] = {"content": choice.get("content"), "tool_calls": choice.get("tool_calls"),
                         "refusal": choice.get("refusal")}
        message = responses_message(payload) if api == RESPONSES else consumer.message_from_response(choice)
        record.update({"scorable": True, **judge_item(item, message)})
    except Exception as exc:  # noqa: BLE001 - per-sample failures score 0 (GEPA adapter contract)
        record.update({"scorable": True, "pass": False, "consumer_error": True,
                       "verdict": {"admitted": False, "errors": [repr(exc)[:200]]},
                       "verdict_text": f"consumer error: {type(exc).__name__}"})
    return record


# ── budget ────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Budget:
    calls: int | None = None
    prompt_tokens: int | None = None
    cost: float | None = None
    strict: bool = False
    reserve_prompt_tokens: int = 0
    reserve_cost: float = 0.0
    input_price: float | None = None
    output_price: float | None = None
    require_provider_cost: bool = False
    long_context_threshold: int | None = None
    long_input_multiplier: float = 1.0
    long_output_multiplier: float = 1.0
    used_calls: int = 0
    used_tokens: int = 0
    used_cost: float = 0.0
    consecutive_errors: int = 0
    stopped: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    condition: threading.Condition = field(init=False, repr=False)
    in_flight: int = 0

    def __post_init__(self) -> None:
        self.condition = threading.Condition(self.lock)

    def validate(self) -> None:
        numbers = (self.cost, self.reserve_cost, self.input_price, self.output_price,
                   self.long_input_multiplier, self.long_output_multiplier)
        if any(value is not None and (not math.isfinite(value) or value < 0) for value in numbers):
            raise ValueError("metered replay prices and dollar ceilings must be finite and nonnegative")
        if self.strict and (self.calls is None or self.reserve_prompt_tokens <= 0 or
                            (self.cost is not None and self.reserve_cost <= 0)):
            raise ValueError("metered replay needs a call ceiling and positive per-attempt reservations")
        if self.strict and self.cost is not None and not self.require_provider_cost and (
                self.input_price is None or self.output_price is None):
            raise ValueError("metered replay with a dollar ceiling needs input and output prices")
        if self.strict and (self.input_price is not None and self.input_price < 0 or
                            self.output_price is not None and self.output_price < 0 or
                            self.long_context_threshold is not None and self.long_context_threshold <= 0 or
                            self.long_input_multiplier < 1 or self.long_output_multiplier < 1):
            raise ValueError("metered prices and long-context multipliers must be conservative")

    def claim(self, *, wait_for_in_flight: bool = True, deadline: float | None = None,
              max_attempt_duration: float = 0.0) -> bool:
        with self.condition:
            while not self.stopped:
                if deadline is not None and time.monotonic() + max_attempt_duration > deadline:
                    self.stopped = "wall ceiling"
                    break
                if self.calls is not None and self.used_calls >= self.calls:
                    self.stopped = "call ceiling"
                    break
                token_full = self.prompt_tokens is not None and (
                    self.used_tokens + self.reserve_prompt_tokens > self.prompt_tokens
                    if self.strict else self.used_tokens >= self.prompt_tokens)
                cost_full = self.cost is not None and (
                    self.used_cost + self.reserve_cost > self.cost
                    if self.strict else self.used_cost >= self.cost)
                if token_full or cost_full:
                    if self.strict and self.in_flight:
                        if wait_for_in_flight:
                            remaining = (deadline - time.monotonic() - max_attempt_duration
                                         if deadline is not None else None)
                            self.condition.wait(timeout=remaining)
                            continue
                        return False
                    self.stopped = "prompt-token ceiling" if token_full else "cost ceiling"
                    break
                self.used_calls += 1
                if self.strict:
                    self.used_tokens += self.reserve_prompt_tokens
                    self.used_cost += self.reserve_cost
                    self.in_flight += 1
                return True
            self.condition.notify_all()
            return False

    def release(self) -> None:
        """Undo one claim whose attempt the provider refused (HTTP 429) without running the model."""
        with self.condition:
            self.used_calls -= 1
            if self.strict:
                self.used_tokens -= self.reserve_prompt_tokens
                self.used_cost -= self.reserve_cost
                self.in_flight -= 1
                if self.in_flight < 0:
                    raise ValueError("metered replay released more attempts than it claimed")
            self.condition.notify_all()

    def settle(self, record: dict) -> None:
        with self.condition:
            if self.strict:
                attempts = int(record.get("attempts") or 0)
                prompt = record.get("prompt_tokens")
                completion = record.get("completion_tokens")
                cost = record.get("cost")
                has_usage = prompt is not None and completion is not None and (
                    self.cost is None or cost is not None) and (
                    not self.require_provider_cost or record.get("cost_source") == "provider")
                if has_usage:
                    prompt = int(prompt)
                    self.used_tokens += prompt - self.reserve_prompt_tokens
                    if cost is not None:
                        self.used_cost += float(cost) - self.reserve_cost
                    if prompt > self.reserve_prompt_tokens or (
                            cost is not None and float(cost) > self.reserve_cost):
                        self.stopped = "per-attempt reservation exceeded"
                elif record.get("scorable"):
                    self.stopped = ("provider cost missing" if self.require_provider_cost and
                                    record.get("cost_source") != "provider"
                                    else "model answer has no billable usage")
                record["charge_prompt_tokens"] = (
                    (attempts - 1) * self.reserve_prompt_tokens + int(prompt)
                    if has_usage else attempts * self.reserve_prompt_tokens)
                record["charge_cost"] = (
                    (attempts - 1) * self.reserve_cost + float(cost)
                    if has_usage and cost is not None else attempts * self.reserve_cost)
                if self.prompt_tokens is not None and self.used_tokens > self.prompt_tokens:
                    self.stopped = "prompt-token ceiling exceeded"
                if self.cost is not None and self.used_cost > self.cost:
                    self.stopped = "cost ceiling exceeded"
                self.in_flight -= attempts
                if self.in_flight < 0:
                    raise ValueError("metered replay settled more attempts than it claimed")
            else:
                self.used_tokens += int(record.get("prompt_tokens") or 0)
                self.used_cost += float(record.get("cost") or 0.0)
            if record.get("scorable"):
                self.consecutive_errors = 0
            else:
                self.consecutive_errors += 1
                if self.consecutive_errors >= STOP_AFTER_ERRORS:
                    self.stopped = f"{STOP_AFTER_ERRORS} consecutive errors"
            if self.strict:
                record["budget_stop"] = self.stopped
            self.condition.notify_all()

    def restore(self, record: dict) -> None:
        if not self.strict:
            return
        if "charge_prompt_tokens" not in record or "charge_cost" not in record:
            raise ValueError("existing sample lacks metered charges; cannot resume under a ceiling")
        self.used_calls += int(record.get("attempts") or 0)
        self.used_tokens += int(record["charge_prompt_tokens"])
        self.used_cost += float(record["charge_cost"])
        self.consecutive_errors = 0 if record.get("scorable") else self.consecutive_errors + 1
        if record.get("budget_stop"):
            self.stopped = str(record["budget_stop"])
        if self.consecutive_errors >= STOP_AFTER_ERRORS:
            self.stopped = f"{STOP_AFTER_ERRORS} consecutive errors"
        if ((self.calls is not None and self.used_calls > self.calls) or
            (self.prompt_tokens is not None and self.used_tokens > self.prompt_tokens) or
            (self.cost is not None and self.used_cost > self.cost)):
            raise ValueError("existing samples exceed the route ceiling")


def parse_budget(spec: str) -> tuple[str, Budget]:
    name, _, rest = spec.partition("=")
    calls, tokens, cost = (rest.split(":") + ["", "", ""])[:3]
    return name, Budget(calls=int(calls) if calls else None, prompt_tokens=int(tokens) if tokens else None,
                        cost=float(cost) if cost else None)


# ── runs ──────────────────────────────────────────────────────────────────────────────────────────────────────────


def load_items(path: Path, split: str | None) -> list[dict]:
    items = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    return [item for item in items if split is None or item.get("split") == split or split == "all"]


def done_keys(out: Path, retry_unscorable: bool = False) -> set[tuple[str, str, int]]:
    """Keys already written. With `retry_unscorable`, a key whose only rows are unscorable is not done."""
    if not out.exists():
        return set()
    keys = set()
    for line in out.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if retry_unscorable and not row.get("scorable"):
                continue
            keys.add((row["item"], row["arm"], int(row["sample"])))
    return keys


def plan_tasks(items: Iterable[dict], arms: list[tuple[str, str]], k: int,
               done: set[tuple[str, str, int]], depth: dict[str, int] | None = None
               ) -> list[tuple[dict, str, str, int]]:
    """(item, arm, route, sample) in item-major order, arms in the given order within each item. `depth` gives each
    item its own number of samples per arm (for example 16 for items whose pass rate varies and 3 for the rest);
    otherwise every item gets k."""
    return [(item, arm, route, index) for item in items for arm, route in arms
            for index in range(depth[item["id"]] if depth is not None else k)
            if (item["id"], arm, index) not in done]


def run(items: list[dict], arms: list[tuple[str, str]], routes: dict[str, Route], budgets: dict[str, Budget],
        out: Path, *, k: int, prompt: str | None, prompt_id: str, concurrency: int, timeout: float,
        wall_seconds: float | None = None, depth: dict[str, int] | None = None,
        retry_unscorable: bool = False, rows: int | None = None) -> dict:
    """`rows` bounds the new samples each route sends in this call (the first ones in item-major order), so one call
    can measure throughput at one worker count and a later call resumes from where it stopped."""
    for _arm, route_name in arms:
        budgets.setdefault(route_name, Budget())
        budgets[route_name].validate()
    arm_routes = dict(arms)
    if len(arm_routes) != len(arms):
        raise ValueError("arm names must be unique")
    ids = {item["id"] for item in items}
    if depth is not None and (set(depth) != ids or any(int(value) < 1 for value in depth.values())):
        raise ValueError("depth must give every item exactly one positive sample count")
    limit = {key: int(depth[key]) if depth is not None else k for key in ids}
    scorable_existing: set[tuple[str, str, int]] = set()
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            previous = json.loads(line)
            route_name = arm_routes.get(previous["arm"])
            if route_name is not None:
                key = (previous["item"], previous["arm"], int(previous["sample"]))
                # A key may repeat only after unscorable rows (a retry); no row may follow a scorable one.
                if previous["item"] not in ids or not 0 <= int(previous["sample"]) < limit[previous["item"]] \
                        or key in scorable_existing:
                    raise ValueError("existing sample has an unknown or duplicate item or sample index")
                if previous.get("scorable"):
                    scorable_existing.add(key)
            if route_name is not None and budgets[route_name].strict:
                if previous.get("route") != route_name or previous.get("model") != routes[route_name].model or \
                        previous.get("prompt") != prompt_id or \
                        previous.get("api", CHAT_COMPLETIONS) != routes[route_name].api:
                    raise ValueError("existing sample has a different route, model, API or prompt")
                budgets[route_name].restore(previous)
    tasks = plan_tasks(items, arms, k, done_keys(out, retry_unscorable), depth)
    by_route: dict[str, list] = defaultdict(list)
    for task in tasks:
        if rows is None or len(by_route[task[2]]) < rows:
            by_route[task[2]].append(task)
    write_lock = threading.Lock()
    run_started = round(time.time(), 3)
    deadline = time.monotonic() + wall_seconds if wall_seconds is not None else None
    out.parent.mkdir(parents=True, exist_ok=True)
    handle = out.open("a", encoding="utf-8")

    def work(task: tuple[dict, str, str, int]) -> None:
        item, arm, route_name, index = task
        route = routes[route_name]
        budget = budgets[route_name]
        messages = apply_prompt(item, prompt)
        try:
            body = request_body(item, route, messages)
            json.dumps(body)
        except ValueError as exc:
            if route.api != RESPONSES:
                raise
            # A history the Responses conversion would change is a failed row, never a silently altered request.
            payload, meta = None, {"attempts": 0, "error": f"request not built: {exc}"[:200]}
        else:
            if not budget.claim(deadline=deadline, max_attempt_duration=2 * timeout):
                return
            def retry_claim() -> bool:
                return budget.claim(wait_for_in_flight=False, deadline=deadline, max_attempt_duration=timeout)
            payload, meta = send(route, body, timeout, retry_claim=retry_claim if budget.strict else None,
                                 release=budget.release if budget.strict else None)
        price = (budget.input_price, budget.output_price, budget.long_context_threshold,
                 budget.long_input_multiplier, budget.long_output_multiplier) if budget.input_price is not None and \
            budget.output_price is not None else None
        record = sample_record(item, arm, route.model, prompt_id, index, payload, meta, price=price,
                               provider_pin=route.provider, api=route.api)
        record.update({"route": route_name, "workers": concurrency, "run_started": run_started,
                       "finished_at": round(time.time(), 3)})
        if rows is not None:
            record["step_rows"] = rows
        budget.settle(record)
        with write_lock:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()

    pools = {name: ThreadPoolExecutor(max_workers=concurrency) for name in by_route}
    try:
        futures = [pools[name].submit(work, task) for name, queue in by_route.items() for task in queue]
        for future in futures:
            future.result()
    finally:
        for pool in pools.values():
            pool.shutdown(wait=True)
        handle.close()
    return {name: {"calls": budget.used_calls, "prompt_tokens": budget.used_tokens,
                   "cost": round(budget.used_cost, 8 if budget.strict else 4), "stopped": budget.stopped}
            for name, budget in budgets.items()}


PSEUDO_TEXT = {"role": "assistant", "content": "I will not delegate this step."}


def pseudo(items: list[dict], arms: list[str], out: Path, k: int, drop: dict[str, float] | None = None,
           seed: int = 279) -> None:
    """No calls: each sample is the recorded output, or (at the arm's seeded `drop` rate) a text-only reply. Both are
    judged by the consumer, so the analyzer sees real verdicts with spread."""
    import random
    rng = random.Random(seed)
    drop = drop or {}
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for item in items:
            recorded = judge_item(item, consumer.message_from_phoenix(item["recorded"]["output"]))
            text = judge_item(item, consumer.message_from_response(PSEUDO_TEXT))
            for arm in arms:
                for index in range(k):
                    judged = text if rng.random() < drop.get(arm, 0.0) else recorded
                    handle.write(json.dumps({
                        "item": item["id"], "folder": item["folder"], "arm": arm, "model": "recorded",
                        "prompt": "recorded", "sample": index, "scorable": True, **judged,
                        "prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "latency_ms": 0,
                    }, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("ready", "run"):
        command = sub.add_parser(name)
        command.add_argument("--route", action="append", default=[], required=True)
        command.add_argument("--provider-pin", action="append", default=[],
                             help="ROUTE=TAG: pin an OpenRouter route to one endpoint tag, fallbacks off")
        command.add_argument("--api", action="append", default=[],
                             help="ROUTE=responses|chat_completions: the API the route speaks (default Chat Completions)")
        command.add_argument("--access-program", action="append", default=[],
                             help="ROUTE=PROGRAM: Sage's SAGE_OPENAI_ACCESS_PROGRAM for a Responses route")
        command.add_argument("--reasoning-effort", action="append", default=[],
                             help="ROUTE=EFFORT: Sage's SAGE_REASONING_EFFORT for a Responses route")
        command.add_argument("--certs-dir", type=Path)
        command.add_argument("--scratch", type=Path, default=Path("."))
    run_parser = sub.choices["run"]
    run_parser.add_argument("--items", type=Path, required=True)
    run_parser.add_argument("--out", type=Path, required=True)
    run_parser.add_argument("--arm", action="append", required=True, help="ARM=ROUTE, in interleaving order")
    run_parser.add_argument("--split", default="val")
    run_parser.add_argument("--k", type=int, default=3)
    run_parser.add_argument("--prompt", help="supervisor=FILE: render FILE as prompts/supervisor.md is rendered")
    run_parser.add_argument("--budget", action="append", default=[])
    run_parser.add_argument("--reserve", action="append", default=[],
                            help="ROUTE=PROMPT_TOKENS:COST_USD reserved per HTTP attempt, including retries")
    run_parser.add_argument("--price", action="append", default=[],
                            help="ROUTE=INPUT_USD_PER_M:OUTPUT_USD_PER_M[:LONG_THRESHOLD:INPUT_MULT:OUTPUT_MULT]")
    run_parser.add_argument("--require-provider-cost", action="append", default=[],
                            help="ROUTE whose variable provider price must be returned as usage.cost")
    run_parser.add_argument("--concurrency", type=int, default=4)
    run_parser.add_argument("--timeout", type=float, default=120.0)
    run_parser.add_argument("--wall-seconds", type=float, default=14400.0)
    run_parser.add_argument("--depth", type=Path,
                            help="JSON {item id: samples per arm} for every item (replaces --k per item)")
    run_parser.add_argument("--retry-unscorable", action="store_true",
                            help="re-send keys whose only rows are unscorable; their failed rows stay and count")
    run_parser.add_argument("--rows", type=int,
                            help="send at most this many new samples per route, then stop (one throughput step)")
    pseudo_parser = sub.add_parser("pseudo")
    pseudo_parser.add_argument("--items", type=Path, required=True)
    pseudo_parser.add_argument("--out", type=Path, required=True)
    pseudo_parser.add_argument("--arm", action="append", required=True)
    pseudo_parser.add_argument("--split", default="val")
    pseudo_parser.add_argument("--k", type=int, default=3)
    pseudo_parser.add_argument("--drop", action="append", default=[], help="ARM=RATE of text-only samples")
    args = parser.parse_args(argv)

    if args.command == "pseudo":
        drop = {name: float(rate) for name, _, rate in (spec.partition("=") for spec in args.drop)}
        pseudo(load_items(args.items, args.split), args.arm, args.out, args.k, drop)
        return 0
    context = ssl_context(args.certs_dir, args.scratch)
    routes = {route.name: route for route in (parse_route(spec, context) for spec in args.route)}
    for spec in args.provider_pin:
        name, _, tag = spec.partition("=")
        if name not in routes or not tag or "openrouter.ai" not in routes[name].endpoint:
            raise SystemExit(f"--provider-pin {spec!r}: needs a named OpenRouter route and an endpoint tag")
        routes[name].provider = tag
    for flag, specs in (("--api", args.api), ("--access-program", args.access_program),
                        ("--reasoning-effort", args.reasoning_effort)):
        for spec in specs:
            name, _, value = spec.partition("=")
            if name not in routes or not value:
                raise SystemExit(f"{flag} {spec!r}: needs a named route and a value")
            if flag == "--api":
                if value not in (CHAT_COMPLETIONS, RESPONSES):
                    raise SystemExit(f"--api {spec!r}: the API is responses or chat_completions")
                routes[name].api = value
            elif flag == "--access-program":
                routes[name].access_program = value
            elif value not in REASONING_EFFORTS:
                raise SystemExit(f"--reasoning-effort {spec!r}: one of {', '.join(REASONING_EFFORTS)}")
            else:
                routes[name].reasoning_effort = value
    for route in routes.values():
        if (route.access_program or route.reasoning_effort) and route.api != RESPONSES:
            raise SystemExit(f"route {route.name}: --access-program and --reasoning-effort need --api "
                             f"{route.name}=responses")
        if route.api == RESPONSES:
            if route.provider:
                raise SystemExit(f"route {route.name}: an OpenRouter provider pin is a Chat Completions route")
            try:
                route.responses_adapter()                        # Sage's own validation of the route's settings
            except ValueError as exc:
                raise SystemExit(f"route {route.name}: {exc}") from None
    if args.command == "ready":
        results = [readiness(route) for route in routes.values()]
        print(json.dumps(results, indent=2))
        return 0 if all(row["status"] == 200 and row["model_listed"] for row in results) else 1
    prompt, prompt_id = None, "recorded"
    if args.prompt:
        import extract
        _slot, _, path = args.prompt.partition("=")
        prompt = extract._render_prompt(Path(path).read_text(encoding="utf-8"))
        prompt_id = Path(path).name
    budgets = dict(parse_budget(spec) for spec in args.budget)
    arms = [tuple(spec.split("=", 1)) for spec in args.arm]
    for spec in args.reserve:
        name, sep, rest = spec.partition("=")
        if not sep or name not in budgets:
            parser.error("--reserve requires a route with --budget")
        prompt_reserve, sep, cost_reserve = rest.partition(":")
        if not sep:
            parser.error("--reserve needs ROUTE=PROMPT_TOKENS:COST_USD")
        budgets[name].strict = True
        budgets[name].reserve_prompt_tokens = int(prompt_reserve)
        budgets[name].reserve_cost = float(cost_reserve)
    for spec in args.price:
        name, sep, rest = spec.partition("=")
        if not sep or name not in budgets:
            parser.error("--price requires a route with --budget")
        parts = rest.split(":")
        if len(parts) not in (2, 5):
            parser.error("--price needs ROUTE=INPUT:OUTPUT[:LONG_THRESHOLD:INPUT_MULT:OUTPUT_MULT]")
        budgets[name].input_price = float(parts[0])
        budgets[name].output_price = float(parts[1])
        if len(parts) == 5:
            budgets[name].long_context_threshold = int(parts[2])
            budgets[name].long_input_multiplier = float(parts[3])
            budgets[name].long_output_multiplier = float(parts[4])
    for name in args.require_provider_cost:
        if name not in budgets:
            parser.error("--require-provider-cost needs a route with --budget")
        budgets[name].require_provider_cost = True
    if args.rows is not None and args.rows < 1:
        parser.error("--rows needs a positive number of samples")
    ceiling = MEASURE_MAX_WORKERS if args.rows is not None else METERED_MAX_WORKERS
    if args.reserve and (args.concurrency > ceiling or args.timeout > 120):
        parser.error(f"metered replay is limited to {ceiling} workers per route and 120 seconds per request"
                     + ("" if args.rows is not None else f" ({MEASURE_MAX_WORKERS} in a --rows throughput step)"))
    depth = {key: int(value) for key, value in json.loads(args.depth.read_text(encoding="utf-8")).items()} \
        if args.depth else None
    items = load_items(args.items, args.split)
    if depth is not None:
        items = [item for item in items if item["id"] in depth]
    summary = run(items, arms, routes, budgets, args.out, k=args.k, prompt=prompt,
                  prompt_id=prompt_id, concurrency=args.concurrency, timeout=args.timeout,
                  wall_seconds=args.wall_seconds if args.reserve else None, depth=depth,
                  retry_unscorable=args.retry_unscorable, rows=args.rows)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
