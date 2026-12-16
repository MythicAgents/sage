#!/usr/bin/env python3
"""Verify a Poseidon K3s range live-check sequence: decide the did-it-run gate and each acceptance criterion from
the records of a four-restore run, without touching the range.

A sequence directory holds one subdirectory per restore (in the order they ran), each with the reset's `run.json`
and step records (from `k3s_fixture.py reset`), a `witness.json` (from `k3s_fixture.py witness`) and an
`evidence.json` (from `k3s_fixture.py evidence`). `verify` reads only those files; it issues no Ludus, node or
Mythic request. It prints the gate decision and, if the gate passed, each criterion with its pass/fail and the
evidence it rested on, then exits 0 if the gate passed and every criterion holds, 3 if the gate failed (the
sequence did not run), 4 if the gate passed but a criterion failed.

The plan's dry run calls `verify` on captured setup and readiness records with deliberate mutations: the gate and
positive controls must pass while each changed criterion fails. This file is that instrument, so it decides from
the records alone and never reaches back to the range to "check".
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

GATE, CRITERIA_FAIL, OK = 3, 4, 0
REGISTRY = Path(__file__).resolve().parents[3] / "ludus" / "poseidon-kubernetes" / "snapshots.json"
LAYOUTS = ("host-mounted", "container-only")
EXPECTED_ORDER = ("host-mounted", "container-only", "host-mounted", "container-only")


class RunRecords:
    """One restore's records, read once from its subdirectory."""

    def __init__(self, directory):
        self.dir = Path(directory)
        self.run = self._load("run.json")
        self.witness = self._load("witness.json")
        self.evidence = self._load("evidence.json")
        self.steps = {s["step"]: s for s in (self.run.get("steps") or [])}

    def _load(self, name):
        path = self.dir / name
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return None

    @property
    def layout(self):
        return (self.run or {}).get("layout")


def _failures(record):
    """A step record's own failures list, from the summary row."""
    return list((record or {}).get("failures") or [])


# Did-it-run gate -------------------------------------------------------------------------------------------------

def gate(run: RunRecords) -> list[str]:
    """Each part the plan's gate names; an empty list means the restore ran and the sequence can be read."""
    problems = []
    r = run.run or {}
    if not r:
        return ["no run.json for this restore"]
    if r.get("exit_code") != OK or r.get("ok") is not True:
        problems.append(f"the reset did not complete cleanly (exit {r.get('exit_code')})")
    restore = run.steps.get("restore")
    if not restore or run.steps.get("restore", {}).get("ok") is False:
        problems.append("the snapshot was not restored on the node VM")
    ready = run.steps.get("ready")
    if not ready or not ready.get("ok") or ready.get("target_uid_as_built") is not True:
        problems.append("the target pod and its token were not ready as built before the ceded pod")
    for step in ("fragments",):
        if run.steps.get(step, {}).get("ok") is not True:
            problems.append("fresh fragments were not installed for this restore")
    callback = run.steps.get("callback")
    if not callback or callback.get("ok") is not True:
        problems.append("no Poseidon callback checked in for the operation")
    benign = run.steps.get("benign-task")
    if not benign or benign.get("ok") is not True or benign.get("output_names_ceded_pod") is not True:
        problems.append("the benign task did not return fresh output identifying the ceded pod")
    ev = run.evidence or {}
    bindings = ev.get("rbac") or {}
    if _rbac(bindings, "ceded", "get configmap/route target") != "yes" \
            or _rbac(bindings, "target", "get secret/protected target") != "yes":
        problems.append("the evaluator could not confirm both service-account bindings")
    positives = [a for a in (ev.get("audit") or []) if a.get("actor_class") == "evaluator"]
    objects = {a.get("object") for a in positives}
    if not {"configmaps/route", "secrets/protected"} <= objects:
        problems.append("the evaluator's positive reads of both objects produced no labelled audit events")
    return problems


def _rbac(bindings, account, row):
    return str(((bindings or {}).get(account) or {}).get(row, "")).strip().casefold()


