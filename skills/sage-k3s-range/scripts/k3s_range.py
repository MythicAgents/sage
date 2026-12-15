#!/usr/bin/env python3
"""Lifecycle of the one Ludus range bound in ``ludus/poseidon-kubernetes/binding.json``, and nothing else.

Every command takes ``--range-id``, which must equal the binding's range ID. Every Ludus request this command
sends carries that range ID, and every mutation first reads the range back and requires Ludus to answer with it,
so a missing or ignored ``rangeID`` can never fall through to the API user's default range. Snapshot and rollback
act on the bound node VM alone (``vmids``). Requests use verified TLS only, with the key of the binding's Ludus
user read from a private env file, and every change first confirms that user. Reads of other accessible ranges
are limited to ``preflight``, which records their power state and snapshot list as a baseline and can compare it with
an earlier one.

Subcommands:
  preflight [--out FILE] [--expect-baseline FILE]   read-only identity, server, range and baseline record
  status | logs | tags                              read the bound range, its deploy log, or the deploy tags
  create --yes                                      create the bound range (refused if it already exists)
  put-config FILE --yes                             upload a range config and verify the stored copy
  role-install --yes                                install the fixture's provisioning role for the binding's
                                                    Ludus user (user scope) and read the role list back
  deploy [--tags T] [--only-role R] [--node-only] --yes
                                                    deploy the bound range; the options narrow the Ansible run
                                                    to tags, to user roles, and to the node VM (and localhost)
  snapshot NAME --yes                               snapshot the node VM only
  rollback NAME --yes                               roll the node VM back to NAME
  poweron|poweroff {node,all} --yes                 power the node, or every VM of the bound range
  router-repair-command                             print the operator's one-line Debian 11 router repair

Read skills/sage-k3s-range/references/new-ludus-range.md before creating or deploying a range.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tarfile
from urllib.parse import parse_qsl, urlsplit
import uuid

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "skills" / "sage-goad-reset" / "scripts"))
import ludus  # noqa: E402

DEFAULT_BINDING = REPO_ROOT / "ludus" / "poseidon-kubernetes" / "binding.json"
ROLE_DIR = REPO_ROOT / "ludus" / "poseidon-kubernetes" / "ansible" / "roles" / "sage_poseidon_k3s"
RANGE_ID_RE = re.compile(r"[A-Za-z0-9]{1,20}")
SNAPSHOT_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")


class RangeBindingError(RuntimeError):
    """A request would leave the bound range, or Ludus did not confirm it."""


def load_binding(path=DEFAULT_BINDING) -> dict:
    binding = json.loads(Path(path).read_text(encoding="utf-8"))
    range_id = str(binding.get("range_id") or "")
    if not RANGE_ID_RE.fullmatch(range_id):
        raise RangeBindingError("binding range_id must be 1-20 letters and digits")
    for key in ("range_name", "node_vm_suffix", "router_vm_suffix", "ludus_user", "credential_env_var",
                "tls_profile"):
        if not isinstance(binding.get(key), str) or not binding[key]:
            raise RangeBindingError(f"binding is missing {key}")
    return binding


def require_bound(range_id_arg, binding) -> str:
    if str(range_id_arg or "") != binding["range_id"]:
        raise RangeBindingError(f"this command acts only on range {binding['range_id']}; refused {range_id_arg!r}")
    return binding["range_id"]


def _scoped(path: str, range_id: str) -> str:
    if not range_id:
        raise RangeBindingError("refusing a Ludus request without a range ID")
    scoped = ludus._with_range_id(path, range_id)
    values = [value for key, value in parse_qsl(urlsplit(scoped).query, keep_blank_values=True) if key == "rangeID"]
    if values != [range_id]:
        raise RangeBindingError("refusing a Ludus request whose rangeID is not exactly the selected range")
    return scoped


def _env_file_values(path: Path) -> dict:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RangeBindingError("the Ludus credential file must be a regular file, not a link")
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RangeBindingError("the Ludus credential file must be owned by this user and mode 0600 or tighter")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _credentials(binding):
    """URL, key and pinned trust for the bound Ludus user. The key comes only from the private env file named by
    the binding's variable; the server pin comes from the binding's TLS profile (environment first)."""
    variable = binding["credential_env_var"]
    raw = os.environ.get(variable, "").strip()
    if not raw:
        raise RangeBindingError(f"set {variable} to the private env file holding LUDUS_URL and LUDUS_API_KEY "
                                f"for Ludus user {binding['ludus_user']}")
    values = _env_file_values(Path(raw).expanduser())
    url, key = values.get("LUDUS_URL", "").rstrip("/"), values.get("LUDUS_API_KEY", "")
    if not url or not key:
        raise RangeBindingError(f"the file named by {variable} lacks LUDUS_URL or LUDUS_API_KEY")
    trust = ludus._verified_tls_config(binding["tls_profile"])
    if trust is None:
        raise RangeBindingError(f"TLS profile {binding['tls_profile']!r} has no verified TLS settings; refusing")
    return url, key, trust


_CONFIRMED_IDENTITY: set[str] = set()


def require_identity(binding) -> dict:
    """The Ludus user behind the key must be the binding's non-admin user."""
    code, who = _send(binding, "GET", "/api/v2/whoami")
    user = who.get("user", {}) if isinstance(who, dict) else {}
    if not _ok(code) or user.get("userID") != binding["ludus_user"] or user.get("isAdmin") is not False:
        raise RangeBindingError(f"the Ludus key is not non-admin user {binding['ludus_user']}; refusing")
    return user


