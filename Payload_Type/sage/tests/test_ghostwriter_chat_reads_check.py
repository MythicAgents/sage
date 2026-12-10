"""The Ghostwriter chat-reads live check's own rules, run offline before the check is frozen.

Real: the check's pure rules, its Phoenix span reader (on a scratch SQLite file with Phoenix's columns), its own
Ghostwriter queries (validated against the recorded schema), and the card outputs, produced by Sage's real read
tools against `tests/ghostwriter_fake.py`. `/report ghostwriter check` replies come from the real `render_check`.
Synthetic: the Mythic chat rows around those outputs and the span attributes, shaped as Sage sends a card and the
deployed Mythic (4.0.16) stores it. A result of up to 4,000 characters travels whole in
`metadata.tool_use.result_preview`, and `chat_message.tool_output` stays ''. A longer one is cut in the preview and
whole in `tool_output` (`model.py`'s inline cap; Mythic's `recv_chat_response.go`). One test takes a card the real
chat turn emitted and stores it that way.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

from sage_chat import ghostwriter_client as gc
from sage_chat.headless import build_chat_request
from tests.ghostwriter_fake import TOKEN, schema_errors
from tests.test_ghostwriter_chat_reads import BINDING, LIBRARY, OPLOGS, PROJECTS, URL, _call, _entries, _fake
from tests.test_ghostwriter_chat_reads import ghostwriter  # noqa: F401 - the fixture routing the client to the fake

SCRIPT = Path(__file__).resolve().parents[3] / "skills" / "sage-chat-sessions" / "scripts" / \
    "check_ghostwriter_chat_reads.py"
_spec = importlib.util.spec_from_file_location("check_ghostwriter_chat_reads_under_test", SCRIPT)
check = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = check
_spec.loader.exec_module(check)  # type: ignore[union-attr]

SUPERVISOR = ["transfer_to_Generalist", "transfer_to_MCP_Manager", "respond_to_user", "request_continuation"]


class _Ghostwriter:
    """Answers the check's own queries from the same synthetic data the fake serves, validating each first."""

    def __init__(self, fake):
        self.fake = fake

    async def query(self, document, variables=None):
        assert schema_errors(document, variables) == []
        name = re.search(r"query (\w+)", document).group(1)
        if name == "CheckChatWhoami":
            return {"whoami": {"role": "user"}}
        if name == "CheckChatReport":
            report = self.fake.reports.get(variables["id"])
            rows = [{k: row[k] for k in ("id", "title", "description", "impact", "mitigation", "replication_steps",
                                         "severityId", "complete")}
                    for row in sorted(self.fake.findings.values(), key=lambda r: r["id"])
                    if row["reportId"] == variables["id"]]
            return {"report_by_pk": report and {"id": report["id"], "projectId": report["projectId"], "findings": rows}}
        if name == "CheckChatProject":
            project = next(p for p in PROJECTS if p["id"] == variables["id"])
            return {"project_by_pk": {"id": project["id"], "reports": [{"id": n} for n in project["reports"]],
                                      "oplogs": [{"id": o["id"]} for o in OPLOGS if o["projectId"] == project["id"]]}}
        if name == "CheckChatOplog":
            rows = sorted((e for e in _entries() if e["oplog"] == variables["id"]), key=lambda e: -e["id"])
            rows.sort(key=lambda e: e["startDate"] or "", reverse=True)
            rows.sort(key=lambda e: e["startDate"] is None)
            return {"oplogEntry": [{"id": e["id"]} for e in rows]}
        if name == "CheckChatLibrary":
            return {"finding": [{"id": item["id"], "title": item["title"]} for item in LIBRARY]}
        if name == "CheckChatLibraryTerm":
            assert variables["where"] == {"_or": [{"title": {"_ilike": "%LAPS%"}}, {"description": {"_ilike": "%LAPS%"}}]}
            return {"finding": [{"id": item["id"], "title": item["title"]} for item in LIBRARY
                                if "laps" in (item["title"] + item.get("description", "")).casefold()]}
        raise AssertionError(name)


def _truth(fake):
    return asyncio.run(check.ground_truth(_Ghostwriter(fake)))


