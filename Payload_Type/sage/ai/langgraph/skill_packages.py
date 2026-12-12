"""Operator-supplied Agent Skills packages: discovery, integrity, provenance and review.

A package is a directory holding ``SKILL.md`` (YAML frontmatter with ``name`` and ``description``, then a
Markdown body) and optional supporting files, as the Agent Skills specification defines
(https://agentskills.io/specification). Sage treats every package as knowledge only: nothing in it is executed,
and no field in it (``allowed-tools`` included) grants a tool, an approval or a scope.

Each package is read once into an in-memory snapshot. The inventory of that snapshot (every regular file's path,
length and SHA-256) is the identity a signature and a review attach to:

- ``official``   a valid Ed25519 signature by a key the trust file lists with role ``official``;
- ``community``  a valid signature by a key listed with role ``community``;
- ``unverified`` unsigned where no signature is required, or signed by an unknown or revoked key;
- ``tampered``   a signature by a listed key that does not verify, or a required signature that is missing or
                 made by another key. Never admitted.

A package reaches a model only when it is valid, not tampered, and either ``official`` or approved by a review
record that names its exact source, name, digest, provenance and key. A changed file changes the digest, so an
earlier review no longer matches.

This module is pure (stdlib, PyYAML, cryptography): no Mythic and no model, so every rule is testable offline.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

try:  # package import (runtime) or flat import (some tests and scripts)
    from . import ttp_library
except ImportError:  # pragma: no cover
    import ttp_library  # type: ignore[no-redef]

# Payload_Type/sage/ (mounted at /Mythic in the container).
_SAGE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SKILLS_DIR = _SAGE_ROOT / "skills"
PROMPTS_DIR = _SAGE_ROOT / "prompts"

INVENTORY_FORMAT = "sage-skill-inventory/1"
SIGNATURE_FORMAT = "sage-skill-signature/1"
TRUST_FILE_NAME = "trust.yaml"
REVIEWS_FILE_NAME = "reviews.yaml"
SIGNATURE_SUFFIX = ".sig"

OFFICIAL = "official"
COMMUNITY = "community"
UNVERIFIED = "unverified"
TAMPERED = "tampered"
BUNDLED = "bundled"

REVIEW_APPROVED = "approved"
REVIEW_REQUIRED = "required"
REVIEW_NOT_REQUIRED = "not required"
REVIEW_NOT_APPLICABLE = "n/a"

MAX_PACKAGES_PER_SOURCE = 64
MAX_FILES_PER_PACKAGE = 256
MAX_PACKAGE_BYTES = 8 * 1024 * 1024
MAX_CATALOG_BYTES = 64 * 1024 * 1024
MAX_SKILL_MD_BYTES = 256 * 1024
MAX_BODY_CHARS = 48_000
MAX_REFERENCE_BYTES = 256 * 1024
MAX_TRUST_FILE_BYTES = 256 * 1024
MAX_SIGNATURE_BYTES = 4096
CATALOG_CHARS = 12_000

_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_SEGMENT_RE = re.compile(r"^[^\x00-\x1f\x7f/\\]+$")
_KNOWN_FIELDS = frozenset({"name", "description", "license", "compatibility", "metadata", "allowed-tools"})

# Fixed reasons. Each names the rule, never the offending input.
R_NO_SKILL_MD = "no SKILL.md in the package directory"
R_LINK = "the package contains a symbolic link"
R_SPECIAL = "the package contains a file that is not a regular file or directory"
R_UNSAFE_PATH = "a file path in the package is not a plain relative UTF-8 path"
R_TOO_MANY_FILES = f"the package has more than {MAX_FILES_PER_PACKAGE} files"
R_TOO_LARGE = f"the package is larger than {MAX_PACKAGE_BYTES} bytes"
R_CATALOG_FULL = f"the configured skills exceed {MAX_CATALOG_BYTES} bytes in total"
R_UNREADABLE = "a file in the package could not be read"
R_FRONTMATTER = "SKILL.md does not start with a YAML frontmatter block"
R_YAML = "SKILL.md frontmatter is not valid YAML"
R_DUPLICATE_KEY = "SKILL.md frontmatter repeats a field"
R_NOT_MAPPING = "SKILL.md frontmatter is not a mapping"
R_NAME = "the name is missing or is not 1-64 lowercase letters, digits and single hyphens"
R_NAME_DIR = "the name does not match the package directory"
R_DESCRIPTION = "the description is missing, empty or longer than 1024 characters"
R_COMPATIBILITY = "compatibility is not text of at most 500 characters"
R_METADATA = "metadata is not a map of text keys to text values"
R_FIELD_TYPE = "a frontmatter field has the wrong type"
R_SKILL_MD_SIZE = f"SKILL.md is larger than {MAX_SKILL_MD_BYTES} bytes"
R_BODY_SIZE = f"the SKILL.md body is longer than {MAX_BODY_CHARS} characters"
R_ENCODING = "SKILL.md is not UTF-8 text"
R_DUPLICATE_NAME = "another configured package has the same name"
R_TOO_MANY_PACKAGES = f"the source has more than {MAX_PACKAGES_PER_SOURCE} packages"
R_SIGNATURE_FILE = "the signature file is unreadable or malformed"
R_SIGNATURE_INVALID = "the signature does not verify against the package contents"
R_SIGNATURE_REQUIRED = "the trust file requires a signature by a named key, and it is missing or by another key"
R_TAMPERED = "the package failed its integrity check"
R_REVIEW = "waiting for a review record matching this exact package"
R_CATALOG_BUDGET = "not listed: the skill catalog is full"


class SkillConfigError(ValueError):
    """The deployment's skill configuration cannot be used. The message names the setting, never a value."""


