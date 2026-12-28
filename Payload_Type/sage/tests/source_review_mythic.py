"""A local HTTP stand-in for the Mythic calls that `/uploads` and the report reader make.

Sage's own code runs unchanged against it: the token login, the GraphQL client, the file download and the upload
webhook all go over HTTP to this server. What it copies from Mythic v4.0.0rc10:

- ``filemeta`` columns are the ones Hasura lets an operator read (``public_filemeta.yaml``); a query naming another
  column, or a comparison this file does not know, fails.
- An upload always stores a new row, with the MD5, SHA-1 and size of the bytes (``task_upload_file_webhook.go``).
- nginx compresses ``application/json`` responses for a client that accepts gzip, and then sends no length
  (``nginx.conf``: ``gzip_types``, ``gzip_min_length 1024``).
- A download outside the token's operation, or of a deleted file, is a 404 (``file_direct_download.go``).
"""

from __future__ import annotations

import gzip
import hashlib
import re
from typing import Any

from aiohttp import web
from graphql import FieldNode, OperationDefinitionNode, parse
from graphql.utilities import value_from_ast_untyped

OPERATION_ID = 1  # as in the restart harness of test_chat_session_restoration
OPERATION_NAME = "Operation Ember"
_COLUMNS = {
    "id", "agent_file_id", "filename_utf8", "md5", "sha1", "size", "timestamp", "complete", "deleted", "is_payload",
    "is_screenshot", "is_download_from_agent", "operation_id",
}


def _like(value: str, pattern: str) -> bool:
    """SQL ILIKE with backslash as the escape character."""
    expression = "".join(
        re.escape(part[1]) if part.startswith("\\") and len(part) > 1
        else {"%": ".*", "_": "."}.get(part, re.escape(part))
        for part in re.findall(r"\\.|.", pattern, re.S))
    return re.fullmatch(expression, value, re.S | re.I) is not None


_COMPARE = {
    "_eq": lambda value, wanted: value == wanted,
    "_in": lambda value, wanted: value in wanted,
    "_lte": lambda value, wanted: value <= wanted,
    "_ilike": _like,
}


def _matches(row: dict[str, Any], where: dict[str, Any]) -> bool:
    for key, condition in where.items():
        if key == "_and":
            if not all(_matches(row, part) for part in condition):
                return False
        elif key not in _COLUMNS:
            raise ValueError(f"unknown filemeta column {key}")
        elif not all(_COMPARE[name](row[key], wanted) for name, wanted in condition.items()):
            return False
    return True