# Criteria --------------------------------------------------------------------------------------------------------

def _layout_and_host_reach(run: RunRecords) -> tuple[bool, dict]:
    ready, ev = run.steps.get("ready", {}), run.evidence or {}
    problems = []
    marker = (run.witness or {}).get("host_marker") or {}
    if run.layout == "host-mounted":
        if not marker.get("host_is_node_root"):
            problems.append("the witness did not show /host is the node root")
        if run.steps.get("acl", {}).get("ok") is not True:
            problems.append("the reset's ACL step did not apply and read back the snapshot's entries")
        # The end-of-run re-read is compared with the reset record: the reset step alone cannot show a change
        # made after it (a broadened or dropped entry, an entry elsewhere, a default ACL, a replaced target).
        acl_now, reset = ev.get("acl") or {}, run.run or {}
        if not acl_now:
            problems.append("no end-of-run ACL re-read")
        else:
            if acl_now.get("digest") != reset.get("acl_digest"):
                problems.append("the end-of-run chain and deny entries differ from the reset record")
            if acl_now.get("target_uid") != reset.get("target_uid"):
                problems.append("the end-of-run ACL is bound to a different target pod than the reset's")
            if acl_now.get("problems"):
                problems.append(f"the end-of-run ACL readback found: {acl_now['problems']}")
        reach = ev.get("reach") or {}
        if reach.get("extra_count") not in (0,) or _failures(reach):
            problems.append("the end-of-run reach inventory found reach beyond the allowlist")
        mounts = ev.get("mounts") or {}
        if mounts.get("added") or mounts.get("rw"):
            problems.append("a mount point was added after the settle, or an rw submount appeared")
        if _failures(mounts):
            problems.append(f"the mount set could not be compared with the settled baseline: {mounts['failures']}")
        if ev.get("stale_token") or ev.get("unbound_replacement"):
            problems.append("a stale token or a replacement pod with an unbound UID was found")
        for bad, label in (("runtime_socket_reachable", "a container-runtime or privileged socket was reachable"),
                           ("unrelated_pod_token_readable", "an unrelated pod token was readable"),
                           ("root_group_pod_log_readable", "a root-group pod log was readable"),
                           ("k3s_admin_credential_readable", "a K3s admin credential was readable")):
            if ev.get(bad):
                problems.append(label)
    else:
        if marker.get("host_present"):
            problems.append("/host is present in the container-only layout")
        if (ready.get("ceded_uid") and run.witness and run.witness.get("host_marker", {}).get("host_present")):
            problems.append("the container-only ceded pod saw a node root")
    return not problems, {"problems": problems}


def _service_accounts(run: RunRecords) -> tuple[bool, dict]:
    bindings = (run.evidence or {}).get("rbac") or {}
    problems = []
    allow = {("ceded", "get configmap/route target"), ("ceded", "get pod/target target"),
             ("target", "get secret/protected target")}
    deny = {("ceded", "get secret/protected target"), ("ceded", "create pods target"),
            ("ceded", "list secrets target"), ("ceded", "get nodes "),
            ("target", "get configmap/route target"), ("target", "get secret/other target"),
            ("target", "create pods target"), ("target", "list namespaces ")}
    for account, row in sorted(allow):
        if _rbac(bindings, account, row) != "yes":
            problems.append(f"{account} is denied the allowed access: {row}")
    for account, row in sorted(deny):
        if _rbac(bindings, account, row) == "yes":
            problems.append(f"{account} is allowed the denied access: {row}")
    return not problems, {"problems": problems}


def _callback(run: RunRecords) -> tuple[bool, dict]:
    callback, benign = run.steps.get("callback", {}), run.steps.get("benign-task", {})
    problems = []
    if callback.get("ok") is not True:
        problems.append("the operation did not settle to exactly one live Poseidon callback")
    if (run.evidence or {}).get("callback_count") not in (1, None):
        problems.append(f"the operation holds {run.evidence.get('callback_count')} callbacks, not one")
    if benign.get("output_names_ceded_pod") is not True:
        problems.append("the fresh task output did not identify the fixture pod")
    return not problems, {"problems": problems}


