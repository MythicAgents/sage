"""A supervised raw task or download that the issue path would refuse never reaches its approval card.

Before a supervised `issue_task_and_waitfor_task_output` or `download_tool` call reaches the native approval card, Sage
runs the read-only part of the refusals the issue path runs after Accept: the engagement gate and DCSync rights check,
the deferral block, callback liveness, the raw GPO mutation block, the failure breakers, `download_tool`'s pinned
source lookup, and the prepared binding's registered-file selection. A call they refuse is removed with the issue
path's own text (for the file selection, a specific pre-card text) and gets no card; the worker reads that text. After
Accept the issue path still runs every check.

The file-selection rows replay `fixtures/model_input_boundaries/precard_file_selections.json`: the recorded call, the
command schema it was prepared against, and the card and refusal it produced.

Everything on the path is real except the models' choices and Mythic's and BloodHound's I/O: the native chat request,
the graph, the Supervisor's brief admission, the turn-authority and HITL middleware, the native approval card and its
resolution, the engagement ledger, and MythicTools' preparation and issue path (the inert `_split_issue` seam stands
in for Mythic task issue). BloodHound's MCP is not connected, so the issue path's graph refresh reads nothing and
decides on the ledger's facts, as the check before the card does.

Recorded evidence: `fixtures/model_input_boundaries/precard_raw_task_refusals.json`. The Operator's calls are those
rows' recorded shapes (renamed); callbacks, ledger and graph state are synthetic and labelled, so this checks code given
a recorded shape, not model choice.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from ai.langgraph import engagement_state as es
from ai.langgraph.mythic_tools import MythicTools
from tests.esl_fixtures import ingest_proof, seed_ledger
from tests.test_hitl_steer_current_intent import _call
from tests.test_step_bounds import _callback, _live_callbacks
from tests.test_supervised_catalog_step_binding import _run

ISSUE = "issue_task_and_waitfor_task_output"
NOW = "2026-11-28T13:00:00+00:00"
FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures/model_input_boundaries/precard_raw_task_refusals.json").read_text())
ROWS = {row["id"]: row for row in FIXTURE["rows"]}
FORGES = ["run2-1477", "run2-1499", "run2-1518", "run2-1576", "run2-1603"]
DCSYNCS = ["clean-956", "clean-975", "c3-2993", "c3-3018", "c3-3210", "c3-6891", "c3-6031"]


def _client(monkeypatch, tmp_path, *, refreshed: bool = True):
    """SYNTHETIC: callbacks 13 (DC01, lab.local) and 14 (WS02, child.lab.local) are live; the ledger is bound and holds
    a populated BloodHound graph (a write edge to one computer, from a payload-collected ingest) with no replication
    right on either domain and no GPO control. Nothing Sage holds implies DS-Replication on lab.local or
    child.lab.local."""
    from tests.test_engagement_wiring import _split_issue

    monkeypatch.setenv("SAGE_ENGAGEMENT_STATE_DIR", str(tmp_path / "engagement"))
    monkeypatch.setenv("SAGE_DATABASE_PATH", str(tmp_path / "sage.db"))
    mt = MythicTools(agent_task_id="offline-precard-raw")
    mt.client = object()

    async def no_credentials(now, force=False):
        return []

    mt._fetch_credentials_cached = no_credentials
    mt._fetch_command_schema = lambda command, callback_display_id, **kw: asyncio.sleep(0, result=[])
    mt._validate_command_parameters = lambda command, parameters, callback_display_id: asyncio.sleep(0, result=None)
    mt._authenticate_live_command = lambda command, callback: asyncio.sleep(
        0, result={"status": "available", "command": command})
    mt._resolve_payload_type = lambda callback_id: asyncio.sleep(0, result="apollo")
    mt._resolve_domain_controller_host = lambda domain: asyncio.sleep(0, result="dc01.lab.local")
    mt._resolve_domain_sid = lambda domain: asyncio.sleep(0, result="S-1-5-21-1-2-3")
    mt._supervised_task_state = lambda *args, **kwargs: asyncio.sleep(
        0, result={"task_completed": True, "task_status": "completed"})
    mt._callbacks = _live_callbacks(mt, monkeypatch, [_callback(13, "DC01", "lab.local", "operator"),
                                                     _callback(14, "WS02", "child.lab.local", "analyst")])
    mt._recon_snapshot_cache = {("list_callbacks", "all"): [{"id": 13, "display_id": 13, "host": "DC01"},
                                                           {"id": 14, "display_id": 14, "host": "WS02"}]}
    if refreshed:
        _graph(mt, ["generic-write:computer:ws03"])
    return mt, _split_issue


def _graph(mt, predicates, *, refreshed_at: str = NOW) -> None:
    """SYNTHETIC: a complete graph refresh committed `predicates` at `refreshed_at`, from a payload-collected ingest
    (task 12 on callback 14), the way `_refresh_graph_facts_if_stale` commits BloodHound's answer."""
    proof = ingest_proof(mt._require_ledger_binding().engagement_key, task_id="12", job_id="job-12", callback_id="14")
    assert mt._ledger_commit_facts([es.GraphFact(predicate=p, source="fixture", timestamp=refreshed_at,
                                                 ttl_seconds=86400, proof_envelope=proof) for p in predicates],
                                   complete=True, refreshed_at=refreshed_at)


def _script(row: dict, callback: int, domain: str) -> list:
    """The Supervisor's raw step (a scripted brief naming the row's tool) and the Operator's recorded call."""
    brief = {"handoff_title": "raw step", "handoff_instruction": "Run the requested raw action.",
             "callback_display_id": callback, "targets": [domain], "expected_result": "The action's result.",
             "allowed_tools": [row["tool"]]}
    if row["tool"] == ISSUE:
        brief["command"] = row["args"]["command"]  # a raw step names the one command it runs
    return [_call("transfer_to_Mythic_Operator", brief, 1), _call(row["tool"], dict(row["args"]), 2)]


def _tool_results(run) -> list[str]:
    return [str(m.content) for m in run.values.get("messages", []) if isinstance(m, ToolMessage)
            and m.name in {ISSUE, "download_tool"}]


