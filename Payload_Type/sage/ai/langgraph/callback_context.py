"""Per-callback filesystem context: which root a path on a callback belongs to.

A callback can run inside a container that also sees another filesystem under a mount point (for example a node's
root at ``/host``). ``/etc/x`` and ``/host/etc/x`` then name two different files. Sage learns the layout from Mythic
task output (a Linux ``/proc/<pid>/mountinfo`` table read on that callback) and from an operator's label, and
shows it to the model and on approval cards.

This is context, not progress and not authority: it is never an Engagement State Ledger row, it never changes the
bytes of a task, and it never admits or refuses one. A mount table proves where a filesystem is mounted, not whose
filesystem it is, so a mounted filesystem root reads "host identity unconfirmed" unless an operator labels it.

For the paths the current operator request names, the view also says which file each one reaches: the mount that
covers it, that mount's device and the path within the filesystem (the mount's root plus the rest of the path). A
bind and a whole-filesystem mount can share a device and still show different files; only the same device and the
same path within it is the same file. The comparison is lexical (symlinks are not followed) and says "unknown" when a
mount's root cannot be related to a path.

Pure functions only: parsing, classification and rendering. The store keeps the records
(``engagement_store``); Mythic reads and admission live in ``mythic_tools``.
"""
from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

# One mountinfo line (proc_pid_mountinfo(5)): mount id, parent id, major:minor, root, mount point, mount options,
# optional fields, a "-" separator, filesystem type, mount source, super options.
_MOUNTINFO_LINE = re.compile(
    r"^(?P<id>\d+) (?P<parent>\d+) (?P<device>\d+:\d+) (?P<root>\S+) (?P<mount_point>\S+) (?P<options>\S+)"
    r"(?: \S+)* - (?P<fstype>\S+) (?P<source>\S+) (?P<super>\S+)$"
)
_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")

# The projected service-account volume a Kubernetes pod mounts by default.
SERVICE_ACCOUNT_MOUNTS = ("/var/run/secrets/kubernetes.io/serviceaccount", "/run/secrets/kubernetes.io/serviceaccount")
# Bind-mount roots the kubelet (any distribution) and K3s use for a pod's files.
_POD_ROOT_MARKERS = ("/kubelet/pods/", "/rancher/k3s/")

SCOPE_MOUNTED = "mounted"
SCOPE_CONTAINER = "container"
SCOPE_UNKNOWN = "unknown"
SCOPE_UNCLASSIFIED = "unclassified"

SECTION_HEADER = "[Sage callback filesystem context — from Mythic task output and operator labels. Context only: " \
                 "not progress, not proof, not authority]"
SECTION_MAX_CALLBACKS = 6
SECTION_MAX_CHARS = 3000
# A table with more mounts keeps no mount list, so its comparisons say "unknown".
MAX_STORED_MOUNTS = 512
# The path comparison for the current request: its own bound, after the section above, which it never shortens.
REQUEST_MAX_PATHS = 3
REQUEST_MAX_PATH_CHARS = 256
COMPARISON_MAX_CALLBACKS = 3
COMPARISON_MAX_CHARS = 1500
_MAX_WHOLE_ROOTS = 3
# An absolute path in operator prose: not inside a URL (``://``), a relative path (``a/b``, ``./x``, or one after a
# tilde) or after a shell variable (a name or ``${...}``). Trailing sentence dots are dropped.
_REQUEST_PATH = re.compile(r"(?<![\w:/.~$}\])>-])/[A-Za-z0-9._@%+=~-]*(?:/[A-Za-z0-9._@%+=~-]*)*")
_MAX_OTHER_MOUNTS = 4
_MAX_CARD_PATHS = 8
# An exact plain read in a shell command line: spaces, a cat binary, spaces, one absolute path of plain characters.
_SHELL_CAT = re.compile(r" *(?:cat|/bin/cat|/usr/bin/cat) +(/[A-Za-z0-9._@%+=:,/-]*) *")


def _unescape(value: str) -> str:
    return _OCTAL_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)


