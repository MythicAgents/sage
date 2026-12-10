"""An in-memory stand-in for Ghostwriter v7.3.8's GraphQL API, served through ``httpx.MockTransport``.

It reproduces only the behaviour Sage relies on, as read in Ghostwriter's source: `attachFinding` copies the library
entry's fields and tags into a new report finding assigned to the caller (`ghostwriter/api/views.py`
`GraphqlAttachFinding`); a user-role insert is preset `added_as_blank: true` (`public_reporting_reportfindinglink.yaml`
insert permissions); `setTags` replaces the whole tag set (`SetTags`); `reportedFinding_by_tag` returns matching report
findings in every report the user can see (`ObjectsByTag`). It answers by the request's `operationName` and records
every request so tests can assert what Sage sent. It is the transport stub, not Sage code.

Before answering, it rejects what a Ghostwriter server would reject: graphql-core validates each request's document
and variables against `fixtures/ghostwriter_schema_user.graphql`, the schema a live instance showed a `user`-role
token (recorded with the live check's `record-schema` step). A document the server would refuse never reaches a
handler. Root fields the chat's reads need and that recording lacks come from
`fixtures/ghostwriter_schema_reads_from_source.graphql` (written from Ghostwriter's Hasura metadata, weaker evidence),
added only while the recording lacks them.

The chat reads (`SageChat*`) answer from projects, reports, report findings, oplogs and oplog entries held here, with
no visibility filter of the fake's own: Ghostwriter's role permissions decide what a token sees, and Sage adds none.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import httpx
from graphql import GraphQLError, OperationDefinitionNode, build_schema, extend_schema, parse, validate
from graphql.execution.values import get_variable_values

TOKEN = "test-ghostwriter-token"  # not a Ghostwriter token format on purpose
SCHEMA_PATH = Path(__file__).resolve().parent / "fixtures" / "ghostwriter_schema_user.graphql"
READS_FROM_SOURCE_PATH = Path(__file__).resolve().parent / "fixtures" / "ghostwriter_schema_reads_from_source.graphql"
_SCHEMA = []
SEVERITIES = {1: "Informational", 4: "High", 5: "Critical"}
FINDING_TYPES = {1: "Network", 2: "Physical"}


def _schema():
    """The recorded schema, plus each source-derived read root it does not hold yet."""
    recorded = build_schema(SCHEMA_PATH.read_text(encoding="utf-8"))
    present = set(recorded.query_type.fields)
    lines = READS_FROM_SOURCE_PATH.read_text(encoding="utf-8").splitlines()
    fields = [line for line in lines if re.match(r"\s+\w+\(", line) and line.split("(")[0].strip() not in present]
    return extend_schema(recorded, parse("extend type query_root {\n" + "\n".join(fields) + "\n}")) if fields else recorded


def _ilike(pattern: str, text: str) -> bool:
    """Postgres ILIKE with its default backslash escape: `%` any run, `_` one character, `\\x` a literal x."""
    out, chars = [], iter(pattern)
    for char in chars:
        if char == "\\":
            out.append(re.escape(next(chars, "")))
        else:
            out.append(".*" if char == "%" else "." if char == "_" else re.escape(char))
    return re.fullmatch("".join(out), text, flags=re.IGNORECASE | re.DOTALL) is not None


def _matches(where: dict, row: dict) -> bool:
    """The subset of a Hasura `finding_bool_exp` the chat's library search sends."""
    for key, value in where.items():
        if key == "_and" and not all(_matches(branch, row) for branch in value):
            return False
        if key == "_or" and not any(_matches(branch, row) for branch in value):
            return False
        if key in {"title", "description"} and not _ilike(value["_ilike"], str(row.get(key) or "")):
            return False
        if key == "severityId" and {name: number for number, name in SEVERITIES.items()}.get(
                row.get("severity", "High")) != value["_eq"]:
            return False
    return True


def schema_errors(query: str, variables: dict | None = None) -> list[str]:
    """Why the recorded Ghostwriter schema refuses this request's document or variables; [] when it accepts both."""
    if not _SCHEMA:
        _SCHEMA.append(_schema())
    try:
        document = parse(query)
    except GraphQLError as error:
        return [error.message]
    errors = [error.message for error in validate(_SCHEMA[0], document)]
    for node in document.definitions if not errors else ():
        if isinstance(node, OperationDefinitionNode):
            coerced = get_variable_values(_SCHEMA[0], node.variable_definitions or (), variables or {})
            if isinstance(coerced, list):
                errors.extend(error.message for error in coerced)
    return errors


