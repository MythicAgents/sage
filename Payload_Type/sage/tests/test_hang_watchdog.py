"""The per-test hang watchdog ends a stuck test's process, through a real child pytest run."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import hang_watchdog

SAGE_DIR = Path(__file__).resolve().parents[1]  # Payload_Type/sage, so the child can import `tests.hang_watchdog`

# The shape of the stuck runs that were found: SIGINT cancels asyncio.run's main task, and the task never
# finishes cancelling, so the process waits forever.
STUCK_AFTER_SIGINT = '''
import asyncio, pathlib

def test_stuck_after_interrupt():
    async def main():
        pathlib.Path("started").write_text("1")
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue
    asyncio.run(main())
'''

THREE_SHORT_TESTS = '''
import time

def test_one():
    time.sleep(1.2)

def test_two():
    time.sleep(1.2)

def test_three():
    time.sleep(1.2)
'''


# A failed setup or call, then a teardown that hangs: pytest cancels faulthandler's timer when a phase fails.
FAILED_CALL_THEN_HANGING_TEARDOWN = '''
import time, pytest

@pytest.fixture
def hangs_on_teardown():
    yield
    time.sleep(3600)

def test_fails(hangs_on_teardown):
    assert False
'''

FAILED_SETUP_THEN_HANGING_TEARDOWN = '''
import time, pytest

@pytest.fixture
def setup_fails(request):
    request.addfinalizer(lambda: time.sleep(3600))
    raise RuntimeError("setup fails")

def test_never_runs(setup_fails):
    pass
'''


def _child(tmp_path: Path, source: str, timeout: str | None, *, watchdog: bool = True) -> subprocess.Popen:
    (tmp_path / "test_child.py").write_text(source)
    env = {key: value for key, value in os.environ.items() if key != hang_watchdog.TIMEOUT_ENV}
    if timeout is not None:
        env[hang_watchdog.TIMEOUT_ENV] = timeout
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SAGE_DIR), env.get("PYTHONPATH", "")]))
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(tmp_path),
               "test_child.py"]
    if watchdog:
        command[3:3] = ["-p", "tests.hang_watchdog"]
    return subprocess.Popen(command, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=True)


def _interrupt_once_started(child: subprocess.Popen, tmp_path: Path) -> None:
    deadline = time.monotonic() + 60
    while not (tmp_path / "started").exists():
        assert child.poll() is None, child.communicate()[0]
        assert time.monotonic() < deadline, "the child test never started"
        time.sleep(0.05)
    child.send_signal(signal.SIGINT)  # what `timeout -s INT` sends; asyncio.run cancels its main task


def _end(child: subprocess.Popen) -> None:
    if child.poll() is None:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def test_a_test_stuck_after_an_interrupt_exits_with_its_traceback(tmp_path):
    child = _child(tmp_path, STUCK_AFTER_SIGINT, "3")
    try:
        _interrupt_once_started(child, tmp_path)
        output, _ = child.communicate(timeout=60)
    finally:
        _end(child)
    assert child.returncode == 1
    assert "Timeout (0:00:03)!" in output
    assert "test_stuck_after_interrupt" in output  # the traceback names the stuck test


@pytest.mark.parametrize("source", [FAILED_CALL_THEN_HANGING_TEARDOWN, FAILED_SETUP_THEN_HANGING_TEARDOWN],
                         ids=["failed-call", "failed-setup"])
def test_a_teardown_that_hangs_after_a_failed_phase_still_ends(tmp_path, source):
    started = time.monotonic()
    child = _child(tmp_path, source, "3")
    try:
        output, _ = child.communicate(timeout=60)
    finally:
        _end(child)
    assert child.returncode == 1, output
    assert "Timeout (0:00:0" in output  # the watchdog's dump (re-armed with the time left)
    assert "<lambda>" in output or "hangs_on_teardown" in output  # the traceback points at the hanging teardown
    assert time.monotonic() - started < 45


def test_without_the_watchdog_the_same_test_keeps_running(tmp_path):
    # Negative control: the stuck shape really does outlive the interrupt.
    child = _child(tmp_path, STUCK_AFTER_SIGINT, "3", watchdog=False)
    try:
        _interrupt_once_started(child, tmp_path)
        time.sleep(6)
        assert child.poll() is None
    finally:
        _end(child)


def test_the_limit_applies_to_each_test_not_the_session(tmp_path):
    child = _child(tmp_path, THREE_SHORT_TESTS, "2")
    try:
        output, _ = child.communicate(timeout=60)
    finally:
        _end(child)
    assert child.returncode == 0, output
    assert "3 passed" in output


def test_zero_turns_the_watchdog_off(tmp_path):
    child = _child(tmp_path, STUCK_AFTER_SIGINT, "0")
    try:
        _interrupt_once_started(child, tmp_path)
        time.sleep(4)
        assert child.poll() is None
    finally:
        _end(child)


@pytest.mark.parametrize("value", ["soon", "-1", "nan"])
def test_an_invalid_limit_stops_the_session_with_the_variable_named(tmp_path, value):
    child = _child(tmp_path, THREE_SHORT_TESTS, value)
    try:
        output, _ = child.communicate(timeout=60)
    finally:
        _end(child)
    assert child.returncode == 4  # pytest's usage error
    assert hang_watchdog.TIMEOUT_ENV in output


def test_the_suite_registers_the_watchdog_with_the_default_limit(request):
    assert request.config.pluginmanager.is_registered(hang_watchdog)
    expected = 0.0 if request.config.getoption("usepdb") else hang_watchdog.DEFAULT_TIMEOUT_S
    if os.environ.get(hang_watchdog.TIMEOUT_ENV, "").strip():
        expected = float(os.environ[hang_watchdog.TIMEOUT_ENV])
    assert hang_watchdog.hang_timeout(request.config) == expected
