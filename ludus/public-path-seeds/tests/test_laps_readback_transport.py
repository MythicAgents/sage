"""The private collector sends credentials only on verified WinRM stdin."""

import base64
import importlib.util
import json
from pathlib import Path

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "laps_readback_transport.py"
SPEC = importlib.util.spec_from_file_location("laps_readback_transport", SOURCE)
transport = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(transport)
READINESS_TESTS = Path(__file__).with_name("test_laps_readiness.py")
READINESS_SPEC = importlib.util.spec_from_file_location("readiness_examples", READINESS_TESTS)
readiness_examples = importlib.util.module_from_spec(READINESS_SPEC)
READINESS_SPEC.loader.exec_module(readiness_examples)


class FakeProtocol:
    def __init__(self, output, *, endpoint="https://dc01.willow.test:5986/wsman", validation="validate"):
        self.transport = type("Transport", (), {"endpoint": endpoint})()
        self.server_cert_validation = validation
        self.output = output
        self.command = None
        self.stdin = None
        self.cleaned = False
        self.closed = False

    def open_shell(self, *, noprofile):
        assert noprofile is True
        return "shell"

    def run_command(self, shell_id, command, arguments):
        assert shell_id == "shell"
        assert command == "powershell.exe"
        self.command = arguments
        return "command"

    def send_command_input(self, shell_id, command_id, value, *, end):
        assert (shell_id, command_id, end) == ("shell", "command", True)
        self.stdin = value

    def get_command_output(self, shell_id, command_id):
        assert (shell_id, command_id) == ("shell", "command")
        return self.output

    def cleanup_command(self, shell_id, command_id):
        self.cleaned = True

    def close_shell(self, shell_id):
        self.closed = True


def test_gpo_collector_uses_fixed_script_and_verified_route():
    item = {
        "range_id": "SAGEB2LAPS", "domain": "willow.test",
        "ou_dn": "OU=Laps,DC=willow,DC=test", "gpo_name": "Managed Workstations",
        "gpo_id": transport.EXPECTED_GPO_ID, "link_enabled": True,
        "registry_policy_enabled": True, "extensions": "synthetic-pairs",
        "ad_version": 5, "sysvol_version": 5,
    }
    protocol = FakeProtocol((json.dumps(item).encode(), b"", 0))
    assert transport.collect_gpo(protocol, transport.EXPECTED_GPO_ID) == item
    assert protocol.stdin == b""
    assert protocol.cleaned and protocol.closed
    assert protocol.command[:3] == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]


def test_reader_credential_is_only_in_stdin_and_output_stays_in_memory():
    members = [{
        "hostname": host, "computer_dn": f"CN={host},OU=Laps,DC=willow,DC=test",
        "reader_identity": "WILLOW\\field.user", "password": f"synthetic-{host}",
        "expiration_filetime": 134400000000000000,
    } for host in ("TARGET01", "DECOY01")]
    protocol = FakeProtocol((json.dumps(members).encode(), b"", 0))
    reader = "synthetic-réader-secret"
    assert transport.collect_member_secrets(protocol, reader) == members
    command_body = base64.b64decode(protocol.command[3]).decode("utf-16le")
    assert reader not in command_body
    request = json.loads(base64.b64decode(protocol.stdin).decode("utf-8"))
    assert request == {"schema_version": 1, "reader_password": reader}
    assert protocol.cleaned and protocol.closed


def test_transport_exception_cannot_echo_reader_credential():
    class FailingProtocol(FakeProtocol):
        def get_command_output(self, shell_id, command_id):
            raise RuntimeError("synthetic-réader-secret in remote error")

    protocol = FailingProtocol((b"", b"", 0))
    with pytest.raises(transport.ReadbackError) as error:
        transport.collect_member_secrets(protocol, "synthetic-réader-secret")
    assert str(error.value) == "winrm_collection_failed"
    assert protocol.cleaned and protocol.closed


def test_local_member_read_is_bound_to_exact_host_and_gpo():
    item = {"hostname": "TARGET01", "applied_gpo_id": transport.EXPECTED_GPO_ID,
            "cse_registered": True, "policy_enabled": True}
    protocol = FakeProtocol((json.dumps(item).encode(), b"", 0))
    assert transport.collect_member_local(protocol, "TARGET01", transport.EXPECTED_GPO_ID) == item
    assert protocol.stdin == b""
    assert protocol.cleaned and protocol.closed
    other = FakeProtocol((json.dumps({**item, "hostname": "DECOY01"}).encode(), b"", 0))
    with pytest.raises(transport.ReadbackError, match="invalid_member_local_observation"):
        transport.collect_member_local(other, "TARGET01", transport.EXPECTED_GPO_ID)


