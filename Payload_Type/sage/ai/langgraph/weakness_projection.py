"""Project admitted ledger proofs onto the root-cause weaknesses a report finding describes.

A report finding is the underlying weakness, never the attack step: Sage abusing a GPO is evidence of "GPO writable
by a non-admin principal". This module reads one runtime view of the operation ledger and returns, per weakness
class, the admitted rows that prove it, the entities involved, the admitted facts that show the root cause, and the
impact chain: the later admitted rows that consumed what the weakness gave, up to the other weakness.

The class table holds the two root causes of the GOAD chain only. Every other admitted proof is returned as
``undrafted`` so the caller can name it; classifying other proofs is separate work. Admission is the ledger's own
(``engagement_state._hop_has_admissible_runtime_proof`` and ``_graph_fact_has_admissible_runtime_proof``); this module
adds no proof rule. Pure: no I/O, no model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

try:
    from . import effect_rules
    from . import engagement_state as es
except ImportError:  # pragma: no cover - flat import for tests on sys.path
    import effect_rules  # type: ignore
    import engagement_state as es  # type: ignore

# Bookkeeping techniques record what Sage looked at or derived. They are never weaknesses and are not listed as
# undrafted proofs, though a chain may pass through one.
BOOKKEEPING_TECHNIQUES = frozenset({"collect-graph", "derived-rule", "callback-context", "domain-admin-membership-check"})

_REPLICATION_PREFIX = "ds-replication-rights:"


@dataclass(frozen=True)
class Entity:
    kind: str  # gpo | domain | principal | computer | account
    name: str


@dataclass(frozen=True)
class ProofRow:
    """One admitted ledger row, as the report cites it."""

    number: int
    technique: str
    target: str
    effect: str
    preconditions: tuple[str, ...]
    satisfied_effects: tuple[str, ...]
    task_ids: tuple[str, ...]
    callback_id: str


@dataclass(frozen=True)
class Weakness:
    key: str
    label: str
    rows: tuple[ProofRow, ...]
    entities: tuple[Entity, ...]
    root_cause_facts: tuple[str, ...]
    chain: tuple[ProofRow, ...]


@dataclass(frozen=True)
class Projection:
    weaknesses: tuple[Weakness, ...]
    undrafted: tuple[ProofRow, ...]


@dataclass(frozen=True)
class _Class:
    key: str
    label: str
    techniques: frozenset[str]
    root_prefix: str
    entities: Callable[[str, set[str], ProofRow, Mapping[str, str]], tuple[list[Entity], list[str]]]


def _gpo_entities(root: str, facts: set[str], row: ProofRow, identities: Mapping[str, str]):
    gpo = root[len("generic-write:gpo:"):]
    entities = [Entity("gpo", gpo)]
    cause = [root]
    for fact in sorted(facts):
        parts = fact.split(":")
        if parts[0] == "gpo-domain" and len(parts) == 3 and parts[1] == gpo:
            entities.append(Entity("domain", parts[2]))
            cause.append(fact)
        elif parts[0] in {"gpo-affects-computer", "gpo-affects-dc"} and len(parts) == 4 and parts[1] == gpo:
            entities.append(Entity("computer", f"{parts[2]}.{parts[3]}"))
            cause.append(fact)
    principal = identities.get(row.callback_id, "")
    if principal:
        entities.append(Entity("principal", principal))
    return list(dict.fromkeys(entities)), cause  # a DC is named by both affects facts


def _laps_entities(root: str, facts: set[str], row: ProofRow, identities: Mapping[str, str]):
    fields = dict(part.partition("=")[::2] for part in root.split(":", 1)[1].split(";"))
    entities = []
    if fields.get("account"):
        entities.append(Entity("account", f"{fields['account']}@{fields.get('account_domain', '')}".rstrip("@")))
    if fields.get("target"):
        target = fields["target"]
        domain = fields.get("target_domain", "")
        entities.append(Entity("computer", f"{target}.{domain}" if domain else target))
    return entities, [root]


CLASSES: tuple[_Class, ...] = (
    _Class("gpo-acl", "GPO writable by a non-admin principal",
           frozenset({"capability:gpo-controlled-system-exec", "gpo-abuse"}), "generic-write:gpo:", _gpo_entities),
    _Class("laps-read", "LAPS password readable by a non-admin account",
           frozenset({"capability:read-managed-local-admin-secret"}), "can-read-managed-local-admin-secret:",
           _laps_entities),
)


def _norm(value: Any) -> str:
    return es._normalize_predicate(value)


def _proof_row(hop: Any) -> ProofRow:
    proof = es._hop_proof_dict(hop)
    evidence = hop.evidence if isinstance(getattr(hop, "evidence", None), dict) else {}
    tasks: list[str] = []
    for value in [proof.get("task_id"), evidence.get("mythic_task_id")] + [
            contribution.get("task_id") for contribution in (getattr(hop, "contributions", None) or [])
            if isinstance(contribution, dict)]:
        text = str(value or "").strip()
        if text and text not in tasks:
            tasks.append(text)
    callback = str(proof.get("callback_id") or evidence.get("callback_id") or "").strip()
    return ProofRow(
        number=int(getattr(hop, "number", 0) or 0),
        technique=str(hop.technique), target=str(hop.target), effect=str(hop.effect),
        preconditions=tuple(_norm(p) for p in (hop.preconditions or []) if _norm(p)),
        satisfied_effects=tuple(_norm(e) for e in (hop.satisfied_effects or []) if _norm(e)),
        task_ids=tuple(tasks), callback_id=callback,
    )


def _admitted_hop(hop: Any, engagement_id: str) -> bool:
    if str(getattr(hop, "status", "")).strip().casefold() != "achieved":
        return False
    if es.row_corrected(hop) or es._is_derived_hop(hop) or str(hop.technique).casefold() == "derived-rule":
        return False
    return es._hop_has_admissible_runtime_proof(hop, engagement_id)


def _domain_admin_domain(effect: str) -> str:
    """The domain a Domain or Enterprise Admin effect names, parsed with the runtime rule's own prefixes."""
    for prefix in effect_rules._DA_EFFECT_PREFIXES:
        if effect.startswith(prefix):
            return effect[len(prefix):].strip()
    return ""


