import importlib.util
from pathlib import Path
import shutil
import signal
import subprocess
import sys

import pytest


SCRIPT = (Path(__file__).resolve().parents[3] / "skills" / "sage-focused-capability-tests" / "scripts"
          / "run_offline_suite.py")
SPEC = importlib.util.spec_from_file_location("run_offline_suite", SCRIPT)
runner = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(runner)


@pytest.mark.parametrize("argv, expected", [
    ([], (set(), [])),
    (["-q", "-k", "foo"], (set(), ["-q", "-k", "foo"])),               # pytest options need no separator
    (["supported", "-q"], ({"supported"}, ["-q"])),                     # legacy tier word is accepted
    (["--parallel", "--print-command", "-n", "0"], ({"--parallel", "--print-command"}, ["-n", "0"])),
    (["--", "--print-command"], (set(), ["--print-command"])),          # after --, everything belongs to pytest
    (["--serial", "-q"], ({"--serial"}, ["-q"])),
])
def test_wrapper_options_come_first_and_the_rest_goes_to_pytest(argv, expected):
    assert runner.split_args(argv) == expected


def test_the_default_run_is_one_serial_command_over_every_test():
    (command,) = runner.pass_commands(["-q"])
    pytest_args = command[command.index("pytest") + 1:]
    assert "-n" not in pytest_args and "-m" not in pytest_args


def test_parallel_run_is_a_parallel_pass_then_a_serial_pass_over_every_test():
    parallel, serial = runner.pass_commands(["-q"], parallel=True)

    assert parallel[-5:] == ["-n", "auto", "-q", "-m", "not serial"]
    assert serial[-3:] == ["-q", "-m", "serial"] and "-n" not in serial[serial.index("pytest") + 1:]
    assert not any(item.startswith("--ignore") for item in parallel + serial)


@pytest.mark.parametrize("args", [["-n", "0"], ["-n4"], ["--numprocesses=2"], ["-m", "slow"]])
def test_a_caller_choosing_workers_or_markers_gets_exactly_one_command(args):
    (command,) = runner.pass_commands(args, parallel=True)
    assert command[-len(args):] == args
    assert command.count("-n") <= 1


def test_without_xdist_the_suite_runs_once_serially():
    (command,) = runner.pass_commands(["-q"], parallel=False)
    pytest_args = command[command.index("pytest") + 1:]
    assert "-n" not in pytest_args and "-m" not in pytest_args


GiB = 2**30


def _printed_commands(monkeypatch, capsys, argv, *, xdist: bool, available: int | None = 64 * GiB, cores: int = 6,
                      scope: bool = False, headroom: int | None = None):
    monkeypatch.setattr(runner, "available_memory_bytes", lambda: available)
    monkeypatch.setattr(runner, "cgroup_headroom_bytes", lambda: headroom)
    monkeypatch.setattr(runner, "memory_scope_available", lambda: scope)
    monkeypatch.setattr(runner.os, "cpu_count", lambda: cores)
    real = runner.importlib.util.find_spec
    monkeypatch.setattr(runner.importlib.util, "find_spec",
                        lambda name, *a: (object() if xdist else None) if name == "xdist" else real(name, *a))
    code = runner.main(["--print-command", *argv])
    out = capsys.readouterr()
    return code, [line.split() for line in out.out.splitlines() if line.strip()], out.err


def test_the_gate_is_the_parallel_run_when_xdist_is_installed(monkeypatch, capsys):
    code, commands, _ = _printed_commands(monkeypatch, capsys, [], xdist=True)
    assert code == 0 and len(commands) == 2
    assert " ".join(commands[0]).endswith("-n 6 -q -m not serial")
    assert " ".join(commands[1]).endswith("-q -m serial") and "-n" not in commands[1]


def test_serial_runs_everything_in_one_process(monkeypatch, capsys):
    code, commands, _ = _printed_commands(monkeypatch, capsys, ["--serial"], xdist=True)
    assert code == 0 and len(commands) == 1
    pytest_args = commands[0][commands[0].index("pytest") + 1:]
    assert "-n" not in pytest_args and "-m" not in pytest_args


