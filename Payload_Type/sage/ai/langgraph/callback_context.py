"""Per-callback context: what each callback is, and which root a path on it belongs to.

The view opens with one line of facts per active callback: its system, architecture, host, user, privilege and
container status. They come from Mythic's callback record (reported by the agent, or known from the payload's build)
and are read again before every model call; only the container status rests on a saved mount table, read with the
signs in the container tradecraft file (``environment_check``).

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
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping

try:
    from . import environment_check
except ImportError:  # pragma: no cover - loaded top-level by an operator script
    import environment_check  # type: ignore

# One mountinfo line (proc_pid_mountinfo(5)): mount id, parent id, major:minor, root, mount point, mount options,
# optional fields, a "-" separator, filesystem type, mount source, super options.
_MOUNTINFO_LINE = re.compile(
    r"^(?P<id>\d+) (?P<parent>\d+) (?P<device>\d+:\d+) (?P<root>\S+) (?P<mount_point>\S+) (?P<options>\S+)"
    r"(?: \S+)* - (?P<fstype>\S+) (?P<source>\S+) (?P<super>\S+)$"
)
_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")

SCOPE_MOUNTED = "mounted"
SCOPE_CONTAINER = "container"
SCOPE_UNKNOWN = "unknown"
SCOPE_UNCLASSIFIED = "unclassified"

SECTION_HEADER = "[Sage callback filesystem context — from Mythic records, task output and operator labels. " \
                 "Context, not progress, proof or authority]"
SECTION_MAX_CALLBACKS = 6
SECTION_MAX_CHARS = 3000
FACTS_MAX_CALLBACKS = 12
# The least room a filesystem context that has to be cut keeps: the step's own, and any other.
STEP_CONTEXT_MIN_CHARS, CONTEXT_MIN_CHARS = SECTION_MAX_CHARS // 2, 400
_FACT_MAX_CHARS = 64
_SYSTEM_MAX_CHARS = 100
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
    the table has more than ``MAX_STORED_MOUNTS``; a layout without it compares as "unknown" and keeps the container
    signs found in it (``signs``), because they can no longer be read from the list.
    """
    mounts = list(mounts)
    rows = [{"mount_point": m.mount_point, "root": m.root, "device": m.device, "fstype": m.fstype,
             "source": m.source} for m in mounts]
    check = environment_check.load_check()
    signs = environment_check.find_signs(check, rows) if check is not None else ()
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
    layout: dict[str, Any] = {
        "container_root": {"fstype": root_mount.fstype, "source": root_mount.source},
        "trees": trees,
        "pod": any(sign.shows == environment_check.KUBERNETES for sign in signs),
        "service_account_mount": _service_account_mount(signs),
        "mount_count": len(mounts),
    }
    if len(mounts) <= MAX_STORED_MOUNTS:
        layout["mounts"] = rows
    else:
        layout["signs"] = [asdict(sign) for sign in signs]
    return layout


def _service_account_mount(signs: Iterable[environment_check.SignMatch]) -> str:
    """Where the pod's service-account volume is mounted, or "" when the Kubernetes sign is another mount."""
    return next((sign.mount_point for sign in signs
                 if sign.shows == environment_check.KUBERNETES and sign.condition == "mount_point"), "")


