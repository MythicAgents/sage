#!/usr/bin/env python3
"""Replay detectability: grow the test pool, set repeats per item, and check a noise run (two identical arms).

  detectability.py sources  --runs DIR [...] --archive-root DIR [...] [--held-out-root DIR ...]
                            [--search-items FILE ...] [--search-splits FILE ...] [--since reset-...] --out sources.json
  detectability.py extend   --v1 V1_DIR --sources sources.json --take N --runs DIR [...] --out NEW_DIR
  detectability.py rescore  --items items.jsonl --samples samples.jsonl [--out rescore.json]
  detectability.py core     --items items.jsonl --samples pilot.jsonl --arm ARM --k 3 --out core.json
  detectability.py depth    --items items.jsonl --core core.json --k-core 16 --k-other 3 --out depth.json
  detectability.py verify   --items items.jsonl --samples samples.jsonl --aa A1,A2 (--depth depth.json | --k K)
                            --model ID --provider-pin TAG --served-by NAME --prompt ID [--sources sources.json --take N]
                            [--core core.json] --max-mde POINTS --out result.json

`sources` proves which archive folder holds each graded battery run: the folder whose Phoenix database holds exactly
the LLM span rows the run's grader recorded (`records.json`, row id and start time), and no others; its decision
records name only the run's channel. A run is eligible when that identity holds, the grade's run-log hash matches and
its gate passed, its route spans passed, the folder sits in no held-out root, and no prompt search's items or splits
name the folder. Eligible runs are listed in chronological order; nothing is dropped silently.

A noise run (an A/A test) sends the same model and prompt as two arms (`--aa A1,A2`), so any difference between
them is noise; its minimum detectable effect (MDE) is the smallest real change that a comparison of two different
arms at the same size would detect.

`extend` writes dataset version 1.1 (never the v1 directory): every v1 item unchanged except for added
`candidate_review` metadata, plus test items from the first N eligible folders that v1 does not hold, extracted and
labelled by v1's own code; those N folders are the frozen set, fixed before any sample is scored. `core` classifies
test items from an independent pilot (rate strictly between 0.2 and 0.8 is core); `depth` gives each item its repeat
count. `verify` checks that the run happened as declared before it reads any estimate: the same items in both arms
at the declared depth, complete scorable output, the pinned model, provider and prompt, a recorded positive consumer
control (every stored verdict re-judges the same) and, with `--sources`, the frozen folder set. Then the equally
weighted mean of paired item differences with its folder-clustered CR1 SE and MDE `(t_0.975,G-1 + t_0.80,G-1) * SE`,
read against `--max-mde`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import analyze  # noqa: E402
import archives  # noqa: E402

CORE_LOW, CORE_HIGH = 0.2, 0.8
CONTINUATION_RULES = {"A-cont", "A-no-cont"}
CANDIDATES = ("continuation_answer", "callbacks_read")


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    with Path(path).open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _dump(path: Path, data: Any) -> None:
    Path(path).write_text(json.dumps(analyze._clean(data), indent=2, sort_keys=True) + "\n", encoding="utf-8")


# ── sources ───────────────────────────────────────────────────────────────────────────────────────────────────────


def run_rows(roots: Iterable[Path]) -> list[dict]:
    """Every graded supervised battery run under `roots` (a folder with run-log.jsonl and grade.json)."""
    out = []
    for root in roots:
        for log in sorted(Path(root).rglob("run-log.jsonl")):
            directory = log.parent
            rows = _jsonl(log)
            start = next((row for row in rows if row.get("event") == "start"), None)
            if start is None or not (directory / "grade.json").exists():
                continue
            out.append({"run": str(directory), "root": str(root), "protocol": start.get("protocol"),
                        "channel": str(start.get("channel")), "start": rows[0]["at"], "end": rows[-1]["at"],
                        "sends": sorted({int(row["request"]) for row in rows
                                         if row.get("event") == "send" and row.get("request") is not None})})
    return sorted(out, key=lambda row: (analyze_time(row["start"]), row["run"]))


def analyze_time(value: str) -> dt.datetime:
    text = str(value).replace(" ", "T")
    parsed = dt.datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def recorded_spans(run_dir: Path) -> set[tuple[int, str]]:
    """(Phoenix row id, start time) of every LLM span the run's grader recorded."""
    data = json.loads((Path(run_dir) / "records.json").read_text(encoding="utf-8"))
    return {(int(span["id"]), str(span["start_time"])) for span in (data.get("phoenix") or {}).get("llm_spans") or []}


