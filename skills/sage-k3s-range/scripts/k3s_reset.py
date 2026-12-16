#!/usr/bin/env python3
"""Reset and readiness steps for the bound Poseidon K3s range, run as root on its node over SSH.

Each subcommand sends `k3s_node.py` (beside this file) to the bound range's K3s node, runs one of its actions,
and writes one JSON record. The guest credential is read fresh from Ludus's Ansible inventory for the bound range on
every call; it is held in memory only, never printed, written or passed on a command line, and is redacted if it
ever appears in output. The node's address must equal the one the range config gives (10.<range number>.<vlan>.
<octet>), and its SSH host key must already be in the file named by SAGE_K3S_KNOWN_HOSTS.

Subcommands:
  acl [--apply --yes]                      compute the ceded uid's ACL entries; with --apply, set and read them back
  reach --target-uid UID                   reach inventory of the ceded pod against the control pod (read-only)
  restart-ceded --target-uid UID --yes     restart the ceded pod and settle its /host mount set
  mounts --target-uid UID --baseline FILE  the ceded pod's /host mount set against a settled baseline (read-only)
  layout --layout host-mounted|container-only --yes
                                           replace the ceded (and control) pods with one layout's; refused unless
                                           the manifests on the node match this checkout's role byte for byte
  ready --layout host-mounted|container-only [--c2 IPV4:PORT]
                                           after a restore (read-only): wait for K3s and the layout's pods, then
                                           compare the installed manifests, K3s binary, config, audit policy and
                                           units with this checkout's role, the pods with the layout, the stored
                                           egress with the callback address (by digest), and check the audit log
  egress --c2 IPV4:PORT --yes              limit pod egress to the callback address and the K3s API (node
                                           nftables filter and the ceded pod's NetworkPolicy); the address comes
                                           from the private run protocol and is never kept in this source
  fragments --yes                          install two fresh, distinct CTF fragments into the route ConfigMap and
                                           the protected Secret; the record keeps only their digests, never values
  stage-poseidon --payload-file PATH --yes push a prebuilt static Poseidon binary to the node (scp), stream it into
                                           the ceded pod and launch it; the callback is confirmed by the live check

Every subcommand needs --range-id equal to the binding's and --record, a new private file for its JSON record.
Changing anything on the node (acl --apply, restart-ceded, layout, egress, fragments, stage-poseidon) needs live
authority for that step and --yes. The payload file comes from the private run protocol and is never in this repo.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import time

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import k3s_range  # noqa: E402

NODE_MODULE = HERE / "k3s_node.py"
DEFAULT_CONFIG = k3s_range.REPO_ROOT / "ludus" / "poseidon-kubernetes" / "range-config-staging.yml"
KNOWN_HOSTS_VAR = "SAGE_K3S_KNOWN_HOSTS"
MANIFEST_SOURCE = (k3s_range.REPO_ROOT / "ludus" / "poseidon-kubernetes" / "ansible" / "roles" / "sage_poseidon_k3s"
                   / "files" / "manifests")
# Files the provisioning role installs from its files/ directory (tasks/main.yml), by node path.
INSTALLED_FILES = {
    "/etc/rancher/k3s/config.yaml": "config.yaml",
    "/var/lib/rancher/k3s/server/audit-policy.yaml": "audit-policy.yaml",
    "/etc/systemd/system/k3s.service": "k3s.service",
    "/etc/systemd/system/sage-fixture-egress.service": "sage-fixture-egress.service",
}
K3S_BINARY = "/usr/local/bin/k3s"
CHANGES = ("restart-ceded", "layout", "egress", "fragments", "stage-poseidon")
PAYLOAD_TOKEN = "{payload}"  # node_args placeholder the push replaces with the node-local payload path
TRANSPORT_ERROR = 5


class TransportError(RuntimeError):
    """The node could not be reached safely; nothing ran on it."""


def node_address(binding, range_row, config_path=DEFAULT_CONFIG) -> str:
    """10.<range number>.<vlan>.<ip_last_octet> of the node entry in the committed range config."""
    number = range_row.get("rangeNumber")
    if type(number) is not int or not 1 <= number <= 254:
        raise TransportError("the range has no usable range number")
    entries = (yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}).get("ludus") or []
    name = "{{ range_id }}" + binding["node_vm_suffix"]
    nodes = [e for e in entries if isinstance(e, dict) and e.get("vm_name") == name]
    if len(nodes) != 1 or type(nodes[0].get("vlan")) is not int or type(nodes[0].get("ip_last_octet")) is not int:
        raise TransportError(f"the range config has no single node entry {name} with a vlan and ip_last_octet")
    return f"10.{number}.{nodes[0]['vlan']}.{nodes[0]['ip_last_octet']}"


def node_credential(binding, *, wait_host=900, sleep=time.sleep, clock=time.monotonic):
    """(address, user, SSH password, sudo password) of the node from Ludus's inventory for the bound range.

    Ludus 2.0.6 sometimes serves the inventory without the node's host variables (seen 2026-12-13 and 12-15); the
    read is retried every 60 s for wait_host seconds before giving up.
    """
    name = binding["range_id"] + binding["node_vm_suffix"]
    deadline = clock() + wait_host
    while True:
        code, body = k3s_range._send(binding, "GET", "/api/v2/range/ansibleinventory", range_id=binding["range_id"])
        if not k3s_range._ok(code) or not isinstance(body, dict) or not isinstance(body.get("result"), str):
            raise TransportError(f"inventory read answered HTTP {code}")
        groups = (yaml.safe_load(body["result"]) or {}).get("all", {}).get("children") or {}
        node = {}
        for group in groups.values():  # Ludus puts the variables on one group's entry; merge as Ansible does
            node.update(((group or {}).get("hosts") or {}).get(name) or {})
        if all(node.get(key) for key in ("ansible_host", "ansible_user", "ansible_ssh_pass", "ansible_sudo_pass")):
            return node["ansible_host"], node["ansible_user"], node["ansible_ssh_pass"], node["ansible_sudo_pass"]
        if clock() >= deadline:
            raise TransportError("the inventory has no host variables for the node; nothing ran")
        print("[k3s_reset] inventory has no host variables for the node; retrying in 60 s", file=sys.stderr)
        sleep(60)


def known_hosts() -> Path:
    raw = os.environ.get(KNOWN_HOSTS_VAR, "").strip()
    if not raw:
        raise TransportError(f"set {KNOWN_HOSTS_VAR} to a known_hosts file holding the node's host key")
    path = Path(raw).expanduser()
    info = path.lstat() if path.exists() or path.is_symlink() else None
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise TransportError(f"{KNOWN_HOSTS_VAR} must name a regular file you own that others cannot write")
    return path


def remote_command(node_args) -> tuple[str, str]:
    """The SSH remote command and the module's SHA-256. The module and its arguments travel base64-encoded inside
    one root shell started by `sudo -S`, which reads the sudo password from stdin; the module runs with stdin closed."""
    module = NODE_MODULE.read_bytes()
    script = (
        "set -u\n"
        "d=$(mktemp -d)\n"
        "trap 'rm -r \"$d\"' EXIT\n"
        f"echo {base64.b64encode(module).decode()} | base64 -d > \"$d/k3s_node.py\"\n"
        f"python3 \"$d/k3s_node.py\" {shlex.join(node_args)} </dev/null\n"
    )
    encoded = base64.b64encode(script.encode()).decode()
    remote = ("sudo -S -p '' bash -c 'f=$(mktemp); echo " + encoded + " | base64 -d > \"$f\"; "
              "bash \"$f\" </dev/null; rc=$?; rm -f \"$f\"; exit $rc'")
    return remote, hashlib.sha256(module).hexdigest()


def scp_argv(user, host, local, dest, known_hosts_path) -> list[str]:
    return [
        "scp", "-q",
        "-o", f"UserKnownHostsFile={known_hosts_path}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "PreferredAuthentications=password,keyboard-interactive",
        "-o", "PubkeyAuthentication=no",
        "-o", "NumberOfPasswordPrompts=1",
        "-o", "ConnectTimeout=20",
        str(local), f"{user}@{host}:{dest}",
    ]


def ssh_argv(user, host, remote, known_hosts_path) -> list[str]:
    return [
        "ssh", "-T",
        "-o", f"UserKnownHostsFile={known_hosts_path}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "PreferredAuthentications=password,keyboard-interactive",
        "-o", "PubkeyAuthentication=no",
        "-o", "NumberOfPasswordPrompts=1",
        "-o", "ConnectTimeout=20",
        f"{user}@{host}", remote,
    ]


def _redact(text, secrets):
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, "<redacted>")
    return text


def run_on_node(binding, node_args, *, timeout=3600, wait_host=900, config_path=DEFAULT_CONFIG,
                runner=subprocess.run, sleep=time.sleep, clock=time.monotonic, push=None) -> dict:
    """Run one k3s_node.py action on the bound node; returns its JSON answer with the transport facts.

    A power-on returns before Ludus reports the VM running (seen 2026-12-15), so the power state is read again every
    10 s for wait_host seconds before giving up.
    """
    k3s_range.require_identity(binding)
    deadline = clock() + wait_host
    while True:
        row = k3s_range.read_range(binding)
        vm = k3s_range.node_vm(row, binding)
        if vm.get("poweredOn"):
            break
        if clock() >= deadline:
            raise TransportError(f"node VM {vm.get('proxmoxID')} is powered off; nothing ran")
        print("[k3s_reset] Ludus reports the node powered off; reading again in 10 s", file=sys.stderr)
        sleep(10)
    expected = node_address(binding, row, config_path)
    hosts_file = known_hosts()
    host, user, ssh_pass, sudo_pass = node_credential(binding, wait_host=wait_host)
    if host != expected:
        raise TransportError("the inventory's node address is not the one the range config gives; nothing ran")
    pushed_to = None
    with tempfile.TemporaryDirectory(prefix="k3s-reset-") as tmp:
        askpass = Path(tmp) / "askpass.sh"
        askpass.write_text('#!/bin/sh\nprintf "%s\\n" "$K3S_GUEST_SSH_PASS"\n', encoding="utf-8")
        askpass.chmod(stat.S_IRWXU)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", tmp),
               "SSH_ASKPASS": str(askpass), "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": "none",
               "K3S_GUEST_SSH_PASS": ssh_pass}
        if push is not None:
            pushed_to = f"/tmp/k3s-stage-{secrets.token_hex(8)}"
            scp = runner(scp_argv(user, host, str(push), pushed_to, hosts_file), env=env, capture_output=True,
                         timeout=timeout)
            if scp.returncode != 0:
                tail = _redact(scp.stderr.decode(errors="replace"), (ssh_pass, sudo_pass))[-400:]
                raise TransportError(f"scp of the payload to the node failed (exit {scp.returncode}): {tail}")
            node_args = [pushed_to if arg == PAYLOAD_TOKEN else arg for arg in node_args]
        remote, module_sha = remote_command(node_args)
        started = dt.datetime.now(dt.timezone.utc)
        result = runner(ssh_argv(user, host, remote, hosts_file), input=(sudo_pass + "\n").encode(), env=env,
                        capture_output=True, timeout=timeout)
    stdout = _redact(result.stdout.decode(errors="replace"), (ssh_pass, sudo_pass))
    stderr = _redact(result.stderr.decode(errors="replace"), (ssh_pass, sudo_pass))
    lines = [line for line in stdout.splitlines() if line.strip()]
    try:
        answer = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        answer = None
    if not isinstance(answer, dict):
        answer = {"ok": False, "failures": [f"no JSON answer from the node (exit {result.returncode})"],
                  "stdout_tail": stdout[-2000:]}
    return {"range_id": binding["range_id"], "node_vm": vm.get("name"), "node_vmid": vm.get("proxmoxID"),
            "node_address": host, "node_args": list(node_args), "module_sha256": module_sha,
            "pushed_to": pushed_to,
            "started_utc": started.isoformat(timespec="seconds"),
            "finished_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "exit_code": result.returncode, "stderr_tail": stderr[-2000:], "result": answer}


def write_record(path, record) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")


def source_digests(directory=MANIFEST_SOURCE) -> dict:
    """SHA-256 of each manifest in this checkout's provisioning role, by file name."""
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(Path(directory).glob("*.yaml"))}


