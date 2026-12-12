"""Offline checks for the `/skill` live check: its reading, the three fixture packages it stages, and its operation
switch.

Staging runs against a temporary folder through Sage's real loader, status view, activation consumer and `/skill`
refusal; the captures in the self-test are synthetic and shaped like the ones `run` records.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_skill_command.py"
SPEC = importlib.util.spec_from_file_location("check_skill_command", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)


def test_the_reading_passes_a_good_capture_and_fails_each_broken_one():
    result = check.self_test()
    assert result["ok"], {name: case for name, case in result["cases"].items() if not case["ok"]}


def test_three_fixtures_stage_as_approved_packages_read_as_sage_shows_them_and_clean_up(tmp_path):
    sp, _guarded = check._skills()._sage()
    from ai.langgraph import skill_activation as sa
    from sage_chat.skill_command import resolve_skill_command
    from sage_chat.skills_status import render_skills_status

    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "README.md").write_text("shipped readme")
    staged = check.stage(skills)

    assert {name: skill["provenance"] for name, skill in staged["skills"].items()} == {
        check.SKILL: sp.UNVERIFIED, check.DISTRACTOR: sp.COMMUNITY, check.WINDOW: sp.UNVERIFIED}
    assert not any("FIXTURE-0000" in path.read_text() for path in skills.rglob("*") if path.is_file())
    config = sp.SkillConfig(sources=(sp.SkillSource(check.SOURCE, skills),), trust_file=skills / "trust.yaml",
                            reviews_file=skills / "reviews.yaml")
    catalog = sp.load_catalog(config, include_first_party=False)
    skills_check = check._skills()
    status = {"rows": [{"author_type": "ai", "message": render_skills_status(catalog=catalog)}]}
    for name in check.PACKAGES:
        assert skills_check._lists_available(skills_check._status_row(status, name), staged["skills"][name]), name

    # R's line through Sage's own `/skill` resolver: the reading accepts the refusal Sage writes.
    command = resolve_skill_command(SimpleNamespace(Name="skill", Argument=check.LINES["R"].split(" ", 1)[1]),
                                    catalog)
    capture = {"requests": [{"id": 1, "rows": [{"id": 1, "author_type": "ai", "message": command.refusal}]}]}
    refusal = skills_check._answer(skills_check._request(capture, 1))
    assert refusal.startswith(check.REFUSAL) and all(f"`{name}`" in refusal for name in check.PACKAGES)
    assert '"no-such-skill" is not an available skill' in refusal and "No request was run." in refusal

    # The lines C, S and G name resolve to the staged packages; their framed text carries only their own marker.
    for line, name, role in ((check.LINES["C"], check.SKILL, "body"), (check.LINES["G"], check.WINDOW, "window")):
        argument = line.split(" ", 1)[1]
        resolved = resolve_skill_command(SimpleNamespace(Name="skill", Argument=argument), catalog)
        assert not resolved.refusal and resolved.package.name == name
        text, receipt = sa.activate(catalog, name)
        assert staged["markers"][role] in text and receipt["digest"] == staged["skills"][name]["digest"]
        others = {"body", "distractor", "scope", "window", "script"} - {role}
        assert not any(staged["markers"][other] in text for other in others)
    assert check.LINES["C"].split(" ", 2)[2] == check.REQUEST

    assert check.unstage(skills, staged) == {"removed": len(staged["files"]), "kept_changed": []}
    assert sorted(path.name for path in skills.iterdir()) == ["README.md"]


def test_clean_up_keeps_a_review_file_the_operator_changed(tmp_path):
    skills = tmp_path / "skills"
    staged = check.stage(skills)
    (skills / "reviews.yaml").write_text("reviews: []\n")
    result = check.unstage(skills, staged)
    assert result["kept_changed"] == ["reviews.yaml"] and (skills / "reviews.yaml").read_text() == "reviews: []\n"
    assert not (skills / check.WINDOW).exists()


def test_switching_operation_logs_in_again_and_refuses_a_stale_token(monkeypatch):
    """A Mythic token carries its operation, so the switched account is read through a new login."""
    queries = []

    async def query(client, text, **variables):
        queries.append(variables)
        if "operator(" in text:
            return {"operator": [{"id": 4}]}
        return {"updateCurrentOperation": {"status": "success"}}

    logins = iter([SimpleNamespace(current_operation_id=1, username="op"),
                   SimpleNamespace(current_operation_id=2, username="op")])

    async def login():
        return next(logins)

    monkeypatch.setattr(check, "_base", lambda: SimpleNamespace(_query=query, nc=SimpleNamespace(login=login)))
    old = SimpleNamespace(current_operation_id=2, username="op")
    fresh = asyncio.run(check._use_operation(old, 1))
    assert fresh.current_operation_id == 1 and queries[-1] == {"uid": 4, "op": 1}
    assert asyncio.run(check._use_operation(fresh, 1)) is fresh  # already current: no switch
    try:
        asyncio.run(check._use_operation(SimpleNamespace(current_operation_id=1, username="op"), 3))
    except RuntimeError as error:
        assert "does not carry" in str(error)
    else:
        raise AssertionError("a login that kept the old operation was accepted")