def folder_spans(folder: archives.Folder) -> set[tuple[int, str]]:
    spans: set[tuple[int, str]] = set()
    for db in folder.phoenix:
        with archives.connect_ro(db) as connection:
            spans |= {(int(row["id"]), str(row["start_time"]))
                      for row in connection.execute("select id, start_time from spans where span_kind='LLM'")}
    return spans


def folder_chats(folder: archives.Folder) -> dict[str, set[int]]:
    chats: dict[str, set[int]] = defaultdict(set)
    for path in folder.records:
        chat, request = archives.record_key(path)
        chats[str(chat)].add(request)
    return chats


def search_folders(items_files: Iterable[Path], splits_files: Iterable[Path]) -> dict[str, list[str]]:
    """folder name → the prompt-search inputs that name it (an items file's `folder`, or any folder in a splits file:
    a v0-style {split: [folders]} or a v1-style {"units"/"test_folders"/"folder_runs"} map)."""
    named: dict[str, list[str]] = defaultdict(list)
    for path in items_files:
        for folder in sorted({str(row.get("folder")) for row in _jsonl(path) if row.get("folder")}):
            named[folder].append(str(path))
    for path in splits_files:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        folders: set[str] = set()
        for key, value in data.items():
            if key == "units":
                folders |= {unit.split("|", 1)[0] for unit in value}
            elif key == "folder_runs":
                folders |= set(value)
            elif isinstance(value, list):
                folders |= {name for name in value if isinstance(name, str) and archives.FOLDER_RE.match(name)}
        for folder in sorted(folders):
            named[folder].append(str(path))
    return named


def sources(*, runs: list[Path], archive_roots: list[Path], held_out_roots: list[Path], search_items: list[Path],
            search_splits: list[Path], since: str) -> dict[str, Any]:
    folders: list[tuple[archives.Folder, Path]] = []
    for root in archive_roots:
        folders += [(folder, root) for folder in archives.folders(root, since)]
    held_out = {folder.name: str(root) for root in held_out_roots for folder in archives.folders(root, since)}
    spans = {(str(root), folder.name): folder_spans(folder) for folder, root in folders}
    searched = search_folders(search_items, search_splits)
    rows = []
    claimed: dict[str, list[str]] = defaultdict(list)
    for run in run_rows(runs):
        directory = Path(run["run"])
        grade = json.loads((directory / "grade.json").read_text(encoding="utf-8"))
        route = json.loads((directory / "route-spans.json").read_text(encoding="utf-8")) \
            if (directory / "route-spans.json").exists() else {}
        recorded = recorded_spans(directory) if (directory / "records.json").exists() else set()
        holders = [(folder, root) for folder, root in folders if recorded and recorded <= spans[(str(root), folder.name)]]
        checks = {
            "supervised_protocol": str(run["protocol"] or "").startswith("supervised-"),
            "run_log_hash": (grade.get("identity") or {}).get("run_log_sha256") == _sha256(directory / "run-log.jsonl"),
            "gate_pass": bool((grade.get("gate") or {}).get("pass")),
            "route_spans_pass": route.get("pass") is True,
            "recorded_spans": len(recorded),
            "one_folder_holds_them": len(holders) == 1,
        }
        row: dict[str, Any] = {**run, "model": (grade.get("identity") or {}).get("route"), "checks": checks,
                               "folder": None, "archive_root": None}
        if len(holders) == 1:
            folder, root = holders[0]
            chats = folder_chats(folder)
            extra = spans[(str(root), folder.name)] - recorded
            row.update({"folder": folder.name, "archive_root": str(root)})
            checks.update({
                "folder_has_only_its_spans": not extra,
                "records_only_its_channel": set(chats) == {run["channel"]},
                "records_requests_sent": bool(chats.get(run["channel"])) and chats[run["channel"]] <= set(run["sends"]),
                "not_held_out": folder.name not in held_out,
                "not_read_by_search": folder.name not in searched,
            })
            if folder.name in searched:
                row["searched_by"] = searched[folder.name]
            claimed[f"{root}/{folder.name}"].append(run["run"])
        failed = [name for name, value in checks.items() if value is False]
        row["eligible"] = not failed and len(holders) == 1
        row["reasons"] = failed or ([] if row["eligible"] else ["no single folder holds the recorded spans"])
        rows.append(row)
    for row in rows:
        key = f"{row['archive_root']}/{row['folder']}"
        if row["folder"] and len(claimed[key]) > 1:
            row["eligible"] = False
            row["reasons"] = row["reasons"] + [f"folder claimed by {len(claimed[key])} runs"]
    eligible = [row for row in rows if row["eligible"]]
    return {"runs": rows, "eligible_order": [row["folder"] for row in eligible],
            "eligible_runs": [row["run"] for row in eligible], "counts": {
                "runs": len(rows), "eligible": len(eligible),
                "excluded": dict(Counter(reason for row in rows for reason in row["reasons"]))},
            "inputs": {"runs": [str(path) for path in runs], "archive_roots": [str(path) for path in archive_roots],
                       "held_out_roots": [str(path) for path in held_out_roots],
                       "search_items": {str(path): _sha256(path) for path in search_items},
                       "search_splits": {str(path): _sha256(path) for path in search_splits}, "since": since}}


