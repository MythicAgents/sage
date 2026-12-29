"""`/uploads`: choose a source-review report for this chat, or send another file from ``uploads/`` to Mythic.

The command answers with one card: reports already in the operation's Mythic files, then the files in Sage's own
``uploads/`` folder. The operator's click is the approval to upload that one file, in Conversation and Supervised
alike. Nothing is uploaded before it, and no model tool can upload from that folder.

The card carries what each choice was when it was shown (file, SHA-256, request, chat and operation). The answer reads
the file again and uploads nothing unless every part still matches. Sage saves no pending state for the card, so a
restart needs no repair. Sage's database keeps which Mythic file the chat uses and its hash, never the report's text.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import unicodedata
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ai.langgraph import source_review_report as review
from ai.langgraph import staged_tools
from ai.langgraph.engagement_ledger import _code
from ai.langgraph.engagement_store import EngagementStore
from ai.langgraph.source_review_tools import ChosenReport
from mythic import mythic
from mythic_container.ChatBase import ChatRequest

from .operation_memory_source import _default_download_result
from .session import channel_session_db_path

logger = logging.getLogger(__name__)

CARD_KEY = "sage_upload_choice"
CARD_TITLE = "Choose a file for this chat"
CANCEL_CHOICE = "cancel"
CARD_ROWS = 20
TABLE_ROWS = 100
_LABEL_CHARS = 100
_READS_AT_ONCE = 5
_READ_SECONDS = 60
_REMEMBERED_BYTES = 64 * 1024 * 1024

MODE_REFUSAL = "`/uploads` is available only in Conversation or Supervised mode. Nothing was listed or uploaded."
MODE_UNREADABLE = "This chat's mode could not be read, so nothing was listed or uploaded. Try `/uploads` again."
NO_MYTHIC = "Sage could not log in to Mythic for this chat, so nothing was listed or uploaded. Try `/uploads` again."
CANCELLED = "Cancelled. Nothing was uploaded, and this chat's report did not change."
NOT_THIS_CARD = "That answer does not match this chat's file card, so nothing was uploaded. Run `/uploads` again."
CHANGED = "That file changed or was removed after the card was shown, so nothing was uploaded. Run `/uploads` again."
ALREADY_ANSWERED = "This card was already answered, so nothing changed. Run `/uploads` to choose again."

_FILE_FIELDS = "agent_file_id filename_utf8 size timestamp md5 sha1"
_UPLOADED = ("operation_id: {_eq: $op}, deleted: {_eq: false}, complete: {_eq: true}, is_payload: {_eq: false}, "
             "is_screenshot: {_eq: false}, is_download_from_agent: {_eq: false}")
_JSON_FILES = (
    "query sageUploadedJsonFiles($op: Int!, $max: bigint!, $text: String!, $limit: Int!) { filemeta(where: {"
    + _UPLOADED + ", size: {_lte: $max}, _and: [{filename_utf8: {_ilike: \"%.json\"}}, {filename_utf8: {_ilike: $text}}]}"
    ", order_by: {id: desc}, limit: $limit) { " + _FILE_FIELDS + " } }")
_FILES_BY_ID = ("query sageUploadedFilesById($op: Int!, $files: [String!]!) { filemeta(where: {"
                + _UPLOADED + ", agent_file_id: {_in: $files}}) { " + _FILE_FIELDS + " } }")


@dataclass(frozen=True)
class UploadedFile:
    """A file with its checked bytes' hash: in Mythic (``file_uuid``) or in the folder (``in_mythic``)."""

    name: str
    size: int
    sha256: str
    parsed: review.Report | review.Manifest | None
    file_uuid: str = ""
    added: str = ""
    in_mythic: str = ""
    mythic_name: str = ""


# --- reading files --------------------------------------------------------------------------------------------------------

# What was read, by SHA-256, and the hashes of each Mythic file read, by its UUID: a chat with a report reads it again
# on every request. Bounded by the size of the files.
_READ: OrderedDict[str, tuple[int, review.Report | review.Manifest | None]] = OrderedDict()
_MYTHIC_HASHES: OrderedDict[str, tuple[str, str, str]] = OrderedDict()
_READ_LOCK = threading.Lock()


def forget_read_files() -> None:
    """Drop everything remembered, so the next read asks Mythic and the folder again."""
    with _READ_LOCK:
        _READ.clear()
        _MYTHIC_HASHES.clear()


