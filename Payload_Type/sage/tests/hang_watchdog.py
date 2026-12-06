"""Per-test hang watchdog for the Sage test suite (a pytest plugin; `conftest.py` registers it).

A test that hangs keeps its process, and its memory, alive until someone kills it. An interrupt does not
always end it: an asyncio test cancelled by SIGINT can wait on its own cancellation forever, and a harness
that abandons a timed-out command leaves the process running with no parent to reap it. faulthandler's
watchdog runs on its own C thread, so it ends the process even when the main thread is stuck: it writes
every thread's traceback to the session's stderr and exits with status 1. Under pytest-xdist only that
worker exits; xdist reports the test as crashed and starts a replacement worker.

`SAGE_TEST_TIMEOUT` sets the limit in seconds for each test's setup, call and teardown together (default
300; 0 disables it). It is off under `--pdb` and `--trace`. Within a test it replaces pytest's own
`faulthandler_timeout` dump timer, because faulthandler keeps only one timer. For the same reason it re-arms after
a failed phase: pytest's faulthandler plugin cancels the timer whenever a phase fails, which would leave a hanging
teardown after a failed setup or call unguarded.
"""

from __future__ import annotations

import faulthandler
import os
import sys
import time

import pytest

TIMEOUT_ENV = "SAGE_TEST_TIMEOUT"
DEFAULT_TIMEOUT_S = 300.0

_TIMEOUT_KEY = pytest.StashKey[float]()
_STDERR_FD_KEY = pytest.StashKey[int]()
_DEADLINE_KEY = pytest.StashKey[float]()  # monotonic deadline of the test whose protocol is running


def hang_timeout(config: pytest.Config) -> float:
    """The per-test limit in seconds for this session, 0 when the watchdog is off."""
    if config.getoption("usepdb", False) or config.getoption("trace", False):
        return 0.0
    raw = os.environ.get(TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        raise pytest.UsageError(f"{TIMEOUT_ENV} must be a number of seconds (0 disables it); got {raw!r}") from None
    if value != value or value < 0:  # NaN or negative
        raise pytest.UsageError(f"{TIMEOUT_ENV} must be a number of seconds (0 disables it); got {raw!r}")
    return value


def pytest_configure(config: pytest.Config) -> None:
    config.stash[_TIMEOUT_KEY] = hang_timeout(config)
    # Output capture is suspended while plugins configure, so fd 2 is the session's real stderr here. A test's
    # own capture redirects fd 2 later, which would swallow the traceback, so the watchdog writes to a copy.
    try:
        stream = sys.stderr if sys.stderr.fileno() >= 0 else sys.__stderr__
        fd = stream.fileno()
    except (AttributeError, ValueError):  # pytest-xdist workers replace sys.stderr with a non-file object
        fd = sys.__stderr__.fileno()
    config.stash[_STDERR_FD_KEY] = os.dup(fd)


def pytest_unconfigure(config: pytest.Config) -> None:
    faulthandler.cancel_dump_traceback_later()
    fd = config.stash.get(_STDERR_FD_KEY, -1)
    if fd >= 0:
        os.close(fd)
        del config.stash[_STDERR_FD_KEY]


@pytest.hookimpl(wrapper=True, trylast=True)  # innermost, so it arms after pytest's faulthandler plugin
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None):
    timeout = item.config.stash.get(_TIMEOUT_KEY, 0.0)
    if timeout <= 0:
        return (yield)
    item.config.stash[_DEADLINE_KEY] = time.monotonic() + timeout
    _arm(item.config, timeout)
    try:
        return (yield)
    finally:
        faulthandler.cancel_dump_traceback_later()
        del item.config.stash[_DEADLINE_KEY]


@pytest.hookimpl(trylast=True)  # after pytest's faulthandler plugin, whose tryfirst hook cancels the timer
def pytest_exception_interact(node, call, report) -> None:
    """Keep the rest of a test whose phase failed, its teardown above all, under the same deadline."""
    deadline = node.config.stash.get(_DEADLINE_KEY, None)
    if deadline is not None:  # inside a test's protocol (not a collection error), with the watchdog on
        _arm(node.config, max(deadline - time.monotonic(), 0.5))


def _arm(config: pytest.Config, seconds: float) -> None:
    faulthandler.dump_traceback_later(seconds, exit=True, file=config.stash[_STDERR_FD_KEY])
