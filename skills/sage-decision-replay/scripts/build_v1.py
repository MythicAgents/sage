#!/usr/bin/env python3
"""Build replay oracle v1 (read-only over archives; no model calls). B1 v0's files are read, never written.

  build_v1.py --v0 DATASET_DIR --flywheel ITEMS.jsonl --archive-root DIR [--archive-root DIR ...]
              --since reset-YYYYMMDD-HHMM --runs DIR [--runs DIR ...] --test-runs DIR --out DIR [--seed 306]

Items: B1 v0's stored handoff items and the flywheel's, unchanged except for their v1 labels; new handoff items from
archive folders neither holds (v0's own `extract.extract`); and answer items: a recorded Supervisor answer that ended
its request, kept by rule E1 (a completed answer the run's battery grade credits), E2 (a blocked or checkpoint answer
right after Sage's refusal or the operator's rejection) or C1 (a conversational answer with no delegation or guarded
action before it). Every other answer is excluded with its reason. Labels come from `oracle_v1` and read the item only.

Split: test is every item from a folder whose run is under `--test-runs` (folders no search has read). Train and val
are dealt by chat request within each (lane, worker or `answer`, item kind) stratum, seeded, to 46.7% val.

Writes into --out: `items.jsonl` (v1 items with split and labels), `labels.jsonl`, `splits.json`, `excluded.jsonl`,
`summary.json` and the operator's spot-check sheet (`spot-check.md`, `spot-check.json`).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import archives  # noqa: E402
import consumer  # noqa: E402
import extract  # noqa: E402
import oracle_v1  # noqa: E402

SEED = 306
VAL_SHARE = 0.467                       # B1's 35:40 val:train
SPOT_PER_RULE = 5
SPOT_RULES = ("A-gen", "A-cont", "A-no-turn", "A-no-repair", "A-no-cont", "R1", "R2", "C1")
JOIN_CHARS = 120
STEP_KINDS = {"brief", "scope_rejected", "guarded_action"}
REFUSALS = {("brief", "rejected"), ("guarded_action", "rejected"), ("guarded_action", "denied"),
            ("guarded_action", "declined")}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _utc(value: str) -> dt.datetime:
    """A run-log `at` (ISO with offset) or a Phoenix start time (UTC, no offset) as an aware UTC datetime."""
    text = str(value).replace(" ", "T")
    parsed = dt.datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


# ── runs and grades ───────────────────────────────────────────────────────────────────────────────────────────────


def runs_under(roots: Iterable[Path]) -> list[dict]:
    """Every supervised battery run (a `run-log.jsonl`) under `roots`: window, channel, request→segment and text, and
    the grade's segment success when a `grade.json` sits beside it."""
    out = []
    for root in roots:
        for log in sorted(Path(root).rglob("run-log.jsonl")):
            rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            start = next((row for row in rows if row.get("event") == "start"), None)
            if start is None:
                continue
            requests = {int(row["request"]): {"segment": row.get("segment"), "text": row.get("text")}
                        for row in rows if row.get("event") == "send" and row.get("request") is not None}
            grade_path = log.parent / "grade.json"
            grade = json.loads(grade_path.read_text(encoding="utf-8")) if grade_path.exists() else None
            out.append({"path": str(log.parent), "root": str(root), "channel": str(start.get("channel")),
                        "start": _utc(start["at"]), "end": _utc(rows[-1]["at"]), "requests": requests,
                        "graded": grade is not None,
                        "segments": {name: bool(value.get("success")) for name, value in
                                     ((grade or {}).get("segments") or {}).items()}})
    return out


def first_supervisor_span(folder: archives.Folder) -> dt.datetime | None:
    starts = []
    for db in folder.phoenix:
        for span in archives.llm_spans(db):
            starts.append(_utc(span["start_time"]))
            break
    return min(starts) if starts else None


def run_of(folder: archives.Folder, runs: list[dict], slack_seconds: int = 600) -> dict | None:
    """The latest-started run whose window (plus `slack_seconds` after its last event) holds the folder's first
    Supervisor span (the run's own chat); None when no run does."""
    first = first_supervisor_span(folder)
    if first is None:
        return None
    started = [run for run in runs if run["start"] <= first]
    if not started:
        return None
    run = max(started, key=lambda row: row["start"])
    return run if first <= run["end"] + dt.timedelta(seconds=slack_seconds) else None