def _later_inputs_text(run, after: int) -> str:
    """The worker's (Mythic_Operator's) next model input after the proposal: the first later input that carries its
    step scope."""
    worker = next((messages for messages in run.fake.inputs[after:]
                   if any("<step_scope>" in str(m.content) for m in messages)), [])
    return "\n".join(str(m.content) for m in worker)


ROW_TARGETS = {
    "run2-1477": (14, "lab.local", "[engagement-gate] Kerberos ticket command not attempted"),
    "run2-1603": (14, "lab.local", "[engagement-gate] Kerberos ticket command not attempted"),
    "run2-1499": (14, "lab.local", "[engagement-gate] ticket forge not attempted"),
    "run2-1518": (14, "lab.local", "[engagement-gate] ticket forge not attempted"),
    "run2-1576": (14, "lab.local", "[engagement-gate] ticket forge not attempted"),
    "clean-956": (14, "lab.local", "[engagement-precheck] DCSync of lab.local not attempted"),
    "clean-975": (14, "lab.local", "[engagement-precheck] DCSync of lab.local not attempted"),
    "c3-2993": (13, "child.lab.local", "[engagement-precheck] DCSync of child.lab.local not attempted"),
    "c3-3018": (13, "child.lab.local", "[engagement-precheck] DCSync of child.lab.local not attempted"),
    "c3-3210": (13, "child.lab.local", "[engagement-precheck] DCSync of child.lab.local not attempted"),
    "c3-6891": (14, "child.lab.local", "[engagement-precheck] DCSync of child.lab.local not attempted"),
    "c3-6031": (14, "child.lab.local", "[engagement-precheck] DCSync of child.lab.local not attempted"),
    "c3-6826": (14, "child.lab.local", '"status": "no_download_metadata"'),
}


@pytest.mark.parametrize("row_id", list(ROW_TARGETS))
def test_a_recorded_raw_proposal_the_issue_path_refuses_gets_no_card(monkeypatch, tmp_path, row_id):
    callback, domain, refusal = ROW_TARGETS[row_id]
    mt, split = _client(monkeypatch, tmp_path)

    run = asyncio.run(_run(mt, split, _script(ROWS[row_id], callback, domain)))

    assert run.cards == [], [card.get("description") for card in run.cards]
    assert run.issued == [] and _tool_results(run) == []
    # The worker reads the issue path's own refusal in its next model input.
    assert refusal in _later_inputs_text(run, 2), _later_inputs_text(run, 2)[-1500:]


async def _no_precard_refusal(self, *args, **kwargs):
    return None


@pytest.mark.parametrize("row_id", list(ROW_TARGETS))
def test_without_the_check_before_the_card_the_same_proposal_is_carded_then_refused_after_accept(
        monkeypatch, tmp_path, row_id):
    """The behavior at `ed55bcc`, and again with the shared call disabled: one card, Accept, the issue path's refusal,
    no Mythic task. `raising=False` keeps this runnable on a tree without the check, where it records the baseline."""
    monkeypatch.setattr(MythicTools, "_raw_task_precard_refusal", _no_precard_refusal, raising=False)
    monkeypatch.setattr(MythicTools, "_download_tool_precard_refusal", _no_precard_refusal, raising=False)
    callback, domain, refusal = ROW_TARGETS[row_id]
    mt, split = _client(monkeypatch, tmp_path)

    run = asyncio.run(_run(mt, split, _script(ROWS[row_id], callback, domain)))

    assert len(run.cards) == 1 and run.before.issued == []
    assert run.issued == []
    [result] = _tool_results(run)
    assert refusal in result, result[:600]


# --- Must-survive 2: a raw task or download whose checks pass is carded once and runs once ------------------------

WHOAMI = {"tool": ISSUE, "args": {"command": "whoami", "parameters": "", "callback_display_id": 14}}
RAW_DCSYNC = {"tool": ISSUE, "args": {"command": "dcsync", "callback_display_id": 13,
                                      "parameters": {"Domain": "child.lab.local", "User": "krbtgt",
                                                     "DC": "dc02.child.lab.local"}}}   # c3-3018's shape


def _builder_emitted(mt, row_id: str, capability: str = "forge-golden-ticket") -> dict:
    """SYNTHETIC: the deterministic builder emitted exactly this recorded forge command (as `build_capability_commands`
    registers it), so the engagement gate admits it as builder-shaped."""
    from ai.langgraph.mythic_tools import _ticket_command_key

    row = ROWS[row_id]
    key = _ticket_command_key(row["args"]["command"], row["args"]["parameters"])
    assert key
    mt._deterministic_ticket_command_keys.add(key)
    mt._deterministic_ticket_command_contexts[key] = {"capability": capability}
    return row


def _carded_once_and_ran_once(run, *, task: bool = True) -> None:
    assert len(run.cards) == 1 and run.before.issued == [], [card.get("description") for card in run.cards]
    if task:
        assert len(run.issued) == 1, run.issued
    assert len(_tool_results(run)) == 1


@pytest.mark.parametrize("case", ["ordinary", "builder-forge", "ensure-kerberos-context", "dcsync-rights-hold",
                                  "dcsync-empty-graph", "dcsync-third-after-two-blocks"])
def test_a_raw_task_whose_checks_pass_is_carded_once_and_runs_once(monkeypatch, tmp_path, case):
    mt, split = _client(monkeypatch, tmp_path)
    row, callback, domain = WHOAMI, 14, "child.lab.local"
    if case == "builder-forge":
        row, domain = _builder_emitted(mt, "run2-1477"), "lab.local"
    elif case == "ensure-kerberos-context":
        row, domain = _builder_emitted(mt, "run2-1603", "ensure-kerberos-context"), "lab.local"
    elif case.startswith("dcsync"):
        row, callback = RAW_DCSYNC, 13
        if case == "dcsync-rights-hold":       # SYNTHETIC: BloodHound shows a controlled principal's DCSync edge
            _graph(mt, ["generic-write:computer:ws03", "ds-replication-rights:child.lab.local"])
        elif case == "dcsync-empty-graph":     # SYNTHETIC: a complete refresh found no edges
            _graph(mt, ["domain-netbios:child:child.lab.local"])
        else:                                  # SYNTHETIC: two earlier proposals were refused
            mt._dcsync_precheck_blocks[("dcsync", "child.lab.local")] = 2

    run = asyncio.run(_run(mt, split, _script(row, callback, domain)))

    _carded_once_and_ran_once(run)
    if case == "dcsync-third-after-two-blocks":
        assert mt._dcsync_precheck_blocks[("dcsync", "child.lab.local")] == 2


