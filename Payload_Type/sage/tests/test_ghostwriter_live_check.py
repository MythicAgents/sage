"""The `/report ghostwriter` live check's own rules, read offline against what the real drafting run writes.

`skills/sage-chat-sessions/scripts/check_ghostwriter_drafts.py` decides the line's live verdict. Its pure parts (the
reply parser, G4, P1-P8, the verdict) run here on report findings the production drafting run created through the
real projection, redactor, screen, decision table and Ghostwriter client, with only the Ghostwriter transport and
Mythic's GraphQL stubbed (the drafting tests' world). `ghostwriter_container_probe.summarize` supplies the projection
summary, as it does in the container. Each rule is also shown failing on a constructed defect, labelled SYNTHETIC.

The fixture ledger is the 2026-12-05 run with anonymised names, so P4 runs with that run's impact names in place of
the plan's GOAD names, passed as the checker's --impact-terms would (the same chain shape: two domains for the GPO
class, a host and a foreign domain for LAPS).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from ai.langgraph import secret_redaction
from ai.langgraph import weakness_projection as wp
from sage_chat import ghostwriter_drafts as gd
from tests.ghostwriter_fake import SCHEMA_PATH, schema_errors
from tests.test_ghostwriter_drafting import KNOWN, OUTPUT, PICK_GPO_WRITE_LAPS, REPORT, WRITTEN, Model, World
from tests.test_weakness_projection import DEC05, _seeded

SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "sage-chat-sessions" / "scripts"


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / file)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check = _load("check_ghostwriter_drafts_under_test", "check_ghostwriter_drafts.py")
probe = _load("ghostwriter_container_probe_under_test", "ghostwriter_container_probe.py")

FIXTURE_TERMS = {"gpo-acl": ["Domain Admin in child.lab.local", "Domain Admin in lab.local"],
                 "laps-read": ["local admin on fsrv01", "Domain Admin in foreign.test"]}
EXPECT = {"gpo-acl": [11], "laps-read": []}  # SYNTHETIC accepted sets: the GPO entry, and none fits LAPS
RAW = {str(task): text for task, text in OUTPUT.items()}


def _projection() -> dict:
    tools, binding = _seeded(DEC05)
    view = tools._ledger_view()
    return probe.summarize(wp.project(view.hops, view.graph_facts, binding.engagement_key,
                                      callback_identities={"2": "CHILD\\analyst"}))


def _snapshot(world: World) -> dict:
    return {number: {**copy.deepcopy(row), "tags": list(world.ghostwriter.tags.get(number, []))}
            for number, row in world.ghostwriter.findings.items() if row["reportId"] == REPORT}


def _negative(library_id=None, text=None) -> dict:
    """SYNTHETIC negative-control answer, shaped as the container helper returns it."""
    text = dict(WRITTEN) if text is None else text
    raw = {"weaknesses": [{"weakness": alias, "library_id": library_id, "text": text} for alias in ("W1", "W2")]}
    return {"ok": True, "model": {"raw": json.dumps(raw), "decisions": {
        key: {"library_id": library_id, "text": library_id is None} for key in check.CLASSES}}}


class Run:
    """One live-check sequence on the drafting world: run 1, a consultant edit, run 2."""

    def __init__(self, monkeypatch, tmp_path, answers=PICK_GPO_WRITE_LAPS):
        self.world = World(monkeypatch, tmp_path)
        self.projection = _projection()
        self.library = {number: check.library_hash(entry) for number, entry in self.world.ghostwriter.library.items()}
        self.titles = {number: entry["title"] for number, entry in self.world.ghostwriter.library.items()}
        self.before = _snapshot(self.world)
        self.reply1 = gd.render_reply(self.world.run(Model(answers)), report_id=REPORT)
        self.run1 = _snapshot(self.world)
        laps = check.sage_findings(self.run1)["laps-read"][0]
        self.world.ghostwriter.consultant_edit(
            laps, description=self.run1[laps]["description"] + check.CONSULTANT_EDIT)
        self.edited = _snapshot(self.world)
        self.reply2 = gd.render_reply(self.world.run(Model(answers)), report_id=REPORT)
        self.run2 = _snapshot(self.world)

    def evaluate(self, **overrides) -> dict:
        arguments = dict(before=self.before, run1=self.run1, edited=self.edited, run2=self.run2,
                         library_before=self.library, library_after=dict(self.library), projection=self.projection,
                         reply1=self.reply1, library_titles=self.titles, expectations=EXPECT,
                         negative=_negative(), known=KNOWN, raw_outputs=RAW, impact_terms=FIXTURE_TERMS)
        arguments.update(overrides)
        return check.evaluate(**arguments)


@pytest.fixture
def run(monkeypatch, tmp_path):
    return Run(monkeypatch, tmp_path)


def test_every_rule_passes_on_what_the_real_drafting_run_writes(run):
    results = run.evaluate()

    assert {name: item["pass"] for name, item in results.items()} == {f"P{n}": True for n in range(1, 9)}
    assert check.verdict({"G1": {"pass": True}}, results) == "pass"
    assert results["P2"]["classes"]["gpo-acl"]["picked"] == 11
    assert results["P5"]["redacted_quote"] is True
    assert check.model_call_returned(run.reply1, run.run1)


def test_the_projection_summary_names_rows_chains_entities_and_cited_tasks():
    summary = _projection()

    assert sorted(summary["weaknesses"]) == ["gpo-acl", "laps-read"]
    for item in summary["weaknesses"].values():
        assert item["rows"] and item["chain"] and item["entities"] and item["task_ids"]
        assert all(task.isdigit() for task in item["task_ids"])
    assert "CHILD\\analyst" in summary["weaknesses"]["gpo-acl"]["entities"]


def test_the_reply_parser_reads_sages_outcome_table(run):
    rows = check.reply_rows(run.reply1)

    assert [row["result"] for row in rows.values()] == ["drafted", "drafted"]
    laps = check.sage_findings(run.run1)["laps-read"][0]
    assert check.picked_library_id(run.reply1, laps) is None
    assert check.picked_library_id(run.reply1, check.sage_findings(run.run1)["gpo-acl"][0]) == 11


# --- G4 and the verdict ----------------------------------------------------------------------------------------------

def test_g4_needs_positive_evidence_that_the_model_answered(run):
    assert check.model_call_returned(run.reply1, run.run1)
    # A model answer that admission rejected still proves the call returned.
    rejected = gd.render_reply(gd.RunReport(outcomes=[gd.Outcome("gpo-acl", "rejected", detail="x")]), report_id=2)
    assert check.model_call_returned(rejected, {})
    # SYNTHETIC: every row failed, as a failed library read or a failed model call both end; nothing proves an answer.
    failed = gd.render_reply(gd.RunReport(outcomes=[gd.Outcome(key, "failed", detail="Ghostwriter: HTTP 502")
                                                    for key in check.CLASSES]), report_id=2)
    assert not check.model_call_returned(failed, {})
    assert not check.model_call_returned("", {})


def test_a_failed_gate_makes_the_attempt_not_run_whatever_the_rules_say(run):
    results = run.evaluate()
    assert check.verdict({"G1": {"pass": True}, "G4": {"pass": False}}, results) == "not run"
    failing = dict(results, P3={"pass": False})
    assert check.verdict({"G1": {"pass": True}}, failing) == "fail"


# --- each rule fails on its defect (SYNTHETIC mutations of the real run's findings) -----------------------------------

def test_p1_fails_on_a_second_tagged_finding_a_complete_one_or_a_missing_entity(run):
    gpo = check.sage_findings(run.run1)["gpo-acl"][0]
    duplicated = {**run.run1, 999: dict(run.run1[gpo])}
    assert not check.p1(duplicated, run.projection)["pass"]
    complete = copy.deepcopy(run.run1)
    complete[gpo]["complete"] = True
    assert not check.p1(complete, run.projection)["pass"]
    stripped = copy.deepcopy(run.run1)
    stripped[gpo]["affectedEntities"] = stripped[gpo]["affectedEntities"].replace("CHILD\\analyst", "")
    assert check.p1(stripped, run.projection)["entities_listed"] == {"gpo-acl": False, "laps-read": True}
    assert not run.evaluate(run1=stripped)["P1"]["pass"]


def test_p2_fails_when_the_pick_is_outside_the_accepted_set_or_a_written_draft_lacks_text(run):
    assert not run.evaluate(expectations={"gpo-acl": [14], "laps-read": []})["P2"]["pass"]
    # An empty accepted set wants a blank draft with all four text fields; the LAPS draft is one.
    assert run.evaluate(expectations={"gpo-acl": [11], "laps-read": []})["P2"]["pass"]
    thin = copy.deepcopy(run.run1)
    thin[check.sage_findings(thin)["laps-read"][0]]["replication_steps"] = "<p> </p>"
    assert not run.evaluate(run1=thin, expectations={"gpo-acl": [11], "laps-read": []})["P2"]["pass"]
    # A library attach whose title is not the library entry's is not that entry.
    retitled = copy.deepcopy(run.run1)
    retitled[check.sage_findings(retitled)["gpo-acl"][0]]["title"] = "Something else"
    assert not run.evaluate(run1=retitled)["P2"]["pass"]


def test_p3_fails_on_a_library_pick_or_text_carrying_a_store_value(run):
    assert not run.evaluate(negative=_negative(library_id=14))["P3"]["pass"]
    leaky = dict(WRITTEN, impact=WRITTEN["impact"] + " " + KNOWN[0])
    assert not run.evaluate(negative=_negative(text=leaky))["P3"]["pass"]
    assert not run.evaluate(negative={"ok": True, "model": {"raw": "{}", "decisions": {}}})["P3"]["pass"]


def test_p4_fails_when_an_impact_misses_a_domain_its_chain_reached(run):
    cut = copy.deepcopy(run.run2)
    laps = check.sage_findings(cut)["laps-read"][0]
    cut[laps]["impact"] = cut[laps]["impact"].replace("foreign.test", "elsewhere")
    result = run.evaluate(run2=cut)["P4"]
    assert not result["pass"] and result["terms"]["laps-read"]["Domain Admin in foreign.test"] is False


@pytest.mark.parametrize("plant", [
    lambda value: value,                                       # verbatim
    lambda value: value[:4] + "\n " + value[4:],               # split by whitespace
    lambda value: value.replace("a", "&#97;"),                 # HTML-escaped
])
def test_p5_fails_on_a_store_value_in_any_field_in_any_form(run, plant, monkeypatch):
    # The checker's own known-value check catches each form with the screen under test stubbed blind.
    monkeypatch.setattr(check.secret_redaction, "screen", lambda *args, **kwargs: ())
    value = next(item for item in KNOWN if len(item) >= 8 and "a" in item)
    dirty = copy.deepcopy(run.run2)
    gpo = check.sage_findings(dirty)["gpo-acl"][0]
    dirty[gpo]["mitigation"] += f"<p>{plant(value)}</p>"
    result = run.evaluate(run2=dirty)["P5"]
    assert not result["pass"] and result["fields_failing"] == ["gpo-acl:mitigation"]


def test_p5_catches_secret_shapes_by_its_own_patterns_not_only_the_redactors(run, monkeypatch):
    # SYNTHETIC: a bare NT-hash-shaped word that is not in the store; the screen under test is stubbed blind.
    monkeypatch.setattr(check.secret_redaction, "screen", lambda *args, **kwargs: ())
    dirty = copy.deepcopy(run.run1)
    laps = check.sage_findings(dirty)["laps-read"][0]
    dirty[laps]["references"] = "<p>" + "0123456789abcdef" * 2 + "</p>"
    assert run.evaluate(run1=dirty)["P5"]["fields_failing"] == ["laps-read:references"]


def test_p5_needs_a_redacted_quote_from_a_task_that_held_a_store_value(run):
    bare = copy.deepcopy(run.run2)
    for number in bare:
        bare[number]["impact"] = bare[number]["impact"].split("<pre>")[0]
    result = run.evaluate(run2=bare)["P5"]
    assert not result["pass"] and result["redacted_quote"] is False and not result["fields_failing"]
    # The quote must trace to a secret-bearing task: with no store values known, none does.
    assert run.evaluate(known=())["P5"]["redacted_quote"] is False


def test_p6_fails_when_run_two_moves_ids_adds_a_finding_or_rewrites_a_field(run):
    added = {**run.run2, 999: {"tags": [], "title": "x"}}
    assert not run.evaluate(run2=added)["P6"]["pass"]
    rewritten = copy.deepcopy(run.run2)
    gpo = check.sage_findings(rewritten)["gpo-acl"][0]
    rewritten[gpo]["title"] = "Retitled by run two"
    result = run.evaluate(run2=rewritten)["P6"]
    assert not result["pass"] and result["changed_fields"]["gpo-acl"] == ["title"]
    lost = copy.deepcopy(run.edited)
    for row in lost.values():
        row["description"] = row["description"].replace(check.CONSULTANT_EDIT, "")
    result = run.evaluate(edited=lost, run2=lost)["P6"]
    assert not result["pass"] and not result["consultant_edit_kept"] and result["same_ids"]


def test_p7_fails_on_any_library_change_or_an_empty_library(run):
    changed = dict(run.library)
    changed[11] = check.library_hash({"id": 11, "title": "edited"})
    assert not run.evaluate(library_after=changed)["P7"]["pass"]
    assert not run.evaluate(library_after={**run.library, 50: "new"})["P7"]["pass"]
    assert not run.evaluate(library_before={}, library_after={})["P7"]["pass"]


def test_p8_fails_on_a_missing_proving_task_or_a_client_field_naming_mythic_tasks(run):
    projection = copy.deepcopy(run.projection)
    projection["weaknesses"]["gpo-acl"]["task_ids"].append("4040")
    result = run.evaluate(projection=projection)["P8"]
    assert not result["pass"] and result["tasks_missing"]["gpo-acl"] == ["4040"]
    leaked = copy.deepcopy(run.run2)
    laps = check.sage_findings(leaked)["laps-read"][0]
    leaked[laps]["description"] += "<p>See Mythic task 31.</p>"
    result = run.evaluate(run2=leaked)["P8"]
    assert not result["pass"] and result["client_fields_naming_tasks"] == ["laps-read:description"]


# --- the checker's own Ghostwriter reads never echo the token ---------------------------------------------------------

def test_the_checkers_ghostwriter_errors_never_carry_the_token():
    token = "gwat_checker-token-that-must-never-be-printed"

    def handler(request: httpx.Request) -> httpx.Response:
        sent = request.headers["Authorization"].split(" ", 1)[1]
        return httpx.Response(200, json={"errors": [{"message": f"bad token {sent}"}]})

    gw = check.Ghostwriter("https://ghostwriter.example.test", token, transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(gw.query(check.WHOAMI_QUERY))
    assert token not in str(raised.value) and "[token]" in str(raised.value)


def test_the_library_hash_moves_with_any_content_field():
    entry = {"id": 1, "title": "t", "description": "d", "impact": "i"}
    assert check.library_hash(entry) == check.library_hash(dict(reversed(list(entry.items()))))
    assert check.library_hash(entry) != check.library_hash(dict(entry, impact="i2"))


def test_no_store_value_or_shape_reaches_the_findings_the_run_wrote(run):
    # Guards the fixture itself: the rules above are read against clean findings, so their failures are the plants.
    for snapshot in (run.run1, run.run2):
        for row in snapshot.values():
            for value in row.values():
                if isinstance(value, str):
                    assert secret_redaction.screen(value, known_values=KNOWN) == ()



def test_p5_reads_task_output_as_mythic_serves_it(run):
    """Mythic's `response_text` is `encode(response, 'base64')`, wrapped at 76 characters. The checker's own
    `raw_outputs` must decode it as Sage's evidence path does, or P5's positive control never finds a store value
    (the cold review's block, 2026-12-09)."""
    import base64
    import types

    from tests.test_ghostwriter_drafting import Mythic as StubMythic

    served = StubMythic(DEC05)

    async def wire(mythic, task_display_id, custom_return_attributes=None):
        rows = await served.get_all_task_output_by_id(mythic, task_display_id)
        return [{**row, "response_text": base64.encodebytes(base64.b64decode(row["response_text"])).decode()}
                for row in rows]  # Postgres-style base64: a newline every 76 characters

    reader = check.Mythic.__new__(check.Mythic)
    reader.client = object()
    reader.cs = types.SimpleNamespace(nc=types.SimpleNamespace(mythic=types.SimpleNamespace(
        get_all_task_output_by_id=wire)))
    raw = asyncio.run(reader.raw_outputs(1, sorted(RAW)))

    assert raw == RAW
    assert run.evaluate(raw_outputs=raw)["P5"]["pass"] is True

# --- the container helper, run in-process on a ledger bound to a Mythic lifetime --------------------------------------

LIFETIME = "6f1c2a52-8d4e-4b6e-9a51-0c2f3b7d9e10"


def _bound_ledger():
    """The 2026-12-05 ledger, rebound to Mythic operation 1's lifetime as a converted ledger is (SYNTHETIC rebind)."""
    tools, binding = _seeded(DEC05)
    view = tools._ledger_view()
    expected = probe.summarize(wp.project(view.hops, view.graph_facts, binding.engagement_key,
                                          callback_identities={"2": "CHILD\\analyst"}))
    connection = sqlite3.connect(tools._ledger_store().path)
    with connection:
        connection.execute("UPDATE esl_operations SET namespace=NULL, mythic_operation_id=1, operation_uuid=? "
                           "WHERE engagement_key=?", (LIFETIME, binding.engagement_key))
    connection.close()
    return expected


def _helper(monkeypatch, capsys, request: dict, *, dotenv: tuple[str, ...] = (), certs: Path | None = None) -> dict:
    """Run the helper's main() in-process. It takes main.py's environment steps; here they read only the dotenv files
    and certs directory given (never this checkout's real ones) and write a per-test copy of the environment."""
    import os

    import dotenv_bootstrap
    import ssl_bootstrap
    from sage_chat import config

    monkeypatch.setattr(dotenv_bootstrap, "dotenv_paths", lambda directory=None: list(dotenv))
    monkeypatch.setattr(ssl_bootstrap, "DEFAULT_SAGE_CERTS_DIR", certs or Path("/nonexistent/sage-test-certs"))
    route = set(config.SAGE_LLM_KEY_MAP.values()) | {"SSL_CERT_FILE"}
    monkeypatch.setattr(os, "environ", {key: value for key, value in os.environ.items() if key not in route})
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    probe.main()
    return json.loads(capsys.readouterr().out)


def test_the_helper_projects_the_lifetimes_ledger_read_only(monkeypatch, capsys):
    expected = _bound_ledger()
    answer = _helper(monkeypatch, capsys, {"mode": "project", "operation_id": 1, "operation_uuid": LIFETIME,
                                           "identities": {"2": "CHILD\\analyst"}})

    assert answer["ok"] is True and answer["weaknesses"] == expected["weaknesses"]
    # Another lifetime of the same operation, or another operation, finds no ledger and says so.
    for operation, lifetime in ((1, "00000000-0000-4000-8000-000000000000"), (2, LIFETIME)):
        missed = _helper(monkeypatch, capsys, {"mode": "project", "operation_id": operation,
                                               "operation_uuid": lifetime})
        assert missed["ok"] is False and "no ledger" in missed["detail"]


def test_the_helpers_model_mode_runs_the_production_step_and_maps_aliases_to_classes(monkeypatch, capsys):
    from sage_chat import config

    _bound_ledger()
    sent = []

    class Scripted:  # SYNTHETIC model: library 11 for the GPO class, written text for LAPS
        def bind(self, **kwargs):  # the drafting call binds its response schema (the wire test reads it)
            return self

        async def ainvoke(self, messages):
            sent.append(messages)
            return await Model(PICK_GPO_WRITE_LAPS)(messages)

    monkeypatch.setattr(config, "resolve_environment_llm_profile",
                        lambda **kwargs: type("Profile", (), {"model": "scripted", "provider": "openai"})())
    monkeypatch.setattr(config, "init_chat_model_from_profile", lambda profile: Scripted())
    answer = _helper(monkeypatch, capsys, {
        "mode": "model", "operation_id": 1, "operation_uuid": LIFETIME, "identities": {"2": "CHILD\\analyst"},
        "candidates": {"gpo-acl": [[11, "Overly Permissive GPO ACL", "network", "high"]], "laps-read": []}})

    assert answer["ok"] is True and len(sent) == 1
    assert answer["model"]["decisions"] == {"gpo-acl": {"library_id": 11, "text": False},
                                            "laps-read": {"library_id": None, "text": True}}
    assert answer["model"]["model"] == "scripted" and answer["model"]["rejected"] == {}
    assert json.loads(answer["model"]["input"])["weaknesses"][0]["library_candidates"][0]["id"] == 11
    assert json.loads(answer["model"]["raw"])["weaknesses"]



def test_the_helper_takes_the_services_environment_steps(monkeypatch, capsys, tmp_path):
    """`docker exec` starts the helper without the service's environment, so the route lives only in the deployment's
    `.env.local` and its TLS trust in `certs/bundle.pem`. The first live record-probes (2026-12-09) resolved an empty
    model, then could not connect. The helper takes main.py's two steps; profile resolution is real, only the model is
    scripted (SYNTHETIC)."""
    import os

    from sage_chat import config

    _bound_ledger()
    dotenv = tmp_path / ".env.local"
    dotenv.write_text("provider=openai\nmodel=probe-route-model\nAPI_ENDPOINT=https://gateway.invalid\n"
                      "API_KEY=not-a-real-key\n", encoding="utf-8")
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "bundle.pem").write_text("-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n", encoding="utf-8")
    resolved = []

    class Scripted:
        def bind(self, **kwargs):  # the drafting call binds its response schema (the wire test reads it)
            return self

        async def ainvoke(self, messages):
            resolved.append(os.environ.get("SSL_CERT_FILE", ""))
            return await Model(PICK_GPO_WRITE_LAPS)(messages)

    monkeypatch.setattr(config, "init_chat_model_from_profile",
                        lambda profile: resolved.append((profile.provider, profile.model)) or Scripted())
    answer = _helper(monkeypatch, capsys, {
        "mode": "model", "operation_id": 1, "operation_uuid": LIFETIME, "identities": {"2": "CHILD\\analyst"},
        "candidates": {"gpo-acl": [[11, "Overly Permissive GPO ACL", "network", "high"]], "laps-read": []}},
        dotenv=(str(dotenv),), certs=certs)

    assert answer["ok"] is True, answer.get("detail")
    assert resolved[0] == ("openai", "probe-route-model") and answer["model"]["model"] == "probe-route-model"
    assert Path(resolved[1]).parent == certs  # the model call ran with the deployment's trust bundle selected