# ── answer items ──────────────────────────────────────────────────────────────────────────────────────────────────


def _answer_text(message: Any) -> str:
    calls = list(message.tool_calls or [])
    if calls:
        return str((calls[0].get("args") or {}).get("final_response") or "")
    return oracle_v1._text(message.content)


def _final_response(events: list[dict]) -> tuple[int, str] | None:
    for index, event in enumerate(events):
        if event.get("kind") == "final_response" and not event.get("projected"):
            return index, str(event.get("content") or "")
    return None


def answer_rule(*, outcome: str, lane: str, events: list[dict], final_index: int, run: dict | None, chat: str,
                request: int) -> tuple[str | None, str]:
    """(rule or None, exclusion reason) for one recorded answer that ended request `request`."""
    before = events[:final_index]
    if outcome == "completed":
        if run is None or not run["graded"]:
            reason = "completed with no battery grade for its run"
        elif run["channel"] != chat or request not in run["requests"]:
            reason = "grade not mapped to the request"
        else:
            sent = run["requests"][request]
            first_input = next((str(event.get("content") or "") for event in before
                                if event.get("kind") == "operator_input"), "")
            if _norm(sent.get("text")) != _norm(first_input):
                reason = "grade not mapped to the request (operator input differs)"
            elif run["segments"].get(str(sent.get("segment"))):
                return "E1", ""
            else:
                reason = "completed without a credited segment"
        if lane != consumer.CONVERSATIONAL:
            return None, reason
    if outcome in ("blocked", "checkpoint"):
        steps = [event for event in before if event.get("kind") in STEP_KINDS]
        last = steps[-1] if steps else None
        if last is not None and (last.get("kind") == "scope_rejected"
                                 or (last.get("kind"), last.get("phase")) in REFUSALS):
            return "E2", ""
        if lane != consumer.CONVERSATIONAL:
            return None, f"{outcome} answer not right after a refusal or rejection"
    if lane == consumer.CONVERSATIONAL:
        worked = any(event.get("kind") == "delegation" or event.get("kind") == "guarded_action"
                     or (event.get("kind"), event.get("phase")) == ("brief", "accepted") for event in before)
        return ("C1", "") if not worked else (None, "conversational answer after delegation or a guarded action")
    return None, "supervised answer with no declared outcome" if not outcome else f"{outcome} answer not kept"


