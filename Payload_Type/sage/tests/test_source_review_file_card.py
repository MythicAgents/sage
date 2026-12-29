"""`/uploads`: the file card, its answer and the chat's stored report, through the real ``chat()`` handler.

Only Mythic is replaced, by a local HTTP server (``source_review_mythic``). Recorded card echoes retain Mythic's
map/array order with synthetic identities and bytes; other answers are labelled synthetic boundary probes.
"""

import asyncio
import copy
import hashlib
import json
import logging
import sqlite3
import subprocess
import sys
from itertools import permutations
from pathlib import Path

import pytest
import sage_chat.service as service
import sage_chat.session as chat_session
from ai.langgraph import staged_tools
from ai.langgraph.engagement_store import EngagementStore
from ai.langgraph.logging_fix import install_mythic_client_log_guard
from mythic import mythic_classes
from mythic_container import ChatBase
from sage_chat import source_review_uploads as uploads
from sage_chat.headless import HEADLESS_OPERATION_UUID, HeadlessSageChat, build_chat_request
from tests.source_review_mythic import OPERATION_ID, OPERATION_NAME, FakeMythic

from tests import source_review_fixtures as sample
from tests import test_chat_session_restoration as sessions

CHANNEL = sessions.CHANNEL
REPORT = sample.report(10)
MANIFEST = sample.manifest(REPORT)


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def test_the_chat_package_loads_after_a_tool_module_that_uses_it():
    """Ghostwriter's tools import ``sage_chat``. A fresh process, because this one has loaded both already."""
    done = subprocess.run([sys.executable, "-c", "import ai.langgraph.ghostwriter_tools"], capture_output=True, text=True,
                          cwd=Path(service.__file__).parents[1], timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-600:]


class _NoModelChat(HeadlessSageChat):
    async def _get_or_create_model(self, request):
        raise AssertionError("`/uploads` built a model")


@pytest.fixture(autouse=True)
def _own_database_and_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(chat_session, "_CHANNEL_MARKER_DB_PATH", str(tmp_path / "sage.db"))
    monkeypatch.setattr(staged_tools, "UPLOADS_DIR", tmp_path / "uploads")
    # Log in as the service does, with its log guard. Otherwise each login leaves a handler on the shared `mythic`
    # logger, and every later test in this process has its log lines written once more per login.
    monkeypatch.setattr(mythic_classes.Mythic, "__init__", mythic_classes.Mythic.__init__)
    monkeypatch.setattr(logging.getLogger("mythic"), "level", logging.getLogger("mythic").level)
    install_mythic_client_log_guard()
    (tmp_path / "uploads").mkdir()
    uploads.forget_read_files()
    asyncio.run(chat_session.remove_session(str(CHANNEL)))
    yield
    asyncio.run(chat_session.remove_session(str(CHANNEL)))
    service._CHANNEL_TURN_LOCKS.clear()
    service._VERIFIED_OPERATION_UUIDS.clear()


@pytest.fixture
def folder(tmp_path):
    return tmp_path / "uploads"


def _put(folder, name, content):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _command(argument="", *, mode="conversation", request_id=501):
    request = build_chat_request(f"/uploads {argument}".strip(), operation_id=OPERATION_ID, channel_id=CHANNEL,
                                 request_id=request_id, config={"mode": mode})
    request.SlashCommand = ChatBase.ChatSlashCommandInvocation(name="uploads", argument=argument)
    return request


def _cards(chat):
    return [emission["metadata"]["input_requested"] for emission in chat.emissions
            if (emission.get("metadata") or {}).get("input_requested")]


_STATUS = {"accept": "accepted", "reject": "rejected", "respond": "responded", "select": "selected"}