def test_without_xdist_the_default_falls_back_to_one_process_and_says_so(monkeypatch, capsys):
    code, commands, err = _printed_commands(monkeypatch, capsys, [], xdist=False)
    assert code == 0 and len(commands) == 1
    assert "-n" not in commands[0][commands[0].index("pytest") + 1:]
    assert "pytest-xdist is not installed" in err


def test_requiring_parallel_without_xdist_fails_instead_of_falling_back(monkeypatch, capsys):
    code, commands, err = _printed_commands(monkeypatch, capsys, ["--parallel"], xdist=False)
    assert code == 1 and commands == [] and "needs pytest-xdist" in err


def test_parallel_and_serial_together_is_refused(monkeypatch, capsys):
    code, commands, _ = _printed_commands(monkeypatch, capsys, ["--parallel", "--serial"], xdist=True)
    assert code == 2 and commands == []


# Budgets changed with the measured sizes (workers about 2.2 GiB, budgeted at 2.5; controller about 1.25 GiB): the old
# 1.5 GiB per worker with no controller share let a parallel run exhaust a 15 GiB host, and 2 GiB chose 4 workers with
# 12 GiB free, which reached the memory cap.
@pytest.mark.parametrize("available, headroom, cores, expected", [
    (64 * GiB, None, 6, 6),      # plenty of memory: one worker per core
    (12 * GiB, None, 6, 3),      # lab stack stopped: (12 - 2 - 1.25) / 2.5 GiB; 4 workers reached the cap
    (9.5 * GiB, None, 6, 2),     # the host that ran out of memory at 5 workers under the old sizing
    (7 * GiB, None, 6, 1),       # Mythic + Sage up: too little for two workers
    (1 * GiB, None, 6, 1),       # below the reserve never yields zero or a negative count
    (None, None, 6, 6),          # no MemAvailable (non-Linux): cores only
    (64 * GiB, 6 * GiB, 6, 1),   # already inside a 6 GiB cgroup limit: the limit sizes the run
    (None, 6 * GiB, 6, 1),
    (8 * GiB, 64 * GiB, 6, 1),   # the smaller of MemAvailable and the cgroup headroom sizes the run
    (64 * GiB, None, None, 1),
])
def test_workers_are_the_core_count_capped_by_the_memory_budget(available, headroom, cores, expected):
    assert runner.default_workers(runner.memory_budget(available, headroom), cores) == expected


def test_low_memory_caps_the_parallel_pass_and_says_so(monkeypatch, capsys):
    code, commands, err = _printed_commands(monkeypatch, capsys, [], xdist=True, available=10 * GiB)
    assert code == 0 and " ".join(commands[0]).endswith("-n 2 -q -m not serial")
    assert "caps the parallel pass at 2 workers" in err


def test_too_little_memory_for_two_workers_runs_in_one_process(monkeypatch, capsys):
    code, commands, err = _printed_commands(monkeypatch, capsys, [], xdist=True, available=3 * GiB)
    assert code == 0 and len(commands) == 1
    assert "-n" not in commands[0][commands[0].index("pytest") + 1:]
    assert "not enough free memory" in err


def test_a_caller_choosing_workers_is_not_capped(monkeypatch, capsys):
    code, commands, err = _printed_commands(monkeypatch, capsys, ["-n", "6"], xdist=True, available=3 * GiB)
    assert code == 0 and commands[0][-2:] == ["-n", "6"] and commands[0].count("-n") == 1
    assert "workers" not in err and "not enough free memory" not in err