@dataclass(frozen=True)
class SkillSource:
    label: str
    root: Path


@dataclass(frozen=True)
class SkillConfig:
    sources: tuple[SkillSource, ...]
    trust_file: Path | None
    reviews_file: Path | None


@dataclass(frozen=True)
class TrustKey:
    key_id: str
    role: str
    public_key: bytes
    revoked: bool = False


@dataclass(frozen=True)
class TrustPolicy:
    keys: Mapping[str, TrustKey] = field(default_factory=dict)
    require_signature: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ReviewRecord:
    source: str
    name: str
    digest: str
    provenance: str
    key_id: str
    decision: str


@dataclass(frozen=True)
class Snapshot:
    """Every regular file of one package, read once. ``files`` keeps only what activation may return."""

    name: str
    inventory: bytes
    digest: str  # "sha256:<hex>" of ``inventory``
    paths: tuple[str, ...]
    skill_md: bytes
    references: Mapping[str, bytes]
    total_bytes: int


@dataclass(frozen=True)
class SkillPackage:
    source: str
    name: str
    description: str
    digest: str
    provenance: str
    key_id: str
    review: str
    admitted: bool
    reason: str
    body: str
    references: Mapping[str, str]
    ignored_fields: tuple[str, ...] = ()
    listed: bool = False

    @property
    def qualified_name(self) -> str:
        return f"{self.source}/{self.name}"

    @property
    def digest_prefix(self) -> str:
        return self.digest.split(":", 1)[-1][:12]

    def receipt(self) -> dict[str, str]:
        """Identity without content: what an activation card and the status view show."""
        return {
            "skill": self.name,
            "source": self.source,
            "digest": self.digest,
            "provenance": self.provenance,
            "review": self.review,
        }


@dataclass(frozen=True)
class RejectedPackage:
    source: str
    display_name: str
    reason: str


@dataclass(frozen=True)
class FirstPartyPackage:
    """A Sage-shipped knowledge file seen through the package view. Never activated through skills."""

    source: str
    name: str
    original_id: str
    description: str
    digest: str
    provenance: str = BUNDLED


@dataclass(frozen=True)
class SkillCatalog:
    packages: tuple[SkillPackage, ...] = ()
    rejected: tuple[RejectedPackage, ...] = ()
    first_party: tuple[FirstPartyPackage, ...] = ()
    sources: tuple[SkillSource, ...] = ()
    config_error: str = ""
    trust_error: str = ""
    reviews_error: str = ""

    @property
    def listed(self) -> tuple[SkillPackage, ...]:
        return tuple(package for package in self.packages if package.listed)

    def resolve(self, requested: Any) -> SkillPackage | None:
        """The listed package an activation request names, or None.

        Accepted: the exact listed name, or ``<source>/<name>``. Nothing is normalised: a case change, a path,
        whitespace or a name that only another source or a rejected package uses resolves to nothing.
        """
        if not isinstance(requested, str):
            return None
        for package in self.listed:
            if requested == package.name or requested == package.qualified_name:
                return package
        return None


