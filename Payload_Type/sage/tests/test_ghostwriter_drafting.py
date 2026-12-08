"""The `/report ghostwriter` drafting run: one report finding per proven weakness, with redacted evidence, provenance
and code-owned identity, idempotent across runs.

Real: the ledger store and its admission, the weakness projection, the redactor and screen, the decision table (an
operation-memory database under tmp_path), the model admission, the Ghostwriter client and `MythicEvidence` with
MythicTools' own task-output reader. Stubbed: the Ghostwriter HTTP transport (`tests/ghostwriter_fake.py`) and
Mythic's GraphQL calls (`mythic.execute_custom_query`, `mythic.get_all_task_output_by_id`).

Inputs: the 2026-12-05 ledger (`fixtures/ghostwriter_weakness_ledgers.json`) and that run's recorded task output for
tasks 16, 31, 39, 47 and 53 with its credential store (`fixtures/ghostwriter_proof_outputs.json`; every secret there
is a same-shape synthetic value). SYNTHETIC, labelled: the library entries, the model's responses, task metadata
(operator, time), the callback row, and the wrapped store value in the screen test.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import re

import pytest
from langchain_core.messages import AIMessage

from ai.langgraph import mythic_tools, secret_redaction
from ai.langgraph import weakness_projection as wp
from sage_chat import ghostwriter_drafts as gd
from sage_chat.ghostwriter_client import GhostwriterClient
from sage_chat.operation_memory import OperationMemoryStore
from tests.ghostwriter_fake import TOKEN, FakeGhostwriter
from tests.test_secret_redaction import FIXTURE as OUTPUTS
from tests.test_weakness_projection import DEC04, DEC05, LEDGERS, _seeded

OPERATION, LIFETIME, REPORT = 1, "6f1c2a52-8d4e-4b6e-9a51-0c2f3b7d9e10", 2
KNOWN = tuple(entry["credential_text"] for entry in OUTPUTS["credential_store"])
OUTPUT = {int(row["task_id"]): row["text"] for row in OUTPUTS["rows"] if row["part"] == "output"}
LIBRARY = [  # SYNTHETIC library entries, shaped like a team's findings library
    {"id": 11, "title": "Overly Permissive GPO ACL", "description": "<p>Library GPO description.</p>",
     "impact": "<p>Library GPO impact.</p>", "mitigation": "<p>Library GPO mitigation.</p>",
     "findingGuidance": "<p>Library guidance.</p>", "tags": ["ad"]},
    {"id": 14, "title": "Weak Group Policy Delegation", "description": "<p>Other.</p>"},
    {"id": 21, "title": "LAPS Password Readable by Non-Administrators", "description": "<p>Library LAPS.</p>"},
]
WRITTEN = {"description": "The managed local administrator password of a server is readable by a regular account.",
           "impact": "Anyone holding that account can log on to the server as its local administrator.",
           "mitigation": "Limit read access to the password attribute to the server's administrators.",
           "replication_steps": "List who can read the password attribute on the server's computer object."}
GPO_COMPUTERS = ("gpo-affects-computer:wallpaper-policy:dc02:child.lab.local",
                 "gpo-affects-computer:wallpaper-policy:ws02:child.lab.local",
                 "gpo-affects-dc:wallpaper-policy:dc02:child.lab.local")


class Mythic:
    """Stub for Mythic's GraphQL calls; answers only for operation 1."""

    def __init__(self, label: str, *, credentials_fail: bool = False, extra_output: dict | None = None):
        self.task_ids = {int(hop["task_id"]) for hop in LEDGERS[label]["hops"] if str(hop["task_id"]).isdigit()}
        self.outputs = {**OUTPUT, **(extra_output or {})}
        self.credentials_fail = credentials_fail
        self.known = KNOWN
        self.queries: list[tuple[str, dict]] = []

    async def execute_custom_query(self, client, query, variables=None):
        self.queries.append((query, dict(variables or {})))
        assert (variables or {}).get("op") == OPERATION
        if "SageGhostwriterTasks" in query:
            return {"task": [{"display_id": n, "command_name": "execute_pe" if n in (16, 31) else "powerpick",
                              "timestamp": f"2026-12-05T09:{n:02d}:00", "callback": {"display_id": 2},
                              "operator": {"username": "consultant"}}
                             for n in variables["ids"] if n in self.task_ids]}
        if "SageGhostwriterCredentials" in query:
            if self.credentials_fail:
                raise RuntimeError("Mythic GraphQL error")
            return {"credential": [{"credential_text": value} for value in self.known]}
        if "SageGhostwriterCallbacks" in query:
            return {"callback": [{"display_id": 2, "user": "analyst", "domain": "CHILD"}]}
        raise AssertionError(f"unexpected Mythic query {query[:60]}")

    async def get_all_task_output_by_id(self, mythic, task_display_id, custom_return_attributes=None):
        text = self.outputs.get(int(task_display_id))
        if text is None:
            return []
        return [{"id": 1, "timestamp": "", "task": {"operation_id": OPERATION, "display_id": task_display_id},
                 "response_text": base64.b64encode(text.encode()).decode()}]