def _answer(card, choice_id="", *, action="select", message_id=9001, request_id=501, mode="conversation",
            channel_id=CHANNEL):
    """Mythic's resend of the request with the operator's decision on ``card``."""
    choice = next((dict(item) for item in card["choices"] if item["id"] == choice_id), {})
    resolved = {"input_request_message_id": message_id, "resolved_by_operator_id": 3,
                "resolved_by": "offline operator", "resolved_at": "2026-01-02T03:04:05Z"}
    echo = copy.deepcopy(card)
    echo.update({"status": _STATUS[action], "resolved_by_operator_id": 3, "resolved_by": "offline operator",
                 "resolved_at": resolved["resolved_at"],
                 "response": {**resolved, "action": action, **({"choice": choice} if choice else {})}})
    request = build_chat_request("/uploads", operation_id=OPERATION_ID, channel_id=channel_id,
                                 request_id=request_id, config={"mode": mode})
    request.InputResponse = ChatBase.ChatInputResponse(
        action=action, response="", choice=choice, input_request_message_id=message_id, input_request=echo,
        resolved_by_operator_id=3, resolved_by="offline operator", resolved_at=resolved["resolved_at"])
    return request


def _recorded_answer(card, source, choice_id, **options):
    """Recorded SDK echo, rebound to this test's local files and request; its object/array order is unchanged."""
    fixture = json.loads((Path(__file__).parent / "fixtures/model_input_boundaries/source_review_transport.json")
                         .read_text())
    echo = fixture["cards"][source]
    request = _answer(card, choice_id, **options)
    bound = request.InputResponse.InputRequest
    file_order = list(echo["data"][uploads.CARD_KEY]["files"])
    choice_order = [item["id"] for item in echo["choices"]]
    echo.update(bound)
    echo["choices"] = [next(item for item in bound["choices"] if item["id"] == key) for key in choice_order]
    files = bound["data"][uploads.CARD_KEY]["files"]
    echo["data"][uploads.CARD_KEY]["files"] = {key: files[key] for key in file_order}
    request.InputResponse = ChatBase.ChatInputResponse(**echo["response"], input_request=echo)
    return request


def _choice(card, text):
    """The one choice whose label or description contains ``text``."""
    found = [item["id"] for item in card["choices"] if text in item["label"] or text in item["description"]]
    assert len(found) == 1, (text, card["choices"])
    return found[0]


def _final(chat):
    closing = [emission for emission in chat.emissions if emission.get("complete_request")]
    assert len(closing) == 1, chat.emissions
    return closing[0]["content"]


def _stored(channel_id=CHANNEL):
    return EngagementStore(chat_session.channel_session_db_path()).channel_report(HEADLESS_OPERATION_UUID, channel_id)


def _run(monkeypatch, steps, **mythic_options):
    """Run ``steps(mythic)`` with the stand-in server up."""
    async def scenario():
        async with FakeMythic(monkeypatch, **mythic_options) as mythic:
            return await steps(mythic)

    return asyncio.run(scenario())


async def _send(request, chat=None):
    chat = chat or _NoModelChat()
    await chat.chat(request)
    return chat


async def _open_card(argument="", **options):
    chat = await _send(_command(argument, **options))
    assert not [e for e in chat.emissions if e.get("complete_request")], chat.emissions
    (card,) = _cards(chat)
    return card


# --- the folder -----------------------------------------------------------------------------------------------------------

def test_the_folder_scan_goes_one_folder_down_and_skips_links_and_hidden_files(folder, tmp_path):
    outside = tmp_path / "outside"
    _put(outside, "secret.json", b"{}")
    _put(folder, "top.txt", b"top")
    _put(folder, "acme/findings.json", REPORT)
    _put(folder, "acme/deeper/findings.json", REPORT)
    _put(folder, ".keep", b"")
    _put(folder, ".hidden/findings.json", REPORT)
    (folder / "linked.json").symlink_to(outside / "secret.json")
    (folder / "linked").symlink_to(outside, target_is_directory=True)
    inventory = staged_tools.scan_uploads(folder)
    assert sorted(entry["name"] for entry in inventory["files"]) == ["acme/findings.json", "top.txt"]
    report = next(entry for entry in inventory["files"] if entry["name"] == "acme/findings.json")
    assert report["sha256"] == _sha(REPORT) and report["size"] == len(REPORT)
    assert staged_tools.scan_uploads(folder / "absent") == {"present": False, "files": [], "truncated": False}


def test_the_tools_folder_scan_still_reads_only_its_top_level(tmp_path):
    _put(tmp_path / "tools", "top.py", b"print()")
    _put(tmp_path / "tools", "nested/inner.py", b"print()")
    inventory = staged_tools.scan(tmp_path / "tools", [])
    assert [entry["filename"] for entry in inventory["files"]] == ["top.py"]


