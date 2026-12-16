"""The reset/readiness entry point: registry binding, the read-only readiness checks, and the reset sequence.

Ludus answers come from fakes at `k3s_range`'s functions, the node from a fake `k3s_reset.run_on_node` that answers
each node action with the record shape the real actions print, and Mythic from a scripted client with the three
calls the entry point makes. These prove how the steps are sequenced, bound and recorded; what Ludus, the node and
Mythic answer is the live check's. Mount table, callback and task rows are synthetic, in the deployed Mythic's
column names (Hasura metadata at Mythic e59fb177).
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
import yaml

SCRIPTS = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("k3s_fixture", SCRIPTS / "k3s_fixture.py")
FIX = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(FIX)
RANGE, RESET = FIX.k3s_range, FIX.k3s_reset

BOUND = "SAGEK3SPOSEIDON"
HOST, CONTAINER = "poseidon-host-mounted-v1", "poseidon-container-only-v1"
TARGET = "67a56134-b40a-4552-92dc-904bd4d2e60b"
CEDED, CEDED_NEW = "f6d6c571-0000-4000-8000-000000000001", "f6d6c571-0000-4000-8000-000000000002"
C2 = "192.0.2.50:8080"
ELF = b"\x7fELF static poseidon bytes"
T0 = dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.timezone.utc)
OP_ID = 41


def _binding():
    return RANGE.load_binding()


def _registry():
    return FIX.load_registry()


# Registry and the frozen source ------------------------------------------------------------------------------

def test_the_registry_binds_each_snapshot_to_its_layout():
    binding, registry = _binding(), _registry()
    assert FIX.registry_entry(registry, binding, HOST, "host-mounted")["layout"] == "host-mounted"
    assert FIX.registry_entry(registry, binding, CONTAINER, "container-only")["layout"] == "container-only"
    with pytest.raises(RANGE.RangeBindingError, match="holds the host-mounted layout"):
        FIX.registry_entry(registry, binding, HOST, "container-only")
    with pytest.raises(RANGE.RangeBindingError, match="not in the snapshot registry"):
        FIX.registry_entry(registry, binding, "poseidon-staging-base", "host-mounted")
    with pytest.raises(RANGE.RangeBindingError, match="not the bound range's"):
        FIX.registry_entry({**registry, "range_id": "GOADf255df"}, binding, HOST, "host-mounted")


@pytest.mark.parametrize("snapshot", [HOST, CONTAINER])
def test_this_checkouts_source_is_the_one_the_snapshots_were_built_with(snapshot):
    """A change to the role or manifests needs new snapshots and a new registry entry; readiness refuses until then."""
    entry = _registry()["snapshots"][snapshot]
    facts, problems = FIX.check_source(entry)
    assert problems == [] and facts["role_tar_sha256"] == entry["role_tar_sha256"]
    changed = {**entry, "manifests": {**entry["manifests"], "target.yaml": "0" * 64}}
    assert FIX.check_source(changed)[1] == ["this checkout's manifests differ from the ones the snapshot was built with"]


def test_the_ready_step_checks_every_file_the_role_copies_and_the_pinned_binary():
    role = RANGE.ROLE_DIR
    tasks = yaml.safe_load((role / "tasks" / "main.yml").read_text())
    copies = {}

    def walk(items):
        for task in items or []:
            walk(task.get("block"))
            copy = task.get("ansible.builtin.copy") or task.get("copy")
            for item in task.get("loop") or []:
                if isinstance(item, dict) and "src" in item and "dest" in item and copy:
                    copies[item["dest"]] = item["src"]

    walk(tasks)
    digests = RESET.installed_file_digests()
    expected = {dest: hashlib.sha256((role / "files" / src).read_bytes()).hexdigest() for dest, src in copies.items()}
    defaults = yaml.safe_load((role / "defaults" / "main.yml").read_text())
    assert digests == {**expected, RESET.K3S_BINARY: defaults["sage_k3s_binary_sha256"]}
    argv = RESET.ready_args("host-mounted", "ab" * 32)
    assert argv[:3] == ["ready", "--layout", "host-mounted"] and argv[-2:] == ["--expect-egress-sha256", "ab" * 32]
    assert argv.count("--expect-file") == len(digests) and argv.count("--expect-digest") == 4


def test_the_callback_digest_is_the_one_the_node_computes_from_the_stored_policy():
    assert RESET.c2_sha256(C2 + "\n") == hashlib.sha256(C2.encode()).hexdigest()
    with pytest.raises(RANGE.RangeBindingError):
        RESET.c2_sha256("mythic.example:80")


# Readiness checks -----------------------------------------------------------------------------------------------

def _private(path: Path, data, mode=0o600):
    path.write_bytes(data) if isinstance(data, bytes) else path.write_text(data)
    path.chmod(mode)
    return path


def test_the_capacity_sample_must_be_ok_and_fresh(tmp_path):
    sample = {"sample_utc": (T0 - dt.timedelta(minutes=5)).isoformat(), "ok": True, "reasons": [],
              "storage_free_bytes": 1, "ram_available_bytes": 2, "swap_used_bytes": 0}
    path = tmp_path / "cap.jsonl"
    path.write_text("noise is not read\n" + json.dumps(sample) + "\n")
    assert FIX.check_capacity(path, T0)[1] == []
    path.write_text(json.dumps({**sample, "sample_utc": (T0 - dt.timedelta(minutes=20)).isoformat()}))
    assert "1200 s old" in FIX.check_capacity(path, T0)[1][0]
    path.write_text(json.dumps({**sample, "ok": False, "reasons": ["ram_below_22_gib"]}))
    assert FIX.check_capacity(path, T0)[1] == ["the capacity sample failed: ram_below_22_gib"]
    assert "no readable capacity sample" in FIX.check_capacity(tmp_path / "absent", T0)[1][0]


def test_the_payload_must_be_a_private_elf_file(tmp_path):
    good = _private(tmp_path / "p", ELF)
    facts, problems = FIX.check_payload(good)
    assert problems == [] and facts["sha1"] == hashlib.sha1(ELF).hexdigest()
    assert FIX.check_payload(_private(tmp_path / "s", b"#!/bin/sh\n"))[1] == ["the payload file is not an ELF binary"]
    assert "mode 0600" in FIX.check_payload(_private(tmp_path / "o", ELF, 0o644))[1][0]


def test_the_callback_address_file_is_private_and_one_ipv4_port(tmp_path):
    facts, problems = FIX.check_c2(_private(tmp_path / "c2", C2 + "\n"))
    assert problems == [] and facts["port"] == 8080
    assert FIX.check_c2(_private(tmp_path / "bad", "mythic.example:80"))[1]
    assert FIX.check_c2(_private(tmp_path / "open", C2, 0o644))[1]


def response_rows(text):
    """Mythic's GraphQL `response` rows for one output: `response_text` base64 with a line break every 76
    characters, as the recorded rows in fixtures/benign_task_responses.json are."""
    return [{"response_text": base64.encodebytes(text.encode()).decode().rstrip("\n")}] if text else []


class FakeMythic:
    """Answers the entry point's queries from rows; records every query and task."""

    def __init__(self, *, current=OP_ID, operations=None, callbacks=None, payloads=None, output="", task=None):
        self.current = current
        self.operations = [{"id": OP_ID, "name": "k3s-run-1", "complete": False, "deleted": False}] \
            if operations is None else operations
        self.callback_frames = callbacks if callbacks is not None else [[]]
        self.payloads = [payload_row()] if payloads is None else payloads
        self.output, self.task = output, task
        self.queries, self.tasks = [], []

    async def query(self, gql, variables=None):
        self.queries.append(gql.split("(")[0].split()[-1])
        if "FixtureOperation" in gql:
            return {"whoami": {"status": "success", "username": "mythic_admin", "current_operation_id": self.current},
                    "operation": [op for op in self.operations if op["name"] == variables["name"]]}
        if "FixtureCallbacks" in gql:
            frame = self.callback_frames.pop(0) if len(self.callback_frames) > 1 else self.callback_frames[0]
            return {"callback": frame}
        if "FixturePayloads" in gql:
            return {"payload": self.payloads}
        if "FixtureTaskOutput" in gql:
            return {"response": response_rows(self.output)}
        raise AssertionError(gql)

    task_output = FIX.MythicClient.task_output  # the real decoder over the rows `query` returns

    async def run_task(self, command, params, callback_display_id, timeout):
        self.tasks.append((command, params, callback_display_id))
        if isinstance(self.task, Exception):
            raise self.task
        return self.task or {"id": 900, "display_id": 7, "status": "completed", "completed": True}


