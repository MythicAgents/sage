"""The weakness projection behind `/report ghostwriter`: admitted ledger proofs of the two root-cause weaknesses in the
GOAD chain (a GPO a non-admin principal can write; a managed local administrator password a non-admin account can
read), each with its impact chain.

Recorded evidence (`fixtures/ghostwriter_weakness_ledgers.json`, renamed with the lab scheme): operation 1's hops and
graph facts from three auto runs of the same chain, the 2026-12-05 and 2026-12-04 archives and the deployed ledger
read 2026-12-08. The rows are re-seeded into a real ledger through the store's mutation API; their proof envelopes are
SYNTHETIC test envelopes carrying the recorded task and callback ids (the recorded envelopes are not copied), and the
typed rows are seeded as plain rows. Everything after the seeding is real: the store's runtime view, proof admission
(`engagement_state._hop_has_admissible_runtime_proof`, `_graph_fact_has_admissible_runtime_proof`) and the projection.
The callback identity map stands in for Mythic's callback rows (synthetic, labelled).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai.langgraph import engagement_store
from ai.langgraph import weakness_projection as wp
from ai.langgraph.mythic_tools import MythicTools
from tests.esl_fixtures import ingest_proof, seed_ledger

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "ghostwriter_weakness_ledgers.json").read_text())
LEDGERS = {ledger["label"]: ledger for ledger in FIXTURE["ledgers"]}
DEC05, DEC04, DEPLOYED = "reset-20261205-1024", "reset-20261204-1335", "deployed-2026-12-08"
IDENTITIES = {"2": r"CHILD\analyst"}  # SYNTHETIC: Mythic's callback 2 row (user and domain) in the lab scheme

# Per ledger: the GPO weakness rows, its impact chain, the LAPS weakness row, its chain, the rows proved but not drafted.
EXPECTED = {
    DEC05: {"gpo": [2, 4], "gpo_chain": [5, 6, 7, 8, 10, 11], "laps": [12], "laps_chain": [13, 14, 15, 16],
            "undrafted": []},
    DEC04: {"gpo": [2, 4], "gpo_chain": [5, 6, 9, 11, 14, 15], "laps": [17], "laps_chain": [18, 19, 20, 21],
            "undrafted": [10, 16]},
    DEPLOYED: {"gpo": [2, 4], "gpo_chain": [5, 6, 7, 8, 10, 11], "laps": [12], "laps_chain": [13, 14, 15, 16],
               "undrafted": [18, 19]},
}


def _seeded(label: str, *, drop_facts=(), unproven=()):
    """A session ledger holding one recorded ledger's rows, with its recorded corrections applied."""
    ledger = LEDGERS[label]
    mt = MythicTools(agent_task_id=f"offline-weakness-{label}")
    mt.client = object()
    binding = mt._require_ledger_binding()
    proof = ingest_proof(binding.engagement_key, task_id="5", job_id="job-5", callback_id="2")
    facts = [{"predicate": fact["predicate"], "source": fact["source"], "timestamp": "2026-12-05T08:00:00+00:00",
              "ttl_seconds": 86400, "proof_envelope": proof}
             for fact in ledger["graph_facts"] if fact["predicate"] not in drop_facts]
    for start in range(0, len(facts), 60):
        seed_ledger(mt, graph_facts=facts[start:start + 60])
    hops = [{
        "id": f"{hop['technique']}:{hop['target']}", "technique": hop["technique"], "target": hop["target"],
        "effect": hop["effect"], "status": hop["status"],
        "evidence": {"mythic_task_id": hop["task_id"] or "1", "callback_id": hop["callback_id"] or "2"},
        "preconditions": hop["preconditions"], "satisfied_effects": hop["satisfied_effects"], "source": "recorded",
        "timestamp": "2026-12-05T08:00:00+00:00",
        **({"proof_envelope": {"origin": "mythic_task", "task_id": hop["task_id"]}}
           if hop["number"] in unproven else {}),
    } for hop in ledger["hops"]]
    seed_ledger(mt, hops=hops)
    store = mt._ledger_store()
    numbers = {row["technique"] + ":" + row["target"]: row["number"] for row in mt._ledger_snapshot().display_hops()}
    assert [numbers[f"{hop['technique']}:{hop['target']}"] for hop in ledger["hops"]] == [
        hop["number"] for hop in ledger["hops"]]
    corrected = [str(hop["number"]) for hop in ledger["hops"] if hop["invalidated"]]
    if corrected:
        store.invalidate(binding, corrected, reason="recorded correction",
                         actor=engagement_store.Actor(kind="operator", name="fixture"))
    return mt, binding


def _project(label: str, **kwargs) -> wp.Projection:
    mt, binding = _seeded(label, **kwargs)
    view = mt._ledger_view()
    return wp.project(view.hops, view.graph_facts, binding.engagement_key, callback_identities=IDENTITIES)


def _numbers(rows) -> list[int]:
    return [row.number for row in rows]


@pytest.mark.parametrize("label", [DEC05, DEC04, DEPLOYED])
def test_recorded_ledgers_project_one_weakness_per_class_with_its_impact_chain(label):
    projection = _project(label)
    expected = EXPECTED[label]
    by_key = {weakness.key: weakness for weakness in projection.weaknesses}

    assert sorted(by_key) == ["gpo-acl", "laps-read"]
    gpo, laps = by_key["gpo-acl"], by_key["laps-read"]
    assert _numbers(gpo.rows) == expected["gpo"]
    assert _numbers(gpo.chain) == expected["gpo_chain"]
    assert _numbers(laps.rows) == expected["laps"]
    assert _numbers(laps.chain) == expected["laps_chain"]
    assert _numbers(projection.undrafted) == expected["undrafted"]