# --- the card -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["conversation", "supervised"])
def test_the_card_lists_mythic_reports_folder_files_and_cancel_and_uploads_nothing(monkeypatch, folder, mode):
    _put(folder, "notes.txt", b"plain notes")
    _put(folder, "acme/findings.json", REPORT)
    _put(folder, "acme/scan-manifest.json", MANIFEST)
    older = sample.report(4, scan_id="scan-older")

    async def steps(mythic):
        mythic.add("older.json", older)
        mythic.add("unrelated.json", b'{"hello": "world"}')
        mythic.add("payload.json", REPORT, is_payload=True)
        mythic.add("deleted.json", REPORT, deleted=True)
        mythic.add("from-agent.json", REPORT, is_download_from_agent=True)
        mythic.add("partial.json", REPORT, complete=False)
        mythic.add("elsewhere.json", REPORT, operation_id=OPERATION_ID + 1)
        return await _open_card(mode=mode), mythic

    card, mythic = _run(monkeypatch, steps)
    assert card["input_type"] == "single_choice"
    assert [item["label"] for item in card["choices"]] == [
        "older.json", "acme/findings.json", "acme/scan-manifest.json", "notes.txt", "Cancel"]
    texts = {item["label"]: item["description"] for item in card["choices"]}
    assert "4 findings" in texts["older.json"] and "revision unknown" in texts["older.json"]
    assert "10 findings" in texts["acme/findings.json"]
    assert sample.REVISION[:12] in texts["acme/findings.json"]
    assert "not in Mythic" in texts["acme/findings.json"]
    assert OPERATION_NAME in card["description"]
    assert mythic.uploads == [] and _stored() is None


def test_a_report_is_recognized_by_its_content_whatever_its_name(monkeypatch, folder):
    _put(folder, "renamed-export.txt", REPORT)
    _put(folder, "findings.json", b'{"documentType": "something-else"}')
    card = _run(monkeypatch, lambda _mythic: _open_card())
    texts = {item["label"]: item["description"] for item in card["choices"]}
    assert "10 findings" in texts["renamed-export.txt"] and "findings" not in texts["findings.json"]


def test_long_lists_show_twenty_and_a_filter_reaches_the_rest(monkeypatch, folder):
    for number in range(30):
        _put(folder, f"file-{number:02d}.txt", f"file {number}".encode())

    async def steps(mythic):
        mythic.add("report-03.json", REPORT)
        for number in range(30):
            mythic.add(f"report_{number:02d}.json", sample.report(2, scan_id=f"scan-{number}"))
        everything = await _open_card()
        filtered = await _open_card("t_03")
        return everything, filtered, mythic

    everything, filtered, mythic = _run(monkeypatch, steps)
    labels = [item["label"] for item in everything["choices"]]
    in_mythic = [label for label in labels if label.startswith("report_")]
    assert in_mythic == [f"report_{number:02d}.json" for number in range(29, 9, -1)]
    assert len([label for label in labels if label.startswith("file-")]) == 20 and labels[-1] == "Cancel"
    assert "/uploads <text>" in everything["description"]
    # The underscore is matched as itself, not as a wildcard, and the older report is reached.
    assert [item["label"] for item in filtered["choices"]] == ["report_03.json", "Cancel"]


def test_a_file_too_large_to_offer_is_counted_on_the_card(monkeypatch, folder):
    monkeypatch.setattr(staged_tools, "MAX_HASH_BYTES", len(REPORT))
    _put(folder, "findings.json", REPORT)
    _put(folder, "image.tar", b"x" * (len(REPORT) + 1))
    card = _run(monkeypatch, lambda _mythic: _open_card())
    assert [item["label"] for item in card["choices"]] == ["findings.json", "Cancel"]
    assert "Not listed: 1 file in `uploads/`" in card["description"]


def test_nothing_to_choose_is_said_without_a_card(monkeypatch, folder):
    chat = _run(monkeypatch, lambda _mythic: _send(_command()))
    assert not _cards(chat)
    assert "uploads/" in _final(chat) and "No report" in _final(chat)


def test_a_token_that_cannot_upload_is_offered_mythic_files_only(monkeypatch, folder):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        mythic.add("in-mythic.json", REPORT)
        return await _open_card()

    card = _run(monkeypatch, steps, scopes=("file.read",))
    assert [item["label"] for item in card["choices"]] == ["in-mythic.json", "Cancel"]
    assert "file.write" in card["description"]


