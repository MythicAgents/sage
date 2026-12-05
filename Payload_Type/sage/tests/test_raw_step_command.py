"""A supervised raw step runs the one command its brief names.

Both model-output boundaries, through the built graph with the precard rows' synthetic callbacks 13 (DC01) and 14
(WS02): the Supervisor's `command` at the brief check, and the worker's raw call at the step scope. Callback 14's
loaded commands are the recorded callback-2 set in `raw_step_commands.json`; the brief, operator input and calls below
are synthetic variations of that file's request-7 row (labelled), so they check code given a shape, not model choice.
"""

import json

import pytest

from ai.langgraph import step_bounds as sb
from tests.test_model_input_boundaries import RAW, _loaded_surface, _raw_step, _refused_commands, no_network  # noqa: F401
from tests.test_precard_raw_task_refusals import _carded_once_and_ran_once

ROW = next(row for row in RAW["rows"] if row["id"] == "r7-d9-task7")
PROMPT = RAW["operator_inputs"]["request_7"]
LIST_SHARE = {"command": "powerpick", "parameters": "Get-ChildItem \\\\DC02.CHILD.LAB.LOCAL\\C$",
              "callback_display_id": 14}


def _brief(**fields) -> dict:
    return {**ROW["brief"], **fields}


def _delegated(run) -> dict:
    """The brief Sage stored on the step's delegation, as the worker's scope reads it."""
    messages = run.values.get("mythic_operator_messages", [])
    return next(m.additional_kwargs["_handoff_brief"] for m in messages
                if isinstance(getattr(m, "additional_kwargs", None), dict) and "_handoff_brief" in m.additional_kwargs)


def _scope_text(run) -> str:
    return next(str(m.content) for inputs in run.fake.inputs for m in inputs if "<step_scope>" in str(m.content))


# --- red/green/red: the recorded net_dclist call under a powerpick step ---------------------------------------------

def test_the_recorded_other_command_is_removed_before_a_card_and_the_supervisor_may_rescope(monkeypatch, tmp_path,
                                                                                          no_network):
    run = _raw_step(monkeypatch, tmp_path, ROW["brief"], ROW["call"], PROMPT)

    assert run.cards == [] and run.issued == []
    [event] = run.model._request_event_ledger.actual_events(kind="scope_rejected", phase="rejected")
    metadata = dict(event.metadata)
    assert (metadata["proposal_action"], metadata["proposal_form"], metadata["kind"]) == (
        "net_dclist", "command", sb.NOT_OFFERED)
    assert metadata["scope_signature"] == "tools:issue_task_and_waitfor_task_output;command:powerpick"
    assert "Command: powerpick." in _scope_text(run)
    [outcome] = run.outcomes
    assert outcome["status"] == sb.StepStatus.REJECTED_BY_SCOPE.value
    assert "`net_dclist` is not this step's command" in outcome["detail"]


def test_without_the_command_check_the_recorded_call_is_carded(monkeypatch, tmp_path, no_network):
    """Sensitivity: the same replay with the step scope's command check removed cards net_dclist again."""
    monkeypatch.setattr(sb, "_command_violation", lambda *args, **kwargs: "")

    run = _raw_step(monkeypatch, tmp_path, ROW["brief"], ROW["call"], PROMPT)

    _carded_once_and_ran_once(run)
    assert run.issued[0]["command_name"] == "net_dclist"


# --- the worker's call: accepted equivalents and rejected near-matches ---------------------------------------------

@pytest.mark.parametrize("command, call, issued", [
    ("powerpick", {**LIST_SHARE, "command": "Powerpick"}, "powerpick"),                       # letter case
    ("shell", {"command": "run", "parameters": "dir C:\\Users", "callback_display_id": 14}, "shell"),  # Sage's rewrite
], ids=["letter-case", "run-issued-as-shell"])
def test_a_call_the_issue_path_issues_as_the_steps_command_is_carded_once(monkeypatch, tmp_path, no_network, command,
                                                                          call, issued):
    run = _raw_step(monkeypatch, tmp_path, _brief(command=command), call, PROMPT, live_lookup=True)

    _carded_once_and_ran_once(run)
    assert run.issued[0]["command_name"] == issued and _refused_commands(run) == []


