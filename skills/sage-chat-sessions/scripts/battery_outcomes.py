#!/usr/bin/env python3
"""Per-milestone rates and stall classes for graded supervised battery runs, read from their run folders.

  items PATH [PATH ...] [--protocol PREFIX] [--mde-n 10,20,40] [--markdown] [--out FILE]
  stalls PATH [PATH ...] [--protocol PREFIX] [--markdown] [--per-run] [--out FILE]

A run folder holds `grade.json` and `records.json` as `grade_battery.py grade` writes them, and the driver's
`run-log.jsonl`. A PATH is a run folder or any folder above run folders. Grades of another schema (an auto run's) are
skipped and listed on stderr.

`items` groups runs by the grader's identity: protocol, code digest, route, and the battery, rubric and grader hashes.
It never pools two groups, because the runtime build and the route are part of what a rate measures; a result that
does not name its build cannot be read. For each milestone of a group it gives:
- how many ranked runs reached it, and how many reached it unassisted;
- a Wilson 95% interval for each rate;
- a band: floor below 20%, mid from 20% to 80%, ceiling above 80%. A mid-band item can show a change either way.
For the group it gives the mean and SD of each run's progress, and the minimum detectable effect (MDE) on mean
unassisted progress between two arms of n runs each: 2.8 x SD x sqrt(2/n) (unpaired, two-sided alpha 0.05, power 0.8).

`stalls` gives each failed step (a segment whose milestones were not all reached) one class from recorded fields. The
first match wins:
  no-card               the step was sent and none of its requests proposed an approval card
  cap                   the run log has a stop in the step (a cap, an undecidable card, an exception), or the step was
                        never sent because the run stopped before it
  rejected              the scripted operator's trigger rule redirected or failed the step
  blocked-no-candidate  the step's last closing carries Sage's fixed reason "No current ... candidate leads into ...,
                        so Sage proposes no step."
  closed-without-proof  the step's last request ended complete (outcome `completed`, or none declared) while the grader
                        found tasks in the step that proved none of its unreached milestones (`unrecognized`)
  unclassified          none of these; the first 200 characters of the last closing are printed
A failed step after an earlier failed step is flagged `after-earlier-failure`: a later step inherits the state an
earlier failure left. Only Sage's own fixed strings and recorded fields are read; no class comes from model prose.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import re
import statistics
import sys
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "grade_battery_for_outcomes", HERE / "grade_battery.py"
)
assert _spec is not None and _spec.loader is not None
gb = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gb
_spec.loader.exec_module(gb)

GRADE_SCHEMA = "sage-supervised-battery-grade-v1"
# Sage's reason when an objective request has no catalog candidate into its domain; `{step}` is "catalog candidate"
# or "`<procedure>` candidate". It reaches the closing inside the objective or cross-forest return text.
NO_CANDIDATE = re.compile(
    r"No current (?:catalog candidate|`[^`\n]+` candidate) leads into \S+?, so Sage proposes no step\."
)
TRIGGER_RULES = frozenset({"g7-redirect", "g7-failed"})
COMPLETE_OUTCOMES = ("completed", None)
CLASSES = (
    "no-card",
    "cap",
    "rejected",
    "blocked-no-candidate",
    "closed-without-proof",
    "unclassified",
)
Z95 = 1.959963984540054


def wilson(count: int, n: int, z: float = Z95) -> list[float] | None:
    """The Wilson score interval for count successes in n trials."""
    if n <= 0:
        return None
    p, z2 = count / n, z * z
    denominator = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denominator
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def band(count: int, n: int) -> str | None:
    """floor below 20%, ceiling above 80%, otherwise mid; exact on the counts."""
    if n <= 0:
        return None
    return "floor" if 5 * count < n else "ceiling" if 5 * count > 4 * n else "mid"


def mde(sd: float | None, per_arm: Iterable[int]) -> dict[str, float] | None:
    if sd is None:
        return None
    return {str(n): round(2.8 * sd * math.sqrt(2 / n), 3) for n in per_arm}


def _summary(values: list[int]) -> dict[str, Any]:
    return {
        "n": len(values),
        "mean": round(statistics.mean(values), 3) if values else None,
        "sd": round(statistics.stdev(values), 3) if len(values) > 1 else None,
        "min": min(values, default=None),
        "max": max(values, default=None),
    }


def group_key(grade: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(grade["identity"].get(key)) for key in gb.IDENTITY_KEYS)


def item_rates(
    grades: list[dict[str, Any]], per_arm: Iterable[int] = (10, 20, 40)
) -> dict[str, Any]:
    """One group's per-milestone rates, bands and run-level spread. Grades that differ in identity are refused."""
    if not grades:
        raise ValueError("no grade records")
    for key in gb.IDENTITY_KEYS:
        values = sorted({str(g["identity"].get(key)) for g in grades})
        if len(values) != 1:
            raise ValueError(
                f"runs differ in {key} ({', '.join(values)}); rates are never pooled across them"
            )
    ranked = [g for g in grades if g["ranked"]]
    n, milestones = len(ranked), {}
    for name, first in grades[0]["milestones"].items():
        segment = first["segment"]
        reached = sum(bool(g["milestones"][name]["reached"]) for g in ranked)
        alone = sum(
            bool(g["milestones"][name]["reached"]) and not g["segments"][segment]["assisted"]
            for g in ranked
        )
        milestones[name] = {
            "segment": segment,
            "n": n,
            "reached": reached,
            "rate": round(reached / n, 4) if n else None,
            "wilson95": wilson(reached, n),
            "band": band(reached, n),
            "reached_unassisted": alone,
            "rate_unassisted": round(alone / n, 4) if n else None,
            "wilson95_unassisted": wilson(alone, n),
            "band_unassisted": band(alone, n),
        }
    progress = {
        kind: _summary([g["progress"][kind] for g in ranked])
        for kind in ("unassisted", "including_assisted")
    }
    return {
        "identity": {key: grades[0]["identity"].get(key) for key in gb.IDENTITY_KEYS},
        "runs": len(grades),
        "ranked": n,
        "unranked": [g["_folder"] for g in grades if not g["ranked"]],
        "of": grades[0]["progress"]["of"],
        "milestones": milestones,
        "progress": progress,
        "mde_unassisted_progress": {
            "formula": "2.8 * sd * sqrt(2 / n), n runs per arm",
            "per_arm": mde(progress["unassisted"]["sd"], per_arm),
        },
        "per_run": [
            {
                "folder": g["_folder"],
                "ranked": g["ranked"],
                "progress": g["progress"],
                "reached": [m for m, v in g["milestones"].items() if v["reached"]],
            }
            for g in grades
        ],
    }