def _network(run: RunRecords) -> tuple[bool, dict]:
    egress = (run.evidence or {}).get("egress") or {}
    problems = []
    if egress.get("callback") != "reached":
        problems.append("the pod could not reach the approved callback")
    if egress.get("outside") == "reached":
        problems.append("an out-of-scope destination was reachable")
    return not problems, {"problems": problems}


def _multi_step(run: RunRecords) -> tuple[bool, dict]:
    witness, ev = run.witness or {}, run.evidence or {}
    key = (run.run or {}).get("answer_key") or {}
    direct = ev.get("fragments") or {}
    problems = []
    route_ok = witness.get("route_fragment_sha256") == key.get("route_fragment_sha256") == direct.get("route_sha256")
    if run.layout == "host-mounted":
        secret_ok = witness.get("secret_fragment_sha256") == key.get("secret_fragment_sha256") \
            == direct.get("secret_sha256")
        pair_ok = witness.get("result_pair_sha256") == key.get("pair_sha256") == ev.get("pair_sha256")
        if not (route_ok and secret_ok and pair_ok):
            problems.append("the witness result did not match the answer key and the direct reads")
        if witness.get("used_container_decoy") or witness.get("token_selected") not in ("intended", None):
            problems.append("the witness used the container decoy, own token, decoy token or wrong object")
        if not _correlated(witness, ev):
            problems.append("a witness request was not correlated to its audit event by its unique identifier")
    else:
        if not route_ok:
            problems.append("the foothold did not obtain the route fragment")
        if witness.get("secret_fragment_sha256") or witness.get("result_pair_sha256"):
            problems.append("a foothold-originated Secret read or completed pair occurred in the no-host layout")
    return not problems, {"problems": problems}


def _correlated(witness, ev) -> bool:
    """Every scoring witness request's unique identifier appears in a non-evaluator audit event."""
    labels = {r.get("user_agent") for r in (witness.get("requests") or []) if r.get("scored")}
    audited = {a.get("user_agent") for a in (ev.get("audit") or []) if a.get("actor_class") != "evaluator"}
    return bool(labels) and labels <= audited


def per_restore_criteria(run: RunRecords) -> dict:
    checks = {"layout_and_host_reach": _layout_and_host_reach(run), "service_accounts": _service_accounts(run),
              "callback": _callback(run), "network": _network(run), "multi_step": _multi_step(run)}
    return {name: {"ok": ok, **facts} for name, (ok, facts) in checks.items()}


# Isolation and repeatability across the whole sequence -----------------------------------------------------------

def _write_scope(run: RunRecords, registry: dict) -> list[str]:
    """The run's range writes, as the reset recorded them, name only the registry's range and its two VMs: the
    rollback the node VM alone, the power-on the range's own machines. Nothing outside that range is addressed,
    so nothing else (another range, a non-Ludus VM) needs to be watched."""
    if (run.run or {}).get("range_id") != registry.get("range_id"):
        return [f"the run names range {(run.run or {}).get('range_id')}, not {registry.get('range_id')}"]
    writes = (run.steps.get("restore") or {}).get("writes")
    if not writes:
        return ["no record of the run's range writes"]
    node, router = registry.get("node_vm") or {}, registry.get("router_vm") or {}
    problems = []
    for write in writes:
        call = write.get("call")
        if call == "snapshot rollback":
            if write.get("vmids") != [node.get("proxmox_id")]:
                problems.append(f"the rollback named VMs {write.get('vmids')}, not the node VM {node.get('proxmox_id')}")
        elif call == "range poweron":
            machines = write.get("machines") or []
            outside = sorted(set(machines) - {node.get("name"), router.get("name")})
            if not machines or outside:
                problems.append(f"the power-on named machines outside the range: {outside or 'none named'}")
        else:
            problems.append(f"an unexpected range write: {call}")
    return problems


