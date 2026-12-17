#!/usr/bin/env python3
"""Read a decision replay attempt by a rule written before the run.

  analyze.py --items items.jsonl --samples samples.jsonl --out analysis.json
             [--split val] [--aa A1,A2] [--incumbent A1] [--models A1,GLM,GEMMA] [--weak GEMMA]

Per item and arm, the pass rate is passes / scorable samples. Standard errors are cluster-robust (CR1) by archive
folder, the run group. Reported:

* `scorable`: the share of planned samples per arm that are scorable: the model answered (a 2xx response with a
  choice; a text answer or a malformed call is scorable and fails). A provider error, transport error or timeout is
  not.
* `noise_floor`: an A/A test (the incumbent run as two identical arms, so any difference between them is noise)
  over the non-stretch items. An item is stretch when the two A/A arms' pooled samples all pass (saturated) or all
  fail (floor); pooling both arms keeps the split symmetric between them. The minimum detectable effect (MDE) =
  (t_0.975,G-1 + t_0.80,G-1) * SE of the mean per-item difference.
* `model_order`: each strong model minus the weak one, paired over all items, with a 95% clustered CI; and whether the
  two strong models are closer to each other than either is to the weak one.
* `headroom`: the share of items with a pass rate strictly between 0 and 1 (1/3 or 2/3 at k = 3) for at least one
  model.
* Observations: admit and reference-match rates, admitted-but-different by oracle kind, pass^k, the A/A mean
  difference with its CI, the unclustered MDE, analytic MDEs for the other models, tokens, cost, latency, provider errors
  (unscorable) and consumer errors.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

from statistics import NormalDist

_NORMAL = NormalDist()


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularized incomplete beta function (modified Lentz)."""
    tiny, qab, qap, qam = 1e-300, a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        for numerator in (m * (b - m) * x / ((qam + m2) * (a + m2)),
                          -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1.0 + numerator * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + numerator / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1.0) < 1e-14:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1 - x))
    if x < (a + 1) / (a + b + 2):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1 - x) / b


def t_cdf(value: float, df: float) -> float:
    tail = 0.5 * _betainc(df / 2.0, 0.5, df / (df + value * value))
    return 1.0 - tail if value >= 0 else tail


def t_ppf(p: float, df: float) -> float:
    """Student-t quantile by bisection on its CDF."""
    low, high = -1e3, 1e3
    for _ in range(200):
        middle = (low + high) / 2
        if t_cdf(middle, df) < p:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def cr1_se(values: list[float], clusters: list[str]) -> tuple[float, float, int]:
    """(mean, CR1 standard error of the mean, number of clusters)."""
    n = len(values)
    if n == 0:
        return float("nan"), float("nan"), 0
    mean = sum(values) / n
    sums: dict[str, float] = defaultdict(float)
    for value, cluster in zip(values, clusters):
        sums[cluster] += value - mean
    g = len(sums)
    if g < 2:
        return mean, float("nan"), g
    variance = (g / (g - 1)) * sum(total * total for total in sums.values()) / (n * n)
    return mean, math.sqrt(variance), g


def naive_se(values: list[float]) -> float:
    n = len(values)
    if n < 2:
        return float("nan")
    mean = sum(values) / n
    return math.sqrt(sum((value - mean) ** 2 for value in values) / (n - 1) / n)


def mde(se: float, g: int) -> float:
    if g < 2 or math.isnan(se):
        return float("nan")
    return (t_ppf(0.975, g - 1) + t_ppf(0.80, g - 1)) * se


def paired(left: dict[str, float], right: dict[str, float], folder: dict[str, str]) -> dict[str, Any]:
    """Mean of left - right over items both scored, with its clustered SE and 95% CI."""
    keys = sorted(set(left) & set(right))
    diffs = [left[key] - right[key] for key in keys]
    mean, se, g = cr1_se(diffs, [folder[key] for key in keys])
    half = t_ppf(0.975, g - 1) * se if g >= 2 else float("nan")
    return {"n": len(keys), "clusters": g, "mean": mean, "se": se, "ci95": [mean - half, mean + half],
            "naive_se": naive_se(diffs)}