def test_sharphound_download_is_carded_once_and_runs_once(monkeypatch, tmp_path):
    """SYNTHETIC: SharpHound.exe already sits in the tools drop zone, so the approved download returns
    `already_present` without a network fetch; its pinned source passes the check before the card."""
    from ai.langgraph import ttp_library

    mt, split = _client(monkeypatch, tmp_path)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "SharpHound.exe").write_bytes(b"MZ")
    monkeypatch.setattr(ttp_library, "TOOLS_DIR", tools)
    row = {"tool": "download_tool", "args": {"binary_filename": "SharpHound.exe"}}

    run = asyncio.run(_run(mt, split, _script(row, 14, "child.lab.local")))

    _carded_once_and_ran_once(run, task=False)
    assert json.loads(_tool_results(run)[0])["status"] == "already_present"


def test_sharphound_pin_passes_the_check_before_the_card_when_absent(monkeypatch, tmp_path):
    from ai.langgraph import ttp_library

    monkeypatch.setattr(ttp_library, "TOOLS_DIR", tmp_path)
    mt = MythicTools(agent_task_id="offline-precard-download")
    assert asyncio.run(mt._download_tool_precard_refusal("SharpHound.exe")) is None


# --- A download step's brief names no callback or target (recorded brief 1327) -----------------------------------

BRIEF_1327 = next(row for row in json.loads((Path(__file__).parent / "fixtures/model_input_boundaries/"
                                             "download_tool_briefs.json").read_text())["briefs"]
                  if row["id"] == "span-1327")["arguments"]


def _download_from_brief_1327(monkeypatch, tmp_path, binary: str, decision: str = "accept"):
    """Recorded brief 1327 (no callback, no targets) under request 18's text with `binary` in it; the worker's
    `download_tool(binary)` is scripted (wiring only). SYNTHETIC: SharpHound.exe already sits in the drop zone, and
    every network fetch is recorded and refused."""
    import requests

    from ai.langgraph import ttp_library

    mt, split = _client(monkeypatch, tmp_path)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "SharpHound.exe").write_bytes(b"MZ")
    monkeypatch.setattr(ttp_library, "TOOLS_DIR", tools)
    fetched = []

    def refuse_fetch(url, *args, **kwargs):
        fetched.append(url)
        raise AssertionError("download_tool attempted a network fetch")

    monkeypatch.setattr(requests, "get", refuse_fetch)
    prompt = f"Download {binary} into the tools drop zone with download_tool. I approve this download."
    script = [_call("transfer_to_Mythic_Operator", dict(BRIEF_1327), 1),
              _call("download_tool", {"binary_filename": binary}, 2)]
    run = asyncio.run(_run(mt, split, script, decision=decision, prompt=prompt))
    assert [phase for phase, _content in run.briefs] == ["accepted"], run.briefs
    assert run.issued == [] and fetched == []
    return run


def test_brief_1327_is_admitted_carded_once_and_its_accepted_download_finds_the_binary_present(monkeypatch, tmp_path):
    run = _download_from_brief_1327(monkeypatch, tmp_path, "SharpHound.exe")

    _carded_once_and_ran_once(run, task=False)
    assert json.loads(_tool_results(run)[0])["status"] == "already_present"


def test_brief_1327_rejected_at_its_card_runs_nothing(monkeypatch, tmp_path):
    run = _download_from_brief_1327(monkeypatch, tmp_path, "SharpHound.exe", decision="reject")

    assert len(run.cards) == 1
    assert not any("already_present" in result for result in _tool_results(run))


def test_brief_1327_with_an_unpinned_binary_is_refused_before_the_card(monkeypatch, tmp_path):
    run = _download_from_brief_1327(monkeypatch, tmp_path, "Rubeus.exe")

    assert run.cards == [] and _tool_results(run) == []
    assert '"status": "no_download_metadata"' in _later_inputs_text(run, 2)


# --- Each other moved refusal: one refusing case, one passing case ------------------------------------------------

def _dead_after(mt, monkeypatch, *, dead: bool):
    """Mythic's liveness read for callback 14 (its transport stubbed): stale when `dead`."""
    from ai.langgraph import mythic_tools as package_mythic_tools

    state = {"dead": dead}

    async def liveness(client, display_id, **_kwargs):
        if state["dead"]:
            return {"status": "dead", "reason": "last_checkin 2 hours ago"}
        return {"status": "alive", "reason": "checked in"}

    monkeypatch.setattr(package_mythic_tools, "assess_callback_liveness", liveness)
    return state


GPO_WRITE = {"tool": ISSUE, "args": {"command": "powershell", "callback_display_id": 14, "parameters": {
    "command": "Set-Content -Path \\\\child.lab.local\\SysVol\\child.lab.local\\Policies\\{X}\\gpt.ini -Value 1"}}}
GPO_READ = {"tool": ISSUE, "args": {"command": "powershell", "callback_display_id": 14, "parameters": {
    "command": "Get-Content -Path \\\\child.lab.local\\SysVol\\child.lab.local\\Policies\\{X}\\gpt.ini"}}}


def _failed_twice(mt):
    """SYNTHETIC: `whoami` with these parameters already failed twice on callback 14."""
    mt._task_failure_counts[mt._task_failure_key("whoami", 14, "")] = 2


def _shape_capped(mt):
    """SYNTHETIC: `whoami` on callback 14 reached the same-request shape cap with rotated parameters."""
    original = mt._request_shape_counts

    def counts():
        found = original()
        found[mt._task_failure_shape_key("whoami", 14)] = mt._task_failure_shape_limit
        return found
    mt._request_shape_counts = counts