def _known(sha256: str) -> tuple[int, review.Report | review.Manifest | None] | None:
    with _READ_LOCK:
        if sha256 in _READ:
            _READ.move_to_end(sha256)
        return _READ.get(sha256)


def _read(data: bytes) -> tuple[str, review.Report | review.Manifest | None]:
    sha256 = hashlib.sha256(data).hexdigest()
    known = _known(sha256)
    if known is not None:
        return sha256, known[1]
    parsed = review.classify(data)
    with _READ_LOCK:
        _READ[sha256] = (len(data), parsed)
        while len(_READ) > 1 and sum(size for size, _parsed in _READ.values()) > _REMEMBERED_BYTES:
            _READ.popitem(last=False)
    return sha256, parsed


async def _mythic_file(client: Any, row: dict[str, Any], *, fresh: bool = False) -> UploadedFile | None:
    """One Mythic row with its bytes read and hashed, or ``None`` when Mythic does not return them."""
    file_uuid = str(row["agent_file_id"])
    listed = (str(row.get("md5") or ""), str(row.get("sha1") or ""))
    hashes = None if fresh else _MYTHIC_HASHES.get(file_uuid)
    known = _known(hashes[2]) if hashes is not None and hashes[:2] == listed else None
    if hashes is not None and known is not None:
        sha256, (size, parsed) = hashes[2], known
    else:
        try:
            result = await _default_download_result(client, file_uuid, review.MAX_REPORT_BYTES, uncompressed=True)
        except Exception as exc:  # noqa: BLE001 - one unreadable file is left out; the rest are still listed
            logger.warning("A Mythic file could not be read for `/uploads` (%s)", type(exc).__name__)
            return None
        if result.content is None:
            logger.warning("A Mythic file could not be read for `/uploads` (%s)", result.status)
            return None
        size = len(result.content)
        sha256, parsed = await asyncio.to_thread(_read, result.content)
        with _READ_LOCK:
            _MYTHIC_HASHES[file_uuid] = (hashlib.md5(result.content).hexdigest(),
                                         hashlib.sha1(result.content).hexdigest(), sha256)
            while len(_MYTHIC_HASHES) > 1000:
                _MYTHIC_HASHES.popitem(last=False)
    return UploadedFile(str(row.get("filename_utf8") or ""), size, sha256, parsed, file_uuid=file_uuid,
                        added=str(row.get("timestamp") or "")[:16].replace("T", " "))


async def _mythic_files(client: Any, rows: Sequence[dict[str, Any]], *, fresh: bool = False) -> list[UploadedFile]:
    gate = asyncio.Semaphore(_READS_AT_ONCE)

    async def one(row):
        async with gate:
            return await _mythic_file(client, row, fresh=fresh)

    async with asyncio.timeout(_READ_SECONDS):
        files = await asyncio.gather(*(one(row) for row in rows))
    return [item for item in files if item is not None]


async def _json_rows(client: Any, operation_id: int, text: str, limit: int) -> list[dict[str, Any]]:
    # The same escape as Ghostwriter's search. Importing it from there would load this package from inside itself.
    literal = re.sub(r"([\\%_])", r"\\\1", text)
    answer = await mythic.execute_custom_query(client, _JSON_FILES, variables={
        "op": operation_id, "max": review.MAX_REPORT_BYTES, "text": f"%{literal}%", "limit": limit})
    return list(answer["filemeta"])


async def _files_by_id(client: Any, operation_id: int, wanted: Sequence[str], *, fresh: bool = False
                       ) -> dict[str, UploadedFile]:
    answer = await mythic.execute_custom_query(client, _FILES_BY_ID,
                                               variables={"op": operation_id, "files": list(wanted)})
    return {item.file_uuid: item for item in await _mythic_files(client, answer["filemeta"], fresh=fresh)}