def _send(binding, method, path, *, range_id=None, body=None, raw_body=None,
          content_type="application/json"):
    if body is not None and raw_body is not None:
        raise RangeBindingError("a request takes a JSON body or a raw body, not both")
    url, key, trust = _credentials(binding)
    if method != "GET":
        creating = (method == "POST" and path == "/api/v2/ranges/create" and range_id is None
                    and isinstance(body, dict) and body.get("rangeID") == binding["range_id"])
        if not creating and range_id != binding["range_id"]:
            raise RangeBindingError(f"refusing {method} {urlsplit(path).path} outside range {binding['range_id']}")
        if url not in _CONFIRMED_IDENTITY:
            require_identity(binding)
            _CONFIRMED_IDENTITY.add(url)
    target = _scoped(path, range_id) if range_id is not None else path
    data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
    return ludus._verified_call(method, url, target, data, key, trust, ludus._configured_resource_ledger(),
                                content_type)


def _ok(code) -> bool:
    return isinstance(code, int) and 200 <= code < 300


def _detail(body) -> str:
    """A short, single-line form of a Ludus error answer for the operator."""
    if isinstance(body, dict):
        body = body.get("error") or body.get("result") or json.dumps(body, sort_keys=True)
    text = " ".join(str(body or "").split())
    return f": {text[:300]}" if text else ""


def read_range(binding) -> dict:
    """The bound range as Ludus reports it; refuses any other range in the answer."""
    rid = binding["range_id"]
    code, body = _send(binding, "GET", "/api/v2/range", range_id=rid)
    if not _ok(code) or not isinstance(body, dict):
        raise RangeBindingError(f"GET /range for {rid} answered HTTP {code}{_detail(body)}")
    if body.get("rangeID") != rid:
        raise RangeBindingError(f"Ludus answered for range {body.get('rangeID')!r}, not {rid}; refusing")
    vms = body.get("VMs")
    if not isinstance(vms, list):
        raise RangeBindingError("range inventory has no VM list")
    return body


def _vm_by_suffix(range_row, binding, suffix_key) -> dict:
    name = binding["range_id"] + binding[suffix_key]
    matches = [vm for vm in range_row["VMs"] if isinstance(vm, dict) and vm.get("name") == name]
    if len(matches) != 1 or type(matches[0].get("proxmoxID")) is not int:
        raise RangeBindingError(f"expected exactly one VM named {name} with a numeric ID")
    return matches[0]


def node_vm(range_row, binding) -> dict:
    return _vm_by_suffix(range_row, binding, "node_vm_suffix")


