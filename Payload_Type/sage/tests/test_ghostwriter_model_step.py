"""The one model step of `/report ghostwriter`: per proven weakness, pick the findings-library entry from Sage's
candidates (or none), and write the finding text only when none matched.

Producer: the channel's live model, one tool-free JSON response. Consumer: `ghostwriter_drafts.admit_model_response`,
the code admission. Inputs come from the real projection of the recorded deployed ledger
(`fixtures/ghostwriter_weakness_ledgers.json`, see `test_weakness_projection`). The library candidates and every model
response in the tests above the battery rows are SYNTHETIC, labelled; they prove the admission's wiring and rules, not
the model's choice. The battery rows (`fixtures/model_input_boundaries/ghostwriter_library_picks.json`) replay the live
model's recorded answer, and labelled mutations of it, through the same admission.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from sage_chat import ghostwriter_drafts as gd
from tests.test_secret_redaction import FIXTURE as OUTPUTS
from tests.test_weakness_projection import DEPLOYED, _project

KNOWN = tuple(entry["credential_text"] for entry in OUTPUTS["credential_store"])
PLAINTEXT = next(entry["credential_text"] for entry in OUTPUTS["credential_store"] if entry["type"] == "plaintext")

# SYNTHETIC library candidates, shaped like Ghostwriter's `finding` rows.
GPO_CANDIDATES = (gd.Candidate(11, "Overly Permissive GPO ACL", "Network", "High", ("ad", "gpo")),
                  gd.Candidate(14, "Weak Group Policy Delegation", "Network", "Medium", ()))
LAPS_CANDIDATES = (gd.Candidate(21, "LAPS Password Readable by Non-Administrators", "Network", "High", ("laps",)),)
TEXT = {"description": "The GPO grants write access to a non-administrative principal.",
        "impact": "An attacker can run code as SYSTEM on every computer the GPO applies to.",
        "mitigation": "Remove write permissions for non-administrative principals.",
        "replication_steps": "Review the GPO's delegation in Group Policy Management."}


@pytest.fixture
def weaknesses() -> tuple[gd.ModelWeakness, ...]:
    projection = _project(DEPLOYED)
    candidates = {"gpo-acl": GPO_CANDIDATES, "laps-read": LAPS_CANDIDATES}
    return gd.model_weaknesses(projection.weaknesses, candidates)


def _respond(items, *, fence: bool = False) -> AIMessage:
    body = json.dumps({"weaknesses": items})
    return AIMessage(content=f"```json\n{body}\n```" if fence else body)


def _alias(weaknesses, key: str) -> str:
    return next(weakness.alias for weakness in weaknesses if weakness.key == key)


# --- what the model sees ------------------------------------------------------------------------------------------

def test_the_model_sees_aliases_entities_facts_and_candidates_never_output_or_secrets(weaknesses):
    system, user = gd.model_messages(weaknesses)
    payload = json.loads(user.content)

    assert [item["weakness"] for item in payload["weaknesses"]] == ["W1", "W2"]
    gpo = payload["weaknesses"][0]
    assert gpo["class"] == "GPO writable by a non-admin principal"
    assert {"kind": "gpo", "name": "wallpaper-policy"} in gpo["entities"]
    assert "generic-write:gpo:wallpaper-policy" in gpo["root_cause_facts"]
    assert "da:lab.local" in gpo["impact_effects"]
    assert [candidate["id"] for candidate in gpo["library_candidates"]] == [11, 14]
    assert "none" in system.content.casefold() and "no tools" in system.content.casefold()
    # Nothing task-shaped or secret reaches the model: no task ids, no output, no store value.
    text = system.content + user.content
    assert not any(value.casefold() in text.casefold() for value in KNOWN)
    assert "task" not in user.content.casefold()


def test_at_most_forty_candidates_per_weakness_sorted_by_id(weaknesses):
    many = tuple(gd.Candidate(number, f"Finding {number}", "Network", "Low", ()) for number in range(100, 40, -1))
    limited = gd.model_weaknesses(_project(DEPLOYED).weaknesses, {"gpo-acl": many, "laps-read": ()})
    gpo = next(weakness for weakness in limited if weakness.key == "gpo-acl")

    assert [candidate.id for candidate in gpo.candidates] == list(range(41, 81))


# --- accepted forms -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("fence", [False, True])
def test_a_pick_and_a_written_finding_are_both_admitted(weaknesses, fence):
    gpo, laps = _alias(weaknesses, "gpo-acl"), _alias(weaknesses, "laps-read")
    result = gd.admit_model_response(
        _respond([{"weakness": gpo, "library_id": "11", "text": None},
                  {"weakness": laps, "library_id": None, "text": TEXT}], fence=fence),
        weaknesses, known_values=KNOWN)

    assert result.rejected == {}
    assert result.decisions[gpo] == gd.Decision(gpo, "gpo-acl", 11, None)
    assert result.decisions[laps].library_id is None
    assert result.decisions[laps].text == gd.DraftText(**TEXT)


def test_text_beside_a_library_pick_is_ignored(weaknesses):
    gpo = _alias(weaknesses, "gpo-acl")
    result = gd.admit_model_response(_respond([{"weakness": gpo, "library_id": 14, "text": TEXT}]),
                                     weaknesses, known_values=KNOWN)

    assert result.decisions[gpo] == gd.Decision(gpo, "gpo-acl", 14, None)


# --- rejected near-matches: each item inert on its own -------------------------------------------------------------

@pytest.mark.parametrize("item,reason", [
    ({"library_id": 21, "text": None}, "not a candidate"),            # LAPS's candidate offered for the GPO weakness
    ({"library_id": 999, "text": None}, "not a candidate"),
    ({"library_id": True, "text": None}, "must be an integer"),
    ({"library_id": 11.0, "text": None}, "must be an integer"),
    ({"library_id": None, "text": None}, "text"),
    ({"library_id": None}, "text"),
    ({"library_id": None, "text": {**TEXT, "impact": ""}}, "text"),
    ({"library_id": None, "text": {**TEXT, "impact": "x" * 5000}}, "text"),
    ({"library_id": None, "text": {k: v for k, v in TEXT.items() if k != "mitigation"}}, "text"),
    ({"library_id": None, "text": {**TEXT, "impact": f"The password {PLAINTEXT} was reused."}}, "screen"),
    ({"library_id": None, "text": {**TEXT, "description": "NTLM: 0123456789abcdef0123456789abcdef"}}, "screen"),
])
def test_an_invalid_item_is_inert_and_the_other_weakness_still_admitted(weaknesses, item, reason):
    gpo, laps = _alias(weaknesses, "gpo-acl"), _alias(weaknesses, "laps-read")
    result = gd.admit_model_response(
        _respond([{"weakness": gpo, **item}, {"weakness": laps, "library_id": 21, "text": None}]),
        weaknesses, known_values=KNOWN)

    assert gpo not in result.decisions and reason in result.rejected[gpo]
    assert result.decisions[laps] == gd.Decision(laps, "laps-read", 21, None)
    assert PLAINTEXT not in result.rejected[gpo]  # a reason never echoes the value


def test_unknown_duplicate_and_omitted_aliases(weaknesses):
    gpo, laps = _alias(weaknesses, "gpo-acl"), _alias(weaknesses, "laps-read")
    result = gd.admit_model_response(
        _respond([{"weakness": gpo, "library_id": 11, "text": None},
                  {"weakness": gpo, "library_id": 14, "text": None},
                  {"weakness": "W9", "library_id": 11, "text": None}]),
        weaknesses, known_values=KNOWN)

    assert result.decisions == {}
    assert "twice" in result.rejected[gpo]
    assert "omitted" in result.rejected[laps]
    assert "W9" not in result.rejected and result.unknown_aliases == ("W9",)


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"weaknesses": {}}', '{"other": []}',
                                     '```python\n{"weaknesses": []}\n```'])
def test_a_response_without_the_schema_admits_nothing(weaknesses, content):
    result = gd.admit_model_response(AIMessage(content=content), weaknesses, known_values=KNOWN)

    assert result.decisions == {}
    assert set(result.rejected) == {weakness.alias for weakness in weaknesses}


def test_a_weakness_with_no_candidates_may_only_be_written(weaknesses):
    no_candidates = gd.model_weaknesses(_project(DEPLOYED).weaknesses, {"gpo-acl": GPO_CANDIDATES, "laps-read": ()})
    laps = _alias(no_candidates, "laps-read")
    picked = gd.admit_model_response(_respond([{"weakness": laps, "library_id": 21, "text": None}]), no_candidates,
                                     known_values=KNOWN)
    written = gd.admit_model_response(_respond([{"weakness": laps, "library_id": None, "text": TEXT}]),
                                      no_candidates, known_values=KNOWN)

    assert "not a candidate" in picked.rejected[laps]
    assert written.decisions[laps].text == gd.DraftText(**TEXT)


# --- battery rows: the live model's recorded answer, replayed through the real admission -----------------------------

LIBRARY_PICKS = json.loads((Path(__file__).resolve().parent / "fixtures" / "model_input_boundaries"
                            / "ghostwriter_library_picks.json").read_text(encoding="utf-8"))


def _recorded_view() -> tuple[gd.ModelWeakness, ...]:
    """The model's view rebuilt from the recorded input; keys come from the projection's class table by label."""
    from ai.langgraph.weakness_projection import CLASSES

    key_by_label = {item.label: item.key for item in CLASSES}
    return tuple(gd.ModelWeakness(
        alias=item["weakness"], key=key_by_label[item["class"]], label=item["class"],
        entities=tuple((entity["kind"], entity["name"]) for entity in item["entities"]),
        root_cause_facts=tuple(item["root_cause_facts"]), impact_effects=tuple(item["impact_effects"]),
        candidates=tuple(gd.Candidate(c["id"], c["title"], c["type"], c["severity"], tuple(c["tags"]))
                         for c in item["library_candidates"]))
        for item in json.loads(LIBRARY_PICKS["input"])["weaknesses"])


def test_the_recorded_input_is_what_the_model_step_sends_for_that_view():
    view = _recorded_view()
    assert gd.model_messages(view)[1].content == LIBRARY_PICKS["input"]
    assert [(item.alias, item.key) for item in view] == [("W1", "gpo-acl"), ("W2", "laps-read")]


@pytest.mark.parametrize("row", LIBRARY_PICKS["rows"], ids=lambda row: row["id"])
def test_battery_row_through_the_admission(row):
    result = gd.admit_model_response(AIMessage(content=row["response"]), _recorded_view())
    expected = row["expected"]

    assert {alias: decision.library_id for alias, decision in result.decisions.items()} == expected["decided"]
    assert all(decision.text is None for decision in result.decisions.values())
    assert sorted(result.rejected) == expected["rejected"]
    assert list(result.unknown_aliases) == expected["unknown"]


def test_the_recorded_answer_picks_each_class_from_the_operators_accepted_entries():
    result = gd.admit_model_response(AIMessage(content=LIBRARY_PICKS["rows"][0]["response"]), _recorded_view())
    accepted = LIBRARY_PICKS["operator_inputs"]["accepted_library_entries"]
    assert LIBRARY_PICKS["rows"][0]["source"] == "recorded"
    assert {decision.key: decision.library_id for decision in result.decisions.values()} == {
        key: ids[0] for key, ids in accepted.items()}