def answer_items(folders: list[archives.Folder], runs: list[dict], versions: dict[str, str]
                 ) -> tuple[list[dict], list[dict], Counter]:
    """Recorded Supervisor answers that ended their request, joined to their request record (by the delivered text)
    and kept by E1, E2 or C1, with the consumer state rebuilt as at a brief (`extract.moment_state`)."""
    items: list[dict] = []
    excluded: list[dict] = []
    counts: Counter = Counter()
    for folder in folders:
        run = run_of(folder, runs)
        records: dict[str, list[tuple[int, list[dict]]]] = defaultdict(list)
        for path in folder.records:
            chat, request = archives.record_key(path)
            records[str(chat)].append((request, archives.record_events(path)))
        for chat in records:
            records[chat].sort(key=lambda item: item[0])
        candidates: dict[tuple[str, int], list[tuple[dict, dict]]] = defaultdict(list)
        for db in folder.phoenix:
            tools = archives.tool_spans(db)
            for span in archives.llm_spans(db):
                attributes = span["attributes"]
                llm = attributes.get("llm") or {}
                message = consumer.message_from_phoenix(llm.get("output_messages") or [])
                move = oracle_v1.move_of(message)
                if move["class"] != oracle_v1.ANSWER:
                    continue
                counts["answers"] += 1
                session = (attributes.get("session") or {}).get("id", "")
                chat = extract._chat_of(session)
                base = {"folder": folder.name, "span_start": span["start_time"], "span_id": span["span_id"],
                        "model": llm.get("model_name"), "move_detail": move["detail"],
                        "outcome": move.get("outcome", "")}

                def drop(reason: str) -> None:
                    excluded.append({**base, "item_kind": "answer", "reason": reason})
                    counts[f"excluded:{reason}"] += 1

                if llm.get("model_name") in extract.SCRIPTED_MODELS:
                    drop("scripted model")
                    continue
                key = _norm(_answer_text(message))[:JOIN_CHARS]
                if not key:
                    drop("reuse of the worker's answer: no text to join")
                    continue
                messages = extract.openai_messages(llm.get("input_messages") or [])
                plain_user = [str(row.get("content")) for row in messages if row.get("role") == "user"
                              and not row.get("name")]
                hits = []
                for request, events in records.get(chat, []):
                    final = _final_response(events)
                    if final and key in _norm(final[1]):
                        hits.append((request, events, final[0]))
                if len(hits) > 1:
                    last_plain = plain_user[-1] if plain_user else None
                    hits = [hit for hit in hits if next((str(event.get("content") or "") for event in hit[1]
                                                         if event.get("kind") == "operator_input"), None) == last_plain]
                if not hits:
                    drop("did not end its request (no delivered final response holds it)")
                    continue
                if len(hits) > 1:
                    drop("ambiguous join")
                    continue
                request, events, final_index = hits[0]
                candidates[(chat, request)].append(({**base, "chat": chat, "request": request, "events": events,
                                                     "final_index": final_index, "messages": messages,
                                                     "session": session, "span": span, "tools": tools,
                                                     "llm": llm}, move))
        for (chat, request), joined in candidates.items():
            joined.sort(key=lambda pair: pair[0]["span_start"])
            for earlier, _move in joined[:-1]:
                reason = "a later answer ended the request"
                excluded.append({key: earlier[key] for key in ("folder", "span_start", "span_id", "model",
                                                               "move_detail", "outcome")}
                                | {"item_kind": "answer", "reason": reason})
                counts[f"excluded:{reason}"] += 1
            row, move = joined[-1]
            base = {key: row[key] for key in ("folder", "span_start", "span_id", "model", "move_detail", "outcome")}
            events, final_index = row["events"], row["final_index"]
            lane = extract.request_lane(events)
            if lane == consumer.OBJECTIVE:
                excluded.append({**base, "item_kind": "answer", "reason": "auto lane"})
                counts["excluded:auto lane"] += 1
                continue
            state, inputs = extract.moment_state(
                folder=folder, chat_records=records[chat], chat=chat, request=request, events=events,
                position=final_index, span=row["span"], session=row["session"], tools=row["tools"],
                messages=row["messages"], lane=lane)
            if not inputs:
                excluded.append({**base, "item_kind": "answer", "reason": "state gap: no operator input"})
                counts["excluded:state gap"] += 1
                continue
            rule, reason = answer_rule(outcome=move.get("outcome", ""), lane=lane, events=events,
                                       final_index=final_index, run=run, chat=chat, request=request)
            if rule is None:
                excluded.append({**base, "item_kind": "answer", "lane": lane, "reason": reason})
                counts[f"excluded:{reason}"] += 1
                continue
            llm = row["llm"]
            invocation = json.loads(llm.get("invocation_parameters") or "{}")
            items.append({
                "id": f"{folder.name}:{row['span_id']}", **{k: base[k] for k in ("folder", "span_start", "span_id",
                                                                                   "model")},
                "worker": "", "chat": chat, "request_id": f"chat:{chat}:request:{request}", "lane": lane,
                "input": {"messages": row["messages"], "tools": invocation.get("tools") or [],
                          "parameters": extract.call_parameters(invocation)},
                "prompt_slot": extract.prompt_slot(row["messages"], versions),
                "state": state.to_json(),
                "candidates_partial": bool(state.candidates),
                "recorded": {"move": move["detail"], "outcome": move.get("outcome", ""),
                             "final_response": str(events[final_index].get("content") or "")[:2000],
                             "output": json.loads(json.dumps(llm.get("output_messages") or []))},
                "oracle": {"kind": f"answer_{rule}"},
                "item_kind": oracle_v1.ANSWER, "rule": rule,
                "battery_run": run["path"] if run and rule == "E1" else None,
            })
            counts[f"kept:{rule}"] += 1
    return items, excluded, counts


# ── split ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def unit_of(item: dict) -> str:
    return f"{item['folder']}|{item['request_id']}"


def stratum_of(item: dict) -> str:
    if item.get("item_kind") == oracle_v1.ANSWER:
        return f"{item['lane']}|answer|{item['rule']}"
    return f"{item['lane']}|{item['worker']}|{item['oracle']['kind']}"