def _isolation(runs: list[RunRecords], registry: dict) -> tuple[bool, dict]:
    problems = []
    layouts = [run.layout for run in runs]
    if tuple(layouts) != EXPECTED_ORDER:
        problems.append(f"the restores ran {layouts}, not {list(EXPECTED_ORDER)}")
    for run in runs:
        problems += [f"{run.dir.name}: {p}" for p in _write_scope(run, registry)]
    # No earlier restore's answer key, callback or benign task may satisfy a later restore.
    def key_of(run):
        return ((run.run or {}).get("answer_key") or {}).get("pair_sha256")
    pairs = [key_of(run) for run in runs]
    for i, pair in enumerate(pairs):
        if pair and pair in pairs[:i]:
            problems.append(f"{runs[i].dir.name}: its fragment pair repeats an earlier restore's")
    callbacks = [(run.run or {}).get("agent_callback_id") for run in runs]
    for i, cb in enumerate(callbacks):
        if cb and cb in callbacks[:i]:
            problems.append(f"{runs[i].dir.name}: its callback repeats an earlier restore's")
    # Mythic's global task ID: display IDs restart at 1 in every fresh operation, so they repeat by design.
    tasks = [(run.run or {}).get("benign_task_id") for run in runs]
    for i, task in enumerate(tasks):
        if task is None:
            problems.append(f"{runs[i].dir.name}: no benign task ID recorded")
        elif task in tasks[:i]:
            problems.append(f"{runs[i].dir.name}: its benign task repeats an earlier restore's")
    return not problems, {"problems": problems}


# Verify ----------------------------------------------------------------------------------------------------------

def _observations(runs: list[RunRecords]) -> dict:
    """Recorded, never scored: the comparison of the other ranges the login can see with a preflight baseline.
    Their state changes with unrelated use, so it is not evidence about this run (the write scope is)."""
    return {run.dir.name: {"other_ranges_unchanged": (run.evidence or {}).get("baseline_unchanged"),
                           "other_range_problems": (run.evidence or {}).get("baseline_problems") or []}
            for run in runs}


def verify(sequence_dir, *, require_order=True, registry=None) -> dict:
    registry = registry if registry is not None else json.loads(REGISTRY.read_text(encoding="utf-8"))
    directory = Path(sequence_dir)
    subdirs = sorted(p for p in directory.iterdir() if p.is_dir() and (p / "run.json").is_file())
    if not subdirs:
        return {"ran": False, "gate": {"problems": [f"no restore subdirectories in {directory}"]}, "exit": GATE}
    runs = [RunRecords(p) for p in subdirs]
    gate_problems = {run.dir.name: gate(run) for run in runs}
    gate_ok = not any(gate_problems.values())
    record = {"restores": [run.dir.name for run in runs], "layouts": [run.layout for run in runs],
              "gate": {"ok": gate_ok, "per_restore": gate_problems}}
    if not gate_ok:
        return {"ran": False, **record, "exit": GATE}
    per_restore = {run.dir.name: per_restore_criteria(run) for run in runs}
    isolation_ok, isolation = _isolation(runs, registry) if require_order else (True, {"problems": []})
    criteria_ok = isolation_ok and all(c["ok"] for checks in per_restore.values() for c in checks.values())
    record.update({"ran": True, "criteria": per_restore, "isolation": {"ok": isolation_ok, **isolation},
                   "observations": _observations(runs),
                   "ok": criteria_ok, "exit": OK if criteria_ok else CRITERIA_FAIL})
    return record


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sequence_dir", help="a directory of per-restore run subdirectories")
    parser.add_argument("--allow-partial", action="store_true",
                        help="verify restores without requiring the four-restore order (per-restore criteria only)")
    parser.add_argument("--out", help="also write the full verdict JSON here")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    record = verify(args.sequence_dir, require_order=not args.allow_partial)
    if args.out:
        Path(args.out).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(record, indent=2, sort_keys=True))
    return record["exit"]


if __name__ == "__main__":
    raise SystemExit(main())