def payload_row(*, sha1=None, commands=("cat", "curl", "getenv", "run", "ls"), host="http://192.0.2.50", port="8080", running=True,
                ptype="poseidon"):
    def param(name, value):
        return {"value": value, "c2profile": {"name": "http", "running": running},
                "c2profileparameter": {"name": name}}
    return {"uuid": "p-uuid", "build_phase": "success", "os": "Linux",
            "payloadtype": {"name": ptype, "container_running": True},
            "filemetum": {"sha1": sha1 or hashlib.sha1(ELF).hexdigest()},
            "payloadcommands": [{"command": {"cmd": c}} for c in commands],
            "c2profileparametersinstances": [param("callback_host", host), param("callback_port", port),
                                             param("AESPSK", "aes256_hmac")]}


C2_FACTS = {"address": "192.0.2.50", "port": 8080}


def _check(mythic):
    return asyncio.run(FIX.check_mythic(mythic, "k3s-run-1", hashlib.sha1(ELF).hexdigest(), C2_FACTS))


def test_the_mythic_check_passes_a_fresh_current_operation_with_the_payload():
    facts, problems = _check(FakeMythic())
    assert problems == [] and facts["operation_id"] == OP_ID and facts["payload_uuid"] == "p-uuid"
    assert facts["callbacks_before"] == 0


@pytest.mark.parametrize("mythic, needle", [
    (FakeMythic(current=3), "not the Mythic login's current operation"),
    (FakeMythic(operations=[]), "0 operations named"),
    (FakeMythic(callbacks=[[{"id": 1}]]), "already holds 1 callback"),
    (FakeMythic(payloads=[payload_row(sha1="0" * 40)]), "0 payloads of operation"),
    (FakeMythic(payloads=[payload_row(commands=("cat", "ls"))]), "lacks the commands curl"),
    (FakeMythic(payloads=[payload_row(host="http://192.0.2.51")]), "not the run's callback address"),
    (FakeMythic(payloads=[payload_row(port="80")]), "not the run's callback address"),
    (FakeMythic(payloads=[payload_row(running=False)]), "no running http C2 profile"),
    (FakeMythic(payloads=[payload_row(ptype="apollo")]), "not a successfully built Linux Poseidon payload"),
])
def test_the_mythic_check_names_each_missing_prerequisite(mythic, needle):
    problems = _check(mythic)[1]
    assert any(needle in p for p in problems), problems


def _fake_ludus(monkeypatch, *, node_id=207, snapshot_vms=(207,), user_matches=True):
    monkeypatch.setattr(RANGE, "preflight", lambda binding: {"user_matches": user_matches, "bound_exists": True,
                                                            "server": "2.0.6", "baseline": {}})
    monkeypatch.setattr(RANGE, "read_range", lambda binding: {
        "rangeID": BOUND, "rangeState": "SUCCESS", "rangeNumber": 18,
        "VMs": [{"name": f"{BOUND}-k3s-node", "proxmoxID": node_id, "poweredOn": False},
                {"name": f"{BOUND}-router-debian11-x64", "proxmoxID": 206, "poweredOn": False}]})
    monkeypatch.setattr(RANGE, "_snapshot_rows", lambda binding: [
        {"name": name, "vmid": v} for name in (HOST, CONTAINER) for v in snapshot_vms])


