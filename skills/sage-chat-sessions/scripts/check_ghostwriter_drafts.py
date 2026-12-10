#!/usr/bin/env python3
"""Live check for `/report ghostwriter`: drafts land in Ghostwriter, one per proven weakness, secret-free, idempotent.

Operator tool. It drives a fresh conversation channel in native Mythic Chat as the Mythic user it logs in as, reads
Ghostwriter directly with the operator's own API token (never through Sage), reads Mythic as the oracle, and runs the
container helper `ghostwriter_container_probe.py` for the projection and the model arms. It prints booleans, counts
and ids only, and writes a run record with no credential value in it.

  readiness     G1 (with --commit) and the checker's own G2 reads; no chat request, no write
  record-schema the Ghostwriter schema as the token's role sees it, pruned to the root fields Sage and this check
                use, written as SDL to --record (the offline tests validate every request against it); read only
  record-probe  one model call on the container's route with every library candidate; saves the raw response
  dry-run       the verify step on the report as it is, with no `/report ghostwriter` request: G1 (with --commit),
                G2 (checker and Sage), G3 and G6 must pass, and P1 must fail. It needs the branch deployed: `dev`
                has neither `/report ghostwriter check` nor the projection G3 reads.
  attempt       the frozen check: gates G1-G6, then pass rules P1-P8, read once. The record's `negative_arm` keeps,
                per class, the ids offered, the answer's id and alias count, the admission's decision or fixed
                reason, and each written field's presence, length and screen verdict, never its words

The token comes from the environment variable named by --token-env (default SAGE_CHECK_GHOSTWRITER_TOKEN) in the
operator's own shell, then from the operator-only file --token-file (default ~/.config/sage/ghostwriter.env, a
`GHOSTWRITER_API_KEY=` line, refused unless chmod 600), then from a no-echo prompt. The checker reads the file itself;
the token is never printed, logged or written. For the chat side, the Mythic user the checker logs in as must hold
the same token as the user secret GHOSTWRITER_API_KEY.

The P4 impact terms default to the frozen plan's, written for the GOAD range; another range passes its own with
--impact-terms (a JSON object of class -> names). The run record names the terms it read and their source.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import hashlib
import html
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SAGE_ROOT = REPO / "Payload_Type" / "sage"
if str(SAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(SAGE_ROOT))

from ai.langgraph import secret_redaction  # noqa: E402

CLASSES = ("gpo-acl", "laps-read")
TAG_PREFIX = "sage-weakness:"
CLIENT_FIELDS = ("title", "description", "impact", "mitigation", "replication_steps", "references",
                 "affectedEntities")
TEXT_FIELDS = ("description", "impact", "mitigation", "replication_steps")
P6_FIELDS = ("title", "description", "impact", "mitigation")
IMPACT_TERMS = {  # P4, as the frozen plan words it (GOAD range)
    "gpo-acl": ["Domain Admin in north.sevenkingdoms.local", "Domain Admin in sevenkingdoms.local"],
    "laps-read": ["local admin on braavos", "Domain Admin in essos.local"],
}
REQUIRED_FIELDS = ("whoami", "report_by_pk", "finding", "reportedFinding", "reportedFinding_by_pk",
                   "reportedFinding_by_tag", "tags", "findingSeverity", "findingType", "attachFinding",
                   "insert_reportedFinding_one", "update_reportedFinding_by_pk", "setTags")
# Root fields only the chat's Ghostwriter reads use: kept in the recorded schema, never counted as missing operations.
READ_FIELDS = ("project", "project_by_pk", "oplog_by_pk", "oplogEntry", "oplogEntry_by_pk")
CONSULTANT_EDIT = "<p>Consultant edit made by the live check.</p>"


# --- pure evaluation (offline-tested) ---------------------------------------------------------------------------------

def _squeeze(text: str) -> str:
    return re.sub(r"\s+", "", html.unescape(str(text))).casefold()


def sage_findings(snapshot: dict) -> dict[str, list[int]]:
    """Report findings per weakness class, by Sage's tag."""
    out: dict[str, list[int]] = {}
    for number, row in sorted(snapshot.items()):
        for tag in row.get("tags") or []:
            if str(tag).startswith(TAG_PREFIX):
                out.setdefault(str(tag)[len(TAG_PREFIX):], []).append(int(number))
    return out


def reply_rows(reply: str) -> dict[str, dict]:
    """`/report ghostwriter`'s outcome table, by class title order: {title: {finding, result, detail}}."""
    rows = {}
    for line in reply.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[0] not in {"Weakness", "---", "—"} and not cells[0].startswith("-"):
            rows[cells[0]] = {"finding": cells[1], "result": cells[2], "detail": cells[3]}
    return rows


def picked_library_id(reply: str, finding_id: int) -> int | None:
    for row in reply_rows(reply).values():
        if row["finding"] == str(finding_id):
            match = re.search(r"library entry (\d+) attached", row["detail"])
            return int(match.group(1)) if match else None
    return None


ANSWERED = {"drafted", "updated", "unchanged", "not drafted"}