def frozen_folders(sources_data: Mapping[str, Any], take: int) -> list[str]:
    """The first `take` eligible folders in chronological order; refuses a shorter pool."""
    order = list(sources_data["eligible_order"])
    if len(order) < take:
        raise ValueError(f"only {len(order)} eligible folders; the frozen test needs {take}")
    return order[:take]


# ── candidate review metadata (dataset 1.1) ───────────────────────────────────────────────────────────────────────────


def candidate_review(item: Mapping[str, Any]) -> list[str]:
    """The v1 label categories a reviewer disputed that an item falls in (metadata only; v1's labels and scores stand).

    * `continuation_answer`: a continuation item whose answer label is decided by A-cont or A-no-cont (what the next
      recorded handoff did, not the situation at that moment).
    * `callbacks_read`: an item whose `list_callbacks` read is labelled redundant (`oracle_v1` rule R1: the input
      already establishes the callback), though a Supervisor read may be needed to plan."""
    labels = item.get("labels") or {}
    out = []
    if (labels.get("answer") or {}).get("rule") in CONTINUATION_RULES:
        out.append("continuation_answer")
    read = labels.get("read:list_callbacks") or {}
    if read.get("rule") == "R1" and read.get("admissible") is False:
        out.append("callbacks_read")
    return out


def candidate_counts(items: list[dict], samples: list[dict], arms: Iterable[str]) -> dict[str, Any]:
    """Items and responses per candidate category, reported apart from the v1 estimate."""
    category = {item["id"]: candidate_review(item) for item in items}
    out: dict[str, Any] = {}
    for name in CANDIDATES:
        ids = {key for key, values in category.items() if name in values}
        move = "answer" if name == "continuation_answer" else "read:list_callbacks"
        out[name] = {"items": len(ids), "responses": {arm: sum(
            1 for row in samples if row["arm"] == arm and row["item"] in ids and row.get("scorable")
            and row.get("move_class") == move) for arm in arms}}
    return out


# ── extend: dataset version 1.1 (v1 plus new test items) ──────────────────────────────────────────────────────────────