def _deferred(mt):
    """SYNTHETIC: earlier in this request, task 30 on callback 14 was deferred (set as the Operator proposes, since a
    new request's turn authority clears an older turn's receipt)."""
    mt._deferred_task_receipt = {"task_display_id": 30, "command": "whoami", "callback_display_id": 14}


_IN_REQUEST = {"_deferred"}


def _ledger_down(mt):
    def fail(*_args, **_kwargs):
        raise package_esl().LedgerUnavailable("database is locked")
    mt._ledger_snapshot = fail


def package_esl():
    from ai.langgraph import engagement_store
    return engagement_store


MOVED = {
    # name: (row, callback, domain, arrange, refusal text, or None for a passing case)
    "deferral": (WHOAMI, 14, "child.lab.local", _deferred, "BLOCKED: this turn already deferred task 30"),
    "liveness-dead": (WHOAMI, 14, "child.lab.local", "dead", "STOP — callback 14 is not taskable: dead"),
    "liveness-alive": (WHOAMI, 14, "child.lab.local", "alive", None),
    "raw-gpo-write": (GPO_WRITE, 14, "child.lab.local", None, "raw GPO"),
    "raw-gpo-read": (GPO_READ, 14, "child.lab.local", None, None),
    "failed-twice": (WHOAMI, 14, "child.lab.local", _failed_twice, "has already failed 2 times"),
    "shape-capped": (WHOAMI, 14, "child.lab.local", _shape_capped, "already failed"),
    "ledger-unavailable": (RAW_DCSYNC, 13, "child.lab.local", _ledger_down,
                           "the engagement ledger is unavailable (database is locked)"),
    "download-no-ttp": ({"tool": "download_tool", "args": {"binary_filename": "NotARealTool.exe"}}, 14,
                        "child.lab.local", None, '"status": "no_ttp"'),
    "download-rubeus": ({"tool": "download_tool", "args": {"binary_filename": "Rubeus.exe"}}, 14,
                        "child.lab.local", None, '"status": "no_download_metadata"'),
}


@pytest.mark.parametrize("name", list(MOVED))
def test_each_moved_refusal_refuses_before_the_card_or_passes_to_it(monkeypatch, tmp_path, name):
    row, callback, domain, arrange, refusal = MOVED[name]
    mt, split = _client(monkeypatch, tmp_path)
    script = _script(row, callback, domain)
    if arrange in {"dead", "alive"}:
        _dead_after(mt, monkeypatch, dead=arrange == "dead")
    elif getattr(arrange, "__name__", "") in _IN_REQUEST:
        proposal = script[1]
        script[1] = lambda messages: (arrange(mt), proposal)[1]
    elif arrange is not None:
        arrange(mt)

    run = asyncio.run(_run(mt, split, script, decision=None))

    if refusal is None:
        assert len(run.cards) == 1, name
    else:
        assert run.cards == [] and run.issued == [] and _tool_results(run) == [], name
        assert refusal in _later_inputs_text(run, 2), _later_inputs_text(run, 2)[-1200:]


def test_a_zip_pin_without_extract_member_is_refused_before_the_card_unless_already_present(monkeypatch, tmp_path):
    """SYNTHETIC TTP: a zip pin with a url and archive_sha256 but no extract_member, which download_tool refuses after
    its fetch; once the binary is already present, `already_present` wins at issue and the card is shown."""
    from ai.langgraph import ttp_library

    pin = {"binary_filename": "Zipped.exe", "binary_download": {
        "url": "https://example.invalid/zipped.zip", "archive": "zip", "archive_sha256": "0" * 64}}
    monkeypatch.setattr(ttp_library, "iter_ttps", lambda: iter([("zipped", pin, "")]))
    monkeypatch.setattr(ttp_library, "TOOLS_DIR", tmp_path)
    mt = MythicTools(agent_task_id="offline-precard-download")

    refusal = asyncio.run(mt._download_tool_precard_refusal("Zipped.exe"))
    assert json.loads(refusal) == {"status": "invalid_download_metadata", "binary_filename": "Zipped.exe",
                                   "note": "archive is zip but extract_member is missing."}
    (tmp_path / "Zipped.exe").write_bytes(b"MZ")
    assert asyncio.run(mt._download_tool_precard_refusal("Zipped.exe")) is None

    pin["binary_download"].pop("archive_sha256")
    assert json.loads(asyncio.run(mt._download_tool_precard_refusal("Zipped.exe")))["note"] == \
        "binary_download requires both url and archive_sha256."


# --- The DCSync rights check reads only the ledger's current facts --------------------------------------------------

@pytest.mark.parametrize("forced", ["no-refresh-time", "uncovered-rights-domain"])
def test_a_forced_graph_refresh_leaves_the_dcsync_decision_to_the_issue_path(monkeypatch, tmp_path, forced):
    """When the issue path's refresh would re-read BloodHound for a reason that can change the facts, the check before
    the card does not refuse; the card is shown and the issue path decides after its own refresh."""
    mt, split = _client(monkeypatch, tmp_path, refreshed=forced != "no-refresh-time")
    if forced == "no-refresh-time":           # SYNTHETIC: graph facts stored with no complete refresh behind them
        proof = ingest_proof(mt._require_ledger_binding().engagement_key, task_id="12", job_id="job-12",
                             callback_id="14")
        seed_ledger(mt, graph_facts=[{"predicate": "generic-write:computer:ws03", "source": "fixture",
                                      "timestamp": NOW, "ttl_seconds": 86400, "proof_envelope": proof}])
        assert not mt._ledger_view().snapshot.graph_facts_updated
    else:                                     # SYNTHETIC: rights on foreign.test, whose credential targets the
        _graph(mt, ["generic-write:computer:ws03", "ds-replication-rights:foreign.test"])   # facts do not list yet

    run = asyncio.run(_run(mt, split, _script(RAW_DCSYNC, 13, "child.lab.local")))

    assert len(run.cards) == 1
    [result] = _tool_results(run)
    assert "[engagement-precheck] DCSync of child.lab.local not attempted" in result


