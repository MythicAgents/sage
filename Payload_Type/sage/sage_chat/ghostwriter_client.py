"""Sage's Ghostwriter GraphQL client: the reads and report-finding writes `/report ghostwriter` uses.

Every request is a named operation from ``OPERATIONS``, sent with the operator's own Ghostwriter API token as a
Bearer credential over Sage's verified TLS trust (``ssl_bootstrap.configure_sage_ssl_cert_file``). The client never
changes the findings library: ``_post`` refuses any document that mutates the ``finding`` table and any ``setTags`` on
a model other than a report finding, before anything is sent. Errors name the operation and status, never the token.
"""

from __future__ import annotations

import re
import ssl
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable
from urllib.parse import urlsplit

import httpx

try:
    from ssl_bootstrap import configure_sage_ssl_cert_file
except ImportError:  # pragma: no cover - package-relative fallback
    from ..ssl_bootstrap import configure_sage_ssl_cert_file  # type: ignore

try:
    from .ghostwriter_drafts import Candidate
except ImportError:  # pragma: no cover
    from sage_chat.ghostwriter_drafts import Candidate  # type: ignore

LIBRARY_MUTATION = re.compile(r"\b(?:insert|update|delete)_finding(?:_one|_by_pk|_many)?\b")
REPORT_FINDING_MODEL = "report_finding_link"
REPORT_FINDING_FIELDS = (
    "id reportId title description impact mitigation replication_steps references affectedEntities "
    "findingGuidance complete addedAsBlank severityId findingTypeId")

SET_TAGS = ("mutation SageSetTags($model: String!, $id: bigint!, $tags: [String!]!) "
            "{ setTags(model: $model, id: $id, tags: $tags) { tags } }")
OPERATIONS: dict[str, str] = {
    "SageWhoami": "query SageWhoami { whoami { username role expires } }",
    "SageReport": "query SageReport($id: bigint!) { report_by_pk(id: $id) { id title } }",
    "SageLibrary": ("query SageLibrary($where: finding_bool_exp!, $limit: Int!) { finding(where: $where, "
                    "order_by: {id: asc}, limit: $limit) { id title severity { severity } type { findingType } } }"),
    "SageLibraryIds": "query SageLibraryIds { finding(order_by: {id: asc}) { id } }",
    "SageSchema": ("query SageSchema { __schema { queryType { fields { name } } "
                   "mutationType { fields { name } } } }"),
    "SageSeverities": "query SageSeverities { findingSeverity(order_by: {id: asc}) { id severity } }",
    "SageFindingTypes": "query SageFindingTypes { findingType(order_by: {id: asc}) { id findingType } }",
    "SageReportFinding": (f"query SageReportFinding($id: bigint!) {{ reportedFinding_by_pk(id: $id) "
                          f"{{ {REPORT_FINDING_FIELDS} }} }}"),
    "SageReportFindingsByTag": ("query SageReportFindingsByTag($tag: String!) "
                                "{ reportedFinding_by_tag(tag: $tag) { id } }"),
    "SageReportFindingsInReport": ("query SageReportFindingsInReport($ids: [bigint!]!, $reportId: bigint!) "
                                   "{ reportedFinding(where: {id: {_in: $ids}, reportId: {_eq: $reportId}}, "
                                   "order_by: {id: asc}) { id } }"),
    "SageTags": "query SageTags($model: String!, $id: bigint!) { tags(model: $model, id: $id) { tags } }",
    "SageAttach": ("mutation SageAttach($findingId: Int!, $reportId: Int!) "
                   "{ attachFinding(findingId: $findingId, reportId: $reportId) { id } }"),
    "SageInsert": ("mutation SageInsert($object: reportedFinding_insert_input!) "
                   "{ insert_reportedFinding_one(object: $object) { id } }"),
    "SageUpdate": ("mutation SageUpdate($id: bigint!, $set: reportedFinding_set_input!) "
                   "{ update_reportedFinding_by_pk(pk_columns: {id: $id}, _set: $set) { id } }"),
    "SageSetTags": SET_TAGS,
}
WRITE_OPERATIONS = frozenset({"SageAttach", "SageInsert", "SageUpdate", "SageSetTags"})