# --- picking a folder file ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["conversation", "supervised"])
def test_picking_a_folder_report_uploads_it_and_its_manifest_once_and_keeps_it_for_the_chat(
        monkeypatch, folder, mode):
    _put(folder, "acme/findings.json", REPORT)
    _put(folder, "acme/scan-manifest.json", MANIFEST)
    _put(folder, "other/findings.json", sample.report(3, scan_id="scan-other"))

    async def steps(mythic):
        card = await _open_card(mode=mode)
        assert mythic.uploads == []
        answer = _answer(card, _choice(card, "acme/findings.json"), mode=mode)
        first = await _send(answer)
        after_first = list(mythic.uploads)
        again = await _send(answer)  # Mythic delivering the same answer twice
        return first, after_first, again, mythic

    first, after_first, again, mythic = _run(monkeypatch, steps)
    assert sorted((name, _sha(content)) for name, content in after_first) == [
        ("findings.json", _sha(REPORT)), ("scan-manifest.json", _sha(MANIFEST))]
    assert mythic.uploads == after_first
    stored = _stored()
    assert stored.active and stored.report_sha256 == _sha(REPORT) and stored.manifest_sha256 == _sha(MANIFEST)
    assert mythic.content[stored.report_file_uuid] == REPORT
    assert mythic.content[stored.manifest_file_uuid] == MANIFEST
    assert (stored.scan_id, stored.source_revision) == (sample.SCAN_ID, sample.REVISION)
    assert stored.actor == "offline operator" and stored.card_message_id == 9001
    text = _final(first)
    for finding in json.loads(REPORT)["findings"]:
        assert finding["title"] in text
    assert "src/module_10.js:20-22" in text and sample.REVISION in text
    assert _final(again)
    with sqlite3.connect(chat_session.channel_session_db_path()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM channel_reports").fetchone() == (1,)
        dump = "\n".join(connection.iterdump())
    assert "Synthetic weakness" not in dump, "report text was stored in Sage's database"


def test_picking_another_folder_file_uploads_it_and_names_it_without_choosing_a_report(monkeypatch, folder):
    _put(folder, "notes.txt", b"plain notes")

    async def steps(mythic):
        card = await _open_card()
        chat = await _send(_answer(card, _choice(card, "notes.txt")))
        return chat, mythic

    chat, mythic = _run(monkeypatch, steps)
    assert mythic.uploads == [("notes.txt", b"plain notes")]
    assert "notes.txt" in _final(chat) and mythic.rows[0]["agent_file_id"] in _final(chat)
    assert _stored() is None


def test_bytes_mythic_already_holds_under_that_name_are_not_uploaded_again(monkeypatch, folder):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        held = mythic.add("findings.json", REPORT)
        mythic.add("copy-of-it.json", REPORT)
        card = await _open_card()
        (choice,) = [item for item in card["choices"] if item["id"].startswith("folder")]
        assert "already in Mythic" in choice["description"]
        await _send(_answer(card, choice["id"]))
        return held, mythic

    held, mythic = _run(monkeypatch, steps)
    assert mythic.uploads == [] and _stored().report_file_uuid == held


def test_a_refused_upload_chooses_nothing_and_says_so(monkeypatch, folder):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        card = await _open_card()
        mythic.refuse_upload_of = "findings.json"
        return await _send(_answer(card, _choice(card, "findings.json"))), mythic

    chat, mythic = _run(monkeypatch, steps)
    assert mythic.uploads == [] and _stored() is None
    assert "not uploaded" in _final(chat)


# --- answers that must not upload ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("action", ["cancel", "accept", "reject", "respond"])
def test_cancel_and_every_other_card_action_upload_nothing(monkeypatch, folder, action):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        card = await _open_card()
        answer = _answer(card, "cancel") if action == "cancel" else _answer(card, action=action)
        return await _send(answer), mythic

    chat, mythic = _run(monkeypatch, steps)
    assert mythic.uploads == [] and _stored() is None and "Nothing was uploaded" in _final(chat)


def _binding(card):
    return card["data"][uploads.CARD_KEY]


_TAMPERED = {
    "another request": lambda card, answer: _binding(card).update(request_id=502),
    "another channel": lambda card, answer: _binding(card).update(channel_id=CHANNEL + 1),
    "another operation": lambda card, answer: _binding(card).update(operation_uuid="another"),
    "another title": lambda card, answer: card.update(title="Approve this action"),
    "a choice added": lambda card, answer: card["choices"].insert(0, {"id": "folder-9", "label": "x"}),
    "a duplicate choice": lambda card, answer: card["choices"].append(dict(card["choices"][0])),
    "a missing choice": lambda card, answer: card["choices"].pop(0),
    "a duplicate cancel": lambda card, answer: card["choices"].append(dict(card["choices"][-1])),
    "a missing cancel": lambda card, answer: card["choices"].pop(),
    "a nonobject choice": lambda card, answer: card["choices"].append("folder-1"),
    "a nonstring choice id": lambda card, answer: card["choices"][0].update(id=[]),
    "a cancel file": lambda card, answer: _binding(card)["files"].update(cancel={"name": "Cancel"}),
    "a relabelled choice": lambda card, answer: card["choices"][0].update(label="harmless.txt"),
    "still pending": lambda card, answer: card.update(status="pending"),
    "no resolver": lambda card, answer: setattr(answer, "ResolvedByOperatorID", 0),
    "no message": lambda card, answer: setattr(answer, "InputRequestMessageID", 0),
    "another message": lambda card, answer: setattr(answer, "InputRequestMessageID", 9002),
    "an unknown choice": lambda card, answer: setattr(answer, "Choice", {"id": "folder-7"}),
    "a malformed selected id": lambda card, answer: setattr(answer, "Choice", {"id": []}),
    "a path out of the folder": lambda card, answer: _binding(card)["files"]["folder-1"].update(
        name="../outside.json"),
}


@pytest.mark.parametrize("change", _TAMPERED.values(), ids=_TAMPERED.keys())
def test_an_answer_that_is_not_exactly_this_card_uploads_nothing(monkeypatch, folder, tmp_path, change):
    _put(folder, "findings.json", REPORT)
    _put(tmp_path, "outside.json", REPORT)

    async def steps(mythic):
        card = await _open_card()
        request = _answer(card, _choice(card, "findings.json"))
        change(request.InputResponse.InputRequest, request.InputResponse)
        return await _send(request), mythic

    chat, mythic = _run(monkeypatch, steps)
    assert mythic.uploads == [] and _stored() is None and "/uploads" in _final(chat)


@pytest.mark.parametrize("change", ["other bytes", "removed", "replaced by a link", "other manifest"])
def test_a_folder_file_that_changed_after_the_card_uploads_nothing(monkeypatch, folder, tmp_path, change):
    path = _put(folder, "acme/findings.json", REPORT)
    manifest = _put(folder, "acme/scan-manifest.json", MANIFEST)
    _put(tmp_path, "outside.json", REPORT)

    async def steps(mythic):
        card = await _open_card()
        if change == "other bytes":
            path.write_bytes(sample.report(11))
        elif change == "other manifest":
            manifest.write_bytes(sample.manifest(REPORT, revision="0" * 40))
        else:
            path.unlink()
            if change == "replaced by a link":
                path.symlink_to(tmp_path / "outside.json")
        return await _send(_answer(card, _choice(card, "acme/findings.json"))), mythic

    chat, mythic = _run(monkeypatch, steps)
    assert mythic.uploads == [] and _stored() is None and "changed" in _final(chat)


# --- picking a Mythic report ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("source, order", [
    (source, order) for source, keys in (("folder", ("folder-1", "folder-2")),
                                        ("mythic", ("mythic-1", "folder-1", "folder-2")))
    for order in permutations(keys)
])
def test_recorded_card_accepts_every_file_mapping_order(monkeypatch, folder, source, order):
    _put(folder, "review/findings.json", REPORT)
    _put(folder, "review/scan-manifest.json", MANIFEST)

    async def steps(mythic):
        if source == "mythic":
            mythic.add("scan-manifest.json", MANIFEST)
            mythic.add("findings.json", REPORT)
        card = await _open_card()
        request = _recorded_answer(card, source, f"{source}-1")
        binding = _binding(request.InputResponse.InputRequest)
        binding["files"] = {key: binding["files"][key] for key in order}
        chat = await _send(request)
        return chat, mythic

    chat, mythic = _run(monkeypatch, steps)
    assert "This chat now uses the report" in _final(chat)
    assert _stored().report_sha256 == _sha(REPORT)
    assert len(mythic.uploads) == (2 if source == "folder" else 0)