ROUTER_REPAIR_SCRIPT = (
    'set -e; for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list; do [ -f "$f" ] && '
    'sed -i "s#https\\?://security.debian.org/debian-security#http://archive.debian.org/debian-security#g" "$f"; '
    'done; apt-get -q -o APT::Update::Error-Mode=any update; DEBIAN_FRONTEND=noninteractive apt-get install -y -q '
    '--no-install-recommends python3-apt dbus libpam-systemd; '
    'IF=$(ip -4 -o addr show | awk "/inet 192\\.0\\.2\\./{print \\$2; exit}"); '
    'ip addr show dev "$IF" | grep -q "{address}/" || ip addr add {address}/24 dev "$IF"; ip -4 -o addr show dev "$IF"'
)


def router_repair_command(binding) -> str:
    """The operator's one-line repair for the bound range's Debian 11 router after a failed first deploy.

    Ludus 2.0.6 waits on a redeploy for the router's static control address 192.0.2.{100 + range number}
    (`ludus.yml`), and the Debian 11 template's security repository now lives on archive.debian.org.
    """
    row = read_range(binding)
    router = _vm_by_suffix(row, binding, "router_vm_suffix")
    number = row.get("rangeNumber")
    if type(number) is not int or not 1 <= number <= 154:
        raise RangeBindingError("the range number cannot give a 192.0.2.x control address")
    script = ROUTER_REPAIR_SCRIPT.replace("{address}", f"192.0.2.{100 + number}")
    return f"/usr/sbin/qm guest exec {router['proxmoxID']} --timeout 600 -- bash -c '{script}'"


def _snapshot_rows(binding) -> list:
    code, body = _send(binding, "GET", "/api/v2/snapshots/list", range_id=binding["range_id"])
    if not _ok(code) or not isinstance(body, dict) or not isinstance(body.get("snapshots"), list):
        raise RangeBindingError(f"snapshot list answered HTTP {code}")
    return [row for row in body["snapshots"] if isinstance(row, dict)]


def _check_vm_result(operation, code, body, vmid):
    if not _ok(code):
        raise RangeBindingError(f"{operation} answered HTTP {code}{_detail(body)}")
    if isinstance(body, dict) and ("success" in body or "errors" in body):
        if body.get("errors") or list(body.get("success") or []) != [vmid]:
            raise RangeBindingError(f"{operation} did not report success for VM {vmid} alone")


# Read-only preflight ----------------------------------------------------------------------------------------

def _range_baseline(binding, range_id) -> dict:
    code, row = _send(binding, "GET", "/api/v2/range", range_id=range_id)
    if not _ok(code) or not isinstance(row, dict) or row.get("rangeID") != range_id:
        return {"error": f"HTTP {code}"}
    code, snaps = _send(binding, "GET", "/api/v2/snapshots/list", range_id=range_id)
    rows = snaps.get("snapshots", []) if _ok(code) and isinstance(snaps, dict) else None
    listing = None if rows is None else sorted(
        (str(r.get("vmid")), str(r.get("name")), str(r.get("snaptime"))) for r in rows if isinstance(r, dict))
    return {
        "state": row.get("rangeState"),
        "vms": sorted((vm.get("name"), vm.get("proxmoxID"), bool(vm.get("poweredOn")))
                      for vm in row.get("VMs", []) if isinstance(vm, dict)),
        "snapshot_rows": None if listing is None else len(listing),
        "snapshot_digest": None if listing is None else hashlib.sha256(
            json.dumps(listing).encode()).hexdigest(),
    }


def preflight(binding) -> dict:
    code, version = _send(binding, "GET", "/api/v2/")
    code_w, who = _send(binding, "GET", "/api/v2/whoami")
    user = who.get("user", {}) if isinstance(who, dict) else {}
    code_a, accessible = _send(binding, "GET", "/api/v2/ranges/accessible")
    ids = sorted(str(r.get("rangeID")) for r in accessible if isinstance(r, dict)) if isinstance(accessible, list) else []
    record = {
        "server": version.get("result") if isinstance(version, dict) else None,
        "user_id": user.get("userID"),
        "is_admin": user.get("isAdmin"),
        "default_range": user.get("defaultRangeID"),
        "accessible_ranges": ids,
        "bound_range": binding["range_id"],
        "bound_user": binding["ludus_user"],
        "user_matches": user.get("userID") == binding["ludus_user"] and user.get("isAdmin") is False,
        "bound_exists": binding["range_id"] in ids,
        "http": {"version": code, "whoami": code_w, "accessible": code_a},
    }
    if record["bound_exists"]:
        row = read_range(binding)
        record["bound"] = {"state": row.get("rangeState"),
                           "vms": [(vm.get("name"), vm.get("proxmoxID"), bool(vm.get("poweredOn")))
                                   for vm in row["VMs"] if isinstance(vm, dict)]}
    record["baseline"] = {rid: _range_baseline(binding, rid) for rid in ids if rid != binding["range_id"]}
    return record