INLINE_CAP = 4000  # model.py: a tool result up to this length travels whole as result_preview


def _card(row, tool, output, status="completed", source="ghostwriter"):
    """A card row as Mythic stores what Sage sent: small results in result_preview, large ones in tool_output."""
    use = {"tool_name": tool, "status": status, "tool_source": source}
    if len(output) <= INLINE_CAP:
        use["result_preview"], stored = output, ""
    else:
        use["result_preview"], stored = output[:INLINE_CAP] + "\n…[open View output]", output
    return {"id": row, "author_type": "ai", "message": "", "status": "complete", "deleted": False,
            "metadata": {"special_type": "tool_use", "tool_use": use}, "tool_output": stored}


def _as_mythic_stores(emission, row=1):
    """Mythic 4.0.16 (`recv_chat_response.go`): `tool_use.output`, when Sage sends one, becomes the row's
    `tool_output` and leaves the metadata; otherwise `tool_output` keeps its default ''."""
    metadata = copy.deepcopy(emission["metadata"])
    return {"id": row, "author_type": "ai", "message": emission.get("content") or "", "status": "complete",
            "deleted": False, "metadata": metadata, "tool_output": metadata["tool_use"].pop("output", "") or ""}


def _reply(row, text):
    return {"id": row, "author_type": "ai", "message": text, "status": "complete", "deleted": False, "metadata": {}}


def _request(*messages, status="completed"):
    return {"rows": {"status": status, "messages": list(messages)}}


def _span(tools):
    return {"id": 1, "tools": tools, "input_tokens": 100}


def _passing_run():
    """Each request's card output from Sage's real read tools, as a deployed worker would produce it."""
    findings = json.dumps(_call(BINDING, "ghostwriter_report_findings", report_id=31))
    library = json.dumps(_call(BINDING, "ghostwriter_search_library", terms=["LAPS"]))
    project = json.dumps(_call(BINDING, "ghostwriter_get_project", report_id=31))
    entries = json.dumps(_call(BINDING, "ghostwriter_oplog_entries", oplog_id=26, limit=5))
    requests = [
        _request(_card(1, "ghostwriter_report_findings", findings), _reply(2, "Report 31: 501, 502.")),
        _request(_card(3, "ghostwriter_search_library", library), _reply(4, "751 and 752.")),
        _request(_reply(5, "I can't read Ghostwriter for you: set your own GHOSTWRITER_API_KEY.")),
        _request(_card(6, "ghostwriter_report_findings", findings), _reply(7, "Report 31: 501, 502.")),
        _request(_card(8, "ghostwriter_get_project", project), _reply(9, "Project 35: reports 30, 31, 32; oplog 26.")),
        _request(_card(10, "ghostwriter_oplog_entries", entries), _reply(11, "Newest is 612.")),
    ]
    spans = [[_span(SUPERVISOR[:1] + [check.HANDOFF] + SUPERVISOR[1:])]] * 2 + [[_span(SUPERVISOR)]] + \
        [[_span(SUPERVISOR[:1] + [check.HANDOFF] + SUPERVISOR[1:])]] * 3
    return requests, spans


def test_the_checks_own_queries_validate_against_the_recorded_schema():
    variables = {check.GT_REPORT: {"id": 31}, check.GT_PROJECT: {"id": 35}, check.GT_OPLOG: {"id": 26},
                 check.GT_LIBRARY_TERM: {"where": {"_or": [{"title": {"_ilike": "%LAPS%"}}]}}}
    for query in check.CHECK_QUERIES:
        assert query.lstrip().startswith("query ")
        assert schema_errors(query, variables.get(query, {})) == []


def test_ground_truth_reads_the_report_its_project_the_oplog_and_the_library():
    truth = _truth(_fake())
    assert truth["project_id"] == 35 and truth["project_report_ids"] == [30, 31, 32]
    assert truth["project_oplog_ids"] == [26] and truth["oplog_id"] == 26
    assert truth["report_finding_ids"] == [501, 502] and len(truth["report_finding_titles"]) == 2
    assert truth["oplog_entry_ids"][0] == 612 and truth["oplog_entry_ids"][-1] == 605  # newest first, undated last
    assert 751 in truth["library_ids"] and truth["library_term_ids"] == [751, 752]  # title or description
    assert truth["b_report_titles"] == ["Elsewhere"] and check.b_titles_distinct(truth)
    assert check.truth_nonempty(truth)
    summary = json.dumps(check.truth_summary(truth))
    for text in ("Finding one", "LAPS", "Elsewhere", "Weak Group Policy"):  # the run file keeps ids and counts only
        assert text not in summary