# Reads the chat's Ghostwriter worker makes. A read-only client sends only these documents, exactly as written here.
_PROJECT_FIELDS = "id codename startDate endDate complete client { name }"
_PROJECT_DETAIL = (f"{_PROJECT_FIELDS} reports(order_by: {{id: asc}}) {{ id title complete archived }} "
                   "oplogs(order_by: {id: asc}) { id name }")
_ENTRY_FIELDS = ("id oplog entryIdentifier startDate endDate sourceIp destIp tool userContext command description "
                 "comments operatorName")
CHAT_READ_OPERATIONS: dict[str, str] = {
    "SageChatProjects": ("query SageChatProjects($limit: Int!) { project(order_by: {id: desc}, limit: $limit) "
                         f"{{ {_PROJECT_FIELDS} }} }}"),
    "SageChatProject": f"query SageChatProject($id: bigint!) {{ project_by_pk(id: $id) {{ {_PROJECT_DETAIL} }} }}",
    "SageChatReportProject": ("query SageChatReportProject($id: bigint!) { report_by_pk(id: $id) "
                              f"{{ id title project {{ {_PROJECT_DETAIL} }} }} }}"),
    "SageChatReportFindings": ("query SageChatReportFindings($id: bigint!) { report_by_pk(id: $id) { id title projectId "
                               "findings(order_by: {id: asc}) { id title complete severity { severity } "
                               "findingType { findingType } } } }"),
    "SageChatReportFinding": ("query SageChatReportFinding($id: bigint!) { reportedFinding_by_pk(id: $id) { id reportId "
                              "title complete severity { severity } findingType { findingType } description impact "
                              "mitigation replication_steps affectedEntities references } }"),
    "SageChatLibrary": ("query SageChatLibrary($where: finding_bool_exp!, $limit: Int!) { finding(where: $where, "
                        "order_by: {id: asc}, limit: $limit) { id title severity { severity } type { findingType } } }"),
    "SageChatOplogEntries": ("query SageChatOplogEntries($id: bigint!, $limit: Int!, $offset: Int!) { oplog_by_pk(id: $id) "
                             "{ id name projectId } oplogEntry(where: {oplog: {_eq: $id}}, order_by: "
                             "[{startDate: desc_nulls_last}, {id: desc}], limit: $limit, offset: $offset) "
                             f"{{ {_ENTRY_FIELDS} }} }}"),
    "SageChatOplogEntry": f"query SageChatOplogEntry($id: bigint!) {{ oplogEntry_by_pk(id: $id) {{ {_ENTRY_FIELDS} output }} }}",
    "SageSeverities": OPERATIONS["SageSeverities"],
}
OPERATIONS.update(CHAT_READ_OPERATIONS)
# Root fields `/report ghostwriter` needs; `check` proves the server's schema has each one.
REQUIRED_FIELDS = ("whoami", "report_by_pk", "finding", "reportedFinding", "reportedFinding_by_pk",
                   "reportedFinding_by_tag", "tags", "findingSeverity", "findingType", "attachFinding",
                   "insert_reportedFinding_one", "update_reportedFinding_by_pk", "setTags")


class GhostwriterError(RuntimeError):
    """A Ghostwriter request failed. The message names the operation and status only."""


class GhostwriterRefused(GhostwriterError):
    """The client refused to send a request that could change the findings library."""


@dataclass(frozen=True)
class CheckStatus:
    username: str
    role: str
    report_visible: bool
    library_count: int
    missing_operations: tuple[str, ...]

    def as_dict(self) -> dict:
        return asdict(self)


def sage_ssl_context() -> ssl.SSLContext:
    """A verifying context on Sage's selected trust bundle (or platform trust when Sage has none)."""
    return ssl.create_default_context(cafile=configure_sage_ssl_cert_file() or None)