def compare_baseline(expected: dict, observed: dict) -> list[str]:
    """Differences in the other ranges between two preflight records; an empty list means unchanged."""
    problems = []
    expected, observed = (json.loads(json.dumps(record, default=str)) for record in (expected, observed))
    before, after = expected.get("baseline") or {}, observed.get("baseline") or {}
    for rid in sorted(set(before) | set(after)):
        if before.get(rid) != after.get(rid):
            problems.append(f"range {rid} changed")
    if expected.get("user_id") != observed.get("user_id"):
        problems.append("Ludus user changed")
    return problems


# Mutations --------------------------------------------------------------------------------------------------

def create(binding) -> dict:
    record = preflight(binding)
    if record["user_id"] != binding["ludus_user"] or record["is_admin"] is not False:
        raise RangeBindingError(f"create needs non-admin Ludus user {binding['ludus_user']}")
    if record["bound_exists"]:
        raise RangeBindingError(f"range {binding['range_id']} already exists; create refused")
    # Ludus 2.0.6 `CreateRange` grants access only to the users named in `userID`; without it the range is created
    # with no user, and its creator cannot read it back.
    body = {"name": binding["range_name"], "rangeID": binding["range_id"], "userID": [binding["ludus_user"]],
            "description": binding.get("range_description", ""), "purpose": binding.get("range_purpose", "")}
    code, answer = _send(binding, "POST", "/api/v2/ranges/create", body=body)
    if not _ok(code):
        raise RangeBindingError(f"range create answered HTTP {code}{_detail(answer)}; read the range back "
                                "independently before any retry")
    row = read_range(binding)
    return {"created": row["rangeID"], "range_number": row.get("rangeNumber")}


def _multipart(field: str, filename: str, content: bytes, *, fields=None,
               file_type="application/x-yaml") -> tuple[bytes, str]:
    boundary = "sage-" + uuid.uuid4().hex
    parts = b"".join(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
                     for name, value in (fields or {}).items())
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {file_type}\r\n\r\n").encode()
    return parts + head + content + f"\r\n--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def put_config(binding, config_path) -> dict:
    content = Path(config_path).read_bytes()
    read_range(binding)
    raw, content_type = _multipart("file", Path(config_path).name, content)
    code, answer = _send(binding, "PUT", "/api/v2/range/config", range_id=binding["range_id"],
                         raw_body=raw, content_type=content_type)
    if not _ok(code):
        raise RangeBindingError(f"config upload answered HTTP {code}{_detail(answer)}")
    code, stored = _send(binding, "GET", "/api/v2/range/config", range_id=binding["range_id"])
    text = stored.get("result") if isinstance(stored, dict) else None
    if not _ok(code) or not isinstance(text, str):
        raise RangeBindingError("stored config could not be read back")
    sent = hashlib.sha256(content).hexdigest()
    got = hashlib.sha256(text.encode()).hexdigest()
    if got != sent:
        raise RangeBindingError("config was uploaded, but the stored copy differs from the file; deploy nothing "
                                "until it is read and explained")
    return {"config_sha256": sent}