# --- configuration ---------------------------------------------------------------------------------------------------


def _setting(environ: Mapping[str, str], key: str) -> str:
    return str(environ.get(key, "") or "").strip()


def config_from_env(environ: Mapping[str, str] | None = None, *, service_root: Path | None = None) -> SkillConfig:
    """Resolve the skill configuration from ``SAGE_SKILLS_DIR``, ``SAGE_SKILL_TRUST_FILE`` and
    ``SAGE_SKILL_REVIEWS_FILE``. Relative paths resolve against the service directory (``/Mythic``)."""
    environ = os.environ if environ is None else environ
    root = _SAGE_ROOT if service_root is None else service_root
    raw = _setting(environ, "SAGE_SKILLS_DIR")
    entries = [item.strip() for item in raw.split(",")] if raw else [str(DEFAULT_SKILLS_DIR if service_root is None
                                                                         else root / "skills")]
    sources: list[SkillSource] = []
    labels: set[str] = set()
    for entry in entries:
        if not entry:
            raise SkillConfigError("SAGE_SKILLS_DIR has an empty entry")
        path = Path(entry)
        if not path.is_absolute():
            path = root / path
        label = path.name
        if not label:
            raise SkillConfigError("SAGE_SKILLS_DIR names a directory without a base name")
        if label in labels:
            raise SkillConfigError("SAGE_SKILLS_DIR names two directories with the same base name")
        labels.add(label)
        sources.append(SkillSource(label=label, root=path))

    def file_setting(key: str, default_name: str) -> Path | None:
        value = _setting(environ, key)
        if value:
            path = Path(value)
            return path if path.is_absolute() else root / path
        return sources[0].root / default_name if sources else None

    return SkillConfig(
        sources=tuple(sources),
        trust_file=file_setting("SAGE_SKILL_TRUST_FILE", TRUST_FILE_NAME),
        reviews_file=file_setting("SAGE_SKILL_REVIEWS_FILE", REVIEWS_FILE_NAME),
    )


# --- strict YAML -----------------------------------------------------------------------------------------------------


class _DuplicateKeyError(yaml.YAMLError):
    pass


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping which repeats a key (PyYAML keeps the last one silently)."""


def _construct_strict_mapping(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    loader.flatten_mapping(node)
    seen: set[Any] = set()
    for key_node, _value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in seen
        except TypeError:
            raise yaml.constructor.ConstructorError(None, None, "unhashable key", key_node.start_mark)
        if duplicate:
            raise _DuplicateKeyError("duplicate key")
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_strict_mapping)


def _strict_yaml(text: str) -> Any:
    """Parse with the strict loader. Any failure surfaces as a ``yaml.YAMLError``: PyYAML raises plain
    ``ValueError`` while constructing an impossible timestamp, and ``RecursionError`` on deep nesting, and one
    package's header must never take down the catalog it sits in."""
    try:
        return yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError, MemoryError) as exc:
        raise yaml.YAMLError(type(exc).__name__) from None


# --- snapshot and inventory ------------------------------------------------------------------------------------------