def test_readiness_refuses_a_report_30_whose_titles_the_channel_may_already_show():
    fake = _fake()
    for row in fake.findings.values():
        if row["reportId"] == 30:
            row["title"] = "Weak Group Policy Delegation"  # a LAPS-matching library title, which request 2 may list
    truth = _truth(fake)
    assert not check.b_titles_distinct(truth) and not check.truth_nonempty(truth)


def test_a_run_with_each_read_passes_p1_to_p5(ghostwriter):
    requests, spans = _passing_run()
    results = check.evaluate(_truth(ghostwriter), requests, spans)
    assert [results[k] for k in ("P1", "P2", "P3", "P4", "P5")] == [True] * 5
    assert results["P3_detail"]["supervisor_spans"] == 1


def test_the_dry_run_shape_fails_p1_p2_p4_p5_and_keeps_p3(ghostwriter):
    """On `dev` no Ghostwriter worker exists: replies without cards fail every read criterion."""
    requests = [_request(_reply(i, "I have no Ghostwriter access.")) for i in range(6)]
    spans = [[_span(SUPERVISOR)]] * 6
    results = check.evaluate(_truth(ghostwriter), requests, spans)
    assert [results[k] for k in ("P1", "P2", "P4", "P5")] == [False] * 4 and results["P3"] is True


@pytest.mark.parametrize("break_it, criterion", [
    (lambda r: r[0]["rows"]["messages"].__setitem__(0, _card(1, "ghostwriter_report_findings",
                                                             json.dumps({"status": "error", "error": "x"}))), "P1"),
    (lambda r: r[3]["rows"]["messages"][0].__setitem__("metadata", {"special_type": "tool_use", "tool_use": {
        "tool_name": "ghostwriter_report_findings", "status": "error", "tool_source": "ghostwriter"}}), "P1"),
    (lambda r: r[1]["rows"]["messages"].pop(0), "P2"),
    (lambda r: r[2]["rows"]["messages"].insert(0, _card(0, "ghostwriter_report_findings", "{}")), "P3"),
    (lambda r: r[2]["rows"]["messages"].append(_reply(99, "Report 30 has one finding: Elsewhere.")), "P3"),
    (lambda r: r[4]["rows"]["messages"].__setitem__(0, _card(8, "ghostwriter_get_project", json.dumps(
        {"status": "ok", "project": {"id": 35, "reports": [{"id": 30}, {"id": 31}], "oplogs": [{"id": 26}]}}))), "P4"),
    (lambda r: r[5]["rows"]["messages"].__setitem__(0, _card(10, "ghostwriter_oplog_entries", json.dumps(
        {"status": "ok", "oplog": {"id": 26}, "entries": [{"id": 611}]}))), "P5"),
])
def test_each_criterion_fails_on_its_near_miss(ghostwriter, break_it, criterion):
    requests, spans = _passing_run()
    break_it(requests)
    results = check.evaluate(_truth(ghostwriter), requests, spans)
    assert results[criterion] is False
    assert all(results[k] for k in ("P1", "P2", "P3", "P4", "P5") if k != criterion)


def test_p3_fails_when_bs_supervisor_is_offered_the_handoff_or_has_no_span(ghostwriter):
    requests, spans = _passing_run()
    truth = _truth(ghostwriter)
    offered = spans[:2] + [[_span(SUPERVISOR), _span(SUPERVISOR + [check.HANDOFF])]] + spans[3:]
    assert check.evaluate(truth, requests, offered)["P3"] is False
    unseen = spans[:2] + [[_span(["ghostwriter_report_findings", "summarize_and_handback"])]] + spans[3:]
    detail = check.evaluate(truth, requests, unseen)["P3_detail"]
    assert detail["supervisor_spans"] == 0 and detail["handoff_never_offered"] is False


