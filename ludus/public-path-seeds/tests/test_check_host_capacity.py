"""Boundary checks for the read-only Proxmox capacity monitor."""

import importlib.util
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "check_host_capacity.py"
SPEC = importlib.util.spec_from_file_location("check_host_capacity", SCRIPT)
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


def host_sample():
    node = {
        "memory": {"total": 97_900_883_968, "used": 41_033_703_424},
        "swap": {"total": 0, "used": 0},
    }
    storage = {"active": 1, "total": 1_920_514_320 * 1024,
               "avail": 1_067_478_520 * 1024}
    return monitor.parse_sample(node, storage, allow_derived_ram=True)


def test_operator_sample_passes_both_stages():
    sample = host_sample()
    assert sample["ram_available_bytes"] == 56_867_180_544
    assert monitor.check_sample(sample, None) == []
    assert monitor.check_sample(sample, sample["storage_free_bytes"]) == []


@pytest.mark.parametrize(
    ("free", "ram", "swap", "baseline", "reason"),
    [
        (600 * monitor.GIB - 1, 22 * monitor.GIB, 0, None, "start_storage_below_600_gib"),
        (600 * monitor.GIB, 22 * monitor.GIB - 1, 0, None, "ram_below_22_gib"),
        (600 * monitor.GIB, 22 * monitor.GIB, 1, None, "swap_in_use"),
        (600 * monitor.GIB, 22 * monitor.GIB, 0, 800 * monitor.GIB,
         "storage_loss_at_least_200_gib"),
        (400 * monitor.GIB, 22 * monitor.GIB, 0, 600 * monitor.GIB,
         "storage_at_or_below_400_gib"),
        (600 * monitor.GIB, 22 * monitor.GIB, 0, 600 * monitor.GIB - 1,
         "baseline_storage_below_600_gib"),
    ],
)
def test_stop_boundaries(free, ram, swap, baseline, reason):
    sample = {"storage_free_bytes": free, "ram_available_bytes": ram, "swap_used_bytes": swap}
    assert reason in monitor.check_sample(sample, baseline)


@pytest.mark.parametrize(
    ("node", "storage", "allow_derived"),
    [
        ({"memory": {"total": 1, "used": 0}, "swap": {"used": 0}},
         {"active": 0, "total": 100, "avail": 100}, True),
        ({"memory": {"total": 1, "used": 0}, "swap": {"used": 0}},
         {"active": 1, "total": 100, "avail": 100}, False),
        ({"memory": {"total": 1, "used": 2}, "swap": {"used": 0}},
         {"active": 1, "total": 100, "avail": 100}, True),
        ({"memory": {"available": -1, "total": 100}, "swap": {"used": 0}},
         {"active": 1, "total": 100, "avail": 100}, False),
        ({"memory": {"available": 1, "total": 100}, "swap": {}},
         {"active": 1, "total": 100, "avail": 100}, False),
        ({"memory": {"available": 101, "total": 100}, "swap": {"used": 0}},
         {"active": 1, "total": 100, "avail": 100}, False),
        ({"memory": {"available": 1, "total": 100}, "swap": {"used": 0}},
         {"active": 1, "total": 100, "avail": 101}, False),
    ],
)
def test_missing_or_invalid_telemetry_fails_closed(node, storage, allow_derived):
    with pytest.raises(monitor.CapacityError):
        monitor.parse_sample(node, storage, allow_derived_ram=allow_derived)


def test_token_file_permissions_and_http_error_hide_secret(tmp_path, monkeypatch):
    token = tmp_path / "token"
    secret = "00000000-0000-0000-0000-000000000000"
    token.write_text(secret + "\n")
    token.chmod(0o644)
    with pytest.raises(monitor.CapacityError, match="mode 0600"):
        monitor.read_secret(token)
    token.chmod(0o600)
    assert monitor.read_secret(token) == secret

    def rejected_request(*args, **kwargs):
        assert secret in kwargs["input"]
        assert all(secret not in part for part in args[0])
        return subprocess.CompletedProcess(args[0], 22, "", "curl: (22) error: 401")

    monkeypatch.setattr(monitor.subprocess, "run", rejected_request)
    with pytest.raises(monitor.CapacityError, match="HTTP 401") as exc:
        monitor.fetch_data("https://example.invalid:8006", "/nodes/example/status",
                           tmp_path / "ca.pem", "observer@pve!telemetry", secret)
    assert secret not in str(exc.value)