def container_signs(layout: Mapping[str, Any] | None) -> tuple[environment_check.SignMatch, ...] | None:
    """The tradecraft file's container signs in a saved mount table, or ``None`` when they cannot be read.

    Read from the saved mount list each time, so a sign added to the file also applies to a table saved earlier. A
    table kept without its list answers with the signs found when it was saved; one saved before Sage kept those has
    only its Kubernetes flag."""
    if not isinstance(layout, Mapping):
        return None
    mounts = layout.get("mounts")
    if isinstance(mounts, list) and mounts:
        check = environment_check.load_check()
        return None if check is None else environment_check.find_signs(check, mounts)
    if isinstance(layout.get("signs"), list):
        return tuple(environment_check.SignMatch(**{key: str(sign.get(key) or "") for key in (
            "shows", "condition", "mount_point", "value")}) for sign in layout["signs"] if isinstance(sign, Mapping))
    if not layout.get("pod"):
        return None
    volume = str(layout.get("service_account_mount") or "")
    return (environment_check.SignMatch(environment_check.KUBERNETES, "mount_point" if volume else "root_contains",
                                        volume),)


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
        signs = container_signs(layout) or ()
        if _service_account_mount(signs):
            lines.append(f"  • Kubernetes pod: service-account volume at {_service_account_mount(signs)}.")
        elif any(sign.shows == environment_check.KUBERNETES for sign in signs):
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
    signs = container_signs(context.layout) or ()
    if not any(sign.shows == environment_check.KUBERNETES for sign in signs):
        return ""
    check = environment_check.load_check()
    # Another Kubernetes sign says nothing about the volume: name the first place the file lists for it.
    listed = check.values(environment_check.KUBERNETES, "mount_point") if check is not None else ()
    token_dir = _service_account_mount(signs) or (listed[0] if listed else "")
    token = f"{token_dir}/token" if token_dir else "the file named token in its service-account volume"
    return (
        f"Kubernetes pod on callback {context.callback_display_id}: the pod's service-account token is normally "
        f"{token} (namespace and ca.crt beside it). The API server is reached from the callback, at "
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


# --- one line of facts per active callback ----------------------------------------------------------------------------

LINUX, WINDOWS, MACOS = "Linux", "Windows", "macOS"
_SYSTEM_NAMES = re.compile(r"(?P<linux>linux)|(?P<windows>windows)|(?P<macos>darwin|macos|mac os|os x)", re.IGNORECASE)

# Why a callback's container status has no answer from a mount table (``engagement_store`` keeps these outcomes).
CHECK_ISSUED, CHECK_UNREADABLE, CHECK_DECLINED = "issued", "unreadable", "declined"


def _system_named(text: str) -> str:
    """The system a reported string names first, or "" when it names none Sage knows (a distribution name alone)."""
    match = _SYSTEM_NAMES.search(text)
    return {"linux": LINUX, "windows": WINDOWS, "macos": MACOS}[match.lastgroup] if match else ""


def _reported(value: Any, limit: int = _FACT_MAX_CHARS) -> str:
    """Text the target controls, safe to quote on one line: no control or format characters, no quote, bounded."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value if value is not None else ""))
    text = " ".join(text.replace('"', "'").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class CallbackFacts:
    """One active callback as Mythic records it now. Held in memory only: every model call reads it again."""

    callback_display_id: int
    os: str = ""
    built_for: str = ""  # the system the callback's payload was built for
    architecture: str = ""
    host: str = ""
    user: str = ""
    domain: str = ""
    integrity_level: int | None = None

    @property
    def system(self) -> str:
        """The system the agent reported or, when its report names none, the one its payload was built for."""
        return _system_named(self.os) or _system_named(self.built_for)


def facts_from_row(row: Mapping[str, Any]) -> CallbackFacts | None:
    """The facts in one Mythic callback row, or ``None`` when the row names no callback."""
    number = row.get("display_id")
    if type(number) is not int:
        return None
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    level = row.get("integrity_level")
    return CallbackFacts(
        callback_display_id=number,
        os=_reported(row.get("os"), _SYSTEM_MAX_CHARS),
        built_for=_reported(payload.get("os")),
        architecture=_reported(row.get("architecture")),
        host=_reported(row.get("host")),
        user=_reported(row.get("user")),
        domain=_reported(row.get("domain")),
        integrity_level=level if type(level) is int else None,
    )


def _system_text(facts: CallbackFacts, short: bool = False) -> str:
    reported, built = _system_named(facts.os), _system_named(facts.built_for)
    if short and (reported or built and not facts.os):  # a report Sage has no name for keeps its own words, below
        note = (f" (its payload was built for {built})" if reported and built and reported != built
                else "" if reported else " (from the payload's build)")
        return f"{reported or built}{note}"
    if reported and built and reported != built:
        return f'{reported} reported by the agent ("{facts.os}"), but its payload was built for {built}'
    if reported:
        return f'{reported}, reported by the agent ("{facts.os}")'
    said = f'the agent reported "{facts.os}"' if facts.os else "the agent reported none"
    if built:
        return f"{built}, from the payload's build ({said})"
    return f'unknown ({said}; its payload was built for "{facts.built_for}")' if facts.built_for else f"unknown ({said})"


def _privilege_text(facts: CallbackFacts) -> str:
    """Mythic's integrity level in the words of the callback's system. Mythic also stores 2 when an agent reports no
    level, so an ordinary level is worded as Mythic's record and never as proof."""
    level, system = facts.integrity_level, facts.system
    if system in (LINUX, MACOS) and facts.user == "root":
        return "root"
    if level is None or not system:
        return "unknown" if level is None else f"integrity level {level} in Mythic's record"
    if system == WINDOWS:
        name = ("low integrity" if level < 2 else "medium integrity, not elevated" if level == 2
                else "high integrity, elevated administrator" if level == 3 else "SYSTEM")
        return f"{name} (level {level} in Mythic's record)"
    return f"{'elevated' if level >= 3 else 'not recorded as elevated'} (level {level} in Mythic's record)"


@dataclass(frozen=True)
class CheckOutcome:
    """The remembered result of a container check that left no mount table."""

    kind: str
    task_display_id: int | None = None


def container_text(context: CallbackContext | None, outcome: CheckOutcome | None) -> str:
    """Container status with its evidence. No sign is worded as exactly that: one file cannot prove a host."""
    if context is not None and context.layout is not None:
        source = f"its mount table (task {context.task_display_id})"
        signs = container_signs(context.layout)
        if signs is None:
            return f"unknown (container signs could not be read from {source})"
        text = environment_check.signs_text(signs)
        return f"{text}, by {source}" if text else f"no container sign in {source}"
    kind = outcome.kind if outcome is not None else ""
    if kind == CHECK_ISSUED:
        return f"unknown (check still running, task {outcome.task_display_id})"
    if kind == CHECK_UNREADABLE:
        return f"unknown (could not be read, task {outcome.task_display_id})"
    return "unknown (check declined)" if kind == CHECK_DECLINED else "unknown (not checked)"


def facts_line(facts: CallbackFacts, context: CallbackContext | None = None,
               outcome: CheckOutcome | None = None, *, short: bool = False) -> str:
    """One callback's facts. Values the agent reported are quoted, so none of them can pass for Sage's own words. The
    ``short`` line states the same facts without the agent's own system text and where each fact comes from."""
    user = facts.user
    if user and facts.domain and facts.system == WINDOWS and "\\" not in user:
        user = f"{facts.domain}\\{user}"

    def quoted(value: str) -> str:
        return f'"{value}"' if value else "unknown"

    privilege, container = _privilege_text(facts), container_text(context, outcome)
    if short:
        privilege = privilege.partition(" (level ")[0]
        container = container.replace(", by its mount table (", " (")
    return (f"Callback {facts.callback_display_id} facts — system: {_system_text(facts, short)}; architecture: "
            f"{quoted(facts.architecture)}; host: {quoted(facts.host)}; user: {quoted(user)}; privilege: "
            f"{privilege}; container: {container}.")


def render_section(contexts: Iterable[CallbackContext], *, facts: Iterable[CallbackFacts] = (),
                   outcomes: Mapping[int, CheckOutcome] | None = None, focus: int | None = None,
                   request_paths: Iterable[str] = (), max_chars: int = SECTION_MAX_CHARS) -> str:
    """The per-call model section, or "" when there is nothing to show. Bounded in callbacks and characters.

    One facts line per active callback comes first: that of ``focus``, the current step's callback, then the newest.
    The filesystem context of the callbacks that have any follows; ``_fit`` says what gives way when both do not fit.
    With no active callback there are no facts, and the first contexts show, cut where the space ends.
    ``request_paths`` (from the current operator request only) adds the path comparison after the section, under its
    own bound, so it never shortens what comes before it."""
    saved = {context.callback_display_id: context for context in contexts}
    known = [saved[number] for number in sorted(saved) if saved[number].known]
    ordered = sorted(facts, key=lambda item: (item.callback_display_id != focus, -item.callback_display_id))
    if not known and not ordered:
        return ""
    section = _fit(known, ordered, saved, outcomes or {}, focus, max_chars) if ordered \
        else _filesystem_block(known, max_chars)
    comparison = _comparison_block(known[:SECTION_MAX_CALLBACKS], tuple(request_paths)[:REQUEST_MAX_PATHS])
    return section + "\n" + comparison if comparison else section


def _fit(known: list[CallbackContext], ordered: list[CallbackFacts], saved: Mapping[int, CallbackContext],
         outcomes: Mapping[int, CheckOutcome], focus: int | None, max_chars: int) -> str:
    """The header, the facts lines and the filesystem contexts, within ``max_chars``.

    When they do not all fit, these give way in order: the contexts of callbacks that are no longer active; the length
    of the facts lines after the first; the contexts of other active callbacks; the end of the one context that stays;
    whole facts lines. The oldest context and the last line go first. The context that stays is that of ``focus``, else
    of the newest active callback that has one. That of ``focus`` keeps half of the section before a line goes. The
    limit of ``SECTION_MAX_CALLBACKS`` contexts drops them in the same order."""
    def line(item: CallbackFacts, short: bool = False) -> str:
        number = item.callback_display_id
        return facts_line(item, saved.get(number), outcomes.get(number), short=short)

    def text() -> str:
        left = len(ordered) - len(lines)
        return "\n" + "\n".join(lines + ([f"({left} more active callbacks not shown.)"] if left else []))

    def too_long() -> bool:
        return len(_filesystem_block(kept, max_chars, len(known))) + len(text()) > max_chars

    active = {item.callback_display_id for item in ordered}
    live = [context for context in known if context.callback_display_id in active]
    stays = next((context for context in live if context.callback_display_id == focus), live[-1] if live else None)
    gone = [context for context in known if context.callback_display_id not in active]
    others = [context for context in live if context is not stays]
    over = max(len(known) - SECTION_MAX_CALLBACKS, 0)
    kept = [context for context in known if context not in (gone + others)[:over]]
    lines = [line(item) for item in ordered[:FACTS_MAX_CALLBACKS]]
    for context in gone[over:]:
        if too_long():
            kept.remove(context)
    for index in range(len(lines) - 1, 0, -1):
        if too_long():
            lines[index] = line(ordered[index], short=True)
    for context in others[max(over - len(gone), 0):]:
        if too_long():
            kept.remove(context)
    least = min(len(_filesystem_block(kept, max_chars, len(known))),
                STEP_CONTEXT_MIN_CHARS if stays and stays.callback_display_id == focus else CONTEXT_MIN_CHARS)
    while len(lines) > 1 and len(text()) + least > max_chars:
        lines.pop()
    block = _filesystem_block(kept, max_chars - len(text()), len(known))
    return SECTION_HEADER + text() + block[len(SECTION_HEADER):]


def _filesystem_block(known: list[CallbackContext], max_chars: int, total: int | None = None) -> str:
    """The header and the filesystem context of ``known``. ``total`` counts the callbacks that have context when
    ``known`` is only some of them."""
    shown = known[:SECTION_MAX_CALLBACKS]
    left = (len(known) if total is None else total) - len(shown)
    lines = [SECTION_HEADER]
    for context in shown:
        lines.extend(_callback_lines(context))
    more = f"({left} more callbacks with context not shown.)" if left else ""
    if more:
        lines.append(more)
    if not shown:
        return "\n".join(lines)
    lines.append("A path under a mounted tree names that filesystem; the same path without the mount prefix is the "
                 "callback's own file. Say which root every path you cite or propose belongs to. Without a "
                 "mount table or label here, the root of a callback's paths is unknown.")
    for context in shown:
        text = primer(context)
        if text:
            lines.append(text)
            break
    block = "\n".join(lines)
    if len(block) > max_chars:
        end = "\n[callback context truncated]" + (f"\n{more}" if more else "")  # the count outlives the cut
        block = "\n".join(line for line in lines if line != more)[: max_chars - 11 - len(end)].rstrip() + end
    return block
