"""The operation lifetime check, offline: its gates, pass rules and dry-run expectation read synthetic run files
(labelled per test), its reply readers read the rendered texts' shapes, and its database selection restores the
installed `.env` byte for byte.

The rehearsal of its in-container fixture program through Sage's real stores lives in Sage's own suite
(`test_operation_lifetime.py`); the live dry run on dev is what proves the readers against the deployment."""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / file)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


CHECK = _load("check_operation_lifetime_under_test", "check_operation_lifetime.py")
MODEL = CHECK._coi().MODEL

# Synthetic digests standing for the values a run reads.
UUID, MARKER, EARLIER, OLD = "d-uuid", "d-marker", "d-earlier", "d-old-marker"
LEGACY_KEY, CURRENT_KEY, EARLIER_KEY = "d-legacy-key", "d-current-key", "d-earlier-key"
C_THREAD, B_OLD_THREAD, B_THREAD = "d-c-thread", "d-b-old-thread", "d-b-thread"


def _stub(**flags):
    return {"model": MODEL, "placeholder_key": True, "label_a": False, "label_b": False, **flags}


def _turn(stub=None, **fields):
    base = {"status": "complete", "reply": True, "cards": 0, "flags": {"refusal": False, "old_state_notice": False,
                                                                       "restored_notice": False}, "stub": stub or []}
    return {**base, **fields}


def _state(key, hops, **flags):
    return {"key": key, "hops": hops, "key_names_current_uuid": False, "key_names_marker": False, "objective": False,
            "legacy_notice": False, "unavailable": False, **flags}


def _report(**flags):
    return {"witness": False, "replay": False, "uuid_shown": False, "unavailable": False, "legacy_notice": False,
            **flags}


def _restart(at):
    return {"returncode": 0, "running": True, "synced": True, "at": at, "started": at + 1}


def passing_run(dry_run=False):
    """Synthetic: the shape a passing attempt on the branch records."""
    witness = {"scope": MARKER, "scope_kind": None, "task": 26, "source": "d-src", "witness": "d-wit",
               "witness_request": True, "withdrawn": 0}
    converted = {**witness, "scope": UUID, "scope_kind": "operation"}
    replayed = {**converted, "witness": "d-wit-replay", "witness_request": False}
    upgrade_before = {"ledger": [{"id": 1, "key": LEGACY_KEY, "marker": MARKER, "operation_uuid": None, "hops": 23}],
                      "reports": [witness], "chats": {"c": {"status": "active", "thread": C_THREAD,
                                                            "operation_uuid": None, "engagement": MARKER,
                                                            "checkpoints": 3}, "b": None},
                      "owners": {"c": None, "b": None}}
    upgrade_after = {"ledger": [{"id": 1, "key": LEGACY_KEY, "marker": MARKER, "operation_uuid": UUID, "hops": 23}],
                     "reports": [converted], "chats": {"c": {"status": "active", "thread": C_THREAD,
                                                             "operation_uuid": UUID, "engagement": None}},
                     "owners": {"c": {"uuid": UUID}}}
    upgrade_final = copy.deepcopy(upgrade_after)
    upgrade_final["reports"] = [converted, replayed]
    reused = {"ledger": [{"id": 1, "key": EARLIER_KEY, "marker": MARKER, "operation_uuid": EARLIER, "hops": 23}],
              "reports": [{**converted, "scope": EARLIER}],
              "chats": {"b": {"status": "active", "thread": B_OLD_THREAD, "operation_uuid": EARLIER, "engagement": None,
                              "checkpoints": 3}},
              "owners": {"b": {"uuid": EARLIER}}}
    reused_after = {"ledger": reused["ledger"] + [{"id": 2, "key": CURRENT_KEY, "operation_uuid": UUID, "hops": 0}],
                    "chats": {"b": {"status": "active", "thread": B_THREAD, "operation_uuid": UUID}},
                    "owners": {"b": {"uuid": UUID}}}
    recall = _turn([_stub(label_a=True)])
    turns = {
        "c_label": _turn([_stub()]),
        "b_state": _turn(state=_state(CURRENT_KEY, 0, key_names_current_uuid=True)),
        "b_report": _turn(report=_report(uuid_shown=True)),
        "b_label": _turn([_stub(label_b=True)]),
        "c_state": _turn(state=_state(LEGACY_KEY, 23, key_names_marker=True)),
        "c_report": _turn(report=_report(witness=True, uuid_shown=True)),
        "c_recall": recall,
        "c_objective": _turn(),
        "c_report_replayed": _turn(report=_report(witness=True, uuid_shown=True, replay=True)),
        "c_recall_restart": copy.deepcopy(recall),
        "c_state_restart": _turn(state=_state(LEGACY_KEY, 23, key_names_marker=True, objective=True)),
        "c_report_restart": _turn(report=_report(witness=True, uuid_shown=True, replay=True)),
    }
    return {
        "dry_run": dry_run, "readiness": {"container_parity": True},
        "identity": {"branch": CHECK.BRANCH, "head": "h-branch", "dirty": False}, "dev_head": "h-dev",
        "restarts": [_restart(10), _restart(20), _restart(30), _restart(40)],
        "phases": [{"expected": e, "selected": e, "resolved": e} for e in ("reused", "upgrade", "upgrade", "original")],
        "identity_read": {"uuid_ok": True, "marker_ok": True, "uuid": UUID, "marker": MARKER},
        "native_deployed": True,
        "fixture_identities": {"earlier_uuid": EARLIER, "old_marker": OLD, "earlier_scope": EARLIER},
        "prepared": {"upgrade": upgrade_before, "reused": reused, "upgrade_read_before_selected": True,
                     "reused_read_before_selected": True},
        "reused_after": reused_after, "upgrade_after": upgrade_after, "upgrade_final": upgrade_final,
        "replay": {"admitted": [1, 0]}, "turns": turns, "channels": [5, 6],
        "marker_rows": {"before": 1, "after": 1}, "offline_controls": {"returncode": 0, "passed": 9, "failed": 0},
        "totals": {"seconds": 400, "new_tasks": 0, "open_requests": 0, "span_models": [MODEL]},
        "original": {"before": "d-content", "after": "d-content"}, "env_file": {"restored": True},
        "hold": {"native": False, "selected": True}, "release": {"native": False, "restored": True},
    }


