#!/usr/bin/env python3
"""Read Proxmox host capacity for the first public path source range.

The token can read only node and storage status. A watch exits nonzero when a
reading or limit fails; the range operator must then stop activity in that range.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit


GIB = 1 << 30
MIN_START_FREE = 600 * GIB
MIN_RAM = 22 * GIB
MAX_FREE_LOSS = 200 * GIB
MIN_RUNNING_FREE = 400 * GIB


class CapacityError(ValueError):
    pass


def nonnegative_int(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise CapacityError(f"missing or invalid {name}")
    return value


def parse_sample(node: object, storage: object, *, allow_derived_ram: bool) -> dict[str, int | bool]:
    if not isinstance(node, dict) or not isinstance(storage, dict):
        raise CapacityError("node or storage response is not an object")
    active = storage.get("active")
    if type(active) not in (bool, int) or active not in (True, 1):
        raise CapacityError("storage is not active")
    free = nonnegative_int(storage.get("avail"), "storage.avail")
    storage_total = nonnegative_int(storage.get("total"), "storage.total")
    if free > storage_total:
        raise CapacityError("storage.avail exceeds storage.total")
    memory = node.get("memory")
    swap = node.get("swap")
    if not isinstance(memory, dict) or not isinstance(swap, dict):
        raise CapacityError("missing memory or swap response")
    if "available" in memory:
        ram = nonnegative_int(memory["available"], "memory.available")
        total = nonnegative_int(memory.get("total"), "memory.total")
        if ram > total:
            raise CapacityError("memory.available exceeds memory.total")
    elif allow_derived_ram:
        total = nonnegative_int(memory.get("total"), "memory.total")
        used = nonnegative_int(memory.get("used"), "memory.used")
        if used > total:
            raise CapacityError("memory.used exceeds memory.total")
        ram = total - used
    else:
        raise CapacityError("memory.available absent; verify Proxmox common >=8.3.1 before deriving")
    swap_used = nonnegative_int(swap.get("used"), "swap.used")
    return {"storage_active": True, "storage_free_bytes": free, "ram_available_bytes": ram,
            "swap_used_bytes": swap_used}


def check_sample(sample: dict[str, int | bool], baseline_free: int | None) -> list[str]:
    reasons = []
    free = int(sample["storage_free_bytes"])
    ram = int(sample["ram_available_bytes"])
    swap_used = int(sample["swap_used_bytes"])
    if ram < MIN_RAM:
        reasons.append("ram_below_22_gib")
    if swap_used != 0:
        reasons.append("swap_in_use")
    if baseline_free is None:
        if free < MIN_START_FREE:
            reasons.append("start_storage_below_600_gib")
    else:
        if baseline_free < MIN_START_FREE:
            reasons.append("baseline_storage_below_600_gib")
        if baseline_free - free >= MAX_FREE_LOSS:
            reasons.append("storage_loss_at_least_200_gib")
        if free <= MIN_RUNNING_FREE:
            reasons.append("storage_at_or_below_400_gib")
    return reasons


def read_secret(path: Path) -> str:
    if path.is_symlink():
        raise CapacityError("token file must not be a symlink")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise CapacityError("token file must be owned by this user and mode 0600 or tighter")
    secret = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{20,128}", secret):
        raise CapacityError("token file has an invalid value")
    return secret


def fetch_data(base_url: str, path: str, ca_file: Path, token_id: str, secret: str) -> object:
    url = f"{base_url}/api2/json{path}"
    auth = f'header = "Authorization: PVEAPIToken={token_id}={secret}"\n'
    try:
        result = subprocess.run(
            ["curl", "-q", "--silent", "--show-error", "--fail", "--max-time", "10",
             "--connect-timeout", "5", "--noproxy", "*", "--cacert", str(ca_file),
             "--config", "-", "--url", url],
            input=auth, capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CapacityError(f"status request failed: {type(exc).__name__}") from None
    if result.returncode:
        status = re.search(r"error:\s+([45][0-9]{2})", result.stderr)
        detail = f"HTTP {status.group(1)}" if status else f"curl exit {result.returncode}"
        raise CapacityError(f"status request failed: {detail}")
    try:
        payload = json.loads(result.stdout)
        return payload["data"]
    except (ValueError, KeyError, TypeError):
        raise CapacityError("status request returned invalid JSON data") from None


def validate_base_url(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise CapacityError("base URL must be an HTTPS origin without credentials or a path")
    return url.rstrip("/")


def run(args: argparse.Namespace) -> int:
    base = validate_base_url(args.base_url)
    if not re.fullmatch(r"[A-Za-z0-9_.@!-]+", args.token_id):
        raise CapacityError("invalid token ID")
    for name in (args.node, args.storage):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise CapacityError("invalid node or storage ID")
    if not args.ca_file.is_file():
        raise CapacityError("CA file missing")
    if args.baseline_free_bytes is not None and args.baseline_free_bytes < 0:
        raise CapacityError("invalid baseline")
    if args.watch_seconds is not None and args.baseline_free_bytes is None:
        raise CapacityError("watch requires --baseline-free-bytes")
    if not 1 <= args.interval_seconds <= 30:
        raise CapacityError("interval must be between 1 and 30 seconds")
    secret = read_secret(args.token_secret_file)
    deadline = time.monotonic() + args.watch_seconds if args.watch_seconds is not None else None
    while True:
        sample_started = time.monotonic()
        try:
            node = fetch_data(base, f"/nodes/{args.node}/status", args.ca_file, args.token_id, secret)
            storage = fetch_data(base, f"/nodes/{args.node}/storage/{args.storage}/status",
                                 args.ca_file, args.token_id, secret)
            sample = parse_sample(node, storage, allow_derived_ram=args.allow_derived_ram)
            reasons = check_sample(sample, args.baseline_free_bytes)
        except CapacityError as exc:
            sample, reasons = {}, [str(exc)]
        print(json.dumps({"sample_utc": datetime.now(timezone.utc).isoformat(),
                          "node": args.node, "storage": args.storage, **sample,
                          "baseline_free_bytes": args.baseline_free_bytes, "ok": not reasons,
                          "reasons": reasons}, sort_keys=True), flush=True)
        if reasons:
            return 1
        if deadline is None:
            return 0
        delay = max(0.0, args.interval_seconds - (time.monotonic() - sample_started))
        if time.monotonic() + delay >= deadline:
            print(json.dumps({"monitor_expired": True, "ok": False}), flush=True)
            return 2
        time.sleep(delay)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Proxmox HTTPS origin")
    parser.add_argument("--node", required=True)
    parser.add_argument("--storage", required=True)
    parser.add_argument("--ca-file", required=True, type=Path)
    parser.add_argument("--token-id", required=True)
    parser.add_argument("--token-secret-file", required=True, type=Path)
    parser.add_argument("--allow-derived-ram", action="store_true",
                        help="Use total-used only after verifying libpve-common-perl >=8.3.1")
    parser.add_argument("--baseline-free-bytes", type=int)
    parser.add_argument("--watch-seconds", type=int)
    parser.add_argument("--interval-seconds", type=int, default=30)
    args = parser.parse_args()
    if args.watch_seconds is not None and args.watch_seconds < 1:
        parser.error("--watch-seconds must be positive")
    try:
        return run(args)
    except (CapacityError, OSError) as exc:
        print(json.dumps({"ok": False, "reasons": [str(exc)]}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
