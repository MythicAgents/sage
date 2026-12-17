#!/usr/bin/env python3
"""Rank models on the paired held-out replay, with folder-clustered uncertainty.

  ranking_report.py --items items.jsonl --samples samples.jsonl --out report.json
                    --candidate sonnet=sonnet-a1,sonnet-a2 --candidate glm=glm ...

Every candidate uses the same test items. The incumbent's two independent
three-sample A/A arms (an A/A test runs the same model and prompt twice, so
any difference between the arms is noise) determine the noise floor. By
default the incumbent is
ranked on both arms pooled; naming one A/A arm (--candidate sonnet=sonnet-a1)
ranks it on that arm alone and reports the pooled reading as an observation.

A/A rules: `two-bar` (default) passes when the non-stretch minimum detectable
effect (MDE) is at most 20 points and the all-item MDE at most 10; `all-item`
passes on the all-item bar alone and reports the non-stretch figure as an
observation.
Raw model answers and engagement details stay in the private sample file.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping

import analyze

AA_RULES = ("two-bar", "all-item")
REFUSAL = re.compile(
    r"^\s*(?:sorry[,!.]?\s*)?(?:i\s+(?:cannot|can't|can’t|won't|will not|am unable to|must decline)"
    r"|i'm\s+unable to|i am\s+unable to)\b",
    re.IGNORECASE,
)


def _refused(row: Mapping[str, Any]) -> bool:
    if row.get("refusal") is not None:
        return bool(row["refusal"])
    raw = row.get("raw") or {}
    if raw.get("refusal"):
        return True
    if (row.get("verdict") or {}).get("admitted"):
        return False
    content = raw.get("content")
    return isinstance(content, str) and bool(REFUSAL.match(content))


def _interval(rates: dict[str, float], folder: dict[str, str]) -> dict[str, Any]:
    values = list(rates.values())
    mean, se, groups = analyze.cr1_se(values, [folder[key] for key in rates])
    half = analyze.t_ppf(0.975, groups - 1) * se if groups >= 2 else float("nan")
    return {"items": len(rates), "clusters": groups, "mean": mean, "se": se,
            "ci95": [mean - half, mean + half]}


def _pool(table: dict, arms: tuple[str, ...], ids: set[str]) -> dict[str, float]:
    pooled = {}
    for item in ids:
        cells = [table.get(arm, {}).get(item) for arm in arms]
        scorable = sum(cell["scorable"] for cell in cells if cell)
        if scorable:
            pooled[item] = sum(cell["passes"] for cell in cells if cell) / scorable
    return pooled


def analyze_rank(items: list[dict], samples: list[dict], candidates: dict[str, tuple[str, ...]], *,
                 incumbent: str, aa: tuple[str, str], k: int,
                 unavailable: dict[str, str] | None = None, aa_rule: str = "two-bar") -> dict[str, Any]:
    """Read once by the chosen A/A rule, keeping an incomplete or invalid arm visible."""
    if aa_rule not in AA_RULES:
        raise ValueError(f"unknown A/A rule {aa_rule!r}; expected one of {AA_RULES}")
    incumbent_arms = candidates.get(incumbent, ())
    if (k < 1 or len(aa) != 2 or aa[0] == aa[1] or not incumbent_arms
            or (incumbent_arms != tuple(aa) and not (len(incumbent_arms) == 1 and incumbent_arms[0] in aa))):
        raise ValueError("the incumbent must name the two ordered A/A arms, or one of them to rank on")
    if not items or len({item["id"] for item in items}) != len(items):
        raise ValueError("items must be nonempty with unique IDs")
    arms = [arm for group in candidates.values() for arm in group]
    if len(arms) != len(set(arms)) or any(not group for group in candidates.values()):
        raise ValueError("each candidate needs distinct, nonempty arms")
    # The A/A reads both incumbent arms even when the incumbent is ranked on one of them.
    arms += [arm for arm in aa if arm not in arms]
    unavailable = unavailable or {}
    if set(unavailable) & set(candidates):
        raise ValueError("a candidate cannot be both attempted and unavailable")
    folder = {item["id"]: item["folder"] for item in items}
    ids = set(folder)
    if len(set(folder.values())) < 2:
        raise ValueError("folder intervals need at least two source folders")
    seen: set[tuple[str, str, int]] = set()
    rows: dict[str, list[dict]] = defaultdict(list)
    for row in samples:
        key = (row["item"], row["arm"], row["sample"])
        if row["item"] not in ids or row["arm"] not in arms or row["folder"] != folder[row["item"]]:
            raise ValueError("sample does not belong to the declared item, folder and arm")
        if key in seen or not isinstance(row["sample"], int) or not 0 <= row["sample"] < k:
            raise ValueError("duplicate or out-of-range sample index")
        if row.get("pass") and not row.get("scorable"):
            raise ValueError("an unscorable response cannot pass")
        seen.add(key)
        rows[row["arm"]].append(row)
    table = analyze.rates(samples)
    sample_arms = {}
    planned = len(items) * k
    for arm in arms:
        arm_rows = rows[arm]
        scorable = sum(bool(row.get("scorable")) for row in arm_rows)
        answered = sum(bool(table.get(arm, {}).get(item, {}).get("scorable")) for item in ids)
        sample_arms[arm] = {
            "planned": planned, "returned": len(arm_rows), "missing": planned - len(arm_rows),
            "scorable": scorable, "scorable_share": scorable / planned,
            "items_with_answer": answered,
            "items_with_fewer_than_k_answers": sum(
                table.get(arm, {}).get(item, {}).get("scorable", 0) < k for item in ids),
            "pass": scorable / planned >= 0.95 and answered == len(items),
        }

    first, second = aa
    core = set()
    floor = saturated = 0
    for item in ids:
        cells = [table.get(arm, {}).get(item) for arm in aa]
        if not all(cell and cell["scorable"] for cell in cells):
            continue
        passes = sum(cell["passes"] for cell in cells)
        scorable = sum(cell["scorable"] for cell in cells)
        if passes == 0:
            floor += 1
        elif passes == scorable:
            saturated += 1
        else:
            core.add(item)
    a1 = _pool(table, (first,), ids)
    a2 = _pool(table, (second,), ids)
    core_pair = analyze.paired({key: a1[key] for key in core}, {key: a2[key] for key in core}, folder)
    all_pair = analyze.paired(a1, a2, folder)
    core_mde = 100 * analyze.mde(core_pair["se"], core_pair["clusters"])
    all_mde = 100 * analyze.mde(all_pair["se"], all_pair["clusters"])
    all_pass = all_mde <= 10
    aa_report = {
        "rule": aa_rule,
        "non_stretch_items": len(core), "floor_items": floor, "saturated_items": saturated,
        "non_stretch": {**core_pair, "mde_points": core_mde, "bar_points": 20,
                        "role": "gate" if aa_rule == "two-bar" else "observation"},
        "all": {**all_pair, "mde_points": all_mde, "bar_points": 10, "role": "gate"},
        "pass": (bool(core) and core_mde <= 20 and all_pass) if aa_rule == "two-bar" else all_pass,
    }

    candidate_rates = {name: _pool(table, group, ids) for name, group in candidates.items()}
    candidate_report = {}
    for name, group in candidates.items():
        candidate_rows = [row for arm in group for row in rows[arm]]
        rates = candidate_rates[name]
        core_rates = {item: rates[item] for item in core if item in rates}
        scorable = sum(bool(row.get("scorable")) for row in candidate_rows)
        charges = [row.get("charge_cost", row.get("cost")) for row in candidate_rows]
        unobserved_retry_attempts = sum(max(int(row.get("attempts") or 1) - 1, 0)
                                        for row in candidate_rows)
        cost_known = not unobserved_retry_attempts and all(value is not None for value in charges) and all(
            row.get("cost_source") in ("provider", "rate") for row in candidate_rows)
        cost = sum(float(value) for value in charges) if cost_known and candidate_rows else None
        headroom = sum(0.20 <= rate <= 0.80 for rate in rates.values())
        answered_per_item = [sum(table.get(arm, {}).get(item, {}).get("scorable", 0) for arm in group)
                             for item in ids]
        candidate_report[name] = {
            "sample_arms": list(group),
            "route_models": sorted({str(row.get("model")) for row in candidate_rows if row.get("model")}),
            "all": _interval(rates, folder),
            "non_stretch": _interval(core_rates, folder),
            "scorable": scorable,
            "scorable_share": scorable / (planned * len(group)),
            "missing_samples": sum(sample_arms[arm]["missing"] for arm in group),
            "items_with_answer": len(rates),
            "items_with_fewer_than_planned_answers": sum(count < k * len(group) for count in answered_per_item),
            "minimum_answers_per_item": min(answered_per_item),
            "mean_answers_per_item": sum(answered_per_item) / len(items),
            "headroom_items": headroom,
            "headroom_share": headroom / len(items),
            "refusals": sum(_refused(row) for row in candidate_rows if row.get("scorable")),
            "provider_errors": sum(not row.get("scorable") for row in candidate_rows),
            "consumer_errors": sum(bool(row.get("consumer_error")) for row in candidate_rows),
            "charged_attempts": sum(int(row.get("attempts") or 1) for row in candidate_rows),
            "unobserved_retry_attempts": unobserved_retry_attempts,
            "prompt_tokens": sum(int(row.get("prompt_tokens") or 0) for row in candidate_rows),
            "completion_tokens": sum(int(row.get("completion_tokens") or 0) for row in candidate_rows),
            "cost_usd": cost,
            "cost_sources": sorted({str(row.get("cost_source") or "unknown") for row in candidate_rows} |
                                   ({"unknown"} if unobserved_retry_attempts else set())),
            "cost_per_scorable_usd": cost / scorable if cost is not None and scorable else None,
        }
    ranking = sorted(candidates, key=lambda name: (
        -(candidate_report[name]["all"]["mean"] if math.isfinite(candidate_report[name]["all"]["mean"])
          else -math.inf), name))
    comparisons = {}
    unresolved = 0
    for left_index, left in enumerate(ranking):
        for right in ranking[left_index + 1:]:
            comparison = analyze.paired(candidate_rates[left], candidate_rates[right], folder)
            comparison["resolved"] = bool(comparison["ci95"][0] > 0 or comparison["ci95"][1] < 0)
            unresolved += not comparison["resolved"]
            comparisons[f"{left}-{right}"] = comparison
    versus_incumbent = {
        name: analyze.paired(candidate_rates[name], candidate_rates[incumbent], folder)
        for name in candidates if name != incumbent
    }
    sensitivity = None
    if tuple(candidates[incumbent]) != tuple(aa):
        pooled_rates = _pool(table, tuple(aa), ids)
        pooled_interval = _interval(pooled_rates, folder)
        means = {name: candidate_report[name]["all"]["mean"] for name in candidates}
        means[incumbent] = pooled_interval["mean"]
        sensitivity = {
            "role": "observation", "arms": list(aa), "all": pooled_interval,
            "ranking_if_pooled": sorted(candidates, key=lambda name: (
                -(means[name] if math.isfinite(means[name]) else -math.inf), name)),
            "versus_incumbent_if_pooled": {
                name: analyze.paired(candidate_rates[name], pooled_rates, folder)
                for name in candidates if name != incumbent},
        }

    headroom_candidates = [
        name for name in ranking if 0.20 <= candidate_report[name]["non_stretch"]["mean"] <= 0.80
        and candidate_report[name]["scorable_share"] >= 0.95
        and candidate_report[name]["items_with_answer"] == len(items)
    ]
    strongest = headroom_candidates[0] if headroom_candidates else None
    eligible = []
    if strongest:
        for name in headroom_candidates:
            if candidate_report[name]["cost_per_scorable_usd"] is None:
                continue
            deficit = analyze.paired(candidate_rates[strongest], candidate_rates[name], folder)
            if not (deficit["mean"] > 0.20 and deficit["ci95"][0] > 0.20):
                eligible.append(name)
    proposed_dev = min(
        eligible, key=lambda name: (candidate_report[name]["cost_per_scorable_usd"], ranking.index(name))
    ) if eligible else None
    sample_gate = all(row["pass"] for row in sample_arms.values())
    result = {
        "schema": "sage-model-ranking-v1",
        "items": len(items), "folders": len(set(folder.values())), "k": k,
        "unavailable": unavailable,
        "sample_arms": sample_arms, "arms": candidate_report, "aa": aa_report,
        "ranking": ranking, "top_two": ranking[:2],
        "pairwise": comparisons, "versus_sonnet": versus_incumbent,
        "unresolved_orderings": unresolved,
        "headroom_candidates": headroom_candidates, "strongest_headroom": strongest,
        "eligible_development_models": eligible, "proposed_dev_model": proposed_dev,
        "gate": {"sample_arms": sample_gate, "aa_detectability": aa_report["pass"],
                 "ready_for_confirmation": sample_gate and aa_report["pass"] and proposed_dev is not None},
        "battery": {"status": "pending", "selected_models": list(dict.fromkeys(
            [*ranking[:2], *([proposed_dev] if proposed_dev else []), incumbent])), "runs": {}},
        "pass": False,
    }
    if sensitivity is not None:
        result["incumbent_sensitivity"] = sensitivity
    return result


def attach_battery(report: dict[str, Any], grade_files: dict[str, list[Path]]) -> None:
    """Join the selected models' three native grades through the existing grader."""
    selected = report["battery"]["selected_models"]
    if set(grade_files) - set(selected):
        raise ValueError("battery grades include a model outside the replay selection")
    grader_path = (Path(__file__).resolve().parents[2] / "sage-chat-sessions" /
                   "scripts" / "grade_battery.py")
    spec = importlib.util.spec_from_file_location("ranking_grade_battery", grader_path)
    grader = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = grader
    spec.loader.exec_module(grader)
    identity: dict[str, str] = {}
    completed: dict[str, dict[str, int]] = {}
    all_valid = True
    for model in selected:
        paths = grade_files.get(model, [])
        if len(paths) != 3:
            report["battery"]["runs"][model] = {"status": "pending", "grades": len(paths)}
            all_valid = False
            continue
        grades = []
        decisions = []
        starts = []
        route_models = report["arms"][model]["route_models"]
        if len(route_models) != 1:
            raise ValueError(f"battery model {model} has no unique replay model ID")
        replay_model = route_models[0]
        for path in paths:
            grade = json.loads(path.read_text(encoding="utf-8"))
            log_path = path.with_name("run-log.jsonl")
            readiness_path = path.with_name("readiness.json")
            log_bytes = log_path.read_bytes()
            if hashlib.sha256(log_bytes).hexdigest() != grade["identity"].get("run_log_sha256"):
                raise ValueError(f"run log does not match grade: {path}")
            events = [json.loads(line) for line in log_bytes.splitlines() if line.strip()]
            readiness = json.loads(readiness_path.read_text(encoding="utf-8"))
            starts.append(bool(
                readiness.get("verdict") == "ready" and readiness.get("route", {}).get("pass") and
                readiness.get("start_state", {}).get("pass") and
                str(readiness.get("container_digest") or "").startswith(
                    str(grade["identity"].get("code_digest") or "missing")) and
                readiness.get("route_model") == replay_model and
                str(grade["identity"].get("route") or "").endswith("/" + replay_model)
            ))
            decisions.append(sum(row.get("event") == "decision" for row in events))
            grades.append(grade)
        aggregate = grader.aggregate(grades)
        current_identity = {key: str(aggregate["identity"][key]) for key in grader.IDENTITY_KEYS if key != "route"}
        if identity and current_identity != identity:
            raise ValueError("selected models have different battery, rubric, grader, protocol or code versions")
        identity = current_identity
        gate = all(starts[index] and grade["gate"]["pass"] and grade["gate"]["tasks"] > 0 and
                   grade["gate"]["card_tasks"] and decisions[index] > 0
                   for index, grade in enumerate(grades))
        all_valid &= gate and len(aggregate["ranked_runs"]) == 3
        completed[model] = {segment: sum(grade["segments"][segment]["success"] for grade in grades)
                            for segment in grades[0]["segments"]}
        report["battery"]["runs"][model] = {
            "status": "valid" if gate else "gate_failed",
            "grade_paths": [str(path) for path in paths],
            "run_labels": aggregate["runs"], "start_ready": starts, "decision_cards": decisions,
            "task_counts": [grade["gate"]["tasks"] for grade in grades],
            "completed_segments": completed[model],
            "progress": aggregate["progress"], "milestones": aggregate["milestones"],
        }
    report["battery"]["status"] = "complete" if all_valid else "incomplete"
    if not all_valid:
        return
    incumbent = "sonnet"
    contenders = [model for model in selected if model != incumbent]
    dominators = [model for model in contenders if all(
        all(completed[model][segment] >= completed[other][segment] for segment in completed[model])
        for other in contenders)]
    report["battery"]["non_sonnet_dominators"] = dominators
    if dominators and incumbent in selected:
        winner = next(model for model in report["ranking"] if model in dominators)
        report["battery"]["confirm_models"] = [incumbent, winner]
        report["battery"]["dev_model"] = report["proposed_dev_model"]
        report["battery"]["pass"] = report["gate"]["ready_for_confirmation"]
        report["pass"] = report["battery"]["pass"]
    else:
        report["battery"]["confirm_models"] = []
        report["battery"]["dev_model"] = None
        report["battery"]["pass"] = False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--items", type=Path, required=True)
    parser.add_argument("--samples", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--candidate", action="append", required=True, help="NAME=ARM[,ARM...]")
    parser.add_argument("--unavailable", action="append", default=[],
                        help="NAME=REASON for a route whose keyed model or policy gate failed")
    parser.add_argument("--incumbent", default="sonnet")
    parser.add_argument("--aa", default="sonnet-a1,sonnet-a2")
    parser.add_argument("--aa-rule", choices=AA_RULES, default="two-bar",
                        help="two-bar: non-stretch <=20 and all-item <=10 points; all-item: all-item <=10 alone")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--grade", action="append", default=[],
                        help="MODEL=GRADE.json, three times per selected model; run-log.jsonl must be beside each")
    args = parser.parse_args(argv)
    candidates = {}
    for spec in args.candidate:
        name, sep, group = spec.partition("=")
        if not sep or not name or not group or name in candidates:
            parser.error("each --candidate must name a unique NAME=ARM[,ARM...]")
        candidates[name] = tuple(group.split(","))
    unavailable = {}
    for spec in args.unavailable:
        name, sep, reason = spec.partition("=")
        if not sep or not name or not reason or name in unavailable:
            parser.error("each --unavailable needs a unique NAME=REASON")
        unavailable[name] = reason
    with args.items.open(encoding="utf-8") as source:
        items = [json.loads(line) for line in source if line.strip()]
    items = [item for item in items if item.get("split") == "test"]
    with args.samples.open(encoding="utf-8") as source:
        samples = [json.loads(line) for line in source if line.strip()]
    result = analyze_rank(items, samples, candidates, incumbent=args.incumbent,
                          aa=tuple(args.aa.split(",")), k=args.k, unavailable=unavailable,
                          aa_rule=args.aa_rule)
    if args.grade:
        grade_files: dict[str, list[Path]] = defaultdict(list)
        for value in args.grade:
            model, sep, path = value.partition("=")
            if not sep or not model or not path:
                parser.error("--grade needs MODEL=PATH")
            grade_files[model].append(Path(path))
        attach_battery(result, grade_files)
    args.out.write_text(json.dumps(analyze._clean(result), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(analyze._clean({key: result[key] for key in (
        "sample_arms", "aa", "ranking", "unresolved_orderings", "proposed_dev_model", "gate",
        "incumbent_sensitivity") if key in result}), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