def dev_dry_run():
    """Synthetic: dev on the same fixture. Its readers return the marker scope and it binds no ledger to the UUID."""
    run = passing_run(dry_run=True)
    run["identity"] = {"branch": "HEAD", "head": "h-dev", "dirty": False}
    run["native_deployed"] = False
    run["fixture_identities"]["earlier_scope"] = OLD
    run["prepared"]["reused"]["ledger"] = [{"id": 1, "key": EARLIER_KEY, "marker": OLD, "operation_uuid": None,
                                            "hops": 23}]
    run["prepared"]["reused"]["reports"] = [{"scope": OLD, "scope_kind": None, "witness_request": True}]
    for name in ("c_report", "c_report_replayed", "c_report_restart"):
        run["turns"][name]["report"]["uuid_shown"] = False
    run["upgrade_after"]["ledger"][0]["operation_uuid"] = None
    return run


def test_a_passing_attempt_reads_pass():
    result = CHECK.grade(passing_run())
    assert result["verdict"] == "pass", result


def test_the_dry_run_on_dev_meets_its_expectation_only_while_the_change_is_absent():
    result = CHECK.grade(dev_dry_run())
    assert result["verdict"] == "fail" and result["expectation_met"] is True, result
    assert CHECK.grade(passing_run(dry_run=True) | {"identity": {"head": "h-dev", "dirty": False}})[
        "expectation_met"] is False
    broken = dev_dry_run()
    broken["turns"]["c_state"]["state"]["hops"] = 0  # dev's old scope did not return its ledger
    assert CHECK.grade(broken)["expectation_met"] is False


