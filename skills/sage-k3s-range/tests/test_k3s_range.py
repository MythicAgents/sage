from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import tarfile
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "k3s_range.py"
SPEC = importlib.util.spec_from_file_location("k3s_range", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)

BOUND = "SAGEK3SPOSEIDON"
OTHER = "GOADf255df"
NODE_ID = 301
ROUTER_ID = 300


def _binding():
    return MODULE.load_binding()


def _vm(name, vmid, on=True):
    return {"name": name, "proxmoxID": vmid, "poweredOn": on, "ip": "10.9.10.20"}


class FakeLudus:
    """A recorded Ludus API at the request boundary: answers by path and rangeID, records every request."""

    def __init__(self, *, bound_exists=True, answer_range=BOUND, snapshots=(), is_admin=False,
                 action_result=None, stored_config=None, user="SAGEAD", roles=None):
        self.user = user
        self.roles = roles
        self.requests = []
        self.bound_exists = bound_exists
        self.answer_range = answer_range
        self.snapshots = list(snapshots)
        self.is_admin = is_admin
        self.action_result = action_result
        self.stored_config = stored_config
        self.uploaded = None

    def __call__(self, method, url, path, data, key, trust, ledger, content_type="application/json"):
        """The signature of `ludus._verified_call`, the one TLS-verified request owner."""
        assert url == "https://ludus.test:8080" and key == "test-key" and trust == TRUST
        raw_body = data if not content_type.startswith("application/json") else None
        body = json.loads(data) if data is not None and raw_body is None else None
        parts = urlsplit(path)
        query = dict(parse_qsl(parts.query))
        self.requests.append({"method": method, "path": parts.path, "rangeID": query.get("rangeID"),
                              "body": body, "content_type": content_type})
        rid = query.get("rangeID")
        if parts.path == "/api/v2/" and method == "GET":
            return 200, {"result": "Ludus Server 2.0.6+f71d582"}
        if parts.path == "/api/v2/whoami":
            return 200, {"user": {"userID": self.user, "isAdmin": self.is_admin, "defaultRangeID": "SAGEAD"}}
        if parts.path == "/api/v2/ranges/accessible":
            rows = [{"rangeID": OTHER, "rangeNumber": 4}]
            if self.bound_exists:
                rows.append({"rangeID": BOUND, "rangeNumber": 9})
            return 200, rows
        if parts.path == "/api/v2/ranges/create":
            self.bound_exists = True
            return 201, {"result": {"rangeID": BOUND}}
        if parts.path == "/api/v2/range" and method == "GET":
            if rid == OTHER:
                return 200, {"rangeID": OTHER, "rangeState": "SUCCESS", "VMs": [_vm(f"{OTHER}-GOAD-DC01", 119)]}
            if not self.bound_exists:
                return 404, "not found"
            return 200, {"rangeID": self.answer_range, "rangeNumber": 9, "rangeState": "SUCCESS",
                         "VMs": [_vm(f"{BOUND}-router-debian11-x64", ROUTER_ID),
                                 _vm(f"{BOUND}-k3s-node", NODE_ID)]}
        if parts.path == "/api/v2/snapshots/list":
            return 200, {"snapshots": list(self.snapshots)}
        if parts.path in ("/api/v2/snapshots/create", "/api/v2/snapshots/rollback"):
            return 200, self.action_result if self.action_result is not None else {"success": [NODE_ID], "errors": []}
        if parts.path == "/api/v2/range/config" and method == "PUT":
            self.uploaded = raw_body
            return 200, {"result": "ok"}
        if parts.path == "/api/v2/range/config" and method == "GET":
            return 200, {"result": self.stored_config}
        if parts.path in ("/api/v2/range/deploy", "/api/v2/range/poweron", "/api/v2/range/poweroff"):
            return 200, {"result": "ok"}
        if parts.path == "/api/v2/ansible/role/fromtar" and method == "PUT":
            self.uploaded = raw_body
            return 201, {"result": "Successfully installed role"}
        if parts.path == "/api/v2/ansible" and method == "GET":
            return 200, self.roles if self.roles is not None else [
                {"name": "sage_poseidon_k3s", "version": "(unknown version)", "type": "role", "global": False}]
        return 404, "unknown"

    def mutations(self):
        return [r for r in self.requests if r["method"] != "GET"]


