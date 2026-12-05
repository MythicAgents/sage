"""Requested account DCSync targets and repeat verification in ordinary supervised chat.

Through the assembled native-chat consumer: the real handoff tool, catalog producer, brief admission, catalog
binding, approval card and MythicTools.execute_capability, with Mythic network I/O recorded instead of sent. The
scripted Supervisor proves wiring, not model choice; the model seam (the Supervisor selecting an offered candidate)
is the plan's live check. Ledger state is synthetic and labelled.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from langchain_core.messages import HumanMessage

from ai.langgraph import capabilities, catalog_binding
from tests.esl_fixtures import seed_ledger
from tests.test_engagement_wiring import _proof_hop
from tests.test_supervised_catalog_step_binding import (
    _call, _cards, _client, _isolated, _listed, _run, _select,
)


def _accounts(run) -> set[str]:
    """The dcsync-account candidate targets the Supervisor was shown on the first model call."""
    return {target for _ref, procedure, target, _callback in _listed(run.fake.inputs[0])
            if procedure == "dcsync-account"}


def _dcsync_account_brief(ref: str = "cand-0000000000000000", **fields) -> dict:
    return _call("transfer_to_Mythic_Operator", {
        "handoff_title": "dcsync requested accounts", "handoff_instruction": "requested accounts",
        "allowed_capabilities": ["dcsync-account"], "callback_display_id": 14, "targets": ["child.lab.local"],
        "expected_result": "Account credential material.", "candidate_ref": ref, **fields}, 1)


# --- (a) accounts the operator names, absent from the graph/objective, become candidates --------------------------

def test_named_bare_accounts_in_one_eligible_domain_are_offered(monkeypatch, tmp_path):
    mt, split = _isolated(monkeypatch, tmp_path / "op")
    seed_ledger(mt, graph_facts=[{"predicate": "ds-replication-rights:child.lab.local", "source": "fixture",
                                  "timestamp": "2026-11-14T13:00:00+00:00", "ttl_seconds": 86400}])
    prompt = "DCSync jon.snow and sansa.stark on callback 14."
    run = asyncio.run(_run(mt, split, [_select("dcsync-account", contains="jon.snow")], prompt=prompt))

    accounts = _accounts(run)
    assert any("account=jon.snow" in target for target in accounts), accounts
    assert any("account=sansa.stark" in target for target in accounts), accounts
    assert run.issued, "the selected candidate issued no Mythic task"


def test_proving_one_named_account_leaves_the_other_eligible(monkeypatch, tmp_path):
    mt, split = _isolated(monkeypatch, tmp_path / "op")
    seed_ledger(mt, graph_facts=[{"predicate": "ds-replication-rights:child.lab.local", "source": "fixture",
                                  "timestamp": "2026-11-14T13:00:00+00:00", "ttl_seconds": 86400}])
    # jon.snow already proved; the request names both. The satisfied-domain filter must not suppress sansa.stark.
    seed_ledger(mt, hops=[_proof_hop("creds:jon.snow@child.lab.local", "70", callback_id="14",
                                     technique="capability:dcsync-account", target="domain=child.lab.local;account=jon.snow")])
    prompt = "DCSync jon.snow and sansa.stark"
    run = asyncio.run(_run(mt, split, [_select("dcsync-account", contains="sansa.stark")], prompt=prompt))

    accounts = _accounts(run)
    assert any("account=sansa.stark" in target for target in accounts), accounts
    assert not any("account=jon.snow" in target for target in accounts), "a proved account is not re-offered"


# --- (b) ambiguous scope: a clarification, zero cards or tasks ----------------------------------------------------

def test_bare_names_in_more_than_one_eligible_domain_ask_to_qualify(monkeypatch, tmp_path):
    mt, split = _isolated(monkeypatch, tmp_path / "op")
    seed_ledger(mt, graph_facts=[{"predicate": f"ds-replication-rights:{domain}", "source": "fixture",
                                  "timestamp": "2026-11-14T13:00:00+00:00", "ttl_seconds": 86400}
                                 for domain in ("child.lab.local", "lab.local")])
    prompt = "DCSync alice and bob"
    run = asyncio.run(_run(mt, split, [_dcsync_account_brief()], prompt=prompt))

    assert not _accounts(run), "an ambiguous bare name is not offered as a candidate"
    assert run.issued == [] and run.all_cards == []
    [terminal] = run.terminals
    assert "more than one domain" in terminal["content"], terminal["content"]


# --- (c) an ordinary request for an already-proved effect ends Blocked citing the proof --------------------------

def test_ordinary_request_for_a_proved_account_cites_its_proof(monkeypatch, tmp_path):
    mt, split = _isolated(monkeypatch, tmp_path / "op")
    seed_ledger(mt, graph_facts=[{"predicate": "ds-replication-rights:child.lab.local", "source": "fixture",
                                  "timestamp": "2026-11-14T13:00:00+00:00", "ttl_seconds": 86400}])
    seed_ledger(mt, hops=[_proof_hop("creds:administrator@child.lab.local", "88", callback_id="14",
                                     technique="capability:dcsync-account", target="domain=child.lab.local;account=administrator")])
    prompt = "DCSync administrator"
    run = asyncio.run(_run(mt, split, [_dcsync_account_brief()], prompt=prompt))

    assert run.issued == [] and run.all_cards == []
    [terminal] = run.terminals
    assert "creds:administrator@child.lab.local is already proved" in terminal["content"], terminal["content"]
    assert "task 88" in terminal["content"], terminal["content"]


# --- (d) an explicit re-verify re-offers the proved account and issues a task ------------------------------------

def test_reverify_offers_the_proved_account_and_issues_a_task(monkeypatch, tmp_path):
    mt, split = _isolated(monkeypatch, tmp_path / "op")
    seed_ledger(mt, graph_facts=[{"predicate": "ds-replication-rights:child.lab.local", "source": "fixture",
                                  "timestamp": "2026-11-14T13:00:00+00:00", "ttl_seconds": 86400}])
    seed_ledger(mt, hops=[_proof_hop("creds:administrator@child.lab.local", "88", callback_id="14",
                                     technique="capability:dcsync-account", target="domain=child.lab.local;account=administrator")])
    prompt = "Re-verify administrator with DCSync"
    run = asyncio.run(_run(mt, split, [_select("dcsync-account", contains="administrator")], prompt=prompt))

    accounts = _accounts(run)
    assert any("account=administrator" in target for target in accounts), accounts
    assert run.issued, "the re-verify issued no fresh Mythic task"


# --- (e) change 3: the refresh bit is pinned; a card may not add or drop it --------------------------------------

def _candidate(refresh: bool) -> catalog_binding.Candidate:
    inputs = {"callback_id": "14"}
    if refresh:
        inputs["force_refresh"] = True
    return catalog_binding.Candidate(
        ref="cand-x", procedure="dcsync-account", target="domain=child.lab.local;account=administrator",
        callback="14", effects=("creds:administrator@child.lab.local",),
        action={"name": "dcsync-account", "target": "domain=child.lab.local;account=administrator",
                "intent": {"capability": "dcsync-account"}},
        inputs=inputs)


@pytest.mark.parametrize("candidate_refresh, call_refresh, ok", [
    (True, True, True), (False, False, True), (True, False, False), (False, True, False)])
def test_call_matches_pins_the_refresh_bit(candidate_refresh, call_refresh, ok):
    candidate = _candidate(candidate_refresh)
    inputs = {"callback_id": "14"}
    if call_refresh:
        inputs["force_refresh"] = True
    args = {"action": dict(candidate.action), "inputs": inputs}
    error = catalog_binding.call_matches(args, candidate)
    assert (error == "") is ok, error


# --- (f) an operator-named domain stays paired with its account; an ineligible one is refused before the model ----
#
# Each case is one isolated native turn: a fresh ledger with SYNTHETIC eligibility facts, no network, a neutral
# scripted reply and no approval decision. `rec-admin-for` is the recorded operator text (anonymized in
# tests/fixtures/model_input_boundaries/requested_account_requests.json); `foreign.test` and every ledger state are
# synthetic. A code-owned terminal before the first model call is valid; then no catalog was shown to the model.

NOW = "2026-11-14T13:00:00+00:00"
RECORDED = "DCSync the Administrator account for child.lab.local"
MISMATCH = {"for": "DCSync the Administrator account for foreign.test",
            "in": "DCSync the Administrator account in foreign.test"}
NEUTRAL: list = []   # the driver's fallback reply, "Final answer.": no clarification, no delegation
_GENERIC_NO_DOMAIN = "No domain with proven replication or admin rights is established"


def _replication(mt, *domains: str) -> None:
    seed_ledger(mt, graph_facts=[{"predicate": f"ds-replication-rights:{domain}", "source": "fixture",
                                  "timestamp": NOW, "ttl_seconds": 86400} for domain in domains])


def _independent_target(mt) -> None:
    """SYNTHETIC: graph evidence that independently names administrator@child.lab.local as a credential target."""
    seed_ledger(mt, graph_facts=[{"predicate": "credential-target:administrator@child.lab.local", "source": "fixture",
                                  "timestamp": NOW, "ttl_seconds": 86400}])


def _proved_administrator(mt) -> None:
    """SYNTHETIC: creds:administrator@child.lab.local already proved by Mythic task 88."""
    seed_ledger(mt, hops=[_proof_hop("creds:administrator@child.lab.local", "88", callback_id="14",
                                     technique="capability:dcsync-account",
                                     target="domain=child.lab.local;account=administrator")])


def _admin_offers(run) -> set[str]:
    """The administrator DCSync offers in the catalog the Supervisor saw first; empty when no model call was made."""
    if not run.fake.inputs:
        return set()
    return {target for target in _accounts(run) if "account=administrator" in target}


def _delivered(run, prompt: str) -> bool:
    """Gate: the request reached the native entry point as this request's operator input, in the ordinary
    supervised lane whose catalog consumes requested accounts."""
    lane = str(getattr(getattr(run.model._request_contract, "lane", None), "value", "") or "")
    return lane == "supervised_workflow" and any(
        isinstance(message, HumanMessage) and message.content == prompt
        and message.additional_kwargs.get("_operator_input") is True
        for message in run.model.state.get("supervisor_messages", []))


def _parse(prompt: str, *eligible: str):
    return capabilities.requested_dcsync_accounts(prompt, eligible_domains=eligible)


def _assert_refused(run, prompt: str) -> str:
    """The rejected request's pass rule: no substitute offered, no card, no task, one terminal naming the domain."""
    assert _delivered(run, prompt), "gate: the rejected request did not reach the ordinary supervised entry point"
    assert _admin_offers(run) == set(), f"a substitute was offered: {_admin_offers(run)}"
    assert run.all_cards == [] and run.issued == [], (run.all_cards, run.issued)
    [terminal] = run.terminals
    content = str(terminal.get("content") or "")
    assert "foreign.test" in content, content
    assert re.search(r"replication|qualif", content, re.IGNORECASE), content
    assert _GENERIC_NO_DOMAIN not in content, content
    return content