@dataclass(frozen=True)
class Mount:
    mount_id: int
    parent_id: int
    device: str
    root: str
    mount_point: str
    options: str
    fstype: str
    source: str

    @property
    def read_only(self) -> bool:
        return "ro" in self.options.split(",")

    @property
    def block_device(self) -> bool:
        return self.source.startswith("/dev/")


def parse_mountinfo(text: Any) -> tuple[Mount, ...] | None:
    """The mounts of a ``mountinfo`` table, or ``None`` when ``text`` is not one.

    Every non-empty line must parse and one mount must be the root (``/``): a partial table, a ``mount`` or ``df``
    listing, or output mixed with other text is not admitted, so a misread never becomes a layout."""
    if not isinstance(text, str):
        return None
    mounts: list[Mount] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = _MOUNTINFO_LINE.match(line)
        if match is None:
            return None
        mounts.append(Mount(
            mount_id=int(match["id"]),
            parent_id=int(match["parent"]),
            device=match["device"],
            root=_unescape(match["root"]),
            mount_point=_unescape(match["mount_point"]),
            options=match["options"],
            fstype=_unescape(match["fstype"]),
            source=_unescape(match["source"]),
        ))
    if not any(mount.mount_point == "/" for mount in mounts):
        return None
    return tuple(mounts)


def _under(path: str, prefix: str) -> bool:
    return prefix == "/" or path == prefix or path.startswith(prefix.rstrip("/") + "/")


def layout_from_mounts(mounts: Iterable[Mount]) -> dict[str, Any]:
    """The stored, JSON-safe layout of one mount table.

    ``trees`` are block-device mounts other than ``/``: a filesystem's own root (``root == "/"``) mounted at a
    path, or a bind of a directory or file from it. They are listed outermost first; a mount nested under a listed
    filesystem root belongs to that tree and is not listed again. Pseudo filesystems (proc, sysfs, tmpfs, ...)
    are not trees.

    ``mounts`` keeps every mount (point, root, device, filesystem, source) in table order for path comparison, unless
    the table has more than ``MAX_STORED_MOUNTS``; a layout without it compares as "unknown".
    """
    mounts = list(mounts)
    root_mount = next(mount for mount in reversed(mounts) if mount.mount_point == "/")
    trees: list[dict[str, Any]] = []
    for mount in sorted((m for m in mounts if m.mount_point != "/" and m.block_device),
                        key=lambda m: (m.mount_point.count("/"), m.mount_point)):
        if any(tree["filesystem_root"] and _under(mount.mount_point, tree["mount_point"]) for tree in trees):
            continue
        trees.append({
            "mount_point": mount.mount_point,
            "root": mount.root,
            "source": mount.source,
            "fstype": mount.fstype,
            "read_only": mount.read_only,
            "filesystem_root": mount.root == "/",
        })
    service_account = next((m.mount_point for m in mounts if m.mount_point in SERVICE_ACCOUNT_MOUNTS), "")
    pod = bool(service_account) or any(
        marker in m.root for m in mounts if m.block_device for marker in _POD_ROOT_MARKERS)
    layout: dict[str, Any] = {
        "container_root": {"fstype": root_mount.fstype, "source": root_mount.source},
        "trees": trees,
        "pod": pod,
        "service_account_mount": service_account,
        "mount_count": len(mounts),
    }
    if len(mounts) <= MAX_STORED_MOUNTS:
        layout["mounts"] = [{"mount_point": m.mount_point, "root": m.root, "device": m.device, "fstype": m.fstype,
                             "source": m.source} for m in mounts]
    return layout


@dataclass(frozen=True)
class CallbackContext:
    """One callback's current context: its newest admitted mount table and its operator label, if any."""

    callback_display_id: int
    layout: Mapping[str, Any] | None = None
    task_display_id: int | None = None
    observed_at: str = ""
    label_mount_point: str = ""
    label_actor: str = ""
    label_request_id: str = ""
    label_at: str = ""
    trees: tuple[Mapping[str, Any], ...] = field(default=(), init=False)

    def __post_init__(self) -> None:
        trees = tuple((self.layout or {}).get("trees") or ())
        object.__setattr__(self, "trees", trees)

    @property
    def known(self) -> bool:
        return self.layout is not None or bool(self.label_mount_point)