def test_a_name_equal_only_under_the_issue_paths_key_is_refused_by_preparation_as_not_loaded(monkeypatch, tmp_path,
                                                                                             no_network):
    """`execute-assembly` keys as `execute_assembly`, so the step scope passes it; the issue path's live lookup does
    not fold hyphens, finds no such loaded command, and preparation refuses it before a card."""
    call = {"command": "execute-assembly", "parameters": {"Assembly": "Seatbelt.exe", "Arguments": ""},
            "callback_display_id": 14}

    run = _raw_step(monkeypatch, tmp_path, _brief(command="execute_assembly"), call, PROMPT, live_lookup=True)

    assert run.cards == [] and run.issued == [] and _refused_commands(run) == []
    assert any("execute-assembly" in str(m.content) and "[task preparation] Approval was not requested" in str(m.content)
               for m in run.values.get("mythic_operator_messages", []))


@pytest.mark.parametrize("command, call, refused", [
    ("powerpick", {**LIST_SHARE, "command": "powershell"}, "powershell"),
    ("execute_pe", {"command": "execute_assembly", "parameters": {"Assembly": "Seatbelt.exe", "Arguments": ""},
                    "callback_display_id": 14}, "execute_assembly"),
    ("run", {"command": "run", "parameters": "dir C:\\Users", "callback_display_id": 14}, "run"),
], ids=["powershell-for-powerpick", "execute_assembly-for-execute_pe", "run-that-sage-issues-as-shell"])
def test_another_loaded_command_never_reaches_a_card(monkeypatch, tmp_path, no_network, command, call, refused):
    run = _raw_step(monkeypatch, tmp_path, _brief(command=command), call, PROMPT)

    assert run.cards == [] and run.issued == []
    assert _refused_commands(run) == [refused]
    if command == "run":
        assert "Sage would issue it as `shell`" in run.outcomes[0]["detail"]


# --- the Supervisor's brief: accepted forms and rejected near-matches ----------------------------------------------

@pytest.mark.parametrize("written", ["`powerpick`", "  Powerpick ", "POWERPICK",
                                     "powerpick Get-ChildItem \\\\DC02.CHILD.LAB.LOCAL\\C$"],
                         ids=["backticks", "whitespace-and-case", "upper", "with-arguments"])
def test_a_brief_command_is_admitted_as_its_loaded_name(monkeypatch, tmp_path, no_network, written):
    run = _raw_step(monkeypatch, tmp_path, _brief(command=written), LIST_SHARE, PROMPT)

    assert [phase for phase, _ in run.briefs] == ["accepted"], run.briefs
    assert _delegated(run)["command"] == "powerpick"     # the loaded spelling; arguments are never stored
    [event] = run.model._request_event_ledger.actual_events(kind="brief")
    assert "Get-ChildItem" not in event.content + json.dumps(dict(event.metadata))
    _carded_once_and_ran_once(run)