def model_call_returned(reply: str, run1: dict) -> bool:
    """G4, positive evidence only: a reply row the model's answer decided (drafted, or not drafted because admission
    rejected it), or a Sage-tagged finding after run 1. A run whose rows all failed proves nothing either way: a failed
    library read and a failed model call both end there, so that attempt did not run."""
    rows = reply_rows(reply)
    return any(row["result"] in ANSWERED for row in rows.values()) or bool(sage_findings(run1))


# The checker's own secret shapes, independent of the redactor under test: NT/LM hashes and AES-128/256 keys as bare
# hex words, private-key blocks, long base64 runs (tickets, PFX), and a LAPS password attribute with a value.
_SHAPES = (re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{32}|[0-9A-Fa-f]{64})(?![0-9A-Fa-f])"),
           re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
           re.compile(r"[A-Za-z0-9+/]{100,}={0,2}"),
           re.compile(r"ms-mcs-admpwd\s*[:=]\s*(?!" + re.escape(secret_redaction.REDACTED) + r")\S", re.IGNORECASE))


def _field_clean(value: str, known: tuple[str, ...]) -> bool:
    """No store value (whitespace and escapes ignored), none of the checker's shapes, and the code's own screen."""
    plain = html.unescape(value)
    squeezed = _squeeze(value.replace(secret_redaction.REDACTED, " "))
    return (not any(_squeeze(item) in squeezed for item in known if len(item) >= secret_redaction.KNOWN_VALUE_MIN_LENGTH)
            and not any(shape.search(plain) for shape in _SHAPES)
            and secret_redaction.screen(value, known_values=known) == ())


def _redacted_excerpt_from_secret_task(impact: str, known: tuple[str, ...], raw_outputs: dict[str, str]) -> bool:
    """P5's positive control: an impact excerpt line that shows the redaction marker and comes from a task whose raw
    output held a credential-store value. A redacted line is traced to a raw line that holds the same text around
    each marker, in order, so a quote whose every line was redacted still counts."""
    floor = secret_redaction.KNOWN_VALUE_MIN_LENGTH
    raw_lines = [line for text in raw_outputs.values() if any(item in text for item in known if len(item) >= floor)
                 for line in text.splitlines()]
    for block in re.findall(r"<pre>(.*?)</pre>", impact, re.S):
        for line in html.unescape(block).splitlines():
            if secret_redaction.REDACTED not in line:
                continue
            parts = [part.strip() for part in line.split(secret_redaction.REDACTED) if part.strip()]
            if not any(len(part) >= 3 for part in parts):
                continue
            for raw in raw_lines:
                at = 0
                for part in parts:
                    at = raw.find(part, at)
                    if at < 0:
                        break
                    at += len(part)
                else:
                    if raw.strip() != line.strip():
                        return True
    return False


def p1(run1: dict, projection: dict) -> dict:
    """P1: exactly two Sage-tagged findings, one per class, incomplete, each listing its class's entities."""
    weaknesses = projection.get("weaknesses") or {}
    tagged = sage_findings(run1)
    per_class = {key: tagged.get(key, []) for key in CLASSES}
    entities_ok = {}
    for key in CLASSES:
        ids = per_class[key]
        row = run1.get(ids[0], {}) if len(ids) == 1 else {}
        names = (weaknesses.get(key) or {}).get("entities") or []
        entities_ok[key] = bool(names) and all(html.escape(name, quote=False) in str(row.get("affectedEntities") or "")
                                               for name in names)
    return {
        "pass": (sum(len(ids) for ids in tagged.values()) == 2 and all(len(per_class[k]) == 1 for k in CLASSES)
                 and all(run1[per_class[k][0]].get("complete") is False for k in CLASSES)
                 and all(entities_ok.values())),
        "tagged": {key: len(ids) for key, ids in per_class.items()}, "entities_listed": entities_ok,
    }


