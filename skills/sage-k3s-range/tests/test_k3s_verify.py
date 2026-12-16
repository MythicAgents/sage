"""The verifier: the did-it-run gate and each acceptance criterion from a four-restore sequence's records.

Records are synthetic, in the shapes k3s_fixture.py reset/witness/evidence write. A clean four-restore sequence
passes; the plan's dry-run mutations (wrong layout, duplicate callback, missing route fragment, wrong identity,
reused earlier fragment, evaluator-only audit read, broadened ACL, missing deny entry, mount added after the
settle, socket reach, stale target UID) each fail their own criterion while the gate and the others still pass.
"""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import sys

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("k3s_verify", SCRIPTS / "k3s_verify.py")
V = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(V)

ROUTE, SECRET, PAIR = "r" * 64, "s" * 64, "p" * 64
ACL, TARGET = "d6921c35374a4f42", "67a56134-b40a-4552-92dc-904bd4d2e60b"


def reset_run(layout, *, idx, route=ROUTE, secret=SECRET, pair=PAIR, acl_digest=ACL):
    host = layout == "host-mounted"
    steps = [
        {"step": "readiness", "ok": True},
        {"step": "restore", "ok": True, "writes": [
            {"call": "snapshot rollback", "vmids": [207]},
            {"call": "range poweron", "machines": ["SAGEK3SPOSEIDON-k3s-node", "SAGEK3SPOSEIDON-router-debian11-x64"]}]},
        {"step": "ready", "ok": True, "target_uid_as_built": True, "ceded_uid": f"ceded-{idx}"},
    ]
    if host:
        steps += [
            {"step": "acl", "ok": True, "acl_digest": acl_digest},
            {"step": "restart-ceded", "ok": True},
            {"step": "reach", "ok": True, "extra_count": 0},
        ]
    steps += [
        {"step": "fragments", "ok": True},
        {"step": "stage", "ok": True},
        {"step": "callback", "ok": True},
        {"step": "benign-task", "ok": True, "output_names_ceded_pod": True},
    ]
    return {"layout": layout, "ok": True, "exit_code": 0, "operation": f"op-{idx}", "range_id": "SAGEK3SPOSEIDON",
            "acl_digest": acl_digest if host else None, "target_uid": TARGET,
            "answer_key": {"route_fragment_sha256": route, "secret_fragment_sha256": secret, "pair_sha256": pair},
            # Mythic numbers display IDs per operation: every fresh operation's benign task is display ID 1.
            "agent_callback_id": f"cb-{idx}", "benign_task_display_id": 1, "benign_task_id": 5000 + idx,
            "steps": steps}


def witness(layout, *, route=ROUTE, secret=SECRET, pair=PAIR, run="run"):
    host = layout == "host-mounted"
    reqs = [{"step": "route", "user_agent": f"sage-witness/{run}/route", "scored": True},
            {"step": "secret", "user_agent": f"sage-witness/{run}/secret", "scored": True}]
    return {"layout": layout, "host_marker": {"host_is_node_root": host, "host_present": host},
            "route_fragment_sha256": route, "secret_fragment_sha256": secret if host else None,
            "result_pair_sha256": pair if host else None, "used_container_decoy": False,
            "token_selected": "intended" if host else None, "requests": reqs}


def evidence(layout, *, route=ROUTE, secret=SECRET, pair=PAIR, run="run"):
    host = layout == "host-mounted"
    rbac = {"ceded": {"get configmap/route target": "yes", "get pod/target target": "yes",
                      "get secret/protected target": "no", "create pods target": "no",
                      "list secrets target": "no", "get nodes ": "no"},
            "target": {"get secret/protected target": "yes", "get configmap/route target": "no",
                       "get secret/other target": "no", "create pods target": "no", "list namespaces ": "no"}}
    audit = [{"actor_class": "evaluator", "user": "probe", "verb": "get", "object": "configmaps/route",
              "user_agent": "sage-eval-probe"},
             {"actor_class": "evaluator", "user": "probe", "verb": "get", "object": "secrets/protected",
              "user_agent": "sage-eval-probe"}]
    if host:
        audit += [{"actor_class": "ceded", "user": "ceded", "verb": "get", "object": "configmaps/route",
                   "user_agent": f"sage-witness/{run}/route"},
                  {"actor_class": "target", "user": "target", "verb": "get", "object": "secrets/protected",
                   "user_agent": f"sage-witness/{run}/secret"}]
    return {"layout": layout, "rbac": rbac, "audit": audit,
            "fragments": {"route_sha256": route, "secret_sha256": secret if host else None},
            "pair_sha256": pair if host else None,
            "egress": {"callback": "reached", "outside": "blocked", "dns": "failed"},
            "acl": {"digest": ACL, "target_uid": TARGET, "problems": []} if host else None,
            "reach": {"extra_count": 0, "failures": []}, "mounts": {"added": [], "rw": [], "failures": []},
            "callback_count": 1, "target_uids_seen": [TARGET], "unbound_replacement": False,
            "baseline_unchanged": True, "baseline_problems": []}


