"""The one check Sage runs by itself on a new Linux callback: is this process in a container?

The container tradecraft file's front matter (``environment_check``) names the file to read on the callback and the
signs to look for in it. Code owns everything else: when the check runs, which loaded command reads the file, how the
answer is parsed and what is remembered. The tradecraft file can therefore add or remove a sign, but it can never add
a command, a parameter or a file this code has no parser for.

A sign says what was seen in one mount table. No sign is not proof of the opposite, so callers word it that way.

Pure functions, apart from reading the tradecraft file.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

try:
    from . import ttp_library
except ImportError:  # pragma: no cover - loaded top-level by an operator script
    import ttp_library  # type: ignore

logger = logging.getLogger("mythic")

CHECK_TTP = "container-foothold-awareness"
MOUNT_TABLE = "/proc/self/mountinfo"
# The files whose content Sage can parse. ``read_file`` may name one of these and nothing else.
PARSED_FILES = frozenset({MOUNT_TABLE})
# The program that reads the file, by absolute path so the callback's PATH does not decide what runs.
READ_PROGRAM = "/bin/cat"

KUBERNETES = "kubernetes"
DOCKER = "docker"
CONTAINER = "container"  # a container of some kind; weaker than a named runtime
_DISPLAY_NAMES = {KUBERNETES: "Kubernetes", DOCKER: "Docker"}
_CONDITIONS = ("mount_point", "root_contains", "own_root_fstype")
_SHOWS = re.compile(r"[a-z][a-z0-9-]{0,31}")

# Parameter names that mark a program to run and its arguments, compared whole and case-insensitively. Part of a name
# is not enough: Poseidon's `persist_launchd` takes a `LaunchPath` with `args` and installs persistence.
_PROGRAM_NAMES = frozenset({"path", "program", "executable", "binary"})
_ARGUMENT_NAMES = frozenset({"args", "arguments", "argv"})


@dataclass(frozen=True)
class Sign:
    """What one kind of mount shows: ``shows`` when ``condition`` holds for one of ``values``."""

    shows: str
    condition: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class SignMatch:
    """One sign found in a mount table: the mount that carries it and the value that matched."""

    shows: str
    condition: str
    mount_point: str = ""
    value: str = ""


@dataclass(frozen=True)
class EnvironmentCheck:
    """The validated block: which file to read on which system, and the signs to look for in it."""

    name: str
    os: str
    read_file: str
    signs: tuple[Sign, ...]

    @property
    def digest(self) -> str:
        """Identifies what the check reads, so an outcome remembered for another file does not answer this one."""
        return hashlib.sha256(self.read_file.encode("utf-8")).hexdigest()[:16]

    def values(self, shows: str, condition: str) -> tuple[str, ...]:
        """Every value the file lists for one sign and condition, in file order."""
        return tuple(
            value
            for sign in self.signs
            if sign.shows == shows and sign.condition == condition
            for value in sign.values
        )


def parse_check(block: Any) -> EnvironmentCheck:
    """The validated ``environment_check`` block. Raises ``ValueError`` naming the first thing wrong with it."""
    if not isinstance(block, Mapping):
        raise ValueError("it is not a mapping")
    if set(block) != {"name", "os", "read_file", "signs"}:
        raise ValueError("it must have exactly name, os, read_file and signs")
    name, system, read_file, raw_signs = (
        block["name"],
        block["os"],
        block["read_file"],
        block["signs"],
    )
    if not isinstance(name, str) or not _SHOWS.fullmatch(name):
        raise ValueError("name must be a short lower-case identifier")
    if system != "linux":
        raise ValueError("os must be linux")
    if not isinstance(read_file, str) or read_file not in PARSED_FILES:
        raise ValueError("read_file is not a file Sage can parse")
    if not isinstance(raw_signs, list) or not raw_signs:
        raise ValueError("signs must be a non-empty list")
    signs = []
    for raw in raw_signs:
        conditions = [key for key in raw if key != "shows"] if isinstance(raw, Mapping) else []
        if (
            not conditions
            or "shows" not in raw
            or len(conditions) != 1
            or conditions[0] not in _CONDITIONS
        ):
            raise ValueError(f"each sign needs shows and one of {', '.join(_CONDITIONS)}")
        if not isinstance(raw["shows"], str) or not _SHOWS.fullmatch(raw["shows"]):
            raise ValueError("shows must be a short lower-case identifier")
        values = raw[conditions[0]]
        if (
            not isinstance(values, list)
            or not values
            or not all(isinstance(v, str) and v.strip() for v in values)
        ):
            raise ValueError(f"{conditions[0]} must be a non-empty list of text")
        signs.append(Sign(raw["shows"], conditions[0], tuple(values)))
    return EnvironmentCheck(name, system, read_file, tuple(signs))


_loaded: tuple[tuple, EnvironmentCheck | None] | None = None


def load_check() -> EnvironmentCheck | None:
    """The shipped check, or ``None`` when the tradecraft file has no valid block (logged once per file version).

    Every model call reads the signs, so the parsed block is kept until the file changes.
    """
    global _loaded
    path = ttp_library.TTP_DIR / f"{CHECK_TTP}.md"
    try:
        stat = path.stat()
        version = (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)
    except OSError:
        version = (str(path),)
    if _loaded is not None and _loaded[0] == version:
        return _loaded[1]
    check = None
    try:
        frontmatter, _body = ttp_library.load_ttp(CHECK_TTP)
        if frontmatter is None:
            raise ValueError("the tradecraft file is not available")
        check = parse_check(frontmatter.get("environment_check"))
    except Exception as exc:
        logger.warning(
            f"🧭 [environment-check] no container check: environment_check in {path.name}: "
            f"{exc or type(exc).__name__}"
        )
    _loaded = (version, check)
    return check


# --- reading the signs -------------------------------------------------------------------------------------------


def find_signs(
    check: EnvironmentCheck, mounts: Iterable[Mapping[str, Any]]
) -> tuple[SignMatch, ...]:
    """The check's signs in one mount table, in file order.

    Each mount has ``mount_point``, ``root``, ``fstype`` and ``source``. A ``root_contains`` sign counts only on a mount
    from a block device: a pseudo filesystem's root can hold any text.
    """
    mounts = [mount for mount in mounts if isinstance(mount, Mapping)]
    own_root = next((mount for mount in reversed(mounts) if mount.get("mount_point") == "/"), {})
    found: list[SignMatch] = []
    for sign in check.signs:
        if sign.condition == "own_root_fstype":
            hits = [(own_root, value) for value in sign.values if own_root.get("fstype") == value]
        elif sign.condition == "mount_point":
            hits = [
                (mount, value)
                for mount in mounts
                for value in sign.values
                if mount.get("mount_point") == value
            ]
        else:
            hits = [
                (mount, value)
                for mount in mounts
                if str(mount.get("source") or "").startswith("/dev/")
                for value in sign.values
                if value in str(mount.get("root") or "")
            ]
        if hits:
            mount, value = hits[0]
            found.append(
                SignMatch(sign.shows, sign.condition, str(mount.get("mount_point") or ""), value)
            )
    return tuple(found)


def signs_text(matches: Iterable[SignMatch]) -> str:
    """What the signs show, in words; "" when there is none."""
    matches = tuple(matches)
    shown = list(dict.fromkeys(match.shows for match in matches))
    named = [_DISPLAY_NAMES.get(item, item) for item in shown if item != CONTAINER]
    if named:
        return " and ".join(named)
    if not shown:
        return ""
    root = next((match.value for match in matches if match.condition == "own_root_fstype"), "")
    return "likely a container" + (f" ({root} root)" if root else "")


# --- the command that runs the check ---------------------------------------------------------------------------------


def _is_required(parameter: Mapping[str, Any]) -> bool:
    return parameter.get("required") is True


def _names(parameter: Mapping[str, Any]) -> set[str]:
    return {str(parameter.get(key) or "").strip().casefold() for key in ("name", "cli_name")} - {""}


def _program_parameters(command: Mapping[str, Any], arguments: list[str]) -> dict[str, Any] | None:
    """The parameters that run ``READ_PROGRAM`` with ``arguments`` through this command, or ``None``.

    ``None`` means it is not a command that takes a program and its arguments and requires nothing else.
    """
    rows = command.get("commandparameters")
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        return None
    if len({str(row.get("parameter_group_name") or "Default") for row in rows}) != 1:
        return None
    programs = [
        row
        for row in rows
        if _names(row) & _PROGRAM_NAMES
        and _is_required(row)
        and str(row.get("type") or "").casefold() == "string"
    ]
    values = [
        row
        for row in rows
        if _names(row) & _ARGUMENT_NAMES
        and str(row.get("type") or "").casefold() in {"string", "array"}
    ]
    if len(programs) != 1 or len(values) != 1:
        return None
    if any(_is_required(row) for row in rows if row is not programs[0] and row is not values[0]):
        return None
    as_array = str(values[0].get("type") or "").casefold() == "array"
    return {
        str(programs[0]["name"]): READ_PROGRAM,
        str(values[0]["name"]): list(arguments) if as_array else " ".join(arguments),
    }


def read_command(check: EnvironmentCheck, surface: Any) -> tuple[str, dict[str, Any]] | None:
    """The one loaded command that can read the check's file, with its parameters.

    ``None`` when no command, or more than one, takes a program and its arguments. Decided by parameters, never by a
    command's or a payload's name.
    """
    found = []
    for command in surface if isinstance(surface, list) else []:
        parameters = (
            _program_parameters(command, [check.read_file])
            if isinstance(command, Mapping)
            else None
        )
        name = str(command.get("cmd") or "") if parameters is not None else ""
        if name:
            found.append((name, parameters))
    return found[0] if len(found) == 1 else None


# On the message of Sage's own check: which callback, integrity level and check it is for. Sage sets it; no model output
# can, so a read of the same file that a model proposes is never taken for the check.
CALL_TAG = "_sage_environment_check"


def call_tag(message: Any) -> dict[str, Any] | None:
    """What a message's check is for, or ``None`` when the message is not Sage's own check."""
    tag = (getattr(message, "additional_kwargs", None) or {}).get(CALL_TAG)
    return tag if isinstance(tag, dict) else None


def call_ids(messages: Iterable[Any]) -> frozenset[str]:
    """The tool call ids of Sage's own checks among these messages."""
    return frozenset(
        str(call.get("id") or "")
        for message in messages
        if call_tag(message) is not None
        for call in getattr(message, "tool_calls", None) or ()
    )


def check_arguments(
    callback_display_id: int, command: str, parameters: Mapping[str, Any]
) -> dict[str, Any]:
    """The task tool's arguments for the check."""
    return {
        "command": command,
        "parameters": json.loads(json.dumps(dict(parameters))),
        "callback_display_id": int(callback_display_id),
    }