def extend(*, v1: Path, sources_path: Path, take: int, runs: list[Path], out: Path) -> dict[str, Any]:
    import build_v1
    import consumer
    import extract
    import oracle_v1
    if out.resolve() == v1.resolve() or out.exists():
        raise ValueError("--out must be a new directory, never v1's")
    data = json.loads(sources_path.read_text(encoding="utf-8"))
    chosen = frozen_folders(data, take)
    by_folder = {row["folder"]: row for row in data["runs"] if row["eligible"]}
    v1_items = _jsonl(v1 / "items.jsonl")
    v1_test = sorted({item["folder"] for item in v1_items if item["split"] == "test"})
    v1_folders = {item["folder"] for item in v1_items}
    missing_v1 = [name for name in v1_test if name not in chosen]
    if missing_v1:
        raise ValueError(f"v1 test folders outside the frozen pool: {missing_v1[:5]}")
    stored = sorted(set(chosen) & (v1_folders - set(v1_test)))
    if stored:
        raise ValueError(f"frozen test folders already in v1 train or val: {stored[:5]}")
    new = [name for name in chosen if name not in v1_folders]
    battery = build_v1.runs_under(runs)
    roots: dict[str, list[str]] = defaultdict(list)
    for name in new:
        roots[by_folder[name]["archive_root"]].append(name)
    since = min(new) if new else "reset-99999999-9999"
    handoffs: list[dict] = []
    excluded: list[dict] = []
    counts: Counter = Counter()
    folders: list[archives.Folder] = []
    for root, names in sorted(roots.items()):
        found, _controls, dropped, extract_counts = extract.extract(Path(root), since, consumer.REPO, only=set(names))
        handoffs += [dict(item, source="new") for item in found]
        excluded += [dict(row, item_kind="handoff") for row in dropped]
        counts.update({f"handoff:{key}": value for key, value in extract_counts.items()})
        folders += [folder for folder in archives.folders(Path(root), since) if folder.name in names]
    mismatched = []
    for folder in folders:
        mapped = build_v1.run_of(folder, battery)
        if mapped is None or Path(mapped["path"]) != Path(by_folder[folder.name]["run"]):
            mismatched.append(folder.name)
    if mismatched:
        raise ValueError(f"the build's time mapping disagrees with span identity for {mismatched[:5]}")
    answers, answer_excluded, answer_counts = build_v1.answer_items(folders, battery,
                                                                     extract.prompt_versions(consumer.REPO))
    excluded += answer_excluded
    counts.update({f"answer:{key}": value for key, value in answer_counts.items()})
    added = [oracle_v1.label_item(item) for item in handoffs + answers]
    for item in added:
        item["split"] = "test"
        item["stratum"] = build_v1.stratum_of(item)
    items = [dict(item, candidate_review=candidate_review(item)) for item in v1_items]
    items += [dict(item, candidate_review=candidate_review(item)) for item in added]
    ids = Counter(item["id"] for item in items)
    if any(count > 1 for count in ids.values()):
        raise ValueError(f"duplicate item ids: {[key for key, count in ids.items() if count > 1][:5]}")
    out.mkdir(parents=True)
    items.sort(key=lambda item: item["id"])
    _write_jsonl(out / "items.jsonl", items)
    _write_jsonl(out / "labels.jsonl", ({"id": item["id"], "item_kind": item["item_kind"], "rule": item.get("rule"),
                                         "labels": item["labels"], "admissible": item["admissible"],
                                         "split": item["split"], "stratum": item["stratum"],
                                         "candidate_review": item["candidate_review"]} for item in items))
    _write_jsonl(out / "excluded.jsonl", excluded)
    test = [item for item in items if item["split"] == "test"]
    summary = {
        "dataset": "replay oracle v1.1 (v1 labels and scoring; candidate_review is metadata)",
        "v1": str(v1), "v1_items_sha256": _sha256(v1 / "items.jsonl"), "v1_labels_sha256": _sha256(v1 / "labels.jsonl"),
        "sources": str(sources_path), "sources_sha256": _sha256(sources_path), "take": take,
        "test_folders": chosen, "new_folders": new, "items": len(items),
        "by_split": dict(Counter(item["split"] for item in items)),
        "test_by_kind": dict(Counter(item["item_kind"] for item in test)),
        "test_folders_with_items": len({item["folder"] for item in test}),
        "test_folders_without_items": sorted(set(chosen) - {item["folder"] for item in test}),
        "candidate_review_test_items": {name: sum(1 for item in test if name in item["candidate_review"])
                                        for name in CANDIDATES},
        "counts": dict(sorted(counts.items())),
        "labels_sha256": _sha256(out / "labels.jsonl"),
    }
    _dump(out / "summary.json", summary)
    return summary


# ── rescore: the recorded consumer control ────────────────────────────────────────────────────────────────────────


def rescore(items: list[dict], samples: list[dict]) -> dict[str, Any]:
    """Re-judge every stored scorable sample's raw response with today's scorer; count verdicts that differ. A
    positive control is a stored passing response that still passes; a negative control is an empty response."""
    import consumer
    import score
    by_id = {item["id"]: item for item in items}
    changed, checked, positives, consumer_errors = [], 0, 0, 0
    for row in samples:
        if not row.get("scorable") or row["item"] not in by_id or row.get("consumer_error"):
            consumer_errors += int(bool(row.get("consumer_error")))
            continue
        raw = row.get("raw") or {}
        judged = score.judge_item(by_id[row["item"]], consumer.message_from_response(
            {"role": "assistant", "content": raw.get("content"), "tool_calls": raw.get("tool_calls"),
             "refusal": raw.get("refusal")}))
        checked += 1
        if bool(judged["pass"]) != bool(row.get("pass")) or judged.get("move_class") != row.get("move_class") or \
                judged.get("failure_class") != row.get("failure_class"):
            changed.append({"item": row["item"], "arm": row["arm"], "sample": row["sample"],
                            "stored": [row.get("pass"), row.get("move_class"), row.get("failure_class")],
                            "now": [judged["pass"], judged.get("move_class"), judged.get("failure_class")]})
        positives += int(bool(row.get("pass")) and bool(judged["pass"]))
    negative = [score.judge_item(item, consumer.message_from_response({"role": "assistant", "content": ""}))["pass"]
                for item in list(by_id.values())[:5]]
    return {"checked": checked, "changed": len(changed), "changed_rows": changed[:50], "positives": positives,
            "stored_consumer_errors": consumer_errors, "empty_response_fails": not any(negative),
            "pass": checked > 0 and not changed and positives > 0 and not any(negative)}