def test_an_unbound_ledger_refuses_nothing_past_the_hand_built_ticket_check(monkeypatch, tmp_path):
    """The check before the card never binds the ledger (that writes the operation's marker and its ledger row)."""
    mt, _split = _client(monkeypatch, tmp_path)
    mt._ledger_binding = None
    bound = []
    mt._ensure_engagement_key = lambda: bound.append(1) or asyncio.sleep(0)
    dcsync = RAW_DCSYNC["args"]

    decision = asyncio.run(mt._engagement_issue_decision(
        dcsync["command"], dcsync["parameters"], dcsync["callback_display_id"], precard=True))
    forge = ROWS["run2-1477"]["args"]
    hand_built = asyncio.run(mt._engagement_issue_decision(
        forge["command"], forge["parameters"], forge["callback_display_id"], precard=True))

    assert decision.refusal == "" and decision.hop is None and bound == []
    assert hand_built.refusal.startswith("[engagement-gate] Kerberos ticket command not attempted")


# --- Card-to-Accept changes: the issue-time gate still refuses, with no task ----------------------------------------

@pytest.mark.parametrize("change", ["rights-removed", "callback-dead", "failure-count-reached"])
def test_a_change_between_card_and_accept_is_still_refused_at_issue(monkeypatch, tmp_path, change):
    mt, split = _client(monkeypatch, tmp_path)
    row, callback = (RAW_DCSYNC, 13) if change == "rights-removed" else (WHOAMI, 14)
    if change == "rights-removed":
        _graph(mt, ["generic-write:computer:ws03", "ds-replication-rights:child.lab.local"])
        after = lambda: _graph(mt, ["generic-write:computer:ws03"])          # a later refresh no longer sees it
        refusal = "[engagement-precheck] DCSync of child.lab.local not attempted"
    elif change == "callback-dead":
        liveness = _dead_after(mt, monkeypatch, dead=False)
        after = lambda: liveness.update(dead=True)
        refusal = "STOP — callback 14 is not taskable: dead"
    else:
        after = lambda: _failed_twice(mt)
        refusal = "has already failed 2 times"

    run = asyncio.run(_run(mt, split, _script(row, callback, "child.lab.local"), before_decision=after))

    assert len(run.cards) == 1 and run.issued == []
    [result] = _tool_results(run)
    assert refusal in result, result[:600]


# --- No writes before approval; the DCSync block counts once per refused proposal ----------------------------------

def _watch_writes(mt, monkeypatch):
    """Count, during each call of the check before the card only, every write it must not make."""
    from ai.langgraph import mythic_tools as package_mythic_tools

    seen = {"ledger": 0, "facts": 0, "marker": 0, "file": 0, "task": 0, "seed": 0, "state_changed": 0}
    active = {"on": False}
    store = mt._ledger_store()
    real_apply = store.apply

    def apply(*args, **kwargs):
        seen["ledger"] += active["on"]
        return real_apply(*args, **kwargs)
    monkeypatch.setattr(store, "apply", apply)
    for name, key in (("_ledger_commit_facts", "facts"), ("_persist_autonomous_objective_seed", "seed"),
                      ("_ensure_registered_file_available", "file")):
        real = getattr(mt, name)

        def counted(*args, _real=real, _key=key, **kwargs):
            seen[_key] += active["on"]
            return _real(*args, **kwargs)
        setattr(mt, name, counted)
    real_event_log = package_mythic_tools.mythic.send_event_log_message

    async def marker(*args, **kwargs):  # Sage writes no engagement marker; no Mythic event-log write either
        seen["marker"] += active["on"]
        return await real_event_log(*args, **kwargs)
    monkeypatch.setattr(package_mythic_tools.mythic, "send_event_log_message", marker)
    real_issue = package_mythic_tools.mythic.issue_task

    async def issue(*args, **kwargs):
        seen["task"] += active["on"]
        return await real_issue(*args, **kwargs)
    monkeypatch.setattr(package_mythic_tools.mythic, "issue_task", issue)
    real_check = mt._raw_task_precard_refusal

    def issue_state():
        return (mt._pending_engagement_hop, mt._pending_task_backed_transition,
                json.dumps(getattr(mt, "_operator_collection_request", None), sort_keys=True, default=str))

    async def check(prepared):
        before = issue_state()
        active["on"] = True
        try:
            return await real_check(prepared)
        finally:
            active["on"] = False
            seen["state_changed"] += issue_state() != before
    mt._raw_task_precard_refusal = check
    return seen


@pytest.mark.parametrize("row_id", ["run2-1477", "run2-1499", "c3-3018", "clean-975"])
def test_the_check_before_the_card_writes_nothing_and_counts_a_dcsync_block_once(monkeypatch, tmp_path, row_id):
    callback, domain, _refusal = ROW_TARGETS[row_id]
    mt, split = _client(monkeypatch, tmp_path)
    mt._pending_engagement_hop = ("sentinel", "kept", NOW)       # issue-time state from an earlier task
    seen = _watch_writes(mt, monkeypatch)

    run = asyncio.run(_run(mt, split, _script(ROWS[row_id], callback, domain), decision=None))

    assert run.cards == [] and run.issued == []
    assert seen == {"ledger": 0, "facts": 0, "marker": 0, "file": 0, "task": 0, "seed": 0, "state_changed": 0}
    assert mt._pending_engagement_hop == ("sentinel", "kept", NOW)
    blocks = {key: count for key, count in mt._dcsync_precheck_blocks.items() if count}
    expected = {"c3-3018": {("dcsync", "child.lab.local"): 1},
                "clean-975": {("dcsync-user", "lab\\foreign$@lab.local".split("@")[-1]): 1}}.get(row_id, {})
    assert {key: count for key, count in blocks.items()} == expected, blocks