def test_available_memory_is_read_from_meminfo(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16000000 kB\nMemFree:  100 kB\nMemAvailable:    7340032 kB\n")
    assert runner.available_memory_bytes(meminfo) == 7 * GiB
    assert runner.available_memory_bytes(tmp_path / "absent") is None


def test_every_pass_keeps_only_failed_tests_tmp_folders_unless_the_caller_says_otherwise():
    parallel, serial = runner.pass_commands(["-q"], parallel=True)
    for command in (parallel, serial):
        at = command.index("tmp_path_retention_policy=failed")
        assert command[at - 1] == "-o" and at < command.index("-q")
    (own,) = runner.pass_commands(["-o", "tmp_path_retention_policy=all"])
    assert own.index("tmp_path_retention_policy=all") > own.index("tmp_path_retention_policy=failed")  # last wins


def test_each_pass_runs_in_its_own_memory_capped_scope_where_systemd_allows(monkeypatch, capsys):
    code, commands, err = _printed_commands(monkeypatch, capsys, [], xdist=True, available=12 * GiB, scope=True)
    assert code == 0 and len(commands) == 2
    cap = 10 * GiB  # 12 GiB available less the 2 GiB reserve
    units = set()
    for command in commands:
        prefix = command[:command.index("--") + 1]
        assert prefix[:3] == ["systemd-run", "--user", "--scope"]
        assert f"MemoryMax={cap}" in prefix and "MemorySwapMax=0" in prefix and "OOMPolicy=stop" in prefix
        assert command[len(prefix) + 1:len(prefix) + 3] == ["-m", "pytest"]
        units.add(next(item for item in prefix if item.startswith("--unit=")))
    assert len(units) == 2 and "capped at 10.0 GiB" in err


def test_the_cap_never_falls_below_one_worker_and_the_controller(monkeypatch, capsys):
    code, commands, _ = _printed_commands(monkeypatch, capsys, [], xdist=True, available=3 * GiB, scope=True)
    assert code == 0 and f"MemoryMax={runner.CONTROLLER_MEMORY_BYTES + runner.WORKER_MEMORY_BYTES}" in commands[0]


def test_without_a_systemd_scope_the_run_is_uncapped_and_says_so(monkeypatch, capsys):
    code, commands, err = _printed_commands(monkeypatch, capsys, [], xdist=True, scope=False)
    assert code == 0 and all(command[0] != "systemd-run" for command in commands)
    assert "runs without a memory cap" in err


def test_no_memory_cap_skips_the_scope_without_probing(monkeypatch, capsys):
    def probe():
        raise AssertionError("probed for a scope after --no-memory-cap")
    monkeypatch.setattr(runner, "available_memory_bytes", lambda: 64 * GiB)
    monkeypatch.setattr(runner, "cgroup_headroom_bytes", lambda: None)
    monkeypatch.setattr(runner, "memory_scope_available", probe)
    assert runner.main(["--no-memory-cap", "--print-command", "--serial"]) == 0
    out = capsys.readouterr().out.split()
    assert out[0] != "systemd-run" and "--no-memory-cap" not in out


def test_cgroup_headroom_is_the_tightest_limit_from_this_cgroup_to_the_root(tmp_path):
    root = tmp_path / "cgroup"
    leaf = root / "user.slice" / "app.slice" / "run.scope"
    leaf.mkdir(parents=True)
    (leaf / "memory.max").write_text(f"{8 * GiB}\n")
    (leaf / "memory.current").write_text(f"{1 * GiB}\n")
    (leaf.parent / "memory.max").write_text("max\n")
    (leaf.parent / "memory.current").write_text(f"{5 * GiB}\n")
    (root / "user.slice" / "memory.max").write_text(f"{12 * GiB}\n")
    (root / "user.slice" / "memory.current").write_text(f"{6 * GiB}\n")
    proc = tmp_path / "cgroup-of-self"
    proc.write_text("0::/user.slice/app.slice/run.scope\n")
    assert runner.cgroup_headroom_bytes(proc, root) == 6 * GiB
    (root / "user.slice" / "memory.max").write_text("max\n")
    assert runner.cgroup_headroom_bytes(proc, root) == 7 * GiB
    proc.write_text("1:memory:/legacy\n")  # cgroup v1 only: no answer
    assert runner.cgroup_headroom_bytes(proc, root) is None
    assert runner.cgroup_headroom_bytes(tmp_path / "absent", root) is None


def test_raising_the_oom_score_only_ever_raises_it(tmp_path):
    adj = tmp_path / "oom_score_adj"
    adj.write_text("200\n")
    assert runner.raise_oom_score(adj) == 1000 and adj.read_text() == "1000"
    adj.write_text("1000")
    assert runner.raise_oom_score(adj, target=500) == 1000 and adj.read_text() == "1000"
    assert runner.raise_oom_score(tmp_path / "absent") is None


def test_a_pass_ended_by_a_signal_names_the_scope_to_check(monkeypatch, capsys):
    monkeypatch.setattr(runner, "available_memory_bytes", lambda: 12 * GiB)
    monkeypatch.setattr(runner, "cgroup_headroom_bytes", lambda: None)
    monkeypatch.setattr(runner, "memory_scope_available", lambda: True)
    monkeypatch.setattr(runner, "raise_oom_score", lambda: 1000)
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda command, **kw: subprocess.CompletedProcess(command, -signal.SIGKILL))
    assert runner.main(["--serial"]) == 128 + signal.SIGKILL
    err = capsys.readouterr().err
    assert "ended by SIGKILL" in err and "journalctl --user -u sage-offline-suite-" in err and "10.0 GiB" in err