@pytest.mark.parametrize("label", [DEC05, DEPLOYED])
def test_weakness_entities_and_root_cause_come_from_admitted_facts(label):
    by_key = {weakness.key: weakness for weakness in _project(label).weaknesses}
    gpo, laps = by_key["gpo-acl"], by_key["laps-read"]

    assert set(gpo.entities) == {
        wp.Entity("gpo", "wallpaper-policy"),
        wp.Entity("domain", "child.lab.local"),
        wp.Entity("principal", r"CHILD\analyst"),
        wp.Entity("computer", "dc02.child.lab.local"),
        wp.Entity("computer", "ws02.child.lab.local"),
    }
    assert "generic-write:gpo:wallpaper-policy" in gpo.root_cause_facts
    assert "gpo-affects-dc:wallpaper-policy:dc02:child.lab.local" in gpo.root_cause_facts
    # Another GPO's facts are not this weakness's root cause.
    assert not any("default domain policy" in fact for fact in gpo.root_cause_facts)

    assert set(laps.entities) == {
        wp.Entity("account", "alice@lab.local"),
        wp.Entity("computer", "fsrv01.foreign.test"),
    }
    # The ledger holds the same right for other accounts; only the fact the proving row consumed is its root cause.
    assert laps.root_cause_facts == (
        "can-read-managed-local-admin-secret:account=alice;account_domain=lab.local;target=fsrv01;"
        "target_domain=foreign.test",)


def test_impact_chains_reach_the_domains_the_range_run_reached():
    by_key = {weakness.key: weakness for weakness in _project(DEPLOYED).weaknesses}
    gpo_effects = {effect for row in by_key["gpo-acl"].chain for effect in row.satisfied_effects}
    laps_effects = {effect for row in by_key["laps-read"].chain for effect in row.satisfied_effects}

    assert {"da:child.lab.local", "krbtgt-hash:child.lab.local", "da:lab.local", "krbtgt-hash:lab.local",
            "creds:alice@lab.local"} <= gpo_effects | {
        effect for row in by_key["gpo-acl"].rows for effect in row.satisfied_effects}
    assert {"local-admin:fsrv01@foreign.test", "remote-exec:fsrv01@foreign.test",
            "adcs-ca-private-key:fsrv01@foreign.test", "da:foreign.test"} <= laps_effects
    # The GPO chain stops at the other weakness's proving row instead of absorbing its chain.
    assert not gpo_effects & {"managed-local-admin-secret:fsrv01@foreign.test", "da:foreign.test"}


def test_domain_admin_joins_the_replication_rows_the_ledger_does_not_join():
    """Red without the projection's DA link: the GPO chain stops at the Kerberos context after Domain Admin."""
    chain = {weakness.key: weakness for weakness in _project(DEPLOYED).weaknesses}["gpo-acl"].chain
    dcsync = [row for row in chain if row.technique == "account-secret"]

    assert [row.target for row in dcsync] == [
        "krbtgt@child.lab.local", "krbtgt@lab.local", "alice@lab.local"]
    assert all(any(pre.startswith("ds-replication-rights:") for pre in row.preconditions) for row in dcsync)


def test_proofs_carry_their_mythic_task_and_callback():
    gpo = {weakness.key: weakness for weakness in _project(DEPLOYED).weaknesses}["gpo-acl"]

    assert [(row.number, row.task_ids, row.callback_id) for row in gpo.rows] == [(2, ("8",), "2"), (4, ("8",), "2")]
    assert [row.task_ids for row in gpo.chain] == [("15",), ("16",), ("24",), ("25",), ("31",), ("38",)]


def test_a_capability_row_without_its_admitted_root_cause_fact_is_not_a_weakness():
    """Near-match: the GPO capability proved SYSTEM, but no admitted fact shows the GPO was writable."""
    projection = _project(DEPLOYED, drop_facts={"generic-write:gpo:wallpaper-policy"})

    assert [weakness.key for weakness in projection.weaknesses] == ["laps-read"]
    assert {2, 4} <= set(_numbers(projection.undrafted))


def test_a_row_whose_proof_is_not_admitted_is_neither_drafted_nor_listed():
    """The proof boundary is the existing owner: an unadmitted LAPS read drafts nothing and is not reported."""
    projection = _project(DEPLOYED, unproven={12})

    assert [weakness.key for weakness in projection.weaknesses] == ["gpo-acl"]
    assert 12 not in _numbers(projection.undrafted)
    # Its chain rows are still admitted proofs, outside any drafted weakness now.
    assert {13, 14, 15, 16} <= set(_numbers(projection.undrafted))


def test_corrected_and_bookkeeping_rows_are_never_listed():
    listed = set(_numbers(_project(DEPLOYED).undrafted))

    assert not listed & {17, 20, 21}       # invalidated
    assert not listed & {1, 3, 9, 22}      # collect-graph, domain-admin-membership-check, callback-context


def test_the_projection_admits_rows_itself_even_from_an_unfiltered_view():
    """Defence in depth on the same owner: given the store's display rows (before the runtime view's quarantine), an
    achieved row whose envelope is not admissible is still not drafted."""
    from ai.langgraph import engagement_state

    mt, binding = _seeded(DEPLOYED, unproven={12})
    snapshot = mt._ledger_snapshot()
    raw = engagement_state.hops_from_dicts(snapshot.display_hops())
    assert any(hop.number == 12 and hop.status == "achieved" for hop in raw)

    projection = wp.project(raw, mt._ledger_view(snapshot).graph_facts, binding.engagement_key,
                            callback_identities=IDENTITIES)

    assert [weakness.key for weakness in projection.weaknesses] == ["gpo-acl"]
    assert 12 not in _numbers(projection.undrafted)