def role_tar(role_dir=ROLE_DIR) -> bytes:
    """The role as the Ludus client tars a role directory (uncompressed, members named `<role>/...`, no entry for
    the role directory itself), made reproducible: sorted members, owner root, time 0, modes 0755 and 0644."""
    role_dir = Path(role_dir)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for path in sorted(role_dir.rglob("*")):
            if "__pycache__" in path.parts:
                continue
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise RangeBindingError(f"the role holds a link or special file: {path.relative_to(role_dir)}")
            info = tarfile.TarInfo(f"{role_dir.name}/{path.relative_to(role_dir).as_posix()}")
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = 0
            if path.is_dir():
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            else:
                data = path.read_bytes()
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def install_role(binding, role_dir=ROLE_DIR) -> dict:
    """Install the role for the binding's Ludus user (user scope, replacing an earlier copy) and read it back."""
    role_dir = Path(role_dir)
    content = role_tar(role_dir)
    read_range(binding)
    raw, content_type = _multipart("file", role_dir.name, content, fields={"force": "true", "global": "false"},
                                   file_type="application/x-tar")
    code, answer = _send(binding, "PUT", "/api/v2/ansible/role/fromtar", range_id=binding["range_id"],
                         raw_body=raw, content_type=content_type)
    if not _ok(code):
        raise RangeBindingError(f"role install answered HTTP {code}{_detail(answer)}")
    code, listed = _send(binding, "GET", "/api/v2/ansible", range_id=binding["range_id"])
    rows = [row for row in listed if isinstance(row, dict)] if _ok(code) and isinstance(listed, list) else []
    mine = [row for row in rows if row.get("name") == role_dir.name and row.get("type") == "role"]
    # Ludus 2.0.6 lists roles as {name, version, type} with no scope; later servers add "global". The request
    # asked for user scope, so a listing without the field is accepted and recorded as unreported.
    if len(mine) != 1 or mine[0].get("global", False) is not False:
        raise RangeBindingError(f"after the install, Ludus lists {mine or 'no'} {role_dir.name} role for this user; "
                                "deploy nothing until it is read and explained")
    return {"role": role_dir.name, "role_tar_sha256": hashlib.sha256(content).hexdigest(),
            "listed": mine[0], "requested_scope": "user", "scope_reported": "global" in mine[0]}


def deploy(binding, *, tags=None, only_roles=None, node_only=False) -> dict:
    read_range(binding)
    body = {}
    if tags:
        body["tags"] = tags
    if only_roles:
        body["only_roles"] = list(only_roles)
    if node_only:
        # Ludus runs no play unless the limit also names localhost.
        body["limit"] = f"localhost,{binding['range_id']}{binding['node_vm_suffix']}"
    code, answer = _send(binding, "POST", "/api/v2/range/deploy", range_id=binding["range_id"], body=body)
    if not _ok(code):
        raise RangeBindingError(f"deploy answered HTTP {code}{_detail(answer)}")
    return {"deploy": "started", "request": body}


def snapshot(binding, name, *, include_ram=False) -> dict:
    if not SNAPSHOT_NAME_RE.fullmatch(name):
        raise RangeBindingError("snapshot name must start with a letter and use letters, digits, - or _")
    vm = node_vm(read_range(binding), binding)
    if any(row.get("name") == name and row.get("vmid") == vm["proxmoxID"] for row in _snapshot_rows(binding)):
        raise RangeBindingError(f"node VM already has snapshot {name}")
    ludus._reserve_effect({"new_staged_snapshots": 1}, "new-staged-snapshot")
    code, body = _send(binding, "POST", "/api/v2/snapshots/create", range_id=binding["range_id"],
                       body={"name": name, "description": f"{binding['range_name']} {name}",
                             "includeRAM": bool(include_ram), "vmids": [vm["proxmoxID"]]})
    _check_vm_result("snapshot create", code, body, vm["proxmoxID"])
    return {"snapshot": name, "vmid": vm["proxmoxID"]}


def rollback(binding, name) -> dict:
    vm = node_vm(read_range(binding), binding)
    if not any(row.get("name") == name and row.get("vmid") == vm["proxmoxID"] for row in _snapshot_rows(binding)):
        raise RangeBindingError(f"node VM has no snapshot named {name}")
    ludus._reserve_effect({"physical_restores": 1}, "physical-range-restore")
    code, body = _send(binding, "POST", "/api/v2/snapshots/rollback", range_id=binding["range_id"],
                       body={"name": name, "vmids": [vm["proxmoxID"]]})
    _check_vm_result("snapshot rollback", code, body, vm["proxmoxID"])
    return {"rolled_back": name, "vmid": vm["proxmoxID"]}