def _folder_files() -> tuple[list[UploadedFile], list[dict[str, Any]], bool, int]:
    """List the folder's files, newest first.

    Returns the files, their scan entries in the same order, whether the scan was cut short, and how many files could
    not be hashed and so cannot be offered.
    """
    inventory = staged_tools.scan_uploads(staged_tools.UPLOADS_DIR)
    entries = sorted((entry for entry in inventory["files"] if entry.get("sha256")),
                     key=lambda entry: entry["modified"], reverse=True)
    files = []
    for entry in entries:
        parsed = None
        if entry["size"] <= review.MAX_REPORT_BYTES:
            known = _known(entry["sha256"])
            if known is None:
                try:
                    _sha256, parsed = _read((staged_tools.UPLOADS_DIR / entry["name"]).read_bytes())
                except OSError:
                    parsed = None
            else:
                parsed = known[1]
        files.append(UploadedFile(entry["name"], entry["size"], entry["sha256"], parsed))
    return files, entries, inventory["truncated"], len(inventory["files"]) - len(entries)


def _source_of(report: UploadedFile, files: Sequence[UploadedFile]) -> tuple[review.Source, UploadedFile | None]:
    """The report's source identity and the manifest file it came from, among ``files``."""
    assert isinstance(report.parsed, review.Report)
    manifests = [item for item in files if isinstance(item.parsed, review.Manifest)]
    source = review.pair(report.parsed, [item.parsed for item in manifests])
    named = [item for item in manifests if item.parsed.names(report.parsed)]
    agree = len({(item.parsed.revision, item.parsed.snapshot) for item in named}) == 1
    return source, named[0] if agree else None


# --- the card -------------------------------------------------------------------------------------------------------------