class Model:
    """SYNTHETIC scripted model: answers by weakness class; records every prompt it was sent."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.calls: list[list] = []

    async def __call__(self, messages):
        self.calls.append(messages)
        payload = json.loads(messages[1].content)
        items = [{"weakness": item["weakness"], **self.answers[item["class"]]} for item in payload["weaknesses"]
                 if item["class"] in self.answers]
        return AIMessage(content=json.dumps({"weaknesses": items}))


PICK_GPO_WRITE_LAPS = {"GPO writable by a non-admin principal": {"library_id": 11, "text": None},
                       "LAPS password readable by a non-admin account": {"library_id": None, "text": WRITTEN}}


class World:
    def __init__(self, monkeypatch, tmp_path, *, label=DEC05, mythic: Mythic | None = None, store_name="memory.db"):
        self.monkeypatch, self.tmp_path, self.label = monkeypatch, tmp_path, label
        self.ghostwriter = FakeGhostwriter(library=LIBRARY)
        self.client = GhostwriterClient("https://ghostwriter.example.test", TOKEN,
                                        transport=self.ghostwriter.transport())
        self.mythic = mythic or Mythic(label)
        self.store_path = tmp_path / store_name
        monkeypatch.setattr(mythic_tools.mythic, "execute_custom_query", self.mythic.execute_custom_query)
        monkeypatch.setattr(mythic_tools.mythic, "get_all_task_output_by_id", self.mythic.get_all_task_output_by_id)

    def run(self, model, *, store_path=None, **seed) -> gd.RunReport:
        tools, binding = _seeded(self.label, **seed)
        evidence = gd.MythicEvidence(tools, OPERATION)

        async def go():
            view = tools._ledger_view()
            identities = await evidence.callback_identities(
                {str(hop.evidence.get("callback_id") or "") for hop in view.hops if isinstance(hop.evidence, dict)})
            projection = wp.project(view.hops, view.graph_facts, binding.engagement_key,
                                    callback_identities=identities)
            # One store per run on the same file: each asyncio.run is a new loop, as each Sage process would be.
            store = OperationMemoryStore(store_path or self.store_path)
            try:
                table = gd.DraftTable(store, OPERATION, LIFETIME, REPORT)
                return await gd.draft_findings(projection, client=self.client, table=table, evidence=evidence,
                                               invoke_model=model, report_id=REPORT)
            finally:
                await store.close()

        return asyncio.run(go())

    def drafts(self) -> dict[str, dict]:
        out = {}
        for number, row in self.ghostwriter.findings.items():
            for tag in self.ghostwriter.tags.get(number, []):
                if tag.startswith(gd.TAG_PREFIX) and row["reportId"] == REPORT:
                    assert tag[len(gd.TAG_PREFIX):] not in out, "two findings for one weakness"
                    out[tag[len(gd.TAG_PREFIX):]] = row
        return out


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def _writes(fake: FakeGhostwriter) -> list[str]:
    return [request["operationName"] for request in fake.requests
            if request["operationName"] in {"SageAttach", "SageInsert", "SageUpdate", "SageSetTags"}]


CLIENT_FIELDS = ("title", "description", "impact", "mitigation", "replication_steps", "affectedEntities")


# --- run 1 ---------------------------------------------------------------------------------------------------------

def test_one_draft_per_weakness_with_entities_and_impact_chain(world):
    report = world.run(Model(PICK_GPO_WRITE_LAPS))
    drafts = world.drafts()

    assert [(outcome.key, outcome.result) for outcome in report.outcomes] == [
        ("gpo-acl", "created"), ("laps-read", "created")]
    assert set(drafts) == {"gpo-acl", "laps-read"} and len(world.ghostwriter.findings) == 2
    gpo, laps = drafts["gpo-acl"], drafts["laps-read"]
    assert all(draft["complete"] is False for draft in drafts.values())
    for name in ("wallpaper-policy", "child.lab.local", "dc02.child.lab.local", "ws02.child.lab.local",
                 "CHILD\\analyst"):
        assert name in gpo["affectedEntities"]
    assert gpo["affectedEntities"].count("dc02.child.lab.local") == 1  # named by both affects facts, listed once
    assert all(len(block) <= gd.EXCERPT_CHARS + 20 and "[R\n" not in block and not block.endswith("[R")
               for draft in (gpo, laps) for block in re.findall(r"<pre>(.*?)</pre>", draft["impact"], re.S))
    assert dict((o.key, o.detail) for o in report.outcomes)["gpo-acl"].startswith("library entry 11 attached; added")
    assert "alice@lab.local" in laps["affectedEntities"] and "fsrv01.foreign.test" in laps["affectedEntities"]
    # P4: the chains reach the domains they reached.
    assert "Domain Admin in child.lab.local" in gpo["impact"] and "Domain Admin in lab.local" in gpo["impact"]
    assert "local admin on fsrv01" in laps["impact"] and "Domain Admin in foreign.test" in laps["impact"]
    # The library pick is attached with its own text kept; the written draft is blank with the model's text.
    assert gpo["title"] == "Overly Permissive GPO ACL" and gpo["description"].startswith("<p>Library GPO description.")
    assert gpo["mitigation"] == "<p>Library GPO mitigation.</p>" and "ad" in world.ghostwriter.tags[gpo["id"]]
    assert laps["addedAsBlank"] is True and laps["title"] == gd.CLASS_TITLES["laps-read"]
    assert laps["severityId"] == 4 and laps["findingTypeId"] == 1
    assert WRITTEN["mitigation"] in laps["mitigation"] and WRITTEN["description"] in laps["description"]
    assert "Directory data collected during the assessment shows that alice@lab.local" in laps["description"]


def test_the_model_sees_no_output_task_or_secret(world):
    model = Model(PICK_GPO_WRITE_LAPS)
    world.run(model)

    (system, user), = model.calls
    sent = system.content + user.content
    assert not any(secret_redaction._squeezed(value) in secret_redaction._squeezed(sent) for value in KNOWN)
    assert "lsadump" not in sent.casefold() and "mythic" not in user.content.casefold()
    assert not re.search(r"\btask\b", user.content.casefold())


def test_no_field_carries_a_secret_and_a_redacted_excerpt_is_quoted(world):
    world.run(Model(PICK_GPO_WRITE_LAPS))
    drafts = world.drafts()

    for draft in drafts.values():
        for name, value in draft.items():
            if isinstance(value, str):
                assert secret_redaction.screen(value, known_values=KNOWN) == (), name
    quoted = [task for task, text in OUTPUT.items() if any(value in text for value in KNOWN)]
    assert quoted, "the recorded outputs hold store values"
    assert "<pre>" in drafts["laps-read"]["impact"] and secret_redaction.REDACTED in drafts["laps-read"]["impact"]
    assert "ms-mcs-admpwd" in drafts["laps-read"]["impact"].casefold()  # task 39's line, value redacted


def test_provenance_names_every_proving_task_and_client_fields_never_do(world):
    report = world.run(Model(PICK_GPO_WRITE_LAPS))
    drafts = world.drafts()
    ledger = {hop["number"]: hop for hop in LEDGERS[DEC05]["hops"]}

    for key, numbers in (("gpo-acl", [2, 4, 5, 6, 7, 8, 10, 11]), ("laps-read", [12, 13, 14, 15, 16])):
        guidance = drafts[key]["findingGuidance"]
        for number in numbers:
            assert f"sage-proof:row-{number} " in guidance
            assert f"Mythic task {ledger[number]['task_id']} (callback 2, command" in guidance
        assert "operator consultant" in guidance and "BloodHound fact" in guidance
        assert not any("mythic task" in drafts[key][name].casefold() for name in CLIENT_FIELDS)
    assert drafts["gpo-acl"]["findingGuidance"].startswith("<p>Library guidance.</p>")
    assert report.undrafted == ()


# --- identity and idempotence ----------------------------------------------------------------------------------------

def test_a_second_run_changes_nothing_and_asks_no_model(world):
    world.run(Model(PICK_GPO_WRITE_LAPS))
    before = copy.deepcopy(world.ghostwriter.findings)
    writes = len(_writes(world.ghostwriter))
    model = Model(PICK_GPO_WRITE_LAPS)
    report = world.run(model)

    assert [outcome.result for outcome in report.outcomes] == ["unchanged", "unchanged"]
    assert world.ghostwriter.findings == before and len(_writes(world.ghostwriter)) == writes
    assert model.calls == []


def test_a_further_proof_adds_entities_and_evidence_and_keeps_the_consultant_edit(world):
    world.run(Model(PICK_GPO_WRITE_LAPS), drop_facts=GPO_COMPUTERS, unproven=(15, 16))
    first = {key: dict(row) for key, row in world.drafts().items()}
    assert "dc02" not in first["gpo-acl"]["affectedEntities"]
    assert "Domain Admin in foreign.test" not in first["laps-read"]["impact"]
    edited = "<p>Consultant rewrote this.</p>"
    world.ghostwriter.consultant_edit(first["laps-read"]["id"], description=edited)
    world.ghostwriter.consultant_edit(first["gpo-acl"]["id"], title="Consultant title")
    report = world.run(Model({}))
    after = world.drafts()

    assert [outcome.result for outcome in report.outcomes] == ["updated", "updated"]
    assert {key: row["id"] for key, row in after.items()} == {key: row["id"] for key, row in first.items()}
    assert len(world.ghostwriter.findings) == 2
    gpo, laps = after["gpo-acl"], after["laps-read"]
    assert "dc02.child.lab.local" in gpo["affectedEntities"] and gpo["title"] == "Consultant title"
    assert gpo["description"].startswith(first["gpo-acl"]["description"]) and "Also affected:" in gpo["description"]
    assert laps["description"] == edited
    assert laps["impact"].startswith(first["laps-read"]["impact"]) and "Further impact" in laps["impact"]
    assert "Domain Admin in foreign.test" in laps["impact"]
    assert "sage-proof:row-16 " in laps["findingGuidance"]
    for key in ("title", "mitigation", "replication_steps"):
        assert laps[key] == first["laps-read"][key]


def test_a_deleted_finding_is_not_recreated(world):
    world.run(Model(PICK_GPO_WRITE_LAPS))
    gpo_id = world.drafts()["gpo-acl"]["id"]
    world.ghostwriter.consultant_delete(gpo_id)
    for _ in range(2):
        report = world.run(Model(PICK_GPO_WRITE_LAPS))
        assert [(outcome.key, outcome.result) for outcome in report.outcomes] == [
            ("gpo-acl", "deleted"), ("laps-read", "unchanged")]
    assert set(world.drafts()) == {"laps-read"}
    assert "does not recreate" in gd.render_reply(report, report_id=REPORT)


def test_a_finding_moved_to_another_report_is_treated_as_deleted(world):
    world.run(Model(PICK_GPO_WRITE_LAPS), unproven=(15, 16))
    laps_id = world.drafts()["laps-read"]["id"]
    world.ghostwriter.consultant_edit(laps_id, reportId=1)
    moved = copy.deepcopy(world.ghostwriter.findings[laps_id])
    report = world.run(Model(PICK_GPO_WRITE_LAPS))

    assert dict((outcome.key, outcome.result) for outcome in report.outcomes)["laps-read"] == "deleted"
    assert world.ghostwriter.findings[laps_id] == moved and "laps-read" not in world.drafts()


def test_a_run_that_stopped_before_tagging_is_finished_not_duplicated(world):
    world.ghostwriter.fail_operation = "SageSetTags"
    report = world.run(Model(PICK_GPO_WRITE_LAPS))
    assert [outcome.result for outcome in report.outcomes] == ["failed", "failed"]
    assert len(world.ghostwriter.findings) == 2 and world.drafts() == {}
    world.ghostwriter.fail_operation = ""
    report = world.run(Model(PICK_GPO_WRITE_LAPS))

    assert len(world.ghostwriter.findings) == 2 and set(world.drafts()) == {"gpo-acl", "laps-read"}
    assert "Domain Admin in foreign.test" in world.drafts()["laps-read"]["impact"]


def test_a_tagged_finding_without_a_table_row_is_adopted_not_duplicated(world, tmp_path):
    world.run(Model(PICK_GPO_WRITE_LAPS))
    before = copy.deepcopy(world.ghostwriter.findings)
    model = Model(PICK_GPO_WRITE_LAPS)
    report = world.run(model, store_path=tmp_path / "other.db")  # the table row is lost

    assert [outcome.result for outcome in report.outcomes] == ["unchanged", "unchanged"]
    assert world.ghostwriter.findings == before and model.calls == []


def test_a_tag_in_another_report_is_not_adopted(world):
    other = asyncio.run(world.client.insert_report_finding(1, {"title": "other report"}))
    asyncio.run(world.client.set_tags(other, [gd.TAG_PREFIX + "gpo-acl"]))
    world.run(Model(PICK_GPO_WRITE_LAPS))

    assert world.drafts()["gpo-acl"]["id"] != other
    assert world.ghostwriter.findings[other]["title"] == "other report"


# --- fail closed ------------------------------------------------------------------------------------------------------

def test_the_screen_withholds_an_excerpt_the_redactor_missed(monkeypatch, tmp_path):
    """SYNTHETIC: task 41's output carries a store value wrapped across two lines; nothing else changes."""
    value = "CorrectHorse&Battery-Staple-2024"
    mythic = Mythic(DEC05, extra_output={41: f"logon ok\n  Credential : {value[:14]}\n               {value[14:]}\n"})
    mythic.known = KNOWN + (value,)
    world = World(monkeypatch, tmp_path, mythic=mythic)
    report = world.run(Model(PICK_GPO_WRITE_LAPS))
    laps = world.drafts()["laps-read"]

    assert report.withheld == 1 and "1 evidence item withheld" in gd.render_reply(report, report_id=REPORT)
    assert secret_redaction.screen(laps["impact"], known_values=mythic.known) == ()
    assert "logon ok" not in laps["impact"] and "local admin on fsrv01" in laps["impact"]
    assert "ms-mcs-admpwd" in laps["impact"].casefold()  # only the offending excerpt is dropped