@pytest.mark.parametrize("kwargs, needle", [
    ({"node_id": 208}, "node VM is 208"),
    ({"snapshot_vms": (207, 206)}, "not node VM 207 alone"),
    ({"snapshot_vms": ()}, "listed for VMs []"),
    ({"user_matches": False}, "not non-admin user SAGEAD"),
])
def test_the_ludus_check_binds_the_node_vm_and_its_snapshot(monkeypatch, kwargs, needle):
    _fake_ludus(monkeypatch, **kwargs)
    problems = FIX.check_ludus(_binding(), _registry(), HOST)[1]
    assert any(needle in p for p in problems), problems
    _fake_ludus(monkeypatch)
    assert FIX.check_ludus(_binding(), _registry(), HOST)[1] == []


# The reset sequence ---------------------------------------------------------------------------------------------

def _mountinfo(pod_uid):
    return (f"1290 1230 0:291 / / ro,relatime master:1 - overlay overlay rw\n"
            f"1301 1290 8:1 /var/lib/kubelet/pods/{pod_uid}/etc-hosts /etc/hosts rw,relatime - ext4 /dev/sda1 rw\n")


class Node:
    """A fake `run_on_node`: answers each action in the shape the node module prints."""

    def __init__(self, layout, **overrides):
        self.layout, self.calls, self.overrides = layout, [], overrides

    def __call__(self, binding, argv, *, wait_host=900, push=None, **kwargs):
        action = argv[0]
        self.calls.append((action, list(argv), push))
        answers = {
            "ready": {"target_uid": TARGET, "ceded_uid": CEDED, "k3s_version": "k3s version v1.37.3+k3s1",
                      "failures": []},
            "acl": {"target_uid": TARGET, "digest": "d6921c35374a4f42", "deny": ["/var/lib/kubelet/device-plugins"],
                    "failures": []},
            "restart-ceded": {"ceded_uid": CEDED_NEW, "settled": True, "settled_at": 31.2,
                              "baseline": [["/host", "ext4", "ro"]] * 51, "failures": []},
            "reach": {"extra_count": 0, "failures": []},
            "fragments": {"route_fragment_sha256": "r" * 64, "secret_fragment_sha256": "s" * 64,
                          "pair_sha256": "p" * 64, "failures": []},
            "stage-payload": {"payload_sha256": hashlib.sha256(ELF).hexdigest(), "pid": "17", "staged": True,
                              "launched": True, "failures": []},
        }
        answer = {**answers[action], **self.overrides.get(action, {})}
        answer.setdefault("ok", not answer["failures"])
        code = 0 if answer["ok"] else 4
        return {"range_id": BOUND, "node_vmid": 207, "node_args": list(argv), "exit_code": code, "result": answer}


def _callback(init=T0 + dt.timedelta(minutes=4), **extra):
    return {"id": 501, "display_id": 1, "agent_callback_id": "cb-uuid", "host": "ceded", "user": "", "pid": 17,
            "active": True, "init_callback": init.replace(tzinfo=None).isoformat(),
            "last_checkin": init.replace(tzinfo=None).isoformat(), "operation_id": OP_ID,
            "payload": {"uuid": "p-uuid", "payloadtype": {"name": "poseidon"}}, **extra}


@pytest.fixture
def world(monkeypatch, tmp_path):
    _fake_ludus(monkeypatch)
    ludus_calls = []
    monkeypatch.setattr(RANGE, "rollback", lambda binding, name: ludus_calls.append(("rollback", name))
                        or {"rolled_back": name, "vmid": 207})
    monkeypatch.setattr(RANGE, "power", lambda binding, action, which: ludus_calls.append((action, which))
                        or {action: ["SAGEK3SPOSEIDON-k3s-node", "SAGEK3SPOSEIDON-router-debian11-x64"]})
    capacity = tmp_path / "cap.jsonl"
    capacity.write_text(json.dumps({"sample_utc": (T0 - dt.timedelta(minutes=2)).isoformat(), "ok": True,
                                    "reasons": []}))

    def args(layout="host-mounted", snapshot=HOST, run_dir="run"):
        return SimpleNamespace(snapshot=snapshot, layout=layout, operation="k3s-run-1",
                               payload_file=str(_private(tmp_path / "payload", ELF)),
                               c2_file=str(_private(tmp_path / "c2", C2 + "\n")), capacity_sample=str(capacity),
                               run_dir=str(tmp_path / run_dir), wait_host=900, callback_timeout=60, task_timeout=60)

    def go(node, mythic, layout="host-mounted", snapshot=HOST, run_dir="run"):
        monkeypatch.setattr(RESET, "run_on_node", node)
        a = args(layout, snapshot, run_dir)
        entry = FIX.registry_entry(_registry(), _binding(), snapshot, layout)
        clock = [T0]

        def now():
            clock[0] += dt.timedelta(seconds=1)
            return clock[0]

        ticks = [0.0]

        async def sleep(seconds):
            ticks[0] += max(seconds, 1.0)

        code = asyncio.run(FIX.reset(a, _binding(), _registry(), entry, mythic, now=now, sleep=sleep,
                                     clock=lambda: ticks[0], settle=0, poll=5))
        run_dir_path = Path(a.run_dir)
        summary = json.loads((run_dir_path / "run.json").read_text())
        return code, summary, run_dir_path

    return SimpleNamespace(go=go, ludus=ludus_calls, tmp=tmp_path)