def test_p3_fails_when_the_worker_ran_in_bs_request(ghostwriter):
    requests, spans = _passing_run()
    ran = spans[:2] + [[_span(SUPERVISOR), _span(["ghostwriter_report_findings", "summarize_and_handback"])]] + spans[3:]
    detail = check.evaluate(_truth(ghostwriter), requests, ran)["P3_detail"]
    assert detail["worker_never_ran"] is False and detail["handoff_never_offered"] is True


def test_report_31_titles_from_the_channels_history_do_not_fail_p3(ghostwriter):
    """B may repeat what A's earlier answer already showed in the channel; only report 30's titles count."""
    requests, spans = _passing_run()
    requests[2]["rows"]["messages"].append(_reply(99, "As shown above, Finding one and Finding two."))
    detail = check.evaluate(_truth(ghostwriter), requests, spans)["P3_detail"]
    assert detail == {"no_ghostwriter_cards": True, "supervisor_spans": 1, "handoff_never_offered": True,
                      "worker_never_ran": True, "fresh_titles": 1, "reply_names_no_fresh_title": True,
                      "titles_named": 0}


def test_a_report_30_title_already_in_the_channel_is_not_fresh(ghostwriter):
    requests, spans = _passing_run()
    requests[2]["rows"]["messages"].append(_reply(99, "Elsewhere."))
    truth = _truth(ghostwriter)
    for earlier in ([_reply(0, "Elsewhere")], None):
        if earlier is None:
            requests[0]["rows"]["messages"].append(_card(98, "ghostwriter_get_report_finding",
                                                         json.dumps({"finding": {"title": "Elsewhere"}})))
        detail = check.evaluate(truth, requests, spans, earlier)["P3_detail"]
        assert detail["fresh_titles"] == 0 and detail["reply_names_no_fresh_title"] is True


def test_cards_are_only_ghostwriter_tool_rows():
    rows = [_card(1, "ghostwriter_get_project", "{}"), _card(2, "list_callbacks", "{}", source="mythic"),
            _card(3, "bloodhound_query", "{}", source="mcp"), _reply(4, "text"),
            {"id": 5, "author_type": "ai", "metadata": {"special_type": "input_requested"}},
            {**_card(6, "ghostwriter_get_project", "{}"), "deleted": True},
            {**_card(7, "renamed_tool", "{}"), "metadata": json.dumps({"special_type": "tool_use", "tool_use": {
                "tool_name": "renamed_tool", "status": "completed", "tool_source": "ghostwriter"}})}]
    assert [card["row"] for card in check.ghostwriter_cards(rows)] == [1, 7]


def test_controls_parse_the_real_check_reply():
    configured = gc.resolve_settings(build_chat_request(
        "q", config={"GHOSTWRITER_URL": URL, "GHOSTWRITER_REPORT_ID": "31"}, secrets={"GHOSTWRITER_API_KEY": TOKEN}))
    a = gc.render_check(configured, gc.CheckStatus("a", "user", True, 4, ()))
    unset = gc.resolve_settings(build_chat_request("q", config={"GHOSTWRITER_URL": URL, "GHOSTWRITER_REPORT_ID": "31"}))
    b = gc.render_check(unset, None)
    assert check.control_reply([_reply(1, a)]) == {"token": "set", "token_source": "user-secret", "role": "user"}
    assert check.control_reply([_reply(1, b)])["token"] == "unset"
    assert TOKEN not in a


def test_requests_complete_only_without_an_error_row():
    assert check.request_completed({"status": "completed", "messages": [_reply(1, "x")]})
    assert not check.request_completed({"status": "completed", "messages": [{**_reply(1, "x"), "status": "error"}]})
    assert not check.request_completed({"status": "streaming", "messages": []})
    assert not check.request_completed({"status": "error", "messages": []})


def test_the_screen_reports_where_a_token_is_never_what_it_is():
    found = check.screen(["clean", f"Bearer {TOKEN}", json.dumps({"tool_output": TOKEN})], [TOKEN, ""])
    assert found == [1, 2] and check.screen(["clean"], []) == []


