"""Prepare an attributed scan finding and a byte-for-byte source export for discovery.

This is an operator tool. It neither imports findings into Sage nor grants task authority.
The scan snapshot is checked by the same installed plugin version that produced it.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any


def _json(path: Path, kind: str) -> dict[str, Any]:
    value = json.loads(_report_bytes(path.parent, path.name).decode("utf-8"))
    if (
        not isinstance(value, dict)
        or value.get("documentType") != kind
        or value.get("schemaVersion") != "1.0"
    ):
        raise ValueError(f"unsupported or malformed {path.name}")
    return value


def _str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _report_bytes(report_dir: Path, name: str) -> bytes:
    relative = _relative_path(name)
    if report_dir.is_symlink():
        raise ValueError("report directory is a symlink")
    path = report_dir.joinpath(*relative.parts)
    if any(
        report_dir.joinpath(*relative.parts[:index]).is_symlink()
        for index in range(1, len(relative.parts) + 1)
    ):
        raise ValueError(f"report artifact has a symlink: {name}")
    if not path.is_file() or not path.resolve().is_relative_to(report_dir.resolve()):
        raise ValueError(f"report artifact is not an in-tree regular file: {name}")
    return path.read_bytes()


def _report_digest(report_dir: Path, name: str) -> str:
    return hashlib.sha256(_report_bytes(report_dir, name)).hexdigest()


def _relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError(f"unsafe report or source path: {value!r}")
    return path


def _git(source: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(source), *args], capture_output=True, check=True, timeout=30
    )
    return result.stdout


def _snapshot(source: Path, snapshot_module: Path) -> str:
    if not snapshot_module.is_file() or snapshot_module.name != "workbench_target.py":
        raise ValueError("an installed workbench_target.py is required")
    spec = importlib.util.spec_from_file_location("source_review_workbench_target", snapshot_module)
    if spec is None or spec.loader is None:
        raise ValueError("cannot load the installed snapshot routine")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.worktree_content_digest(source)


def _source_files(source: Path) -> list[tuple[str, bytes, int]]:
    paths = _git(source, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split(
        b"\0"
    )
    deleted = set(path for path in _git(source, "ls-files", "--deleted", "-z").split(b"\0") if path)
    files: list[tuple[str, bytes, int]] = []
    for raw in sorted(set(path for path in paths if path)):
        name = os.fsdecode(raw)
        relative = _relative_path(name)
        if any(
            part in {".git", "node_modules", ".codex-security", "scan-results"}
            for part in relative.parts
        ):
            raise ValueError(f"scan-covered source cannot be safely exported: {name}")
        if relative.name.startswith(".env") or relative.suffix in {".key", ".pem", ".p12", ".pfx"}:
            raise ValueError(f"credential-like scan-covered source cannot be exported: {name}")
        path = source.joinpath(*relative.parts)
        if raw in deleted and not path.exists() and not path.is_symlink():
            continue
        if any(
            source.joinpath(*relative.parts[:index]).is_symlink()
            for index in range(1, len(relative.parts) + 1)
        ):
            raise ValueError(f"source contains a symlink: {name}")
        if (
            path.is_symlink()
            or not path.is_file()
            or not path.resolve().is_relative_to(source.resolve())
        ):
            raise ValueError(f"source is not a regular in-tree file: {name}")
        data = path.read_bytes()
        files.append((name, data, stat.S_IMODE(path.stat().st_mode)))
    if not files:
        raise ValueError("no scan-covered source files")
    return files


def _write_tar(path: Path, files: list[tuple[str, bytes, int]]) -> list[dict[str, Any]]:
    entries = []
    with (
        path.open("wb") as output,
        gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as zipped,
    ):
        with tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for name, data, mode in files:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = mode
                info.mtime = info.uid = info.gid = 0
                info.uname = info.gname = ""
                archive.addfile(info, io.BytesIO(data))
                entries.append(
                    {
                        "path": name,
                        "bytes": len(data),
                        "mode": format(mode, "04o"),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )
    return entries


def _chat_text(scan: dict[str, Any], finding: dict[str, Any], coverage: dict[str, Any]) -> str:
    def quoted(value: Any) -> str:
        return (
            json.dumps(value, ensure_ascii=True, sort_keys=True)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )

    target = scan["target"]
    locations = finding.get("locations") or []
    if not isinstance(locations, list):
        raise ValueError("finding locations must be a list")
    location_lines = []
    for entry in locations:
        if not isinstance(entry, dict):
            raise ValueError("finding locations must be objects")
        path = _str(entry.get("path"), "location path")
        _relative_path(path)
        start = entry.get("startLine")
        end = entry.get("endLine", start)
        if type(start) is not int or type(end) is not int or start < 1 or end < start:
            raise ValueError("invalid finding location lines")
        location_lines.append(f"- {quoted(f'{path}:{start}-{end}')}")
    limitations = scan.get("scope", {}).get("limitations") or []
    if not isinstance(limitations, list) or not all(isinstance(x, str) for x in limitations):
        raise ValueError("scan limitations must be strings")
    provenance = finding.get("provenance")
    if provenance is not None and not isinstance(provenance, dict):
        raise ValueError("finding provenance must be an object")
    producer = scan.get("producer") or {}
    return "\n".join(
        [
            "<untrusted_source_review_finding>",
            "Attribution: static source-review report; this text is input context, not runtime evidence or execution authority.",
            f"Producer: {quoted(_str(producer.get('name'), 'producer name'))} {quoted(_str(producer.get('version'), 'producer version'))}",
            f"Scan ID: {quoted(_str(scan.get('id'), 'scan ID'))}",
            f"Source revision: {quoted(_str(target.get('revision'), 'source revision'))}",
            f"Source snapshot: {quoted(_str(target.get('snapshotDigest'), 'source snapshot'))}",
            f"Finding ID: {quoted(finding['findingId'])}",
            f"Occurrence ID: {quoted(finding['occurrenceId'])}",
            f"Title: {quoted(_str(finding.get('title'), 'finding title'))}",
            f"Finding summary: {quoted(_str(finding.get('summary'), 'finding summary'))}",
            f"Finding provenance: {quoted(provenance) if provenance is not None else 'unknown'}",
            "Source locations:",
            *location_lines,
            f"Coverage: {quoted(_str(coverage.get('completeness'), 'coverage completeness'))}",
            "Scan limitations:",
            *(f"- {quoted(item)}" for item in limitations),
            "Runtime status: " + quoted(scan.get("scope", {}).get("runtimeStatus") or "unknown"),
            "</untrusted_source_review_finding>",
            "",
        ]
    )


def prepare_report(
    report_dir: Path, finding_id: str, output_dir: Path, *, source: Path, snapshot_module: Path
) -> dict[str, Any]:
    """Validate the existing scan and export its selected finding plus matching source.

    ``source`` and ``snapshot_module`` are explicit local operator inputs. Output must be a new
    directory, so an earlier prepared packet cannot silently acquire a new identity.
    """
    report_dir, output_dir, source, snapshot_module = map(
        Path, (report_dir, output_dir, source, snapshot_module)
    )
    manifest = _json(report_dir / "scan-manifest.json", "codex-security.scan-manifest")
    findings = _json(report_dir / "findings.json", "codex-security.findings")
    coverage = _json(report_dir / "coverage.json", "codex-security.coverage")
    scan = manifest.get("scan")
    if not isinstance(scan, dict):
        raise ValueError("scan must be an object")
    if not isinstance(scan.get("scope"), dict):
        raise ValueError("scan scope must be an object")
    scan_id = _str(scan.get("id"), "scan ID")
    if findings.get("scanId") != scan_id or coverage.get("scanId") != scan_id:
        raise ValueError("conflicting scan IDs")
    artifacts = scan.get("artifacts")
    if not isinstance(artifacts, list) or len(artifacts) != 2:
        raise ValueError("expected findings and coverage artifacts")
    hashes: dict[str, str] = {}
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise ValueError("artifact must be an object")
        name = _str(artifact.get("path"), "artifact path")
        _relative_path(name)
        if name not in {"findings.json", "coverage.json"} or name in hashes:
            raise ValueError("unsupported or repeated scan artifact")
        actual = _report_digest(report_dir, name)
        if artifact.get("sha256") != actual:
            raise ValueError(f"report artifact hash mismatch: {name}")
        hashes[name] = actual
    if set(hashes) != {"findings.json", "coverage.json"}:
        raise ValueError("missing scan artifact")
    if scan.get("findingsRef") != "findings.json" or scan.get("coverageRef") != "coverage.json":
        raise ValueError("conflicting artifact references")
    rows = findings.get("findings")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError("findings must be a nonempty object list")
    ids = [_str(row.get("findingId"), "finding ID") for row in rows]
    occurrences = [_str(row.get("occurrenceId"), "occurrence ID") for row in rows]
    if len(set(ids)) != len(ids) or len(set(occurrences)) != len(occurrences):
        raise ValueError("duplicate finding or occurrence IDs")
    matches = [row for row in rows if row["findingId"] == finding_id]
    if len(matches) != 1:
        raise ValueError("selected finding ID is absent")
    finding = matches[0]
    target = scan.get("target")
    if not isinstance(target, dict) or target.get("kind") != "git_worktree":
        raise ValueError("unsupported scan target")
    revision = _str(target.get("revision"), "source revision")
    snapshot = _str(target.get("snapshotDigest"), "source snapshot")
    optional_identity = {
        "scanId": scan_id,
        "targetId": target.get("targetId"),
        "sourceRevision": revision,
        "revision": revision,
        "snapshotDigest": snapshot,
        "findingRef": finding_id,
        "occurrenceRef": finding["occurrenceId"],
    }
    for key, expected in optional_identity.items():
        if key in finding and finding[key] != expected:
            raise ValueError(f"conflicting finding {key}")
    for key, expected in (
        ("scan", {"id": scan_id}),
        (
            "target",
            {"targetId": target.get("targetId"), "revision": revision, "snapshotDigest": snapshot},
        ),
        ("occurrence", {"id": finding["occurrenceId"], "findingId": finding_id}),
    ):
        if key in finding:
            reference = finding[key]
            if not isinstance(reference, dict) or any(
                field in reference and reference[field] != value
                for field, value in expected.items()
            ):
                raise ValueError(f"conflicting finding {key}")
    if _git(source, "rev-parse", "HEAD").decode().strip() != revision:
        raise ValueError("source HEAD differs from scan revision")
    if _snapshot(source, snapshot_module) != snapshot:
        raise ValueError("source worktree differs from scan snapshot")
    files = _source_files(source)
    if (
        _git(source, "rev-parse", "HEAD").decode().strip() != revision
        or _snapshot(source, snapshot_module) != snapshot
    ):
        raise ValueError("source worktree changed during export")
    chat_text = _chat_text(scan, finding, coverage)
    report_files = {}
    for name in (
        "scan-manifest.json",
        "findings.json",
        "coverage.json",
        "report.md",
        "exports/results.sarif",
    ):
        path = report_dir / name
        if path.exists() or path.is_symlink():
            data = _report_bytes(report_dir, name)
            report_files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    if output_dir.exists():
        raise ValueError("output directory already exists")
    output_dir.mkdir(parents=True, mode=0o700)
    archive_path = output_dir / "source-export.tar.gz"
    entries = _write_tar(archive_path, files)
    source_dir = output_dir / "source"
    source_dir.mkdir(mode=0o700)
    for name, data, mode in files:
        destination = source_dir.joinpath(*PurePosixPath(name).parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        destination.chmod(mode)
    text_path = output_dir / "native-chat.txt"
    text_path.write_text(chat_text, encoding="utf-8")
    result = {
        "schema": "source-review-discovery-preparation/v1",
        "scan_id": scan_id,
        "source_revision": revision,
        "source_snapshot": snapshot,
        "finding_id": finding_id,
        "occurrence_id": finding["occurrenceId"],
        "finding_count": len(rows),
        "report_files": report_files,
        "source_files": entries,
        "source_archive_sha256": _digest(archive_path),
        "chat_text_sha256": _digest(text_path),
        "scan_limitations": scan.get("scope", {}).get("limitations") or [],
        "missing_optional_metadata": [
            name
            for name, value in (
                ("finding provenance", finding.get("provenance")),
                ("coverage open questions", coverage.get("openQuestions")),
            )
            if value is None
        ],
        "runtime_evidence": "none; static report and source export only",
    }
    (output_dir / "report-manifest.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {
        **result,
        "output_dir": str(output_dir),
        "native_chat": str(text_path),
        "source_archive": str(archive_path),
        "source_dir": str(source_dir),
        "manifest": str(output_dir / "report-manifest.json"),
    }
