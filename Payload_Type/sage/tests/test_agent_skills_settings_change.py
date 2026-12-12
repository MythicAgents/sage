"""A running chat keeps the skills it started with when a settings change rebuilds its Model.

Drives the real HeadlessSageChat handler, real Model and graph, and the real skill loader through
``tests.openai_responses_harness``. Provider replies are synthetic; the oracle is the `activate_skill` tool
description in each request Sage sends to the provider, which is the catalog the model is offered.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import sage_chat.service as service
from ai.langgraph import skill_packages as sp
from sage_chat import session as chat_session
from tests.openai_responses_harness import (
    CHANNEL,
    CYBER_RESPONSES,
    PSEUDONYM,
    Process,
    ProviderWire,
    install_wire,
    request,
    route_config,
    text_item,
)

_PROCESSES: list[Process] = []
MODEL_B = "gpt-5.6-sol"
B_RESPONSES = {"model": MODEL_B, "SAGE_OPENAI_API": "responses", "SAGE_OPENAI_ACCESS_PROGRAM": "standard",
               "SAGE_OPENAI_SAFETY_IDENTIFIER": PSEUDONYM}


@pytest.fixture(autouse=True)
def _isolation():
    asyncio.run(chat_session.remove_session(str(CHANNEL)))
    yield

    async def close():
        await chat_session.remove_session(str(CHANNEL))
        for process in _PROCESSES:
            await process.close()

    asyncio.run(close())
    _PROCESSES.clear()
    service._CHANNEL_TURN_LOCKS.clear()


def _process() -> Process:
    process = Process()
    _PROCESSES.append(process)
    return process


def _write(root: Path, name: str, body: str) -> None:
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Fixture {name}.\n---\n{body}\n",
                                          encoding="utf-8")


def _approve_all(root: Path) -> None:
    config = sp.SkillConfig(sources=(sp.SkillSource(root.name, root),), trust_file=None, reviews_file=None)
    packages = sp.load_catalog(config, include_first_party=False).packages
    (root / "reviews.yaml").write_text("reviews:\n" + "".join(sp.review_line(p) + "\n" for p in packages),
                                       encoding="utf-8")


def _offered(body: dict) -> list[str]:
    for tool in body.get("tools") or []:
        if tool.get("name") == "activate_skill":
            return sorted(name for name in ("first-skill", "second-skill") if f"`{name}`" in tool["description"])
    return []


def test_a_settings_change_keeps_the_chats_skills_and_a_restart_reads_them_again(tmp_path, monkeypatch):
    skills = tmp_path / "skills"
    monkeypatch.setenv("SAGE_SKILLS_DIR", str(skills))
    monkeypatch.delenv("SAGE_SKILL_TRUST_FILE", raising=False)
    monkeypatch.delenv("SAGE_SKILL_REVIEWS_FILE", raising=False)
    _write(skills, "first-skill", "First body.")
    _approve_all(skills)
    wire = ProviderWire([[text_item("One.", 1)], [text_item("Two.", 2)], [text_item("Three.", 3)]])
    install_wire(monkeypatch, wire)

    async def scenario():
        process = _process()
        await process.chat.chat(request("Say one.", 1, route_config(**CYBER_RESPONSES)))
        # Between turns the operator replaces the skill set: first-skill changes (its approval no longer
        # matches) and an approved second-skill appears.
        _write(skills, "first-skill", "First body, edited.")
        _write(skills, "second-skill", "Second body.")
        config = sp.SkillConfig(sources=(sp.SkillSource("skills", skills),), trust_file=None, reviews_file=None)
        second = next(p for p in sp.load_catalog(config, include_first_party=False).packages
                      if p.name == "second-skill")
        with (skills / "reviews.yaml").open("a", encoding="utf-8") as handle:
            handle.write(sp.review_line(second) + "\n")
        await process.chat.chat(request("Say two.", 2, route_config(**B_RESPONSES)))
        await process.close()
        await chat_session.remove_session(str(CHANNEL))
        service._CHANNEL_TURN_LOCKS.clear()
        restarted = _process()
        await restarted.chat.chat(request("Say three.", 3, route_config(**B_RESPONSES)))
        return process

    process = asyncio.run(scenario())
    first, changed, restored = wire.responses()[:3]
    assert [first["model"], changed["model"]] == ["gpt-6-cyber", MODEL_B]  # the change rebuilt the Model
    assert len(process.models) == 2
    assert _offered(first) == ["first-skill"]
    assert _offered(changed) == ["first-skill"]   # the running chat keeps the snapshot it started with
    assert _offered(restored) == ["second-skill"]  # a restored chat verifies the folders again