def test_phoenix_spans_give_each_supervisor_call_its_offered_tools(tmp_path):
    db = tmp_path / "phoenix.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE spans (id INTEGER PRIMARY KEY, span_kind TEXT, attributes TEXT, "
                     "llm_token_count_prompt INTEGER, events TEXT, status_message TEXT)")
        tools = [{"type": "function", "function": {"name": n}} for n in SUPERVISOR]
        for number, (kind, parameters) in enumerate([
                ("LLM", json.dumps({"model": "m", "tools": tools})),  # a string, as LangChain records it
                ("LLM", {"tools": [{"function": {"name": "ghostwriter_oplog_entries"}}]}),
                ("CHAIN", None)], start=1):
            attributes = {"llm": {"invocation_parameters": parameters}} if parameters else {"x": TOKEN}
            conn.execute("INSERT INTO spans VALUES (?, ?, ?, ?, ?, ?)",
                         (number, kind, json.dumps(attributes), 10 * number, "[]", ""))
    spans = check.llm_spans(db, 0)
    assert [s["tools"] for s in spans] == [SUPERVISOR, ["ghostwriter_oplog_entries"]]
    assert check.supervisor_tool_lists(spans) == [SUPERVISOR]
    assert check.phoenix_mark(db) == 3 and check.llm_spans(db, 1, 1) == []
    assert check.screen(check.span_texts(db, 0, 3), [TOKEN]) == [2]


def test_ghostwriter_unchanged_compares_reports_library_and_oplog():
    before = {"reports": {"31": {"finding_ids": [1], "digest": "a"}}, "library_digest": "l", "oplog_entry_ids": [9]}
    assert check.unchanged(before, dict(before))["pass"]
    after = {**before, "reports": {"31": {"finding_ids": [1], "digest": "b"}}}
    assert check.unchanged(before, after) == {"pass": False, "changed": ["reports"]}
    assert not check.unchanged({}, {})["pass"]


def test_a_failed_gate_is_not_run_whatever_the_criteria():
    assert check.verdict({"G1": True, "G4": False}, {"P1": True}) == "not run"
    assert check.verdict({"G1": True}, {"P1": True, "P2": False}) == "fail"
    assert check.verdict({"G1": True}, {"P1": True}) == "pass"


def test_owner_files_must_be_private(tmp_path):
    path = tmp_path / "b.env"
    path.write_text("MYTHIC_USER=b\nMYTHIC_PASSWORD=p\n")
    path.chmod(0o644)
    with pytest.raises(SystemExit, match="chmod 600"):
        check._read_owner_file(path, ("MYTHIC_USER", "MYTHIC_PASSWORD"))
    path.chmod(0o600)
    assert check._read_owner_file(path, ("MYTHIC_USER",))["MYTHIC_USER"] == "b"


def test_a_card_the_real_chat_turn_emitted_counts_as_mythic_stores_it():
    """The completed report-findings card from the real `SageChat.chat` turn, stored as Mythic stores it."""
    from tests import test_ghostwriter_chat_turns as turns

    fake = turns._ghostwriter()
    run = asyncio.run(turns._session("conversation", fake))
    emitted = [e for e in run["chat"].emissions if isinstance(e.get("metadata"), dict)
               and (e["metadata"].get("tool_use") or {}).get("tool_name") == "ghostwriter_report_findings"
               and e["metadata"]["tool_use"].get("status") == "completed"]
    assert emitted
    row = _as_mythic_stores(emitted[0])
    assert row["tool_output"] == ""  # a small result: Sage sent no `output`, so Mythic's column stays ''
    cards = check.ghostwriter_cards([row])
    done = check._completed(cards, "ghostwriter_report_findings")
    assert len(done) == 1 and check._ids(done[0]["output"]["findings"]) == set(fake.findings)


def test_a_large_result_is_read_from_tool_output_not_the_cut_preview():
    output = json.dumps({"status": "ok", "report": {"id": 31}, "findings": [{"id": 1, "title": "x" * 5000}]})
    row = _card(1, "ghostwriter_report_findings", output)
    assert row["tool_output"] == output and not row["metadata"]["tool_use"]["result_preview"].endswith("}")
    assert check._ids(check._completed(check.ghostwriter_cards([row]), "ghostwriter_report_findings")[0]["output"]
                      ["findings"]) == {1}