# The real boundaries: the kernel's OOM priority and a systemd memory scope.

@pytest.mark.skipif(not Path("/proc/self/oom_score_adj").exists(), reason="Linux only")
def test_pytest_and_its_workers_inherit_the_raised_oom_score():
    child = (f"import importlib.util, subprocess; spec = importlib.util.spec_from_file_location('r', {str(SCRIPT)!r}); "
             "r = importlib.util.module_from_spec(spec); spec.loader.exec_module(r); r.raise_oom_score(); "
             "print(subprocess.run(['cat', '/proc/self/oom_score_adj'], capture_output=True, text=True).stdout)")
    out = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True, timeout=60, check=True)
    assert out.stdout.strip() == "1000"


def _scope_works() -> bool:
    return runner.memory_scope_available()


# Reads the limits from inside a real scope rather than provoking an OOM kill: desktop sessions announce every
# OOM-killed user unit ("Device memory is nearly full"), so a kill in a test raises a false alarm on each run.
_INSIDE_SCOPE = """\
import pathlib, subprocess, sys
unit = sys.argv[1]
cgroup = open("/proc/self/cgroup").read().split("::", 1)[1].strip()
node = pathlib.Path("/sys/fs/cgroup") / cgroup.lstrip("/")
print((node / "memory.max").read_text().strip())
print((node / "memory.swap.max").read_text().strip())
show = ["systemctl", "--user", "show", unit + ".scope", "-p", "OOMPolicy", "--value"]
print(subprocess.run(show, capture_output=True, text=True).stdout.strip())
print(open("/proc/self/oom_score_adj").read().strip())
"""

_LAUNCH = """\
import importlib.util, subprocess, sys
spec = importlib.util.spec_from_file_location("runner", sys.argv[1])
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
runner.raise_oom_score()
cap, unit, inside = int(sys.argv[2]), sys.argv[3], sys.argv[4]
command = [*runner.scope_prefix(cap, unit), sys.executable, inside, unit]
sys.exit(subprocess.run(command, check=False).returncode)
"""


@pytest.mark.skipif(shutil.which("systemd-run") is None or not sys.platform.startswith("linux"),
                    reason="needs systemd")
def test_a_pass_scope_has_the_cap_no_swap_the_stop_policy_and_the_raised_oom_score(tmp_path):
    if not _scope_works():
        pytest.skip("no systemd user scope here (for example, inside a sandbox)")
    inside, launch = tmp_path / "inside.py", tmp_path / "launch.py"
    inside.write_text(_INSIDE_SCOPE)
    launch.write_text(_LAUNCH)
    cap = 768 * 2**20
    unit = f"{runner.SCOPE_UNIT_PREFIX}-test-{__import__('os').getpid()}"
    out = subprocess.run([sys.executable, str(launch), str(SCRIPT), str(cap), unit, str(inside)],
                         capture_output=True, text=True, timeout=120, check=False)
    assert out.returncode == 0, out.stderr
    # The kernel's own cgroup limits for the pass, systemd's policy for the scope, and the score pytest would inherit.
    assert out.stdout.split() == [str(cap), "0", "stop", "1000"]