class FakeGhostwriter:
    def __init__(self, *, role: str = "user", library=None, reports=(1, 2), tokens=(TOKEN,), projects=None,
                 oplogs=None, entries=None):
        self.role = role
        self.tokens = {f"Bearer {token}" for token in tokens}
        self.projects = {item["id"]: copy.deepcopy(item) for item in (projects or [
            {"id": 1, "codename": "Demo Project", "client": "Demo Client", "reports": list(reports)}])}
        owner = {number: project["id"] for project in self.projects.values() for number in project.get("reports", ())}
        first = min(self.projects)
        self.reports = {number: {"id": number, "title": f"Report {number}", "projectId": owner.get(number, first),
                                 "complete": False, "archived": False} for number in reports}
        self.oplogs = {item["id"]: copy.deepcopy(item) for item in (oplogs or [])}
        self.entries = {item["id"]: copy.deepcopy(item) for item in (entries or [])}
        self.library = {item["id"]: copy.deepcopy(item) for item in (library or [])}
        self.findings: dict[int, dict] = {}
        self.tags: dict[int, list[str]] = {}
        self.requests: list[dict] = []
        self.next_id = 500
        self.fail_operation = ""
        self.echo_auth = False

    # --- transport -------------------------------------------------------------------------------------------------
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append({"path": request.url.path, "auth": request.headers.get("authorization", ""), **body})
        if request.headers.get("authorization") not in self.tokens:
            return httpx.Response(401, json={"errors": [{"message": "invalid token"}]})
        refused = schema_errors(body.get("query", ""), body.get("variables"))
        if refused:
            return httpx.Response(200, json={"errors": [{"message": refused[0]}]})
        operation = body.get("operationName", "")
        if operation == self.fail_operation:
            # Some servers echo the credential they rejected; Sage must not pass that on.
            echoed = request.headers.get("authorization", "") if self.echo_auth else ""
            return httpx.Response(200, json={"errors": [{"message": f"{operation} failed {echoed}".strip()}]})
        handler = getattr(self, f"op_{operation}", None)
        if handler is None:
            return httpx.Response(200, json={"errors": [{"message": f"unknown operation {operation}"}]})
        return httpx.Response(200, json={"data": handler(body.get("variables") or {})})

    # --- reads ------------------------------------------------------------------------------------------------------
    def op_SageWhoami(self, v):
        return {"whoami": {"username": "consultant", "role": self.role, "expires": None}}

    def op_SageReport(self, v):
        found = self.reports.get(v["id"])
        return {"report_by_pk": {"id": found["id"], "title": found["title"]} if found else None}

    def op_SageLibrary(self, v):
        terms = [branch["title"]["_ilike"].strip("%").casefold() for branch in v["where"]["_or"]]
        rows = [item for item in sorted(self.library.values(), key=lambda item: item["id"])
                if any(term in item["title"].casefold() for term in terms)][: v["limit"]]
        return {"finding": [{"id": item["id"], "title": item["title"],
                             "severity": {"severity": item.get("severity", "High")},
                             "type": {"findingType": item.get("type", "Network")}} for item in rows]}

    def op_SageLibraryIds(self, v):
        return {"finding": [{"id": number} for number in sorted(self.library)]}

    def op_SageSchema(self, v):
        query = ["whoami", "report_by_pk", "finding", "reportedFinding", "reportedFinding_by_pk",
                 "reportedFinding_by_tag", "tags", "findingSeverity", "findingType"]
        mutation = ["attachFinding", "insert_reportedFinding_one", "update_reportedFinding_by_pk", "setTags",
                    "insert_finding_one", "update_finding_by_pk"]
        return {"__schema": {"queryType": {"fields": [{"name": name} for name in query]},
                             "mutationType": {"fields": [{"name": name} for name in mutation]}}}

    def op_SageSeverities(self, v):
        return {"findingSeverity": [{"id": 1, "severity": "Informational"}, {"id": 4, "severity": "High"},
                                    {"id": 5, "severity": "Critical"}]}

    def op_SageFindingTypes(self, v):
        return {"findingType": [{"id": 1, "findingType": "Network"}, {"id": 2, "findingType": "Physical"}]}

    def op_SageReportFinding(self, v):
        found = self.findings.get(v["id"])
        return {"reportedFinding_by_pk": copy.deepcopy(found)}

    def op_SageReportFindingsByTag(self, v):
        return {"reportedFinding_by_tag": [{"id": number} for number, tags in sorted(self.tags.items())
                                           if v["tag"] in tags and number in self.findings]}

    def op_SageReportFindingsInReport(self, v):
        return {"reportedFinding": [{"id": number} for number in sorted(v["ids"])
                                    if number in self.findings and self.findings[number]["reportId"] == v["reportId"]]}

    def op_SageTags(self, v):
        return {"tags": {"tags": list(self.tags.get(v["id"], []))}}

    # --- chat reads ---------------------------------------------------------------------------------------------------
    def _project(self, number: int, *, detail: bool) -> dict | None:
        project = self.projects.get(number)
        if project is None:
            return None
        row = {"id": number, "codename": project["codename"], "startDate": project.get("startDate", "2026-12-01"),
               "endDate": project.get("endDate", "2026-12-31"), "complete": bool(project.get("complete", False)),
               "client": {"name": project.get("client", "")}}
        if detail:
            row["reports"] = [{key: report[key] for key in ("id", "title", "complete", "archived")}
                              for _, report in sorted(self.reports.items()) if report["projectId"] == number]
            row["oplogs"] = [{"id": item["id"], "name": item["name"]} for _, item in sorted(self.oplogs.items())
                             if item["projectId"] == number]
        return row

    def _finding(self, row: dict, *, text: bool) -> dict:
        shaped = {"id": row["id"], "title": row["title"], "complete": row["complete"],
                  "severity": {"severity": SEVERITIES.get(row["severityId"], "Informational")},
                  "findingType": {"findingType": FINDING_TYPES.get(row["findingTypeId"], "Network")}}
        if text:
            shaped["reportId"] = row["reportId"]
            shaped.update({key: row[key] for key in ("description", "impact", "mitigation", "replication_steps",
                                                     "affectedEntities", "references")})
        return shaped

    def _entry(self, row: dict, *, output: bool) -> dict:
        keys = ["id", "oplog", "entryIdentifier", "startDate", "endDate", "sourceIp", "destIp", "tool",
                "userContext", "command", "description", "comments", "operatorName"] + (["output"] if output else [])
        return {key: row.get(key, "" if key not in {"startDate", "endDate"} else None) for key in keys}

    def op_SageChatProjects(self, v):
        return {"project": [self._project(number, detail=False) for number in sorted(self.projects, reverse=True)]
                [: v["limit"]]}

    def op_SageChatProject(self, v):
        return {"project_by_pk": self._project(v["id"], detail=True)}

    def op_SageChatReportProject(self, v):
        report = self.reports.get(v["id"])
        return {"report_by_pk": None if report is None else {
            "id": report["id"], "title": report["title"], "project": self._project(report["projectId"], detail=True)}}

    def op_SageChatReportFindings(self, v):
        report = self.reports.get(v["id"])
        return {"report_by_pk": None if report is None else {
            "id": report["id"], "title": report["title"], "projectId": report["projectId"],
            "findings": [self._finding(row, text=False) for _, row in sorted(self.findings.items())
                         if row["reportId"] == v["id"]]}}

    def op_SageChatReportFinding(self, v):
        row = self.findings.get(v["id"])
        return {"reportedFinding_by_pk": None if row is None else self._finding(row, text=True)}

    def op_SageChatLibrary(self, v):
        rows = [item for _, item in sorted(self.library.items()) if _matches(v["where"], item)][: v["limit"]]
        return {"finding": [{"id": item["id"], "title": item["title"],
                             "severity": {"severity": item.get("severity", "High")},
                             "type": {"findingType": item.get("type", "Network")}} for item in rows]}

    def op_SageChatOplogEntries(self, v):
        oplog = self.oplogs.get(v["id"])
        rows = [row for row in self.entries.values() if row["oplog"] == v["id"]]
        # `order_by: [{startDate: desc_nulls_last}, {id: desc}]`; Python's sorts are stable, so sort the tiebreak first.
        rows.sort(key=lambda row: row["id"], reverse=True)
        rows.sort(key=lambda row: row.get("startDate") or "", reverse=True)
        rows.sort(key=lambda row: row.get("startDate") is None)
        window = rows[v["offset"]: v["offset"] + v["limit"]]
        return {"oplog_by_pk": None if oplog is None else {key: oplog[key] for key in ("id", "name", "projectId")},
                "oplogEntry": [self._entry(row, output=False) for row in window]}

    def op_SageChatOplogEntry(self, v):
        row = self.entries.get(v["id"])
        return {"oplogEntry_by_pk": None if row is None else self._entry(row, output=True)}

    # --- writes ------------------------------------------------------------------------------------------------------
    def _new(self, report_id: int, fields: dict) -> int:
        self.next_id += 1
        row = {"id": self.next_id, "reportId": report_id, "title": "", "description": "", "impact": "",
               "mitigation": "", "replication_steps": "", "affectedEntities": "", "findingGuidance": "",
               "references": "", "complete": False, "addedAsBlank": False, "severityId": 1, "findingTypeId": 1}
        row.update(fields)
        self.findings[self.next_id] = row
        self.tags[self.next_id] = []
        return self.next_id

    def op_SageAttach(self, v):
        item = self.library[v["findingId"]]
        number = self._new(v["reportId"], {key: item.get(key, "") for key in (
            "title", "description", "impact", "mitigation", "replication_steps", "references", "findingGuidance")})
        self.tags[number] = list(item.get("tags", []))
        return {"attachFinding": {"id": number}}

    def op_SageInsert(self, v):
        fields = dict(v["object"])
        report_id = fields.pop("reportId")
        fields["addedAsBlank"] = True  # Hasura's user-role preset
        return {"insert_reportedFinding_one": {"id": self._new(report_id, fields)}}

    def op_SageUpdate(self, v):
        row = self.findings.get(v["id"])
        if row is None:
            return {"update_reportedFinding_by_pk": None}
        row.update(v["set"])
        return {"update_reportedFinding_by_pk": {"id": v["id"]}}

    def op_SageSetTags(self, v):
        self.tags[v["id"]] = list(v["tags"])
        return {"setTags": {"tags": list(v["tags"])}}

    # --- helpers for tests ---------------------------------------------------------------------------------------
    def consultant_edit(self, number: int, **fields) -> None:
        self.findings[number].update(fields)

    def consultant_delete(self, number: int) -> None:
        self.findings.pop(number)

    def sent(self, operation: str) -> list[dict]:
        return [request for request in self.requests if request.get("operationName") == operation]