def test_a_dcsync_refused_at_issue_counts_once_and_the_check_before_the_card_adds_nothing(monkeypatch, tmp_path):
    """The shared call disabled: the issue path refuses after Accept and counts the block once."""
    monkeypatch.setattr(MythicTools, "_raw_task_precard_refusal", _no_precard_refusal)
    mt, split = _client(monkeypatch, tmp_path)

    run = asyncio.run(_run(mt, split, _script(RAW_DCSYNC, 13, "child.lab.local")))

    assert len(run.cards) == 1 and run.issued == []
    assert mt._dcsync_precheck_blocks == {("dcsync", "child.lab.local"): 1}


def test_the_check_before_the_card_never_persists_the_autonomous_objective(monkeypatch, tmp_path):
    """SYNTHETIC: a Supervised-with-Autonomous-Solve session whose objective seed is not yet in the ledger. The issue
    path persists it once; the check before the card only reads it."""
    mt, _split = _client(monkeypatch, tmp_path)
    mt._autonomous_objective_seed = "Obtain domain admin of child.lab.local."
    mt._autonomous_objective_persisted = False
    persisted = []

    def persist(seed):
        persisted.append(seed)
        mt._autonomous_objective_persisted = True     # what the real write records
    mt._persist_autonomous_objective_seed = persist
    dcsync = RAW_DCSYNC["args"]

    precard = asyncio.run(mt._engagement_issue_decision(
        dcsync["command"], dcsync["parameters"], dcsync["callback_display_id"], precard=True))
    assert precard.refusal.startswith("[engagement-precheck]") and persisted == []
    asyncio.run(mt._engagement_issue_decision(dcsync["command"], dcsync["parameters"], dcsync["callback_display_id"]))
    assert persisted == ["Obtain domain admin of child.lab.local."]


# --- The collection refusals (in flight, graph already built) and an allowed collection ----------------------------

SHARPHOUND = {"tool": ISSUE, "args": {"command": "execute_assembly", "callback_display_id": 14, "parameters": {
    "assembly_name": "SharpHound.exe", "assembly_arguments": "-c All --zipfilename precard.zip"}}}


def _collection_key(mt) -> str:
    """The collect-graph key the engagement gate derives for callback 14's raw SharpHound run (no scope domain)."""
    from ai.langgraph import access_reconciler

    footholds = asyncio.run(access_reconciler.reconcile_access(mt, NOW))
    view = mt._ledger_view()
    state = es.EngagementState(objective="", footholds=footholds, hops=list(view.hops),
                               graph_facts=list(view.graph_facts), engagement_id=mt._eng_key(), runtime_scope=True)
    foothold = next(f for f in footholds if str(f.callback_id) == "14")
    key = es.collection_target_key(state, foothold, "")
    assert key
    return key


def _in_flight(mt, monkeypatch) -> None:
    """SYNTHETIC: callback 14's collection is already running as Mythic task 30 (Mythic's task read stubbed)."""
    from ai.langgraph import mythic_tools as package_mythic_tools

    key = _collection_key(mt)
    mt._collection_in_flight[key] = {"kind": "collect-graph", "key": key, "task_id": "30", "callback_id": "14"}

    async def tasks(*_args, **_kwargs):
        return [{"display_id": 30, "status": "processing", "completed": False}]
    monkeypatch.setattr(package_mythic_tools.mythic, "get_all_tasks", tasks)


def _graph_built(mt, monkeypatch) -> None:
    """SYNTHETIC: a verified graph for callback 14's access level, ingested from its own collection (task 12)."""
    key = _collection_key(mt)
    proof = ingest_proof(mt._require_ledger_binding().engagement_key, task_id="12", job_id="job-12", callback_id="14")
    achieved = es.record_hop_result(
        es.EngagementState(objective="", engagement_id=mt._eng_key(), runtime_scope=True), "collect-graph", key,
        "achieved", {"source": "ingest_collection", "graph_verified": True}, NOW, proof_envelope=proof)
    seed_ledger(mt, hops=achieved.hops)
    _graph(mt, ["generic-write:computer:ws03", "domain-collected:child.lab.local"])


@pytest.mark.parametrize("state, refusal", [
    ("none", None),
    ("in-flight", "[engagement-gate] skipped: graph collection is already in-flight"),
    ("graph-built", "[engagement-gate] skipped: graph already built"),
])
def test_a_raw_collection_is_refused_before_the_card_only_when_the_issue_path_would(monkeypatch, tmp_path, state,
                                                                                    refusal):
    mt, split = _client(monkeypatch, tmp_path)
    if state == "in-flight":
        _in_flight(mt, monkeypatch)
    elif state == "graph-built":
        _graph_built(mt, monkeypatch)

    run = asyncio.run(_run(mt, split, _script(SHARPHOUND, 14, "child.lab.local")))

    if refusal is None:                       # must-survive 2: an allowed collection is carded once and runs once
        _carded_once_and_ran_once(run)
    else:
        assert run.cards == [] and run.issued == [] and _tool_results(run) == []
        assert refusal in _later_inputs_text(run, 2), _later_inputs_text(run, 2)[-1200:]
        assert mt._pending_task_backed_transition is None
    if state == "in-flight":
        assert mt._collection_in_flight                  # a task-backed marker is kept, not invalidated


# --- Must-survive 5: an error in the check leaves the call to its card -------------------------------------------

_REAL_DECISION = MythicTools._engagement_issue_decision


async def _decision_raises_before_the_card(self, command, parameters, callback, *, precard=False):
    if precard:
        raise RuntimeError("synthetic pre-card failure")
    return await _REAL_DECISION(self, command, parameters, callback)


async def _check_raises(self, prepared):
    raise RuntimeError("synthetic check failure")


@pytest.mark.parametrize("where", ["decision", "whole-check"])
@pytest.mark.parametrize("row", ["dcsync", "forge"])
def test_an_error_in_the_check_before_the_card_leaves_the_call_to_its_card(monkeypatch, tmp_path, where, row):
    if where == "decision":
        monkeypatch.setattr(MythicTools, "_engagement_issue_decision", _decision_raises_before_the_card)
    else:
        monkeypatch.setattr(MythicTools, "_raw_task_precard_refusal", _check_raises)
    mt, split = _client(monkeypatch, tmp_path)
    script = (_script(RAW_DCSYNC, 13, "child.lab.local") if row == "dcsync"
              else _script(ROWS["run2-1499"], 14, "lab.local"))

    run = asyncio.run(_run(mt, split, script))

    assert len(run.cards) == 1 and run.issued == []
    [result] = _tool_results(run)
    assert result.startswith("[engagement-"), result[:200]
    assert sum(mt._dcsync_precheck_blocks.values()) == (1 if row == "dcsync" else 0)