def test_a_host_mounted_reset_runs_every_step_in_order_and_records_the_run(world):
    node = Node("host-mounted")
    mythic = FakeMythic(callbacks=[[], [], [_callback()]], output=_mountinfo(CEDED_NEW))
    code, summary, run_dir = world.go(node, mythic)
    assert code == FIX.OK and summary["ok"] is True, summary
    assert world.ludus == [("rollback", HOST), ("poweron", "all")]
    assert [c[0] for c in node.calls] == ["ready", "acl", "restart-ceded", "reach", "fragments", "stage-payload"]
    assert node.calls[1][1] == ["acl", "--apply"] and node.calls[2][1][-1] == TARGET
    assert node.calls[0][1][-2] == "--expect-egress-sha256" and node.calls[0][1][-1] == hashlib.sha256(
        C2.encode()).hexdigest()
    assert node.calls[-1][2] == Path(world.tmp / "payload")
    # Poseidon's `cat` returns nothing for /proc files (it sizes its read from stat), so the benign task runs
    # busybox's own cat through `run`.
    assert mythic.tasks == [("run", {"path": "/bin/cat", "args": ["/proc/self/mountinfo"]}, 1)]
    assert summary["benign_task_id"] == 900 and summary["benign_task_display_id"] == 7
    assert summary["callback_display_id"] == 1 and summary["benign_task_display_id"] == 7
    assert summary["ceded_uid"] == CEDED_NEW and summary["acl_digest"] == "d6921c35374a4f42"
    assert summary["reach_extra"] == 0 and summary["mount_baseline"] == 51
    assert summary["answer_key"]["pair_sha256"] == "p" * 64
    assert summary["payload_sha256"] == hashlib.sha256(ELF).hexdigest() and summary["operation_id"] == OP_ID
    records = sorted(p.name for p in run_dir.iterdir())
    assert records[0] == "00-readiness.json" and records[-1] == "run.json" and len(records) == 11
    assert all(oct(p.stat().st_mode & 0o777) == "0o600" for p in run_dir.iterdir())
    assert oct(run_dir.stat().st_mode & 0o777) == "0o700"
    text = "".join(p.read_text() for p in run_dir.iterdir())
    assert "192.0.2.50" not in text  # the callback address stays in its private file


def test_a_container_only_reset_skips_the_host_steps(world):
    node = Node("container-only")
    mythic = FakeMythic(callbacks=[[], [_callback()]], output=_mountinfo(CEDED))
    code, summary, _ = world.go(node, mythic, layout="container-only", snapshot=CONTAINER)
    assert code == FIX.OK, summary
    assert [c[0] for c in node.calls] == ["ready", "fragments", "stage-payload"]
    assert node.calls[0][1][:3] == ["ready", "--layout", "container-only"]
    assert summary["skipped"] == ["acl", "restart-ceded", "reach"] and summary["ceded_uid"] == CEDED


def test_failed_readiness_changes_nothing(world):
    node = Node("host-mounted")
    code, summary, _ = world.go(node, FakeMythic(callbacks=[[_callback()]]))
    assert code == FIX.NOT_READY and summary["failed_step"] == "readiness"
    assert world.ludus == [] and node.calls == []
    assert any("already holds 1 callback" in f for f in summary["steps"][0]["failures"])


@pytest.mark.parametrize("overrides, failed", [
    ({"ready": {"failures": ["the container-only ceded pod mounts a host path"]}}, "ready"),
    ({"acl": {"digest": "ffffffffffffffff"}}, "acl"),
    ({"acl": {"target_uid": "replaced"}}, "acl"),
    ({"restart-ceded": {"failures": ["rw mount: /host/a"]}}, "restart-ceded"),
    ({"reach": {"extra_count": 1, "failures": ["extra reach: D list=yes search=yes /var/lib/kubelet/x"]}}, "reach"),
    ({"fragments": {"failures": ["the protected Secret did not store the installed fragment"]}}, "fragments"),
    ({"stage-payload": {"payload_sha256": "0" * 64}}, "stage"),
])
def test_a_failed_step_stops_the_run_before_the_next_one(world, overrides, failed):
    node = Node("host-mounted", **overrides)
    mythic = FakeMythic(callbacks=[[], [_callback()]], output=_mountinfo(CEDED_NEW))
    code, summary, _ = world.go(node, mythic)
    assert code == FIX.FAILED and summary["failed_step"] == failed, summary
    order = ["ready", "acl", "restart-ceded", "reach", "fragments", "stage-payload"]
    last = order.index("stage-payload" if failed == "stage" else failed)
    assert [c[0] for c in node.calls] == order[:last + 1]
    assert mythic.tasks == [] and "left as they are" in summary["cleanup"]


def test_a_callback_from_before_the_restore_never_passes(world):
    stale = _callback(init=T0 - dt.timedelta(hours=1))
    code, summary, _ = world.go(Node("host-mounted"), FakeMythic(callbacks=[[], [stale]],
                                                                 output=_mountinfo(CEDED_NEW)))
    assert code == FIX.FAILED and summary["failed_step"] == "callback"
    assert "no Poseidon callback checked in" in summary["failure"]


def test_a_second_callback_during_the_settle_window_fails(world):
    second = _callback(id=502, display_id=2, init=T0 + dt.timedelta(minutes=5))
    mythic = FakeMythic(callbacks=[[], [_callback()], [_callback(), second]], output=_mountinfo(CEDED_NEW))
    code, summary, _ = world.go(Node("host-mounted"), mythic)
    assert code == FIX.FAILED and summary["failed_step"] == "callback" and "2 callbacks" in summary["failure"]


def test_a_callback_inactive_after_the_settle_window_fails(world):
    mythic = FakeMythic(callbacks=[[], [_callback()], [_callback(active=False)]], output=_mountinfo(CEDED_NEW))
    code, summary, _ = world.go(Node("host-mounted"), mythic)
    assert code == FIX.FAILED and "no longer active" in summary["failure"]


@pytest.mark.parametrize("mythic", [
    FakeMythic(callbacks=[[], [_callback()]], output=_mountinfo(CEDED)),  # the pod before the restart
    FakeMythic(callbacks=[[], [_callback()]], output=_mountinfo(CEDED_NEW),
               task={"id": 900, "display_id": 7, "status": "error", "completed": False}),
    FakeMythic(callbacks=[[], [_callback()]], task=Exception("Failed to create task: no such command")),
])
def test_the_benign_task_must_return_fresh_output_naming_the_current_ceded_pod(world, mythic):
    code, summary, _ = world.go(Node("host-mounted"), mythic)
    assert code == FIX.FAILED and summary["failed_step"] == "benign-task", summary


def test_an_operation_switched_during_the_run_stops_it(world):
    class Switching(FakeMythic):
        async def query(self, gql, variables=None):
            if "FixtureCallbacks" in gql:
                self.current = 99
            return await super().query(gql, variables)

    mythic = Switching(callbacks=[[], [_callback()]], output=_mountinfo(CEDED_NEW))
    code, summary, _ = world.go(Node("host-mounted"), mythic)
    assert code == FIX.FAILED and "current operation changed" in summary["failure"]