def test_picking_a_mythic_report_adds_no_file_and_pairs_its_manifest(monkeypatch, folder):
    async def steps(mythic):
        manifest = mythic.add("scan-manifest.json", MANIFEST)
        report = mythic.add("findings.json", REPORT)
        for number in range(25):  # newer files push the manifest out of the twenty newest
            mythic.add(f"other-{number}.json", b"{}")
        card = await _open_card("findings")
        before = len(mythic.rows)
        chat = await _send(_answer(card, _choice(card, "findings.json")))
        assert len(mythic.rows) == before
        return chat, report, manifest, mythic

    chat, report, manifest, mythic = _run(monkeypatch, steps)
    stored = _stored()
    assert mythic.uploads == []
    assert (stored.report_file_uuid, stored.manifest_file_uuid) == (report, manifest)
    assert sample.REVISION in _final(chat)


@pytest.mark.parametrize("change", ["deleted", "other bytes"])
def test_a_mythic_report_that_changed_after_the_card_is_not_chosen(monkeypatch, folder, change):
    async def steps(mythic):
        report = mythic.add("findings.json", REPORT)
        card = await _open_card()
        if change == "deleted":
            mythic.row(report)["deleted"] = True
        else:
            mythic.content[report] = sample.report(9)
        return await _send(_answer(card, _choice(card, "findings.json")))

    chat = _run(monkeypatch, steps)
    assert _stored() is None and "changed" in _final(chat)