@pytest.mark.parametrize("fields, error", [
    ({}, "missing required field(s): command"),
    ({"command": ""}, "missing required field(s): command"),
    ({"command": "issue_task_and_waitfor_task_output"}, "is a tool, not a payload command"),
    ({"command": "dcsync-krbtgt"}, "is a catalog procedure"),
    ({"command": "net_view"}, "`net_view` is not loaded on callback 14"),
    ({"command": "whoami", "allowed_tools": ["download_tool"], "callback_display_id": None, "targets": None},
     "names a command"),
    ({"command": "whoami", "allowed_tools": None, "allowed_capabilities": ["control_plane"]}, "names a command"),
], ids=["absent", "empty", "tool-name", "catalog-procedure", "not-loaded", "download-step", "control-plane-step"])
def test_a_brief_whose_command_cannot_be_its_one_command_is_refused_before_dispatch(monkeypatch, tmp_path,
                                                                                  no_network, fields, error):
    brief = {key: value for key, value in {**ROW["brief"], **fields}.items() if value is not None}
    if "command" not in fields:
        brief.pop("command")

    run = _raw_step(monkeypatch, tmp_path, brief, None, PROMPT, decision=None)

    assert run.briefs and run.briefs[0][0] == "rejected" and error in run.briefs[0][1], run.briefs
    assert run.cards == [] and run.issued == [] and run.before.worker_calls == 0


def test_an_unread_command_list_leaves_the_loaded_check_to_task_preparation(monkeypatch, tmp_path, no_network):
    """SYNTHETIC: Mythic's loaded-command read fails, so admission cannot tell; the brief is admitted and its
    command still binds the step."""
    from ai.langgraph import mythic_tools as package_mythic_tools

    async def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic Mythic outage")

    run = _raw_step(monkeypatch, tmp_path, _brief(command="net_view"), {**LIST_SHARE}, PROMPT, decision=None,
                    surface=lambda: monkeypatch.setattr(package_mythic_tools.mythic, "execute_custom_query",
                                                        unavailable))

    assert [phase for phase, _ in run.briefs] == ["accepted"], run.briefs
    assert _delegated(run)["command"] == "net_view"
    assert run.cards == [] and _refused_commands(run) == ["powerpick"]


# --- a refused command names what the callback loads; nothing else changes ------------------------------------------

LISTING = f"; loaded on callback 14: {', '.join(sorted(RAW['loaded_commands']))}"
MISSING = ("missing required field(s): command; a supervised Mythic_Operator step must name its callback, targets, what "
           "its one guarded action may use (catalog procedures or tools), the one payload command it runs when its "
           "allowed_tools include `issue_task_and_waitfor_task_output`, and its expected result (a step whose "
           "allowed_tools are only `download_tool` acts on no callback or target and names neither), or set "
           "allowed_capabilities to [`control_plane`] for a step that only reads Mythic or BloodHound records")


def _counted(monkeypatch, reads: list, outage: bool = False):
    """The recorded callback-14 surface, counting each loaded-command query; `outage` makes Mythic fail instead."""
    from ai.langgraph import mythic_tools as package_mythic_tools
    from tests.test_model_input_boundaries import _counted_loaded_surface

    def install():
        if not outage:
            return _counted_loaded_surface(monkeypatch, RAW["loaded_commands"], reads)

        async def unavailable(client, query, variables=None, **kwargs):
            if "CallbackLoadedCommandSurface" in query:
                reads.append((variables or {}).get("display_id"))
            raise RuntimeError("synthetic Mythic outage")

        monkeypatch.setattr(package_mythic_tools.mythic, "execute_custom_query", unavailable)
    return install


@pytest.mark.parametrize("fields, error", [
    ({"command": None}, MISSING),
    ({"command": "issue_task_and_waitfor_task_output"},
     "command: `issue_task_and_waitfor_task_output` is a tool, not a payload command; name the one command the step "
     "runs through `issue_task_and_waitfor_task_output`"),
    ({"command": "dcsync-krbtgt"}, "command: `dcsync-krbtgt` is a catalog procedure; name it in allowed_capabilities "
                                   "instead"),
], ids=["missing", "tool-name", "catalog-procedure"])
@pytest.mark.parametrize("outage", [False, True], ids=["read", "failed-read"])
def test_each_raw_command_refusal_lists_the_loaded_commands_only_when_they_were_read(monkeypatch, tmp_path, no_network,
                                                                                     fields, error, outage):
    """SYNTHETIC variations of the request-7 row: every refusal of a raw step's command ends with the callback's
    loaded commands once Mythic answered, and is today's text exactly when the read failed."""
    reads: list = []
    brief = {key: value for key, value in {**ROW["brief"], **fields}.items() if value is not None}

    run = _raw_step(monkeypatch, tmp_path, brief, None, PROMPT, decision=None, surface=_counted(monkeypatch, reads,
                                                                                                 outage))

    assert run.briefs == [("rejected", error + ("" if outage else LISTING))], run.briefs
    assert reads == [14]
    assert run.cards == [] and run.issued == [] and run.before.worker_calls == 0