def test_recorded_request_offers_its_named_account_control(monkeypatch, tmp_path):
    """Readiness control: only the named domain eligible; one parser pair and one matching catalog offer."""
    mt, split = _isolated(monkeypatch, tmp_path / "op")
    _replication(mt, "child.lab.local")
    run = asyncio.run(_run(mt, split, NEUTRAL, decision=None, prompt=RECORDED))

    assert {(d, a) for d, a in _parse(RECORDED, "child.lab.local").accounts} == {("child.lab.local", "administrator")}
    assert _delivered(run, RECORDED)
    assert _admin_offers(run) == {"domain=child.lab.local;account=administrator"}, _accounts(run)
    assert run.all_cards == [] and run.issued == []


@pytest.mark.parametrize("qualifier", sorted(MISMATCH))
def test_an_ineligible_named_domain_is_refused_without_a_substitute(monkeypatch, tmp_path, qualifier):
    mt, split = _isolated(monkeypatch, tmp_path / "op")
    _replication(mt, "child.lab.local")
    prompt = MISMATCH[qualifier]
    run = asyncio.run(_run(mt, split, NEUTRAL, decision=None, prompt=prompt))

    parsed = _parse(prompt, "child.lab.local")
    assert parsed.accounts == frozenset(), parsed
    assert getattr(parsed, "rejected", None) == frozenset({("foreign.test", "administrator")}), parsed
    _assert_refused(run, prompt)