def test_the_live_check_reads_the_real_card_rows_and_reply(monkeypatch, folder):
    """`check_report_intake.py` picks by the card's own binding and reads the reply's table and Mythic's rows."""
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[3] / "skills/sage-chat-sessions/scripts/check_report_intake.py"
    spec = importlib.util.spec_from_file_location("check_report_intake_with_real_card", script)
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    control = check.read_control(REPORT, MANIFEST)
    _put(folder, "review/findings.json", REPORT)
    _put(folder, "review/scan-manifest.json", MANIFEST)
    _put(folder, "older/findings.json", sample.report(2, scan_id="scan-older"))

    async def steps(mythic):
        card = await _open_card()
        choice = check.choice_for(card, source="folder", name="review/findings.json")
        assert choice == _choice(card, "review/findings.json")
        assert check.choice_for(card, source="mythic", name="review/findings.json") == ""
        chat = await _send(_answer(card, choice))
        assert check.lists_every_finding(_final(chat), control)
        assert check._same_files(mythic.rows, control, OPERATION_ID)
        card = await _open_card(request_id=502)
        report_uuid = next(row["agent_file_id"] for row in mythic.rows if row["sha1"] == control["report"]["sha1"])
        assert check.choice_for(card, source="mythic", file_uuid=report_uuid).startswith("mythic-")

    _run(monkeypatch, steps)


def test_the_findings_table_shows_report_text_as_inert_markdown(monkeypatch, folder):
    title = "![x](https://example.invalid/p.png) | `a` <img src=x>\n# heading \u202e"
    data = sample.report([sample.finding(1, title=title, locations=[{"path": "a|b`c.js", "startLine": 4}])])

    async def steps(mythic):
        mythic.add("findings.json", data)
        card = await _open_card()
        return await _send(_answer(card, _choice(card, "findings.json")))

    text = _final(_run(monkeypatch, steps))
    (row,) = [line for line in text.splitlines() if line.startswith("| 1 |")]
    assert "`![x](https://example.invalid/p.png) \\| a <img src=x> # heading`" in row
    assert "`a\\|bc.js:4-4`" in row and "\u202e" not in text


# --- the chat's report --------------------------------------------------------------------------------------------------

def test_clear_removes_the_chats_report_and_leaves_the_file_in_mythic(monkeypatch, folder):
    async def steps(mythic):
        report = mythic.add("findings.json", REPORT)
        nothing = await _send(_command("clear"))
        card = await _open_card()
        await _send(_answer(card, _choice(card, "findings.json")))
        assert _stored().active
        cleared = await _send(_command("clear", request_id=502))
        return nothing, cleared, mythic.row(report)

    nothing, cleared, row = _run(monkeypatch, steps)
    assert not _stored().active and row["deleted"] is False
    assert "no report" in _final(nothing) and "removed" in _final(cleared)