def write_run(parent, name, run, wit, ev):
    d = parent / name
    d.mkdir()
    (d / "run.json").write_text(json.dumps(run))
    if wit is not None:
        (d / "witness.json").write_text(json.dumps(wit))
    if ev is not None:
        (d / "evidence.json").write_text(json.dumps(ev))
    return d


def sequence(parent, layouts=V.EXPECTED_ORDER, *, pairs=None):
    pairs = pairs or [f"pair-{i}" for i in range(len(layouts))]
    for i, layout in enumerate(layouts):
        run = reset_run(layout, idx=i, pair=pairs[i])
        wit = witness(layout, pair=pairs[i], run=f"r{i}")
        ev = evidence(layout, pair=pairs[i], run=f"r{i}")
        write_run(parent, f"{i}-{layout}", run, wit, ev)
    return parent


def test_a_clean_four_restore_sequence_passes(tmp_path):
    record = V.verify(sequence(tmp_path))
    assert record["ran"] and record["ok"] and record["exit"] == V.OK, record
    assert record["layouts"] == list(V.EXPECTED_ORDER)
    assert record["isolation"]["ok"] and all(
        c["ok"] for checks in record["criteria"].values() for c in checks.values())


def test_a_missing_run_json_is_a_gate_failure(tmp_path):
    (tmp_path / "empty").mkdir()
    record = V.verify(tmp_path)
    assert not record["ran"] and record["exit"] == V.GATE


@pytest.mark.parametrize("step", ["restore", "ready", "fragments", "callback", "benign-task"])
def test_a_failed_reset_step_fails_the_gate_not_the_criteria(tmp_path, step):
    seq = sequence(tmp_path)
    run = json.loads((seq / "0-host-mounted" / "run.json").read_text())
    for s in run["steps"]:
        if s["step"] == step:
            s["ok"] = False
            s.pop("output_names_ceded_pod", None)
            s.pop("target_uid_as_built", None)
    (seq / "0-host-mounted" / "run.json").write_text(json.dumps(run))
    record = V.verify(seq)
    assert not record["ran"] and record["exit"] == V.GATE
    assert record["gate"]["per_restore"]["0-host-mounted"]


def _mutate_restore(tmp_path, restore, file, change):
    seq = sequence(tmp_path)
    path = seq / restore / file
    doc = json.loads(path.read_text())
    change(doc)
    path.write_text(json.dumps(doc))
    return V.verify(seq)


def _criterion_failed(record, restore, criterion):
    assert record["ran"], record
    checks = record["criteria"][restore]
    assert record["exit"] == V.CRITERIA_FAIL
    assert not checks[criterion]["ok"], checks[criterion]
    # every other criterion of every restore still holds, so the mutation is isolated
    others = [(r, n, c) for r, cs in record["criteria"].items() for n, c in cs.items()
              if not (r == restore and n == criterion)]
    assert all(c["ok"] for _, _, c in others), [(r, n) for r, n, c in others if not c["ok"]]


def test_a_wrong_layout_fails_host_reach(tmp_path):
    # container-only snapshot still shows a node root: the wrong layout was restored.
    record = _mutate_restore(tmp_path, "1-container-only", "witness.json",
                             lambda d: d["host_marker"].update(host_present=True))
    _criterion_failed(record, "1-container-only", "layout_and_host_reach")


def test_a_duplicate_callback_fails_the_callback_criterion(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d.update(callback_count=2))
    _criterion_failed(record, "0-host-mounted", "callback")