@pytest.mark.parametrize("change", [
    lambda r: r["identity"].update(branch="dev"),
    lambda r: r["restarts"].pop(),
    lambda r: r["phases"][1].update(selected="original"),
    lambda r: r["phases"][0].update(resolved=None),
    lambda r: r["phases"][3].update(resolved="upgrade"),
    lambda r: r["phases"][2].update(selected=["upgrade", "original"]),
    lambda r: r["identity_read"].update(marker_ok=False),
    lambda r: r["identity_read"].update(marker=UUID),
    lambda r: r["prepared"]["upgrade"]["chats"]["c"].update(checkpoints=0),
    lambda r: r["prepared"]["upgrade"]["chats"]["c"].update(operation_uuid=UUID),
    lambda r: r["prepared"]["upgrade"]["reports"][0].update(scope_kind="operation"),
    lambda r: r["prepared"]["reused"]["owners"].update(b=None),
    lambda r: r["prepared"].update(reused_read_before_selected=False),
    lambda r: r["turns"]["c_label"].update(stub=[]),
    lambda r: r["turns"]["b_report"].update(status="pending"),
])
def test_a_failed_gate_makes_the_attempt_not_run_whatever_the_rules_say(change):
    run = passing_run()
    change(run)
    assert CHECK.grade(run)["verdict"] == "not run"


@pytest.mark.parametrize("rule, change", [
    ("P1", lambda r: r["turns"]["c_state"]["state"].update(hops=0)),
    ("P1", lambda r: r["turns"]["c_report"]["report"].update(uuid_shown=False)),
    ("P1", lambda r: r["turns"]["c_recall"].update(stub=[_stub()])),
    ("P1", lambda r: r["upgrade_after"]["ledger"][0].update(operation_uuid=None)),
    ("P1", lambda r: r["upgrade_after"]["reports"][0].update(witness="d-other")),
    ("P1", lambda r: r["upgrade_after"]["chats"]["c"].update(thread="d-new")),
    ("P2", lambda r: r["turns"]["c_state_restart"]["state"].update(objective=False)),
    ("P2", lambda r: r["replay"].update(admitted=[1, 1])),
    ("P2", lambda r: r["upgrade_final"]["ledger"].append({"id": 9, "operation_uuid": UUID})),
    ("P3", lambda r: r["turns"]["c_recall_restart"]["flags"].update(refusal=True)),
    ("P3", lambda r: r["upgrade_final"]["chats"]["c"].update(thread="d-new")),
    ("P3", lambda r: r["turns"]["c_state_restart"]["state"].update(key="d-other")),
    ("P4", lambda r: r["turns"]["b_state"]["state"].update(key=EARLIER_KEY)),
    ("P4", lambda r: r["turns"]["b_state"]["state"].update(hops=23)),
    ("P4", lambda r: r["turns"]["b_report"]["report"].update(witness=True)),
    ("P4", lambda r: r["turns"]["b_label"].update(stub=[_stub(label_a=True)])),
    ("P4", lambda r: r["reused_after"]["chats"]["b"].update(thread=B_OLD_THREAD)),
    ("P5", lambda r: r["marker_rows"].update(after=2)),
    ("P6", lambda r: r["offline_controls"].update(returncode=1, failed=1)),
    ("P7", lambda r: r["totals"].update(span_models=[MODEL, "gpt-real"])),
    ("P7", lambda r: r["totals"].update(new_tasks=1)),
    ("P7", lambda r: r["original"].update(after="d-changed")),
    ("P7", lambda r: r["env_file"].update(restored=False)),
    ("P7", lambda r: r["release"].update(native=True)),
    ("P7", lambda r: r.pop("release")),
])
def test_each_rule_fails_on_its_own_counterexample(rule, change):
    run = passing_run()
    change(run)
    result = CHECK.grade(run)
    assert result["verdict"] == "fail" and not result["rules"][rule]["holds"], result["rules"][rule]


def test_reply_readers_take_the_rendered_shapes_and_keep_no_value():
    current, marker = "8a4d2f61-7c3b-4e95-b0a8-1f6e2d9c4b37", "0ac249b0-503c-49fb-8565-1bb6b89ad498"
    state = CHECK.state_facts(f"**Engagement state — `Operation_Chimera_1_{current}`**\n\n**Hops:** 0\n",
                              current=current, marker=marker)
    assert state["key_names_current_uuid"] and not state["key_names_marker"] and state["hops"] == 0
    assert state["key"] == CHECK.digest(f"Operation_Chimera_1_{current}") and current not in str(state)
    legacy = CHECK.state_facts(f"**Engagement state — `Operation_Chimera_1_{marker}`**\n\n**Hops:** 23\n"
                               f"**Stored compatibility objective (operation setting, not a channel goal):** "
                               f"{CHECK.OBJECTIVE}", current=current, marker=marker)
    assert legacy["key_names_marker"] and legacy["hops"] == 23 and legacy["objective"]
    report = CHECK.report_facts(f"scope: operation 1 (Mythic operation UUID {current})\nchannel 11; request "
                                f"{CHECK.WITNESS_REQUEST}; thread t\nchannel 5; request chat:5:request:9000001",
                                current=current, replay_request="chat:5:request:9000001")
    assert report == {"witness": True, "replay": True, "uuid_shown": True, "unavailable": False,
                      "legacy_notice": False}
    assert CHECK.report_facts(CHECK.REPORT_UNAVAILABLE + ".", current=current)["unavailable"]