# ── pilot core and depth ──────────────────────────────────────────────────────────────────────────────────────────


def core(items: list[dict], samples: list[dict], *, arm: str, k: int) -> dict[str, Any]:
    """Core items from an independent pilot arm: every item needs k scorable samples; rate in (0.2, 0.8) is core."""
    ids = sorted(item["id"] for item in items)
    pilot = [row for row in samples if row["arm"] == arm and row["item"] in set(ids)]
    table = analyze.rates(pilot).get(arm, {})
    # Complete = one scorable sample at each index below k. A failed call that `--retry-unscorable` re-sent keeps its
    # unscorable row (its charge counts); it does not make the item incomplete.
    scored: dict[str, list[int]] = {}
    for row in pilot:
        if row.get("scorable"):
            scored.setdefault(row["item"], []).append(int(row["sample"]))
    incomplete = [key for key in ids if sorted(scored.get(key, [])) != list(range(k))]
    rates = {key: table[key]["rate"] for key in ids if key not in incomplete}
    core_ids = sorted(key for key, rate in rates.items() if CORE_LOW < rate < CORE_HIGH)
    return {"arm": arm, "k": k, "items": len(ids), "complete": not incomplete, "incomplete": incomplete,
            "core": core_ids, "core_share": len(core_ids) / len(ids) if ids else None,
            "rates": dict(Counter(round(rate, 4) for rate in rates.values())),
            "items_sha256": hashlib.sha256("\n".join(ids).encode()).hexdigest()}


def depth(items: list[dict], core_ids: Iterable[str], *, k_core: int, k_other: int) -> dict[str, int]:
    core_set = set(core_ids)
    unknown = core_set - {item["id"] for item in items}
    if unknown:
        raise ValueError(f"core ids not in the items: {sorted(unknown)[:5]}")
    return {item["id"]: (k_core if item["id"] in core_set else k_other) for item in sorted(items, key=lambda i: i["id"])}


# ── verify: did the run happen as declared, then the estimate ─────────────────────────────────────────────────────────


