#!/usr/bin/env python3
"""Measure replay throughput by worker count, and choose each route's worker ceiling.

  throughput.py --samples samples.jsonl --out throughput.json [--route NAME ...] [--min-gain 0.10]
                [--max-limited-share 0.02]

A throughput step is one `score.py run --rows N --concurrency W` call: N new samples on a route at W workers, written
to the run's own sample file, so every measured row is also a sample. Each row records its route, `workers`, the
call's start (`run_started`), its own finish (`finished_at`) and, in a step, the bound (`step_rows`). A step's rate is its rows over the time from the
call's start to its last row, in rows an hour.

The chosen ceiling is the highest tested worker count reached by stepping up from the lowest, where every step is
clean and each step's rate beats the previous step's by at least `--min-gain`. A step is clean when at most
`--max-limited-share` of its rows waited on an HTTP 429, no row failed on a 429, and no row stopped its route for a
budget-accounting fault (a reservation or ceiling exceeded, or an answer without usage or cost). A call without
`--rows` (the run that completes the route's work) is reported but never chosen from; the first step at each worker
count is the one read.
Rate-limit evidence is the `x-ratelimit-*` headers each row kept: the limits seen and the lowest remaining values.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

FAULTS = ("exceeded", "no billable usage", "provider cost missing")


def _percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def _number(value: Any) -> float | None:
    try:
        return float(str(value).rstrip("s").rstrip("m")) if value is not None else None
    except ValueError:
        return None


def step(rows: list[dict]) -> dict[str, Any]:
    """One call's measurement: rate, latency, rate-limit waits, cost and the rate-limit headers it saw."""
    started = min(float(row["run_started"]) for row in rows)
    finished = max(float(row["finished_at"]) for row in rows)
    seconds = max(finished - started, 1e-9)
    limited = [row for row in rows if row.get("rate_limited")]
    headers = [row["rate_limit"] for row in rows if isinstance(row.get("rate_limit"), dict)]
    limits: dict[str, Any] = {}
    for name in ("x-ratelimit-limit-requests", "x-ratelimit-limit-tokens"):
        seen = sorted({str(header[name]) for header in headers if name in header})
        if seen:
            limits[name] = seen
    for name in ("x-ratelimit-remaining-requests", "x-ratelimit-remaining-tokens"):
        values = [_number(header.get(name)) for header in headers]
        values = [value for value in values if value is not None]
        if values:
            limits[name.replace("remaining", "lowest-remaining")] = min(values)
    latencies = [float(row["latency_ms"]) for row in rows if row.get("latency_ms") is not None]
    return {
        "workers": int(rows[0]["workers"]), "bounded": rows[0].get("step_rows") is not None, "rows": len(rows), "scorable": sum(bool(row.get("scorable")) for row in rows),
        "seconds": round(seconds, 1), "rows_per_hour": round(len(rows) * 3600 / seconds, 1),
        "latency_ms_median": _percentile(latencies, 0.5), "latency_ms_p90": _percentile(latencies, 0.9),
        "rate_limited_rows": len(limited), "rate_limit_waits": sum(int(row.get("rate_limited") or 0) for row in rows),
        "rate_limit_wait_seconds": round(sum(float(row.get("rate_limited_seconds") or 0) for row in rows), 1),
        "failed_on_429": sum(row.get("error") == "HTTP 429" for row in rows),
        "budget_faults": sorted({str(row["budget_stop"]) for row in rows
                                 if any(fault in str(row.get("budget_stop") or "") for fault in FAULTS)}),
        "cost": round(sum(float(row.get("charge_cost", row.get("cost")) or 0) for row in rows), 4),
        "window": [round(started, 3), round(finished, 3)], "rate_limit_headers": limits,
    }


def choose(steps: list[dict], *, min_gain: float, max_limited_share: float) -> dict[str, Any]:
    """The highest clean worker count whose rate improved on the step below it, walking up from the lowest."""
    chosen, previous, reasons = None, None, []
    for current in sorted(steps, key=lambda row: row["workers"]):
        clean = (current["rate_limited_rows"] <= max_limited_share * current["rows"] and not current["failed_on_429"]
                 and not current["budget_faults"])
        improved = previous is None or current["rows_per_hour"] >= previous["rows_per_hour"] * (1 + min_gain)
        if not clean or not improved:
            reasons.append(f"{current['workers']} workers: " + ("not clean" if not clean else
                                                               f"under a {min_gain:.0%} gain on {previous['workers']}"))
            break
        chosen, previous = current["workers"], current
    return {"chosen": chosen, "stopped_by": reasons[0] if reasons else "highest tested count"}


def report(samples: Iterable[dict], routes: list[str] | None = None, *, min_gain: float = 0.10,
           max_limited_share: float = 0.02) -> dict[str, Any]:
    calls: dict[tuple[str, int, float], list[dict]] = defaultdict(list)
    for row in samples:
        if "workers" not in row or "run_started" not in row or (routes and row.get("route") not in routes):
            continue
        calls[(str(row.get("route")), int(row["workers"]), float(row["run_started"]))].append(row)
    out: dict[str, Any] = {}
    for route in sorted({key[0] for key in calls}):
        measured = [step(rows) for key, rows in sorted(calls.items(), key=lambda pair: pair[0][2]) if key[0] == route]
        by_workers: dict[int, dict] = {}
        for row in (row for row in measured if row["bounded"]):
            by_workers.setdefault(row["workers"], row)                # the first step at each count
        out[route] = {"calls": measured, "steps": sorted(by_workers.values(), key=lambda row: row["workers"]),
                      **choose(list(by_workers.values()), min_gain=min_gain, max_limited_share=max_limited_share)}
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--samples", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--route", action="append", default=[])
    parser.add_argument("--min-gain", type=float, default=0.10)
    parser.add_argument("--max-limited-share", type=float, default=0.02)
    args = parser.parse_args(argv)
    rows = [json.loads(line) for line in args.samples.read_text(encoding="utf-8").splitlines() if line.strip()]
    result = report(rows, args.route or None, min_gain=args.min_gain, max_limited_share=args.max_limited_share)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({route: {"chosen": value["chosen"], "stopped_by": value["stopped_by"],
                              "rows_per_hour": {row["workers"]: row["rows_per_hour"] for row in value["steps"]}}
                      for route, value in result.items()}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