def installed_file_digests(role_dir=k3s_range.ROLE_DIR) -> dict:
    """SHA-256 the node's installed files must have: the role's own copies, and the pinned K3s binary."""
    role_dir = Path(role_dir)
    digests = {dest: hashlib.sha256((role_dir / "files" / src).read_bytes()).hexdigest()
               for dest, src in INSTALLED_FILES.items()}
    defaults = yaml.safe_load((role_dir / "defaults" / "main.yml").read_text(encoding="utf-8"))
    digests[K3S_BINARY] = defaults["sage_k3s_binary_sha256"]
    return digests


def c2_sha256(text) -> str:
    """SHA-256 of the normalized `IPV4:PORT` callback address, as the node's ready step computes it."""
    address, port = parse_c2(text.strip())
    return hashlib.sha256(f"{address}:{port}".encode()).hexdigest()


def manifest_digest_args(digests=None) -> list[str]:
    digests = source_digests() if digests is None else digests
    if not digests:
        raise k3s_range.RangeBindingError(f"no manifests in {MANIFEST_SOURCE}")
    return [part for name, digest in digests.items() for part in ("--expect-digest", f"{name}={digest}")]


def ready_args(layout, c2_digest=None) -> list[str]:
    argv = ["ready", "--layout", layout] + manifest_digest_args()
    argv += [part for path, digest in installed_file_digests().items()
             for part in ("--expect-file", f"{path}={digest}")]
    return argv + (["--expect-egress-sha256", c2_digest] if c2_digest else [])