def deal(items: list[dict], test_folders: set[str], seed: int = SEED) -> tuple[dict[str, str], list[dict]]:
    """unit → split. Test units are fixed by folder; other units are dealt stratum by stratum (smallest first), each
    stratum's unassigned requests shuffled by `seed` and each put where the stratum's val share lands closest to
    VAL_SHARE (ties to train). A stratum with one request goes to train and is listed."""
    split: dict[str, str] = {}
    for item in items:
        if item["folder"] in test_folders:
            split[unit_of(item)] = "test"
    pool = [item for item in items if unit_of(item) not in split]
    by_stratum: dict[str, list[dict]] = defaultdict(list)
    for item in pool:
        by_stratum[stratum_of(item)].append(item)
    rng = random.Random(seed)
    singles = []
    for stratum in sorted(by_stratum, key=lambda name: (len(by_stratum[name]), name)):
        rows = by_stratum[stratum]
        size: Counter = Counter(unit_of(item) for item in rows)
        if len(size) == 1:
            unit = next(iter(size))
            split.setdefault(unit, "train")
            singles.append({"stratum": stratum, "unit": unit, "split": split[unit]})
            continue
        tally = Counter({"val": 0, "train": 0})
        for unit, count in size.items():
            if unit in split:
                tally[split[unit]] += count
        open_units = sorted(unit for unit in size if unit not in split)
        rng.shuffle(open_units)
        for unit in open_units:
            total = tally["val"] + tally["train"] + size[unit]
            as_val = abs((tally["val"] + size[unit]) / total - VAL_SHARE)
            as_train = abs(tally["val"] / total - VAL_SHARE)
            choice = "val" if as_val < as_train else "train"
            split[unit] = choice
            tally[choice] += size[unit]
    return split, singles


# ── spot-check sheet ──────────────────────────────────────────────────────────────────────────────────────────────


def rule_of(item: dict, rule: str) -> tuple[bool, bool]:
    """(the rule decided a label of this item, that label admits)."""
    for label in item["labels"].values():
        if label.get("rule") == rule:
            return True, bool(label.get("admissible"))
    return False, False


def spot_sample(items: list[dict], seed: int = SEED) -> dict[str, list[str]]:
    """Up to SPOT_PER_RULE item IDs per rule-basis rule, drawn by `seed` from item IDs only. For R1 and R2, whose
    label sits on every item, the rule's admitting decisions are drawn first and refusals fill the rest."""
    rng = random.Random(seed)
    out: dict[str, list[str]] = {}
    for rule in SPOT_RULES:
        decided = sorted(item["id"] for item in items if rule_of(item, rule)[0])
        if rule in ("R1", "R2"):
            positive = sorted(item["id"] for item in items if rule_of(item, rule) == (True, True))
            chosen = rng.sample(positive, min(SPOT_PER_RULE, len(positive)))
            rest = sorted(set(decided) - set(positive))
            chosen += rng.sample(rest, min(SPOT_PER_RULE - len(chosen), len(rest)))
        else:
            chosen = rng.sample(decided, min(SPOT_PER_RULE, len(decided)))
        out[rule] = chosen
    return out


def _last_sage_record(item: dict) -> str:
    for row in reversed(item["input"]["messages"]):
        content = str(row.get("content") or "")
        if row.get("role") == "user" and (row.get("name") == "Sage" or content.startswith(oracle_v1.CONTINUATION)):
            return content
    return ""


def spot_sheet(items: list[dict], sample: dict[str, list[str]]) -> str:
    by_id = {item["id"]: item for item in items}
    lines = ["# Replay oracle v1 — spot-check of `rule`-basis labels", "",
             "Private. For each item, mark **agree** or **disagree** with the label (and why, if you disagree). The",
             "sample was drawn from item IDs only (seed 306), before any arm was scored. Pass rule (f): >= 90% agree",
             "overall and no rule with more than 1 disagreement.", ""]
    for rule, ids in sample.items():
        lines += [f"## {rule} — {oracle_v1.RULES[rule]}", ""]
        if not ids:
            lines += ["(no item carries this rule)", ""]
        for number, item_id in enumerate(ids, 1):
            item = by_id[item_id]
            decided = next(label for label in item["labels"].values() if label.get("rule") == rule)
            inputs = [str(text) for _revision, text in item["state"]["operator_inputs"]]
            record = _last_sage_record(item)
            lines += [f"### {rule}.{number} `{item_id}`", "",
                      f"- Lane `{item['lane']}`, item kind `{item['item_kind']}`"
                      + (f", recorded worker `{item['worker']}`, v0 oracle `{item['oracle']['kind']}`"
                         if item["item_kind"] == oracle_v1.HANDOFF else f", answer rule `{item.get('rule')}`"),
                      f"- Label: **{'admissible' if decided['admissible'] else 'not admissible'}**"
                      f" (rule {rule}, basis {decided['basis']})"
                      + (f"; reference callback `{decided.get('callback')}`" if rule == "R1" else ""),
                      f"- Operator input (current request): {json.dumps(inputs[-1][:500] if inputs else '')}",
                      "- Last Sage record before the decision:", "", "```text",
                      (record[:900] + (" …" if len(record) > 900 else "")) or "(none)", "```", "",
                      "Mark: [ ] agree  [ ] disagree — ", ""]
    return "\n".join(lines) + "\n"