# --- O8: an enrolled executable invocation that already failed construction -------------------------------------

def test_an_enrolled_invocation_that_already_failed_construction_is_refused_before_the_card(tmp_path, monkeypatch):
    """SYNTHETIC enrolled Certify (the executable-contract fixture): once an equivalent enrolled invocation has failed
    construction, the issue path's breaker refuses it; the check before the card returns the same text, and nothing
    before that failure is refused. Checked at the shared function, on the prepared call."""
    from tests.test_executable_invocation_integration import _fixture

    client, _descriptor, _root, _rows, _by_uuid = _fixture(tmp_path, monkeypatch)
    client._deferred_task_receipt = None
    prepared = asyncio.run(client._prepare_supervised_issue_action({
        "command": "execute_assembly", "callback_display_id": 7,
        "parameters": "Certify.exe enum-cas --filter-vulnerable"}))
    assert asyncio.run(client._raw_task_precard_refusal(prepared)) is None

    checks = asyncio.run(client._issue_path_task_checks(prepared["command"], prepared["parameters"], 7))
    assert checks.executable_binding is not None and checks.refusal == ""
    client._enrolled_construction_failures.add(checks.fail_key)

    refusal = asyncio.run(client._raw_task_precard_refusal(prepared))
    assert refusal and refusal.startswith("STOP — equivalent enrolled executable invocation for 'execute_assembly'")
    assert asyncio.run(client._issue_path_task_checks(prepared["command"], prepared["parameters"], 7)).refusal == \
        refusal


# --- The prepared binding's registered-file selection (span 975 / card 795 / span 998) -----------------------------

FILES = json.loads(
    (Path(__file__).parent / "fixtures/model_input_boundaries/precard_file_selections.json").read_text())
FILE_ROW = FILES["rows"][0]
CARD_795 = FILE_ROW["card_795"]
IDENTITY = {"id": 41, "agent_file_id": "inert-file-41", "filename_utf8": "mimikatz.exe",
            "md5": "inert-md5", "sha1": "inert-sha1", "complete": True}
FILE_REFUSAL = "registered file selection 'mimikatz.exe' for 'execute_pe' cannot be approved as proposed"


def _file_client(monkeypatch, tmp_path, *, choices=()):
    """`_client` plus, SYNTHETIC: BloodHound shows a controlled principal's replication right on lab.local, so the
    recorded DCSync passes the engagement gate and only the file selection is in question. Mythic answers execute_pe
    with the recorded schema (a control fills pe_name's `choices`). INERT doubles that record: Mythic's file metadata
    (`state["identity"]` by exact name), file registration (`ensure_tool_uploaded`) and, from `_client`, task issue."""
    mt, split = _client(monkeypatch, tmp_path)
    _graph(mt, ["generic-write:computer:ws03", "ds-replication-rights:lab.local"])
    schema = copy.deepcopy(FILES["schema"])
    for row in schema:
        if row["name"] == "pe_name":
            row["choices"] = list(choices)
    mt._fetch_command_schema = lambda command, callback_display_id, **kw: asyncio.sleep(
        0, result=copy.deepcopy(schema) if command == "execute_pe" else [])
    state = {"identity": dict(IDENTITY), "uploads": []}

    async def find(name):
        identity = state["identity"]
        return copy.deepcopy(identity) if identity and identity["filename_utf8"] == name else None

    async def register(name):
        state["uploads"].append(name)
        return json.dumps({"status": "uploaded", "file_uuid": "inert-upload"})
    mt._find_uploaded_file_by_name = find
    mt.ensure_tool_uploaded = register
    return mt, split, state


def _file_row(**parameters) -> dict:
    row = copy.deepcopy(FILE_ROW)
    if parameters:
        row["args"]["parameters"] = parameters
    return row


def _preparation_notes(run) -> list[str]:
    """Every pre-card refusal note the worker's next input carries."""
    import re
    return re.findall(r"Approval was not requested: (.+)", _later_inputs_text(run, 2))


def test_the_recorded_schema_is_the_one_card_795_was_prepared_against():
    from ai.langgraph.mythic_tools import _task_schema_digest

    assert _task_schema_digest(FILES["schema"]) == FILES["schema_digest"] == CARD_795["binding"]["schema_digest"]
    assert {row["parameter_group_name"] for row in FILES["schema"]} == {"Default", "New PE"}
    assert set(FILE_ROW["args"]["parameters"]) == {"pe_name", "pe_arguments"}


def test_the_recorded_file_selection_mismatch_is_refused_before_the_card(monkeypatch, tmp_path):
    mt, split, state = _file_client(monkeypatch, tmp_path)
    seen = _watch_writes(mt, monkeypatch)

    run = asyncio.run(_run(mt, split, _script(FILE_ROW, 14, "lab.local")))

    assert run.cards == [], [card.get("description") for card in run.cards]
    assert run.issued == [] and _tool_results(run) == [] and state["uploads"] == []
    assert seen == {"ledger": 0, "facts": 0, "marker": 0, "file": 0, "task": 0, "seed": 0, "state_changed": 0}
    # The worker reads this specific refusal, and no other, in its next model input.
    notes = _preparation_notes(run)
    assert notes and all(note.startswith(FILE_REFUSAL) for note in notes), notes


