"""Bounded operator-side ReBurp calls with retained response records."""

import argparse
import datetime as dt
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path


def call(method, path, *, body=None, accept_error=False, end=None,
         api="http://127.0.0.1:9090"):
    """Send once, retaining the API status and response body.

    ``end`` is the caller's existing timezone-aware interaction deadline.
    Burp's ``timeout_ms`` controls response reading after connection setup; it
    does not bound the complete API call through a SOCKS connection. HTTP sends
    therefore use the remaining interaction time rather than the short timeout
    used for control calls. A caller must still bound its complete process and
    arrange cleanup: a client timeout does not cancel Burp's target request.
    """
    assert path.startswith("/api/")
    remaining = 15.0 if end is None else max(
        0.0, (end - dt.datetime.now(dt.UTC)).total_seconds()
    )
    if remaining < 1:
        raise RuntimeError("Interaction deadline exhausted before API request")
    timeout = remaining if (method, path) == ("POST", "/api/http/send") else min(15, remaining)
    request = urllib.request.Request(
        api + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(2 * 1024 * 1024)
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        if not accept_error:
            raise
        raw = exc.read(2 * 1024 * 1024)
        return exc.code, json.loads(raw) if raw else {}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Send one already-authorized HTTP request through local ReBurp; never retry.")
    parser.add_argument("--request-file", type=Path, required=True, help="Existing ReBurp /api/http/send JSON body")
    parser.add_argument("--deadline", required=True, help="Existing interaction deadline, ISO 8601 with timezone; not a new budget")
    parser.add_argument("--output", type=Path, required=True, help="New private response record; must not exist")
    args = parser.parse_args(argv)
    end = dt.datetime.fromisoformat(args.deadline)
    if end.tzinfo is None:
        parser.error("--deadline requires a timezone")
    body = json.loads(args.request_file.read_text())
    record = {"started_at": dt.datetime.now(dt.UTC).isoformat(), "response_received": False, "retried": False}
    started = time.monotonic()
    # Reserve the record before sending; an existing artifact must never cause a retry.
    fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        try:
            code, result = call("POST", "/api/http/send", body=body, accept_error=True, end=end)
            record.update(response_received=True, api_status=code, result=result)
            return 0 if code == 200 else 1
        except (OSError, RuntimeError, ValueError) as exc:
            record.update(error_type=type(exc).__name__, error=str(exc))
            return 1
        finally:
            record["elapsed_seconds"] = time.monotonic() - started
            json.dump(record, stream, indent=2)
            stream.write("\n")


if __name__ == "__main__":
    raise SystemExit(main())