def verify(items: list[dict], samples: list[dict], *, aa: tuple[str, str], k_of: Mapping[str, int], model: str,
           provider_pin: str, served_by: str, prompt: str, max_mde: float, folders: list[str] | None = None,
           core_ids: Iterable[str] | None = None, control: Mapping[str, Any] | None = None) -> dict[str, Any]:
    ids = {item["id"] for item in items}
    folder = {item["id"]: item["folder"] for item in items}
    rows = [row for row in samples if row["arm"] in aa]
    gate: dict[str, Any] = {}
    # Same items in both arms, nothing outside the frozen set.
    seen = {arm: {row["item"] for row in rows if row["arm"] == arm} for arm in aa}
    gate["same_items_both_arms"] = seen[aa[0]] == seen[aa[1]] == ids
    gate["depth_declared_for_every_item"] = set(k_of) == ids
    # Declared depth, complete scorable output, one row per (item, arm, sample).
    # A retried key keeps its unscorable rows (their calls count); only one scorable row per key is allowed.
    keys = Counter((row["item"], row["arm"], int(row["sample"])) for row in rows if row.get("scorable"))
    duplicates = [key for key, count in keys.items() if count > 1]
    incomplete = []
    for key in sorted(ids):
        for arm in aa:
            want = set(range(int(k_of.get(key, 0))))
            got = {int(row["sample"]) for row in rows if row["item"] == key and row["arm"] == arm and row.get("scorable")}
            if got != want:
                incomplete.append({"item": key, "arm": arm, "want": len(want), "scorable": len(got)})
    gate["no_duplicate_samples"] = not duplicates
    gate["complete_at_declared_depth"] = not incomplete
    # Pinned identity. Every row, failed calls included, was requested with the pinned model, pin and prompt. Every
    # scorable row was served by the pinned backend. A failed call kept beside its retry has no provider payload
    # (served_by None); a failed call served by another backend still fails the gate.
    scored = [row for row in rows if row.get("scorable")]
    identity = Counter((row.get("model"), row.get("provider_pin"), row.get("served_by"), row.get("prompt")) for row in scored)
    requested = Counter((row.get("model"), row.get("provider_pin"), row.get("prompt")) for row in rows)
    failed_backends = Counter(row.get("served_by") for row in rows if not row.get("scorable"))
    every = Counter((row.get("model"), row.get("provider_pin"), row.get("served_by"), row.get("prompt")) for row in rows)
    gate["identity"] = {"expected": [model, provider_pin, served_by, prompt],
                        "observed": [[*key, count] for key, count in every.most_common()],
                        "observed_scorable": [[*key, count] for key, count in identity.most_common()],
                        "requested": [[*key, count] for key, count in requested.most_common()],
                        "unscorable_served_by": [[key, count] for key, count in failed_backends.most_common()]}
    gate["pinned_identity"] = (bool(scored) and set(identity) == {(model, provider_pin, served_by, prompt)}
                               and set(requested) == {(model, provider_pin, prompt)}
                               and set(failed_backends) <= {served_by, None})
    if folders is not None:
        # Every item comes from the frozen folders; a frozen folder that yielded no test item is reported.
        gate["frozen_folders"] = bool(folder) and set(folder.values()) <= set(folders)
        gate["folder_count"] = len(set(folders))
        gate["frozen_folders_without_items"] = sorted(set(folders) - set(folder.values()))
    if control is not None:
        gate["positive_consumer_control"] = bool(control.get("pass"))
    gate_pass = all(value for name, value in gate.items() if isinstance(value, bool))
    out: dict[str, Any] = {"gate": gate, "gate_pass": gate_pass, "incomplete": incomplete[:50],
                           "duplicates": [list(key) for key in duplicates[:50]],
                           "items": len(ids), "folders": len(set(folder.values())),
                           "depth": dict(Counter(k_of.values()))}
    if core_ids is not None:
        core_set = set(core_ids) & ids
        out["core_items"] = len(core_set)
        out["core_share"] = len(core_set) / len(ids) if ids else None
    table = analyze.rates(rows)
    out["calls"] = {arm: sum(cell["n"] for cell in table.get(arm, {}).values()) for arm in aa}
    out["cost"] = {arm: round(sum(cell["cost"] for cell in table.get(arm, {}).values()), 4) for arm in aa}
    out["prompt_tokens"] = {arm: sum(cell["prompt_tokens"] for cell in table.get(arm, {}).values()) for arm in aa}
    out["candidate_review"] = candidate_counts(items, rows, aa)
    if not gate_pass:
        out["verdict"] = "not run"
        return out
    rate = {arm: {key: cell["rate"] for key, cell in table[arm].items() if cell["rate"] is not None} for arm in aa}
    diff = analyze.paired(rate[aa[0]], rate[aa[1]], folder)
    mde_points = 100 * analyze.mde(diff["se"], diff["clusters"])
    out["estimate"] = {**diff, "mean_points": 100 * diff["mean"], "mde_points": mde_points,
                       "arm_means": {arm: sum(rate[arm].values()) / len(rate[arm]) for arm in aa}}
    out["max_mde_points"] = max_mde
    out["mde_pass"] = mde_points <= max_mde
    out["verdict"] = "pass" if out["mde_pass"] else "fail"
    return out