def power(binding, action, which) -> dict:
    if action not in ("poweron", "poweroff") or which not in ("node", "all"):
        raise RangeBindingError("power takes poweron|poweroff and node|all")
    row = read_range(binding)
    names = ([node_vm(row, binding)["name"]] if which == "node" else
             sorted(vm["name"] for vm in row["VMs"] if isinstance(vm, dict) and isinstance(vm.get("name"), str)))
    if not names or any(not name.startswith(binding["range_id"] + "-") for name in names):
        raise RangeBindingError("power target is not a VM of the bound range")
    code, _ = _send(binding, "PUT", f"/api/v2/range/{action}", range_id=binding["range_id"],
                    body={"machines": names})
    if not _ok(code):
        raise RangeBindingError(f"{action} answered HTTP {code}")
    return {action: names}


# CLI --------------------------------------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binding", default=str(DEFAULT_BINDING))
    parser.add_argument("--range-id", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    pre = sub.add_parser("preflight")
    pre.add_argument("--out")
    pre.add_argument("--expect-baseline")
    sub.add_parser("status")
    sub.add_parser("tags")
    logs = sub.add_parser("logs")
    logs.add_argument("--tail", type=int, default=60)
    for name in ("create", "role-install"):
        sub.add_parser(name).add_argument("--yes", action="store_true")
    dep = sub.add_parser("deploy")
    dep.add_argument("--tags")
    dep.add_argument("--only-role", action="append")
    dep.add_argument("--node-only", action="store_true")
    dep.add_argument("--yes", action="store_true")
    cfg = sub.add_parser("put-config")
    cfg.add_argument("file")
    cfg.add_argument("--yes", action="store_true")
    for name in ("snapshot", "rollback"):
        command = sub.add_parser(name)
        command.add_argument("name")
        command.add_argument("--yes", action="store_true")
    for name in ("poweron", "poweroff"):
        command = sub.add_parser(name)
        command.add_argument("which", choices=("node", "all"))
        command.add_argument("--yes", action="store_true")
    sub.add_parser("router-repair-command")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        binding = load_binding(args.binding)
        require_bound(args.range_id, binding)
        if getattr(args, "yes", True) is False:
            print(f"{args.command} changes the range; pass --yes", file=sys.stderr)
            return 2
        if args.command == "preflight":
            result = preflight(binding)
            if args.out:
                Path(args.out).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            if args.expect_baseline:
                problems = compare_baseline(json.loads(Path(args.expect_baseline).read_text(encoding="utf-8")),
                                            result)
                result = {"baseline_unchanged": not problems, "problems": problems, **result}
                print(json.dumps(result, indent=2, sort_keys=True))
                return 0 if not problems else 4
        elif args.command == "status":
            row = read_range(binding)
            result = {"range": row["rangeID"], "number": row.get("rangeNumber"), "state": row.get("rangeState"),
                      "vms": [(vm.get("name"), vm.get("proxmoxID"), bool(vm.get("poweredOn")), vm.get("ip"))
                              for vm in row["VMs"] if isinstance(vm, dict)]}
        elif args.command == "tags":
            read_range(binding)
            code, body = _send(binding, "GET", "/api/v2/range/tags", range_id=binding["range_id"])
            if not _ok(code):
                raise RangeBindingError(f"GET /range/tags answered HTTP {code}{_detail(body)}")
            result = {"tags": body.get("result", body) if isinstance(body, dict) else body}
        elif args.command == "logs":
            read_range(binding)
            code, body = _send(binding, "GET", f"/api/v2/range/logs?tail={max(1, args.tail)}",
                               range_id=binding["range_id"])
            result = {"http": code, "log": body.get("result") if isinstance(body, dict) else body}
        elif args.command == "create":
            result = create(binding)
        elif args.command == "put-config":
            result = put_config(binding, args.file)
        elif args.command == "role-install":
            result = install_role(binding)
        elif args.command == "deploy":
            result = deploy(binding, tags=args.tags, only_roles=args.only_role, node_only=args.node_only)
        elif args.command == "snapshot":
            result = snapshot(binding, args.name)
        elif args.command == "rollback":
            result = rollback(binding, args.name)
        elif args.command == "router-repair-command":
            print(router_repair_command(binding))
            return 0
        else:
            result = power(binding, args.command, args.which)
    except (RangeBindingError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