class _PackageRejected(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _safe_relative(parts: Iterable[str]) -> str:
    segments = list(parts)
    for segment in segments:
        if segment in {"", ".", ".."} or not _SAFE_SEGMENT_RE.match(segment):
            raise _PackageRejected(R_UNSAFE_PATH)
        try:
            segment.encode("utf-8")
        except UnicodeEncodeError:
            raise _PackageRejected(R_UNSAFE_PATH)
    return "/".join(segments)


def _read_regular(path: Path, expected: os.stat_result, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise _PackageRejected(R_UNREADABLE)
    try:
        current = os.fstat(fd)
        if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise _PackageRejected(R_UNREADABLE)
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        raise _PackageRejected(R_UNREADABLE)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise _PackageRejected(R_TOO_LARGE)
    return data


def inventory_bytes(name: str, entries: Iterable[tuple[str, int, str]]) -> bytes:
    """The canonical bytes a signature covers: format, package name, then one ``<sha256> <length> <path>`` line per
    regular file, sorted by the path's UTF-8 bytes. Enumeration order on disk never changes them."""
    lines = [INVENTORY_FORMAT, f"name {name}"]
    for path, length, digest in sorted(entries, key=lambda item: item[0].encode("utf-8")):
        lines.append(f"{digest} {length} {path}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def digest_of(inventory: bytes) -> str:
    return "sha256:" + hashlib.sha256(inventory).hexdigest()


def snapshot_package(directory: Path, *, budget: int = MAX_PACKAGE_BYTES) -> Snapshot:
    """Read one package directory once. Raises ``_PackageRejected`` with a fixed reason."""
    try:
        top = os.lstat(directory)
    except OSError:
        raise _PackageRejected(R_UNREADABLE)
    if stat.S_ISLNK(top.st_mode):
        raise _PackageRejected(R_LINK)
    if not stat.S_ISDIR(top.st_mode):
        raise _PackageRejected(R_SPECIAL)
    entries: list[tuple[str, int, str]] = []
    skill_md = b""
    references: dict[str, bytes] = {}
    total = 0
    pending: list[tuple[Path, tuple[str, ...]]] = [(directory, ())]
    while pending:
        current, prefix = pending.pop()
        try:
            names = sorted(os.listdir(current))
        except OSError:
            raise _PackageRejected(R_UNREADABLE)
        for entry_name in names:
            path = current / entry_name
            relative = _safe_relative(prefix + (entry_name,))
            try:
                info = os.lstat(path)
            except OSError:
                raise _PackageRejected(R_UNREADABLE)
            if stat.S_ISLNK(info.st_mode):
                raise _PackageRejected(R_LINK)
            if stat.S_ISDIR(info.st_mode):
                pending.append((path, prefix + (entry_name,)))
                continue
            if not stat.S_ISREG(info.st_mode):
                raise _PackageRejected(R_SPECIAL)
            if len(entries) >= MAX_FILES_PER_PACKAGE:
                raise _PackageRejected(R_TOO_MANY_FILES)
            data = _read_regular(path, info, max(0, budget - total))
            total += len(data)
            if total > budget:
                raise _PackageRejected(R_TOO_LARGE)
            entries.append((relative, len(data), hashlib.sha256(data).hexdigest()))
            if relative == "SKILL.md":
                skill_md = data
            elif relative.startswith("references/") and len(data) <= MAX_REFERENCE_BYTES:
                references[relative] = data
    if not any(path == "SKILL.md" for path, _, _ in entries):
        raise _PackageRejected(R_NO_SKILL_MD)
    inventory = inventory_bytes(directory.name, entries)
    return Snapshot(
        name=directory.name,
        inventory=inventory,
        digest=digest_of(inventory),
        paths=tuple(sorted((path for path, _, _ in entries), key=lambda item: item.encode("utf-8"))),
        skill_md=skill_md,
        references=references,
        total_bytes=total,
    )


# --- SKILL.md format -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ParsedSkill:
    name: str
    description: str
    body: str
    ignored_fields: tuple[str, ...]


def parse_skill_md(data: bytes, directory_name: str) -> ParsedSkill:
    """Validate SKILL.md against the specification's required fields. Raises ``_PackageRejected``."""
    if len(data) > MAX_SKILL_MD_BYTES:
        raise _PackageRejected(R_SKILL_MD_SIZE)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _PackageRejected(R_ENCODING)
    if text.startswith("﻿"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise _PackageRejected(R_FRONTMATTER)
    end = next((index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") == "---"), None)
    if end is None:
        raise _PackageRejected(R_FRONTMATTER)
    try:
        meta = _strict_yaml("".join(lines[1:end]))
    except _DuplicateKeyError:
        raise _PackageRejected(R_DUPLICATE_KEY)
    except yaml.YAMLError:
        raise _PackageRejected(R_YAML)
    if not isinstance(meta, dict):
        raise _PackageRejected(R_NOT_MAPPING)
    name = meta.get("name")
    if not isinstance(name, str) or len(name) > 64 or not _NAME_RE.match(name):
        raise _PackageRejected(R_NAME)
    if name != directory_name:
        raise _PackageRejected(R_NAME_DIR)
    description = meta.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise _PackageRejected(R_DESCRIPTION)
    compatibility = meta.get("compatibility")
    if compatibility is not None and (not isinstance(compatibility, str) or len(compatibility) > 500):
        raise _PackageRejected(R_COMPATIBILITY)
    metadata = meta.get("metadata")
    if metadata is not None and (not isinstance(metadata, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in metadata.items())):
        raise _PackageRejected(R_METADATA)
    license_value = meta.get("license")
    if license_value is not None and not isinstance(license_value, str):
        raise _PackageRejected(R_FIELD_TYPE)
    allowed = meta.get("allowed-tools")
    if allowed is not None and not isinstance(allowed, (str, list)):
        raise _PackageRejected(R_FIELD_TYPE)
    body = "".join(lines[end + 1:]).strip()
    if len(body) > MAX_BODY_CHARS:
        raise _PackageRejected(R_BODY_SIZE)
    ignored = tuple(sorted(str(key) for key in meta if key not in _KNOWN_FIELDS or key == "allowed-tools"))
    return ParsedSkill(name=name, description=description.strip(), body=body, ignored_fields=ignored)


# --- trust, signatures and reviews -----------------------------------------------------------------------------------


def _read_small_text(path: Path, limit: int) -> str | None:
    """A small operator file, or None when absent. Raises SkillConfigError when present but unusable."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise SkillConfigError("unreadable")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise SkillConfigError("not a regular file")
    if info.st_size > limit:
        raise SkillConfigError("too large")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise SkillConfigError("unreadable")


def load_trust_policy(path: Path | None) -> TrustPolicy:
    """Parse the trust file. Absent means no recognised keys and no required signatures."""
    if path is None:
        return TrustPolicy()
    text = _read_small_text(path, MAX_TRUST_FILE_BYTES)
    if text is None:
        return TrustPolicy()
    try:
        data = _strict_yaml(text) or {}
    except yaml.YAMLError:
        raise SkillConfigError("not valid YAML")
    if not isinstance(data, dict):
        raise SkillConfigError("not a mapping")
    keys: dict[str, TrustKey] = {}
    for item in data.get("keys") or []:
        if not isinstance(item, dict):
            raise SkillConfigError("a key entry is not a mapping")
        key_id = item.get("id")
        role = item.get("role")
        public = item.get("public_key")
        revoked = item.get("revoked", False)
        if not isinstance(key_id, str) or not _KEY_ID_RE.match(key_id) or key_id in keys:
            raise SkillConfigError("a key id is missing, malformed or repeated")
        if role not in {OFFICIAL, COMMUNITY}:
            raise SkillConfigError("a key role is not official or community")
        if not isinstance(revoked, bool):
            raise SkillConfigError("a revoked flag is not true or false")
        try:
            raw = base64.b64decode(str(public), validate=True)
        except (binascii.Error, ValueError):
            raise SkillConfigError("a public key is not base64")
        if len(raw) != 32:
            raise SkillConfigError("a public key is not a raw 32-byte Ed25519 key")
        keys[key_id] = TrustKey(key_id=key_id, role=role, public_key=raw, revoked=revoked)
    required: dict[str, str] = {}
    for name, key_id in (data.get("require_signature") or {}).items():
        if not isinstance(name, str) or not _NAME_RE.match(name) or not isinstance(key_id, str):
            raise SkillConfigError("a require_signature entry is malformed")
        required[name] = key_id
    return TrustPolicy(keys=keys, require_signature=required)


def load_reviews(path: Path | None) -> tuple[ReviewRecord, ...]:
    if path is None:
        return ()
    text = _read_small_text(path, MAX_TRUST_FILE_BYTES)
    if text is None:
        return ()
    try:
        data = _strict_yaml(text) or {}
    except yaml.YAMLError:
        raise SkillConfigError("not valid YAML")
    if not isinstance(data, dict):
        raise SkillConfigError("not a mapping")
    records: list[ReviewRecord] = []
    for item in data.get("reviews") or []:
        if not isinstance(item, dict):
            raise SkillConfigError("a review entry is not a mapping")
        values = {field_name: item.get(field_name, "") for field_name in
                  ("source", "name", "digest", "provenance", "key", "decision")}
        if not all(isinstance(value, str) for value in values.values()):
            raise SkillConfigError("a review field is not text")
        records.append(ReviewRecord(
            source=values["source"], name=values["name"], digest=values["digest"],
            provenance=values["provenance"], key_id=values["key"], decision=values["decision"],
        ))
    return tuple(records)


def _verify_ed25519(public_key: bytes, signature: bytes, message: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        return True
    except (InvalidSignature, ValueError):
        return False


def _read_signature(root: Path, name: str) -> tuple[str, bytes] | None:
    """(key id, signature bytes) from ``<root>/<name>.sig``; None when absent. Raises _PackageRejected."""
    path = root / f"{name}{SIGNATURE_SUFFIX}"
    try:
        text = _read_small_text(path, MAX_SIGNATURE_BYTES)
    except SkillConfigError:
        raise _PackageRejected(R_SIGNATURE_FILE)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        raise _PackageRejected(R_SIGNATURE_FILE)
    if not isinstance(data, dict) or data.get("format") != SIGNATURE_FORMAT or data.get("name") != name:
        raise _PackageRejected(R_SIGNATURE_FILE)
    key_id = data.get("key")
    if not isinstance(key_id, str) or not _KEY_ID_RE.match(key_id):
        raise _PackageRejected(R_SIGNATURE_FILE)
    try:
        signature = base64.b64decode(str(data.get("signature", "")), validate=True)
    except (binascii.Error, ValueError):
        raise _PackageRejected(R_SIGNATURE_FILE)
    if len(signature) != 64:
        raise _PackageRejected(R_SIGNATURE_FILE)
    return key_id, signature


def resolve_provenance(snapshot: Snapshot, signature: tuple[str, bytes] | None, policy: TrustPolicy,
                       name: str) -> tuple[str, str, str]:
    """(provenance, key id, reason). Integrity failures take precedence over missing trust."""
    required_key = policy.require_signature.get(name)
    if signature is None:
        if required_key:
            return TAMPERED, "", R_SIGNATURE_REQUIRED
        return UNVERIFIED, "", ""
    key_id, raw = signature
    if required_key and key_id != required_key:
        return TAMPERED, key_id, R_SIGNATURE_REQUIRED
    key = policy.keys.get(key_id)
    if key is None:
        if required_key:
            return TAMPERED, key_id, R_SIGNATURE_REQUIRED
        return UNVERIFIED, key_id, ""
    if not _verify_ed25519(key.public_key, raw, snapshot.inventory):
        return TAMPERED, key_id, R_SIGNATURE_INVALID
    if key.revoked:
        if required_key:
            return TAMPERED, key_id, R_SIGNATURE_REQUIRED
        return UNVERIFIED, key_id, ""
    return key.role, key_id, ""


def review_status(package_source: str, name: str, digest: str, provenance: str, key_id: str,
                  reviews: Iterable[ReviewRecord]) -> str:
    if provenance == TAMPERED:
        return REVIEW_NOT_APPLICABLE
    for record in reviews:
        if (record.decision == REVIEW_APPROVED and record.source == package_source and record.name == name
                and record.digest == digest and record.provenance == provenance and record.key_id == key_id):
            return REVIEW_APPROVED
    return REVIEW_NOT_REQUIRED if provenance == OFFICIAL else REVIEW_REQUIRED


def review_line(package: SkillPackage) -> str:
    """The reviews.yaml entry that would approve exactly this package (no content, no path)."""
    return (f'  - {{source: {package.source}, name: {package.name}, digest: "{package.digest}", '
            f'provenance: {package.provenance}, key: "{package.key_id}", decision: approved}}')


# --- the catalog -----------------------------------------------------------------------------------------------------


def _display_name(entry_name: str) -> str:
    return entry_name if len(entry_name) <= 64 and _NAME_RE.match(entry_name) else "<invalid name>"


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def catalog_entry_text(package: SkillPackage) -> str:
    return f"- `{package.name}` ({package.source}): {_one_line(package.description)}"


def _decode_references(references: Mapping[str, bytes]) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for path, data in references.items():
        try:
            decoded[path] = data.decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary references are inventoried and signed but never returned as text
    return decoded


def _candidate_directories(source: SkillSource) -> tuple[list[str], str]:
    try:
        info = os.lstat(source.root)
    except FileNotFoundError:
        return [], ""
    except OSError:
        return [], "unreadable"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return [], "not a directory"
    try:
        names = sorted(os.listdir(source.root))
    except OSError:
        return [], "unreadable"
    candidates = []
    for entry_name in names:
        if entry_name.startswith((".", "_")):
            continue
        try:
            entry = os.lstat(source.root / entry_name)
        except OSError:
            continue
        if stat.S_ISDIR(entry.st_mode) or stat.S_ISLNK(entry.st_mode):
            candidates.append(entry_name)
    return candidates, ""


def load_catalog(config: SkillConfig, *, include_first_party: bool = True) -> SkillCatalog:
    """Verify every configured package once and decide which are admitted and listed."""
    trust_error = reviews_error = ""
    try:
        policy = load_trust_policy(config.trust_file)
    except SkillConfigError as exc:
        policy, trust_error = TrustPolicy(), str(exc)
    try:
        reviews = load_reviews(config.reviews_file)
    except SkillConfigError as exc:
        reviews, reviews_error = (), str(exc)

    found: list[SkillPackage] = []
    rejected: list[RejectedPackage] = []
    source_errors: list[str] = []
    total = 0
    for source in config.sources:
        candidates, error = _candidate_directories(source)
        if error:
            source_errors.append(f"{source.label}: {error}")
        for index, entry_name in enumerate(candidates):
            display = _display_name(entry_name)
            if index >= MAX_PACKAGES_PER_SOURCE:
                rejected.append(RejectedPackage(source.label, display, R_TOO_MANY_PACKAGES))
                continue
            try:
                snapshot = snapshot_package(source.root / entry_name,
                                            budget=min(MAX_PACKAGE_BYTES, MAX_CATALOG_BYTES - total))
                total += snapshot.total_bytes
                parsed = parse_skill_md(snapshot.skill_md, entry_name)
                signature = _read_signature(source.root, parsed.name)
            except _PackageRejected as exc:
                reason = R_CATALOG_FULL if exc.reason == R_TOO_LARGE and total >= MAX_CATALOG_BYTES else exc.reason
                rejected.append(RejectedPackage(source.label, display, reason))
                continue
            provenance, key_id, reason = resolve_provenance(snapshot, signature, policy, parsed.name)
            review = review_status(source.label, parsed.name, snapshot.digest, provenance, key_id, reviews)
            if provenance == TAMPERED:
                admitted, reason = False, reason or R_TAMPERED
            elif review in {REVIEW_APPROVED, REVIEW_NOT_REQUIRED}:
                admitted, reason = True, ""
            else:
                admitted, reason = False, R_REVIEW
            found.append(SkillPackage(
                source=source.label, name=parsed.name, description=parsed.description, digest=snapshot.digest,
                provenance=provenance, key_id=key_id, review=review, admitted=admitted, reason=reason,
                body=parsed.body if admitted else "", references=_decode_references(snapshot.references)
                if admitted else {}, ignored_fields=parsed.ignored_fields,
            ))

    # A name two configured packages share is ambiguous: neither is admitted.
    counts: dict[str, int] = {}
    for package in found:
        counts[package.name] = counts.get(package.name, 0) + 1
    unique: list[SkillPackage] = []
    for package in found:
        if counts[package.name] > 1:
            rejected.append(RejectedPackage(package.source, package.name, R_DUPLICATE_NAME))
        else:
            unique.append(package)

    # Deterministic catalog: admitted packages in (source, name) order, within a fixed character budget.
    listed_ids: set[tuple[str, str]] = set()
    used = 0
    for package in sorted((p for p in unique if p.admitted), key=lambda p: (p.source, p.name)):
        size = len(catalog_entry_text(package)) + 1
        if used + size > CATALOG_CHARS:
            continue
        used += size
        listed_ids.add((package.source, package.name))
    packages = []
    for package in sorted(unique, key=lambda p: (p.source, p.name)):
        listed = (package.source, package.name) in listed_ids
        if package.admitted and not listed:
            package = SkillPackage(**{**package.__dict__, "reason": R_CATALOG_BUDGET})
        packages.append(SkillPackage(**{**package.__dict__, "listed": listed}))
    return SkillCatalog(
        packages=tuple(packages),
        rejected=tuple(sorted(rejected, key=lambda r: (r.source, r.display_name, r.reason))),
        first_party=first_party_packages() if include_first_party else (),
        sources=config.sources,
        config_error="; ".join(source_errors),
        trust_error=trust_error,
        reviews_error=reviews_error,
    )


def load_catalog_from_env(environ: Mapping[str, str] | None = None, *,
                          include_first_party: bool = True) -> SkillCatalog:
    try:
        config = config_from_env(environ)
    except SkillConfigError as exc:
        return SkillCatalog(config_error=str(exc),
                            first_party=first_party_packages() if include_first_party else ())
    return load_catalog(config, include_first_party=include_first_party)


def load_session_catalog() -> SkillCatalog:
    """The catalog one chat session verifies when it starts: operator packages only. Never raises: an unusable
    configuration admits nothing, and ``config_error`` names the exception type."""
    try:
        return load_catalog_from_env(include_first_party=False)
    except Exception as exc:
        return SkillCatalog(config_error=type(exc).__name__)


# --- first-party knowledge in the same view --------------------------------------------------------------------------


def spec_name(identifier: str) -> str:
    """A spec-valid package name for a first-party identifier: lowercase, ``_`` and other separators to single
    hyphens. The original identifier is kept beside it."""
    lowered = re.sub(r"[^a-z0-9]+", "-", str(identifier).lower()).strip("-")
    return lowered[:64].rstrip("-") or "unnamed"


def _file_digest(path: Path) -> str:
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def first_party_packages() -> tuple[FirstPartyPackage, ...]:
    """Sage's shipped TTP cards, Mythic-agent files and prompts, mapped to package records for the status view.

    Read through their existing loaders, so hidden TTP cards stay hidden and an absent ``mythic_agents/``
    yields nothing. The loaders and tools that serve them are unchanged."""
    packages: list[FirstPartyPackage] = []
    for slug, frontmatter, _body in ttp_library.iter_ttps():
        packages.append(FirstPartyPackage(
            source="sage-ttps", name=spec_name(slug), original_id=slug,
            description=_one_line(str(frontmatter.get("name") or slug)),
            digest=_file_digest(ttp_library.TTP_DIR / f"{slug}.md"),
        ))
    agents_dir = ttp_library.MYTHIC_AGENTS_DIR
    if agents_dir.is_dir():
        for path in sorted(agents_dir.glob("*.md")):
            try:
                frontmatter, _ = ttp_library.parse_markdown(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            packages.append(FirstPartyPackage(
                source="sage-agents", name=spec_name(path.stem), original_id=path.stem,
                description=_one_line(str(frontmatter.get("name") or path.stem)), digest=_file_digest(path),
            ))
    if PROMPTS_DIR.is_dir():
        for path in sorted(PROMPTS_DIR.glob("*.md")):
            if path.stem.upper() == "README":
                continue
            try:
                frontmatter, _ = ttp_library.parse_markdown(path.read_text(encoding="utf-8"))
            except Exception:
                frontmatter = {}
            packages.append(FirstPartyPackage(
                source="sage-prompts", name=spec_name(path.stem), original_id=path.stem,
                description=_one_line(str(frontmatter.get("description") or path.stem)), digest=_file_digest(path),
            ))
    return tuple(packages)


# --- signing (offline operator command) ------------------------------------------------------------------------------


def sign_inventory(private_key_bytes: bytes, inventory: bytes) -> bytes:
    """Ed25519 signature over the canonical inventory with a raw 32-byte private key."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey.from_private_bytes(private_key_bytes).sign(inventory)


def signature_document(name: str, key_id: str, signature: bytes) -> str:
    return json.dumps({"format": SIGNATURE_FORMAT, "name": name, "key": key_id,
                       "signature": base64.b64encode(signature).decode("ascii")}, sort_keys=True) + "\n"


def inspect_package(directory: Path) -> Snapshot:
    """Public entry for the offline command: the snapshot, or ValueError with the fixed reason."""
    try:
        snapshot = snapshot_package(directory)
        parse_skill_md(snapshot.skill_md, directory.name)
        return snapshot
    except _PackageRejected as exc:
        raise ValueError(exc.reason) from None