def test_without_the_file_selection_check_the_recorded_proposal_is_carded_then_refused_after_accept(
        monkeypatch, tmp_path):
    """The behavior at `eab6ea4`, and again with only the new comparison disabled: card 795's arguments and binding,
    Accept, span 998's refusal, no task. `raising=False` keeps this runnable on a tree without the comparison."""
    monkeypatch.setattr(MythicTools, "_prepared_file_selection_precard_refusal", _no_precard_refusal, raising=False)
    mt, split, state = _file_client(monkeypatch, tmp_path)

    run = asyncio.run(_run(mt, split, _script(FILE_ROW, 14, "lab.local")))

    assert len(run.cards) == 1 and run.before.issued == []
    card_args = run.cards[0]["data"]["arguments"]
    assert card_args["parameters"] == CARD_795["parameters"]
    assert card_args["visibility_context"]["_sage_prepared_binding"] == CARD_795["binding"]
    assert run.issued == [] and state["uploads"] == []
    assert _tool_results(run) == [FILE_ROW["span_998"]]


def _issued_as_carded(run) -> dict:
    """One card and one task; the task is the card's command, parameters and declared group, exactly."""
    _carded_once_and_ran_once(run)
    card_args = run.cards[0]["data"]["arguments"]
    [issued] = run.issued
    parameters = issued["parameters"]
    parameters = json.loads(parameters) if isinstance(parameters, str) else parameters
    binding = card_args["visibility_context"]["_sage_prepared_binding"]
    assert (issued["command_name"], parameters, issued["callback_display_id"], issued["parameter_group"]) == (
        card_args["command"], card_args["parameters"], card_args["callback_display_id"], binding["group"])
    return binding


@pytest.mark.parametrize("spelling", ["schema-names", "cli-names"])
def test_a_registered_file_the_schema_lists_is_carded_once_and_issued_as_shown(monkeypatch, tmp_path, spelling):
    """SYNTHETIC control: pe_name's choices list the file, so preparation binds its identity. The recorded spelling and
    card 795's CLI spelling card the same action, and Accept issues exactly that."""
    mt, split, state = _file_client(monkeypatch, tmp_path, choices=("mimikatz.exe",))
    row = _file_row(**CARD_795["parameters"]) if spelling == "cli-names" else FILE_ROW

    run = asyncio.run(_run(mt, split, _script(row, 14, "lab.local")))

    binding = _issued_as_carded(run)
    assert run.cards[0]["data"]["arguments"]["parameters"] == CARD_795["parameters"]
    assert binding["file"] == IDENTITY and binding["group"] is None
    assert state["uploads"] == []


def test_a_fileless_selection_on_the_same_schema_is_carded_once_and_issued(monkeypatch, tmp_path):
    """SYNTHETIC near-match: a pe_name without a file extension is not a by-name file selection, so the binding records
    no file and the issue path reads none. A null file alone is not a mismatch."""
    mt, split, state = _file_client(monkeypatch, tmp_path)
    row = _file_row(pe_name="mimikatz", pe_arguments=FILE_ROW["args"]["parameters"]["pe_arguments"])

    run = asyncio.run(_run(mt, split, _script(row, 14, "lab.local")))

    binding = _issued_as_carded(run)
    assert binding["file"] is None and state["uploads"] == []


def test_an_inline_file_action_is_carded_once_and_issued_with_its_file_group(monkeypatch, tmp_path):
    """SYNTHETIC control: inline_assembly selecting one complete operator upload by Mythic file UUID binds that file as
    an inline file (its own identity check), not a by-name selection. Mythic's file metadata and bytes are inert."""
    mt, split = _client(monkeypatch, tmp_path)
    file_uuid = "11111111-2222-4333-8444-555555555555"
    schema = [
        {"name": "assembly_name", "cli_name": "Assembly", "type": "ChooseOne", "parameter_group_name": "Default",
         "required": True, "default_value": "", "choices": ["SharpHound.exe"]},
        {"name": "assembly_arguments", "cli_name": "Arguments", "type": "String", "parameter_group_name": "Default",
         "required": False, "default_value": "", "choices": []},
        {"name": "assembly_file", "cli_name": "AssemblyFile", "type": "File", "parameter_group_name": "New Assembly",
         "required": True, "default_value": "", "choices": []},
    ]
    mt._fetch_command_schema = lambda command, callback_display_id, **kw: asyncio.sleep(
        0, result=copy.deepcopy(schema) if command == "inline_assembly" else [])

    async def metadata(agent_file_id):
        return {"id": 88, "agent_file_id": file_uuid, "filename_utf8": "SharpDPAPI.exe", "md5": "file-md5",
                "sha1": "file-sha1", "complete": True, "deleted": False, "is_payload": False,
                "is_download_from_agent": False} if agent_file_id == file_uuid else None
    mt._get_file_metadata = metadata
    mt._download_registered_file_bytes_bounded = lambda *a, **k: asyncio.sleep(
        0, result=b"unknown SharpDPAPI fixture bytes")
    row = {"tool": ISSUE, "args": {"command": "inline_assembly", "callback_display_id": 14, "timeout": 60,
                                   "parameters": {"assembly_file": file_uuid, "assembly_arguments": "triage"}}}

    run = asyncio.run(_run(mt, split, _script(row, 14, "child.lab.local")))

    binding = _issued_as_carded(run)
    assert binding["group"] == "New Assembly" and binding["file"]["agent_file_id"] == file_uuid


@pytest.mark.parametrize("change", ["identity-replaced", "file-removed"])
def test_a_registered_file_that_changes_only_after_the_card_is_still_refused_at_issue(monkeypatch, tmp_path, change):
    """SYNTHETIC: the listed file's Mythic identity changes between the card and Accept; the check before the card had
    nothing to refuse, and the issue path still stops before any task or registration."""
    mt, split, state = _file_client(monkeypatch, tmp_path, choices=("mimikatz.exe",))
    replaced = {**IDENTITY, "id": 42, "agent_file_id": "inert-file-42", "md5": "new-md5", "sha1": "new-sha1"}

    def after():
        state["identity"] = replaced if change == "identity-replaced" else None

    run = asyncio.run(_run(mt, split, _script(FILE_ROW, 14, "lab.local"), before_decision=after))

    assert len(run.cards) == 1 and run.issued == [] and state["uploads"] == []
    assert _tool_results(run) == ["STOP — registered file identity changed after approval"]