def rates(samples: Iterable[dict]) -> dict[str, dict[str, dict]]:
    """arm → item → {n, scorable, passes, rate, admitted, ...}."""
    table: dict[str, dict[str, dict]] = defaultdict(dict)
    for row in samples:
        cell = table[row["arm"]].setdefault(row["item"], {
            "n": 0, "scorable": 0, "passes": 0, "admitted": 0, "handoff": 0, "provider_errors": 0, "consumer_errors": 0,
            "prompt_tokens": 0,
            "cost": 0.0, "latency_ms": []})
        cell["n"] += 1
        cell["prompt_tokens"] += int(row.get("prompt_tokens") or 0)
        cell["cost"] += float(row.get("cost") or 0.0)
        if row.get("latency_ms") is not None:
            cell["latency_ms"].append(int(row["latency_ms"]))
        if not row.get("scorable"):
            cell["provider_errors"] += 1
            continue
        cell["scorable"] += 1
        cell["passes"] += int(bool(row.get("pass")))
        verdict = row.get("verdict") or {}
        cell["admitted"] += int(bool(verdict.get("admitted")))
        cell["handoff"] += int(bool(verdict.get("handoff")))
        cell["consumer_errors"] += int(bool(row.get("consumer_error")))
    for arm in table:
        for cell in table[arm].values():
            cell["rate"] = cell["passes"] / cell["scorable"] if cell["scorable"] else None
    return table


