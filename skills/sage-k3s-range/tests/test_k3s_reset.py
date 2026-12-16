"""The operator entry point: range binding, node address, guest credential handling and the remote command.

Ludus answers come from a fake at `k3s_range`'s request owner; SSH is replaced by a recording runner. The encoded
remote script itself is decoded and run with the local bash and python3, so its quoting and module transfer are
exercised for real; only `sudo` and `ssh` are left out.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("k3s_reset", SCRIPTS / "k3s_reset.py")
RESET = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(RESET)
RANGE = RESET.k3s_range

BOUND = "SAGEK3SPOSEIDON"
NODE = f"{BOUND}-k3s-node"
SSH_PASS, SUDO_PASS = "ssh-pass-value-7f1c", "sudo-pass-value-93ad"


def _inventory(with_vars=True):
    host = {"ansible_host": "10.9.10.20", "ansible_user": "debian", "ansible_ssh_pass": SSH_PASS,
            "ansible_sudo_pass": SUDO_PASS} if with_vars else {}
    return {"result": json.dumps({"all": {"children": {"linux": {"hosts": {NODE: {}}},
                                                       "running": {"hosts": {NODE: host}}}}})}


@pytest.fixture
def ludus(monkeypatch, tmp_path):
    state = {"inventory": [_inventory()], "requests": [], "powered": True, "number": 9}

    def send(binding, method, path, *, range_id=None, **kwargs):
        state["requests"].append((method, path, range_id))
        assert range_id == BOUND
        if path == "/api/v2/range/ansibleinventory":
            return 200, state["inventory"].pop(0) if len(state["inventory"]) > 1 else state["inventory"][0]
        raise AssertionError(path)

    def read_range(binding):
        return {"rangeID": BOUND, "rangeNumber": state["number"],
                "VMs": [{"name": NODE, "proxmoxID": 207, "poweredOn": state["powered"]},
                        {"name": f"{BOUND}-router-debian11-x64", "proxmoxID": 206, "poweredOn": True}]}

    monkeypatch.setattr(RANGE, "_send", send)
    monkeypatch.setattr(RANGE, "read_range", read_range)
    monkeypatch.setattr(RANGE, "require_identity", lambda binding: {"userID": "SAGEAD"})
    hosts = tmp_path / "known_hosts"
    hosts.write_text("10.9.10.20 ssh-ed25519 AAAA\n")
    hosts.chmod(0o600)
    monkeypatch.setenv(RESET.KNOWN_HOSTS_VAR, str(hosts))
    return state


class Runner:
    def __init__(self, stdout=b'{"ok": true, "failures": []}\n', code=0, stderr=b""):
        self.calls, self.stdout, self.code, self.stderr = [], stdout, code, stderr

    def __call__(self, argv, *, input, env, capture_output, timeout):
        self.calls.append({"argv": argv, "input": input, "env": env})
        return SimpleNamespace(returncode=self.code, stdout=self.stdout, stderr=self.stderr)


def _binding():
    return RANGE.load_binding()


def test_the_node_address_comes_from_the_range_number_and_the_committed_config():
    assert RESET.node_address(_binding(), {"rangeNumber": 9}) == "10.9.10.20"
    with pytest.raises(RESET.TransportError):
        RESET.node_address(_binding(), {"rangeNumber": None})


def test_the_inventory_is_retried_while_it_lacks_host_variables(ludus):
    ludus["inventory"] = [_inventory(False), _inventory(False), _inventory()]
    waits = []
    got = RESET.node_credential(_binding(), wait_host=900, sleep=waits.append, clock=lambda: 0.0)
    assert got == ("10.9.10.20", "debian", SSH_PASS, SUDO_PASS) and waits == [60, 60]


def test_an_inventory_that_never_regains_its_host_variables_runs_nothing(ludus):
    ludus["inventory"] = [_inventory(False)]
    runner = Runner()
    with pytest.raises(RESET.TransportError, match="no host variables"):
        RESET.run_on_node(_binding(), ["acl"], wait_host=0, runner=runner)
    assert runner.calls == []


def test_the_credentials_never_reach_a_command_line_and_output_is_redacted(ludus):
    echoed = json.dumps({"ok": True, "failures": [], "note": f"saw {SUDO_PASS}"}).encode()
    runner = Runner(stdout=echoed + b"\n", stderr=f"warning {SSH_PASS}".encode())
    record = RESET.run_on_node(_binding(), ["acl", "--apply"], runner=runner)
    call = runner.calls[0]
    flat = " ".join(call["argv"])
    assert SSH_PASS not in flat and SUDO_PASS not in flat
    assert call["input"] == (SUDO_PASS + "\n").encode()
    assert call["env"]["K3S_GUEST_SSH_PASS"] == SSH_PASS and "LUDUS_API_KEY" not in call["env"]
    assert "StrictHostKeyChecking=yes" in call["argv"] and "PubkeyAuthentication=no" in call["argv"]
    assert f"UserKnownHostsFile={os.environ[RESET.KNOWN_HOSTS_VAR]}" in call["argv"]
    assert call["argv"][-2] == "debian@10.9.10.20"
    serialized = json.dumps(record)
    assert SSH_PASS not in serialized and SUDO_PASS not in serialized
    assert record["result"]["note"] == "saw <redacted>" and record["node_vmid"] == 207


def test_an_inventory_address_other_than_the_configs_runs_nothing(ludus):
    ludus["number"] = 10
    runner = Runner()
    with pytest.raises(RESET.TransportError, match="node address"):
        RESET.run_on_node(_binding(), ["acl"], runner=runner)
    assert runner.calls == []


def test_a_powered_off_node_runs_nothing(ludus):
    ludus["powered"] = False
    runner, waits, now = Runner(), [], [0.0]

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    with pytest.raises(RESET.TransportError, match="powered off"):
        RESET.run_on_node(_binding(), ["acl"], runner=runner, wait_host=30, sleep=sleep, clock=lambda: now[0])
    assert runner.calls == [] and ludus["requests"] == [] and waits == [10, 10, 10]


def test_a_node_still_powering_on_is_waited_for_before_anything_is_read(ludus, monkeypatch):
    # Recorded 2026-12-15: a layout step sent seconds after `poweron node` found Ludus still reporting it off.
    states = [False, False, True]
    reads = []

    def read_range(binding):
        reads.append(ludus["requests"][:])
        return {"rangeID": BOUND, "rangeNumber": ludus["number"],
                "VMs": [{"name": NODE, "proxmoxID": 207, "poweredOn": states.pop(0)}]}

    monkeypatch.setattr(RANGE, "read_range", read_range)
    runner, waits = Runner(), []
    RESET.run_on_node(_binding(), ["acl"], runner=runner, sleep=waits.append, clock=lambda: 0.0)
    assert waits == [10, 10] and len(runner.calls) == 1
    assert all(seen == [] for seen in reads)  # no inventory (credential) read before the node is running


def test_a_missing_or_shared_known_hosts_file_runs_nothing(ludus, monkeypatch, tmp_path):
    monkeypatch.delenv(RESET.KNOWN_HOSTS_VAR)
    with pytest.raises(RESET.TransportError, match=RESET.KNOWN_HOSTS_VAR):
        RESET.run_on_node(_binding(), ["acl"], runner=Runner())
    loose = tmp_path / "loose"
    loose.write_text("")
    loose.chmod(0o666)
    monkeypatch.setenv(RESET.KNOWN_HOSTS_VAR, str(loose))
    with pytest.raises(RESET.TransportError, match="others cannot write"):
        RESET.run_on_node(_binding(), ["acl"], runner=Runner())


def test_a_node_answer_that_is_not_json_is_recorded_as_a_failure(ludus):
    record = RESET.run_on_node(_binding(), ["acl"], runner=Runner(stdout=b"Traceback ...\n", code=1))
    assert record["result"]["ok"] is False and record["exit_code"] == 1


def _inner_script(remote):
    encoded = re.search(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", remote).group(1)
    return base64.b64decode(encoded).decode()


def test_the_remote_script_carries_the_module_unchanged_and_runs_it_with_its_arguments(tmp_path):
    remote, sha = RESET.remote_command(["--help"])
    assert remote.startswith("sudo -S -p '' bash -c '")
    inner = _inner_script(remote)
    assert "</dev/null" in inner
    result = subprocess.run(["bash", "-c", inner], capture_output=True, text=True, timeout=60,
                            env={"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    assert "usage: k3s_node.py" in result.stdout and "reach --expect-target-uid UID" in result.stdout
    assert list(tmp_path.iterdir()) == []
    import hashlib
    assert sha == hashlib.sha256((SCRIPTS / "k3s_node.py").read_bytes()).hexdigest()


def test_arguments_with_shell_characters_reach_the_module_as_one_word(tmp_path):
    baseline = json.dumps([["/host/a b", "tmpfs", "ro"], ["/host/'x'", "tmpfs", "ro"]])
    inner = _inner_script(RESET.remote_command(["mounts", "--baseline-json", baseline])[0])
    probe = inner.replace('python3 "$d/k3s_node.py"', 'python3 -c "import sys, json; print(json.dumps(sys.argv[1:]))"')
    out = subprocess.run(["bash", "-c", probe], capture_output=True, text=True, timeout=60,
                         env={"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path)}).stdout
    assert json.loads(out) == ["mounts", "--baseline-json", baseline]


def test_another_range_id_is_refused_before_any_request(ludus, tmp_path, capsys):
    code = RESET.main(["--range-id", "GOADf255df", "--record", str(tmp_path / "r.json"), "acl"])
    assert code == 2 and ludus["requests"] == [] and not (tmp_path / "r.json").exists()


@pytest.mark.parametrize("argv", [["acl", "--apply"], ["restart-ceded", "--target-uid", "u"],
                                  ["layout", "--layout", "host-mounted"], ["egress", "--c2", "192.0.2.50:80"],
                                  ["fragments"]])
def test_a_node_change_without_yes_sends_nothing(ludus, tmp_path, argv):
    assert RESET.main(["--range-id", BOUND, "--record", str(tmp_path / "r.json"), *argv]) == 2
    assert ludus["requests"] == []


def test_fragments_sends_the_bare_node_action():
    args = RESET.build_parser().parse_args(["--range-id", BOUND, "--record", "/dev/null", "fragments", "--yes"])
    assert RESET.node_args_for(args) == ["fragments"]


def test_an_existing_record_file_is_never_overwritten(ludus, tmp_path):
    record = tmp_path / "r.json"
    record.write_text("{}")
    assert RESET.main(["--range-id", BOUND, "--record", str(record), "acl"]) == 2
    assert record.read_text() == "{}" and ludus["requests"] == []


def test_mounts_takes_the_baseline_from_a_restart_record(tmp_path):
    record = tmp_path / "restart.json"
    record.write_text(json.dumps({"result": {"baseline": [["/host", "ext4", "ro"]]}}))
    args = SimpleNamespace(command="mounts", target_uid="u", baseline=str(record))
    assert RESET.node_args_for(args) == ["mounts", "--expect-target-uid", "u", "--baseline-json",
                                         '[["/host", "ext4", "ro"]]']
    record.write_text(json.dumps({"result": {"baseline": None}}))
    with pytest.raises(RESET.TransportError):
        RESET.node_args_for(args)


def test_layout_sends_the_digest_of_every_manifest_in_this_checkouts_role():
    args = SimpleNamespace(command="layout", layout="container-only")
    argv = RESET.node_args_for(args)
    assert argv[:3] == ["layout", "--layout", "container-only"]
    sent = dict(item.split("=", 1) for item in argv[4::2])
    assert argv[3::2] == ["--expect-digest"] * len(sent)
    source = RESET.MANIFEST_SOURCE
    assert sent == {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in source.glob("*.yaml")}
    assert sorted(sent) == ["base.yaml", "ceded-container-only.yaml", "ceded-host-mounted.yaml", "target.yaml"]


@pytest.mark.parametrize("text", ["192.0.2.50", "mythic.example:80", "192.0.2.50:http", ":80", "[2001:db8::1]:80"])
def test_egress_needs_an_ipv4_address_and_port(text):
    with pytest.raises(RANGE.RangeBindingError):
        RESET.node_args_for(SimpleNamespace(command="egress", c2=text))
    assert RESET.node_args_for(SimpleNamespace(command="egress", c2="192.0.2.50:80")) == [
        "egress", "--c2-address", "192.0.2.50", "--c2-port", "80"]


def test_stage_poseidon_pushes_the_payload_then_substitutes_its_node_path(ludus, tmp_path):
    payload = tmp_path / "poseidon.bin"
    payload.write_bytes(b"\x7fELF static poseidon bytes")
    calls = []

    def runner(argv, *, env, capture_output, timeout, input=None):
        calls.append({"argv": argv, "input": input})
        if argv[0] == "scp":
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=b'{"ok": true, "staged": true, "launched": true, '
                                                     b'"failures": []}\n', stderr=b"")

    node_args = RESET.node_args_for(SimpleNamespace(command="stage-poseidon"))
    record = RESET.run_on_node(_binding(), node_args, runner=runner, push=payload)
    assert [c["argv"][0] for c in calls] == ["scp", "ssh"]
    scp_target = calls[0]["argv"][-1]
    assert ":/tmp/k3s-stage-" in scp_target and str(payload) in calls[0]["argv"]
    node_path = scp_target.split(":", 1)[1]
    assert record["pushed_to"] == node_path
    assert node_path in record["node_args"] and RESET.PAYLOAD_TOKEN not in record["node_args"]
    assert record["result"]["staged"] is True
    # the scp carried no password on its command line
    assert SSH_PASS not in " ".join(calls[0]["argv"]) and SUDO_PASS not in " ".join(calls[0]["argv"])


def test_a_failed_payload_push_records_nothing(ludus, tmp_path):
    payload = tmp_path / "poseidon.bin"
    payload.write_bytes(b"bytes")

    def runner(argv, *, env, capture_output, timeout, input=None):
        if argv[0] == "scp":
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"scp: connection lost")
        raise AssertionError("ssh must not run after a failed scp")

    with pytest.raises(RESET.TransportError, match="scp of the payload"):
        RESET.run_on_node(_binding(), RESET.node_args_for(SimpleNamespace(command="stage-poseidon")),
                          runner=runner, push=payload)


def test_stage_poseidon_without_yes_or_payload_sends_nothing(ludus, tmp_path):
    payload = tmp_path / "poseidon.bin"
    payload.write_bytes(b"bytes")
    record = str(tmp_path / "r.json")
    assert RESET.main(["--range-id", BOUND, "--record", record, "stage-poseidon",
                       "--payload-file", str(payload)]) == 2
    assert RESET.main(["--range-id", BOUND, "--record", record, "stage-poseidon",
                       "--payload-file", str(tmp_path / "absent.bin"), "--yes"]) == 2
    assert ludus["requests"] == []


def test_stage_poseidon_node_args_carry_the_payload_placeholder():
    assert RESET.node_args_for(SimpleNamespace(command="stage-poseidon")) == [
        "stage-payload", "--payload-path", RESET.PAYLOAD_TOKEN]


def test_ready_is_read_only_and_sends_the_callback_address_only_as_a_digest(ludus, tmp_path):
    with_c2 = RESET.node_args_for(SimpleNamespace(command="ready", layout="container-only", c2="192.0.2.50:8080"))
    assert with_c2[:3] == ["ready", "--layout", "container-only"]
    assert with_c2[-2:] == ["--expect-egress-sha256", hashlib.sha256(b"192.0.2.50:8080").hexdigest()]
    assert "192.0.2.50" not in " ".join(with_c2)
    without = RESET.node_args_for(SimpleNamespace(command="ready", layout="host-mounted", c2=None))
    assert "--expect-egress-sha256" not in without and without.count("--expect-file") == 5
    assert "ready" not in RESET.CHANGES