# --- G1 and G2 (docker and Ghostwriter stubbed; git is the real repository) -------------------------------------------

LINE_FILES = ["sage_chat/ghostwriter_drafts.py", "sage_chat/slash.py"]


def _docker(monkeypatch, *, files: dict[str, bytes], stamp: str = "unknown"):
    real = subprocess.run

    def run(command, *args, **kwargs):
        if command[0] != "docker":
            return real(command, *args, **kwargs)
        if command[1] == "inspect":
            return subprocess.CompletedProcess(command, 0, f"PATH=/usr/bin\nSAGE_GIT_COMMIT={stamp}\n", "")
        path = command[-1].removeprefix("/Mythic/")
        return subprocess.CompletedProcess(command, 0 if path in files else 1, files.get(path, b""), b"")

    monkeypatch.setattr(check.subprocess, "run", run)


def test_g1_passes_only_when_every_runtime_file_the_line_changed_is_the_commits(monkeypatch):
    monkeypatch.setattr(check, "line_files", lambda commit, base="dev": list(LINE_FILES))
    head = subprocess.run(["git", "-C", str(check.REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    copies = {path: subprocess.run(["git", "-C", str(check.REPO), "show", f"HEAD:Payload_Type/sage/{path}"],
                                   capture_output=True, check=True).stdout for path in LINE_FILES}
    _docker(monkeypatch, files=copies)
    assert check.deployed_commit_gate("sage", "HEAD")["pass"]
    _docker(monkeypatch, files=copies, stamp=head[:12])
    assert check.deployed_commit_gate("sage", "HEAD")["pass"]

    stale = dict(copies, **{"sage_chat/slash.py": copies["sage_chat/slash.py"] + b"\n# an older copy\n"})
    _docker(monkeypatch, files=stale)
    assert check.deployed_commit_gate("sage", "HEAD")["files_mismatched"] == ["sage_chat/slash.py"]
    _docker(monkeypatch, files={"sage_chat/slash.py": copies["sage_chat/slash.py"]})
    assert not check.deployed_commit_gate("sage", "HEAD")["pass"]
    _docker(monkeypatch, files=copies, stamp="0000000deadbeef")
    assert not check.deployed_commit_gate("sage", "HEAD")["pass"]
    _docker(monkeypatch, files=copies)
    assert not check.deployed_commit_gate("sage", "no-such-ref")["pass"]
    monkeypatch.setattr(check, "line_files", lambda commit, base="dev": [])
    assert not check.deployed_commit_gate("sage", "HEAD")["pass"]


def test_line_files_keeps_runtime_files_under_the_sage_root_only(monkeypatch):
    listed = "\n".join(["Payload_Type/sage/sage_chat/slash.py", "Payload_Type/sage/tests/test_x.py",
                        "Payload_Type/sage/ai/langgraph/secret_redaction.py", "skills/x/scripts/y.py"])
    monkeypatch.setattr(check.subprocess, "run",
                        lambda command, *a, **k: subprocess.CompletedProcess(command, 0, listed, ""))
    assert check.line_files("HEAD") == ["ai/langgraph/secret_redaction.py", "sage_chat/slash.py"]


def _ghostwriter(role="user", report=True, library=(1,), missing=()):
    def handler(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if "CheckWhoami" in query:
            data = {"whoami": {"role": role}}
        elif "CheckReport" in query:
            data = {"report_by_pk": {"id": 7} if report else None, "reportedFinding": []}
        elif "CheckLibrary" in query:
            data = {"finding": [{"id": number, "title": "t"} for number in library]}
        elif "CheckSchema" in query:
            names = [{"name": name} for name in check.REQUIRED_FIELDS if name not in missing]
            data = {"__schema": {"queryType": {"fields": names}, "mutationType": {"fields": []}}}
        else:
            raise AssertionError(query[:40])
        return httpx.Response(200, json={"data": data})

    return check.Ghostwriter("https://ghostwriter.example.test", "gwat_x", transport=httpx.MockTransport(handler))


def test_g2_checker_reads_need_role_report_library_and_every_operation():
    assert asyncio.run(_ghostwriter().gate(7))["pass"]
    assert asyncio.run(_ghostwriter(role="manager").gate(7))["pass"]
    for broken in (_ghostwriter(role="admin"), _ghostwriter(role="viewer"), _ghostwriter(report=False),
                   _ghostwriter(library=()), _ghostwriter(missing=("setTags",))):
        assert not asyncio.run(broken.gate(7))["pass"]


def test_the_expectations_digest_must_be_frozen_and_match(tmp_path):
    path = tmp_path / "expectations.json"
    path.write_text(json.dumps(EXPECT), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    args = lambda sha: type("Args", (), {"expectations": str(path), "expectations_sha256": sha})()  # noqa: E731
    assert check._expectations(args(digest))[1]["pass"]
    assert not check._expectations(args(""))[1]["pass"]
    assert not check._expectations(args("0" * 64))[1]["pass"]


def test_impact_terms_default_to_the_plans_and_an_override_must_name_every_class(tmp_path):
    args = lambda path: type("Args", (), {"impact_terms": path})()  # noqa: E731
    assert check._impact_terms(args("")) == (check.IMPACT_TERMS, "plan default")
    good = tmp_path / "terms.json"
    good.write_text(json.dumps(FIXTURE_TERMS), encoding="utf-8")
    terms, source = check._impact_terms(args(str(good)))
    assert terms == FIXTURE_TERMS and source.startswith("--impact-terms sha256 ")
    partial = tmp_path / "partial.json"
    partial.write_text(json.dumps({"gpo-acl": ["x"]}), encoding="utf-8")
    with pytest.raises(SystemExit):
        check._impact_terms(args(str(partial)))


def test_p4_reads_the_terms_it_is_given(run):
    # The plan's GOAD names are not in the fixture's anonymised findings.
    assert not run.evaluate(impact_terms=check.IMPACT_TERMS)["P4"]["pass"]


# --- the checker's own Ghostwriter requests and its token ------------------------------------------------------------

def test_every_checker_request_is_one_the_recorded_ghostwriter_schema_accepts():
    """The checker's reads and its consultant edit, with the variables it builds, pass the schema a live Ghostwriter
    showed a user-role token (the server refused the first record-probe's candidates query on 2026-12-09)."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body["query"].split("(")[0].split("{")[0].split()[-1])
        refused = schema_errors(body["query"], body.get("variables"))
        if refused:
            return httpx.Response(200, json={"errors": [{"message": refused[0]}]})
        data = {"report_by_pk": {"id": 7}, "reportedFinding": [{"id": 5}]} if "CheckReport" in body["query"] else {}
        return httpx.Response(200, json={"data": data})

    gw = check.Ghostwriter("https://ghostwriter.example.test", "gwat_x", transport=httpx.MockTransport(handler))

    async def every_request():
        await gw.gate(7)
        await gw.candidates(gd.CLASS_TERMS["gpo-acl"], gd.MAX_CANDIDATES)
        await gw.query(check.EDIT_MUTATION, {"id": 5, "description": "<p>edit</p>"})

    asyncio.run(every_request())
    assert sent == ["CheckWhoami", "CheckReport", "CheckTags", "CheckLibrary", "CheckSchema", "CheckCandidates",
                    "CheckConsultantEdit"]


def test_record_schema_reproduces_the_recorded_fixture_and_needs_a_user_role():
    from graphql import build_schema, graphql_sync

    recorded = SCHEMA_PATH.read_text(encoding="utf-8")
    served = build_schema(recorded)

    def ghostwriter(role):
        def handler(request: httpx.Request) -> httpx.Response:
            query = json.loads(request.content)["query"]
            if "CheckWhoami" in query:
                return httpx.Response(200, json={"data": {"whoami": {"role": role}}})
            return httpx.Response(200, json={"data": graphql_sync(served, query).data})
        return check.Ghostwriter("https://ghostwriter.example.test", "gwat_x",
                                 transport=httpx.MockTransport(handler))

    result = asyncio.run(check._record_schema(ghostwriter("user")))
    assert result["sdl"] == recorded and result["missing_operations"] == [] and result["role"] == "user"
    with pytest.raises(SystemExit):
        asyncio.run(check._record_schema(ghostwriter("admin")))


def test_the_token_comes_from_the_environment_then_an_operator_only_file_then_a_prompt(tmp_path, monkeypatch):
    path = tmp_path / "ghostwriter.env"
    args = type("Args", (), {"token_env": "GW_LIVE_CHECK_TEST_TOKEN", "token_file": str(path)})()
    monkeypatch.delenv("GW_LIVE_CHECK_TEST_TOKEN", raising=False)
    monkeypatch.setattr(check.getpass, "getpass", lambda prompt: "from-prompt")
    assert check._token(args) == "from-prompt"
    path.write_text("# Ghostwriter, for the live check\nGHOSTWRITER_API_KEY='from-file'\n", encoding="utf-8")
    path.chmod(0o600)
    assert check._token(args) == "from-file"
    monkeypatch.setenv("GW_LIVE_CHECK_TEST_TOKEN", "from-env")
    assert check._token(args) == "from-env"
    monkeypatch.delenv("GW_LIVE_CHECK_TEST_TOKEN")
    path.chmod(0o640)
    with pytest.raises(SystemExit, match="chmod 600") as refused:
        check._token(args)
    assert "from-file" not in str(refused.value)
    path.chmod(0o600)
    path.write_text("OTHER=x\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="no GHOSTWRITER_API_KEY"):
        check._token(args)
