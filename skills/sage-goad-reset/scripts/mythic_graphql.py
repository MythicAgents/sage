#!/usr/bin/env python3
"""Check that Mythic's GraphQL server answers after `mythic-cli start`, and end the leftover process that can stop it.

  check    Read-only. Exit 0 when a real query answers twice, a few seconds apart, with no container restart between.
  repair   The same check; while it fails, end the leftover migration server, then check again.

Symptom: after a start, `/graphql/` answers 404 or 502, and `mythic_graphql` shows a short uptime and a climbing restart
count while Docker calls it healthy. Sage cannot log in, so chats fail.

Cause: the container first runs a temporary, metadata-only server to apply migrations, on the same port as the real
one. When the temporary server is slow to stop, the real one cannot take the port, exits, and the container starts over.

`repair` ends only a process in that container whose arguments hold `--enabled-apis=metadata`, and only once the
container's main process is the real server. It changes no configuration and touches no data, so the loop can return
after another start.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time

CONTAINER = "mythic_graphql"
# Without a login a working server answers 200 with "unauthorized". The migration server has no query API and answers 404.
QUERY = ("curl -s -m 5 -o /dev/null -w '%{http_code}' -X POST -H 'content-type: application/json' "
         "-d '{\"query\":\"{__typename}\"}' http://127.0.0.1:8080/v1/graphql")
SETTLE_SECONDS = 6
# The leftover lives a few seconds in each cycle, so look often. A restart ends this loop with its container.
END_LEFTOVER = r"""
proc=${PROC_ROOT:-/proc}
i=0
while [ "$i" -lt "${TRIES:-400}" ]; do
  case "$(tr '\0' ' ' < "$proc/1/cmdline" 2>/dev/null)" in
    *--enabled-apis=metadata*) ;;
    graphql-engine*serve*|*/graphql-engine*serve*)
      for entry in "$proc"/[0-9]*; do
        pid=${entry##*/}
        [ "$pid" = 1 ] && continue
        case "$(tr '\0' ' ' < "$entry/cmdline" 2>/dev/null)" in
          graphql-engine*--enabled-apis=metadata*|/*/graphql-engine*--enabled-apis=metadata*)
            ${END_COMMAND:-kill -9} "$pid" && echo "ended $pid"
            exit 0 ;;
        esac
      done ;;
  esac
  i=$((i+1))
  sleep 0.02
done
"""


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False, timeout=60).stdout.strip()


def answers(docker=_docker) -> bool:
    """Whether the query API is served. A healthy container is no proof."""
    return docker("exec", CONTAINER, "sh", "-c", QUERY) == "200"


def restarts(docker=_docker) -> str:
    """Docker's restart count for the container, or "" when there is no such container."""
    return docker("inspect", "-f", "{{.RestartCount}}", CONTAINER)


def stable(docker=_docker, sleep=time.sleep) -> bool:
    """Whether the server answers twice, with no restart in between."""
    before = restarts(docker)
    if not before or not answers(docker):
        return False
    sleep(SETTLE_SECONDS)
    return answers(docker) and restarts(docker) == before


def repair(seconds: float, docker=_docker, sleep=time.sleep, clock=time.monotonic) -> bool:
    """End the leftover server in each cycle until the real one stays up, or the time is over."""
    deadline = clock() + seconds
    while not stable(docker, sleep):
        if clock() >= deadline:
            return False
        ended = docker("exec", CONTAINER, "sh", "-c", END_LEFTOVER)
        if ended:
            print(f"leftover migration server: {ended}")
            sleep(SETTLE_SECONDS)
        else:
            sleep(0.2)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("check", "repair"))
    parser.add_argument("--seconds", type=float, default=90, help="how long `repair` keeps trying (default 90)")
    args = parser.parse_args()
    ready = stable() if args.command == "check" else repair(args.seconds)
    print(f"{CONTAINER}: {'answers' if ready else 'does not answer'}; restarts: {restarts() or 'no such container'}")
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