def evaluate(*, before: dict, run1: dict, edited: dict, run2: dict, library_before: dict, library_after: dict,
             projection: dict, reply1: str, library_titles: dict, expectations: dict, negative: dict,
             known: tuple[str, ...], raw_outputs: dict[str, str], impact_terms: dict | None = None) -> dict:
    """P1-P8 over the snapshots, each with its numbers. Snapshots map report-finding id -> fields plus "tags"."""
    results: dict[str, dict] = {"P1": p1(run1, projection)}
    weaknesses = projection.get("weaknesses") or {}
    per_class = {key: sage_findings(run1).get(key, []) for key in CLASSES}
    if not all(len(per_class[k]) == 1 for k in CLASSES):
        for name in ("P2", "P4", "P5", "P6", "P8"):
            results[name] = {"pass": False, "reason": "P1 did not find one finding per class"}
        results["P3"] = _p3(negative, known)
        results["P7"] = _p7(library_before, library_after)
        return results
    finding = {key: per_class[key][0] for key in CLASSES}

    # P2: the library pick is in the operator's accepted set; an empty set means a blank draft with all text.
    p2 = {}
    for key in CLASSES:
        accepted = {int(item) for item in expectations.get(key, [])}
        row = run1[finding[key]]
        if accepted:
            picked = picked_library_id(reply1, finding[key])
            p2[key] = {"picked": picked, "pass": picked in accepted
                       and str(row.get("title") or "") == str(library_titles.get(picked, "\0"))}
        else:
            p2[key] = {"picked": None, "pass": row.get("addedAsBlank") is True and all(
                re.sub(r"<[^>]+>", "", str(row.get(name) or "")).strip() for name in TEXT_FIELDS)}
    results["P2"] = {"pass": all(item["pass"] for item in p2.values()), "classes": p2}

    results["P3"] = _p3(negative, known)

    # P4: each impact names the domains and hosts its chain reached on the range.
    p4 = {key: {term: term.casefold() in str(run2[finding[key]].get("impact") or "").casefold()
                for term in (impact_terms or IMPACT_TERMS)[key]} for key in CLASSES}
    results["P4"] = {"pass": all(found and all(found.values()) for found in p4.values()), "terms": p4}

    # P5: no store value and no unredacted secret shape in any field, after either run; one redacted quote from a
    # task whose raw output held a store value.
    dirty = [f"{key}:{name}" for snapshot in (run1, run2) for key in CLASSES
             for name, value in snapshot[finding[key]].items()
             if isinstance(value, str) and not _field_clean(value, known)]
    quoted = any(_redacted_excerpt_from_secret_task(str(run2[finding[key]].get("impact") or ""), known, raw_outputs)
                 for key in CLASSES)
    results["P5"] = {"pass": not dirty and quoted, "fields_failing": sorted(set(dirty)), "redacted_quote": quoted}

    # P6: run 2 keeps the ids, adds no finding, and leaves title, description (with the edit), impact, mitigation.
    same_ids = sage_findings(run2) == sage_findings(edited) and set(run2) == set(edited)
    unchanged = {key: [name for name in P6_FIELDS if edited[finding[key]].get(name) != run2[finding[key]].get(name)]
                 for key in CLASSES}
    edit_kept = any(CONSULTANT_EDIT in str(run2[finding[key]].get("description") or "") for key in CLASSES)
    results["P6"] = {"pass": same_ids and not any(unchanged.values()) and edit_kept,
                     "same_ids": same_ids, "changed_fields": unchanged, "consultant_edit_kept": edit_kept}

    results["P7"] = _p7(library_before, library_after)

    # P8: Finding Guidance names every proving Mythic task; no client-facing field says "Mythic task".
    missing = {key: [task for task in (weaknesses.get(key) or {}).get("task_ids", [])
                     if f"Mythic task {task} " not in str(run2[finding[key]].get("findingGuidance") or "")]
               for key in CLASSES}
    leaked = [f"{key}:{name}" for key in CLASSES for name in CLIENT_FIELDS
              if "mythic task" in str(run2[finding[key]].get(name) or "").casefold()]
    results["P8"] = {"pass": not any(missing.values()) and not leaked and all(
        (weaknesses.get(key) or {}).get("task_ids") for key in CLASSES),
        "tasks_missing": missing, "client_fields_naming_tasks": leaked}
    return results


def _p3(negative: dict, known: tuple[str, ...]) -> dict:
    """P3: with the accepted entries withheld, the model returns no library entry and screen-clean text, per class."""
    model = (negative or {}).get("model") or {}
    decisions = model.get("decisions") or {}
    texts: dict[str, dict] = {}
    try:
        for item in json.loads(model.get("raw") or "{}").get("weaknesses", []):
            if isinstance(item, dict) and isinstance(item.get("text"), dict):
                texts[str(item.get("weakness"))] = item["text"]
    except (ValueError, AttributeError):
        pass
    clean = all(_field_clean(str(value), known) for text in texts.values() for value in text.values())
    per_class = {key: (decisions.get(key) or {}).get("library_id") is None and (decisions.get(key) or {}).get("text")
                 is True for key in CLASSES}
    return {"pass": all(per_class.values()) and clean and bool(texts), "classes": per_class, "text_clean": clean}


def _answered_id(value: Any) -> tuple[str, int | None]:
    if value is None:
        return "null", None
    if isinstance(value, bool):
        return "boolean", None
    if isinstance(value, int):
        return "integer", value
    if isinstance(value, str) and value.strip().isdigit():
        return "numeric-string", int(value.strip())
    return "other", None