def test_a_replayed_older_answer_does_not_bring_back_an_earlier_report(monkeypatch, folder):
    newer = sample.report(2, scan_id="scan-newer")

    async def steps(mythic):
        mythic.add("first.json", REPORT)
        mythic.add("second.json", newer)
        card = await _open_card()
        first = _answer(card, _choice(card, "first.json"))
        await _send(first)
        card = await _open_card(request_id=502)
        await _send(_answer(card, _choice(card, "second.json"), message_id=9002, request_id=502))
        await _send(first)

    _run(monkeypatch, steps)
    assert _stored().scan_id == "scan-newer"


def test_a_report_belongs_to_one_chat_and_one_mythic_operation():
    store = EngagementStore(chat_session.channel_session_db_path())
    store.record_channel_report("operation-a", 1, kind="chosen", report_file_uuid="file", report_sha256="hash")
    assert store.channel_report("operation-a", 1).active
    assert store.channel_report("operation-a", 2) is None
    assert store.channel_report("operation-b", 1) is None
    with pytest.raises(ValueError):
        store.record_channel_report("", 1, kind="chosen", report_file_uuid="file", report_sha256="hash")
    with pytest.raises(ValueError):
        store.record_channel_report("operation-a", 1, kind="chosen")
    with sqlite3.connect(chat_session.channel_session_db_path()) as connection:
        for statement in ("UPDATE channel_reports SET scan_id='x'", "DELETE FROM channel_reports"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                connection.execute(statement)


# --- modes, goals and identity ------------------------------------------------------------------------------------------

def test_an_auto_chat_is_refused_before_anything_is_listed(monkeypatch, folder):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        mythic.add("findings.json", REPORT)
        refused = await _send(_command(mode="auto"))
        assert mythic.calls == 0
        card = await _open_card()
        calls = mythic.calls
        late = await _send(_answer(card, "folder-1", mode="auto"))
        assert mythic.calls == calls
        return refused, late

    refused, late = _run(monkeypatch, steps)
    assert not _cards(refused) and "Conversation or Supervised" in _final(refused)
    assert "Conversation or Supervised" in _final(late) and _stored() is None


def test_a_saved_switch_to_auto_is_refused_after_a_restart(monkeypatch, folder):
    async def record(_operation_id, _channel_id):
        return {"mode_override": "auto", "mode_override_base_signature": "any earlier settings"}

    monkeypatch.setattr(service, "load_channel_session_record", record)

    async def steps(mythic):
        chat = await _send(_command())
        assert mythic.calls == 0
        return chat

    assert "Conversation or Supervised" in _final(_run(monkeypatch, steps))


def test_a_supervised_goal_keeps_the_choice_and_says_what_it_cannot_do_yet(monkeypatch, folder):
    goal = _command(mode="supervised", request_id=500)
    goal.SlashCommand = ChatBase.ChatSlashCommandInvocation(name="goal", argument="test every finding")

    async def steps(mythic):
        mythic.add("findings.json", REPORT)
        assert "Goal set" in _final(await _send(goal))
        card = await _open_card(mode="supervised")
        return await _send(_answer(card, _choice(card, "findings.json"), mode="supervised"))

    chat = _run(monkeypatch, steps)
    assert _stored().active and "/goal clear" in _final(chat)


def test_an_unverified_operation_lists_and_uploads_nothing(monkeypatch, folder):
    from sage_chat.operation_lifetime import Lifetime

    class _Unverified(_NoModelChat):
        async def _read_operation_lifetime(self, request):
            return Lifetime(None, "Mythic did not return this operation's identity")

    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        chat = await _send(_command(), _Unverified())
        assert mythic.calls == 0
        return chat

    assert not _cards(_run(monkeypatch, steps))


# --- in real sessions: a new chat, a chat under way, and a restart ---------------------------------------------------------

@pytest.fixture
def real_sessions(monkeypatch):
    """Real Models over the real checkpoint store; the chat model is scripted, so these prove wiring only."""
    real_query = sessions.service.uploads.mythic.execute_custom_query

    async def execute(mythic, query, variables=None):
        if isinstance(mythic, sessions._Process):  # the harness's own rows for operation identity and restoration
            return await mythic.execute(query, dict(variables or {}))
        return await real_query(mythic, query, variables)

    monkeypatch.setattr(sessions.observation_channel, "_process_uuid", "uploads-process-1")
    monkeypatch.setattr(sessions.service.uploads.mythic, "execute_custom_query", execute)
    yield

    async def close():
        for process in sessions._PROCESSES:
            await sessions._restart(process)

    asyncio.run(close())
    sessions._PROCESSES.clear()


def _chosen():
    store = EngagementStore(chat_session.channel_session_db_path())
    return store.channel_report(sessions.OPERATION_UUID, CHANNEL)


def _prompt(text, request_id):
    return sessions._request(text, request_id)


def test_a_new_chat_can_open_with_uploads_and_then_carry_on(monkeypatch, folder, real_sessions):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        process = sessions._Process(["Hello from the first turn."])
        await process.chat.chat(_command())
        (card,) = _cards(process.chat)
        await process.chat.chat(_answer(card, _choice(card, "findings.json")))
        assert process.models == [], "choosing a file built a model"
        await process.chat.chat(_prompt("Hello.", 502))
        return process, mythic

    process, mythic = _run(monkeypatch, steps)
    assert len(mythic.uploads) == 1 and _chosen().active
    texts = sessions._texts(process.chat)
    assert any("Hello from the first turn." in text for text in texts), texts
    assert not any(sessions.REFUSAL in text for text in texts), texts


def test_a_chat_under_way_keeps_its_session_and_history(monkeypatch, folder, real_sessions):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        process = sessions._Process(["Noted: amber-seven.", "You said amber-seven."])
        await process.chat.chat(_prompt(sessions.LABEL_PROMPT, 500))
        await process.chat.chat(_command())
        (card,) = _cards(process.chat)
        await process.chat.chat(_answer(card, _choice(card, "findings.json")))
        await process.chat.chat(_prompt(sessions.RECALL_PROMPT, 502))
        return process

    process = _run(monkeypatch, steps)
    assert _chosen().active and len(process.models) == 1
    assert any("amber-seven" in text for text in sessions._human_texts(process.fake.inputs[-1]))


def test_a_card_answered_after_a_restart_uploads_once_and_the_chat_continues(monkeypatch, folder, real_sessions):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        first = sessions._Process(["Noted: amber-seven."])
        await first.chat.chat(_prompt(sessions.LABEL_PROMPT, 500))
        await first.chat.chat(_command())
        (card,) = _cards(first.chat)
        await sessions._restart(first)
        second = sessions._Process(["You said amber-seven."])
        await second.chat.chat(_answer(card, _choice(card, "findings.json")))
        assert second.models == [], "the answer restored a session"
        await second.chat.chat(_prompt(sessions.RECALL_PROMPT, 502))
        return second, mythic

    second, mythic = _run(monkeypatch, steps)
    assert len(mythic.uploads) == 1 and _chosen().active
    texts = sessions._texts(second.chat)
    assert not any("no longer active" in text or sessions.REFUSAL in text for text in texts), texts
    assert any("amber-seven" in text for text in sessions._human_texts(second.fake.inputs[-1]))


def test_a_restart_ends_the_open_uploads_request_and_uploads_nothing(monkeypatch, folder, real_sessions):
    _put(folder, "findings.json", REPORT)

    async def steps(mythic):
        first = sessions._Process([])
        await first.chat.chat(_command())
        await sessions._restart(first)
        second = sessions._Process([], open_requests=[sessions._open(501)])
        await sessions._onstart(second)
        return second, mythic

    second, mythic = _run(monkeypatch, steps)
    assert len(sessions._closings(second.chat)) == 1 and mythic.uploads == [] and _chosen() is None


def test_an_answer_to_another_kind_of_card_is_left_to_its_own_handler():
    request = _answer({"title": "t", "input_type": "approval", "choices": [], "data": {"sage_approval_context": {}}},
                      action="accept")
    assert uploads.card_binding_of(request) is None
    request.InputResponse = None
    assert uploads.card_binding_of(request) is None
