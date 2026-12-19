#!/usr/bin/env python3
"""Run the Sage offline test suite.

There is exactly one tier: no exclusions, no tier argument to get wrong, and a green run means the
tree is green.

Rejected successor-portfolio suites freeze hash contracts that describe older product bytes, so they
can never go green against current source and would make the unfiltered command permanently red.
They are rejected *evaluation evidence*, and `AGENTS.md` § Repository map and artifacts names
`.sage_history/` as the home for exactly that, so they live under
`.sage_history/evaluation/architecture-policy/rejected-successor-portfolios/`, preserved
append-only, out of the product tree.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[3]
TEST_ROOT = REPO_ROOT / "Payload_Type" / "sage" / "tests"
# Repository hygiene (portability, privacy, build context) lives outside the Sage suite because it
# tests the repo rather than the product. It still runs here — a guard nobody executes is not a guard.
HYGIENE_ROOT = REPO_ROOT / "tests" / "repo_hygiene"
# The operator skills carry their own tests (reset, bootstrap, live-runner and governor tooling).
# Outside this tier they gate nothing, and the skills drift out from under the workflow while the
# product suite stays green. "One tier, no exclusions" is only true with this root included.
SKILLS_ROOT = REPO_ROOT / "skills"
DEV_REQUIREMENTS = REPO_ROOT / "Payload_Type" / "sage" / "requirements-dev.txt"


# Memory. Measured on a 15 GiB development host: each xdist worker grows to about 2.2 GiB over the run (3 workers
# peaked at 7.9 GiB) and the controller to about 1.2 GiB. Budgeting 1.5 GiB per worker and nothing for the controller
# let the default parallel run exhaust the host's memory beside Mythic and Sage, and 2 GiB per worker chose 4 workers
# with 12 GiB free, which reached the pass's 9.3 GiB cap. Workers are sized from MemAvailable less a reserve, and from
# the headroom of any cgroup limit the runner already runs under.
WORKER_MEMORY_BYTES = 5 * 2**29          # 2.5 GiB per xdist worker
CONTROLLER_MEMORY_BYTES = 5 * 2**28      # 1.25 GiB for the controller, or for the whole serial pass's own overhead
RESERVED_MEMORY_BYTES = 2 * 2**30        # left for everything else running on the host
MEMINFO = Path("/proc/meminfo")
PROC_CGROUP = Path("/proc/self/cgroup")
CGROUP_ROOT = Path("/sys/fs/cgroup")
OOM_SCORE_ADJ = Path("/proc/self/oom_score_adj")
# The suite is the most expendable process on a development host: if memory runs out, the kernel should end a test
# worker rather than an editor, an agent harness or the lab stack. Unprivileged processes may raise their own value;
# children inherit it.
SUITE_OOM_SCORE_ADJ = 1000
SCOPE_UNIT_PREFIX = "sage-offline-suite"


def available_memory_bytes(meminfo: Path = MEMINFO) -> int | None:
    """The kernel's MemAvailable estimate, or None where it cannot be read (non-Linux hosts)."""
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def cgroup_headroom_bytes(proc_cgroup: Path = PROC_CGROUP, cgroup_root: Path = CGROUP_ROOT) -> int | None:
    """The least room left under any cgroup v2 `memory.max` from this process's cgroup up to the root, or None."""
    try:
        line = next(item for item in proc_cgroup.read_text().splitlines() if item.startswith("0::"))
    except (OSError, StopIteration):
        return None
    node = cgroup_root / line[3:].strip().lstrip("/")
    headroom = None
    while True:
        try:
            limit = (node / "memory.max").read_text().strip()
            if limit != "max":
                room = int(limit) - int((node / "memory.current").read_text().strip())
                headroom = room if headroom is None else min(headroom, room)
        except (OSError, ValueError):
            pass
        if node == cgroup_root or node.parent == node:
            return headroom
        node = node.parent


def memory_budget(available: int | None, headroom: int | None = None) -> int | None:
    """Bytes the suite may use: MemAvailable less the reserve, no more than a cgroup limit leaves; None if unknown."""
    budgets = [b for b in (None if available is None else available - RESERVED_MEMORY_BYTES, headroom) if b is not None]
    return min(budgets) if budgets else None