def test_an_independent_target_for_the_same_account_is_not_offered_on_the_rejected_turn(monkeypatch, tmp_path):
    # Control, a companion turn without the account request: the independent entry is in the catalog.
    mt, split = _isolated(monkeypatch, tmp_path / "control")
    _replication(mt, "child.lab.local")
    _independent_target(mt)
    control = asyncio.run(_run(mt, split, NEUTRAL, decision=None, prompt="What can the current evidence support?"))
    assert _admin_offers(control) == {"domain=child.lab.local;account=administrator"}, \
        "gate: the independent credential target is not in the catalog"

    mt, split = _isolated(monkeypatch, tmp_path / "op")
    _replication(mt, "child.lab.local")
    _independent_target(mt)
    prompt = MISMATCH["for"]
    run = asyncio.run(_run(mt, split, NEUTRAL, decision=None, prompt=prompt))
    _assert_refused(run, prompt)


@pytest.mark.parametrize("closing", ["neutral", "unbindable"])
def test_a_proof_in_another_domain_does_not_answer_the_rejected_request(monkeypatch, tmp_path, closing):
    script = NEUTRAL if closing == "neutral" else [_dcsync_account_brief()]
    # Control: the request for the proved pair is answered with that proof.
    mt, split = _isolated(monkeypatch, tmp_path / "control")
    _replication(mt, "child.lab.local")
    _proved_administrator(mt)
    control = asyncio.run(_run(mt, split, [_dcsync_account_brief()], decision=None, prompt=RECORDED))
    [terminal] = control.terminals
    assert "creds:administrator@child.lab.local is already proved" in terminal["content"], \
        "gate: the prior proof is not cited for its own domain"

    mt, split = _isolated(monkeypatch, tmp_path / "op")
    _replication(mt, "child.lab.local")
    _proved_administrator(mt)
    prompt = MISMATCH["for"]
    run = asyncio.run(_run(mt, split, script, decision=None, prompt=prompt))
    content = _assert_refused(run, prompt)
    assert "creds:administrator@child.lab.local" not in content and "task 88" not in content, content


def test_two_eligible_domains_offer_only_the_explicitly_requested_pair(monkeypatch, tmp_path):
    mt, split = _isolated(monkeypatch, tmp_path / "op")
    _replication(mt, "child.lab.local", "lab.local")
    run = asyncio.run(_run(mt, split, NEUTRAL, decision=None, prompt=RECORDED))

    parsed = _parse(RECORDED, "child.lab.local", "lab.local")
    assert {(d, a) for d, a in parsed.accounts} == {("child.lab.local", "administrator")} and parsed.note == "", parsed
    assert _delivered(run, RECORDED)
    assert _admin_offers(run) == {"domain=child.lab.local;account=administrator"}, _accounts(run)
    assert run.all_cards == [] and run.issued == []
