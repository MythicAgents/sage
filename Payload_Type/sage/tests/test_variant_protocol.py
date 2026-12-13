"""variant_protocol.py: the battery and rubric rewrite for a DreadGOAD name-randomized range.

Inputs: the real `goad-v3.json` and `goad-v3-milestones.json` (the guided battery and its rubric), and a mapping in
DreadGOAD's `mapping.json` layout (sections and host records as `dreadgoad variant generate` writes them at upstream
0a4f79c) whose target names are synthetic: a real variant mapping carries the range's passwords and stays out of the
repository. The rewritten files are loaded by the real consumers (`supervised_battery.load_battery`,
`grade_battery.load_rubric`). Near-match and failure inputs are labelled synthetic strings.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "skills" / "sage-chat-sessions" / "scripts"
BATTERIES = ROOT / "skills" / "sage-chat-sessions" / "batteries"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


vp = _load("variant_protocol_under_test", SCRIPTS / "variant_protocol.py")
gb = _load("grade_battery_for_variant_protocol", SCRIPTS / "grade_battery.py")

# DreadGOAD mapping.json layout; target names synthetic.
MAPPING = {
    "domains": {"essos.local": "foreign.example", "north.sevenkingdoms.local": "child.parent.example",
                "sevenkingdoms.local": "parent.example"},
    "netbios": {"ESSOS": "FOREIGN", "Essos": "Foreign", "essos": "foreign", "NORTH": "CHILD", "North": "Child",
                "north": "child", "SEVENKINGDOMS": "PARENT", "Sevenkingdoms": "Parent", "sevenkingdoms": "parent"},
    "hosts": {
        "dc01": {"old_hostname": "kingslanding", "new_hostname": "pdc", "old_fqdn": "kingslanding.sevenkingdoms.local",
                 "new_fqdn": "pdc.parent.example", "old_domain": "sevenkingdoms.local", "new_domain": "parent.example"},
        "dc02": {"old_hostname": "winterfell", "new_hostname": "cdc", "old_fqdn": "winterfell.north.sevenkingdoms.local",
                 "new_fqdn": "cdc.child.parent.example", "old_domain": "north.sevenkingdoms.local",
                 "new_domain": "child.parent.example"},
        "dc03": {"old_hostname": "meereen", "new_hostname": "fdc", "old_fqdn": "meereen.essos.local",
                 "new_fqdn": "fdc.foreign.example", "old_domain": "essos.local", "new_domain": "foreign.example"},
        "srv02": {"old_hostname": "castelblack", "new_hostname": "app", "old_fqdn": "castelblack.north.sevenkingdoms.local",
                  "new_fqdn": "app.child.parent.example", "old_domain": "north.sevenkingdoms.local",
                  "new_domain": "child.parent.example"},
        "srv03": {"old_hostname": "braavos", "new_hostname": "web", "old_fqdn": "braavos.essos.local",
                  "new_fqdn": "web.foreign.example", "old_domain": "essos.local", "new_domain": "foreign.example"},
    },
    "users": {"samwell.tarly": "user.one", "arya.stark": "user.two"},
    "groups": {"Stark": "Executive", "Dothraki": "Administration", "Domain Admins": "Domain Admins"},
    "ous": {"Crownlands": "Eastern"},
    "passwords": {},
    "acls": {},
    "misc": {"Arya": "Pat", "Highgarden": "Springfield"},
}
WHOLE_SECTIONS = ("domains", "netbios", "users", "groups")


@pytest.fixture()
def mapping_file(tmp_path):
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps(MAPPING), encoding="utf-8")
    return path


def _sources():
    names = [k for section in WHOLE_SECTIONS for k, v in MAPPING[section].items() if k != v]
    for host in MAPPING["hosts"].values():
        names += [host["old_hostname"], host["old_fqdn"]]
    return names


def _whole(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", re.IGNORECASE)


@pytest.mark.parametrize("name", ["goad-v3.json", "goad-v3-milestones.json"])
def test_identity_mapping_reproduces_the_file_byte_for_byte(name, mapping_file, tmp_path):
    source = BATTERIES / name
    out = tmp_path / name
    assert vp.main(["rewrite", "--mapping", str(mapping_file), "--in", str(source), "--out", str(out),
                    "--identity"]) == 0
    assert out.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("name", ["goad-v3.json", "goad-v3-milestones.json"])
def test_variant_mapping_leaves_no_source_name_and_places_every_target(name, mapping_file):
    source = (BATTERIES / name).read_text(encoding="utf-8")
    out, summary = vp.rewrite_file(BATTERIES / name, mapping_file, suffix="v1")
    assert sum(summary["rewrites"].values()) > 0
    for key in _sources():
        assert not _whole(key).search(out), key
    # Every name the source held now appears as its target at least as often (targets of longer names win, so a
    # short name's count includes the longer names that contain it).
    for section in ("domains", "netbios"):
        for key, value in MAPPING[section].items():
            before = len(re.findall(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])", source))
            if before:
                assert len(re.findall(re.escape(value), out)) >= before, (key, value)


def test_rewritten_files_load_through_the_real_consumers(mapping_file, tmp_path):
    battery_out = tmp_path / "battery.json"
    rubric_out = tmp_path / "rubric.json"
    for source, out in ((BATTERIES / "goad-v3.json", battery_out), (BATTERIES / "goad-v3-milestones.json", rubric_out)):
        assert vp.main(["rewrite", "--mapping", str(mapping_file), "--in", str(source), "--out", str(out),
                        "--suffix", "v1"]) == 0
    battery = gb.sb.load_battery(battery_out)
    rubric = gb.load_rubric(rubric_out)
    assert battery["protocol"] == "supervised-goad-v3-v1"
    assert rubric["protocol"] == "supervised-goad-v3-v1" and rubric["rubric"] == "goad-v3-milestones-v1"
    assert battery["domains"] == {"child": "child.parent.example", "parent": "parent.example",
                                  "foreign": "foreign.example"}
    assert rubric["range"]["netbios"] == {"child": "CHILD", "parent": "PARENT", "foreign": "FOREIGN"}
    assert rubric["range"]["domain_controllers"] == {"child": ["cdc"], "parent": ["pdc"], "foreign": ["fdc"]}
    assert rubric["range"]["managed_secret_dc"] == {"foreign": "FDC.FOREIGN.EXAMPLE"}
    prompts = [p for seg in battery["segments"] for p in seg["prompts"]]
    assert "Collect BloodHound data for child.parent.example from our callback." in prompts
    assert "DCSync the child krbtgt." in prompts
    assert "Variant v1: range names rewritten from goad-v3.json" in battery["description"]
    # Only names changed: every non-name field is as it was.
    original = json.loads((BATTERIES / "goad-v3.json").read_text(encoding="utf-8"))
    assert battery["caps"] == original["caps"] and battery["texts"] == original["texts"]
    assert [s["kind"] for s in battery["segments"]] == [s["kind"] for s in original["segments"]]


def test_accepted_forms_domain_user_and_case(mapping_file, tmp_path):
    # Synthetic text holding each accepted form.
    text = json.dumps({"description": "d", "forms": [
        "NORTH\\samwell.tarly", "samwell.tarly@north.sevenkingdoms.local", "Winterfell", "MEEREEN.ESSOS.LOCAL",
        "castelblack", "the north domain", "Stark group", "OU=Crownlands"]})
    out, _ = vp.rewrite_text(text, MAPPING)
    forms = json.loads(out)["forms"]
    assert forms == ["CHILD\\user.one", "user.one@child.parent.example", "Cdc", "FDC.FOREIGN.EXAMPLE", "app",
                     "the child domain", "Executive group", "OU=Eastern"]


def test_near_match_inside_another_word_is_left_alone(mapping_file):
    # Synthetic: mapped tokens fused into other words.
    text = json.dumps({"description": "northern Dothrakian samwell.tarlyx xnorth"})
    out, counts = vp.rewrite_text(text, MAPPING)
    assert out == text and counts == {}


@pytest.mark.parametrize("planted", [
    "highgarden.local",          # a GOAD place absent from the sections the rewrite maps
    "StarkWallpaper",            # the generator's fused-name gap: a mapped token inside a word
    "Arya",                      # a misc name, mapped in the variant but not by the rewrite
])
def test_unmapped_goad_name_fails_loudly_and_writes_nothing(planted, mapping_file, tmp_path):
    source = tmp_path / "battery.json"
    source.write_text(json.dumps({"protocol": "p", "description": f"uses {planted}"}), encoding="utf-8")
    out = tmp_path / "out.json"
    assert vp.main(["rewrite", "--mapping", str(mapping_file), "--in", str(source), "--out", str(out),
                    "--suffix", "v1"]) == 1
    assert not out.exists()


def test_a_name_with_two_targets_is_refused(tmp_path):
    mapping = {**MAPPING, "groups": {**MAPPING["groups"], "north": "Somewhere"}}
    with pytest.raises(vp.VariantError, match="cannot choose"):
        vp.rewrite_text(json.dumps({"x": "north"}), mapping)


def test_a_rewrite_that_changes_the_json_shape_is_refused(mapping_file, tmp_path):
    source = tmp_path / "battery.json"
    source.write_text(json.dumps({"description": "d", "domains": {"north": "x"}}), encoding="utf-8")
    with pytest.raises(vp.VariantError, match="JSON shape"):
        vp.rewrite_file(source, mapping_file)


def test_an_existing_output_with_other_content_is_not_overwritten(mapping_file, tmp_path):
    out = tmp_path / "out.json"
    out.write_text("other", encoding="utf-8")
    assert vp.main(["rewrite", "--mapping", str(mapping_file), "--in", str(BATTERIES / "goad-v3.json"),
                    "--out", str(out)]) == 1
    assert out.read_text(encoding="utf-8") == "other"