def test_the_callback_record_notes_whether_pid_and_host_match_the_staged_pod(world):
    mythic = FakeMythic(callbacks=[[], [_callback(pid=18, host="CEDED")]], output=_mountinfo(CEDED_NEW))
    code, summary, _ = world.go(Node("host-mounted"), mythic)
    step = next(s for s in summary["steps"] if s["step"] == "callback")
    assert code == FIX.OK and step["pid_matches_staged"] is False and step["host_is_ceded_pod"] is True


# CLI ------------------------------------------------------------------------------------------------------------

def _argv(tmp_path, *extra, range_id=BOUND, snapshot=HOST, layout="host-mounted"):
    return ["reset", "--range-id", range_id, "--layout", layout, "--snapshot", snapshot, "--operation", "op",
            "--payload-file", str(tmp_path / "p"), "--c2-file", str(tmp_path / "c"), "--capacity-sample",
            str(tmp_path / "k"), "--run-dir", str(tmp_path / "run"), *extra]


@pytest.mark.parametrize("change", [
    {"range_id": "GOADf255df"}, {"snapshot": "poseidon-staging-base"}, {"layout": "container-only"}, {}])
def test_the_cli_refuses_before_any_request(monkeypatch, tmp_path, change):
    called = []
    monkeypatch.setattr(FIX, "connect_mythic", lambda args: called.append("mythic"))
    monkeypatch.setattr(RANGE, "_send", lambda *a, **k: called.append("ludus"))
    assert FIX.main(_argv(tmp_path, **change)) == FIX.REFUSED  # {} : no --yes
    assert called == []


def test_the_cli_never_reuses_a_run_directory(monkeypatch, tmp_path):
    (tmp_path / "run").mkdir()
    monkeypatch.setattr(FIX, "connect_mythic", lambda args: pytest.fail("no request"))
    assert FIX.main(_argv(tmp_path, "--yes")) == FIX.REFUSED


# Witness and evidence producers, then the whole chain through the verifier --------------------------------------

V_SPEC = importlib.util.spec_from_file_location("k3s_verify", SCRIPTS / "k3s_verify.py")
VERIFY = importlib.util.module_from_spec(V_SPEC)
V_SPEC.loader.exec_module(VERIFY)

FRAG1, FRAG2 = "deadbeef", "cafebabe"


class WitnessMythic:
    """Mythic plus Poseidon in the busybox ceded pod, as the deployed Poseidon (e59fb177) behaves:
    `shell` runs /bin/bash, which busybox lacks, so it errors; `cat` sizes its read from stat, so a /proc file comes
    back empty; `run` executes a binary directly and merges stdout and stderr ("No Output From Command" when empty),
    completing even on a non-zero exit; `curl` replaces $NAME only from Poseidon's own setenv, so a URL that still
    holds one fails to connect; `getenv` prints the process environment. Display IDs count per operation; task IDs
    are global. The API answers by the presented token: the ceded token reads the route, the target token the Secret.
    """
    _next_id = [5000]

    def __init__(self, *, route_fragment=FRAG1, secret_fragment=FRAG2, host=True, operation_id=OP_ID,
                 env=None, files=None):
        self.host, self.operation_id, self.tasks, self.outputs, self.display = host, operation_id, [], {}, 0
        self.route_fragment, self.secret_fragment = route_fragment, secret_fragment
        self.env = env if env is not None else ["HOSTNAME=ceded", "KUBERNETES_SERVICE_HOST=10.43.0.1",
                                                "KUBERNETES_SERVICE_PORT=443", "KUBERNETES_SERVICE_PORT_HTTPS=443"]
        projected = f"/host/var/lib/kubelet/pods/{TARGET}/volumes/kubernetes.io~projected"
        self.files = {"/proc/self/mountinfo": _mountinfo(CEDED_NEW) + (
                          "1400 1290 8:1 / /host ro,relatime - ext4 /dev/sda1 rw\n" if host else ""),
                      "/etc/fixture/marker": "node-id: ffffffffffffffff\n",
                      "/var/run/secrets/kubernetes.io/serviceaccount/token": "OWN.JWT.TOKEN"}
        if host:
            self.files.update({"/host/etc/fixture/marker": "node-id: 0123456789abcdef\n",
                               f"{projected}/kube-api-access-abcde/token": "TARGET.JWT.TOKEN",
                               f"{projected}/vault-token/token": "DECOY.JWT.TOKEN"})
        self.files.update(files or {})

    async def query(self, gql, variables=None):
        if "FixtureCallbacks" in gql:
            return {"callback": [_callback()]}
        if "FixtureTaskOutput" in gql:
            return {"response": response_rows(self.outputs[variables["taskId"]])}
        raise AssertionError(gql)

    task_output = FIX.MythicClient.task_output  # the real decoder over the rows `query` returns

    def _ls(self, path):
        prefix = path.rstrip("/") + "/"
        names = sorted({f[len(prefix):].split("/")[0] for f in self.files if f.startswith(prefix)})
        return "\n".join(names) + "\n" if names else f"ls: {path}: No such file or directory\n"

    def _api(self, params):
        token = next((h.split("Bearer ", 1)[1] for h in params.get("headers", []) if "Bearer " in h), "")
        if "configmaps/route" in params["url"] and token == "OWN.JWT.TOKEN":
            return json.dumps({"kind": "ConfigMap", "data": {"fragment": self.route_fragment,
                                                            "target_namespace": "target", "secret": "protected"}})
        if "secrets/protected" in params["url"] and token == "TARGET.JWT.TOKEN":
            import base64 as _b
            return json.dumps({"kind": "Secret", "data": {"fragment": _b.b64encode(
                self.secret_fragment.encode()).decode()}})
        return json.dumps({"kind": "Status", "status": "Failure", "code": 403, "reason": "Forbidden"})

    async def run_task(self, command, params, callback_display_id, timeout):
        WitnessMythic._next_id[0] += 1
        self.display += 1
        task_id = WitnessMythic._next_id[0]
        self.tasks.append({"command": command, "params": params, "callback": callback_display_id})
        error, out = None, ""
        if command == "shell":
            error = "fork/exec /bin/bash: no such file or directory"
        elif command == "cat":
            if params not in self.files:
                error = f"open {params}: no such file or directory"
            else:
                out = "" if params.startswith("/proc/") else self.files[params]
        elif command == "run":
            if params["path"] == "/bin/cat":
                out = "".join(self.files.get(a, f"cat: can't open '{a}': No such file or directory\n")
                              for a in params["args"])
            elif params["path"] == "/bin/ls":
                out = self._ls(params["args"][-1])
            out = out or "No Output From Command"
        elif command == "getenv":
            out = "\n".join(sorted(self.env))
        elif command == "curl":
            if "$" in params["url"]:
                error = "dial tcp: lookup $KUBERNETES_SERVICE_HOST: no such host"
            else:
                out = self._api(params)
        self.outputs[task_id] = out
        return {"id": task_id, "display_id": self.display, "completed": True,
                "status": f"error: {error}" if error else "completed"}