@pytest.mark.parametrize("fields", [
    {"command": "whoami", "allowed_tools": ["download_tool"], "callback_display_id": None, "targets": None},
    {"command": "whoami", "allowed_tools": None, "allowed_capabilities": ["control_plane"]},
], ids=["download-step", "control-plane-step"])
def test_a_command_on_a_step_that_is_not_raw_is_refused_without_a_listing(monkeypatch, tmp_path, no_network, fields):
    """SYNTHETIC: the wrong-class refusal is not about a raw step's command, so it lists nothing."""
    brief = {key: value for key, value in {**ROW["brief"], **fields}.items() if value is not None}

    run = _raw_step(monkeypatch, tmp_path, brief, None, PROMPT, decision=None)

    assert run.briefs and run.briefs[0][0] == "rejected" and "names a command" in run.briefs[0][1], run.briefs
    assert "loaded on callback" not in run.briefs[0][1]


@pytest.mark.parametrize("fields", [
    {"allowed_tools": None, "allowed_capabilities": ["control_plane"], "callback_display_id": None, "targets": None},
    {"allowed_tools": ["download_tool"], "callback_display_id": None, "targets": None},
], ids=["control-plane-step", "download-step"])
def test_a_step_that_is_not_raw_and_names_no_command_reads_no_loaded_commands(monkeypatch, tmp_path, no_network,
                                                                              fields):
    """SYNTHETIC: only a raw step (or a named command) reads the callback's loaded commands before the check."""
    reads: list = []
    brief = {key: value for key, value in {**ROW["brief"], **fields}.items() if value is not None}
    brief.pop("command")

    _raw_step(monkeypatch, tmp_path, brief, None, PROMPT, decision=None, surface=_counted(monkeypatch, reads))

    assert reads == []


@pytest.mark.parametrize("lane, command, read", [
    ("supervised_workflow", "", True),
    ("conversation", "", False),
    ("autonomous_objective", "", False),
    ("", "", False),
    ("conversation", "whoami", True),
    ("autonomous_objective", "whoami", True),
], ids=["supervised-no-command", "conversation-no-command", "autonomous-no-command", "no-lane-no-command",
        "conversation-command", "autonomous-command"])
def test_a_raw_step_without_a_command_is_read_only_in_the_lane_that_refuses_it(lane, command, read):
    """SYNTHETIC model and client: the Supervisor's read before the brief check. A named command is read in every lane,
    as before; a raw step with no command only in the ordinary supervised lane."""
    import asyncio
    from types import SimpleNamespace

    from ai.langgraph.model import Model, _TurnAuthorityToolMiddleware

    reads: list = []

    async def fetch(callback):
        reads.append(callback)
        return "apollo", [], ""

    model = SimpleNamespace(mythic_client=SimpleNamespace(_fetch_live_command_surface=fetch), state={},
                            _request_contract=SimpleNamespace(lane=SimpleNamespace(value=lane)))
    model._brief_check_lane = lambda: Model._brief_check_lane(model)
    args = {"callback_display_id": "14", "allowed_tools": ["issue_task_and_waitfor_task_output"], "command": command}

    asyncio.run(_TurnAuthorityToolMiddleware(model, agent_name="Supervisor")._read_brief_callback_commands(
        SimpleNamespace(tool_call={"name": "transfer_to_Mythic_Operator", "args": args})))

    assert reads == ([14] if read else [])
