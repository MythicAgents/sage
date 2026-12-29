"""The GraphQL repair ends the leftover migration server and nothing else, and only a real query counts as up.

The process search runs for real in `sh`, over a synthetic process folder. Docker is replaced.
"""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "mythic_graphql.py"
SPEC = importlib.util.spec_from_file_location("mythic_graphql", SCRIPT)
graphql = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(graphql)

REAL = ["graphql-engine", "serve"]
LEFTOVER = ["graphql-engine", "serve", "--enabled-apis=metadata"]


def _search(tmp_path, processes: dict[int, list[str]]) -> str:
    for pid, arguments in processes.items():
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "cmdline").write_bytes(b"\0".join(item.encode() for item in arguments) + b"\0")
    done = subprocess.run(["sh", "-c", graphql.END_LEFTOVER], capture_output=True, text=True, timeout=30, check=False,
                          env={**os.environ, "PROC_ROOT": str(tmp_path), "TRIES": "2", "END_COMMAND": "true"})
    return done.stdout.strip()


@pytest.mark.parametrize("engine", ["graphql-engine", "graphql-engine-pro", "/bin/graphql-engine"])
def test_the_leftover_server_is_ended_once_the_real_one_runs(tmp_path, engine):
    assert _search(tmp_path, {1: [engine, "serve"], 9: [engine, "serve", "--enabled-apis=metadata"]}) == "ended 9"


@pytest.mark.parametrize("processes", [
    {1: ["sh", "/bin/docker-entrypoint.sh", "graphql-engine", "serve"], 9: LEFTOVER},  # migrations are still running
    {1: LEFTOVER},  # the only server
    {1: REAL},
    {1: REAL, 9: REAL},
    {1: REAL, 9: ["sh", "-c", "graphql-engine serve --enabled-apis=metadata"]},  # a shell that only names it
])
def test_nothing_else_is_ended(tmp_path, processes):
    assert _search(tmp_path, processes) == ""


class _Docker:
    """A container that loops until its leftover process is ended ``needed`` times."""

    def __init__(self, needed=1, restarting=False):
        self.needed, self.restarting, self.count, self.ended = needed, restarting, 3, 0

    def __call__(self, *args):
        if args[0] == "inspect":
            self.count += self.restarting or self.ended < self.needed
            return str(self.count)
        if args[-1] == graphql.QUERY:
            return "200" if self.ended >= self.needed else "404"  # as seen on a working and on a looping server
        self.ended += 1
        return "ended 9"


def test_repair_goes_on_until_the_server_stays_up():
    docker = _Docker(needed=2)
    assert graphql.repair(90, docker, sleep=lambda _seconds: None) and docker.ended == 2


def test_a_working_server_is_left_alone():
    docker = _Docker(needed=0)
    assert graphql.repair(90, docker, sleep=lambda _seconds: None) and docker.ended == 0


def test_an_answer_between_two_restarts_is_not_up():
    assert not graphql.stable(_Docker(needed=0, restarting=True), sleep=lambda _seconds: None)


def test_repair_gives_up_when_its_time_is_over():
    ticks = iter(range(0, 1000, 40))
    assert not graphql.repair(90, _Docker(needed=99), sleep=lambda _seconds: None, clock=lambda: next(ticks))


def test_a_missing_container_is_not_up():
    assert not graphql.stable(lambda *_args: "", sleep=lambda _seconds: None)