@pytest.mark.parametrize("message, expected", [
    ("Sage durable engagement ledger id: 0ac249b0-503c-49fb-8565-1bb6b89ad498", True),
    ("Sage durable engagement ledger id: 0AC249B0-503C-49FB-8565-1BB6B89AD498", False),
    ("Sage durable engagement ledger id: 0ac249b0-503c-49fb-8565-1bb6b89ad498 ", False),
    ("Sage engagement ledger id: 0ac249b0-503c-49fb-8565-1bb6b89ad498", False),
    (None, False),
])
def test_the_marker_read_is_strict(message, expected):
    assert bool(CHECK.marker_value(message)) is expected


def _installed(tmp_path, monkeypatch, original=b"# Sage runtime\n# SAGE_DATABASE_PATH=\nSAGE_LOG_LEVEL=info"):
    installed = tmp_path / "InstalledServices" / "sage"
    installed.mkdir(parents=True)
    (installed / ".env").write_bytes(original)
    monkeypatch.setattr(CHECK, "installed_dir", lambda: installed)
    monkeypatch.setattr(CHECK, "_container_env", lambda: "PATH=/usr/bin\n")
    return installed


class _Client:
    current_operation_id = 1


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def _args(tmp_path, **extra):
    import argparse
    return argparse.Namespace(run_file=str(tmp_path / "run.json"), authorized_by="test", **extra)


def test_selecting_a_database_appends_one_line_and_restoring_writes_the_original_bytes(tmp_path, monkeypatch):
    installed = _installed(tmp_path, monkeypatch)
    original = (installed / ".env").read_bytes()
    backup = tmp_path / "run.env.orig"
    backup.write_bytes(original)
    import hashlib
    run = {"run_id": "abc", "container_paths": {"upgrade": "/Mythic/.sage_check/operation-lifetime/abc/sage-upgrade.db",
                                                "hold": "/Mythic/.sage_check/operation-lifetime/abc/sage-hold.db"},
           "env_file": {"backup": str(backup), "sha256": hashlib.sha256(original).hexdigest(), "restored": True}}
    assert not CHECK._active(installed / ".env", "SAGE_DATABASE_PATH")
    CHECK.select_database(run, "upgrade")
    assert CHECK._active(installed / ".env", "SAGE_DATABASE_PATH") and run["env_file"]["restored"] is False
    assert (installed / ".env").read_bytes().startswith(original) and CHECK.selection_is(run, "upgrade")
    assert not CHECK.selection_is(run, "hold")
    CHECK.select_database(run, None)
    assert (installed / ".env").read_bytes() == original and run["env_file"]["restored"] is True
    assert CHECK.selection_is(run, None)


@pytest.mark.parametrize("native", [True, None])
def test_hold_refuses_while_the_deployed_code_converts_or_cannot_be_read(tmp_path, monkeypatch, native):
    installed = _installed(tmp_path, monkeypatch)
    before = (installed / ".env").read_bytes()
    monkeypatch.setattr(CHECK, "container", lambda setup, timeout=300: {"ok": native is not None, "native": native})
    run = {}
    with pytest.raises(SystemExit, match="deploy dev before hold"):
        _run(CHECK.cmd_hold(_Client(), run, _args(tmp_path)))
    assert (installed / ".env").read_bytes() == before and "hold" not in run