def _plain(value: Any, limit: int) -> str:
    """One line of text without control or direction-changing characters."""
    kept = "".join(" " if char in "\t\r\n" else char for char in str(value or "")
                   if char in "\t\r\n" or not unicodedata.category(char).startswith("C"))
    text = " ".join(kept.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _size(size: int) -> str:
    return f"{size} B" if size < 1024 else f"{size / 1024:.1f} KiB" if size < 1024 * 1024 else f"{size / 1048576:.1f} MiB"


def _count(report: review.Report) -> str:
    return f"{len(report.findings)} finding{'' if len(report.findings) == 1 else 's'}"


def _report_facts(report: review.Report, source: review.Source) -> str:
    revision = f"revision {_plain(source.revision, 40)[:12]}" if source.revision else "revision unknown"
    return f"Report · {_count(report)} · {revision}"


def _in_mythic(item: UploadedFile) -> str:
    return {
        "yes": "already in Mythic",
        "same_bytes_other_name": f"in Mythic as {_plain(item.mythic_name, 60)}; picking it adds this name",
        "different_bytes": "not in Mythic; another file there has this name",
        "no": "not in Mythic",
    }.get(item.in_mythic, "not checked against Mythic")


def _choice(choice_id: str, file: dict[str, Any], description: str) -> dict[str, str]:
    return {"id": choice_id, "label": _plain(file["name"], _LABEL_CHARS), "description": description}


async def _mythic_choices(client: Any, operation_id: int, text: str) -> tuple[list[tuple[dict, str]], bool]:
    """Up to 20 reports among the newest matching ``.json`` files, and whether more files were not checked."""
    rows = await _json_rows(client, operation_id, text, CARD_ROWS + 1)
    files = await _mythic_files(client, rows[:CARD_ROWS])
    reports = [item for item in files if isinstance(item.parsed, review.Report)]
    if any(_source_of(item, files)[1] is None for item in reports):
        # The manifest may be an older file, or not match the operator's text.
        read = {item.file_uuid for item in files}
        extra = await _json_rows(client, operation_id, "manifest", CARD_ROWS)
        files += await _mythic_files(client, [row for row in extra if row["agent_file_id"] not in read])
    choices = []
    for item in reports:
        source, manifest = _source_of(item, files)
        binding = {"source": "mythic", "name": item.name, "file_uuid": item.file_uuid, "sha256": item.sha256,
                   "manifest": {"file_uuid": manifest.file_uuid, "sha256": manifest.sha256} if manifest else None}
        choices.append((binding, f"{_report_facts(item.parsed, source)} · {_size(item.size)} · "
                                 f"in Mythic since {_plain(item.added, 20)}"))
    return choices, len(rows) > CARD_ROWS


async def _folder_choices(tools: Any, text: str) -> tuple[list[tuple[dict, str]], bool, int]:
    """Up to 20 matching folder files, reports first, whether there are more, and how many could not be read."""
    files, entries, truncated, unread = await asyncio.to_thread(_folder_files)
    staged_tools.annotate_mythic(entries, await tools._uploaded_file_rows())
    choices: list[tuple[int, dict, str]] = []
    for item, entry in zip(files, entries, strict=True):
        if text.casefold() not in item.name.casefold():
            continue
        item = UploadedFile(item.name, item.size, item.sha256, item.parsed, in_mythic=entry["in_mythic"],
                            mythic_name=str(entry.get("mythic_filename") or ""))
        binding = {"source": "folder", "name": item.name, "sha256": item.sha256, "manifest": None}
        facts = "Scan manifest, uploaded with its report" if isinstance(item.parsed, review.Manifest) else "File"
        if isinstance(item.parsed, review.Report):
            where = item.name.rpartition("/")[0]
            source, manifest = _source_of(item, [other for other in files if other.name.rpartition("/")[0] == where])
            facts = _report_facts(item.parsed, source)
            if manifest is not None:
                binding["manifest"] = {"name": manifest.name, "sha256": manifest.sha256}
        choices.append((0 if isinstance(item.parsed, review.Report) else 1, binding,
                        f"{facts} · {_size(item.size)} · {_in_mythic(item)}"))
    choices.sort(key=lambda choice: choice[0])  # stable: newest first within each group
    return [choice[1:] for choice in choices[:CARD_ROWS]], truncated or len(choices) > CARD_ROWS, unread


async def upload_card(tools: Any, request: ChatRequest, operation_uuid: str, text: str) -> dict[str, Any] | str:
    """The card's arguments, or the text to answer with when there is nothing to choose."""
    from ai.langgraph.mythic_tools import _allows_scope
    from ai.langgraph.operation_context import resolve_operation_by_id

    operation_id = int(request.OperationID)
    granted = await tools.whoami_scopes()
    stored: list[tuple[dict, str]] = []
    staged: list[tuple[dict, str]] = []
    notes = []
    if granted is not None and not _allows_scope(granted, "file.read"):
        notes.append("Mythic's files are not listed: this chat's token lacks the `file.read` permission.")
    else:
        try:
            stored, more = await _mythic_choices(tools.client, operation_id, text)
            if more:
                notes.append(f"Only the {CARD_ROWS} newest matching `.json` files in Mythic were checked; "
                             "`/uploads <text>` finds others by name.")
        except Exception as exc:  # noqa: BLE001 - the folder can still be offered
            logger.warning("Mythic files could not be listed for `/uploads` (%s)", type(exc).__name__)
            notes.append("Mythic's files could not be listed.")
    if granted is not None and not _allows_scope(granted, "file.write"):
        notes.append("Files in `uploads/` are not offered: this chat's token lacks the `file.write` permission.")
    else:
        staged, more, unread = await _folder_choices(tools, text)
        if more:
            notes.append(f"Showing {len(staged)} files from `uploads/`; `/uploads <text>` finds others by name.")
        if unread:
            notes.append(f"Not listed: {unread} file{'' if unread == 1 else 's'} in `uploads/` that Sage cannot read "
                         f"or that {'is' if unread == 1 else 'are'} larger than "
                         f"{staged_tools.MAX_HASH_BYTES // 1048576} MiB.")
    if not stored and not staged:
        matching = f" matching {_code(_plain(text, 80), 80)}" if text else ""
        return "\n\n".join([
            f"No report{matching} is in this operation's Mythic files, and no file{matching} is in Sage's `uploads/` "
            "folder. Put a report's `findings.json` and `scan-manifest.json` together in a folder inside `uploads/`, "
            "or upload them to Mythic, and run `/uploads` again.", *notes])
    files = {f"mythic-{number}": choice for number, choice in enumerate(stored, 1)}
    files |= {f"folder-{number}": choice for number, choice in enumerate(staged, 1)}
    operation = await resolve_operation_by_id(tools.client, operation_id)
    name = f"“{_plain(operation[1], 80)}” (#{operation_id})" if operation else f"#{operation_id}"
    return {
        "title": CARD_TITLE,
        "prompt": "Pick a source-review report to use in this chat, or another file to upload to Mythic.",
        "description": " ".join([
            f"A file from Sage's `uploads/` folder goes to Mythic operation {name}. "
            "Nothing is uploaded until you pick a file.", *notes]),
        "choices": [*(_choice(choice_id, file, facts) for choice_id, (file, facts) in files.items()),
                    {"id": CANCEL_CHOICE, "label": "Cancel", "description": "Upload nothing and change nothing."}],
        "data": {CARD_KEY: {"request_id": int(request.RequestID), "channel_id": int(request.ChannelID),
                            "operation_id": operation_id, "operation_uuid": operation_uuid,
                            "files": {choice_id: file for choice_id, (file, _facts) in files.items()}}},
    }


# --- the answer -----------------------------------------------------------------------------------------------------------

def card_binding_of(request: ChatRequest) -> dict[str, Any] | None:
    """What an answer to a file card says it was for, or ``None`` for any other request."""
    response = getattr(request, "InputResponse", None)
    card = getattr(response, "InputRequest", None) if response is not None else None
    data = card.get("data") if isinstance(card, dict) else None
    binding = data.get(CARD_KEY) if isinstance(data, dict) else None
    return binding if isinstance(binding, dict) else None


def picked_file(request: ChatRequest, operation_uuid: str) -> dict[str, Any] | str:
    """The file an exact answer picked, or the text that ends the request with nothing uploaded.

    Every part of the card must be as Sage made it, for this request, chat and operation, and be marked answered by an
    operator. Mythic also accepts ``accept``, ``reject`` and ``respond`` on this card; each means Cancel.
    """
    response, binding = request.InputResponse, card_binding_of(request)
    card = getattr(response, "InputRequest", None)
    files = binding.get("files") if binding else None
    if not isinstance(card, dict) or not isinstance(files, dict) or getattr(response, "AdditionalItems", None):
        return NOT_THIS_CARD
    expected = {choice_id: _plain(_object(file).get("name"), _LABEL_CHARS) for choice_id, file in files.items()}
    if CANCEL_CHOICE in expected:
        return NOT_THIS_CARD
    expected[CANCEL_CHOICE] = "Cancel"
    choices = card.get("choices")
    # Mythic stores this object as JSONB. Match each distinct display choice to its own file, never to map order.
    if not isinstance(choices, list) or len(choices) != len(expected):
        return NOT_THIS_CARD
    seen = set()
    for item in choices:
        if not isinstance(item, dict):
            return NOT_THIS_CARD
        choice_id = item.get("id")
        if (not isinstance(choice_id, str) or choice_id in seen or choice_id not in expected
                or item.get("label") != expected[choice_id]):
            return NOT_THIS_CARD
        seen.add(choice_id)
    action, choice = getattr(response, "Action", None), getattr(response, "Choice", None)
    message_id, resolver = getattr(response, "InputRequestMessageID", 0), getattr(response, "ResolvedByOperatorID", 0)
    stored = _object(card.get("response"))
    if (
        {key: binding.get(key) for key in ("request_id", "channel_id", "operation_id", "operation_uuid")}
        != {"request_id": int(request.RequestID), "channel_id": int(request.ChannelID),
            "operation_id": int(request.OperationID), "operation_uuid": operation_uuid}
        or card.get("input_type") != "single_choice" or card.get("title") != CARD_TITLE
        or card.get("status") != {"accept": "accepted", "reject": "rejected", "respond": "responded",
                                  "select": "selected"}.get(str(action), "")
        or type(message_id) is not int or message_id <= 0 or type(resolver) is not int or resolver <= 0
        or stored.get("action") != action or stored.get("input_request_message_id") != message_id
    ):
        return NOT_THIS_CARD
    chosen = _object(choice).get("id")
    if action != "select" or chosen == CANCEL_CHOICE:
        return CANCELLED
    return files[chosen] if isinstance(chosen, str) and chosen in files else NOT_THIS_CARD


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


async def _keep_in_mythic(tools: Any, rows: list[dict] | None, name: str, data: bytes) -> tuple[str, bool]:
    """The Mythic file UUID for these bytes under this name, and whether they had to be uploaded."""
    entry = {"filename": name, "_md5": hashlib.md5(data).hexdigest(), "_sha1": hashlib.sha1(data).hexdigest()}
    staged_tools.annotate_mythic([entry], rows)
    if entry.get("in_mythic") == "yes" and entry.get("file_uuid"):
        return str(entry["file_uuid"]), False
    file_uuid, reused = await tools._register_file_dedup(name, data)
    return file_uuid, not reused


async def _pick_from_folder(tools: Any, picked: dict[str, Any]) -> tuple[list[tuple[UploadedFile, bool]], str]:
    """Upload the picked file, and before it a report's manifest: ``([(file, uploaded)...], problem)``, file first."""
    wanted = [picked, *([picked["manifest"]] if isinstance(picked.get("manifest"), dict) else [])]
    contents = []
    for item in wanted:
        try:
            data = await asyncio.to_thread(staged_tools.read_upload, staged_tools.UPLOADS_DIR, str(item.get("name")))
        except OSError:
            data = None
        if data is None or hashlib.sha256(data).hexdigest() != item.get("sha256"):
            return [], CHANGED
        contents.append(data)
    rows = await tools._uploaded_file_rows()
    kept: list[tuple[UploadedFile, bool]] = []
    for item, data in reversed(list(zip(wanted, contents, strict=True))):
        name = str(item["name"]).rpartition("/")[2]
        try:
            file_uuid, uploaded = await _keep_in_mythic(tools, rows, name, data)
        except Exception as exc:  # noqa: BLE001 - said to the operator, who can run the command again
            before = "".join(f" {_code(done.name, 80)} was uploaded before it." for done, new in kept if new)
            return [], (f"{_code(name, 80)} was not uploaded: {_code(_plain(exc, 200), 200)}.{before} "
                        "This chat's report did not change. Run `/uploads` to try again.")
        sha256, parsed = await asyncio.to_thread(_read, data) if len(data) <= review.MAX_REPORT_BYTES else (
            item["sha256"], None)
        kept.insert(0, (UploadedFile(name, len(data), sha256, parsed, file_uuid=file_uuid), uploaded))
    return kept, ""


async def _pick_from_mythic(tools: Any, operation_id: int, picked: dict[str, Any]
                            ) -> tuple[list[tuple[UploadedFile, bool]], str]:
    wanted = [picked, *([picked["manifest"]] if isinstance(picked.get("manifest"), dict) else [])]
    try:
        files = await _files_by_id(tools.client, operation_id, [str(item.get("file_uuid")) for item in wanted],
                                   fresh=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("The picked Mythic file could not be read (%s)", type(exc).__name__)
        return [], "Mythic did not return that file, so this chat's report did not change. Run `/uploads` again."
    kept = []
    for item in wanted:
        file = files.get(str(item.get("file_uuid")))
        if file is None or file.sha256 != item.get("sha256"):
            return [], CHANGED
        kept.append((file, False))
    return kept, ""


def report_store() -> EngagementStore:
    """The chat's report choice lives in the same runtime database as its goal and session."""
    return EngagementStore(channel_session_db_path())


async def answer_upload_card(tools: Any, request: ChatRequest, operation_uuid: str, picked: dict[str, Any],
                             *, pursues_goal: bool) -> str:
    """Upload the picked file if it is still exactly the one shown, keep a report for this chat, and say what happened."""
    if picked.get("source") == "folder":
        kept, problem = await _pick_from_folder(tools, picked)
    elif picked.get("source") == "mythic":
        kept, problem = await _pick_from_mythic(tools, int(request.OperationID), picked)
    else:
        return NOT_THIS_CARD
    if problem:
        return problem
    file, uploaded = kept[0]
    if not isinstance(file.parsed, review.Report):
        done = "Uploaded" if uploaded else "Mythic already holds"
        return (f"{done} {_code(file.name, 100)} ({_size(file.size)}). Its Mythic file ID is "
                f"`{file.file_uuid}`. Sage's file tools accept either.")
    source, manifest = _source_of(file, [item for item, _new in kept])
    response = request.InputResponse
    recorded = report_store().record_channel_report(
        operation_uuid, int(request.ChannelID), kind="chosen", name=_plain(picked["name"], 200),
        report_file_uuid=file.file_uuid, report_sha256=file.sha256,
        manifest_file_uuid=manifest.file_uuid if manifest else "", manifest_sha256=manifest.sha256 if manifest else "",
        scan_id=file.parsed.scan_id, source_revision=source.revision,
        card_message_id=int(response.InputRequestMessageID),
        actor=_plain(getattr(response, "ResolvedBy", ""), 100), request_id=str(request.RequestID))
    if not recorded:
        return ALREADY_ANSWERED
    return _report_reply(_plain(picked["name"], 200), file.parsed, source,
                         [item.name for item, new in kept if new], pursues_goal=pursues_goal)


def _report_reply(name: str, report: review.Report, source: review.Source, uploaded: Sequence[str], *,
                  pursues_goal: bool) -> str:
    def cell(value: Any, limit: int) -> str:
        return _code(_plain(value, limit), limit, cell=True)

    revision = (f"Source revision: {cell(source.revision, 100)}" if source.revision
                else f"Source revision: unknown, because {source.reason}")
    lines = [f"**This chat now uses the report {_code(name, 200)}**", "",
             f"{_count(report)}{f' ({review.severity_counts(report)})' if report.findings else ''} · "
             f"scan {cell(report.scan_id, 100)}", "", revision, ""]
    if uploaded:
        lines += [f"Uploaded to Mythic: {', '.join(_code(item, 100) for item in uploaded)}", ""]
    if report.findings:
        lines += ["| # | Severity | Finding | First location |", "| --- | --- | --- | --- |"]
        for number, finding in enumerate(report.findings[:TABLE_ROWS], 1):
            place = next(iter(review.locations(finding)), "not given")
            lines.append(f"| {number} | {review.severity(finding)} | {cell(finding.get('title') or 'not given', 140)} "
                         f"| {cell(place, 140)} |")
        if len(report.findings) > TABLE_ROWS:
            lines.append(f"\n{len(report.findings) - TABLE_ROWS} more findings are not shown. "
                         "Ask about them by number or subject.")
        lines.append("")
    if pursues_goal:
        lines.append("This chat has a goal, and Sage cannot pursue a report's findings as a goal yet. It will not read "
                     "this report while the goal is set. `/goal clear` lets you ask about the findings.")
    else:
        lines.append("Ask about a finding by its number or in your own words. A report says what a code review found; "
                     "it does not prove that a finding works against a target.")
    return "\n".join(lines)


async def chosen_report(client: Any, request: ChatRequest) -> ChosenReport | None:
    """This chat's report for one request, or ``None`` when it has none.

    Mythic is asked every time whether it still holds the file. The bytes are read again only when its row changed or
    this process has not read them yet, and must still have the hash recorded when the operator chose the report.
    """
    operation_uuid = str(getattr(request, "_sage_operation_uuid", "") or "")
    chosen = report_store().channel_report(operation_uuid, int(request.ChannelID)) if operation_uuid else None
    if chosen is None or not chosen.active:
        return None
    wanted = [file_uuid for file_uuid in (chosen.report_file_uuid, chosen.manifest_file_uuid) if file_uuid]
    try:
        files = await _files_by_id(client, int(request.OperationID), wanted)
    except Exception as exc:  # noqa: BLE001 - the request goes on, and says that the report cannot be read
        logger.warning("This chat's report could not be read from Mythic (%s)", type(exc).__name__)
        return ChosenReport(chosen.name, problem="Mythic did not return the file")
    file, manifest = files.get(chosen.report_file_uuid), files.get(chosen.manifest_file_uuid)
    if file is None:
        return ChosenReport(chosen.name, problem="Mythic no longer has the file, or did not return it")
    if file.sha256 != chosen.report_sha256 or not isinstance(file.parsed, review.Report):
        return ChosenReport(chosen.name, problem="the file in Mythic changed after the report was chosen")
    if (manifest is not None and manifest.sha256 == chosen.manifest_sha256
            and isinstance(manifest.parsed, review.Manifest)):
        source = review.pair(file.parsed, [manifest.parsed])
    elif chosen.manifest_file_uuid:
        source = review.Source(revision=chosen.source_revision, reason="Mythic no longer has its scan-manifest.json")
    else:
        source = review.pair(file.parsed, [])
    return ChosenReport(chosen.name, file.parsed, source)


def clear_report(request: ChatRequest, operation_uuid: str) -> str:
    """`/uploads clear`: this chat stops using its report. The Mythic file stays."""
    current = report_store().channel_report(operation_uuid, int(request.ChannelID))
    if current is None or not current.active:
        return "This chat has no report to remove. `/uploads` chooses one."
    report_store().record_channel_report(operation_uuid, int(request.ChannelID), kind="cleared",
                                         actor=f"apitoken:{getattr(request, 'APITokenID', '')}",
                                         request_id=str(request.RequestID))
    return f"The report {_code(current.name, 200)} was removed from this chat. The file stays in Mythic."