def test_text_sage_did_not_write_that_fails_the_screen_is_not_sent_back(monkeypatch, tmp_path):
    """SYNTHETIC: a library entry whose description quotes a hash-shaped value. Sage attaches it (Ghostwriter copies
    it), but never sends that field back with its evidence added."""
    world = World(monkeypatch, tmp_path)
    world.ghostwriter.library[11]["description"] = "<p>Example: 8846f7eaee8fb117ad06bdd830b7586c</p>"
    report = world.run(Model(PICK_GPO_WRITE_LAPS))
    gpo_id = world.drafts()["gpo-acl"]["id"]

    assert report.withheld == 1
    assert not any("description" in request["variables"]["set"] for request in world.ghostwriter.sent("SageUpdate")
                   if request["variables"]["id"] == gpo_id)
    assert "Domain Admin in lab.local" in world.drafts()["gpo-acl"]["impact"]


def test_an_unreadable_credential_store_quotes_no_output(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, mythic=Mythic(DEC05, credentials_fail=True))
    report = world.run(Model(PICK_GPO_WRITE_LAPS))

    assert not any("<pre>" in draft["impact"] for draft in world.drafts().values())
    assert "could not be read" in gd.render_reply(report, report_id=REPORT)


def test_a_rejected_answer_drafts_nothing_for_that_weakness_and_is_asked_again(world):
    bad = {**PICK_GPO_WRITE_LAPS, "GPO writable by a non-admin principal": {"library_id": 21, "text": None}}
    report = world.run(Model(bad))
    assert [(outcome.key, outcome.result) for outcome in report.outcomes] == [
        ("gpo-acl", "rejected"), ("laps-read", "created")]
    assert set(world.drafts()) == {"laps-read"}

    model = Model(PICK_GPO_WRITE_LAPS)
    world.run(model)
    assert [item["class"] for item in json.loads(model.calls[0][1].content)["weaknesses"]] == [
        "GPO writable by a non-admin principal"]
    assert set(world.drafts()) == {"gpo-acl", "laps-read"}