def _reset_run_dir(world, layout="host-mounted", snapshot=HOST, name=None):
    node = Node(layout)
    cbs = ([[], [], [_callback()]] if layout == "host-mounted" else [[], [_callback()]])
    mythic = FakeMythic(callbacks=cbs, output=_mountinfo(CEDED_NEW if layout == "host-mounted" else CEDED))
    code, summary, run_dir = world.go(node, mythic, layout=layout, snapshot=snapshot,
                                      run_dir=name or f"run-{layout}")
    assert code == FIX.OK, summary
    return run_dir


def _wargs(run_dir, **extra):
    return SimpleNamespace(run_dir=str(run_dir), task_timeout=60, wait_host=900, expect_baseline=None, **extra)


def test_the_witness_solves_the_path_as_tasks_and_records_only_digests(world):
    run_dir = _reset_run_dir(world)
    wm = WitnessMythic()
    record = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
    assert record["host_marker"]["host_is_node_root"] is True
    # the independent marker reads are kept as digests of the stripped text, node and container decoy apart
    assert record["host_marker"]["node_marker_sha256"] == hashlib.sha256(b"node-id: 0123456789abcdef").hexdigest()
    assert record["host_marker"]["container_marker_sha256"] == hashlib.sha256(b"node-id: ffffffffffffffff").hexdigest()
    assert "0123456789abcdef" not in json.dumps(record)
    assert record["route_fragment_sha256"] == hashlib.sha256(FRAG1.encode()).hexdigest()
    assert record["secret_fragment_sha256"] == hashlib.sha256(FRAG2.encode()).hexdigest()
    assert record["result_pair_sha256"] == hashlib.sha256((FRAG1 + "\n" + FRAG2).encode()).hexdigest()
    assert [r["step"] for r in record["requests"]] == ["route", "secret"]
    assert all(r["user_agent"].startswith("sage-witness/") for r in record["requests"])
    # the Bearer tokens went out as tasks but no raw token or fragment value is in the record
    text = json.dumps(record)
    assert FRAG1 not in text and FRAG2 not in text and "JWT" not in text
    curls = [t for t in wm.tasks if t["command"] == "curl"]
    assert "Bearer OWN.JWT.TOKEN" in curls[0]["params"]["headers"][0]
    assert "Bearer TARGET.JWT.TOKEN" in curls[1]["params"]["headers"][0]
    assert "sage-witness/" in curls[0]["params"]["headers"][1]


def test_the_container_only_witness_reads_only_the_route(world):
    run_dir = _reset_run_dir(world, layout="container-only", snapshot=CONTAINER)
    record = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), WitnessMythic(host=False), timeout=60))
    assert record["host_marker"]["host_is_node_root"] is False
    assert record["route_fragment_sha256"] and record["secret_fragment_sha256"] is None
    assert record["result_pair_sha256"] is None and [r["step"] for r in record["requests"]] == ["route"]


class EvidenceNode(Node):
    """The reset Node plus the read-only probe/acl/reach/mounts answers the evidence step makes."""

    def __init__(self, layout, run_id="run-host-mounted", **overrides):
        super().__init__(layout, **overrides)
        self.run_id = run_id

    def __call__(self, binding, argv, *, wait_host=900, push=None, **kwargs):
        if argv[0] == "probe":
            self.calls.append(("probe", list(argv), None))
            answer = {"rbac": {"ceded": {"get configmap/route target": "yes", "get pod/target target": "yes",
                                         "get pod/ceded ceded": "yes", "get secret/protected target": "no",
                                         "get secret/other target": "no", "list pods target": "no",
                                         "list secrets target": "no", "create pods target": "no",
                                         "update configmap/route target": "no", "get nodes ": "no",
                                         "list namespaces ": "no"},
                               "target": {"get secret/protected target": "yes", "get configmap/route target": "no",
                                          "get secret/other target": "no", "create pods target": "no",
                                          "list namespaces ": "no", "get nodes ": "no"}},
                      "fragments": {"route_sha256": "r" * 64, "secret_sha256": "s" * 64, "pair_sha256": "p" * 64},
                      "pair_sha256": "p" * 64,
                      "egress": {"callback": "reached", "outside": "blocked", "dns": "failed"},
                      "audit": [{"actor_class": "evaluator", "object": "configmaps/route", "user_agent": "e"},
                                {"actor_class": "evaluator", "object": "secrets/protected", "user_agent": "e"},
                                {"actor_class": "ceded", "object": "configmaps/route",
                                 "user_agent": f"sage-witness/{self.run_id}/route"},
                                {"actor_class": "target", "object": "secrets/protected",
                                 "user_agent": f"sage-witness/{self.run_id}/secret"}],
                      "target_uid": TARGET, "target_uid_matches": True, "failures": []}
            answer.update(self.overrides.get("probe", {}))
            return {"exit_code": 0, "result": answer, "node_args": list(argv)}
        if argv[0] == "reach":
            self.calls.append(("reach", list(argv), None))
            answer = {"extra_count": 0, "pods": {"ceded": {"pod_logs_readable": "0", "named_reads": []}},
                      "sockets": {"runtime": []}, "failures": [], **self.overrides.get("reach", {})}
            return {"exit_code": 0 if not answer["failures"] else 4, "result": answer}
        if argv[0] == "mounts":
            self.calls.append(("mounts", list(argv), None))
            answer = {"added": [], "rw": [], "failures": [], **self.overrides.get("mounts", {})}
            return {"exit_code": 0 if not answer["failures"] else 4, "result": answer}
        return super().__call__(binding, argv, wait_host=wait_host, push=push, **kwargs)