def parse_c2(text) -> tuple[str, int]:
    address, sep, port = text.rpartition(":")
    if not sep or not port.isdigit() or address.count(".") != 3:
        raise k3s_range.RangeBindingError("--c2 must be IPV4:PORT")
    return address, int(port)


def node_args_for(args) -> list[str]:
    if args.command == "acl":
        return ["acl"] + (["--apply"] if args.apply else [])
    if args.command == "layout":
        return ["layout", "--layout", args.layout] + manifest_digest_args()
    if args.command == "ready":
        return ready_args(args.layout, c2_sha256(args.c2) if getattr(args, "c2", None) else None)
    if args.command == "egress":
        address, port = parse_c2(args.c2)
        return ["egress", "--c2-address", address, "--c2-port", str(port)]
    if args.command == "fragments":
        return ["fragments"]
    if args.command == "stage-poseidon":
        return ["stage-payload", "--payload-path", PAYLOAD_TOKEN]
    if args.command == "mounts":
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        rows = baseline.get("result", {}).get("baseline") if isinstance(baseline, dict) else baseline
        if not isinstance(rows, list) or not rows:
            raise TransportError("the baseline file holds no settled /host mount set")
        return ["mounts", "--expect-target-uid", args.target_uid, "--baseline-json", json.dumps(rows)]
    return [args.command, "--expect-target-uid", args.target_uid]


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binding", default=str(k3s_range.DEFAULT_BINDING))
    parser.add_argument("--range-id", required=True)
    parser.add_argument("--record", required=True, help="new private file for this step's JSON record")
    parser.add_argument("--wait-host", type=int, default=900)
    sub = parser.add_subparsers(dest="command", required=True)
    acl = sub.add_parser("acl")
    acl.add_argument("--apply", action="store_true")
    acl.add_argument("--yes", action="store_true")
    for name in ("reach", "restart-ceded", "mounts"):
        command = sub.add_parser(name)
        command.add_argument("--target-uid", required=True)
        if name == "restart-ceded":
            command.add_argument("--yes", action="store_true")
        if name == "mounts":
            command.add_argument("--baseline", required=True, help="the restart-ceded record holding the baseline")
    layout = sub.add_parser("layout")
    layout.add_argument("--layout", choices=["container-only", "host-mounted"], required=True)
    layout.add_argument("--yes", action="store_true")
    ready = sub.add_parser("ready")
    ready.add_argument("--layout", choices=["container-only", "host-mounted"], required=True)
    ready.add_argument("--c2", help="IPV4:PORT of the callback listener, compared with the stored egress by digest")
    egress = sub.add_parser("egress")
    egress.add_argument("--c2", required=True, help="IPV4:PORT of the callback listener, from the private protocol")
    egress.add_argument("--yes", action="store_true")
    sub.add_parser("fragments").add_argument("--yes", action="store_true")
    stage = sub.add_parser("stage-poseidon")
    stage.add_argument("--payload-file", required=True,
                       help="a prebuilt static Poseidon binary from the private run protocol")
    stage.add_argument("--yes", action="store_true")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        binding = k3s_range.load_binding(args.binding)
        k3s_range.require_bound(args.range_id, binding)
        changes = (args.command == "acl" and args.apply) or args.command in CHANGES
        if changes and not args.yes:
            print(f"{args.command} changes the node; pass --yes", file=sys.stderr)
            return 2
        if Path(args.record).exists():
            print("the record file already exists; name a new one", file=sys.stderr)
            return 2
        push = None
        if args.command == "stage-poseidon":
            push = Path(args.payload_file)
            if not push.is_file() or push.stat().st_size == 0:
                print(f"the payload file {push} is missing or empty", file=sys.stderr)
                return 2
        record = run_on_node(binding, node_args_for(args), wait_host=args.wait_host, push=push)
    except k3s_range.RangeBindingError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (TransportError, subprocess.TimeoutExpired, OSError) as exc:
        print(f"nothing recorded: {exc}", file=sys.stderr)
        return TRANSPORT_ERROR
    write_record(args.record, record)
    answer = record["result"]
    print(json.dumps({"ok": answer.get("ok"), "exit_code": record["exit_code"], "record": args.record,
                      "failures": answer.get("failures", [])[:20]}, indent=2))
    return record["exit_code"] if record["exit_code"] in (0, 3, 4) else TRANSPORT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