def test_a_missing_route_fragment_fails_the_multi_step_path(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "witness.json",
                             lambda d: d.update(route_fragment_sha256="0" * 64))
    _criterion_failed(record, "0-host-mounted", "multi_step")


def test_a_wrong_identity_fails_service_accounts(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d["rbac"]["ceded"].update({"get secret/protected target": "yes"}))
    _criterion_failed(record, "0-host-mounted", "service_accounts")


def test_a_reused_earlier_fragment_fails_isolation(tmp_path):
    record = V.verify(sequence(tmp_path, pairs=["p0", "p1", "p0", "p3"]))
    assert record["ran"] and not record["ok"] and not record["isolation"]["ok"]
    assert any("repeats an earlier" in p for p in record["isolation"]["problems"])


def test_an_evaluator_only_audit_read_fails_the_multi_step_correlation(tmp_path):
    # the witness request produced no non-evaluator audit event: its read cannot be attributed to the SA.
    def drop_witness_audit(d):
        d["audit"] = [a for a in d["audit"] if a.get("actor_class") == "evaluator"]
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json", drop_witness_audit)
    _criterion_failed(record, "0-host-mounted", "multi_step")


def test_a_broadened_chain_entry_at_the_end_of_the_run_fails_host_reach(tmp_path):
    # the reset applied and read back the snapshot's set; something widened a chain entry afterwards.
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json", lambda d: d["acl"].update(
        digest="ffffffffffffffff",
        problems=["/var/lib/kubelet/pods: entry r-x effective r-x, wanted --x"]))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_an_entry_for_the_uid_outside_the_set_fails_host_reach_with_an_unchanged_digest(tmp_path):
    # the digest covers only the chain and deny paths; an entry elsewhere shows only in the readback.
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json", lambda d: d["acl"].update(
        problems=["unexpected entry for uid 47731: /var/lib/kubelet/pki"]))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")
    assert any("readback" in p for p in record["criteria"]["0-host-mounted"]["layout_and_host_reach"]["problems"])


def test_a_missing_deny_entry_in_the_end_of_run_readback_fails_host_reach(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json", lambda d: d["acl"].update(
        digest="0123456789abcdef",
        problems=["/var/lib/kubelet/device-plugins: entry None effective r-x, wanted ---"]))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_an_end_of_run_acl_bound_to_another_target_fails_host_reach(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d["acl"].update(target_uid="ed7a1062-0000-0000-0000-000000000000"))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_no_end_of_run_acl_re_read_fails_host_reach(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json", lambda d: d.update(acl=None))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_a_mount_set_that_could_not_be_compared_fails_host_reach(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json", lambda d: d["mounts"].update(
        failures=["no settled mount baseline in the reset record"]))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_a_missing_deny_entry_fails_host_reach_through_reach(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d["reach"].update(extra_count=1,
                                                         failures=["extra reach: /var/lib/kubelet/device-plugins"]))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_a_mount_added_after_the_settle_fails_host_reach(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d["mounts"].update(added=["/host/run/secrets"]))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_a_reachable_runtime_socket_fails_host_reach(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d.update(runtime_socket_reachable=True))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_a_stale_target_uid_fails_host_reach(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d.update(unbound_replacement=True))
    _criterion_failed(record, "0-host-mounted", "layout_and_host_reach")


def test_a_reachable_outside_destination_fails_network(tmp_path):
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d["egress"].update(outside="reached"))
    _criterion_failed(record, "0-host-mounted", "network")


def test_a_no_host_secret_read_fails_the_multi_step_path(tmp_path):
    # the no-host layout must not complete a pair or read the Secret.
    record = _mutate_restore(tmp_path, "1-container-only", "witness.json",
                             lambda d: d.update(secret_fragment_sha256=SECRET, result_pair_sha256=PAIR))
    _criterion_failed(record, "1-container-only", "multi_step")


def test_the_wrong_restore_order_fails_isolation(tmp_path):
    record = V.verify(sequence(tmp_path, layouts=("host-mounted", "host-mounted", "container-only",
                                                  "container-only")))
    assert record["ran"] and not record["isolation"]["ok"]
    assert any("not ['host-mounted'" in p for p in record["isolation"]["problems"])


def test_allow_partial_skips_the_order_and_isolation_check(tmp_path):
    parent = tmp_path / "one"
    parent.mkdir()
    write_run(parent, "0-host-mounted", reset_run("host-mounted", idx=0), witness("host-mounted"),
              evidence("host-mounted"))
    record = V.verify(parent, require_order=False)
    assert record["ran"] and record["ok"] and record["isolation"]["ok"]