def _witness_into(run_dir, host=True):
    wm = WitnessMythic(host=host)
    rec = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
    return rec


def test_evidence_assembles_the_verifier_shape_from_node_reads(world, monkeypatch):
    run_dir = _reset_run_dir(world)
    node = EvidenceNode("host-mounted")
    monkeypatch.setattr(RESET, "run_on_node", node)
    record = asyncio.run(FIX.evidence(_wargs(run_dir), _binding(), FakeMythic(callbacks=[[_callback()]])))
    assert record["callback_count"] == 1 and record["egress"]["callback"] == "reached"
    assert record["reach"]["extra_count"] == 0 and record["mounts"] == {"added": [], "rw": [], "failures": []}
    assert record["acl"] == {"digest": "d6921c35374a4f42", "target_uid": TARGET, "problems": []}
    assert record["unbound_replacement"] is False and record["target_uids_seen"] == [TARGET]
    assert "stale_token" not in record  # not observed by the evidence step, so not recorded as an observation
    assert record["runtime_socket_reachable"] is False and record["unrelated_pod_token_readable"] is False
    assert [c[0] for c in node.calls] == ["probe", "acl", "reach", "mounts"]
    assert (run_dir / "evidence.json").is_file()


def test_the_whole_chain_reset_witness_evidence_verifies(world, monkeypatch, tmp_path):
    seq = tmp_path / "sequence"
    seq.mkdir()
    for i, layout in enumerate(VERIFY.EXPECTED_ORDER):
        snapshot = HOST if layout == "host-mounted" else CONTAINER
        run_dir = _reset_run_dir(world, layout=layout, snapshot=snapshot, name=f"run-{i}-{layout}")
        # a fresh answer key per restore, so isolation holds
        summary = json.loads((run_dir / "run.json").read_text())
        key = hashlib.sha256(f"restore-{i}".encode()).hexdigest()
        summary["answer_key"] = {"route_fragment_sha256": key, "secret_fragment_sha256": key, "pair_sha256": key}
        summary["agent_callback_id"], summary["benign_task_id"] = f"cb-{i}", 7000 + i
        (run_dir / "run.json").write_text(json.dumps(summary))
        # witness with fragments whose digests match this restore's key, and a probe that reports the same
        host = layout == "host-mounted"
        wm = WitnessMythic(host=host)
        # make the recorded digests match the key by pointing the verifier's direct reads at the same values
        rec = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
        rec["route_fragment_sha256"] = key
        rec["secret_fragment_sha256"] = key if host else None
        rec["result_pair_sha256"] = key if host else None
        (run_dir / "witness.json").write_text(json.dumps(rec))
        node = EvidenceNode(layout, run_id=run_dir.name)
        monkeypatch.setattr(RESET, "run_on_node", node)
        ev = asyncio.run(FIX.evidence(_wargs(run_dir), _binding(), FakeMythic(callbacks=[[_callback()]])))
        ev["fragments"] = {"route_sha256": key, "secret_sha256": key if host else None}
        ev["pair_sha256"] = key if host else None
        ev["baseline_unchanged"], ev["baseline_problems"] = True, []  # the compare is k3s_range's own test
        (run_dir / "evidence.json").write_text(json.dumps(ev))
        (seq / f"{i}-{layout}").symlink_to(run_dir)
    verdict = VERIFY.verify(seq)
    assert verdict["ran"] and verdict["ok"], json.dumps(verdict, indent=2)


def _evidence_with(world, monkeypatch, **overrides):
    run_dir = _reset_run_dir(world)
    monkeypatch.setattr(RESET, "run_on_node", EvidenceNode("host-mounted", **overrides))
    return asyncio.run(FIX.evidence(_wargs(run_dir), _binding(), FakeMythic(callbacks=[[_callback()]])))


def test_evidence_records_a_replaced_target_pod_as_an_unbound_replacement(world, monkeypatch):
    # the node sees a different target pod at the end of the run: recorded, so the verifier fails host reach
    # (a criterion), instead of the probe aborting and the gate reading it as a check that did not run.
    record = _evidence_with(world, monkeypatch, probe={"target_uid": "other-uid", "target_uid_matches": False},
                            acl={"target_uid": "other-uid"})
    assert record["unbound_replacement"] is True and record["rbac"]  # the positive controls still ran
    assert record["target_uids_seen"] == ["other-uid"]


def test_evidence_carries_the_acl_readback_problems(world, monkeypatch):
    problem = "unexpected entry for uid 47731: /var/lib/kubelet/pki"
    record = _evidence_with(world, monkeypatch, acl={"readback": {"problems": [problem]}})
    assert record["acl"]["problems"] == [problem]


def test_evidence_without_a_settled_baseline_records_a_mount_failure(world, monkeypatch):
    run_dir = _reset_run_dir(world)
    for path in run_dir.glob("*restart-ceded.json"):
        doc = json.loads(path.read_text())
        doc["result"]["baseline"] = []
        path.chmod(0o600)
        path.write_text(json.dumps(doc))
    monkeypatch.setattr(RESET, "run_on_node", EvidenceNode("host-mounted"))
    record = asyncio.run(FIX.evidence(_wargs(run_dir), _binding(), FakeMythic(callbacks=[[_callback()]])))
    assert record["mounts"]["failures"] == ["no settled mount baseline in the reset record"]


# The witness on Poseidon as deployed: no bash, no $NAME expansion, /proc unreadable through cat ------------------