def analyze(items: list[dict], samples: list[dict], *, aa: tuple[str, str], incumbent: str, models: list[str],
            weak: str, k: int) -> dict[str, Any]:
    folder = {item["id"]: item["folder"] for item in items}
    oracle = {item["id"]: item["oracle"]["kind"] for item in items}
    ids = set(folder)
    samples = [row for row in samples if row["item"] in ids]
    table = rates(samples)
    arms = sorted(table)
    out: dict[str, Any] = {"items": len(items), "folders": len(set(folder.values())), "k": k, "arms": arms}

    # Scorable share of planned samples, per arm.
    planned = len(items) * k
    out["scorable"] = {arm: {"planned": planned, "returned": sum(cell["n"] for cell in table[arm].values()),
                       "scorable": sum(cell["scorable"] for cell in table[arm].values())} for arm in arms}
    for arm, row in out["scorable"].items():
        row["scorable_share"] = row["scorable"] / planned if planned else None
        row["pass"] = bool(planned) and row["scorable"] / planned >= 0.95

    def item_rates(arm: str) -> dict[str, float]:
        return {key: cell["rate"] for key, cell in table.get(arm, {}).items() if cell["rate"] is not None}

    # Noise floor: A/A over non-stretch items (pooled A1+A2 samples neither all pass nor all fail).
    first, second = aa
    pooled: dict[str, tuple[int, int]] = {}
    for key in ids:
        cells = [table.get(arm, {}).get(key) for arm in aa]
        if all(cell and cell["scorable"] for cell in cells):
            pooled[key] = (sum(cell["passes"] for cell in cells), sum(cell["scorable"] for cell in cells))
    stretch = {key for key, (passes, scorable) in pooled.items() if passes in (0, scorable)}
    core = sorted(set(pooled) - stretch)
    r1, r2 = item_rates(first), item_rates(second)
    core_diff = paired({key: r1[key] for key in core}, {key: r2[key] for key in core}, folder)
    all_diff = paired(r1, r2, folder)
    out["stretch"] = {"saturated": sorted(key for key in stretch if pooled[key][0] == pooled[key][1]),
                      "floor": sorted(key for key in stretch if pooled[key][0] == 0)}
    out["stretch_counts"] = {"saturated": len(out["stretch"]["saturated"]), "floor": len(out["stretch"]["floor"]),
                             "core": len(core)}
    out["noise_floor"] = {"core_items": len(core), **core_diff, "mde": mde(core_diff["se"], core_diff["clusters"]),
                 "mde_points": 100 * mde(core_diff["se"], core_diff["clusters"])}
    out["noise_floor"]["pass"] = bool(core) and out["noise_floor"]["mde_points"] <= 15.0

    # Model order: validity on all items.
    strong = [arm for arm in models if arm != weak]
    means = {arm: (sum(item_rates(arm).values()) / len(item_rates(arm)) if item_rates(arm) else float("nan"))
             for arm in models}
    diffs = {f"{arm}-{weak}": paired(item_rates(arm), item_rates(weak), folder) for arm in strong}
    gap = paired(item_rates(strong[0]), item_rates(strong[1]), folder) if len(strong) == 2 else None
    ordered = all(row["mean"] > 0 and row["ci95"][0] > 0 for row in diffs.values())
    closer = gap is not None and abs(gap["mean"]) < min(row["mean"] for row in diffs.values())
    out["model_order"] = {"means": means, "differences": diffs, "strong_gap": gap, "ordered": ordered,
                          "strong_closer": closer, "pass": ordered and closer}

    # Headroom.
    middle = [key for key in ids if any(
        (rate := table.get(arm, {}).get(key, {}).get("rate")) is not None and 0 < rate < 1 for arm in models)]
    out["headroom"] = {"items_in_band": len(middle), "share": len(middle) / len(ids) if ids else None}
    out["headroom"]["pass"] = bool(ids) and out["headroom"]["share"] >= 0.40

    # Observations.
    observations: dict[str, Any] = {}
    for arm in arms:
        cells = table[arm]
        scorable = sum(cell["scorable"] for cell in cells.values()) or 1
        by_kind: dict[str, dict[str, int]] = defaultdict(lambda: {"samples": 0, "admitted": 0, "passes": 0})
        for key, cell in cells.items():
            row = by_kind[oracle[key]]
            row["samples"] += cell["scorable"]
            row["admitted"] += cell["admitted"]
            row["passes"] += cell["passes"]
        latencies = sorted(value for cell in cells.values() for value in cell["latency_ms"])
        observations[arm] = {
            "admit_rate": sum(cell["admitted"] for cell in cells.values()) / scorable,
            "handoff_rate": sum(cell["handoff"] for cell in cells.values()) / scorable,
            "pass_rate": sum(cell["passes"] for cell in cells.values()) / scorable,
            "pass_k": sum(1 for cell in cells.values() if cell["scorable"] == k and cell["passes"] == k) / (
                len(cells) or 1),
            "by_oracle": {kind: {**row, "admitted_but_different": row["admitted"] - row["passes"]
                                 if kind == "confirmed_reference" else 0} for kind, row in by_kind.items()},
            "prompt_tokens": sum(cell["prompt_tokens"] for cell in cells.values()),
            "cost": round(sum(cell["cost"] for cell in cells.values()), 4),
            "latency_ms_median": latencies[len(latencies) // 2] if latencies else None,
            "provider_errors": sum(cell["provider_errors"] for cell in cells.values()),
            "consumer_errors": sum(cell["consumer_errors"] for cell in cells.values()),
        }
        values = list(item_rates(arm).values())
        if values:
            # Analytic A/A MDE from this arm's own per-item binomial variance (two independent k-sample arms).
            variance = sum(rate * (1 - rate) / k for rate in values) * 2 / len(values) ** 2
            observations[arm]["analytic_aa_mde_points_unclustered"] = 100 * (
                _NORMAL.inv_cdf(0.975) + _NORMAL.inv_cdf(0.80)) * math.sqrt(variance)
    # Replay oracle v1 samples carry their move and failure class: shares per arm, over its scorable samples.
    for arm in arms:
        scored = [row for row in samples if row["arm"] == arm and row.get("scorable") and "move_class" in row]
        if scored:
            moves = Counter(row["move_class"] for row in scored)
            failures = Counter(row["failure_class"] for row in scored if row.get("failure_class"))
            observations[arm]["v1_moves"] = {name: {"samples": count, "share": count / len(scored)}
                                             for name, count in sorted(moves.items())}
            observations[arm]["v1_failures"] = {name: {"samples": count, "share": count / len(scored)}
                                                for name, count in sorted(failures.items())}
    observations["aa_all_items"] = {**all_diff, "mde_points": 100 * mde(all_diff["se"], all_diff["clusters"])}
    observations["aa_core_unclustered_mde_points"] = 100 * (_NORMAL.inv_cdf(0.975) + _NORMAL.inv_cdf(0.80)) * \
        core_diff["naive_se"] if core else None
    out["observations"] = observations
    out["pass"] = bool(out["noise_floor"]["pass"] and out["model_order"]["pass"] and out["headroom"]["pass"])
    return out


def _clean(value: Any) -> Any:
    if type(value).__module__ == "numpy":
        value = value.item()                              # numpy scalars from scipy quantiles and comparisons
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--items", type=Path, required=True)
    parser.add_argument("--samples", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--split", default="val")
    parser.add_argument("--aa", default="sonnet-a1,sonnet-a2")
    parser.add_argument("--incumbent", default="sonnet-a1")
    parser.add_argument("--models", default="sonnet-a1,glm,gemma")
    parser.add_argument("--weak", default="gemma")
    parser.add_argument("--k", type=int, default=3)
    args = parser.parse_args(argv)
    items = [json.loads(line) for line in args.items.read_text(encoding="utf-8").splitlines() if line.strip()]
    items = [item for item in items if item.get("split") == args.split]
    samples = [json.loads(line) for line in args.samples.read_text(encoding="utf-8").splitlines() if line.strip()]
    result = analyze(items, samples, aa=tuple(args.aa.split(",")), incumbent=args.incumbent,
                     models=args.models.split(","), weak=args.weak, k=args.k)
    args.out.write_text(json.dumps(_clean(result), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = ("scorable", "noise_floor", "model_order", "headroom", "pass", "stretch_counts")
    print(json.dumps(_clean({key: result[key] for key in summary}), indent=1, sort_keys=True)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