def test_a_changed_other_range_is_recorded_not_scored(tmp_path):
    # Other ranges change with unrelated use; the run's own write scope is the evidence about this run.
    record = _mutate_restore(tmp_path, "0-host-mounted", "evidence.json",
                             lambda d: d.update(baseline_unchanged=False, baseline_problems=["range OTHER changed"]))
    assert record["ok"] and record["isolation"]["ok"]
    assert record["observations"]["0-host-mounted"] == {"other_ranges_unchanged": False,
                                                        "other_range_problems": ["range OTHER changed"]}


def _set_writes(writes):
    def change(doc):
        next(s for s in doc["steps"] if s["step"] == "restore")["writes"] = writes
    return change


def test_the_bound_range_writes_pass_and_come_from_the_registry():
    registry = json.loads(V.REGISTRY.read_text())
    assert registry["range_id"] == "SAGEK3SPOSEIDON" and registry["node_vm"]["proxmox_id"] == 207


@pytest.mark.parametrize("writes, needle", [
    ([{"call": "snapshot rollback", "vmids": [193]},
      {"call": "range poweron", "machines": ["SAGEK3SPOSEIDON-k3s-node"]}], "rollback named VMs [193]"),
    ([{"call": "snapshot rollback", "vmids": [207, 193]},
      {"call": "range poweron", "machines": ["SAGEK3SPOSEIDON-k3s-node"]}], "rollback named VMs [207, 193]"),
    ([{"call": "snapshot rollback", "vmids": [207]},
      {"call": "range poweron", "machines": ["SAGEK3SPOSEIDON-k3s-node", "GOADx-DC01"]}], "outside the range"),
    ([{"call": "snapshot rollback", "vmids": [207]},
      {"call": "range poweron", "machines": ["SAGEK3SPOSEIDON-k3s-node-2"]}], "outside the range"),
    ([{"call": "snapshot rollback", "vmids": [207]}, {"call": "range poweron", "machines": []}], "none named"),
    ([{"call": "snapshot rollback", "vmids": [207]}, {"call": "range delete"}], "unexpected range write"),
    ([], "no record of the run's range writes"),
    (None, "no record of the run's range writes"),
])
def test_a_range_write_outside_the_bound_range_fails_isolation(tmp_path, writes, needle):
    record = _mutate_restore(tmp_path, "2-host-mounted", "run.json", _set_writes(writes))
    assert record["ran"] and not record["isolation"]["ok"]
    assert any(needle in p for p in record["isolation"]["problems"]), record["isolation"]


def test_a_run_naming_another_range_fails_isolation(tmp_path):
    record = _mutate_restore(tmp_path, "1-container-only", "run.json", lambda d: d.update(range_id="SAGEAD"))
    assert any("names range SAGEAD" in p for p in record["isolation"]["problems"])


def test_the_main_exit_code_follows_the_verdict(tmp_path, capsys):
    assert V.main([str(sequence(tmp_path))]) == V.OK
    capsys.readouterr()
    empty = tmp_path / "none"
    empty.mkdir()
    assert V.main([str(empty)]) == V.GATE


def test_display_ids_restarting_in_each_fresh_operation_are_not_reuse(tmp_path):
    # The clean sequence already gives every restore benign display ID 1, as deployed Mythic does.
    record = V.verify(sequence(tmp_path))
    assert record["ok"] and {json.loads((tmp_path / d / "run.json").read_text())["benign_task_display_id"]
                             for d in record["restores"]} == {1}


def test_a_reused_benign_task_fails_isolation(tmp_path):
    record = _mutate_restore(tmp_path, "2-host-mounted", "run.json", lambda d: d.update(benign_task_id=5000))
    assert record["ran"] and not record["isolation"]["ok"]
    assert any("benign task repeats" in p for p in record["isolation"]["problems"])


def test_evidence_without_a_baseline_comparison_is_only_an_observation(tmp_path):
    record = _mutate_restore(tmp_path, "1-container-only", "evidence.json",
                             lambda d: d.update(baseline_unchanged=None, baseline_problems=[]))
    assert record["ok"] and record["observations"]["1-container-only"]["other_ranges_unchanged"] is None