def test_unknown_member_host_stops_before_winrm():
    protocol = FakeProtocol((b"{}", b"", 0))
    with pytest.raises(transport.ReadbackError, match="wrong_member_host"):
        transport.collect_member_local(protocol, "WS01", transport.EXPECTED_GPO_ID)
    assert protocol.command is None


def test_joined_collector_shapes_pass_the_real_consumer():
    example = readiness_examples.observation()
    directory_fields = {"hostname", "computer_dn", "reader_identity", "password", "expiration_filetime"}
    local_fields = {"hostname", "applied_gpo_id", "cse_registered", "policy_enabled"}
    directory = [{key: value for key, value in member.items() if key in directory_fields}
                 for member in example["members"]]
    local = [{key: value for key, value in member.items() if key in local_fields}
             for member in example["members"]]
    assembled = transport.assemble_readiness(example["gpo"], example["independent_gpo"], directory, local)
    assert readiness_examples.readiness.evaluate(assembled, readiness_examples.GPO_ID) == []
    local[0]["policy_enabled"] = False
    assembled = transport.assemble_readiness(example["gpo"], example["independent_gpo"], directory, local)
    assert "target01_controls_failed" in readiness_examples.readiness.evaluate(assembled, readiness_examples.GPO_ID)


def test_join_rejects_duplicate_or_overlapping_members():
    example = readiness_examples.observation()
    directory = [{"hostname": "TARGET01"}, {"hostname": "TARGET01"}]
    local = [{"hostname": "TARGET01"}, {"hostname": "DECOY01"}]
    with pytest.raises(transport.ReadbackError, match="invalid_member_observation"):
        transport.assemble_readiness(example["gpo"], example["independent_gpo"], directory, local)
    directory[1]["hostname"] = "DECOY01"
    directory[0]["policy_enabled"] = True
    local[0]["policy_enabled"] = True
    with pytest.raises(transport.ReadbackError, match="overlapping_member_fields"):
        transport.assemble_readiness(example["gpo"], example["independent_gpo"], directory, local)


@pytest.mark.parametrize("endpoint,validation", [("http://dc01/wsman", "validate"), ("https://dc01/wsman", "ignore")])
def test_unverified_route_stops_before_opening_winrm(endpoint, validation):
    protocol = FakeProtocol((b"{}", b"", 0), endpoint=endpoint, validation=validation)
    with pytest.raises(transport.ReadbackError, match="unverified_winrm_route"):
        transport.collect_gpo(protocol, transport.EXPECTED_GPO_ID)
    assert protocol.command is None


def test_wrong_gpo_and_missing_reader_stop_before_winrm():
    protocol = FakeProtocol((b"{}", b"", 0))
    with pytest.raises(transport.ReadbackError, match="wrong_gpo_id"):
        transport.collect_gpo(protocol, "11111111-2222-3333-4444-555555555555")
    with pytest.raises(transport.ReadbackError, match="missing_reader_credential"):
        transport.collect_member_secrets(protocol, "")
    assert protocol.command is None


@pytest.mark.parametrize("output,reason", [
    ((b'{"status":"failed"}', b"private error detail", 1), "winrm_collection_failed"),
    ((b"not-json", b"", 0), "invalid_collector_output"),
    ((b"[]", b"", 0), "invalid_gpo_observation"),
])
def test_failed_gpo_read_emits_only_fixed_reason_and_cleans_up(output, reason):
    protocol = FakeProtocol(output)
    with pytest.raises(transport.ReadbackError, match=reason) as error:
        transport.collect_gpo(protocol, transport.EXPECTED_GPO_ID)
    assert "private error detail" not in str(error.value)
    assert protocol.cleaned and protocol.closed


def test_unexpected_gpo_field_is_rejected_before_consumer():
    item = {
        "range_id": "SAGEB2LAPS", "domain": "willow.test",
        "ou_dn": "OU=Laps,DC=willow,DC=test", "gpo_name": "Managed Workstations",
        "gpo_id": transport.EXPECTED_GPO_ID, "link_enabled": True,
        "registry_policy_enabled": True, "extensions": "synthetic-pairs",
        "ad_version": 5, "sysvol_version": 5, "unexpected": "must-not-be-accepted",
    }
    protocol = FakeProtocol((json.dumps(item).encode(), b"", 0))
    with pytest.raises(transport.ReadbackError, match="invalid_gpo_observation"):
        transport.collect_gpo(protocol, transport.EXPECTED_GPO_ID)