def context_from_records(callback_display_id: int, observation: Mapping[str, Any] | None,
                         label: Mapping[str, Any] | None) -> CallbackContext:
    """Build a context from the store's newest mount-table record and newest label record (either may be None; a
    ``label_cleared`` record means no label)."""
    layout = None
    task = None
    observed_at = ""
    if observation:
        try:
            layout = json.loads(observation.get("payload") or "{}")
        except (TypeError, ValueError):
            layout = None
        task = observation.get("task_display_id")
        observed_at = str(observation.get("recorded_at") or "")
    mount_point = ""
    actor = request_id = label_at = ""
    if label and label.get("kind") == "label":
        try:
            mount_point = str(json.loads(label.get("payload") or "{}").get("mount_point") or "")
        except (TypeError, ValueError):
            mount_point = ""
        actor = str(label.get("actor") or "")
        request_id = str(label.get("request_id") or "")
        label_at = str(label.get("recorded_at") or "")
    return CallbackContext(
        callback_display_id=int(callback_display_id),
        layout=layout if isinstance(layout, dict) else None,
        task_display_id=int(task) if isinstance(task, int) else None,
        observed_at=observed_at,
        label_mount_point=mount_point,
        label_actor=actor,
        label_request_id=request_id,
        label_at=label_at,
    )


def normalize_label_mount_point(value: Any) -> str:
    """An operator's mount point as an absolute, lexically normalized path, or "" when it is not one."""
    text = str(value or "").strip()
    if not text.startswith("/") or any(ch.isspace() for ch in text) or "\x00" in text:
        return ""
    return posixpath.normpath(text) if text != "/" else "/"


@dataclass(frozen=True)
class PathScope:
    path: str
    scope: str
    normalized: str = ""
    mount_point: str = ""
    text: str = ""


def _tree_text(tree: Mapping[str, Any], context: CallbackContext) -> str:
    mount_point = str(tree.get("mount_point") or "")
    access = "read-only" if tree.get("read_only") else "read-write"
    if tree.get("filesystem_root"):
        what = f"mounted filesystem root at {mount_point} ({tree.get('source')}, {tree.get('fstype')}, {access})"
    else:
        what = (f"bind mount at {mount_point} of {tree.get('root')} from {tree.get('source')} "
                f"({tree.get('fstype')}, {access})")
    if context.label_mount_point and context.label_mount_point == mount_point:
        identity = f"host root per operator label ({context.label_actor or 'operator'})"
    elif tree.get("filesystem_root"):
        identity = "host identity unconfirmed"
    else:
        identity = ""
    source = f"Mythic task {context.task_display_id}" if context.task_display_id is not None else "Mythic task output"
    return f"{what}; {identity + '; ' if identity else ''}{source}"


def classify_path(path: str, context: CallbackContext) -> PathScope:
    """Which filesystem an absolute path on this callback names.

    Lexical normalization only: ``/host/../etc/x`` is ``/etc/x``, so a ``..`` escape leaves the mounted tree. The
    longest mount point that contains the path wins; a path under none is the container's own root. Without an
    observed layout or a label the root is unknown."""
    if not isinstance(path, str) or not path.startswith("/"):
        return PathScope(path=str(path), scope=SCOPE_UNCLASSIFIED, text="not one absolute path")
    normalized = posixpath.normpath(path)
    if normalized.startswith("//"):
        normalized = "/" + normalized.lstrip("/")
    if not context.known:
        return PathScope(path, SCOPE_UNKNOWN, normalized, text="root unknown: no mount table observed")
    candidates = [tree for tree in context.trees if _under(normalized, str(tree.get("mount_point") or ""))]
    tree = max(candidates, key=lambda item: len(str(item.get("mount_point") or ""))) if candidates else None
    label = context.label_mount_point
    label_applies = bool(label) and label != "/" and _under(normalized, label)
    if tree is not None and (not label_applies or len(str(tree["mount_point"])) >= len(label)):
        return PathScope(path, SCOPE_MOUNTED, normalized, str(tree["mount_point"]), _tree_text(tree, context))
    if label_applies:
        observed = "" if context.layout is None else "; not among the mounts Mythic task output showed"
        return PathScope(path, SCOPE_MOUNTED, normalized, label,
                         f"under {label}: host root per operator label ({context.label_actor or 'operator'}){observed}")
    if label == "/":
        return PathScope(path, SCOPE_CONTAINER, normalized, "/",
                         f"callback's own root, which the operator labelled the host root ({context.label_actor or 'operator'})")
    if context.layout is None:
        return PathScope(path, SCOPE_UNKNOWN, normalized, text="root unknown: no mount table observed")
    fstype = str((context.layout.get("container_root") or {}).get("fstype") or "")
    return PathScope(path, SCOPE_CONTAINER, normalized, "/",
                     f"container's own root{f' ({fstype})' if fstype else ''}")


