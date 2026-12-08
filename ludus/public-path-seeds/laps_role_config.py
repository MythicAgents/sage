#!/usr/bin/env python3
"""Build and check exact SAGEB2LAPS role configs without contacting Ludus.

The original config contains a reader password. Keep inputs and generated
variants in a private directory; this tool emits only hashes and status codes.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Callable, TypeVar
from uuid import UUID

import yaml


ROLE = "sage_laps_gpo_repair"
RANGE = "SAGEB2LAPS"
HOSTS = {
    "SAGEB2LAPS-DC01": ("dc01", "primary-dc"),
    "SAGEB2LAPS-TARGET01": ("target01", "member"),
    "SAGEB2LAPS-DECOY01": ("decoy01", "member"),
    "SAGEB2LAPS-WS01": ("ws01", "member"),
}
ADMIN_OVERRIDES = {
    "ad_domain_admin",
    "ad_domain_admin_password",
    "ludus_laps_domain_admin",
    "ludus_laps_domain_admin_password",
}
MODE_KEY = "sage_laps_gpo_repair_mode"
GPO_KEY = "sage_laps_gpo_repair_expected_gpo_id"
T = TypeVar("T")


class ConfigError(ValueError):
    pass


def digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def parse(payload: bytes) -> dict:
    try:
        value = yaml.safe_load(payload)
    except (yaml.YAMLError, UnicodeError) as exc:
        raise ConfigError("invalid_config_yaml") from exc
    if not isinstance(value, dict):
        raise ConfigError("invalid_config_shape")
    return value


def expanded_name(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError("invalid_vm_name")
    return re.sub(r"\{\{\s*range_id\s*\}\}", RANGE, value)


def validate_original(payload: bytes, expected_sha256: str) -> dict:
    if digest(payload) != expected_sha256:
        raise ConfigError("original_config_hash_mismatch")
    config = parse(payload)
    if set(config) != {"ludus"} or not isinstance(config["ludus"], list):
        raise ConfigError("unexpected_top_level_config")
    if len(config["ludus"]) != len(HOSTS):
        raise ConfigError("unexpected_vm_count")
    seen: set[str] = set()
    for vm in config["ludus"]:
        if not isinstance(vm, dict):
            raise ConfigError("invalid_vm_shape")
        name = expanded_name(vm.get("vm_name"))
        if name not in HOSTS or name in seen:
            raise ConfigError("unexpected_vm_map")
        seen.add(name)
        hostname, role = HOSTS[name]
        if (vm.get("hostname") != hostname or not isinstance(vm.get("domain"), dict)
                or vm["domain"].get("fqdn") != "willow.test"
                or vm["domain"].get("role") != role):
            raise ConfigError("unexpected_vm_map")
        role_vars = vm.get("role_vars", {})
        if not isinstance(role_vars, dict) or ADMIN_OVERRIDES.intersection(role_vars):
            raise ConfigError("admin_override_or_invalid_role_vars")
        if MODE_KEY in role_vars or GPO_KEY in role_vars:
            raise ConfigError("repair_vars_already_present")
        roles = vm.get("roles", [])
        if not isinstance(roles, list) or any(not isinstance(item, dict) for item in roles):
            raise ConfigError("invalid_roles")
        if any(item.get("name") == ROLE for item in roles):
            raise ConfigError("repair_role_already_present")
        if name == "SAGEB2LAPS-DC01" and (
            "badsectorlabs.ludus_windows_utils.ludus_ad_laps"
            not in {item.get("name") for item in roles}
            or role_vars.get("ludus_laps_domain_fqdn") != "willow.test"
        ):
            raise ConfigError("missing_dc_laps_role_or_domain")
    if seen != set(HOSTS):
        raise ConfigError("unexpected_vm_map")
    return config


def canonical_gpo_id(value: str) -> str:
    try:
        parsed = UUID(value)
    except (TypeError, ValueError, AttributeError) as exc:
        raise ConfigError("invalid_preview_gpo_id") from exc
    if parsed.int == 0:
        raise ConfigError("invalid_preview_gpo_id")
    return "{" + str(parsed).upper() + "}"


def variant(original: dict, mode: str, gpo_id: str = "") -> dict:
    if mode not in {"preview", "apply"}:
        raise ConfigError("invalid_mode")
    if mode == "apply" and not gpo_id:
        raise ConfigError("preview_gpo_id_required")
    if mode == "preview" and gpo_id:
        raise ConfigError("preview_must_not_carry_gpo_id")
    result = copy.deepcopy(original)
    dc = next(vm for vm in result["ludus"] if expanded_name(vm["vm_name"]) == "SAGEB2LAPS-DC01")
    dc["roles"].append({"name": ROLE})
    dc.setdefault("role_vars", {})[MODE_KEY] = mode
    if mode == "apply":
        dc["role_vars"][GPO_KEY] = canonical_gpo_id(gpo_id)
    return result


def encode(config: dict) -> bytes:
    return yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode("utf-8")


def validate_variant(original: dict, candidate: bytes, mode: str, gpo_id: str = "") -> None:
    if parse(candidate) != variant(original, mode, gpo_id):
        raise ConfigError("candidate_has_unapproved_semantic_diff")


def require_private_file(path: Path) -> bytes:
    if path.is_symlink():
        raise ConfigError("config_file_must_not_be_symlink")
    info = path.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
            or path.parent.stat().st_mode & 0o077):
        raise ConfigError("config_file_must_be_private_0600")
    return path.read_bytes()


def write_private(path: Path, payload: bytes) -> None:
    if path.parent.stat().st_mode & 0o077:
        raise ConfigError("config_directory_must_be_private_0700")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)


def with_temporary_config(
    original: bytes,
    candidate: bytes,
    set_config: Callable[[bytes], None],
    get_config: Callable[[], bytes],
    action: Callable[[], T],
) -> T:
    """Restore/read back original bytes even if the first set partly succeeds."""
    try:
        set_config(candidate)
        if get_config() != candidate:
            raise ConfigError("candidate_readback_mismatch")
        return action()
    finally:
        set_config(original)
        if get_config() != original:
            raise ConfigError("original_restore_readback_mismatch")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "verify", "verify-restored"))
    parser.add_argument("--original", required=True, type=Path)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--mode", choices=("preview", "apply"))
    parser.add_argument("--gpo-id", default="")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        original_bytes = require_private_file(args.original)
        original = validate_original(original_bytes, args.expected_sha256)
        if args.command == "verify-restored":
            if args.candidate is None or require_private_file(args.candidate) != original_bytes:
                raise ConfigError("original_restore_readback_mismatch")
            print(json.dumps({"status": "original_restored", "sha256": digest(original_bytes)}))
            return 0
        if args.mode is None:
            parser.error("--mode is required for prepare or verify")
        if args.command == "prepare":
            if args.output is None:
                parser.error("--output is required for prepare")
            candidate = encode(variant(original, args.mode, args.gpo_id))
            validate_variant(original, candidate, args.mode, args.gpo_id)
            write_private(args.output, candidate)
        else:
            if args.candidate is None:
                parser.error("--candidate is required for verify")
            candidate = require_private_file(args.candidate)
            validate_variant(original, candidate, args.mode, args.gpo_id)
        print(json.dumps({"status": "config_" + args.command.replace("-", "_") + "d", "sha256": digest(candidate)}))
        return 0
    except (ConfigError, OSError) as exc:
        code = str(exc) if isinstance(exc, ConfigError) else "config_io_error"
        print(json.dumps({"status": "failed", "reason": code}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