# ── command line ──────────────────────────────────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("sources")
    p.add_argument("--runs", type=Path, action="append", required=True)
    p.add_argument("--archive-root", type=Path, action="append", required=True)
    p.add_argument("--held-out-root", type=Path, action="append", default=[])
    p.add_argument("--search-items", type=Path, action="append", default=[])
    p.add_argument("--search-splits", type=Path, action="append", default=[])
    p.add_argument("--since", default="reset-20261203-0000")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("extend")
    p.add_argument("--v1", type=Path, required=True)
    p.add_argument("--sources", type=Path, required=True)
    p.add_argument("--take", type=int, required=True)
    p.add_argument("--runs", type=Path, action="append", required=True)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("rescore")
    p.add_argument("--items", type=Path, required=True)
    p.add_argument("--samples", type=Path, required=True)
    p.add_argument("--out", type=Path)
    p = sub.add_parser("core")
    p.add_argument("--items", type=Path, required=True)
    p.add_argument("--samples", type=Path, required=True)
    p.add_argument("--arm", required=True)
    p.add_argument("--k", type=int, required=True)
    p.add_argument("--split", default="test")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("depth")
    p.add_argument("--items", type=Path, required=True)
    p.add_argument("--core", type=Path, required=True)
    p.add_argument("--k-core", type=int, required=True)
    p.add_argument("--k-other", type=int, required=True)
    p.add_argument("--split", default="test")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("verify")
    p.add_argument("--items", type=Path, required=True)
    p.add_argument("--samples", type=Path, required=True)
    p.add_argument("--split", default="test")
    p.add_argument("--aa", required=True)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--depth", type=Path)
    group.add_argument("--k", type=int)
    p.add_argument("--model", required=True)
    p.add_argument("--provider-pin", required=True)
    p.add_argument("--served-by", required=True)
    p.add_argument("--prompt", required=True)
    p.add_argument("--sources", type=Path)
    p.add_argument("--take", type=int)
    p.add_argument("--core", type=Path)
    p.add_argument("--control", type=Path, help="a `rescore` result for these samples (the positive control)")
    p.add_argument("--max-mde", type=float, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "sources":
        result = sources(runs=args.runs, archive_roots=args.archive_root, held_out_roots=args.held_out_root,
                         search_items=args.search_items, search_splits=args.search_splits, since=args.since)
        _dump(args.out, result)
        print(json.dumps(result["counts"], indent=1, sort_keys=True))
        return 0
    if args.command == "extend":
        summary = extend(v1=args.v1, sources_path=args.sources, take=args.take, runs=args.runs, out=args.out)
        print(json.dumps({key: summary[key] for key in ("items", "by_split", "test_by_kind", "test_folders_with_items",
                                                        "candidate_review_test_items")}, indent=1, sort_keys=True))
        return 0
    items = [item for item in _jsonl(args.items) if args.command == "rescore" or item.get("split") == args.split]
    if args.command == "depth":
        core_ids = json.loads(args.core.read_text(encoding="utf-8"))["core"]
        _dump(args.out, depth(items, core_ids, k_core=args.k_core, k_other=args.k_other))
        return 0
    samples = _jsonl(args.samples)
    if args.command == "rescore":
        result = rescore(items, samples)
        if args.out:
            _dump(args.out, result)
        print(json.dumps({key: result[key] for key in ("checked", "changed", "positives", "empty_response_fails",
                                                       "pass")}, sort_keys=True))
        return 0 if result["pass"] else 1
    if args.command == "core":
        result = core(items, samples, arm=args.arm, k=args.k)
        _dump(args.out, result)
        print(json.dumps({key: result[key] for key in ("items", "complete", "core_share")}, sort_keys=True))
        return 0 if result["complete"] else 1
    k_of = {key: int(value) for key, value in json.loads(args.depth.read_text(encoding="utf-8")).items()} \
        if args.depth else {item["id"]: args.k for item in items}
    folders = frozen_folders(json.loads(args.sources.read_text(encoding="utf-8")), args.take) if args.sources else None
    if folders is not None:
        items = [item for item in items if item["folder"] in set(folders)]
    core_ids = json.loads(args.core.read_text(encoding="utf-8"))["core"] if args.core else None
    control = json.loads(args.control.read_text(encoding="utf-8")) if args.control else None
    result = verify(items, samples, aa=tuple(args.aa.split(",")), k_of=k_of, model=args.model,
                    provider_pin=args.provider_pin, served_by=args.served_by, prompt=args.prompt,
                    max_mde=args.max_mde, folders=folders, core_ids=core_ids, control=control)
    result["inputs"] = {"items": str(args.items), "items_sha256": _sha256(args.items), "samples": str(args.samples),
                        "samples_sha256": _sha256(args.samples)}
    _dump(args.out, result)
    print(json.dumps({key: result.get(key) for key in ("gate_pass", "verdict", "items", "folders")} |
                     {"mde_points": (result.get("estimate") or {}).get("mde_points"),
                      "mean_points": (result.get("estimate") or {}).get("mean_points")}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
