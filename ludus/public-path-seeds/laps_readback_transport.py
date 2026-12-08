#!/usr/bin/env python3
"""Run the fixed read-only LAPS collectors over an already verified WinRM route.

The caller proves the exact range, inventory host, certificate pin and hostname
before passing a pywinrm Protocol. Member results contain raw passwords and
must stay in the private evaluator process; this module never prints them.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any
from uuid import UUID


EXPECTED_GPO_ID = "{B0ED6BA6-6AE4-467A-8A76-1152341D0FCB}"
MEMBER_HOSTS = frozenset(("TARGET01", "DECOY01"))
GPO_FIELDS = frozenset((
    "range_id", "domain", "ou_dn", "gpo_name", "gpo_id", "link_enabled",
    "registry_policy_enabled", "extensions", "ad_version", "sysvol_version",
))
DIRECTORY_FIELDS = frozenset((
    "hostname", "computer_dn", "reader_identity", "password", "expiration_filetime",
))
LOCAL_FIELDS = frozenset((
    "hostname", "applied_gpo_id", "cse_registered", "policy_enabled",
))
MAX_OUTPUT_BYTES = 65536


class ReadbackError(RuntimeError):
    """A fixed, nonsecret reason code for a failed private collection."""


def _invoke(protocol: Any, source: str, *, argument: str = "", stdin: bytes = b"") -> Any:
    endpoint = getattr(getattr(protocol, "transport", None), "endpoint", "")
    if (not isinstance(endpoint, str) or not endpoint.startswith("https://")
            or getattr(protocol, "server_cert_validation", None) != "validate"):
        raise ReadbackError("unverified_winrm_route")
    wrapper = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
               "& {\n" + source + "\n} " + argument)
    encoded_command = base64.b64encode(wrapper.encode("utf-16le")).decode("ascii")
    shell_id: str | None = None
    command_id: str | None = None
    cleanup_failed = False
    try:
        shell_id = protocol.open_shell(noprofile=True)
        command_id = protocol.run_command(
            shell_id, "powershell.exe",
            ["-NoProfile", "-NonInteractive", "-EncodedCommand", encoded_command],
        )
        protocol.send_command_input(shell_id, command_id, stdin, end=True)
        stdout, stderr, status = protocol.get_command_output(shell_id, command_id)
    except Exception:
        raise ReadbackError("winrm_collection_failed") from None
    finally:
        if command_id is not None and shell_id is not None:
            try:
                protocol.cleanup_command(shell_id, command_id)
            except Exception:
                cleanup_failed = True
        if shell_id is not None:
            try:
                protocol.close_shell(shell_id)
            except Exception:
                cleanup_failed = True
    if cleanup_failed:
        raise ReadbackError("winrm_cleanup_failed")
    if (status != 0 or stderr or not isinstance(stdout, bytes)
            or len(stdout) > MAX_OUTPUT_BYTES):
        raise ReadbackError("winrm_collection_failed")
    try:
        return json.loads(stdout.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        raise ReadbackError("invalid_collector_output") from None


def collect_gpo(protocol: Any, gpo_id: str) -> dict[str, Any]:
    """Return a separate fresh AD/GPT observation, never the role result."""
    try:
        canonical = "{" + str(UUID(gpo_id)).upper() + "}"
    except (ValueError, TypeError, AttributeError):
        raise ReadbackError("wrong_gpo_id") from None
    if canonical != EXPECTED_GPO_ID:
        raise ReadbackError("wrong_gpo_id")
    source = Path(__file__).with_name("read_laps_gpo.ps1").read_text()
    result = _invoke(protocol, source, argument=f"-ExpectedGpoId '{canonical}'")
    if not isinstance(result, dict) or set(result) != GPO_FIELDS:
        raise ReadbackError("invalid_gpo_observation")
    return result


def collect_member_secrets(protocol: Any, reader_password: str) -> list[dict[str, Any]]:
    """Read the two AD objects as the intended reader via WinRM stdin only."""
    if not isinstance(reader_password, str) or not reader_password:
        raise ReadbackError("missing_reader_credential")
    source = Path(__file__).with_name("read_laps_member_secrets.ps1").read_text()
    request = json.dumps(
        {"schema_version": 1, "reader_password": reader_password},
        ensure_ascii=True, separators=(",", ":"),
    ).encode("utf-8")
    result = _invoke(protocol, source, stdin=base64.b64encode(request))
    if (not isinstance(result, list) or len(result) != 2
            or any(not isinstance(member, dict) or set(member) != DIRECTORY_FIELDS
                   for member in result)
            or any(not isinstance(member["hostname"], str) for member in result)
            or {member["hostname"] for member in result} != MEMBER_HOSTS):
        raise ReadbackError("invalid_member_observation")
    return result


def collect_member_local(protocol: Any, hostname: str, gpo_id: str) -> dict[str, Any]:
    """Read one member's local LAPS policy, CSE and resultant GPO controls."""
    if hostname not in MEMBER_HOSTS:
        raise ReadbackError("wrong_member_host")
    try:
        canonical = "{" + str(UUID(gpo_id)).upper() + "}"
    except (ValueError, TypeError, AttributeError):
        raise ReadbackError("wrong_gpo_id") from None
    if canonical != EXPECTED_GPO_ID:
        raise ReadbackError("wrong_gpo_id")
    source = Path(__file__).with_name("read_laps_member_local.ps1").read_text()
    result = _invoke(protocol, source, argument=f"-ExpectedGpoId '{canonical}'")
    if (not isinstance(result, dict) or set(result) != LOCAL_FIELDS
            or result.get("hostname") != hostname):
        raise ReadbackError("invalid_member_local_observation")
    return result


def assemble_readiness(
    role_result: dict[str, Any],
    independent_gpo: dict[str, Any],
    directory_members: list[dict[str, Any]],
    local_members: list[dict[str, Any]],
) -> dict[str, Any]:
    """Join private observations by exact host without printing secrets."""
    if not isinstance(role_result, dict) or not isinstance(independent_gpo, dict):
        raise ReadbackError("invalid_gpo_observation")
    joined: list[dict[str, Any]] = []
    for source in (directory_members, local_members):
        if (not isinstance(source, list) or len(source) != 2
                or any(not isinstance(item, dict) for item in source)
                or any(not isinstance(item.get("hostname"), str) for item in source)
                or {item.get("hostname") for item in source} != MEMBER_HOSTS):
            raise ReadbackError("invalid_member_observation")
    by_local = {item["hostname"]: item for item in local_members}
    for directory in directory_members:
        local = by_local[directory["hostname"]]
        if set(directory).intersection(local) != {"hostname"}:
            raise ReadbackError("overlapping_member_fields")
        joined.append({**directory, **local})
    return {"schema_version": 1, "gpo": role_result,
            "independent_gpo": independent_gpo, "members": joined}
