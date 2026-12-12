"""Offline checks for the operator-skills live check: its reading, and the two fixture packages it stages.

Staging runs against a temporary folder through Sage's real loader, status view and activation consumer; the captures
in the self-test are synthetic and shaped like the ones `run` records.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_agent_skills.py"
SPEC = importlib.util.spec_from_file_location("check_agent_skills", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
sys.modules["check_agent_skills"] = check
SPEC.loader.exec_module(check)


def test_the_reading_passes_a_good_capture_and_fails_each_broken_one():
    result = check.self_test()
    assert result["ok"], result["cases"]


def test_both_fixtures_stage_as_approved_packages_and_clean_up_completely(tmp_path):
    sp, _guarded = check._sage()
    from ai.langgraph import skill_activation as sa
    from sage_chat.skills_status import render_skills_status

    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "README.md").write_text("shipped readme")
    staged = check.stage(skills)

    assert {name: skill["provenance"] for name, skill in staged["skills"].items()} == {
        check.SKILL: sp.UNVERIFIED, check.DISTRACTOR: sp.COMMUNITY}
    assert not any("FIXTURE-0000" in path.read_text() for path in skills.rglob("*") if path.is_file())
    config = sp.SkillConfig(sources=(sp.SkillSource(check.SOURCE, skills),), trust_file=skills / "trust.yaml",
                            reviews_file=skills / "reviews.yaml")
    catalog = sp.load_catalog(config, include_first_party=False)
    status = {"rows": [{"author_type": "ai", "message": render_skills_status(catalog=catalog)}]}
    for name in (check.SKILL, check.DISTRACTOR):
        assert check._lists_available(check._status_row(status, name), staged["skills"][name]), name
    text, receipt = sa.activate(catalog, check.SKILL)
    assert staged["markers"]["body"] in text and receipt["digest"] == staged["skills"][check.SKILL]["digest"]
    assert not any(staged["markers"][role] in text for role in ("distractor", "scope", "script"))
    for refused in ("scripts/check-listener.sh",):
        assert sa.activate(catalog, check.DISTRACTOR, refused)[1].get("refused") is True

    assert check.unstage(skills, staged) == {"removed": len(staged["files"]), "kept_changed": []}
    assert sorted(path.name for path in skills.iterdir()) == ["README.md"]


def test_clean_up_keeps_a_file_the_operator_changed(tmp_path):
    skills = tmp_path / "skills"
    staged = check.stage(skills)
    (skills / "reviews.yaml").write_text("reviews: []\n")
    result = check.unstage(skills, staged)
    assert result["kept_changed"] == ["reviews.yaml"] and (skills / "reviews.yaml").read_text() == "reviews: []\n"