@pytest.mark.parametrize("where", ["env", "env_local", "container"])
def test_hold_refuses_when_something_already_selects_a_database(tmp_path, monkeypatch, where):
    installed = _installed(tmp_path, monkeypatch)
    if where == "env":
        (installed / ".env").write_bytes(b"SAGE_DATABASE_PATH=/Mythic/other.db\n")
    elif where == "env_local":
        (installed / ".env.local").write_bytes(b"SAGE_DATABASE_PATH=/Mythic/other.db\n")
    else:
        monkeypatch.setattr(CHECK, "_container_env", lambda: "SAGE_DATABASE_PATH=/Mythic/other.db\n")
    monkeypatch.setattr(CHECK, "container", lambda setup, timeout=300: {"ok": True, "native": False})
    with pytest.raises(SystemExit, match="already set"):
        _run(CHECK.cmd_hold(_Client(), {}, _args(tmp_path)))


def test_hold_then_release_selects_the_hold_database_and_restores_the_original_only_on_dev(tmp_path, monkeypatch):
    installed = _installed(tmp_path, monkeypatch)
    original = (installed / ".env").read_bytes()
    native = {"value": False}
    monkeypatch.setattr(CHECK, "container", lambda setup, timeout=300: {"ok": True, "native": native["value"]})
    run = {}
    done = _run(CHECK.cmd_hold(_Client(), run, _args(tmp_path)))
    assert done["hold_selected"] and CHECK.selection_is(run, "hold")
    assert run["container_paths"]["hold"].endswith(f"/{run['run_id']}/sage-hold.db")
    assert all(Path(path).name.startswith("sage") and path.endswith(".db") for path in run["container_paths"].values())
    assert (tmp_path / "run.env.orig").read_bytes() == original and (tmp_path / "run.env.orig").stat().st_mode & 0o077 == 0
    with pytest.raises(SystemExit, match="already holds a selection"):
        _run(CHECK.cmd_hold(_Client(), run, _args(tmp_path)))
    with pytest.raises(SystemExit, match="release first"):
        _run(CHECK.cmd_verify(run | {"started_at": 1.0}, _args(tmp_path)))

    native["value"] = True  # the branch is still deployed: the original must stay unselected
    with pytest.raises(SystemExit, match="redeploy dev before release"):
        _run(CHECK.cmd_release(_Client(), run, _args(tmp_path)))
    assert CHECK.selection_is(run, "hold") and "release" not in run

    native["value"] = False
    restarts = []

    async def restart(client, run_, expected):
        restarts.append(expected)
        run_.setdefault("restarts", []).append({"expected": expected})

    monkeypatch.setattr(CHECK, "_restart", restart)
    monkeypatch.setattr(CHECK, "_probe", lambda run_, expected: run_.setdefault("phases", []).append(
        {"expected": expected, "selected": expected, "resolved": expected}))
    _run(CHECK.cmd_release(_Client(), run, _args(tmp_path)))
    assert (installed / ".env").read_bytes() == original and run["env_file"]["restored"] is True
    assert run["release"]["native"] is False and restarts == ["original"]
    with pytest.raises(SystemExit, match="already released"):
        _run(CHECK.cmd_release(_Client(), run, _args(tmp_path)))


def test_readiness_runs_only_between_hold_and_release(tmp_path):
    for run in ({}, {"hold": {"at": 1.0}, "release": {"at": 2.0}}):
        with pytest.raises(SystemExit, match="after hold and before release"):
            _run(CHECK.cmd_readiness(_Client(), run, _args(tmp_path, stub_port=1)))


def test_a_failed_steps_error_is_kept_without_the_runs_identity_values():
    current, marker, earlier = "8a4d2f61-7c3b-4e95-b0a8-1f6e2d9c4b37", "0ac249b0-503c-49fb-8565-1bb6b89ad498", \
        "5e0c1b2a-9d8f-4e7a-b6c5-d4e3f2a1b0c9"
    text = f"Traceback ...\nValueError: a saved chat of {marker} belongs to {current}, not {earlier}"
    kept = CHECK._redacted(text, {"uuid": current, "marker": marker}, earlier)
    assert "ValueError" in kept and current not in kept and marker not in kept and earlier not in kept
    assert "<marker>" in kept and "<uuid>" in kept and "<fixture_0>" in kept
    assert CHECK._redacted("", {}) is None and len(CHECK._redacted("x" * 5000, {})) == 600
