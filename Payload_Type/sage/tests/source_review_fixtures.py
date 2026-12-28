"""Synthetic Codex Security Plugin reports in the recorded export shape.

Provenance: the key names, nesting, value types and both manifest shapes were read from four real plugin exports
(schema 1.0; 5 to 12 findings each). Every identity and every text here is invented; none of it comes from a real
report. ``target.kind`` is ``git_worktree`` with a ``snapshotDigest``, or ``git_revision`` without one and sometimes
without ``scope.runtimeStatus``. Some recorded locations have no ``endLine``.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

SCAN_ID = "scan-0f3a"
REVISION = "4c1d7e02b9a86f35d0c2e81947ab6fd3509e7c14"
SEVERITIES = ("critical", "high", "medium", "low")


def finding(number: int, **changes: Any) -> dict[str, Any]:
    """One finding with every recorded key; ``changes`` replaces a key, and a value of ``None`` removes it."""
    path = f"src/module_{number}.js"
    row: dict[str, Any] = {
        "findingId": f"finding-{number:03d}",
        "occurrenceId": f"occurrence-{number:03d}",
        "ruleId": f"rule-{number:03d}",
        "title": f"Synthetic weakness number {number}",
        "summary": f"Handler {number} returns a record without checking who owns it.",
        "severity": {"level": SEVERITIES[number % 4], "rationale": "Synthetic rationale.",
                     "changeConditions": "Synthetic condition."},
        "confidence": {"level": "high", "rationale": "Synthetic."},
        "taxonomy": {"category": "access-control", "cwe": ["CWE-639"]},
        "identity": {"anchor": f"anchor-{number}"},
        "fingerprints": {"algorithm": "synthetic/v1", "primary": f"print-{number}"},
        "locations": [{"path": path, "startLine": 10 + number, "endLine": 12 + number, "role": "sink"},
                      {"path": "src/routes.js", "startLine": 40 + number, "role": "entrypoint"}],
        "codeEvidence": [{"id": "e1", "path": path, "startLine": 10 + number, "endLine": 12 + number,
                          "language": "javascript", "role": "sink", "label": "Lookup",
                          "code": "const row = await db.find(req.params.id);\nif (row && !row.gone) send(row);",
                          "explanation": "No ownership check."}],
        "rootCause": {"summary": "The handler trusts the identifier.", "evidenceRefs": ["e1"]},
        "attackPath": {"summary": "Change the identifier in the request.", "limitations": ["Not run."],
                       "impact": {"level": "high", "why": "Reads another record."},
                       "likelihood": {"level": "high", "why": "Any signed-in user."},
                       "reachability": {"attacker": "signed-in user", "entrypoint": f"GET /records/{number}",
                                        "outcome": "reachable", "summary": "Routed."},
                       "dataflow": {"source": "path parameter", "sink": "find", "outcome": "reaches",
                                    "summary": "Direct.", "evidenceRefs": ["e1"]}},
        "validation": {"method": "static", "summary": "Read the source.", "assertions": ["No check."],
                       "counterEvidence": ["None."], "limitations": ["Runtime not tested."],
                       "evidenceRefs": ["e1"]},
        "preventiveControls": ["Check ownership."],
        "remediation": "Compare the owner with the session user.",
        "remediationTests": ["Another user gets 404."],
        "provenance": {"source": "synthetic"},
    }
    row.update(changes)
    return {key: value for key, value in row.items() if value is not None}


def report(contents: int | list[dict[str, Any]] = 3, /, *, scan_id: str = SCAN_ID, **changes: Any) -> bytes:
    """A report with this many findings, or with these; ``changes`` replaces a key of the document."""
    rows = [finding(number) for number in range(1, contents + 1)] if isinstance(contents, int) else contents
    value = {"documentType": "codex-security.findings", "schemaVersion": "1.0", "scanId": scan_id,
             "findings": rows, **changes}
    return json.dumps(value, indent=2, sort_keys=True).encode()


def manifest(report_bytes: bytes, *, kind: str = "git_worktree", scan_id: str = SCAN_ID,
             revision: str | None = REVISION, scope: dict[str, Any] | None = None, **changes: Any) -> bytes:
    """The manifest that names ``report_bytes``; ``kind`` picks one of the two recorded target shapes."""
    target: dict[str, Any] = {"kind": kind, "displayName": "synthetic-app", "targetId": "target-1"}
    if revision is not None:
        target["revision"] = revision
    limits: dict[str, Any] = {"includePaths": ["."], "summary": "Synthetic scope.", "validationMode": "static",
                              "limitations": ["The application was not run."]}
    if kind == "git_worktree":
        target["snapshotDigest"] = "codex-security-snapshot/v1:sha256:" + "ab" * 32
        limits["runtimeStatus"] = "not run"
    scan = {
        "id": scan_id, "status": "complete", "producer": {"name": "synthetic-plugin", "version": "1.2.3"},
        "startedAt": "2026-01-01T00:00:00Z", "completedAt": "2026-01-01T01:00:00Z",
        "target": target, "scope": limits if scope is None else scope,
        "findingsRef": "findings.json", "coverageRef": "coverage.json",
        "artifacts": [
            {"path": "findings.json", "mediaType": "application/json",
             "sha256": hashlib.sha256(report_bytes).hexdigest()},
            {"path": "coverage.json", "mediaType": "application/json", "sha256": "cd" * 32}],
        **changes,
    }
    return json.dumps({"documentType": "codex-security.scan-manifest", "schemaVersion": "1.0", "scan": scan},
                      indent=2, sort_keys=True).encode()
