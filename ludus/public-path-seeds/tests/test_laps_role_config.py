"""The R10 role package and exact-range config lifecycle stay narrow offline."""

import copy
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


config_tool = load("laps_role_config")
render_tool = load("render")
GPO_ID = "{B0ED6BA6-6AE4-467A-8A76-1152341D0FCB}"


def original_bytes():
    blueprint = ROOT / "blueprints/sage-laps-reader/range-config.yml"
    return blueprint.read_bytes().replace(b'"{{ SAGE_SECRET_FIELD_USER }}"', b'"synthetic-reader-secret"')


def test_render_vendors_only_laps_role_with_exact_canonical_script():
    output = render_tool.render("sage-laps-reader")
    try:
        roles = output / "source/ansible/roles"
        assert {path.name for path in roles.iterdir()} == {config_tool.ROLE}
        bundled = roles / config_tool.ROLE / "files/laps_gpo_repair.ps1"
        canonical = ROOT / "laps_gpo_repair.ps1"
        assert bundled.read_bytes() == canonical.read_bytes()
        assert config_tool.digest(bundled.read_bytes()) == "047a51e8a8b893a13c7d5015faa3bc144f6016b59e1c7029a519eaab87b3b4b7"
    finally:
        shutil.rmtree(output)


def test_preview_apply_candidates_change_only_dc_role_and_bound_vars():
    source = original_bytes()
    original = config_tool.validate_original(source, config_tool.digest(source))
    preview = config_tool.variant(original, "preview")
    apply = config_tool.variant(original, "apply", GPO_ID)
    config_tool.validate_variant(original, config_tool.encode(preview), "preview")
    config_tool.validate_variant(original, config_tool.encode(apply), "apply", GPO_ID)

    for before, after in zip(original["ludus"], preview["ludus"]):
        if config_tool.expanded_name(before["vm_name"]) != "SAGEB2LAPS-DC01":
            assert after == before
        else:
            assert after["roles"] == before["roles"] + [{"name": config_tool.ROLE}]
            assert after["role_vars"] == before["role_vars"] | {config_tool.MODE_KEY: "preview"}
    assert apply["ludus"][0]["role_vars"] == preview["ludus"][0]["role_vars"] | {
        config_tool.MODE_KEY: "apply", config_tool.GPO_KEY: GPO_ID,
    }


@pytest.mark.parametrize("mutation", [
    lambda item: item["ludus"][1]["roles"].append({"name": config_tool.ROLE}),
    lambda item: item["ludus"][0]["role_vars"].update(ludus_laps_domain_admin="Administrator"),
    lambda item: item["ludus"][0]["role_vars"].update(sage_laps_gpo_repair_mode="apply"),
    lambda item: item["ludus"].append(copy.deepcopy(item["ludus"][0])),
])
def test_unexpected_original_shape_is_rejected(mutation):
    item = config_tool.parse(original_bytes())
    mutation(item)
    payload = config_tool.encode(item)
    with pytest.raises(config_tool.ConfigError):
        config_tool.validate_original(payload, config_tool.digest(payload))


def test_candidate_drift_and_missing_preview_id_are_rejected():
    source = original_bytes()
    original = config_tool.validate_original(source, config_tool.digest(source))
    with pytest.raises(config_tool.ConfigError, match="preview_gpo_id_required"):
        config_tool.variant(original, "apply")
    with pytest.raises(config_tool.ConfigError, match="invalid_mode"):
        config_tool.variant(original, "write")
    candidate = config_tool.variant(original, "preview")
    candidate["ludus"][1]["role_vars"][config_tool.MODE_KEY] = "apply"
    with pytest.raises(config_tool.ConfigError, match="candidate_has_unapproved_semantic_diff"):
        config_tool.validate_variant(original, config_tool.encode(candidate), "preview")


def test_restoration_runs_after_first_set_partly_succeeds():
    original = original_bytes()
    candidate = config_tool.encode(config_tool.variant(
        config_tool.validate_original(original, config_tool.digest(original)), "preview",
    ))
    remote = {"value": original, "sets": 0}
    ran = []

    def set_config(payload):
        remote["value"] = payload
        remote["sets"] += 1
        if remote["sets"] == 1:
            raise RuntimeError("synthetic_set_response_lost")

    with pytest.raises(RuntimeError, match="synthetic_set_response_lost"):
        config_tool.with_temporary_config(
            original, candidate, set_config, lambda: remote["value"], lambda: ran.append(True),
        )
    assert remote == {"value": original, "sets": 2}
    assert ran == []


def test_cli_keeps_private_values_out_of_output(tmp_path):
    original = tmp_path / "original.yml"
    original.write_bytes(original_bytes())
    original.chmod(0o600)
    preview = tmp_path / "preview.yml"
    command = [sys.executable, str(ROOT / "laps_role_config.py")]
    result = subprocess.run(
        command + ["prepare", "--original", str(original), "--expected-sha256",
                   config_tool.digest(original.read_bytes()), "--mode", "preview", "--output", str(preview)],
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "config_prepared"
    assert preview.stat().st_mode & 0o777 == 0o600
    assert "synthetic-reader-secret" not in result.stdout + result.stderr
    verify = subprocess.run(
        command + ["verify", "--original", str(original), "--expected-sha256",
                   config_tool.digest(original.read_bytes()), "--mode", "preview", "--candidate", str(preview)],
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert verify.returncode == 0
    restored = subprocess.run(
        command + ["verify-restored", "--original", str(original), "--expected-sha256",
                   config_tool.digest(original.read_bytes()), "--candidate", str(original)],
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert restored.returncode == 0
    assert json.loads(restored.stdout)["status"] == "original_restored"