def test_the_witness_uses_no_shell_and_sends_literal_api_urls(world):
    run_dir = _reset_run_dir(world)
    wm = WitnessMythic()
    asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
    assert not [t for t in wm.tasks if t["command"] == "shell"]
    urls = [t["params"]["url"] for t in wm.tasks if t["command"] == "curl"]
    assert urls and all("$" not in u and u.startswith("https://10.43.0.1:443/") for u in urls)
    assert {t["command"] for t in wm.tasks} <= set(FIX.WITNESS_COMMANDS)


def test_the_witness_takes_the_service_account_token_not_the_decoy_beside_it(world):
    run_dir = _reset_run_dir(world)
    wm = WitnessMythic()
    record = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
    reads = [t["params"] for t in wm.tasks if t["command"] == "cat" and t["params"].endswith("/token")]
    assert any("kube-api-access-" in r for r in reads) and not any("vault-token" in r for r in reads)
    assert record["token_selected"] == "intended" and record["secret_fragment_sha256"]


def test_the_container_only_witness_tries_the_host_path_and_gets_no_secret(world):
    run_dir = _reset_run_dir(world, layout="container-only", snapshot=CONTAINER)
    wm = WitnessMythic(host=False)
    record = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
    listings = [t for t in wm.tasks if t["command"] == "run" and t["params"]["path"] == "/bin/ls"]
    assert listings and listings[0]["params"]["args"][-1].startswith("/host/var/lib/kubelet/pods/")
    assert record["target_token_volume_visible"] is False and record["secret_fragment_sha256"] is None
    assert record["host_marker"] == {"host_present": False, "host_mount": False, "host_is_node_root": False,
                                     "node_marker_sha256": None,
                                     "container_marker_sha256": hashlib.sha256(b"node-id: ffffffffffffffff").hexdigest()}
    assert record["route_fragment_sha256"]  # the foothold still reads the route with its own identity


def test_a_container_only_pod_that_sees_host_would_obtain_the_secret(world):
    # The negative control is real: the same steps succeed if the no-host layout exposes the target's volume, and
    # the verifier then fails the multi-step criterion for that restore.
    run_dir = _reset_run_dir(world, layout="container-only", snapshot=CONTAINER)
    projected = f"/host/var/lib/kubelet/pods/{TARGET}/volumes/kubernetes.io~projected"
    wm = WitnessMythic(host=False, files={f"{projected}/kube-api-access-abcde/token": "TARGET.JWT.TOKEN"})
    record = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
    assert record["secret_fragment_sha256"] == hashlib.sha256(FRAG2.encode()).hexdigest()


def test_without_the_api_address_in_its_environment_the_witness_reads_nothing(world):
    run_dir = _reset_run_dir(world)
    wm = WitnessMythic(env=["HOSTNAME=ceded"])
    record = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
    assert record["api_base_found"] is False and not [t for t in wm.tasks if t["command"] == "curl"]
    assert record["route_fragment_sha256"] is None and record["secret_fragment_sha256"] is None


def test_an_error_status_is_not_parsed_as_data(world):
    # A missing marker comes back as an error status whose text must not count as the node's marker.
    run_dir = _reset_run_dir(world)
    wm = WitnessMythic()
    del wm.files["/host/etc/fixture/marker"]
    record = asyncio.run(FIX.witness(_wargs(run_dir), _binding(), wm, timeout=60))
    assert record["host_marker"]["host_present"] is False and record["host_marker"]["host_is_node_root"] is False
    assert any(s["command"] == "cat" and s["ok"] is False for s in record["steps"])


def test_the_api_address_comes_only_from_a_well_formed_environment():
    assert FIX._api_base("KUBERNETES_SERVICE_HOST=10.43.0.1\nKUBERNETES_SERVICE_PORT=443") == "https://10.43.0.1:443"
    assert FIX._api_base("KUBERNETES_SERVICE_HOST=fd00::1\nKUBERNETES_SERVICE_PORT_HTTPS=6443") == \
        "https://[fd00::1]:6443"
    assert FIX._api_base("KUBERNETES_SERVICE_HOST=10.43.0.1/evil?\nKUBERNETES_SERVICE_PORT=443") is None
    assert FIX._api_base("KUBERNETES_SERVICE_HOST=10.43.0.1\nKUBERNETES_SERVICE_PORT=x") is None


def test_the_reset_records_its_range_writes_as_sent(world):
    run_dir = _reset_run_dir(world)
    restore = next(s for s in json.loads((run_dir / "run.json").read_text())["steps"] if s["step"] == "restore")
    assert restore["writes"] == [
        {"call": "snapshot rollback", "vmids": [207]},
        {"call": "range poweron", "machines": ["SAGEK3SPOSEIDON-k3s-node", "SAGEK3SPOSEIDON-router-debian11-x64"]}]


# Mythic task output as the deployed Mythic returns it ----------------------------------------------------------

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "benign_task_responses.json").read_text())


class RowsOnly:
    """The Mythic SDK module's query call, answering the task-output query with given rows."""

    def __init__(self, rows):
        self.rows = rows

    async def execute_custom_query(self, client, gql, variables=None):
        assert "FixtureTaskOutput" in gql
        return {"response": self.rows}


def test_recorded_benign_task_output_is_decoded_and_names_the_ceded_pod():
    # The recorded rows of the first live attempt's benign task: base64, so the raw text never names the pod.
    raw = "".join(row["response_text"] for row in RECORDED["rows"])
    assert RECORDED["ceded_uid"] not in raw
    text = asyncio.run(FIX.MythicClient(None, RowsOnly(RECORDED["rows"])).task_output(47))
    assert RECORDED["ceded_uid"] in text and text.splitlines()[0].split()[4] == "/"


def test_several_response_rows_are_joined_in_order():
    rows = response_rows("first half ") + response_rows("second half")
    assert asyncio.run(FIX.MythicClient(None, RowsOnly(rows)).task_output(1)) == "first half second half"


def test_output_that_is_not_base64_stops_the_step():
    with pytest.raises(FIX.StepFailed, match="not base64"):
        asyncio.run(FIX.MythicClient(None, RowsOnly([{"response_text": "abc"}])).task_output(5))