class GhostwriterClient:
    def __init__(self, url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 20.0, read_only: bool = False) -> None:
        self._url = str(url).rstrip("/")
        self._token = str(token)
        self._transport = transport
        self._timeout = timeout
        self._read_only = bool(read_only)

    async def _post(self, operation: str, document: str, variables: dict[str, Any]) -> dict:
        if self._read_only and (operation in WRITE_OPERATIONS
                                or CHAT_READ_OPERATIONS.get(operation) != document
                                or not re.match(r"query\s", document)):
            raise GhostwriterRefused(f"{operation}: refused, this Ghostwriter client only reads")
        if LIBRARY_MUTATION.search(document):
            raise GhostwriterRefused(f"{operation}: refused, Sage never changes the findings library")
        if operation == "SageSetTags" and variables.get("model") != REPORT_FINDING_MODEL:
            raise GhostwriterRefused(f"{operation}: refused, Sage tags report findings only")
        kwargs: dict[str, Any] = {"timeout": self._timeout}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        else:
            kwargs["verify"] = sage_ssl_context()
        try:
            async with httpx.AsyncClient(**kwargs) as http:
                response = await http.post(
                    f"{self._url}/v1/graphql",
                    json={"query": document, "variables": variables, "operationName": operation},
                    headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        except httpx.HTTPError as exc:
            raise GhostwriterError(f"{operation}: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise GhostwriterError(f"{operation}: HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise GhostwriterError(f"{operation}: the response was not JSON") from None
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors:
            message = str((errors[0] or {}).get("message") or "error") if isinstance(errors, list) else "error"
            raise GhostwriterError(f"{operation}: {message.replace(self._token, '[token]')[:300]}")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise GhostwriterError(f"{operation}: no data in the response")
        return data

    async def _op(self, operation: str, **variables: Any) -> dict:
        return await self._post(operation, OPERATIONS[operation], variables)

    # --- reads ---------------------------------------------------------------------------------------------------
    async def whoami(self) -> dict:
        found = (await self._op("SageWhoami")).get("whoami") or {}
        return {"username": str(found.get("username") or ""), "role": str(found.get("role") or "")}

    async def report(self, report_id: int) -> dict | None:
        return (await self._op("SageReport", id=int(report_id))).get("report_by_pk")

    async def library_candidates(self, terms: Iterable[str], *, limit: int = 40) -> list[Candidate]:
        # `_ilike` takes one pattern, so each term is its own `_or` branch. No terms offers no candidates.
        where = {"_or": [{"title": {"_ilike": f"%{term}%"}} for term in terms]}
        if not where["_or"]:
            return []
        rows = (await self._op("SageLibrary", where=where, limit=int(limit))).get("finding") or []
        return [Candidate(int(row["id"]), str(row.get("title") or ""),
                          str((row.get("type") or {}).get("findingType") or ""),
                          str((row.get("severity") or {}).get("severity") or "")) for row in rows]

    async def library_count(self) -> int:
        return len((await self._op("SageLibraryIds")).get("finding") or [])

    async def severities(self) -> dict[str, int]:
        rows = (await self._op("SageSeverities")).get("findingSeverity") or []
        return {str(row["severity"]).casefold(): int(row["id"]) for row in rows}

    async def finding_types(self) -> dict[str, int]:
        rows = (await self._op("SageFindingTypes")).get("findingType") or []
        return {str(row["findingType"]).casefold(): int(row["id"]) for row in rows}

    async def report_finding(self, finding_id: int) -> dict | None:
        return (await self._op("SageReportFinding", id=int(finding_id))).get("reportedFinding_by_pk")

    async def report_findings_by_tag(self, tag: str, *, report_id: int) -> list[int]:
        """Report findings with ``tag`` in ``report_id`` only (Ghostwriter's tag lookup spans every report)."""
        ids = [int(row["id"]) for row in (await self._op("SageReportFindingsByTag", tag=tag))
               .get("reportedFinding_by_tag") or []]
        if not ids:
            return []
        rows = (await self._op("SageReportFindingsInReport", ids=ids, reportId=int(report_id))).get(
            "reportedFinding") or []
        return [int(row["id"]) for row in rows]

    async def tags(self, finding_id: int) -> list[str]:
        result = (await self._op("SageTags", model=REPORT_FINDING_MODEL, id=int(finding_id))).get("tags") or {}
        return [str(tag) for tag in result.get("tags") or []]

    async def schema_fields(self) -> set[str]:
        schema = (await self._op("SageSchema")).get("__schema") or {}
        names = set()
        for root in ("queryType", "mutationType"):
            names.update(str(field.get("name")) for field in (schema.get(root) or {}).get("fields") or [])
        return names

    async def check(self, *, report_id: int) -> CheckStatus:
        identity = await self.whoami()
        report = await self.report(report_id)
        fields = await self.schema_fields()
        return CheckStatus(identity["username"], identity["role"], report is not None, await self.library_count(),
                           tuple(name for name in REQUIRED_FIELDS if name not in fields))

    # --- chat reads (the Ghostwriter worker's tools; raw rows, bounded by the caller) ------------------------------
    async def projects(self, *, limit: int) -> list[dict]:
        return list((await self._op("SageChatProjects", limit=int(limit))).get("project") or [])

    async def project(self, project_id: int) -> dict | None:
        return (await self._op("SageChatProject", id=int(project_id))).get("project_by_pk")

    async def report_project(self, report_id: int) -> dict | None:
        return (await self._op("SageChatReportProject", id=int(report_id))).get("report_by_pk")

    async def report_findings(self, report_id: int) -> dict | None:
        return (await self._op("SageChatReportFindings", id=int(report_id))).get("report_by_pk")

    async def chat_report_finding(self, finding_id: int) -> dict | None:
        return (await self._op("SageChatReportFinding", id=int(finding_id))).get("reportedFinding_by_pk")

    async def library_search(self, where: dict, *, limit: int) -> list[dict]:
        return list((await self._op("SageChatLibrary", where=where, limit=int(limit))).get("finding") or [])

    async def oplog_entries(self, oplog_id: int, *, limit: int, offset: int) -> tuple[dict | None, list[dict]]:
        data = await self._op("SageChatOplogEntries", id=int(oplog_id), limit=int(limit), offset=int(offset))
        return data.get("oplog_by_pk"), list(data.get("oplogEntry") or [])

    async def oplog_entry(self, entry_id: int) -> dict | None:
        return (await self._op("SageChatOplogEntry", id=int(entry_id))).get("oplogEntry_by_pk")

    # --- writes (report findings only) ---------------------------------------------------------------------------
    async def attach_finding(self, finding_id: int, *, report_id: int) -> int:
        result = (await self._op("SageAttach", findingId=int(finding_id), reportId=int(report_id))).get(
            "attachFinding") or {}
        return int(result["id"])

    async def insert_report_finding(self, report_id: int, fields: dict[str, Any]) -> int:
        result = (await self._op("SageInsert", object={**fields, "reportId": int(report_id)})).get(
            "insert_reportedFinding_one") or {}
        return int(result["id"])

    async def update_report_finding(self, finding_id: int, fields: dict[str, Any]) -> bool:
        result = (await self._op("SageUpdate", id=int(finding_id), set=dict(fields))).get(
            "update_reportedFinding_by_pk")
        return result is not None

    async def set_tags(self, finding_id: int, tags: Iterable[str]) -> None:
        await self._op("SageSetTags", model=REPORT_FINDING_MODEL, id=int(finding_id), tags=list(tags))


# --- settings (per-chat option, then the operator's user secret, then environment; the token is a secret only) ----

SETTING_URL = "GHOSTWRITER_URL"
SETTING_REPORT = "GHOSTWRITER_REPORT_ID"
SETTING_TOKEN = "GHOSTWRITER_API_KEY"


@dataclass(frozen=True)
class Settings:
    url: str
    report_id: int | None
    token: str
    sources: dict
    problems: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.problems

    @property
    def reads_ready(self) -> bool:
        """Chat reads need a valid address and the operator's own token; the report only sets the default one."""
        return bool(self.token) and not any(problem.startswith(SETTING_URL) for problem in self.problems)


def resolve_settings(request: Any) -> Settings:
    """Where Ghostwriter is, which report, and the requesting operator's own token (their Mythic user secret)."""
    from mythic_container.ChatBase import ChatConfigView, ChatSecretView
    try:
        from .config import _resolve_with_source
    except ImportError:  # pragma: no cover
        from sage_chat.config import _resolve_with_source  # type: ignore

    config, secrets = ChatConfigView.from_request(request), ChatSecretView.from_request(request)
    url, url_source = _resolve_with_source(config, secrets, SETTING_URL, env_key=SETTING_URL)
    report, report_source = _resolve_with_source(config, secrets, SETTING_REPORT, env_key=SETTING_REPORT)
    token = (secrets.text(SETTING_TOKEN, "") if secrets.has(SETTING_TOKEN) else "").strip()
    problems = []
    url = url.strip().rstrip("/")
    if not url:
        problems.append(f"{SETTING_URL} is unset (a chat option, a user secret or an environment variable)")
    else:
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.path not in {"", "/"} or parts.query or parts.fragment):
            problems.append(f"{SETTING_URL} must be an https address with no path, e.g. https://ghostwriter.example")
    report_id = int(report) if report.strip().isdigit() and int(report) > 0 else None
    if report_id is None:
        problems.append(f"{SETTING_REPORT} is unset or not a report number" if report.strip()
                        else f"{SETTING_REPORT} is unset (a chat option, a user secret or an environment variable)")
    if not token:
        problems.append(f"{SETTING_TOKEN} is unset: add your Ghostwriter API token in Mythic under "
                        "Settings → My Settings → Secrets")
    sources = {SETTING_URL: url_source, SETTING_REPORT: report_source,
               SETTING_TOKEN: "user-secret" if token else "unset"}
    return Settings(url, report_id, token, sources, tuple(problems))


@dataclass(frozen=True)
class ReadsBinding:
    """One request's Ghostwriter reads: where, the default report, and the requester's token (never shown)."""

    url: str
    token: str = field(repr=False)
    report_id: int | None = None

    def __repr__(self) -> str:
        return f"ReadsBinding(url={self.url!r}, report_id={self.report_id!r}, token=<hidden>)"


def binding_from_settings(settings: Settings) -> ReadsBinding | None:
    """This request's binding when its settings allow reads; None otherwise."""
    return ReadsBinding(settings.url, settings.token, settings.report_id) if settings.reads_ready else None


def render_check(settings: Settings, status: CheckStatus | None, *, error: str = "") -> str:
    """Statuses, the role and counts only. Never the token."""
    lines = ["**Ghostwriter check**", "", "| Item | Status |", "| --- | --- |"]
    lines.append(f"| {SETTING_URL} | {settings.url or 'unset'} ({settings.sources[SETTING_URL]}) |")
    lines.append(f"| {SETTING_REPORT} | {settings.report_id or 'unset'} ({settings.sources[SETTING_REPORT]}) |")
    lines.append(f"| {SETTING_TOKEN} | {'set' if settings.token else 'unset'} ({settings.sources[SETTING_TOKEN]}) |")
    if status is not None:
        lines.append(f"| Ghostwriter role | {status.role or 'unknown'} |")
        lines.append(f"| Report {settings.report_id} visible | {'yes' if status.report_visible else 'no'} |")
        lines.append(f"| Findings library entries | {status.library_count} |")
        lines.append("| Required operations | " + ("all present" if not status.missing_operations
                                                    else "missing: " + ", ".join(status.missing_operations)) + " |")
    lines.append("")
    lines += [f"- {problem}" for problem in settings.problems]
    if error:
        lines.append(f"- Ghostwriter did not answer the check: {error}")
    if settings.ready and status is not None and not error:
        ready = status.report_visible and status.library_count > 0 and not status.missing_operations
        lines.append("Ready to draft." if ready else "Not ready to draft yet.")
    return "\n".join(lines).strip()