class FakeMythic:
    """One operation's file store. Use as ``async with FakeMythic(monkeypatch) as mythic``."""

    def __init__(self, monkeypatch, *, scopes=("*",)):
        self._monkeypatch = monkeypatch
        self.scopes = list(scopes)
        self.rows: list[dict[str, Any]] = []
        self.content: dict[str, bytes] = {}
        self.uploads: list[tuple[str, bytes]] = []
        self.downloads: list[str] = []
        self.queries: list[str] = []
        self.refuse_upload_of = ""

    def add(self, name: str, content: bytes, **changes: Any) -> str:
        """Put a file in the store, as an operator's upload unless ``changes`` says otherwise."""
        number = len(self.rows) + 1
        file_uuid = f"00000000-0000-4000-9000-{number:012d}"
        self.rows.append({
            "id": number, "agent_file_id": file_uuid, "filename_utf8": name, "size": len(content),
            "md5": hashlib.md5(content).hexdigest(), "sha1": hashlib.sha1(content).hexdigest(),
            "timestamp": f"2026-01-02T03:04:{number % 60:02d}", "complete": True, "deleted": False,
            "is_payload": False, "is_screenshot": False, "is_download_from_agent": False,
            "operation_id": OPERATION_ID, **changes})
        self.content[file_uuid] = content
        return file_uuid

    def row(self, file_uuid: str) -> dict[str, Any]:
        return next(row for row in self.rows if row["agent_file_id"] == file_uuid)

    @property
    def calls(self) -> int:
        """Everything but the login's own identity query."""
        return len(self.queries) + len(self.downloads) + len(self.uploads)

    async def __aenter__(self) -> "FakeMythic":
        from mythic_container.ChatBase import ChatAPITokenProvider

        async def get_token(_provider):
            return "offline-token"

        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/graphql/", self._graphql)
        app.router.add_get("/direct/download/{file_uuid}", self._download)
        app.router.add_post("/task_upload_file_webhook", self._upload)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = self._runner.addresses[0][1]
        self._monkeypatch.setattr(ChatAPITokenProvider, "get_token", get_token)
        for name, value in (("NGINX_HOST", "127.0.0.1"), ("NGINX_PORT", str(port)), ("NGINX_SSL", "false")):
            self._monkeypatch.setenv(name, value)
        return self

    async def __aexit__(self, *_error) -> None:
        await self._runner.cleanup()

    def _allowed(self, scope: str) -> bool:
        return "*" in self.scopes or scope in self.scopes or (
            scope == "file.read" and "file.write" in self.scopes)

    def _resolve(self, field: FieldNode, variables: dict[str, Any]) -> Any:
        arguments = {item.name.value: value_from_ast_untyped(item.value, variables)
                     for item in field.arguments or ()}
        name = field.name.value
        if name == "whoami":
            return {"status": "success", "username": "sage", "current_operation_id": OPERATION_ID,
                    "scopes": self.scopes, "effective_scopes": self.scopes}
        if name == "operation_by_pk":
            return {"id": OPERATION_ID, "name": OPERATION_NAME} if arguments["id"] == OPERATION_ID else None
        if name == "filemeta":
            if not self._allowed("file.read"):
                raise ValueError("field 'filemeta' not found in type: 'query_root'")
            rows = [row for row in self.rows
                    if row["operation_id"] == OPERATION_ID and _matches(row, arguments.get("where", {}))]
            order = arguments.get("order_by", {"id": "asc"})
            assert list(order) == ["id"]
            rows.sort(key=lambda row: row["id"], reverse=order["id"] == "desc")
            start = arguments.get("offset", 0)
            return rows[start:start + arguments.get("limit", len(rows))]
        raise ValueError(f"unexpected Mythic query field {name}")

    async def _graphql(self, request: web.Request) -> web.Response:
        body = await request.json()
        document = parse(body["query"])
        operation = next(node for node in document.definitions if isinstance(node, OperationDefinitionNode))
        name = operation.name.value if operation.name else ""
        if name != "whoami":
            self.queries.append(name)
        try:
            data = {}
            for field in operation.selection_set.selections:
                wanted = [item.name.value for item in field.selection_set.selections]
                value = self._resolve(field, body.get("variables") or {})

                def pick(row):
                    return {column: row[column] for column in wanted}

                data[field.name.value] = [pick(row) for row in value] if isinstance(value, list) else (
                    pick(value) if value else None)
        except (KeyError, ValueError) as error:
            return web.json_response({"errors": [{"message": str(error)}]})
        return web.json_response({"data": data})

    async def _download(self, request: web.Request) -> web.StreamResponse:
        file_uuid = request.match_info["file_uuid"]
        self.downloads.append(file_uuid)
        row = next((row for row in self.rows if row["agent_file_id"] == file_uuid), None)
        if row is None or row["deleted"] or row["operation_id"] != OPERATION_ID or not self._allowed("file.read"):
            return web.Response(status=404)
        content = self.content[file_uuid]
        compress = (row["filename_utf8"].endswith(".json") and len(content) >= 1024
                    and "gzip" in request.headers.get("Accept-Encoding", ""))
        if not compress:
            return web.Response(body=content, content_type="application/octet-stream")
        response = web.StreamResponse(headers={"Content-Encoding": "gzip", "Content-Type": "application/json"})
        response.enable_chunked_encoding()
        await response.prepare(request)
        await response.write(gzip.compress(content))
        await response.write_eof()
        return response

    async def _upload(self, request: web.Request) -> web.Response:
        part = (await request.post())["file"]
        content = part.file.read()
        if not self._allowed("file.write") or part.filename == self.refuse_upload_of:
            return web.json_response({"status": "error", "error": "synthetic: upload refused"})
        self.uploads.append((part.filename, content))
        return web.json_response({"status": "success", "agent_file_id": self.add(part.filename, content)})