def test_the_library_is_never_written(world):
    library = copy.deepcopy(world.ghostwriter.library)
    world.run(Model(PICK_GPO_WRITE_LAPS), drop_facts=GPO_COMPUTERS)
    world.run(Model(PICK_GPO_WRITE_LAPS))

    assert world.ghostwriter.library == library
    assert not any(re.search(r"\b(insert|update|delete)_finding", request["query"])
                   for request in world.ghostwriter.requests)
    assert all(request["variables"].get("model") == "report_finding_link"
               for request in world.ghostwriter.sent("SageSetTags"))


def test_the_reply_lists_proofs_outside_the_drafted_classes(monkeypatch, tmp_path):
    world = World(monkeypatch, tmp_path, label=DEC04)
    report = world.run(Model(PICK_GPO_WRITE_LAPS))
    reply = gd.render_reply(report, report_id=REPORT)

    assert [row.number for row in report.undrafted] == [10, 16]
    assert "Proved, not drafted" in reply and "- row 10:" in reply and "- row 16:" in reply
    assert TOKEN not in reply


def test_every_mythic_read_is_filtered_to_the_operation(world):
    world.run(Model(PICK_GPO_WRITE_LAPS))

    assert world.mythic.queries and all(variables["op"] == OPERATION for _, variables in world.mythic.queries)


def test_excerpts_are_bounded_in_whole_lines():
    """SYNTHETIC output: 60 lines of 99 characters, each ending in a hash-shaped value the redactor replaces."""
    output = "\n".join(f"line {n:02d} " + "x" * 50 + " NTLM: " + f"{n:032x}" for n in range(60))
    block = gd._excerpt(output, ())
    body = block[len("<pre>"):-len("</pre>")]
    lines = body.split("\n")

    assert len(body) <= gd.EXCERPT_CHARS + len("\n[…]") and len(lines) <= gd.EXCERPT_LINES + 1
    assert lines[-1] == "[…]" and all(line.endswith(secret_redaction.REDACTED) for line in lines[:-1])