def default_workers(budget: int | None, cores: int | None) -> int:
    """Parallel workers: one per core, but no more than the memory budget holds beside the controller."""
    cores = max(1, cores or 1)
    if budget is None:
        return cores
    return max(1, min(cores, (budget - CONTROLLER_MEMORY_BYTES) // WORKER_MEMORY_BYTES))


def memory_cap(budget: int | None) -> int | None:
    """The cap on each pass's memory: the budget, but never below what one worker and the controller need."""
    if budget is None:
        return None
    return max(budget, CONTROLLER_MEMORY_BYTES + WORKER_MEMORY_BYTES)


def raise_oom_score(path: Path = OOM_SCORE_ADJ, target: int = SUITE_OOM_SCORE_ADJ) -> int | None:
    """Raise this process's OOM score adjustment to `target` (inherited by pytest and its workers); None if unable."""
    try:
        current = int(path.read_text().strip())
        if current < target:
            path.write_text(str(target))
            return target
        return current
    except (OSError, ValueError):
        return None


def scope_prefix(cap: int, unit: str) -> list[str]:
    """Run the following command in its own transient systemd user scope, capped at `cap` bytes without swap.

    When the cap is reached the kernel ends a process in the scope and systemd stops the whole scope (OOMPolicy=stop),
    so the run fails at once instead of thrashing the host, and nothing outside the scope is touched."""
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
            "-p", f"MemoryMax={cap}", "-p", "MemorySwapMax=0", "-p", "OOMPolicy=stop", "--"]


def memory_scope_available() -> bool:
    """Whether this host can start a memory-capped systemd user scope (not, for example, inside a sandbox)."""
    if not sys.platform.startswith("linux") or shutil.which("systemd-run") is None:
        return False
    probe = [*scope_prefix(CONTROLLER_MEMORY_BYTES, f"{SCOPE_UNIT_PREFIX}-probe-{os.getpid()}"), "true"]
    try:
        return subprocess.run(probe, capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def gib(n: int) -> str:
    return f"{n / 2**30:.1f} GiB"


def _chooses_workers(pytest_args: list[str]) -> bool:
    return any(arg in ("-n", "--numprocesses") or arg.startswith(("-n", "--numprocesses=")) for arg in pytest_args)


def command_for(pytest_args: list[str], *, parallel: bool = False, workers: int | str = "auto") -> list[str]:
    """The pytest command; with `parallel` it runs on `workers` processes unless the caller picks `-n`."""
    args = list(pytest_args) or ["-q"]
    command = [sys.executable, "-m", "pytest", str(TEST_ROOT), str(HYGIENE_ROOT), str(SKILLS_ROOT),
               # /tmp is often RAM (tmpfs): keep only failed tests' tmp_path folders (pytest's default keeps all).
               # A caller's own `-o tmp_path_retention_policy=...` comes later and wins.
               "-o", "tmp_path_retention_policy=failed"]
    if parallel and not _chooses_workers(args):
        command.extend(["-n", str(workers)])
    command.extend(args)
    return command


def pass_commands(pytest_args: list[str], *, parallel: bool = False, workers: int | str = "auto") -> list[list[str]]:
    """The run as one or two pytest commands.

    Parallel (the default when pytest-xdist is installed) is a parallel pass over everything not marked `serial`,
    then a serial pass over the timing-sensitive rest; both cover every test. Without `parallel` it is one
    single-process run of everything (`--serial`, or no xdist). A caller who picks `-n` or `-m` gets exactly one
    command with those choices."""
    args = list(pytest_args) or ["-q"]
    if not parallel or _chooses_workers(args) or "-m" in args:
        return [command_for(args, parallel=parallel, workers=workers)]
    return [command_for([*args, "-m", "not serial"], parallel=True, workers=workers),
            command_for([*args, "-m", "serial"], parallel=False)]


def pytest_missing_message() -> str | None:
    """Return actionable guidance if this interpreter has no pytest, else None.

    Without this the subprocess emits a bare `No module named pytest`, which gives no hint that
    test dependencies live in a manifest separate from the runtime one — a fresh venv built from
    requirements.txt alone reaches exactly that dead end.
    """
    if importlib.util.find_spec("pytest") is not None:
        return None
    return (
        f"pytest is not installed in {sys.executable}\n\n"
        "Test dependencies are declared separately from runtime ones, because the container image\n"
        "installs only requirements.txt. Install both with:\n\n"
        f"  {sys.executable} -m pip install -r {DEV_REQUIREMENTS}\n"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    # Accepted and ignored so muscle memory and older handoff docs that say `… supported` keep
    # working rather than dying on an argparse error the reader has to go decode.
    parser.add_argument(
        "tier",
        nargs="?",
        choices=("supported",),
        help=argparse.SUPPRESS,
    )
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    parser.add_argument("--print-command", action="store_true")
    parser.add_argument("--serial", action="store_true",
                        help="Run everything in one process instead of the default parallel pass then serial pass.")
    parser.add_argument("--parallel", action="store_true",
                        help="Require the parallel run (the default); fail rather than fall back without pytest-xdist.")
    parser.add_argument("--no-memory-cap", action="store_true",
                        help="Do not run each pass in a memory-capped systemd user scope (the default where available).")
    return parser


WRAPPER_OPTIONS = ("supported", "--print-command", "--parallel", "--serial", "--no-memory-cap")


def split_args(argv: list[str]) -> tuple[set[str], list[str]]:
    """(wrapper options, pytest_args). Wrapper options come first; everything after them goes to pytest
    unparsed, so pytest options such as `-q`, `-k` or `-n 0` pass through without a separator."""
    rest = list(argv)
    options: set[str] = set()
    while rest and rest[0] in WRAPPER_OPTIONS:
        options.add(rest.pop(0))
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return options, rest


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv in (["-h"], ["--help"]):
        build_parser().print_help()
        return 0
    options, pytest_args = split_args(argv)
    if {"--parallel", "--serial"} <= options:
        print("choose --parallel or --serial, not both", file=sys.stderr)
        return 2
    have_xdist = importlib.util.find_spec("xdist") is not None
    if "--parallel" in options and not have_xdist:
        print(f"--parallel needs pytest-xdist; install the dev requirements:\n"
              f"  {sys.executable} -m pip install -r {DEV_REQUIREMENTS}", file=sys.stderr)
        return 1
    parallel = "--serial" not in options and have_xdist
    if "--serial" not in options and not have_xdist:
        print("pytest-xdist is not installed; running every test in one process", file=sys.stderr)
    budget = memory_budget(available_memory_bytes(), cgroup_headroom_bytes())
    workers = default_workers(budget, os.cpu_count())
    if parallel and not _chooses_workers(pytest_args):
        if workers < 2 and "--parallel" not in options:
            parallel = False
            print("not enough free memory for parallel workers; running every test in one process", file=sys.stderr)
        elif workers < (os.cpu_count() or 1):
            print(f"free memory caps the parallel pass at {workers} workers (pass -n to choose)", file=sys.stderr)
    commands = pass_commands(pytest_args, parallel=parallel, workers=workers)
    cap = memory_cap(budget)
    units: list[str | None] = [None] * len(commands)
    if cap is not None and "--no-memory-cap" not in options:
        if memory_scope_available():
            units = [f"{SCOPE_UNIT_PREFIX}-{os.getpid()}-{index}" for index in range(len(commands))]
            commands = [scope_prefix(cap, unit) + command for unit, command in zip(units, commands)]
            print(f"each pass runs in a systemd user scope capped at {gib(cap)} without swap; "
                  "reaching the cap ends the pass (--no-memory-cap to run uncapped)", file=sys.stderr)
        else:
            print("no systemd user scope here, so the suite runs without a memory cap", file=sys.stderr)
    for command in commands:
        print(" ".join(command), flush=True)
    if "--print-command" in options:
        return 0
    missing = pytest_missing_message()
    if missing is not None:
        print(missing, file=sys.stderr)
        return 1
    raise_oom_score()
    worst = 0
    for index, command in enumerate(commands):
        code = subprocess.run(command, cwd=REPO_ROOT, check=False).returncode
        # Exit 5 means "no tests collected": expected for the serial pass when a filter selects none of them.
        if code == 5 and index > 0:
            code = 0
        if code < 0:
            print(ended_by_signal(-code, units[index], cap), file=sys.stderr)
            code = 128 - code
        worst = worst or code
    return worst


def ended_by_signal(signum: int, unit: str | None, cap: int | None) -> str:
    """Explain a pass that a signal ended; a memory cap ending it looks like any other kill from outside."""
    try:
        name = signal.Signals(signum).name
    except ValueError:
        name = f"signal {signum}"
    message = f"pytest was ended by {name}"
    if unit is not None and cap is not None:
        message += (f"; if it reached the {gib(cap)} memory cap, `journalctl --user -u {unit}.scope` shows oom-kill. "
                    "Stop the lab stack or other large processes before rerunning, rather than raising the cap")
    return message


if __name__ == "__main__":
    raise SystemExit(main())