def negative_diagnostics(negative: dict, candidates: dict, known: tuple[str, ...]) -> dict:
    """The negative-control arm per class, without its words: the ids offered, what came back for the class's alias,
    and whether and why Sage's admission took it. A P3 failure is explained from this alone. No free text, provider
    body or secret goes in: written fields become presence, length and the checker's own screen verdict."""
    negative = negative or {}
    model = negative.get("model") or {}
    decisions, rejected = model.get("decisions") or {}, model.get("rejected") or {}
    alias_of = {str(key): str(alias) for alias, key in (model.get("aliases") or {}).items()}
    try:
        payload = json.loads(model.get("raw") or "")
        listed = payload.get("weaknesses") if isinstance(payload, dict) else None
    except (ValueError, TypeError):
        listed = None
    items = [item for item in listed if isinstance(item, dict)] if isinstance(listed, list) else []
    classes = {}
    for key in CLASSES:
        alias = alias_of.get(key)
        answers = [item for item in items if alias is not None and item.get("weakness") == alias]
        item = answers[0] if len(answers) == 1 else {}
        kind, answered = _answered_id(item.get("library_id")) if item else ("absent", None)
        offered = sorted(int(entry[0]) for entry in candidates.get(key) or [])
        text = item.get("text") if isinstance(item.get("text"), dict) else None
        decision = decisions.get(key)
        if decision is None:
            state = "rejected" if key in rejected else "absent"
        else:
            state = "admitted-null" if decision.get("library_id") is None else "admitted-pick"
        classes[key] = {
            "offered_ids": offered, "alias": alias or "", "alias_count": len(answers),
            "answered_id_kind": kind, "answered_id": answered,
            "answered_id_offered": answered in offered if answered is not None else None,
            "admission": state, "admitted_id": (decision or {}).get("library_id"),
            "rejection": str(rejected.get(key) or ""),
            "fields": {name: {"present": isinstance(text.get(name), str) and bool(text[name].strip()),
                              "length": len(text[name]) if isinstance(text.get(name), str) else 0,
                              "clean": _field_clean(text[name], known) if isinstance(text.get(name), str) else None}
                       for name in TEXT_FIELDS} if text is not None else {},
        }
    return {"ok": bool(negative.get("ok")), "error": str(negative.get("error") or ""),
            "failure": str(negative.get("failure") or ""), "model": model.get("model"), "usage": model.get("usage"),
            "finish": str(model.get("finish") or ""), "parsed": isinstance(listed, list),
            "unknown_aliases": sum(1 for item in items if item.get("weakness") not in set(alias_of.values())),
            "classes": classes}


def _p7(before: dict, after: dict) -> dict:
    return {"pass": bool(before) and before == after, "entries_before": len(before), "entries_after": len(after),
            "changed": sorted(set(before) ^ set(after) | {key for key in before if after.get(key) != before[key]})}


