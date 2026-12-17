#!/usr/bin/env python3
"""Check a metered model-comparison replay run, then compare each new arm with recorded arms on the same test items.

  model_comparison.py --items test-items.jsonl --samples run.jsonl --controls controls.jsonl
                      --recorded recorded-samples.jsonl --baseline ARM [...] --arm ARM=ROUTE:MODEL:API [...]
                      --ready ready.json [...] --ceiling ROUTE=CALLS:PROMPT_TOKENS:COST_USD [...]
                      [--k 3] [--expect-items N] [--sha items=HEX --sha recorded=HEX] --out result.json

Each new arm is read once: first whether it ran (the gate checks below), then whether it passed. An arm that fails a
gate check is `not run`: its rows say nothing about the model.

Gate. `route_ready`: the arm's route has a `score.py ready` row with HTTP 200 and the model listed.
`test_items_and_scorer`: the test file has the expected item count, all in split `test`, with the expected hash, and
stored recorded answers re-judge to their stored verdicts (a passing one still passes; an empty answer fails).
`model_answered`: a control item from outside the test split came back from the route as a scored model answer
(text, a call or a refusal: an empty or blank reply is not an answer, though the Chat Completions route scores it) with
nonzero input and output tokens, and on a Responses route at least one answer carried a function call to the
consumer. `same_inputs_within_ceiling`: the recorded file has the expected hash; every row of the arm names its route,
model, API and the recorded arms' prompt; the route's attempts, charged input tokens and charged cost over its controls
and test rows are within its ceiling.

Pass. `rejudges_the_same`: every scored row re-judges from its stored answer to the same pass, move and failure
class, carries input and output token counts, and keeps a refusal as a scored row. `complete`: each of the items × k
keys has a row, at least 95% of keys have a scored answer (text, a call or a refusal; an empty reply never counts),
and every item has one. `compared`: the arm's pass rate over items and its folder-clustered 95% interval, the
paired difference with each recorded arm, counts, cost and the provider identity (always computed; no winner is
required). `worker_ceiling_measured`: the route has at least one throughput step (`throughput.py`), a chosen worker
count, rate-limit headers on a Responses route, and Sage's metered cap (`score.METERED_MAX_WORKERS`) equal to the
highest count chosen in the run. `no_duplicates_within_ceiling`: no key has two scored rows, and the ceiling held.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import analyze  # noqa: E402
import detectability  # noqa: E402
import ranking_report  # noqa: E402
import score  # noqa: E402
import throughput  # noqa: E402


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _answered(row: dict) -> bool:
    raw = row.get("raw") or {}
    return bool(str(raw.get("content") or "").strip() or raw.get("tool_calls") or str(raw.get("refusal") or "").strip())


def _rejudged(items: list[dict], rows: list[dict]) -> dict[str, Any]:
    result = detectability.rescore(items, rows)
    return {key: result[key] for key in ("checked", "changed", "positives", "empty_response_fails", "changed_rows")}


def gate(arm: dict, *, items: list[dict], rows: list[dict], controls: list[dict], ready: list[dict],
         ceiling: tuple[int, int, float] | None, shared: dict[str, Any]) -> dict[str, Any]:
    test_ids = {item["id"] for item in items}
    route = arm["route"]
    listed = [row for row in ready if row.get("route") == route]
    listed_ok = bool(listed) and all(row.get("status") == 200 and row.get("model_listed") for row in listed)
    own_controls = [row for row in controls if row.get("route") == route]
    usable = [row for row in own_controls if row.get("scorable") and _answered(row) and row["item"] not in test_ids
              and int(row.get("prompt_tokens") or 0) > 0 and int(row.get("completion_tokens") or 0) > 0]
    called = any((row.get("raw") or {}).get("tool_calls") and not row.get("consumer_error")
                 for row in own_controls + rows if row.get("scorable"))
    answered_ok = bool(usable) and (arm["api"] != score.RESPONSES or called)
    identity = Counter((row.get("route"), row.get("model"), row.get("api", score.CHAT_COMPLETIONS), row.get("prompt"))
                       for row in rows + own_controls)
    expected = (route, arm["model"], arm["api"], shared["prompt"])
    spent = {"attempts": sum(int(row.get("attempts") or 0) for row in rows + own_controls),
             "prompt_tokens": sum(int(row.get("charge_prompt_tokens") or 0) for row in rows + own_controls),
             "cost": round(sum(float(row.get("charge_cost") or 0) for row in rows + own_controls), 6)}
    within = ceiling is not None and spent["attempts"] <= ceiling[0] and spent["prompt_tokens"] <= ceiling[1] and \
        spent["cost"] <= ceiling[2]
    inputs_ok = shared["recorded_hash_ok"] and set(identity) == {expected} and within
    checks = {"route_ready": listed_ok, "test_items_and_scorer": shared["scorer_ok"], "model_answered": answered_ok,
              "same_inputs_within_ceiling": inputs_ok}
    return {"ran": all(checks.values()), "checks": checks, "within_ceiling": within, "controls": len(own_controls),
            "usable_controls": len(usable), "function_call_reached_consumer": called,
            "identity": [list(key) + [count] for key, count in identity.items()], "spent": spent,
            "ceiling": list(ceiling) if ceiling else None}


def passes(arm: dict, *, items: list[dict], rows: list[dict], k: int, recorded: dict[str, dict[str, float]],
           folder: dict[str, str], sweep: dict[str, Any], cap: int, highest: int | None,
           ceiling_held: bool) -> dict[str, Any]:
    ids = [item["id"] for item in items]
    scored = [row for row in rows if row.get("scorable")]
    rejudged = _rejudged(items, scored)
    usage = all(row.get("prompt_tokens") is not None and row.get("completion_tokens") is not None for row in scored)
    refusals = [row for row in rows if (row.get("raw") or {}).get("refusal")]
    rejudged_ok = rejudged["changed"] == 0 and usage and all(row.get("scorable") for row in refusals)
    keys = {(row["item"], int(row["sample"])) for row in rows}
    scored_keys = Counter((row["item"], int(row["sample"])) for row in scored)
    answer_keys = {(row["item"], int(row["sample"])) for row in scored if _answered(row)}
    planned = {(key, index) for key in ids for index in range(k)}
    per_item = Counter(item for item, _ in answer_keys)
    share = len(answer_keys & planned) / len(planned) if planned else 0.0
    complete_ok = planned <= keys and share >= 0.95 and all(per_item[key] for key in ids)
    table = analyze.rates(rows)[arm["name"]] if rows else {}
    arm_rates = {key: cell["rate"] for key, cell in table.items() if cell["rate"] is not None}
    comparison = {name: analyze._clean(analyze.paired(arm_rates, other, folder)) for name, other in recorded.items()}
    errors = Counter(str(row.get("error")) for row in rows if not row.get("scorable"))
    numbers = {
        "interval": analyze._clean(ranking_report._interval(arm_rates, folder)) if arm_rates else None,
        "paired_with_recorded": comparison, "scored": len(scored), "unscored": len(rows) - len(scored),
        "refusals": len(refusals), "unscored_by_error": dict(errors),
        "empty_answers": sum(not _answered(row) for row in scored),
        "cost": round(sum(float(row.get("charge_cost", row.get("cost")) or 0) for row in rows), 4),
        "response_models": dict(Counter(str(row.get("response_model")) for row in scored)),
        "served_by": dict(Counter(str(row.get("served_by")) for row in scored)),
        "incomplete": dict(Counter(str(row.get("incomplete_reason")) for row in rows if row.get("incomplete_reason"))),
    }
    compared_ok = bool(arm_rates) and len(comparison) == len(recorded)
    route_sweep = sweep.get(arm["route"]) or {}
    steps = route_sweep.get("steps") or []
    headers = all(step["rate_limit_headers"] for step in steps) if arm["api"] == score.RESPONSES else True
    ceiling_ok = bool(steps) and route_sweep.get("chosen") is not None and headers and highest is not None and \
        cap == highest
    duplicates = [key for key, count in scored_keys.items() if count > 1]
    unique_ok = not duplicates and ceiling_held
    checks = {"rejudges_the_same": rejudged_ok, "complete": complete_ok, "compared": compared_ok,
              "worker_ceiling_measured": ceiling_ok, "no_duplicates_within_ceiling": unique_ok}
    return {"pass": all(checks.values()), "checks": checks,
            "rejudged": {key: value for key, value in rejudged.items() if key != "changed_rows"},
            "changed_rows": rejudged["changed_rows"], "usage_on_every_scored_row": usage,
            "keys": {"planned": len(planned), "with_a_row": len(keys & planned), "scored": len(set(scored_keys)),
                     "answered": len(answer_keys & planned), "scored_share": round(share, 4), "items_without_a_scored_answer": [key for key in ids
                                                                                         if not per_item[key]]},
            "numbers": numbers,
            "throughput": {"chosen": route_sweep.get("chosen"), "stopped_by": route_sweep.get("stopped_by"),
                           "steps": steps, "rate_limit_headers_on_every_step": headers, "metered_cap": cap,
                           "highest_chosen_in_run": highest},
            "duplicate_scored_keys": [list(key) for key in duplicates][:20],
            "budget_stops": sorted({str(row["budget_stop"]) for row in rows if row.get("budget_stop")})}


def compare(*, items: list[dict], samples: list[dict], controls: list[dict], recorded: list[dict],
            baselines: list[str], arms: list[dict], ready: list[dict], ceilings: dict[str, tuple[int, int, float]],
            k: int, expect_items: int, hashes: dict[str, bool]) -> dict[str, Any]:
    ids = {item["id"] for item in items}
    folder = {item["id"]: item["folder"] for item in items}
    prompts = {row.get("prompt") for row in recorded if row["arm"] in baselines}
    recorded_scored = [row for row in recorded if row["arm"] in baselines and row.get("scorable") and row["item"] in ids]
    control_check = _rejudged(items, recorded_scored[:600])
    scorer_ok = (len(items) == expect_items and all(item.get("split") == "test" for item in items) and
          hashes.get("items", False) and control_check["changed"] == 0 and control_check["positives"] > 0 and
          control_check["empty_response_fails"])
    shared = {"scorer_ok": scorer_ok, "recorded_hash_ok": hashes.get("recorded", False),
              "prompt": next(iter(prompts)) if len(prompts) == 1 else None}
    table = analyze.rates([row for row in recorded if row["arm"] in baselines and row["item"] in ids])
    recorded_rates = {name: {key: cell["rate"] for key, cell in table.get(name, {}).items()
                             if cell["rate"] is not None} for name in baselines}
    test_rows = [row for row in samples if row["item"] in ids]
    sweep = throughput.report(test_rows)
    chosen = [value["chosen"] for value in sweep.values() if value.get("chosen") is not None]
    result: dict[str, Any] = {
        "items": len(items), "recorded_prompt": shared["prompt"], "hashes": hashes,
        "recorded_controls": {key: value for key, value in control_check.items() if key != "changed_rows"},
        "recorded_arms": {name: analyze._clean(ranking_report._interval(rates, folder)) if rates else None
                          for name, rates in recorded_rates.items()},
        "arms": {}}
    for arm in arms:
        rows = [row for row in test_rows if row["arm"] == arm["name"]]
        ceiling = ceilings.get(arm["route"])
        checked = gate(arm, items=items, rows=rows, controls=controls, ready=ready, ceiling=ceiling, shared=shared)
        entry: dict[str, Any] = {"route": arm["route"], "model": arm["model"], "api": arm["api"], "gate": checked}
        if checked["ran"]:
            entry["result"] = passes(arm, items=items, rows=rows, k=k, recorded=recorded_rates, folder=folder,
                                     sweep=sweep, cap=score.METERED_MAX_WORKERS,
                                     highest=max(chosen) if chosen else None,
                                     ceiling_held=checked["within_ceiling"])
            entry["verdict"] = "pass" if entry["result"]["pass"] else "fail"
        else:
            entry["verdict"] = "not run"
        result["arms"][arm["name"]] = entry
    return result


def _arm(spec: str) -> dict:
    name, _, rest = spec.partition("=")
    route, model, api = rest.split(":", 2)
    if api not in (score.CHAT_COMPLETIONS, score.RESPONSES):
        raise SystemExit(f"--arm {spec!r}: the API is responses or chat_completions")
    return {"name": name, "route": route, "model": model, "api": api}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--items", type=Path, required=True)
    parser.add_argument("--samples", type=Path, required=True)
    parser.add_argument("--controls", type=Path, required=True)
    parser.add_argument("--recorded", type=Path, required=True)
    parser.add_argument("--baseline", action="append", required=True)
    parser.add_argument("--arm", action="append", required=True, help="ARM=ROUTE:MODEL:API")
    parser.add_argument("--ready", action="append", type=Path, default=[])
    parser.add_argument("--ceiling", action="append", default=[], help="ROUTE=CALLS:PROMPT_TOKENS:COST_USD")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--expect-items", type=int, default=582)
    parser.add_argument("--sha", action="append", default=[], help="items=HEX or recorded=HEX")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    expected = dict(spec.split("=", 1) for spec in args.sha)
    hashes = {"items": _sha256(args.items) == expected.get("items"),
              "recorded": _sha256(args.recorded) == expected.get("recorded")}
    ceilings = {}
    for spec in args.ceiling:
        name, _, rest = spec.partition("=")
        calls, tokens, cost = rest.split(":")
        ceilings[name] = (int(calls), int(tokens), float(cost))
    ready: list[dict] = []
    for path in args.ready:
        ready.extend(json.loads(path.read_text(encoding="utf-8")))
    result = compare(items=score.load_items(args.items, None), samples=_jsonl(args.samples),
                     controls=_jsonl(args.controls) if args.controls.exists() else [], recorded=_jsonl(args.recorded),
                     baselines=args.baseline, arms=[_arm(spec) for spec in args.arm], ready=ready, ceilings=ceilings,
                     k=args.k, expect_items=args.expect_items, hashes=hashes)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({name: {"verdict": arm["verdict"], "gate": arm["gate"]["checks"],
                             "pass": (arm.get("result") or {}).get("checks")} for name, arm in result["arms"].items()},
                     indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