TRUST = ("ca", "ludus.localdomain", "a" * 64)


@pytest.fixture
def credential_file(tmp_path, monkeypatch):
    path = tmp_path / "ludus.env"
    path.write_text("LUDUS_URL=https://ludus.test:8080/\nLUDUS_API_KEY=test-key\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("SAGE_K3S_LUDUS_ENV", str(path))
    return path


@pytest.fixture
def fake(monkeypatch, credential_file):
    def install(**kwargs):
        server = FakeLudus(**kwargs)
        MODULE._CONFIRMED_IDENTITY.clear()
        monkeypatch.setattr(MODULE.ludus, "_verified_call", server)
        monkeypatch.setattr(MODULE.ludus, "_verified_tls_config", lambda profile=None: TRUST)
        monkeypatch.setattr(MODULE.ludus, "_configured_resource_ledger", lambda: None)
        monkeypatch.setattr(MODULE.ludus, "_reserve_effect", lambda amounts, operation: None)
        return server
    return install


def test_binding_names_one_alphanumeric_range():
    binding = _binding()
    assert binding["range_id"] == BOUND
    assert MODULE.RANGE_ID_RE.fullmatch(binding["range_id"])


@pytest.mark.parametrize("argv", [
    ["--range-id", OTHER, "status"],
    ["--range-id", OTHER, "rollback", "base", "--yes"],
    ["--range-id", BOUND.lower(), "poweroff", "all", "--yes"],
])
def test_any_other_range_id_is_refused_before_any_request(fake, argv, capsys):
    server = fake()
    assert MODULE.main(argv) == 2
    assert server.requests == []
    assert "acts only on range" in capsys.readouterr().err


def test_a_mutation_without_yes_sends_nothing(fake):
    server = fake()
    assert MODULE.main(["--range-id", BOUND, "deploy"]) == 2
    assert server.requests == []


def test_unverified_tls_is_refused_before_any_request(fake, monkeypatch):
    server = fake()
    monkeypatch.setattr(MODULE.ludus, "_verified_tls_config", lambda profile=None: None)
    with pytest.raises(MODULE.RangeBindingError, match="verified TLS"):
        MODULE.read_range(_binding())
    assert server.requests == []


def test_every_range_request_carries_exactly_the_bound_range(fake):
    server = fake(snapshots=[{"name": "base", "vmid": NODE_ID}])
    MODULE.rollback(_binding(), "base")
    MODULE.power(_binding(), "poweroff", "all")
    MODULE.deploy(_binding())
    MODULE.install_role(_binding())
    ranged = [r for r in server.requests if r["path"] != "/api/v2/whoami"]
    assert ranged and all(r["rangeID"] == BOUND for r in ranged)


@pytest.mark.parametrize("user,is_admin", [("GOADf255df", False), ("SAGEAD", True)])
def test_a_change_with_another_or_admin_ludus_user_is_refused(fake, user, is_admin):
    server = fake(user=user, is_admin=is_admin, snapshots=[{"name": "base", "vmid": NODE_ID}])
    for action in (MODULE.deploy, lambda b: MODULE.rollback(b, "base"), MODULE.create):
        with pytest.raises(MODULE.RangeBindingError, match="SAGEAD"):
            action(_binding())
    assert server.mutations() == []


def test_a_missing_or_loose_credential_file_fails_closed(fake, credential_file, monkeypatch):
    server = fake()
    credential_file.chmod(0o644)
    with pytest.raises(MODULE.RangeBindingError, match="0600"):
        MODULE.read_range(_binding())
    monkeypatch.delenv("SAGE_K3S_LUDUS_ENV")
    with pytest.raises(MODULE.RangeBindingError, match="set SAGE_K3S_LUDUS_ENV"):
        MODULE.read_range(_binding())
    assert server.requests == []


def test_a_readback_for_another_range_stops_the_mutation(fake):
    """Ludus answering with the user's default range (an ignored rangeID) must never be acted on."""
    server = fake(answer_range=OTHER, snapshots=[{"name": "base", "vmid": NODE_ID}])
    for action in (lambda b: MODULE.rollback(b, "base"), MODULE.deploy,
                   lambda b: MODULE.power(b, "poweroff", "all"), lambda b: MODULE.snapshot(b, "fresh")):
        with pytest.raises(MODULE.RangeBindingError, match="not SAGEK3SPOSEIDON"):
            action(_binding())
    assert server.mutations() == []


def test_a_non_get_outside_the_bound_range_is_refused_at_the_send_boundary(fake):
    server = fake()
    with pytest.raises(MODULE.RangeBindingError, match="outside range"):
        MODULE._send(_binding(), "POST", "/api/v2/snapshots/rollback", range_id=OTHER, body={"name": "x"})
    with pytest.raises(MODULE.RangeBindingError, match="outside range"):
        MODULE._send(_binding(), "PUT", "/api/v2/range/poweroff", body={"machines": ["all"]})
    assert server.requests == []


def test_a_path_already_naming_another_range_is_refused():
    with pytest.raises(MODULE.RangeBindingError, match="exactly the selected range"):
        MODULE._scoped(f"/api/v2/range?rangeID={OTHER}", BOUND)
    with pytest.raises(MODULE.RangeBindingError, match="without a range ID"):
        MODULE._scoped("/api/v2/range", "")


def test_snapshot_and_rollback_act_on_the_node_vm_alone(fake):
    server = fake(snapshots=[{"name": "base", "vmid": NODE_ID}])
    assert MODULE.snapshot(_binding(), "fresh") == {"snapshot": "fresh", "vmid": NODE_ID}
    assert MODULE.rollback(_binding(), "base") == {"rolled_back": "base", "vmid": NODE_ID}
    bodies = [r["body"] for r in server.mutations()]
    assert [b["vmids"] for b in bodies] == [[NODE_ID], [NODE_ID]]


def test_rollback_to_a_snapshot_the_node_lacks_is_refused_before_restore(fake):
    server = fake(snapshots=[{"name": "base", "vmid": ROUTER_ID}])
    with pytest.raises(MODULE.RangeBindingError, match="no snapshot named base"):
        MODULE.rollback(_binding(), "base")
    assert server.mutations() == []


@pytest.mark.parametrize("result", [
    {"success": [NODE_ID, ROUTER_ID], "errors": []},
    {"success": [], "errors": [{"vmid": NODE_ID, "error": "locked"}]},
])
def test_a_vm_result_that_is_not_the_node_alone_fails(fake, result):
    fake(snapshots=[{"name": "base", "vmid": NODE_ID}], action_result=result)
    with pytest.raises(MODULE.RangeBindingError, match="did not report success"):
        MODULE.rollback(_binding(), "base")


def test_create_is_refused_when_the_range_exists_or_the_user_is_admin(fake):
    server = fake(bound_exists=True)
    with pytest.raises(MODULE.RangeBindingError, match="already exists"):
        MODULE.create(_binding())
    assert server.mutations() == []
    server = fake(bound_exists=False, is_admin=True)
    with pytest.raises(MODULE.RangeBindingError, match="non-admin"):
        MODULE.create(_binding())
    assert server.mutations() == []


def test_create_posts_the_bound_range_and_reads_it_back(fake):
    server = fake(bound_exists=False)
    assert MODULE.create(_binding()) == {"created": BOUND, "range_number": 9}
    [post] = server.mutations()
    assert post["path"] == "/api/v2/ranges/create" and post["body"]["rangeID"] == BOUND
    assert post["body"]["userID"] == ["SAGEAD"]
    assert server.requests[-1]["path"] == "/api/v2/range" and server.requests[-1]["rangeID"] == BOUND


def test_power_all_names_only_the_bound_range_vms(fake):
    server = fake()
    MODULE.power(_binding(), "poweroff", "all")
    [put] = server.mutations()
    assert put["body"] == {"machines": [f"{BOUND}-k3s-node", f"{BOUND}-router-debian11-x64"]}


def test_config_upload_is_multipart_and_verified_against_the_stored_copy(fake, tmp_path):
    config = tmp_path / "range.yml"
    config.write_text("ludus: []\n", encoding="utf-8")
    server = fake(stored_config="ludus: []\n")
    assert MODULE.put_config(_binding(), config)["config_sha256"]
    put = server.mutations()[0]
    assert put["content_type"].startswith("multipart/form-data; boundary=")
    assert b'name="file"' in server.uploaded and b"ludus: []\n" in server.uploaded
    fake(stored_config="ludus: [changed]\n")
    with pytest.raises(MODULE.RangeBindingError, match="stored copy differs"):
        MODULE.put_config(_binding(), config)


def test_preflight_records_other_ranges_and_detects_a_change(fake):
    fake(bound_exists=False)
    first = MODULE.preflight(_binding())
    assert first["bound_exists"] is False and set(first["baseline"]) == {OTHER}
    assert first["user_matches"] is True
    assert MODULE.compare_baseline(first, first) == []
    assert MODULE.compare_baseline(json.loads(json.dumps(first)), MODULE.preflight(_binding())) == []
    changed = json.loads(json.dumps(first))
    changed["baseline"][OTHER]["vms"][0][2] = False
    assert MODULE.compare_baseline(first, changed) == [f"range {OTHER} changed"]


def test_a_failed_create_reports_the_ludus_answer_and_asks_for_readback(fake, monkeypatch):
    server = fake(bound_exists=False)
    real = server.__call__

    def bad_gateway(method, url, path, *args, **kwargs):
        if path.startswith("/api/v2/ranges/create"):
            server.requests.append({"method": method, "path": path, "rangeID": None, "body": None})
            return 502, "upstream   unavailable\n"
        return real(method, url, path, *args, **kwargs)

    monkeypatch.setattr(MODULE.ludus, "_verified_call", bad_gateway)
    with pytest.raises(MODULE.RangeBindingError, match="HTTP 502: upstream unavailable; read the range back"):
        MODULE.create(_binding())


# The command the operator ran on router VM 206 of range 18 on 2026-12-13, which returned exitcode 0, installed
# systemd 247.3-7+deb11u8 with libpam-systemd and python3-apt from the signed archive, and added 192.0.2.118.
KNOWN_GOOD_ROUTER_REPAIR = (
    "/usr/sbin/qm guest exec 206 --timeout 600 -- bash -c 'set -e; for f in /etc/apt/sources.list "
    "/etc/apt/sources.list.d/*.list; do [ -f \"$f\" ] && sed -i "
    "\"s#https\\?://security.debian.org/debian-security#http://archive.debian.org/debian-security#g\" \"$f\"; done; "
    "apt-get -q -o APT::Update::Error-Mode=any update; DEBIAN_FRONTEND=noninteractive apt-get install -y -q "
    "--no-install-recommends python3-apt dbus libpam-systemd; IF=$(ip -4 -o addr show | awk "
    "\"/inet 192\\.0\\.2\\./{print \\$2; exit}\"); ip addr show dev \"$IF\" | grep -q \"192.0.2.118/\" || "
    "ip addr add 192.0.2.118/24 dev \"$IF\"; ip -4 -o addr show dev \"$IF\"'"
)


def test_router_repair_command_is_the_known_good_command_for_the_bound_router(fake):
    server = fake()
    expected = KNOWN_GOOD_ROUTER_REPAIR.replace("exec 206 ", f"exec {ROUTER_ID} ").replace("192.0.2.118", "192.0.2.109")
    assert MODULE.router_repair_command(_binding()) == expected
    assert server.mutations() == []


def test_router_repair_command_refuses_a_range_number_without_a_control_address(fake, monkeypatch):
    server = fake()
    real = server.__call__

    def numbered(method, url, path, *args, **kwargs):
        code, body = real(method, url, path, *args, **kwargs)
        if path.startswith("/api/v2/range?") and isinstance(body, dict):
            body = {**body, "rangeNumber": 200}
        return code, body

    monkeypatch.setattr(MODULE.ludus, "_verified_call", numbered)
    with pytest.raises(MODULE.RangeBindingError, match="control address"):
        MODULE.router_repair_command(_binding())


def test_the_role_installs_as_the_ludus_client_sends_it_and_is_read_back(fake):
    server = fake()
    result = MODULE.install_role(_binding())
    [put] = server.mutations()
    assert put["path"] == "/api/v2/ansible/role/fromtar" and put["rangeID"] == BOUND
    body = server.uploaded
    assert b'name="force"\r\n\r\ntrue' in body and b'name="global"\r\n\r\nfalse' in body
    assert b'name="file"; filename="sage_poseidon_k3s"' in body
    tar_bytes = MODULE.role_tar()
    assert tar_bytes in body and tar_bytes == MODULE.role_tar()
    assert result["role_tar_sha256"] == hashlib.sha256(tar_bytes).hexdigest()
    names = tarfile.open(fileobj=io.BytesIO(tar_bytes)).getnames()
    assert "sage_poseidon_k3s/tasks/main.yml" in names and "sage_poseidon_k3s" not in names
    assert all(n.startswith("sage_poseidon_k3s/") for n in names)


def test_ludus_2_0_6s_role_list_without_a_scope_is_accepted_and_recorded_as_unreported(fake):
    # Recorded from Ludus 2.0.6 on 2026-12-15: GET /api/v2/ansible rows carry name, version and type only.
    fake(roles=[{"name": "sage_poseidon_k3s", "version": "(unknown version)", "type": "role"},
                {"name": "ansible.posix", "version": "1.6.2", "type": "collection"}])
    result = MODULE.install_role(_binding())
    assert result["requested_scope"] == "user" and result["scope_reported"] is False
    assert MODULE.install_role(_binding())["scope_reported"] is False


def test_a_reported_user_scope_is_recorded(fake):
    fake()
    assert MODULE.install_role(_binding())["scope_reported"] is True


@pytest.mark.parametrize("roles", [
    [],
    [{"name": "sage_poseidon_k3s", "type": "role", "global": True}],
    [{"name": "sage_poseidon_k3s", "type": "role"}, {"name": "sage_poseidon_k3s", "type": "role"}],
    [{"name": "sage_poseidon_k3s", "type": "collection"}],
])
def test_a_role_ludus_does_not_list_for_this_user_alone_stops_the_build(fake, roles):
    fake(roles=roles)
    with pytest.raises(MODULE.RangeBindingError, match="deploy nothing"):
        MODULE.install_role(_binding())


def test_a_narrowed_deploy_names_the_node_and_localhost_and_the_role(fake):
    server = fake()
    MODULE.deploy(_binding(), tags="user-defined-roles", only_roles=["sage_poseidon_k3s"], node_only=True)
    MODULE.deploy(_binding())
    first, second = [r["body"] for r in server.mutations()]
    assert first == {"tags": "user-defined-roles", "only_roles": ["sage_poseidon_k3s"],
                     "limit": f"localhost,{BOUND}-k3s-node"}
    assert second == {}


def test_a_role_with_a_link_is_refused(tmp_path):
    role = tmp_path / "sage_poseidon_k3s"
    (role / "tasks").mkdir(parents=True)
    (role / "tasks" / "main.yml").write_text("---\n", encoding="utf-8")
    (role / "files").symlink_to("/etc")
    with pytest.raises(MODULE.RangeBindingError, match="link"):
        MODULE.role_tar(role)