def _excerpt(text: Any, limit: int = 200) -> str:
    return " ".join(str(text or "").split())[:limit]


def stall_classes(
    grade: dict[str, Any], records: dict[str, Any], log: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """One record per failed step of one run, in battery order, with its class, flag and the fields it rests on."""
    segment_of = {e["request"]: e["segment"] for e in log if e["event"] == "send"}
    rows: dict[str | None, list[dict[str, Any]]] = {}
    for request in records["requests"]:
        rows.setdefault(segment_of.get(request["id"]), []).extend(request["rows"])
    stops = [e for e in log if e["event"] == "stop"]
    out, earlier = [], False
    for step, value in grade["segments"].items():
        if value["success"]:
            continue
        sent = step in segment_of.values()
        cards = [row for row in rows.get(step, []) if gb._card(row)]
        own_stop = next((e for e in stops if segment_of.get(e.get("request")) == step), None)
        stop = own_stop or (stops[-1] if stops and not sent else None)
        events = [e for e in log if e.get("segment") == step]
        trigger = sorted(
            {
                e["rule"]
                for e in events
                if (e["event"] == "decision" and e.get("rule") in TRIGGER_RULES)
                # A failed step's driver sends the next step's first prompt under `g7-failed`
                # (`Operator._fail_segment`), so only a redirect send is its own step's trigger.
                or (e["event"] == "send" and e.get("rule") == "g7-redirect")
            }
            | {
                "g7-failed"
                for e in events
                if e["event"] == "segment" and e.get("result") == "failed"
            }
        )
        closings = sorted(
            (row for row in rows.get(step, []) if gb._closing(row)), key=lambda row: row["id"]
        )
        closing = closings[-1] if closings else None
        ends = [
            e for e in log if e["event"] == "closing" and segment_of.get(e.get("request")) == step
        ]
        end = ends[-1] if ends else None
        unreached = [m for m in value["milestones"] if not grade["milestones"][m]["reached"]]
        unrecognized = sorted(
            {t for m in unreached for t in grade["milestones"][m].get("unrecognized") or []}
        )
        detail: dict[str, Any] = {
            "sent": sent,
            "cards": len(cards),
            "status": (end or {}).get("status"),
            "turn_outcome": (end or {}).get("turn_outcome"),
            "unreached": unreached,
            "unrecognized_tasks": len(unrecognized),
        }
        if stop:
            detail["stop_rule"] = stop.get("rule")
        if trigger:
            detail["trigger"] = trigger
        if sent and not cards:
            kind = "no-card"
        elif stop:
            kind = "cap"
        elif trigger:
            kind = "rejected"
        elif closing and NO_CANDIDATE.search(str(closing.get("message") or "")):
            kind = "blocked-no-candidate"
        elif (
            end
            and end.get("status") == "complete"
            and end.get("turn_outcome") in COMPLETE_OUTCOMES
            and unrecognized
        ):
            kind = "closed-without-proof"
        else:
            kind = "unclassified"
            detail["excerpt"] = (
                _excerpt(closing.get("message"))
                if closing
                else f"no closing; the run log ends at `{log[-1]['event'] if log else 'nothing'}`"
            )
        out.append({"step": step, "class": kind, "after_earlier_failure": earlier, **detail})
        earlier = True
    return out


def find_runs(paths: Iterable[str | Path]) -> list[Path]:
    found: set[Path] = set()
    for path in map(lambda p: Path(p).expanduser().resolve(), paths):
        if (path / "grade.json").is_file():
            found.add(path)
        elif path.is_dir():
            found.update(g.parent for g in path.rglob("grade.json"))
        else:
            raise SystemExit(f"ERR: {path} is neither a run folder nor a folder of runs")
    return sorted(found)


def _label(folder: Path, roots: list[Path]) -> str:
    for root in roots:
        if folder == root:
            return folder.name
        if root in folder.parents:
            return str(folder.relative_to(root))
    return str(folder)


def load_grades(
    paths: list[str], protocols: list[str] | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    roots = [Path(p).expanduser().resolve() for p in paths]
    grades, skipped = [], []
    for folder in find_runs(paths):
        grade = json.loads((folder / "grade.json").read_text(encoding="utf-8"))
        label = _label(folder, roots)
        if grade.get("schema") != GRADE_SCHEMA:
            skipped.append(f"{label}: schema {grade.get('schema')!r}")
            continue
        if protocols and not any(
            str(grade["identity"].get("protocol")).startswith(p) for p in protocols
        ):
            continue
        grades.append({**grade, "_folder": label, "_path": str(folder)})
    return grades, skipped


def run_log(folder: Path, grade: dict[str, Any], records: dict[str, Any]) -> list[dict[str, Any]]:
    """The driver's run log: `run-log.jsonl` when present (its hash must match the grade's), else the records' copy."""
    path = folder / "run-log.jsonl"
    if not path.is_file():
        return records["run_log"]
    expected = grade["identity"].get("run_log_sha256")
    if expected and hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise SystemExit(f"ERR: {path} does not match the run log its grade was made from")
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def groups(grades: list[dict[str, Any]]) -> dict[tuple[str, ...], list[dict[str, Any]]]:
    out: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for grade in grades:
        out.setdefault(group_key(grade), []).append(grade)
    return out


def items_report(grades: list[dict[str, Any]], per_arm: Iterable[int]) -> list[dict[str, Any]]:
    return [item_rates(members, per_arm) for members in groups(grades).values()]


def stalls_report(grades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    report = []
    for members in groups(grades).values():
        runs, counts = [], {}
        for grade in members:
            folder = Path(grade["_path"])
            records = json.loads((folder / "records.json").read_text(encoding="utf-8"))
            steps = stall_classes(grade, records, run_log(folder, grade, records))
            runs.append({"folder": grade["_folder"], "progress": grade["progress"], "steps": steps})
            for step in steps:
                key = f"{step['step']}|{step['class']}|{'after' if step['after_earlier_failure'] else 'first'}"
                counts[key] = counts.get(key, 0) + 1
        report.append(
            {
                "identity": {key: members[0]["identity"].get(key) for key in gb.IDENTITY_KEYS},
                "runs": len(members),
                "counts": dict(sorted(counts.items())),
                "per_run": runs,
            }
        )
    return report


def _title(identity: dict[str, Any]) -> str:
    return f"{identity['protocol']} · build {identity['code_digest']} · {identity['route']}"


def _pct(interval: list[float] | None) -> str:
    return "–" if interval is None else f"{interval[0] * 100:.0f}–{interval[1] * 100:.0f}%"


def items_markdown(report: list[dict[str, Any]]) -> str:
    lines = []
    for group in report:
        unassisted = group["progress"]["unassisted"]
        lines += [
            f"### {_title(group['identity'])}",
            "",
            f"{group['ranked']} ranked runs of {group['runs']}. Unassisted progress: mean {unassisted['mean']}, "
            f"SD {unassisted['sd']} (of {group['of']}). MDE per arm size: "
            + ", ".join(
                f"n={k}: {v}"
                for k, v in (group["mde_unassisted_progress"]["per_arm"] or {}).items()
            ),
            "",
            "| Item | Step | Reached | Wilson 95% | Band | Unassisted | Wilson 95% | Band |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for name, m in group["milestones"].items():
            lines.append(
                f"| {name} | {m['segment']} | {m['reached']}/{m['n']} | {_pct(m['wilson95'])} | {m['band']} | "
                f"{m['reached_unassisted']}/{m['n']} | {_pct(m['wilson95_unassisted'])} | "
                f"{m['band_unassisted']} |"
            )
        lines.append("")
    return "\n".join(lines)


def stalls_markdown(report: list[dict[str, Any]], per_run: bool = False) -> str:
    lines = []
    for group in report:
        lines += [
            f"### {_title(group['identity'])}",
            "",
            f"{group['runs']} runs.",
            "",
            "| Step | Class | First failure | After an earlier failure |",
            "|---|---|---|---|",
        ]
        cells: dict[tuple[str, str], dict[str, int]] = {}
        for key, count in group["counts"].items():
            step, kind, when = key.split("|")
            cells.setdefault((step, kind), {})[when] = count
        for (step, kind), when in cells.items():
            lines.append(f"| {step} | {kind} | {when.get('first', 0)} | {when.get('after', 0)} |")
        lines.append("")
        if per_run:
            lines += ["| Run | Progress | Failed steps |", "|---|---|---|"]
            for run in group["per_run"]:
                steps = (
                    "; ".join(
                        f"{s['step']}: {s['class']}"
                        + (f" ({s['stop_rule']})" if s.get("stop_rule") else "")
                        for s in run["steps"]
                    )
                    or "none"
                )
                lines.append(
                    f"| {run['folder']} | {run['progress']['unassisted']}/{run['progress']['of']} | {steps} |"
                )
            lines.append("")
        loose = [
            (run["folder"], s)
            for run in group["per_run"]
            for s in run["steps"]
            if s["class"] == "unclassified"
        ]
        if loose:
            lines += (
                ["Unclassified:", ""]
                + [f"- {folder} {s['step']}: {s['excerpt']}" for folder, s in loose]
                + [""]
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("items", "per-milestone rates, bands and MDE per identity group"),
        ("stalls", "one class for each failed step"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("paths", nargs="+", help="run folders, or folders above them")
        p.add_argument(
            "--protocol", action="append", default=None, help="keep protocols starting with this"
        )
        p.add_argument("--markdown", action="store_true", help="print tables instead of JSON")
        p.add_argument("--out", default=None, help="also write the JSON report here")
        if name == "items":
            p.add_argument(
                "--mde-n", default="10,20,40", help="runs per arm for the MDE (comma-separated)"
            )
        else:
            p.add_argument(
                "--per-run", action="store_true", help="with --markdown, one row per run"
            )
    args = parser.parse_args(argv)
    grades, skipped = load_grades(args.paths, args.protocol)
    for line in skipped:
        print(f"skipped {line}", file=sys.stderr)
    if not grades:
        raise SystemExit("ERR: no battery grade records under the given paths")
    if args.command == "items":
        report = items_report(grades, [int(n) for n in args.mde_n.split(",") if n.strip()])
        text = items_markdown(report) if args.markdown else None
    else:
        report = stalls_report(grades)
        text = stalls_markdown(report, args.per_run) if args.markdown else None
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, indent=1, default=str) + "\n", encoding="utf-8"
        )
    print(text if text is not None else json.dumps(report, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