# ── build ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def archive_folders(roots: list[Path], since: str, until: str | None = None
                    ) -> tuple[list[archives.Folder], dict[str, Path]]:
    """Folders from `since` to `until` (inclusive) across roots, deduplicated by name (the first root holding a name
    wins). `until` keeps a build off a folder a reset may still be writing."""
    seen: dict[str, Path] = {}
    out = []
    for root in roots:
        for folder in archives.folders(root, since):
            if folder.name in seen or (until is not None and folder.name > until):
                continue
            seen[folder.name] = root
            out.append(folder)
    return sorted(out, key=lambda folder: folder.name), seen


def build(args: argparse.Namespace) -> dict:
    v0 = [dict(item, source="v0") for item in _jsonl(args.v0 / "items.jsonl")]
    flywheel = [dict(item, source="flywheel") for item in _jsonl(args.flywheel)]
    b1_folders = {folder for names in json.loads((args.v0 / "splits.json").read_text()).values() for folder in names}
    stored_folders = b1_folders | {item["folder"] for item in flywheel}
    folders, roots = archive_folders(args.archive_root, args.since, args.until)
    runs = runs_under(args.runs)
    test_runs = [run for run in runs if Path(run["path"]).is_relative_to(args.test_runs)]
    folder_runs = {folder.name: run_of(folder, runs) for folder in folders}
    test_folders = {name for name, run in folder_runs.items() if run is not None and run in test_runs}
    new_folders = {folder.name for folder in folders} - stored_folders
    counts: Counter = Counter()
    new_handoffs: list[dict] = []
    excluded: list[dict] = []
    for root in args.archive_root:
        wanted = {name for name in new_folders if roots[name] == root}
        if not wanted:
            continue
        found, _controls, dropped, extract_counts = extract.extract(root, args.since, consumer.REPO, only=wanted)
        new_handoffs += [dict(item, source="new") for item in found]
        excluded += [dict(row, item_kind="handoff") for row in dropped]
        counts.update({f"handoff:{key}": value for key, value in extract_counts.items()})
    versions = extract.prompt_versions(consumer.REPO)
    answers, answer_excluded, answer_counts = answer_items(folders, runs, versions)
    excluded += answer_excluded
    counts.update({f"answer:{key}": value for key, value in answer_counts.items()})
    items = [oracle_v1.label_item(item) for item in v0 + flywheel + new_handoffs + answers]
    ids = Counter(item["id"] for item in items)
    if any(count > 1 for count in ids.values()):
        raise SystemExit(f"duplicate item ids: {[key for key, count in ids.items() if count > 1][:5]}")
    stale_test = [item["id"] for item in items if item["folder"] in test_folders and item["source"] != "new"
                  and item.get("item_kind") != oracle_v1.ANSWER]
    if stale_test:
        raise SystemExit(f"a stored item sits in a test folder: {stale_test[:5]}")
    split, singles = deal(items, test_folders, args.seed)
    for item in items:
        item["split"] = split[unit_of(item)]
        item["stratum"] = stratum_of(item)
    args.out.mkdir(parents=True, exist_ok=True)
    items.sort(key=lambda item: item["id"])
    _write_jsonl(args.out / "items.jsonl", items)
    _write_jsonl(args.out / "labels.jsonl", ({"id": item["id"], "item_kind": item["item_kind"],
                                              "rule": item.get("rule"), "labels": item["labels"],
                                              "admissible": item["admissible"], "split": item["split"],
                                              "stratum": item["stratum"]} for item in items))
    _write_jsonl(args.out / "excluded.jsonl", excluded)
    sample = spot_sample(items, args.seed)
    (args.out / "spot-check.json").write_text(json.dumps(sample, indent=2) + "\n", encoding="utf-8")
    (args.out / "spot-check.md").write_text(spot_sheet(items, sample), encoding="utf-8")
    splits = {"units": dict(sorted(split.items())), "test_folders": sorted(test_folders),
              "single_request_strata": singles,
              "folder_runs": {name: run["path"] if run else None for name, run in sorted(folder_runs.items())}}
    (args.out / "splits.json").write_text(json.dumps(splits, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = summarize(items, counts, test_folders, stored_folders, new_folders, singles)
    summary["labels_sha256"] = hashlib.sha256((args.out / "labels.jsonl").read_bytes()).hexdigest()
    summary["seed"] = args.seed
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def summarize(items: list[dict], counts: Counter, test_folders: set[str], stored_folders: set[str],
              new_folders: set[str], singles: list[dict]) -> dict:
    by = lambda key: dict(sorted(Counter(key(item) for item in items).items()))  # noqa: E731
    answer_admitting = [item for item in items if oracle_v1.ANSWER in item["admissible"]]
    strata_by_split: dict[str, set[str]] = defaultdict(set)
    for item in items:
        strata_by_split[item["split"]].add(item["stratum"])
    units_by_split: dict[str, set[str]] = defaultdict(set)
    for item in items:
        units_by_split[item["split"]].add(unit_of(item))
    missing = sorted(stratum for stratum in strata_by_split["test"]
                     if stratum not in strata_by_split["train"] or stratum not in strata_by_split["val"])
    return {
        "items": len(items), "counts": dict(sorted(counts.items())),
        "by_source": by(lambda item: item["source"] if item["item_kind"] == oracle_v1.HANDOFF else "answer"),
        "by_split": by(lambda item: item["split"]),
        "by_split_kind": by(lambda item: f"{item['split']}|{item['item_kind']}"),
        "answer_rules": by(lambda item: item["labels"][oracle_v1.ANSWER]["rule"]),
        "read_rules": {rule: sum(1 for item in items if rule_of(item, rule) == (True, True)) for rule in ("R1", "R2")},
        "strata": by(lambda item: f"{item['split']}|{item['stratum']}"),
        "folders": {"test": sorted(test_folders), "new": sorted(new_folders), "stored": len(stored_folders)},
        "c_answer_admitting": {"total": len(answer_admitting),
                               "by_split": dict(Counter(item["split"] for item in answer_admitting))},
        "c_pass": len(answer_admitting) >= 50 and all(
            any(item["split"] == name for item in answer_admitting) for name in ("train", "val", "test")),
        "d_test_strata_missing_train_or_val": missing,
        "d_units_in_train_and_val": sorted(units_by_split["train"] & units_by_split["val"]),
        "d_test_folders_stored": sorted(test_folders & stored_folders),
        "single_request_strata": singles,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--v0", type=Path, required=True, help="B1 v0's dataset directory (read only)")
    parser.add_argument("--flywheel", type=Path, required=True, help="the flywheel's items.jsonl (read only)")
    parser.add_argument("--archive-root", type=Path, action="append", required=True)
    parser.add_argument("--since", default="reset-20261203-0000")
    parser.add_argument("--until", help="the last folder name to read (inclusive)")
    parser.add_argument("--runs", type=Path, action="append", required=True,
                        help="a directory holding battery runs (run-log.jsonl, grade.json)")
    parser.add_argument("--test-runs", type=Path, required=True, help="the runs whose folders form the test split")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args(argv)
    args.runs = [path.resolve() for path in args.runs]
    args.test_runs = args.test_runs.resolve()
    if args.out.resolve() in (args.v0.resolve(), args.flywheel.resolve().parent):
        parser.error("--out must be a new directory, never v0's")
    summary = build(args)
    print(json.dumps({key: summary[key] for key in ("items", "by_split", "by_split_kind", "answer_rules",
                                                    "read_rules", "c_answer_admitting", "c_pass",
                                                    "d_test_strata_missing_train_or_val", "labels_sha256")},
                     indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