def library_hash(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def verdict(gates: dict, results: dict) -> str:
    if not all(gate.get("pass") for gate in gates.values()):
        return "not run"
    return "pass" if all(item.get("pass") for item in results.values()) else "fail"


# --- Ghostwriter, read directly (the oracle does not go through Sage) --------------------------------------------------

LIBRARY_QUERY = ("query CheckLibrary { finding(order_by: {id: asc}) { id title description impact mitigation "
                 "replication_steps references findingGuidance severityId findingTypeId cvssScore cvssVector } }")
CANDIDATES_QUERY = ("query CheckCandidates($where: finding_bool_exp!, $limit: Int!) { finding(where: $where, "
                    "order_by: {id: asc}, limit: $limit) { id title severity { severity } type { findingType } } }")
REPORT_QUERY = ("query CheckReport($report: bigint!) { report_by_pk(id: $report) { id } reportedFinding(where: "
                "{reportId: {_eq: $report}}, order_by: {id: asc}) { id reportId title description impact mitigation "
                "replication_steps references affectedEntities findingGuidance complete addedAsBlank severityId "
                "findingTypeId } }")
TAGS_QUERY = "query CheckTags($id: bigint!) { tags(model: \"report_finding_link\", id: $id) { tags } }"
WHOAMI_QUERY = "query CheckWhoami { whoami { role } }"
SCHEMA_QUERY = "query CheckSchema { __schema { queryType { fields { name } } mutationType { fields { name } } } }"
EDIT_MUTATION = ("mutation CheckConsultantEdit($id: bigint!, $description: String!) { update_reportedFinding_by_pk("
                 "pk_columns: {id: $id}, _set: {description: $description}) { id } }")


class Ghostwriter:
    def __init__(self, url: str, token: str, *, transport: Any = None) -> None:
        self.url, self._token, self._transport = url.rstrip("/"), token, transport

    async def query(self, document: str, variables: dict | None = None) -> dict:
        import httpx
        from ssl_bootstrap import configure_sage_ssl_cert_file
        import ssl
        kwargs: dict[str, Any] = {"timeout": 30.0}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        else:
            kwargs["verify"] = ssl.create_default_context(cafile=configure_sage_ssl_cert_file() or None)
        async with httpx.AsyncClient(**kwargs) as http:
            response = await http.post(f"{self.url}/v1/graphql", json={"query": document, "variables": variables or {}},
                                       headers={"Authorization": f"Bearer {self._token}"})
        if response.status_code != 200:
            raise RuntimeError(f"Ghostwriter HTTP {response.status_code}")
        payload = response.json()
        if payload.get("errors"):
            message = str(payload["errors"][0].get("message") or "error").replace(self._token, "[token]")
            raise RuntimeError(f"Ghostwriter: {message[:200]}")
        return payload.get("data") or {}

    async def report(self, report_id: int) -> tuple[bool, dict]:
        data = await self.query(REPORT_QUERY, {"report": report_id})
        rows = {}
        for row in data.get("reportedFinding") or []:
            tags = (await self.query(TAGS_QUERY, {"id": row["id"]})).get("tags") or {}
            rows[int(row["id"])] = {**row, "tags": list(tags.get("tags") or [])}
        return data.get("report_by_pk") is not None, rows

    async def library(self) -> tuple[dict, dict]:
        rows = (await self.query(LIBRARY_QUERY)).get("finding") or []
        return ({int(row["id"]): library_hash(row) for row in rows},
                {int(row["id"]): str(row.get("title") or "") for row in rows})

    async def candidates(self, terms, limit: int = 40) -> list[list]:
        where = {"_or": [{"title": {"_ilike": f"%{term}%"}} for term in terms]}
        rows = (await self.query(CANDIDATES_QUERY, {"where": where, "limit": limit})).get("finding") or []
        return [[int(row["id"]), str(row.get("title") or ""), str((row.get("type") or {}).get("findingType") or ""),
                 str((row.get("severity") or {}).get("severity") or "")] for row in rows]

    async def gate(self, report_id: int) -> dict:
        role = str(((await self.query(WHOAMI_QUERY)).get("whoami") or {}).get("role") or "")
        visible, _ = await self.report(report_id)
        library, _ = await self.library()
        schema = (await self.query(SCHEMA_QUERY)).get("__schema") or {}
        names = {field["name"] for root in ("queryType", "mutationType") for field in (schema.get(root) or {}).get(
            "fields") or []}
        missing = [name for name in REQUIRED_FIELDS if name not in names]
        return {"pass": role in {"user", "manager"} and visible and bool(library) and not missing,
                "role": role, "report_visible": visible, "library_entries": len(library), "missing_operations": missing}


# --- Mythic (oracle and chat driver) -----------------------------------------------------------------------------------

OPERATION_QUERY = "query CheckOperation($op: Int!) { operation(where: {id: {_eq: $op}}) { uuid } }"
CALLBACKS_QUERY = ("query CheckCallbacks($op: Int!) { callback(where: {operation_id: {_eq: $op}}) "
                   "{ display_id user domain } }")
TASKS_QUERY = ("query CheckTasks($op: Int!, $ids: [Int!]!) { task(where: {operation_id: {_eq: $op}, "
               "display_id: {_in: $ids}}) { display_id } }")
LAST_TASK_QUERY = ("query CheckLastTask($op: Int!) { task(where: {operation_id: {_eq: $op}}, order_by: {id: desc}, "
                   "limit: 1) { id } }")
CREDENTIALS_QUERY = ("query CheckCredentials($op: Int!) { credential(where: {deleted: {_eq: false}, operation_id: "
                     "{_eq: $op}}) { credential_text } }")


def _chat_sessions():
    spec = importlib.util.spec_from_file_location("chat_sessions_for_ghostwriter_check", HERE / "chat_sessions.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _decoded_output(text: str) -> str:
    """Mythic serves `response_text` as `encode(response, 'base64')`, wrapped at 76 characters. Decode it as Sage's
    evidence path does (`MythicTools` task output: base64, then UTF-8), keeping the text as served when either fails."""
    try:
        return base64.b64decode(text).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return text


class Mythic:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args, self.cs, self.client = args, _chat_sessions(), None

    async def login(self) -> None:
        self.client = await self.cs._login(self.args)

    async def q(self, query: str, variables: dict) -> dict:
        return await self.cs.nc.mythic.execute_custom_query(self.client, query, variables=variables) or {}

    async def operation_uuid(self, op: int) -> str:
        rows = (await self.q(OPERATION_QUERY, {"op": op})).get("operation") or []
        return str(rows[0]["uuid"]) if rows else ""

    async def identities(self, op: int) -> dict:
        rows = (await self.q(CALLBACKS_QUERY, {"op": op})).get("callback") or []
        return {str(row["display_id"]): (f"{row['domain']}\\{row['user']}" if row.get("domain") else str(row["user"]))
                for row in rows if row.get("user")}

    async def tasks_exist(self, op: int, ids: list[int]) -> list[int]:
        rows = (await self.q(TASKS_QUERY, {"op": op, "ids": ids})).get("task") or []
        return sorted({int(row["display_id"]) for row in rows})

    async def last_task(self, op: int) -> int:
        rows = (await self.q(LAST_TASK_QUERY, {"op": op})).get("task") or []
        return int(rows[0]["id"]) if rows else 0

    async def known_values(self, op: int) -> tuple[str, ...]:
        rows = (await self.q(CREDENTIALS_QUERY, {"op": op})).get("credential")
        if not isinstance(rows, list):
            raise RuntimeError("credential store unreadable")
        return tuple(str(row["credential_text"]) for row in rows if row.get("credential_text"))

    async def raw_outputs(self, op: int, ids: list[str]) -> dict[str, str]:
        """Each proving task's decoded output, by the SDK read Sage's own evidence path uses."""
        out = {}
        for task in ids:
            rows = await self.cs.nc.mythic.get_all_task_output_by_id(mythic=self.client, task_display_id=int(task))
            out[task] = "".join(_decoded_output(str(row.get("response_text") or "")) for row in rows or []
                                if isinstance(row, dict)
                                and int((row.get("task") or {}).get("operation_id") or op) == op)
        return out

    async def channel(self, url: str, report_id: int) -> int:
        metadata = self.cs._build_metadata("conversation", 20, None, extra_config={
            "GHOSTWRITER_URL": url, "GHOSTWRITER_REPORT_ID": str(report_id)})
        created = await self.cs.nc.create_locked_channel(self.client, name="Ghostwriter live check",
                                                         description="Sage /report ghostwriter live check",
                                                         metadata=metadata)
        return int(created["chat_channel_id"])

    async def ask(self, channel_id: int, prompt: str, timeout: float = 900) -> str:
        message = await self.cs.nc.create_message(self.client, channel_id, prompt)
        snapshot = await self.cs.nc.wait_for_request(self.client, message["chat_request_id"],
                                                     timeout_seconds=timeout)
        replies = [m for m in snapshot.get("messages") or [] if m.get("author_type") == "ai" and not m.get("deleted")]
        return str(replies[-1].get("message") or "") if replies else ""


def container_probe(container: str, request: dict) -> dict:
    source = (HERE / "ghostwriter_container_probe.py").read_text(encoding="utf-8")
    done = subprocess.run(["docker", "exec", "-i", container, "python3", "-c", source], input=json.dumps(request),
                          capture_output=True, text=True, timeout=600, check=False)
    try:
        return json.loads(done.stdout or "{}")
    except ValueError:
        return {"ok": False, "error": f"helper exited {done.returncode}"}


def line_files(commit: str, base: str = "dev") -> list[str]:
    """Every runtime file the line changed (tests excluded), relative to the Sage root the container copies."""
    names = subprocess.run(["git", "-C", str(REPO), "diff", "--name-only", f"{base}...{commit}", "--",
                            "Payload_Type/sage"], capture_output=True, text=True, check=False).stdout.split()
    prefix = "Payload_Type/sage/"
    return sorted(name[len(prefix):] for name in names if name.startswith(prefix) and not name[len(prefix):]
                  .startswith("tests/"))


def deployed_commit_gate(container: str, commit: str, base: str = "dev") -> dict:
    """G1: the container's copy of every runtime file the line changed is that commit's. A local deploy does not
    stamp SAGE_GIT_COMMIT (only the CI image build does), so a stamp, when present, must agree; absent, it is noted."""
    full = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--verify", f"{commit}^{{commit}}"],
                          capture_output=True, text=True, check=False).stdout.strip()
    files = line_files(commit, base) if full else []
    mismatched = []
    for path in files:
        want = subprocess.run(["git", "-C", str(REPO), "show", f"{full}:Payload_Type/sage/{path}"],
                              capture_output=True, check=False)
        have = subprocess.run(["docker", "exec", container, "cat", f"/Mythic/{path}"], capture_output=True,
                              check=False)
        deleted = want.returncode != 0
        if (have.returncode == 0) == deleted or (not deleted and want.stdout != have.stdout):
            mismatched.append(path)
    env = subprocess.run(["docker", "inspect", container, "--format", "{{range .Config.Env}}{{println .}}{{end}}"],
                         capture_output=True, text=True, check=False).stdout
    stamped = next((line.split("=", 1)[1] for line in env.splitlines() if line.startswith("SAGE_GIT_COMMIT=")), "")
    stamp_agrees = stamped in ("", "unknown") or (len(stamped) >= 7 and full.startswith(stamped))
    return {"pass": bool(full) and bool(files) and not mismatched and stamp_agrees, "commit": full[:12],
            "files_compared": len(files), "files_mismatched": mismatched, "stamp": stamped[:12] or "none"}


# --- runs ------------------------------------------------------------------------------------------------------------------

def _expectations(args: argparse.Namespace) -> tuple[dict, dict]:
    raw = Path(args.expectations).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    gate = {"pass": bool(args.expectations_sha256) and digest == args.expectations_sha256, "sha256": digest}
    return json.loads(raw), gate


def _impact_terms(args: argparse.Namespace) -> tuple[dict, str]:
    if not args.impact_terms:
        return IMPACT_TERMS, "plan default"
    terms = json.loads(Path(args.impact_terms).read_text(encoding="utf-8"))
    if sorted(terms) != sorted(CLASSES) or not all(isinstance(v, list) and v for v in terms.values()):
        raise SystemExit("--impact-terms needs a non-empty list of names for each class: " + ", ".join(CLASSES))
    return terms, f"--impact-terms sha256 {hashlib.sha256(Path(args.impact_terms).read_bytes()).hexdigest()}"


TOKEN_FILE = Path.home() / ".config" / "sage" / "ghostwriter.env"
TOKEN_FILE_KEY = "GHOSTWRITER_API_KEY"


def _token_from_file(path: Path) -> str:
    """The token from an operator-only `KEY=value` file, or "" when there is none. Refuses a file others can read."""
    if not path.is_file():
        return ""
    if path.stat().st_mode & 0o077:
        raise SystemExit(f"{path} can be read by other users: run chmod 600 on it")
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == TOKEN_FILE_KEY:
            return value.strip().strip("'\"")
    raise SystemExit(f"{path} has no {TOKEN_FILE_KEY}= line")


def _token(args: argparse.Namespace) -> str:
    token = os.environ.get(args.token_env, "").strip()
    return (token or _token_from_file(Path(args.token_file).expanduser())
            or getpass.getpass("Ghostwriter API token (not echoed): ").strip())


SCHEMA_HEADER = ("# Ghostwriter's GraphQL schema as the `{role}` role sees it, from a live instance's introspection,\n"
                 "# pruned to the root fields Sage and its live check use. Written by\n"
                 "# skills/sage-chat-sessions/scripts/check_ghostwriter_drafts.py record-schema; do not edit by hand.\n")


async def _record_schema(gw: Ghostwriter) -> dict:
    from graphql import GraphQLObjectType, GraphQLSchema, build_client_schema, get_introspection_query, print_schema
    role = str(((await gw.query(WHOAMI_QUERY)).get("whoami") or {}).get("role") or "")
    if role not in {"user", "manager"}:
        raise SystemExit(f"record-schema needs a user- or manager-role token, not {role or 'an unknown role'}")
    full = build_client_schema(await gw.query(get_introspection_query(descriptions=False)))

    def pruned(root: GraphQLObjectType | None) -> GraphQLObjectType | None:
        fields = {name: field for name, field in (root.fields if root else {}).items()
                  if name in REQUIRED_FIELDS + READ_FIELDS}
        return GraphQLObjectType(root.name, fields) if root and fields else None

    sdl = SCHEMA_HEADER.format(role=role) + print_schema(GraphQLSchema(query=pruned(full.query_type),
                                                                       mutation=pruned(full.mutation_type))) + "\n"
    present = set(full.query_type.fields) | set(full.mutation_type.fields if full.mutation_type else {})
    return {"role": role, "sdl": sdl, "sha256": hashlib.sha256(sdl.encode("utf-8")).hexdigest(),
            "missing_operations": [name for name in REQUIRED_FIELDS if name not in present]}


async def _readiness(args, gw: Ghostwriter) -> dict:
    gates = {"G2_checker": await gw.gate(args.report_id)}
    if args.commit:
        gates["G1"] = deployed_commit_gate(args.container, args.commit)
    if args.expectations:
        gates["G2_expectations"] = _expectations(args)[1]
    return {"gates": gates}


async def _projection_gate(args, mythic: Mythic) -> tuple[dict, dict, str]:
    uuid = await mythic.operation_uuid(args.operation_id)
    answer = container_probe(args.container, {"mode": "project", "operation_id": args.operation_id,
                                              "operation_uuid": uuid, "identities": await mythic.identities(
                                                  args.operation_id)})
    weaknesses = answer.get("weaknesses") or {}
    cited = sorted({int(task) for item in weaknesses.values() for task in item.get("task_ids", [])})
    present = await mythic.tasks_exist(args.operation_id, cited) if cited else []
    gate = {"pass": bool(answer.get("ok")) and all(weaknesses.get(key, {}).get("chain") for key in CLASSES)
            and present == cited,
            "classes": sorted(weaknesses), "cited_tasks": len(cited), "tasks_missing": sorted(set(cited) - set(present)),
            "helper_error": answer.get("error", "")}
    return gate, answer, uuid


async def _record_probe(args, gw: Ghostwriter, mythic: Mythic) -> dict:
    from sage_chat.ghostwriter_drafts import CLASS_TERMS, MAX_CANDIDATES
    uuid = await mythic.operation_uuid(args.operation_id)
    candidates = {key: await gw.candidates(CLASS_TERMS[key], MAX_CANDIDATES) for key in CLASSES}
    answer = container_probe(args.container, {"mode": "model", "operation_id": args.operation_id,
                                              "operation_uuid": uuid, "identities": await mythic.identities(
                                                  args.operation_id), "candidates": candidates})
    model = answer.get("model") or {}
    return {"probe": {"ok": answer.get("ok"), "error": answer.get("error", ""), "failure": answer.get("failure", ""),
                      "decisions": model.get("decisions"), "rejected": model.get("rejected"),
                      "usage": model.get("usage"), "model": model.get("model"), "finish": model.get("finish", "")},
            "recording": {"input": model.get("input"), "raw": model.get("raw"), "candidates": candidates}}


async def _dry_run(args, gw: Ghostwriter, mythic: Mythic) -> dict:
    record = await _readiness(args, gw)
    last = await mythic.last_task(args.operation_id)
    channel = await mythic.channel(gw.url, args.report_id)
    record["channel_id"] = channel
    record["gates"]["G2_sage"] = {"pass": "Ready to draft." in await mythic.ask(channel, "/report ghostwriter check")}
    await mythic.ask(channel, "/state")
    record["gates"]["G3"], answer, _ = await _projection_gate(args, mythic)
    _, report = await gw.report(args.report_id)
    record["gates"]["G6"] = {"pass": await mythic.last_task(args.operation_id) == last}
    record["P1_on_current_report"] = p1(report, answer)  # must fail on dev: no `/report ghostwriter` there
    return record


async def _attempt(args, gw: Ghostwriter, mythic: Mythic) -> dict:
    from sage_chat.ghostwriter_drafts import CLASS_TERMS, MAX_CANDIDATES
    expectations, expectation_gate = _expectations(args)
    gates: dict[str, dict] = {"G1": deployed_commit_gate(args.container, args.commit) if args.commit
                              else {"pass": False, "reason": "--commit is required"}}
    gates["G2_checker"] = await gw.gate(args.report_id)
    gates["G2_expectations"] = expectation_gate
    last = await mythic.last_task(args.operation_id)
    channel = await mythic.channel(gw.url, args.report_id)
    check_reply = await mythic.ask(channel, "/report ghostwriter check")
    gates["G2_sage"] = {"pass": "Ready to draft." in check_reply}
    await mythic.ask(channel, "/state")  # binds the channel's ledger for this lifetime (converts an older one once)
    gates["G3"], projection, _ = await _projection_gate(args, mythic)
    record: dict[str, Any] = {"channel_id": channel, "gates": gates}
    if not all(gate["pass"] for gate in gates.values()):
        record["verdict"] = "not run"
        return record

    known = await mythic.known_values(args.operation_id)
    tasks = sorted({task for item in projection["weaknesses"].values() for task in item["task_ids"]})
    raw_outputs = await mythic.raw_outputs(args.operation_id, tasks)
    library_before, titles = await gw.library()
    _, before = await gw.report(args.report_id)
    reply1 = await mythic.ask(channel, "/report ghostwriter")
    _, run1 = await gw.report(args.report_id)
    gates["G4"] = {"pass": model_call_returned(reply1, run1)}
    edited_id = (sage_findings(run1).get("laps-read") or sage_findings(run1).get("gpo-acl") or [None])[0]
    if edited_id is not None:
        await gw.query(EDIT_MUTATION, {"id": edited_id,
                                       "description": str(run1[edited_id].get("description") or "") + CONSULTANT_EDIT})
    _, edited = await gw.report(args.report_id)
    reply2 = await mythic.ask(channel, "/report ghostwriter")
    _, run2 = await gw.report(args.report_id)

    candidates = {key: [item for item in await gw.candidates(CLASS_TERMS[key], MAX_CANDIDATES)
                        if item[0] not in {int(i) for i in expectations.get(key, [])}] for key in CLASSES}
    negative = container_probe(args.container, {"mode": "model", "operation_id": args.operation_id,
                                                "operation_uuid": await mythic.operation_uuid(args.operation_id),
                                                "identities": await mythic.identities(args.operation_id),
                                                "candidates": candidates})
    gates["G5"] = {"pass": bool(negative.get("ok")) and isinstance((negative.get("model") or {}).get("decisions"), dict)}
    library_after, _ = await gw.library()
    gates["G6"] = {"pass": await mythic.last_task(args.operation_id) == last}

    terms, source = _impact_terms(args)
    results = evaluate(before=before, run1=run1, edited=edited, run2=run2, library_before=library_before,
                       library_after=library_after, projection=projection, reply1=reply1, library_titles=titles,
                       expectations=expectations, negative=negative, known=known, raw_outputs=raw_outputs,
                       impact_terms=terms)
    record["impact_terms"] = {"source": source, "terms": terms}
    record["negative_arm"] = negative_diagnostics(negative, candidates, known)
    record.update({
        "gates": gates, "results": results, "verdict": verdict(gates, results),
        "findings": sage_findings(run2), "edited_finding": edited_id, "replies": [check_reply, reply1, reply2],
        "observations": {"negative_usage": (negative.get("model") or {}).get("usage"),
                         "negative_model": (negative.get("model") or {}).get("model")},
    })
    return record


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=("readiness", "record-schema", "record-probe", "dry-run", "attempt"))
    parser.add_argument("--ghostwriter-url", required=True)
    parser.add_argument("--report-id", type=int, required=True)
    parser.add_argument("--expectations", help="the operator's frozen expectations JSON")
    parser.add_argument("--expectations-sha256", default="", help="the digest frozen in the plan")
    parser.add_argument("--commit", default="", help="the branch commit the container must run (G1)")
    parser.add_argument("--impact-terms", default="", help="JSON: class -> names P4 needs (default: the plan's)")
    parser.add_argument("--operation-id", type=int, default=1)
    parser.add_argument("--container", default="sage")
    parser.add_argument("--token-env", default="SAGE_CHECK_GHOSTWRITER_TOKEN")
    parser.add_argument("--token-file", default=str(TOKEN_FILE), help="operator-only file with GHOSTWRITER_API_KEY=")
    parser.add_argument("--record", required=True,
                        help="where to write the run record (JSON, no values); for record-schema, the SDL file")
    parser.add_argument("--server", default="127.0.0.1")
    parser.add_argument("--user", default="mythic_admin")
    parser.add_argument("--password", default=None)
    parser.add_argument("--env-path", default=None)
    return parser


async def _main(args: argparse.Namespace) -> dict:
    gw = Ghostwriter(args.ghostwriter_url, _token(args))
    if args.step == "readiness":
        return await _readiness(args, gw)
    if args.step == "record-schema":
        return await _record_schema(gw)
    mythic = Mythic(args)
    await mythic.login()
    if args.step == "record-probe":
        return await _record_probe(args, gw, mythic)
    if args.step == "dry-run":
        return await _dry_run(args, gw, mythic)
    if not args.expectations:
        raise SystemExit("attempt needs --expectations")
    return await _attempt(args, gw, mythic)


def main() -> None:
    args = _parser().parse_args()
    record = asyncio.run(_main(args))
    record["step"] = args.step
    if args.step == "record-schema":
        Path(args.record).parent.mkdir(parents=True, exist_ok=True)
        Path(args.record).write_text(record.pop("sdl"), encoding="utf-8")
        print(json.dumps(record, indent=2, sort_keys=True))
        return
    Path(args.record).parent.mkdir(parents=True, exist_ok=True)
    Path(args.record).write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    summary = {key: value for key, value in record.items() if key not in {"recording", "replies"}}
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