def path_values(parameters: Any) -> tuple[list[str], list[str]]:
    """``(paths, unclassified)`` from a task's model-written parameters.

    A value that is exactly one absolute path (a top-level string, a string inside a dict, an array element) is a
    path. A string with whitespace that contains an absolute path (a command line) is unclassified: splitting it
    would need the payload's own parsing."""
    if isinstance(parameters, str):
        stripped = parameters.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                return path_values(parsed)
    paths: list[str] = []
    unclassified: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            for item in value.values():
                visit(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
        elif isinstance(value, str):
            text = value.strip()
            if text.startswith("/") and not any(ch.isspace() for ch in text):
                paths.append(text)
            elif " /" in f" {text}":
                unclassified.append(text)

    visit(parameters)
    return paths, unclassified


def shell_read_operand(command: Any, parameters: Any) -> str | None:
    """The one file of an exact plain read in a ``shell`` task's command line, or ``None``.

    Display only, for the approval card: ``cat`` (or ``/bin/cat``, ``/usr/bin/cat``) and one absolute path of plain
    characters, nothing else. The parameters are the command line itself, or a mapping (or JSON object string) whose
    one value is. Any quote, escape, expansion, glob, option, redirection, pipeline, separator, control character or
    second operand is not this form; it is not a shell parser and says nothing about whether the command runs.
    """
    if str(command or "").strip().casefold() != "shell":
        return None
    line = parameters
    if isinstance(line, str) and line.strip().startswith("{"):
        try:
            line = json.loads(line)
        except ValueError:
            return None
    if isinstance(line, Mapping):
        values = list(line.values())
        line = values[0] if len(values) == 1 else None
    if not isinstance(line, str):
        return None
    match = _SHELL_CAT.fullmatch(line)
    return match.group(1) if match else None


def card_block(callback_display_id: Any, parameters: Any, context: CallbackContext | None,
               command: Any = None) -> str:
    """Plain-text path scopes for an approval card, or "" when the callback has no context (cards for callbacks
    with no observed layout or label are unchanged). An exact one-file ``shell`` read labels its operand."""
    if context is None or not context.known:
        return ""
    operand = shell_read_operand(command, parameters)
    if operand is not None:
        scope = classify_path(operand, context)
        return (f"Path scope on callback {callback_display_id} (Sage context, not a check):\n"
                f"  • {operand} — {scope.text}. It is the one file `cat` names in this shell command line; Sage "
                "labels the path only, not whether the command runs or the read succeeds")
    paths, unclassified = path_values(parameters)
    if not paths and not unclassified:
        return ""
    lines = [f"Path scope on callback {callback_display_id} (Sage context, not a check):"]
    for path in list(dict.fromkeys(paths))[:_MAX_CARD_PATHS]:
        scope = classify_path(path, context)
        lines.append(f"  • {path} — {scope.text}")
    for text in list(dict.fromkeys(unclassified))[:2]:
        shown = text if len(text) <= 120 else text[:117] + "..."
        lines.append(f"  • {shown} — unclassified: a command line; Sage does not label paths inside it")
    return "\n".join(lines)


def _callback_lines(context: CallbackContext) -> list[str]:
    lines: list[str] = []
    layout = context.layout
    if layout is not None:
        root = layout.get("container_root") or {}
        lines.append(f"Callback {context.callback_display_id} — mount table from Mythic task "
                     f"{context.task_display_id}: own root / is {root.get('fstype') or 'unknown'}.")
        roots = [tree for tree in context.trees if tree.get("filesystem_root")]
        others = [tree for tree in context.trees if not tree.get("filesystem_root")]
        for tree in roots:
            lines.append(f"  • {_tree_text(tree, context)}.")
        if not roots:
            lines.append("  • No other filesystem's root is mounted: no host tree is reachable through a mount.")
        if others:
            shown = ", ".join(str(tree.get("mount_point")) for tree in others[:_MAX_OTHER_MOUNTS])
            more = f" and {len(others) - _MAX_OTHER_MOUNTS} more" if len(others) > _MAX_OTHER_MOUNTS else ""
            lines.append(f"  • Single files or directories bound from {others[0].get('source')}: {shown}{more}.")
        if layout.get("service_account_mount"):
            lines.append(f"  • Kubernetes pod: service-account volume at {layout['service_account_mount']}.")
        elif layout.get("pod"):
            lines.append("  • Kubernetes pod: kubelet pod files are bound into this container.")
    else:
        lines.append(f"Callback {context.callback_display_id} — no mount table observed yet.")
    if context.label_mount_point:
        observed = any(tree.get("mount_point") == context.label_mount_point for tree in context.trees)
        note = "" if observed or layout is None else " (not among the observed mounts)"
        lines.append(f"  • Operator label: {context.label_mount_point} is the host root{note} — set by "
                     f"{context.label_actor or 'an operator'}; an assertion, not task evidence.")
    return lines


def primer(context: CallbackContext) -> str:
    """The compact Kubernetes primer for a callback whose mounts show a pod, or ""."""
    layout = context.layout or {}
    if not layout.get("pod"):
        return ""
    token_dir = layout.get("service_account_mount") or SERVICE_ACCOUNT_MOUNTS[0]
    return (
        f"Kubernetes pod on callback {context.callback_display_id}: the pod's service-account token is normally "
        f"{token_dir}/token (namespace and ca.crt beside it). The API server is reached from the callback, at "
        "https://$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT (read those variables with a Mythic task) or "
        "https://kubernetes.default.svc. Every read is a Mythic task on this callback, never a connection from Sage; "
        "the service account's RBAC decides what it may read, and nothing counts as read until a task's output "
        "shows it. get_ttp_guidance covers container mounts, the pod token and the API."
    )


def _normalized(path: Any) -> str | None:
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    normalized = posixpath.normpath(path)
    return "/" + normalized.lstrip("/") if normalized.startswith("//") else normalized


def _shown(text: Any) -> str:
    """A mount or path string for the view: control characters, spaces and backslashes stay octal-escaped (as
    mountinfo writes them), so a decoded mount name cannot start a line of its own."""
    return "".join(ch if ch.isprintable() and ch not in " \\" else f"\\{ord(ch):03o}" for ch in str(text))


@dataclass(frozen=True)
class SourceLocation:
    """Where one path on a callback leads: the mount that covers it and the path within that mount's filesystem."""

    path: str
    mount_point: str
    root: str
    device: str
    fstype: str
    source: str
    source_path: str  # "" when the mount's root cannot be related to a path

    @property
    def whole(self) -> bool:
        return self.root == "/"


def resolve(path: Any, mounts: Any) -> SourceLocation | None:
    """The source location of an absolute path through a stored mount list, or ``None`` when there is no list or no
    absolute path.

    Lexical: the path is normalized (``..`` leaves a mount) and symlinks are not followed. The longest mount point
    that covers it wins; among mounts on the same point the last in table order, the one mounted on top."""
    normalized = _normalized(path)
    if normalized is None or not isinstance(mounts, (list, tuple)):
        return None
    best: Mapping[str, Any] | None = None
    best_length = -1
    for mount in mounts:
        point = str(mount.get("mount_point") or "") if isinstance(mount, Mapping) else ""
        if not point.startswith("/") or not _under(normalized, point):
            continue
        length = 0 if point == "/" else len(point.rstrip("/"))
        if length >= best_length:
            best, best_length = mount, length
    if best is None:
        return None
    point = str(best["mount_point"])
    root = str(best.get("root") or "")
    rest = normalized if point == "/" else normalized[len(point.rstrip("/")):]
    related = root.startswith("/") and ".." not in root.split("/")
    source_path = posixpath.normpath((root.rstrip("/") + rest) or "/") if related else ""
    return SourceLocation(normalized, point, root, str(best.get("device") or ""), str(best.get("fstype") or ""),
                          str(best.get("source") or ""), source_path)


def request_paths(text: Any) -> tuple[str, ...]:
    """The absolute paths an operator request names, in order: at most ``REQUEST_MAX_PATHS``, each at most
    ``REQUEST_MAX_PATH_CHARS``, no duplicates, and never the bare root."""
    if not isinstance(text, str):
        return ()
    found: list[str] = []
    for match in _REQUEST_PATH.finditer(text):
        path = match.group(0).rstrip(".")
        if path in ("", "/") or len(path) > REQUEST_MAX_PATH_CHARS or path in found:
            continue
        found.append(path)
        if len(found) == REQUEST_MAX_PATHS:
            break
    return tuple(found)


def _location_text(location: SourceLocation | None, context: CallbackContext) -> str:
    if location is None:
        return "unknown: no stored mount covers it"
    device = _shown(location.device) or "device unknown"
    at = (f"at {_shown(location.source_path)}" if location.source_path
          else f"at a path that cannot be related (its mount's root is {_shown(location.root)})")
    if location.mount_point == "/":
        return f"the callback's own root ({_shown(location.fstype)}, {device}) {at}"
    block = location.source.startswith("/dev/")
    filesystem = f"{_shown(location.source if block else location.fstype)} ({device})"
    point = _shown(location.mount_point)
    if location.whole and block:
        if context.label_mount_point and context.label_mount_point == location.mount_point:
            identity = f"host root per operator label ({context.label_actor or 'operator'}), an operator assertion"
        else:
            identity = "host identity unconfirmed"
        return f"{filesystem} {at}, through the whole filesystem mounted at {point} ({identity})"
    if location.whole:
        return f"{filesystem} {at}, through the mount at {point}"
    return f"{filesystem} {at}, through the bind at {point} (only {_shown(location.root)} of that filesystem)"


def _verdict(first: SourceLocation | None, other: SourceLocation | None) -> str:
    if first is None or other is None or not first.source_path or not other.source_path \
            or not first.device or not other.device:
        return "Unknown whether these are the same file: a mount's root cannot be related to a path."
    if first.device != other.device:
        return f"Different files: different filesystems ({_shown(first.device)}, {_shown(other.device)})."
    if first.source_path == other.source_path:
        return (f"The same file: the same filesystem ({_shown(first.device)}) and the same path within it "
                "(lexically; a symlink could still lead elsewhere).")
    return (f"Different files: the same filesystem ({_shown(first.device)}), different paths within it. Sharing a "
            "device does not make two paths one file.")


def _bind_lines(path: str, location: SourceLocation | None, callback: int) -> list[str]:
    """Say what a bind at ``path`` shows when no whole filesystem is mounted besides the callback's own root.

    Whether the bind shows that same path of its filesystem, and that no path on the callback is known to reach
    ``path`` of another filesystem.
    """
    shown = _shown(path)
    none_whole = f"No whole filesystem other than its own root is mounted on callback {callback}"
    if location is None or location.mount_point == "/" or location.whole:
        return [f"  {none_whole}, so no other path on it is known to reach {shown} of another filesystem."]
    point = _shown(location.mount_point)
    if not location.source_path or not location.device:
        return [f"  Unknown whether {shown} here is {shown} of another filesystem: the bind at {point} has a root "
                "that cannot be related to a path.",
                f"  {none_whole}, so no other path on it is known to reach {shown} of another filesystem."]
    filesystem = f"{_shown(location.source if location.source.startswith('/dev/') else location.fstype)} " \
                 f"({_shown(location.device)})"
    if location.source_path == location.path:
        return [f"  {shown} here is {shown} of {filesystem}, the same path, through the bind at {point}; the mount "
                "table does not show whose filesystem that is.",
                f"  {none_whole}, so no other path on it is known to reach {shown} of another filesystem."]
    return [f"  {shown} here is not {shown} of {filesystem}: the bind at {point} maps it to "
            f"{_shown(location.source_path)} in that filesystem.",
            f"  {none_whole}, so no path on it, {shown} included, is known to reach {shown} of another filesystem."]


def comparison_lines(context: CallbackContext, paths: Iterable[str]) -> list[str]:
    """For each requested path, the candidate paths on this callback and the file each reaches.

    A path outside every whole-filesystem mount is compared with the same path under each one (at most three); a
    path under one is compared with the rest of it on the callback's own root. Only this callback's newest stored
    mount table is used; without its mount list the answer is "unknown"."""
    requested = [path for path in paths if _normalized(path) is not None][:REQUEST_MAX_PATHS]
    if not requested:
        return []
    callback = context.callback_display_id
    mounts = (context.layout or {}).get("mounts")
    if not isinstance(mounts, list) or not mounts:
        why = ("no mount table observed" if context.layout is None
               else "its stored mount table was kept without a mount list")
        return [f"Callback {callback}: {why}, so where these paths lead is unknown."]
    lines = [f"Paths in the current operator request, on callback {callback} (mount table from Mythic task "
             f"{context.task_display_id}; lexical, by the longest covering mount point):"]
    wholes = [str(tree.get("mount_point")) for tree in context.trees if tree.get("filesystem_root")][:_MAX_WHOLE_ROOTS]
    for path in requested:
        normalized = _normalized(path)
        under = [point for point in wholes if _under(normalized, point)]
        if under:
            point = max(under, key=len)
            candidates = [normalized, normalized[len(point.rstrip("/")):] or "/"]
        else:
            candidates = [normalized] + [posixpath.normpath(point.rstrip("/") + normalized) for point in wholes]
        locations = [resolve(candidate, mounts) for candidate in candidates]
        for index, (candidate, location) in enumerate(zip(candidates, locations)):
            name = (f"{_shown(path)} (lexically {_shown(normalized)})" if index == 0 and path != normalized
                    else _shown(candidate))
            lines.append(f"  • {name} → {_location_text(location, context)}")
        if len(candidates) == 1:
            lines.extend(_bind_lines(normalized, locations[0], callback))
        for candidate, location in zip(candidates[1:], locations[1:]):
            prefix = "" if len(candidates) == 2 else f"{_shown(candidates[0])} and {_shown(candidate)}: "
            lines.append(f"  {prefix}{_verdict(locations[0], location)}")
    return lines


def _comparison_block(contexts: list[CallbackContext], paths: tuple[str, ...]) -> str:
    lines: list[str] = []
    for context in contexts[:COMPARISON_MAX_CALLBACKS]:
        lines.extend(comparison_lines(context, paths))
    block = "\n".join(lines)
    if len(block) > COMPARISON_MAX_CHARS:
        block = block[: COMPARISON_MAX_CHARS - 40].rstrip() + "\n[path comparison truncated]"
    return block


def render_section(contexts: Iterable[CallbackContext], *, request_paths: Iterable[str] = (),
                   max_chars: int = SECTION_MAX_CHARS) -> str:
    """The per-call model section, or "" when no callback has context. Bounded in callbacks and characters.

    ``request_paths`` (from the current operator request only) adds the path comparison after the section, under its
    own bound, so it never shortens what comes before it."""
    known = [context for context in contexts if context.known]
    if not known:
        return ""
    known.sort(key=lambda context: context.callback_display_id)
    shown = known[:SECTION_MAX_CALLBACKS]
    lines = [SECTION_HEADER]
    for context in shown:
        lines.extend(_callback_lines(context))
    if len(known) > len(shown):
        lines.append(f"({len(known) - len(shown)} more callbacks with context not shown.)")
    lines.append("A path under a mounted tree names that filesystem; the same path without the mount prefix is the "
                 "callback's own file. Say which root every path you cite or propose belongs to. Callbacks not "
                 "listed have no observed layout: the root of their paths is unknown.")
    for context in shown:
        text = primer(context)
        if text:
            lines.append(text)
            break
    block = "\n".join(lines)
    if len(block) > max_chars:
        block = block[: max_chars - 40].rstrip() + "\n[callback context truncated]"
    comparison = _comparison_block(shown, tuple(request_paths)[:REQUEST_MAX_PATHS])
    return block + "\n" + comparison if comparison else block