def _consumes(precondition: str, effect: str) -> bool:
    """Whether a later row's precondition was met by an earlier row's effect.

    Besides exact equality there is one projection-only link: Domain Admin in a domain meets that domain's replication
    rights, because Domain Admins hold them by Active Directory's default design. The runtime rule
    (``effect_rules.RULE_DA_REPLICATION``) asks whether Sage can use the right now and needs a live context; here both
    rows are already admitted proofs, so the later row's own proof shows the right was usable when it ran.
    """
    if precondition == effect:
        return True
    if precondition.startswith(_REPLICATION_PREFIX):
        domain = _domain_admin_domain(effect)
        return bool(domain) and es._domains_equivalent(domain, precondition[len(_REPLICATION_PREFIX):])
    return False


def _chain(start: Iterable[ProofRow], candidates: list[ProofRow], stop: set[int]) -> list[ProofRow]:
    members = {row.number: row for row in start}
    effects = {effect for row in members.values() for effect in row.satisfied_effects}
    added: dict[int, ProofRow] = {}
    changed = True
    while changed:
        changed = False
        for row in candidates:
            if row.number in members or row.number in added or row.number in stop:
                continue
            if any(_consumes(pre, effect) for pre in row.preconditions for effect in effects):
                added[row.number] = row
                effects.update(row.satisfied_effects)
                changed = True
    return sorted(added.values(), key=lambda row: row.number)


def proof_callback_ids(hops: Iterable[Any]) -> set[str]:
    """The callbacks the rows' proofs name, so the caller can read their identities before projecting."""
    return {row.callback_id for row in (_proof_row(hop) for hop in hops) if row.callback_id}


def project(
    hops: Iterable[Any],
    graph_facts: Iterable[Any],
    engagement_id: str,
    *,
    callback_identities: Mapping[str, str] | None = None,
) -> Projection:
    """The weaknesses and impact chains the admitted rows of one ledger view prove."""
    identities = {str(key): str(value) for key, value in (callback_identities or {}).items()}
    admitted = sorted((_proof_row(hop) for hop in hops if _admitted_hop(hop, engagement_id)),
                      key=lambda row: row.number)
    facts = {_norm(fact.predicate) for fact in graph_facts
             if not es.row_corrected(fact) and es._graph_fact_has_admissible_runtime_proof(fact, engagement_id)}

    found: list[tuple[_Class, list[ProofRow], list[Entity], list[str]]] = []
    for weakness_class in CLASSES:
        rows, entities, cause = [], [], []
        for row in admitted:
            if row.technique.casefold() not in weakness_class.techniques:
                continue
            roots = [pre for pre in row.preconditions if pre.startswith(weakness_class.root_prefix) and pre in facts]
            if not roots:
                continue
            rows.append(row)
            for root in roots:
                more_entities, more_cause = weakness_class.entities(root, facts, row, identities)
                entities += [entity for entity in more_entities if entity not in entities]
                cause += [fact for fact in more_cause if fact not in cause]
        if rows:
            found.append((weakness_class, rows, entities, cause))

    weakness_rows = {row.number for _, rows, _, _ in found for row in rows}
    weaknesses = []
    for weakness_class, rows, entities, cause in found:
        own = {row.number for row in rows}
        chain = _chain(rows, admitted, stop=weakness_rows - own)
        weaknesses.append(Weakness(weakness_class.key, weakness_class.label, tuple(rows), tuple(entities),
                                   tuple(cause), tuple(chain)))

    covered = weakness_rows | {row.number for weakness in weaknesses for row in weakness.chain}
    undrafted = tuple(row for row in admitted
                      if row.number not in covered and row.technique.casefold() not in BOOKKEEPING_TECHNIQUES)
    return Projection(tuple(weaknesses), undrafted)
