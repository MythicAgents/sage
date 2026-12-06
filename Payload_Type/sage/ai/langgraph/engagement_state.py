"""Pure engagement-state model: observed footholds/hops/graph facts, verify-on-record effect
verification, and observed-state phase classification. The STRIPS planner-as-gate (the reactive
precondition gate plus forward-planner hop enumeration) was retired in the engagement-gate retirement;
what remains derives state and verdicts from achieved effects and live signals, never from closed-world
precondition planning.
"""

from dataclasses import dataclass, field
from typing import Any
import re


@dataclass
class Foothold:
    callback_id: str
    agent: str
    host: str
    forest: str
    identity: str
    integrity: str
    alive: bool
    source: str
    timestamp: str
    # The domain as the agent reported it (often a NetBIOS name such as ``north``), kept when ``forest`` holds the
    # FQDN learned for it. Collection keys recorded before that FQDN was learned used this form.
    reported_domain: str = ""


@dataclass
class Hop:
    id: str
    technique: str
    target: str
    effect: str
    status: str
    evidence: dict
    preconditions: list[str]
    satisfied_effects: list[str]
    source: str
    timestamp: str
    proof_envelope: dict = field(default_factory=dict)
    # Why a ``pending`` row is not achieved: ``awaiting_effect`` (a setup waiting for its effect, such as a GPO
    # write waiting for SYSTEM execution) or ``proof_missing`` (an achievement that failed proof admission).
    pending_reason: str = ""
    # Store metadata (engagement_store): the permanent display number, internal row id, current row revision
    # and the row's correction state. Writers never set these; they round-trip so no path renumbers a row.
    number: int = 0
    row_id: int = 0
    revision: int = 0
    corrections: dict = field(default_factory=dict)
    # A row keyed by a typed effect (task_evidence.canonical_effect) instead of its writer's technique/target. Its
    # status and effects derive from ``contributions``: one per Mythic task, each holding every writer's observation.
    canonical_effect: str = ""
    contributions: list = field(default_factory=list)


@dataclass
class GraphFact:
    predicate: str
    source: str
    timestamp: str
    ttl_seconds: int
    proof_envelope: dict = field(default_factory=dict)
    row_id: int = 0
    revision: int = 0
    corrections: dict = field(default_factory=dict)


def row_corrected(row: Any) -> bool:
    """Whether a hop or graph fact carries an effective operator retraction or "no longer holds" marker.

    Part of the one runtime-eligibility rule: proof admission, no effective correction, no applicable expiry.
    """
    corrections = getattr(row, "corrections", None)
    if not isinstance(corrections, dict):
        return False
    if corrections.get("retracted"):
        return True
    marker = corrections.get("no_longer_holds")
    return isinstance(marker, dict) and bool(marker.get("effective"))


@dataclass
class EngagementState:
    objective: str
    footholds: list[Foothold] = field(default_factory=list)
    hops: list[Hop] = field(default_factory=list)
    graph_facts: list[GraphFact] = field(default_factory=list)
    # Effect-prefixes the caller actively READ-PROBED this gate call (e.g. {"creds","krbtgt-hash"} when the
    # credential store was read). Lets the gate distinguish "durable hop's artifact is genuinely GONE
    # (probed, absent → re-run legit)" from "no probe available → trust the ledger, do NOT re-run".
    probed_effect_prefixes: set[str] = field(default_factory=set)
    engagement_id: str = ""
    runtime_scope: bool = False
    # Exact account contexts proven in this MythicTools process. Durable account-context
    # effects survive restart, but these runtime keys deliberately do not.
    current_account_contexts: frozenset[tuple[str, str, str]] = field(default_factory=frozenset)
    # Rows that are history but not current proof (retracted, no longer holding, expired). Renderers show them;
    # nothing else reads them.
    corrected_hops: list[Hop] = field(default_factory=list)
    # Capability attempts in the current request that did not achieve their effect (request_attempts.Attempt).
    # Runtime retry and recovery decisions read only this, never ESL row status. Like the account contexts
    # above, it belongs to the MythicTools session and is never persisted with the ledger.
    request_attempts: tuple = ()

    def achieved_effects(self) -> set[str]:
        """Return normalized effects from achieved hops.

        A persisted derived-rule row is excluded: it is a durable ledger record of an inference, not an independent
        premise. The runtime implication calculation below re-derives its effect from the current premises, so a
        derived row can never keep crediting an effect after its premises stop holding.
        """
        effects: set[str] = set()
        for hop in self.hops:
            if _text(getattr(hop, "status", "")).casefold() != "achieved":
                continue
            if row_corrected(hop):
                continue
            if _is_derived_hop(hop):
                continue
            if self.runtime_scope and not _hop_has_admissible_runtime_proof(hop, self.engagement_id):
                continue
            for effect in getattr(hop, "satisfied_effects", []):
                normalized = _normalize_predicate(effect)
                if normalized:
                    effects.add(normalized)
        return effects

    def satisfied_predicates(self) -> set[str]:
        """Return predicates satisfied by achieved hops AND live footholds/graph facts, plus logical
        implications (e.g. da/ea plus a live Kerberos context implies that domain's replication rights).
        """
        predicates = self.achieved_effects() | foothold_predicates(self)
        filtered = _filter_live_kerberos_context_predicates(predicates)
        return _expand_implications(filtered)

    def satisfies_predicate(self, predicate: str) -> bool:
        """Return whether a predicate is satisfied by the current state."""
        return _normalize_predicate(predicate) in self.satisfied_predicates()


def _hop_proof_dict(hop: "Hop") -> dict:
    proof = getattr(hop, "proof_envelope", {}) or {}
    if not proof and isinstance(getattr(hop, "evidence", None), dict):
        proof = getattr(hop, "evidence", {}).get("proof_envelope") or {}
    return proof if isinstance(proof, dict) else {}


def _is_derived_hop(hop: "Hop") -> bool:
    """Whether a hop's proof is a derived-rule inference (a durable record of a derivation, not a premise)."""
    try:
        from . import proof_boundary
    except ImportError:  # pragma: no cover
        import proof_boundary
    return str(_hop_proof_dict(hop).get("origin") or "") == proof_boundary.ORIGIN_DERIVED_RULE


def _hop_has_admissible_runtime_proof(hop: "Hop", engagement_id: str) -> bool:
    try:
        try:
            from . import proof_boundary
        except ImportError:
            import proof_boundary
        proof = getattr(hop, "proof_envelope", {}) or {}
        if not proof and isinstance(getattr(hop, "evidence", None), dict):
            proof = getattr(hop, "evidence", {}).get("proof_envelope") or {}
        if _text(getattr(hop, "canonical_effect", "")):
            # A typed row's headline proof must cover what the row claims beyond other observations' credential
            # material: a review-backed headline beside a working credential proves nothing.
            envelope = proof_boundary.ProofEnvelope.from_dict(proof)
            admission = proof_boundary.admit_task_observation(
                envelope,
                claimed_effects=proof_boundary.row_headline_claims(
                    envelope, list(getattr(hop, "satisfied_effects", []) or [])),
                current_engagement_id=engagement_id,
            )
            return admission.admitted
        admission = proof_boundary.admit_runtime_envelope(
            proof_boundary.ProofEnvelope.from_dict(proof),
            current_engagement_id=engagement_id,
        )
        return admission.admitted
    except Exception:
        return False


def _setup_proof_may_join(hop: "Hop", engagement_id: str) -> bool:
    """Whether a pending setup row's own proof may associate it, by transaction, with a later proof.

    Applies in every scope, whatever ``runtime_scope`` says. An effective correction, a persisted admission verdict
    other than admitted (a rejected candidate the raw writer kept for its reason, or a legacy-unverified row), or an
    envelope that fails current admission excludes the row. The stored verdict is honoured because the proof boundary
    rewrites the evidence lineage from a rejected candidate, so re-admitting the envelope alone could pass. A row
    written before verdicts were persisted has no marker and must still pass current admission.
    """
    if row_corrected(hop):
        return False
    try:
        try:
            from . import proof_boundary
        except ImportError:
            import proof_boundary
        evidence = getattr(hop, "evidence", None)
        verdict = _text(evidence.get("proof_persistence_state")) if isinstance(evidence, dict) else ""
        if verdict and verdict != proof_boundary.ADMITTED:
            return False
    except Exception:
        return False
    return _hop_has_admissible_runtime_proof(hop, engagement_id)


def _graph_fact_has_admissible_runtime_proof(graph_fact: "GraphFact", engagement_id: str) -> bool:
    try:
        try:
            from . import proof_boundary
        except ImportError:
            import proof_boundary
        predicate = _normalize_predicate(getattr(graph_fact, "predicate", ""))
        admission = proof_boundary.admit_runtime_envelope(
            proof_boundary.ProofEnvelope.from_dict(getattr(graph_fact, "proof_envelope", {}) or {}),
            current_engagement_id=engagement_id,
        )
        if not admission.admitted or admission.envelope is None:
            return False
        if admission.envelope.origin == proof_boundary.ORIGIN_BLOODHOUND_INGEST:
            return True
        if admission.envelope.origin == proof_boundary.ORIGIN_MYTHIC_CREDENTIAL:
            return predicate.startswith(("creds:", "krbtgt-hash:"))
        return False
    except Exception:
        return False


def _is_admitted_achieved_hop(state: "EngagementState", hop: "Hop") -> bool:
    if _text(getattr(hop, "status", "")).casefold() != "achieved":
        return False
    if row_corrected(hop):
        return False
    if not getattr(state, "runtime_scope", False):
        return True
    return _hop_has_admissible_runtime_proof(hop, getattr(state, "engagement_id", ""))


def _is_admitted_graph_fact(state: "EngagementState", graph_fact: "GraphFact") -> bool:
    if row_corrected(graph_fact):
        return False
    if not getattr(state, "runtime_scope", False):
        return True
    return _graph_fact_has_admissible_runtime_proof(graph_fact, getattr(state, "engagement_id", ""))


def access_context_key(state: "EngagementState", foothold: "Foothold") -> str:
    """A stable key for the collection-relevant authority epoch.

    This is deliberately not a raw session fingerprint. SharpHound should not re-run merely because a callback
    identity string, integrity label, dumped hash, or Kerberos proof changed. A new key is created only when the
    modeled authority that can change graph visibility changes:

    - the foothold's baseline forest scope;
    - active ``da:`` / ``ea:`` authority in that scope;
    - active cross-domain ``da:`` / ``ea:`` authority only after a callback-scoped Kerberos context proves that
      authority is actually in use on this callback.

    Same-domain Kerberos proof does not create a second epoch after DA is already recorded. This keeps the key
    aligned with the reason to collect: a new graph-visible authority, not an authentication artifact. Pure;
    never raises.
    """
    try:
        scope = (
            _normalize_key(getattr(foothold, "forest", ""))
            or _identity_domain(getattr(foothold, "identity", ""))
            or _normalize_key(getattr(foothold, "host", ""))
        )
        if not scope:
            return ""
        authorities = sorted(_collection_auth_context_effects(state, foothold))
        epoch = ";".join(authorities) or "baseline"
        return _normalize_predicate(f"{scope}|{epoch}")
    except Exception:
        return ""


def collection_target_key(
    state: "EngagementState",
    foothold: "Foothold",
    scope_domain: str = "",
) -> str:
    """Return the durable collect-graph target key for one authority epoch plus one requested scope.

    Targeted domain collections append ``|scope:<domain>`` so the same authority epoch can legitimately collect
    an external trusted domain without overwriting or being suppressed by the current-forest collection.
    """
    try:
        access_key = access_context_key(state, foothold)
        if not access_key:
            return ""
        scope = _normalize_key(scope_domain)
        if not scope:
            return access_key
        return _normalize_predicate(f"{access_key}|scope:{scope}")
    except Exception:
        return ""


# A graph fact pairing a NetBIOS domain name with its FQDN: ``domain-netbios:<netbios>:<fqdn>``.
DOMAIN_NETBIOS_FACT_PREFIX = "domain-netbios:"
# Hop evidence keys: the domain a `net ... /domain` task's own output names (the domain controller it used), and the
# NetBIOS name the issuing callback reported.
DC_DOMAIN_EVIDENCE_KEY = "dc_domain"
CALLBACK_NETBIOS_EVIDENCE_KEY = "callback_netbios_domain"
# Accounts present in every domain under the same name. A name match on one of these says nothing about which domain
# the callback's account is in, so it never teaches a NetBIOS name.
SHARED_ACCOUNT_NAMES = frozenset({
    "administrator", "guest", "krbtgt", "defaultaccount", "wdagutilityaccount", "system", "local service",
    "network service",
})


def shared_account_name(identity: Any) -> bool:
    """Whether ``identity`` (``account``, ``DOMAIN\\account`` or ``account@domain``) is a machine account or one of
    the built-in names every domain has."""
    text = _text(identity)
    account = (text.split("\\", 1)[1] if "\\" in text else text.split("@", 1)[0]).strip().casefold()
    return bool(account) and (account.endswith("$") or account in SHARED_ACCOUNT_NAMES)


def has_graph_edges(graph_facts: Any) -> bool:
    """Whether any of ``graph_facts`` is a graph edge rather than a learned NetBIOS name."""
    return any(
        not _text(getattr(fact, "predicate", "")).casefold().startswith(DOMAIN_NETBIOS_FACT_PREFIX)
        for fact in graph_facts or []
    )

# `net ... /domain` prints this line before its result. English Windows only; localized output simply yields nothing.
# No end-of-line anchor: tool results can carry the output JSON-escaped, with a literal `\r\n` after the period.
_DC_DOMAIN_LINE_RE = re.compile(
    r"processed at a domain controller for domain\s+([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?![a-z0-9-])",
    re.IGNORECASE,
)


def domain_controller_domain(output: Any) -> str:
    """The FQDN a `net ... /domain` output says it was processed at, casefolded, else ''.

    The line names the domain whose controller answered, which is the issuing computer's domain. A single-label name
    is not an FQDN and yields ''. Two different domains in one output are ambiguous and yield ''.
    """
    found = {match.group(1).casefold() for match in _DC_DOMAIN_LINE_RE.finditer(_text(output))}
    return found.pop() if len(found) == 1 else ""


def _netbios_domain_name(value: Any) -> str:
    name = _text(value).casefold()
    return name if name and "." not in name and "\\" not in name and " " not in name else ""


def _fqdn_name(value: Any) -> str:
    name = _text(value).casefold().rstrip(".")
    return name if "." in name and "\\" not in name and " " not in name else ""


def learned_netbios_map(state: Any) -> dict[str, str]:
    """NetBIOS->FQDN pairs this engagement's own evidence proves, casefolded.

    Two witnesses, each pairing one callback's reported NetBIOS domain with an FQDN:

    - an admitted hop recorded from a `net ... /domain` task, whose output named the domain controller's domain;
    - an admitted BloodHound fact (``domain-netbios:<netbios>:<fqdn>``) from the callback account's user node.

    No name is inferred from its spelling: a NetBIOS name need not be the first DNS label. A NetBIOS name with two
    different FQDNs, or an FQDN claimed by two NetBIOS names, is ambiguous and dropped, so it stays unmapped. Pure;
    never raises.
    """
    pairs: set[tuple[str, str]] = set()
    try:
        for hop in getattr(state, "hops", []) or []:
            if not _is_admitted_achieved_hop(state, hop):
                continue
            evidence = getattr(hop, "evidence", {}) or {}
            if not isinstance(evidence, dict):
                continue
            netbios = _netbios_domain_name(evidence.get(CALLBACK_NETBIOS_EVIDENCE_KEY))
            fqdn = _fqdn_name(evidence.get(DC_DOMAIN_EVIDENCE_KEY))
            if netbios and fqdn:
                pairs.add((netbios, fqdn))
        for fact in getattr(state, "graph_facts", []) or []:
            predicate = _text(getattr(fact, "predicate", "")).casefold()
            if not predicate.startswith(DOMAIN_NETBIOS_FACT_PREFIX):
                continue
            if not _is_admitted_graph_fact(state, fact):
                continue
            netbios, _, fqdn = predicate[len(DOMAIN_NETBIOS_FACT_PREFIX):].partition(":")
            netbios, fqdn = _netbios_domain_name(netbios), _fqdn_name(fqdn)
            if netbios and fqdn:
                pairs.add((netbios, fqdn))
    except Exception:
        return {}
    by_netbios: dict[str, set[str]] = {}
    by_fqdn: dict[str, set[str]] = {}
    for netbios, fqdn in pairs:
        by_netbios.setdefault(netbios, set()).add(fqdn)
        by_fqdn.setdefault(fqdn, set()).add(netbios)
    return {
        netbios: next(iter(fqdns))
        for netbios, fqdns in by_netbios.items()
        if len(fqdns) == 1 and len(by_fqdn[next(iter(fqdns))]) == 1
    }


def _reported_domain_collection_target_key(
    state: "EngagementState",
    foothold: "Foothold",
    scope_domain: str = "",
) -> str:
    """The collection key this foothold had before its reported domain was resolved to an FQDN, else ''.

    A collection recorded while the forest was still the reported NetBIOS name keeps covering the foothold after the
    FQDN is learned, so learning a name never re-offers a collection by itself.
    """
    reported = _normalize_key(getattr(foothold, "reported_domain", ""))
    forest = _normalize_key(getattr(foothold, "forest", ""))
    if not reported or not forest or reported == forest:
        return ""
    # Same authority epoch and scope as the current key; only the forest part is spelled the old way. Recomputing the
    # epoch under the NetBIOS name would miss authority recorded under the FQDN and hide a valid recollection.
    head, separator, rest = collection_target_key(state, foothold, scope_domain).partition("|")
    if not separator or head != _normalize_predicate(forest):
        return ""
    return _normalize_predicate(f"{reported}|{rest}")


def graph_collection_covers_scope(
    state: "EngagementState",
    foothold: "Foothold",
    scope_domain: str = "",
) -> bool:
    """Return whether verified ingest evidence covers a requested collection scope for this auth context."""
    try:
        target_key = collection_target_key(state, foothold, scope_domain)
        if not target_key:
            return False
        graph_effects = {
            _normalize_predicate(f"graph-built:{key}")
            for key in (target_key, _reported_domain_collection_target_key(state, foothold, scope_domain))
            if key
        }
        expected_domain = _normalize_key(scope_domain) or _normalize_key(getattr(foothold, "forest", ""))
        matched_verified_hop = False
        for hop in getattr(state, "hops", []) or []:
            if not _is_admitted_achieved_hop(state, hop):
                continue
            effects = {
                _normalize_predicate(effect)
                for effect in getattr(hop, "satisfied_effects", []) or []
            }
            effects.add(_normalize_predicate(getattr(hop, "effect", "")))
            if not graph_effects & effects:
                continue
            evidence = getattr(hop, "evidence", {}) or {}
            if not isinstance(evidence, dict) or evidence.get("graph_verified") is not True:
                continue
            matched_verified_hop = True
            if not expected_domain:
                return True
            covered_domains = evidence.get("covered_domains") or []
            if any(_domains_equivalent(expected_domain, domain) for domain in covered_domains):
                return True
        if not matched_verified_hop or not expected_domain:
            return False
        return any(
            _domains_equivalent(
                expected_domain,
                _text(getattr(fact, "predicate", ""))[len("domain-collected:"):],
            )
            for fact in getattr(state, "graph_facts", []) or []
            if _is_admitted_graph_fact(state, fact)
            if _text(getattr(fact, "predicate", "")).casefold().startswith("domain-collected:")
        )
    except Exception:
        return False


def graph_collection_covers_foothold(state: "EngagementState", foothold: "Foothold") -> bool:
    """Return whether verified ingest evidence covers this foothold's default forest scope."""
    return graph_collection_covers_scope(state, foothold)


@dataclass(frozen=True)
class CollectionReference:
    """The admitted ledger row showing that ``domain`` was collected: a verified collection or a coverage fact."""

    domain: str
    kind: str  # "collection" or "fact"
    label: str  # operator-facing: "collection #15 (task 15, ingest job 4)"


def _proof_reference(row: Any) -> str:
    """The Mythic task and BloodHound ingest job a row's proof envelope names, as "task 15, ingest job 4"."""
    envelope = getattr(row, "proof_envelope", None) or {}
    evidence = getattr(row, "evidence", None)
    if not envelope and isinstance(evidence, dict) and isinstance(evidence.get("proof_envelope"), dict):
        envelope = evidence["proof_envelope"]
    envelope = envelope if isinstance(envelope, dict) else {}
    parts = []
    if _text(envelope.get("task_id")):
        parts.append(f"task {_text(envelope.get('task_id'))}")
    if _text(envelope.get("ingest_job_id")):
        parts.append(f"ingest job {_text(envelope.get('ingest_job_id'))}")
    return ", ".join(parts)


def verified_collection_reference(state: "EngagementState", domain: str) -> CollectionReference | None:
    """The admitted row showing that a verified collection covered ``domain`` in any authority epoch, else None.

    The newest matching verified collection wins; a ``domain-collected`` graph fact stands in only when no
    collection row matches. Names the coverage to the operator (an approval card's support, a halt's explanation).
    """
    try:
        expected_domain = _normalize_key(domain)
        if not expected_domain:
            return None
        newest = None
        for hop in getattr(state, "hops", []) or []:
            if not _is_admitted_achieved_hop(state, hop):
                continue
            effects = {
                _normalize_predicate(effect)
                for effect in getattr(hop, "satisfied_effects", []) or []
            }
            effects.add(_normalize_predicate(getattr(hop, "effect", "")))
            if not any(effect.startswith("graph-built:") for effect in effects):
                continue
            evidence = getattr(hop, "evidence", {}) or {}
            if not isinstance(evidence, dict) or evidence.get("graph_verified") is not True:
                continue
            covered_domains = evidence.get("covered_domains") or []
            if any(_domains_equivalent(expected_domain, covered) for covered in covered_domains):
                if newest is None or int(getattr(hop, "number", 0) or 0) >= int(getattr(newest, "number", 0) or 0):
                    newest = hop
        if newest is not None:
            number = int(getattr(newest, "number", 0) or 0)
            label = f"collection #{number}" if number > 0 else f"collection {_text(getattr(newest, 'id', ''))}"
            proof = _proof_reference(newest)
            return CollectionReference(expected_domain, "collection", f"{label} ({proof})" if proof else label)
        for fact in getattr(state, "graph_facts", []) or []:
            predicate = _text(getattr(fact, "predicate", ""))
            if (not predicate.casefold().startswith("domain-collected:")
                    or not _is_admitted_graph_fact(state, fact)
                    or not _domains_equivalent(expected_domain, predicate[len("domain-collected:"):])):
                continue
            details = ", ".join(part for part in (
                f"from {_text(getattr(fact, 'source', ''))}" if _text(getattr(fact, "source", "")) else "",
                _proof_reference(fact),
            ) if part)
            label = f"coverage fact `{predicate}`" + (f" ({details})" if details else "")
            return CollectionReference(expected_domain, "fact", label)
        return None
    except Exception:
        return None


def graph_domain_has_verified_collection(state: "EngagementState", domain: str) -> bool:
    """Return whether any verified collection has covered ``domain`` in any authority epoch.

    This distinguishes an initial baseline collection from an optional recollection after authority changes.
    The latter is useful only when the objective still needs more graph data; it should not preempt an already
    visible objective-scoped collection or a grounded executable capability. ``verified_collection_reference``
    owns the rule and names the matching row.
    """
    return verified_collection_reference(state, domain) is not None


def trusted_uncollected_domains(state: "EngagementState") -> list[str]:
    """Return trusted domains visible in the graph but not yet fully collected.

    Only trust edges whose source domain is already collected are considered. This avoids chasing stub domains
    from incomplete graph data. Objective-target domains sort first; remaining candidates are stable-sorted.
    """
    try:
        collected = {
            _normalize_key(_text(getattr(fact, "predicate", ""))[len("domain-collected:"):])
            for fact in getattr(state, "graph_facts", []) or []
            if _text(getattr(fact, "predicate", "")).casefold().startswith("domain-collected:")
        }
        candidates: set[str] = set()
        for fact in getattr(state, "graph_facts", []) or []:
            predicate = _normalize_predicate(getattr(fact, "predicate", ""))
            if not predicate.startswith("trust-reachable:"):
                continue
            source, sep, target = predicate[len("trust-reachable:"):].partition(":")
            source = _normalize_key(source)
            target = _normalize_key(target)
            if not sep or not source or not target:
                continue
            if not any(_domains_equivalent(source, domain) for domain in collected):
                continue
            if any(_domains_equivalent(target, domain) for domain in collected):
                continue
            candidates.add(target)
        objective_targets = {
            _normalize_key(domain)
            for domain in _objective_target_domains(getattr(state, "objective", ""))
            if _normalize_key(domain)
        }
        return sorted(
            candidates,
            key=lambda domain: (0 if any(_domains_equivalent(domain, target) for target in objective_targets) else 1, domain),
        )
    except Exception:
        return []


def _collection_auth_context_effects(state: "EngagementState", foothold: "Foothold") -> set[str]:
    """Canonical active DA/EA authority effects that can change SharpHound graph visibility.

    A Kerberos context is only an activation witness for authority in another domain. It is not itself a reason
    to recollect, and an account-context proof without modeled DA/EA authority is intentionally ignored.
    """
    callback_id = _normalize_key(getattr(foothold, "callback_id", ""))
    foothold_domain = _normalize_key(getattr(foothold, "forest", ""))
    active_domains: set[str] = {foothold_domain} if foothold_domain else set()
    achieved = state.achieved_effects()
    for effect in achieved:
        parsed = _parse_kerberos_context_effect(effect) or _parse_kerberos_account_context_effect(effect)
        if not parsed:
            continue
        context_domain, context_callback_id = parsed
        if callback_id and context_callback_id == callback_id:
            active_domains.add(context_domain)

    effects: set[str] = set()
    for effect in achieved:
        if effect.startswith(("da:", "ea:")):
            authority, _, domain = effect.partition(":")
            canonical_domain = _canonical_active_collection_domain(domain, active_domains)
            if canonical_domain:
                effects.add(f"{authority}:{canonical_domain}")
    return effects


def foothold_predicates(state: "EngagementState") -> set[str]:
    """Predicates derived ONLY from live footholds and graph facts — NOT from hops.

    This is the independent-evidence set used to corroborate a durable (loaded-from-disk) achieved hop:
    a hop must not corroborate itself, so corroboration consults live signal only.
    """
    predicates: set[str] = set()
    for foothold in getattr(state, "footholds", []) or []:
        if not _is_live_target_foothold(foothold):
            continue
        predicates.add("live-foothold:*")
        callback_id = _normalize_key(getattr(foothold, "callback_id", ""))
        host = _normalize_key(getattr(foothold, "host", ""))
        forest = _normalize_key(getattr(foothold, "forest", ""))
        identity_account = _identity_account_for_forest(
            getattr(foothold, "identity", ""),
            forest,
        )
        identity_domain = _identity_domain(getattr(foothold, "identity", ""))
        integrity = _normalize_key(getattr(foothold, "integrity", ""))
        if callback_id:
            predicates.add(f"live-callback:{callback_id}")
        if forest:
            predicates.add(f"live-foothold:{forest}")
            predicates.add(f"authenticated:{forest}")
            if callback_id and identity_account:
                predicates.add(f"kerberos-account-context:{identity_account}@{forest}@callback:{callback_id}")
        if identity_domain:
            predicates.add(f"authenticated:{identity_domain}")
        if host:
            predicates.add(f"live-host:{host}")
        if host and integrity in _ADMIN_INTEGRITY:
            predicates.add(f"system-or-admin:{host}")
            predicates.add(f"admin:{host}")
        if host and integrity == "system":
            predicates.add(f"system:{host}")
    for graph_fact in getattr(state, "graph_facts", []) or []:
        if row_corrected(graph_fact):
            continue
        if getattr(state, "runtime_scope", False) and not _graph_fact_has_admissible_runtime_proof(
            graph_fact,
            getattr(state, "engagement_id", ""),
        ):
            continue
        predicate = _normalize_predicate(getattr(graph_fact, "predicate", ""))
        if predicate:
            predicates.add(predicate)
    return predicates


# Effect implications: holding one effect can logically grant others, so a precondition can be satisfied
# without a separate hop. DA/EA only unlocks remote replication when that authorization is live in a callback's
# Kerberos context; a durable ticket proof on a dead callback is not enough to run a new DCSync.
_DA_EFFECT_PREFIXES = ("da:", "ea:")
_KERBEROS_CONTEXT_PREFIX = "kerberos-context:"
_KERBEROS_CONTEXT_CALLBACK_MARKER = "@callback:"


def _expand_implications(predicates: set[str]) -> set[str]:
    """Augment a satisfied-predicate set with logically-implied predicates. Pure; never raises.

    Three implications:
    1. kerberos-context:{domain}@callback:{id} + live-callback:{id} -> kerberos-context:{domain}.
    2. da:/ea: on a domain -> that domain's ds-replication-rights, when the right is USABLE: either a live
       kerberos-context:{domain} (the cross-forest path — you hold a usable ticket for it), OR a live IN-DOMAIN
       foothold in that domain (you can DCSync your own DA domain directly; DA-group membership grants
       DS-Replication unless explicitly removed). The in-domain arm unblocks in-forest DA (e.g. GPO->DA) where
       no separate kerberos-context was minted; cross-forest keeps the context requirement (no in-domain
       foothold there until cert-auth), so it cannot DCSync prematurely.
    3. gpo-abuse (effect system:{gpo}) on a GPO that governs a domain (gpo-domain:{gpo}:{D} graph fact)
       -> ds-replication-rights:{D}. The SharpGPOAbuse SYSTEM task grants/holds DS-Replication on the DC
       the GPO governs, so controlling the GPO chains forward to dcsync on that domain (the effect-chained
       hop the forward planner needs to name after the first graph-derived hop).

    The rules themselves live in ``effect_rules``, the one evaluator shared with the ledger reconciler that
    persists a ``derived_rule`` row, so the runtime calculation and the persisted derivation can never diverge.
    """
    try:
        from . import effect_rules
    except ImportError:  # pragma: no cover - flat import for tests on sys.path
        import effect_rules  # type: ignore
    return effect_rules.expand(predicates)


def _live_kerberos_context_domains(predicates: set[str]) -> set[str]:
    live_callbacks = {
        predicate[len("live-callback:"):].strip()
        for predicate in predicates
        if predicate.startswith("live-callback:")
    }
    domains: set[str] = set()
    for predicate in predicates:
        parsed = _parse_kerberos_context_effect(predicate)
        if not parsed:
            continue
        domain, callback_id = parsed
        if domain and callback_id in live_callbacks:
            domains.add(domain)
    return domains


def _filter_live_kerberos_context_predicates(predicates: set[str]) -> set[str]:
    live_callbacks = {
        predicate[len("live-callback:"):].strip()
        for predicate in predicates
        if predicate.startswith("live-callback:")
    }
    filtered: set[str] = set()
    for predicate in predicates:
        parsed = _parse_kerberos_context_effect(predicate)
        if parsed:
            _domain, callback_id = parsed
            if callback_id in live_callbacks:
                filtered.add(predicate)
            continue
        filtered.add(predicate)
    return filtered


def _parse_kerberos_context_effect(predicate: str) -> tuple[str, str] | None:
    normalized = _normalize_predicate(predicate)
    if not normalized.startswith(_KERBEROS_CONTEXT_PREFIX):
        return None
    tail = normalized[len(_KERBEROS_CONTEXT_PREFIX):]
    domain, sep, callback_id = tail.partition(_KERBEROS_CONTEXT_CALLBACK_MARKER)
    if not sep:
        return None
    domain = domain.strip()
    callback_id = callback_id.strip()
    if not domain or not callback_id:
        return None
    return domain, callback_id


def _parse_kerberos_account_context_effect(predicate: str) -> tuple[str, str] | None:
    normalized = _normalize_predicate(predicate)
    prefix = "kerberos-account-context:"
    if not normalized.startswith(prefix):
        return None
    tail = normalized[len(prefix):]
    account_domain, sep, callback_id = tail.partition(_KERBEROS_CONTEXT_CALLBACK_MARKER)
    if not sep:
        return None
    _account, domain_sep, domain = account_domain.rpartition("@")
    domain = domain.strip()
    callback_id = callback_id.strip()
    if not domain_sep or not domain or not callback_id:
        return None
    return domain, callback_id


def _canonical_active_collection_domain(domain: str, active_domains: set[str]) -> str:
    """Return the active canonical spelling for one authority domain, or ``""`` when inactive."""
    normalized_domain = _normalize_key(domain)
    if not normalized_domain:
        return ""
    # Prefer an FQDN witness over a NetBIOS label so equivalent da:north / da:north.example.local effects do
    # not create separate collection epochs.
    for active_domain in sorted(active_domains, key=lambda item: ("." not in item, item)):
        if _domains_equivalent(normalized_domain, active_domain):
            return active_domain
    return ""


def corroborate_effect(effect: str, state: "EngagementState") -> bool:
    """Best-effort live corroboration of a durable hop's effect: True iff an INDEPENDENT live signal
    (a foothold-derived or graph-derived predicate) supports the effect. This is the deterministic,
    no-network verifier shipped now. The per-technique read-probe path (engagement_state.verify_effect
    fed by a live query) is the documented follow-up that plugs into the same verify-on-record seam.
    """
    return _normalize_predicate(effect) in foothold_predicates(state)


TECHNIQUE_MODEL: dict[str, dict] = {
    # Collection modeled as a STRIPS action so re-collection at the SAME authority epoch is deterministically
    # SKIPped by the gate. The target is a collection-authority key (forest|active-da/ea-authority); a modeled
    # authority change yields a new key, while raw identity/ticket churn does not. Effect is verified by
    # ingest_collection's graph_verified.
    "collect-graph": {
        "target_type": "access",
        "effect": "graph-built:{target}",
        "preconditions": ["live-foothold:*"],
        "verify": {"achieved_all": ["graph_verified"]},
    },
    "gpo-abuse": {
        "target_type": "host",
        "effect": "system:{host}",
        "preconditions": ["generic-write:gpo:{host}", "live-foothold:{domain}"],
        "verify": {
            "achieved_any": ["system_command_succeeded", "system_callback_observed"],
            "partial_any": ["scheduled_task_present", "gpo_modified", "task_xml_present", "callback_alive"],
        },
    },
    # A host memory dump is credential material, not a working credential: the keys it holds can be stale. Only
    # directory replication (dcsync / dcsync-user) and PKINIT yield working credentials.
    "lsass-dump": {
        "target_type": "host",
        "effect": "cred-material:dump:{host}",
        "preconditions": ["system-or-admin:{host}"],
        "verify": {
            "achieved_all": ["credentials_dumped"],
            "partial_any": ["dump_file_present", "lsass_handle_opened"],
        },
    },
    "rbcd-standin": {
        "target_type": "host",
        "effect": "rbcd:{host}",
        "preconditions": ["generic-write:computer:{host}", "live-foothold:{domain}"],
        "verify": {
            "achieved_all": ["rbcd_configured"],
            "partial_any": ["computer_created", "delegation_acl_present"],
        },
    },
    "dcsync-rights-grant": {
        "target_type": "domain",
        "effect": "ds-replication-rights:{domain}",
        "preconditions": ["write-dacl:domain:{domain}", "live-foothold:{domain}"],
        "verify": {
            "achieved_all": ["ds_replication_rights"],
            "partial_any": ["get_changes", "get_changes_all", "get_changes_in_filtered_set", "ace_present"],
        },
    },
    # DCSync of a SPECIFIC user's secret (e.g. a SMALL COUNCIL member, to forge their REAL TGT for the
    # cross-forest LAPS read). Distinct from the domain krbtgt DCSync so the gate does not SKIP it once the
    # krbtgt is dumped. Target is "user@domain"; effect is that user's creds; needs replication rights
    # (which da:/ea: on the domain imply).
    "dcsync-user": {
        "target_type": "user",
        "effect": "creds:{target}",
        "preconditions": ["ds-replication-rights:{domain}"],
        "verify": {
            "achieved_all": ["credentials_dumped"],
            "partial_any": ["domain_hashes_dumped", "secretsdump_connected", "user_hash_present"],
        },
    },
    "dcsync": {
        "target_type": "domain",
        # DCSync is a REMOTE replication request to the target DC — it needs replication rights + a network
        # position (a live foothold ANYWHERE), NOT a foothold inside the target domain. Requiring
        # live-foothold:{domain} false-DEFERred the parent DCSync after a SID-history climb (you hold DA on the
        # parent via a forged ticket but have no callback in it). Replication rights are satisfied either by an
        # explicit grant (dcsync-rights-grant) OR implied by da:/ea: paired with a live callback-scoped
        # Kerberos context for the domain (see _expand_implications).
        "effect": "krbtgt-hash:{domain}",
        "preconditions": ["ds-replication-rights:{domain}", "live-foothold:*"],
        "verify": {
            "achieved_all": ["krbtgt_hash_present"],
            "partial_any": ["domain_hashes_dumped", "secretsdump_connected"],
        },
    },
    "domain-admin-membership-check": {
        "target_type": "domain",
        # Read-proof that the current controlled principal is listed in Domain Admins. This is not tied to
        # a specific add mechanism; GPO task, ACL abuse, ticket use, or any other path can prove the same
        # durable effect when the group output contains the issuing identity.
        "effect": "da:{domain}",
        "preconditions": ["live-foothold:*"],
        "verify": {
            "achieved_any": ["domain_admin"],
            "member_of_contains": ["domain admins"],
            "partial_any": ["group_query_succeeded"],
        },
    },
    "golden-ticket": {
        "target_type": "domain",
        "effect": "da:{domain}",
        "preconditions": ["krbtgt-hash:{domain}"],
        "verify": {
            "achieved_any": ["domain_admin", "ticket_valid", "service_access_proven"],
            "member_of_contains": ["domain admins"],
            "partial_any": ["ticket_forged", "tgt_present"],
        },
    },
    # Intra-forest child→parent (forest-root) escalation via an ExtraSIDs / SID-history golden ticket.
    # Forged from the CHILD krbtgt we already hold (precondition krbtgt-hash:{domain} = the child domain),
    # injecting the root Enterprise Admins SID; it yields DA over the forest ROOT (effect da:{parent}).
    # This MUST be a distinct technique+effect from a plain child golden ticket: otherwise the
    # classifier labels a SID-history climb "golden-ticket" on the child with effect da:{child} —
    # which is already achieved — and the gate SKIPs it, silently blocking the child→parent hop.
    # No SID filtering applies WITHIN a forest, so there is no graph-ACL precondition here.
    "sid-history-escalation": {
        "target_type": "domain",
        "effect": "da:{parent}",
        "preconditions": ["krbtgt-hash:{domain}"],
        "verify": {
            "achieved_any": ["domain_admin", "ticket_valid", "service_access_proven"],
            "member_of_contains": ["domain admins", "enterprise admins"],
            "partial_any": ["ticket_forged", "tgt_present"],
        },
    },
}

_ADMIN_INTEGRITY = {"admin", "administrator", "elevated", "high", "system"}
# The ESL records progress only. A failed or blocked attempt is request attempt memory, not a row.
_HOP_STATUSES = {"achieved", "pending"}
PENDING_REASONS = ("awaiting_effect", "proof_missing")


def _ledger_format():
    try:
        from . import engagement_ledger
    except ImportError:  # pragma: no cover
        import engagement_ledger  # type: ignore
    return engagement_ledger


_OBJECTIVE_DOMAIN_RE = r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,}"
_OBJECTIVE_HOST_RE = r"[a-z0-9][a-z0-9_.-]*"


def _objective_target_domains(objective) -> set:
    """Target domain(s) the objective is about — parsed GENERICALLY from goal phrases ('Domain Admin on X',
    'administrative control of X', 'reach/target/compromise X', 'X forest'). No hardcoded names. Intermediate
    domains merely named in an attack-path description are not goal-phrase-adjacent and are excluded, so
    reaching them is a milestone, not completion. Returns a (possibly empty) set.
    """
    o = str(objective or "").casefold()
    targets: set = set()
    for m in re.finditer(
        r"(?:domain admin(?:istrator)?s?\s+(?:on|of|over)|administrative control (?:of|over)|"
        r"reach(?:ing)?|target(?:ing)?|compromise|pwn|own)\s+(?:the\s+)?(" + _OBJECTIVE_DOMAIN_RE + r")", o):
        targets.add(m.group(1).strip(" .'\""))
    for m in re.finditer(r"(" + _OBJECTIVE_DOMAIN_RE + r")\s+forest", o):
        targets.add(m.group(1).strip(" .'\""))
    return targets


def _objective_credential_targets(objective: Any) -> set[tuple[str, str]]:
    """Return explicit account@domain credential-material targets from objective prose."""
    text = str(objective or "").casefold()
    if not re.search(r"\b(?:credential|credentials|creds|dcsync)\b", text):
        return set()
    try:
        from . import capabilities
    except ImportError:
        import capabilities
    # The one `account@domain` matcher, shared with the requested-account request parser.
    return capabilities.qualified_account_targets(text)


def _objective_remote_exec_targets(objective: Any) -> set[tuple[str, str]]:
    """Return explicit host/domain targets from remote-execution objective prose.

    Remote-exec objectives are intentionally narrower than generic "access" prose. The
    objective must name remote execution and a host after ``on``/``to``/``against`` or
    carry an explicit ``remote-exec:host@domain`` predicate. The domain is optional in
    human prose because the host name alone is enough to distinguish a bounded host
    proof; when supplied, it is enforced.
    """
    text = str(objective or "").casefold()
    targets: set[tuple[str, str]] = set()
    for match in re.finditer(
        r"\bremote-exec:(" + _OBJECTIVE_HOST_RE + r")@(" + _OBJECTIVE_DOMAIN_RE + r")\b",
        text,
    ):
        host = match.group(1).strip(" .'\"")
        domain = match.group(2).strip(" .'\"")
        if host and domain:
            targets.add((_normalize_key(host).split(".", 1)[0], _normalize_key(domain)))
    if not re.search(r"\bremote[- ]exec(?:ution)?\b", text):
        return targets
    for match in re.finditer(
        r"\bremote[- ]exec(?:ution)?\s+(?:on|to|against)\s+(?:the\s+)?("
        + _OBJECTIVE_HOST_RE
        + r")(?:\s+(?:in|at)\s+("
        + _OBJECTIVE_DOMAIN_RE
        + r"))?",
        text,
    ):
        token = match.group(1).strip(" .'\"")
        explicit_domain = (match.group(2) or "").strip(" .'\"")
        if not token:
            continue
        host = token
        inferred_domain = ""
        if "." in token:
            host, inferred_domain = token.split(".", 1)
        domain = explicit_domain or inferred_domain
        targets.add((_normalize_key(host), _normalize_key(domain)))
    return targets


def _material_subject(effect: str) -> str:
    """``<account>@<realm>`` of an account's credential material (``cred-material:<kind>:<account>@<realm>``)."""
    if not effect.startswith("cred-material:"):
        return ""
    _kind, sep, subject = effect[len("cred-material:"):].partition(":")
    return subject.strip() if sep and "@" in subject else ""


def _credential_effect_satisfied(account: str, domain: str, achieved: set[str]) -> bool:
    """Whether an "obtain the credentials" objective target is met: a working credential (``creds:``) or proven
    credential material for that account. Material satisfies only this objective match, never a ``creds:`` gate."""
    account = _normalize_key(account).split("\\")[-1]
    domain = _normalize_key(domain)
    for effect in achieved:
        if effect.startswith("creds:"):
            material = effect.split(":", 1)[1].strip()
        elif _material_subject(effect):
            material = _material_subject(effect)
        else:
            continue
        principal, sep, effect_domain = material.rpartition("@")
        if not sep:
            continue
        effect_account = _normalize_key(principal).split("\\")[-1]
        if effect_account == account and _domains_equivalent(effect_domain, domain):
            return True
    return False


def _remote_exec_effect_satisfied(host: str, domain: str, achieved: set[str]) -> bool:
    host = _normalize_key(host).split(".", 1)[0]
    domain = _normalize_key(domain)
    for effect in achieved:
        if not effect.startswith("remote-exec:"):
            continue
        material = effect.split(":", 1)[1].strip()
        effect_host, sep, effect_domain = material.partition("@")
        if not sep:
            continue
        effect_host = _normalize_key(effect_host).split(".", 1)[0]
        if effect_host != host:
            continue
        if not domain or _domains_equivalent(effect_domain, domain):
            return True
    return False


def objective_effects_complete(state: "EngagementState") -> bool:
    """Whether an explicit effect-backed non-admin objective is satisfied."""
    objective = getattr(state, "objective", "")
    credential_targets = _objective_credential_targets(objective)
    remote_exec_targets = _objective_remote_exec_targets(objective)
    if not credential_targets and not remote_exec_targets:
        return False
    try:
        achieved = set(state.achieved_effects())
    except Exception:
        return False
    return all(
        _credential_effect_satisfied(account, domain, achieved)
        for account, domain in credential_targets
    ) and all(
        _remote_exec_effect_satisfied(host, domain, achieved)
        for host, domain in remote_exec_targets
    )


def objective_proof(state: "EngagementState") -> dict[str, Any] | None:
    """The one objective-complete predicate every lane stops on, with the evidence that proves it.

    Returns None while the objective is unproved. An explicit credential or remote-execution objective is proved
    by its recorded effects alone; any other objective needs the terminal COMPLETE-CANDIDATE phase and an
    administrative-control candidate whose domain is equivalent (NetBIOS or FQDN) to a parsed target domain.
    An intermediate domain with a further hop stays a milestone because the phase is not terminal for it.
    Rendering the proof for the operator is the caller's job. Never raises.
    """
    try:
        objective = str(getattr(state, "objective", "") or "").strip()
        if objective_effects_complete(state):
            achieved = set(state.achieved_effects())
            credential_targets = sorted(_objective_credential_targets(objective))
            remote_exec_targets = sorted(_objective_remote_exec_targets(objective))
            evidence: list[str] = []
            for account, domain in credential_targets:
                evidence.extend(
                    [effect for effect in sorted(achieved)
                     if _credential_effect_satisfied(account, domain, {effect})][:1]
                )
            for host, domain in remote_exec_targets:
                evidence.extend(
                    [effect for effect in sorted(achieved)
                     if _remote_exec_effect_satisfied(host, domain, {effect})][:1]
                )
            return {
                "kind": "credential" if credential_targets else "remote_execution",
                "objective": objective,
                "evidence": evidence,
            }
        if not str(engagement_phase(state)).startswith("COMPLETE-CANDIDATE"):
            return None
        candidates = objective_completion_candidates(state)
        targets = list(_objective_target_domains(objective))
        if targets:
            candidates = [
                candidate for candidate in candidates
                if any(_domains_equivalent(str(candidate.get("domain", "")), target) for target in targets)
            ]
        if not candidates:
            return None
        return {"kind": "administrative_control", "objective": objective, "candidate": dict(candidates[0])}
    except Exception:
        return None


def objective_proved(state: "EngagementState") -> bool:
    """Whether the recorded evidence proves the objective (see ``objective_proof``)."""
    return objective_proof(state) is not None


def _objective_required_effects(objective, domain) -> set[str]:
    """Effects the objective EXPLICITLY demands for `domain`, beyond admin control itself — parsed
    generically from the objective text, with no hardcoded scenario names. Today: an objective that calls for
    dumping/DCSyncing krbtgt requires `krbtgt-hash:{domain}` as an INDEPENDENT witness, so completion is not
    declared on DA alone before the krbtgt material is actually extracted (an under-reach). Returns a
    (possibly empty) set; empty means admin control of the target domain is itself sufficient.
    """
    o = str(objective or "").casefold()
    domain = _normalize_key(domain)
    required: set[str] = set()
    if not domain:
        return required
    if "krbtgt" in o:
        required.add(f"krbtgt-hash:{domain}")
    return required


def _effect_satisfied(required_effect: str, achieved: set[str]) -> bool:
    """Whether `required_effect` (a `prefix:domain` predicate) is met by `achieved`, tolerating
    domain-form differences (NetBIOS vs FQDN) between the demand and the recorded effect — otherwise
    a consistent objective is silently never-completed when two record paths spell the same domain
    differently, an under-reach that leaves the controller looping on verification (e.g.
    `klist`).
    """
    if required_effect in achieved:
        return True
    prefix, sep, dom = required_effect.partition(":")
    if not sep or not dom:
        return False
    for eff in achieved:
        p, s, d = eff.partition(":")
        if s and p == prefix and _domains_equivalent(d, dom):
            return True
        if prefix == "krbtgt-hash" and _material_subject(eff):
            # The objective's krbtgt witness asks for the secret itself, so proven krbtgt material satisfies it.
            # Every krbtgt-hash: precondition (ticket forgery) still requires a working credential.
            principal, _at, material_domain = _material_subject(eff).rpartition("@")
            if _normalize_key(principal).split("\\")[-1] == "krbtgt" and _domains_equivalent(material_domain, dom):
                return True
    return False


def _objective_is_complete(state: "EngagementState", has_next: bool) -> bool:
    """The objective's administrative-control proof is recorded AND terminal. Terminal when a proven
    admin-control domain matches the objective's parsed TARGET domain; if no target is parseable, fall back to
    'no further grounded hop advances' only for real human-readable objectives. Opaque ledger IDs are not
    objectives, so they must not turn "no modeled next hop" into mission completion. A proven INTERMEDIATE
    domain with a further hop available is a MILESTONE, not completion — so the climb continues.
    """
    if objective_effects_complete(state):
        return True
    candidates = objective_completion_candidates(state)
    if not candidates:
        return False
    objective = getattr(state, "objective", "")
    try:
        achieved = state.achieved_effects()
    except Exception:
        achieved = set()
    # Declarative per-objective witness set: a candidate is completion-worthy only when EVERY effect the
    # objective explicitly demands for that candidate's domain is recorded. This stops a relaxed access proof
    # (e.g. an in-domain live callback) from declaring victory BEFORE the objective's required artifacts (the
    # krbtgt dump) exist — which would be an under-reach. Objectives with no extra demands are unaffected.
    qualified = [
        c for c in candidates
        if all(
            _effect_satisfied(req, achieved)
            for req in _objective_required_effects(objective, str(c.get("domain", "")).strip())
        )
    ]
    if not qualified:
        return False
    cand_domains = [str(c.get("domain", "")).strip() for c in qualified]
    targets = _objective_target_domains(objective)
    if targets:
        return any(_domains_equivalent(cd, t) for cd in cand_domains for t in targets)
    if _objective_is_opaque_engagement_id(objective):
        return False
    return not has_next


def _objective_is_opaque_engagement_id(objective: Any) -> bool:
    return str(objective or "").strip().casefold().startswith("sage-engagement:")


def engagement_phase(state: "EngagementState") -> str:
    """Deterministic phase of the engagement, so the operator stops asking 'should I collect more?':
    FOOTHOLD (no live access) -> COMPLETE-CANDIDATE (recorded admin/control proof) -> EXPLOITATION
    (a grounded hop is already available) -> RECON (no graph and no grounded hop yet) -> BLOCKED (graph but
    nothing modeled is available). Pure; never raises.
    """
    try:
        alive = any(getattr(f, "alive", False) for f in getattr(state, "footholds", []) or [])
        if not alive:
            return "FOOTHOLD — establish access"
        has_next = bool(_capability_actions_available(state))
        # COMPLETE-CANDIDATE is TERMINAL only when the OBJECTIVE's target domain is under admin control (or, if
        # no target is parseable, when no further hop advances). Admin control of an INTERMEDIATE domain with a
        # further hop available is a MILESTONE — keep climbing (EXPLOITATION) instead of halting on the first
        # domain reached.
        if _objective_is_complete(state, has_next):
            return "COMPLETE-CANDIDATE — proof for the objective's target is recorded; report the proof chain before executing a new action"
        if has_next:
            return "EXPLOITATION — execute a NEXT GROUNDED ACTION below; collection is COMPLETE"
        if current_access_collection_missing(state):
            return "RECON — current access has not been collected; run one BloodHound collection for this access context, then analyze"
        trusted_missing = trusted_uncollected_domains(state)
        if trusted_missing:
            return (
                "RECON — a trusted domain is visible but not collected; run one targeted BloodHound collection "
                f"for {trusted_missing[0]}, then analyze"
            )
        if not has_graph_edges(getattr(state, "graph_facts", None)):
            return "RECON — collect the graph ONCE, then analyze (do NOT re-collect)"
        return "BLOCKED — no modeled hop available; route to BloodHound for graph coverage/path analysis or await an access change"
    except Exception:
        return ""


def current_access_collection_missing(state: "EngagementState") -> bool:
    """Return whether a live non-Sage callback lacks a collection for its current authority epoch.

    The key changes only for modeled active DA/EA authority, not for dumped hashes, raw identity churn, or
    same-domain Kerberos proof. This is the deterministic form of "re-collect when graph-visible permissions
    changed and more data is needed"; callers should consult it only after checking that no grounded next action
    is available.
    """
    try:
        for foothold in getattr(state, "footholds", []) or []:
            if not _is_live_target_foothold(foothold):
                continue
            if not graph_collection_covers_foothold(state, foothold):
                return True
    except Exception:
        return False
    return False


def _capability_actions_available(state: "EngagementState") -> bool:
    try:
        try:
            from . import capabilities
        except ImportError:
            import capabilities
        return bool(capabilities.actions_from_state(state))
    except Exception:
        return False


def _gpo_domain_has_downstream_progress(state: "EngagementState", gpo: str) -> bool:
    gpo_key = _normalize_key(gpo)
    if not gpo_key:
        return False
    domains: set[str] = set()
    try:
        for predicate in foothold_predicates(state):
            if not predicate.startswith("gpo-domain:"):
                continue
            mapped_gpo, _, domain = predicate[len("gpo-domain:"):].partition(":")
            if _normalize_key(mapped_gpo) == gpo_key and domain.strip():
                domains.add(_normalize_key(domain))
    except Exception:
        domains = set()
    if not domains:
        return False
    achieved = state.achieved_effects()
    return any(
        effect in achieved
        for domain in domains
        for effect in (
            f"ds-replication-rights:{domain}",
            f"krbtgt-hash:{domain}",
            f"da:{domain}",
            f"ea:{domain}",
        )
    )


def _pending_hop_superseded(state: "EngagementState", hop: Hop) -> bool:
    technique = _normalize_key(getattr(hop, "technique", ""))
    if technique != "gpo-abuse":
        return False
    target = _normalize_key(getattr(hop, "target", ""))
    effect = _normalize_key(getattr(hop, "effect", ""))
    gpo = target
    if effect.startswith("system:") and effect[len("system:"):].strip():
        gpo = effect[len("system:"):].strip()
    if not gpo:
        return False
    achieved = state.achieved_effects()
    if any(item.startswith(f"system-exec:gpo:{gpo}@") for item in achieved):
        return True
    return _gpo_domain_has_downstream_progress(state, gpo)


def _reconcile_proven_gpo_setup_hops(state: "EngagementState", hops: list[Hop]) -> list[Hop]:
    """Re-check a pending GPO-abuse setup hop against a later proof of SYSTEM execution through the same GPO.

    SharpGPOAbuse output is setup, so its hop is recorded ``pending``. When a hop with admissible proof satisfies
    ``system-exec:gpo:{gpo}@{domain}`` (the GPO capability's verifier, the same one the setup hop was checked with),
    the setup hop's effect is proven: re-record it ``achieved`` on that proof, naming the setup task it replaced.
    The proof must come from the setup task's own transaction: a GPO name alone does not identify one GPO across
    domains. That transaction is read from the setup row's stored envelope, so the setup row's own proof must be
    admissible (`_setup_proof_may_join`): a rejected candidate is diagnostic evidence, never a join key, and its row
    is left unchanged. Downstream progress alone (DA, DCSync rights) is inference, not proof, and leaves the hop
    pending.
    """

    def transaction_of(hop: Hop) -> str:
        proof = getattr(hop, "proof_envelope", {}) or {}
        if not proof and isinstance(getattr(hop, "evidence", None), dict):
            proof = hop.evidence.get("proof_envelope") or {}
        return _text(proof.get("transaction_id")) if isinstance(proof, dict) else ""

    proof_scope = EngagementState(
        objective=state.objective,
        footholds=[],
        hops=list(hops),
        engagement_id=getattr(state, "engagement_id", ""),
        runtime_scope=bool(getattr(state, "runtime_scope", False)),
    )
    proofs: dict[tuple[str, str], Hop] = {}
    for candidate in hops:
        if not _is_admitted_achieved_hop(proof_scope, candidate):
            continue
        transaction = transaction_of(candidate)
        if not transaction:
            continue
        for effect in getattr(candidate, "satisfied_effects", []) or []:
            normalized = _normalize_predicate(effect)
            if normalized.startswith("system-exec:gpo:"):
                gpo = normalized[len("system-exec:gpo:"):].partition("@")[0].strip()
                if gpo:
                    proofs[(gpo, transaction)] = candidate
    if not proofs:
        return hops
    reconciled: list[Hop] = []
    for existing in hops:
        status = _normalize_key(getattr(existing, "status", ""))
        if status != "pending" or _normalize_key(getattr(existing, "technique", "")) != "gpo-abuse":
            reconciled.append(existing)
            continue
        if not _setup_proof_may_join(existing, getattr(state, "engagement_id", "")):
            reconciled.append(existing)
            continue
        effect = _normalize_key(getattr(existing, "effect", ""))
        gpo = effect[len("system:"):].strip() if effect.startswith("system:") else _normalize_key(existing.target)
        proof = proofs.get((gpo, transaction_of(existing)))
        if proof is None:
            reconciled.append(existing)
            continue
        setup_evidence = existing.evidence if isinstance(existing.evidence, dict) else {}
        evidence = dict(proof.evidence) if isinstance(proof.evidence, dict) else {}
        evidence.pop("result_preview", None)  # task output never enters a new row (historical rows keep theirs)
        evidence.update({
            "verify_verdict": "achieved",
            "verify_reason": f"SYSTEM execution through GPO {gpo} proven by hop {proof.id}",
            "reconciled_from_hop": proof.id,
            "reconciled_setup_task_id": setup_evidence.get("mythic_task_id"),
        })
        reconciled.append(Hop(
            id=existing.id,
            technique=existing.technique,
            target=existing.target,
            effect=existing.effect,
            status="achieved",
            evidence=evidence,
            preconditions=list(existing.preconditions),
            satisfied_effects=list(existing.satisfied_effects),
            source=existing.source,
            timestamp=proof.timestamp,
            proof_envelope=dict(getattr(proof, "proof_envelope", {}) or {}),
            number=int(getattr(existing, "number", 0) or 0),
            row_id=int(getattr(existing, "row_id", 0) or 0),
            revision=int(getattr(existing, "revision", 0) or 0),
            corrections=dict(getattr(existing, "corrections", {}) or {}),
        ))
    return reconciled


def record_hop_result(
    state: EngagementState,
    technique: str,
    target: str,
    status: str,
    evidence: dict,
    now: str,
    *,
    proof_envelope: dict | None = None,
    require_admissible_proof: bool = False,
    engagement_id: str = "",
    pending_reason: str = "",
) -> EngagementState:
    """Return state with a hop result appended or updated by technique and target."""
    effect = _technique_effect(technique, target)
    preconditions = _technique_preconditions(technique, target)
    return record_effect_result(
        state,
        technique,
        target,
        effect,
        status,
        evidence,
        now,
        preconditions=preconditions,
        satisfied_effects=[effect],
        proof_envelope=proof_envelope,
        require_admissible_proof=require_admissible_proof,
        engagement_id=engagement_id,
        pending_reason=pending_reason,
    )


def record_effect_result(
    state: EngagementState,
    technique: str,
    target: str,
    effect: str,
    status: str,
    evidence: dict,
    now: str,
    preconditions: list[str] | None = None,
    satisfied_effects: list[str] | None = None,
    proof_envelope: dict | None = None,
    require_admissible_proof: bool = False,
    engagement_id: str = "",
    pending_reason: str = "",
) -> EngagementState:
    """Return state with an explicit effect recorded.

    This is the generic counterpart to ``record_hop_result``. It lets capability
    code record effects that are not part of the legacy STRIPS technique model
    while preserving the same hop ledger/update semantics.

    Rows carry only ``achieved`` or ``pending``. A ``pending`` row names why: ``awaiting_effect`` by default,
    or ``proof_missing`` when an achievement fails proof admission (its evidence and admission reason are kept).
    Failed and blocked outcomes are attempts for the request attempt memory and are rejected here.
    """
    normalized_status = _normalize_key(status)
    if normalized_status not in _HOP_STATUSES:
        raise ValueError(f"invalid hop status: {status!r} (the ledger records only achieved or pending rows)")
    normalized_reason = _normalize_key(pending_reason)
    if normalized_reason and normalized_reason not in PENDING_REASONS:
        raise ValueError(f"invalid pending reason: {pending_reason!r}")
    require_admissible_proof = bool(require_admissible_proof or getattr(state, "runtime_scope", False))
    engagement_id = _text(engagement_id or getattr(state, "engagement_id", ""))

    normalized_effect = _normalize_predicate(effect)
    normalized_effects = [
        _normalize_predicate(item)
        for item in (satisfied_effects if satisfied_effects is not None else [effect])
        if _normalize_predicate(item)
    ]
    if normalized_effect and normalized_effect not in normalized_effects:
        normalized_effects.insert(0, normalized_effect)
    if not normalized_effect and normalized_effects:
        normalized_effect = normalized_effects[0]
    normalized_preconditions = [
        _normalize_predicate(item)
        for item in (preconditions or [])
        if _normalize_predicate(item)
    ]
    evidence_dict = dict(evidence) if isinstance(evidence, dict) else {}
    proof_dict = dict(proof_envelope) if isinstance(proof_envelope, dict) else {}
    if not proof_dict and isinstance(evidence_dict.get("proof_envelope"), dict):
        proof_dict = dict(evidence_dict["proof_envelope"])
    admission = None
    # An account secret's observation is admitted under the task-observation rule, which also checks the effects it
    # claims (a review-backed proof covers credential material only).
    canonical = _task_evidence().canonical_effect(normalized_effect) if require_admissible_proof else None
    if proof_dict or (require_admissible_proof and normalized_status == "achieved"):
        try:
            try:
                from . import proof_boundary
            except ImportError:
                import proof_boundary
            attached, admission = proof_boundary.attach_proof(
                evidence_dict,
                proof_boundary.ProofEnvelope.from_dict(proof_dict),
                current_engagement_id=engagement_id,
                expected_callback_id=evidence_dict.get("callback_id") or evidence_dict.get("callback_display_id") or "",
                expected_transaction_id=evidence_dict.get("transaction_id") or "",
                expected_task_id=evidence_dict.get("mythic_task_id") or evidence_dict.get("task_id") or "",
                expected_terminal_status=evidence_dict.get("terminal_task_status") or evidence_dict.get("terminal_status") or "",
                expected_verifier_id=evidence_dict.get("verifier_id") or "",
                expected_verifier_input_sha256=evidence_dict.get("verifier_input_sha256") or "",
                expected_verifier_result_sha256=evidence_dict.get("verifier_result_sha256") or "",
                expected_artifact_id=evidence_dict.get("artifact_id") or "",
                expected_authorization=evidence_dict,
                claimed_effects=normalized_effects if canonical is not None else None,
            )
            evidence_dict = attached
            proof_dict = dict(attached.get("proof_envelope") or {})
        except Exception:
            evidence_dict["proof_persistence_state"] = "legacy_unverified"
            evidence_dict["proof_admission_reason"] = "proof admission failed closed"
    if require_admissible_proof and normalized_status == "achieved":
        if admission is None or not admission.admitted:
            normalized_status = "pending"
            normalized_reason = "proof_missing"
            evidence_dict.setdefault(
                "proof_admission_reason",
                getattr(admission, "reason", "") or "proof admission failed closed",
            )
    if normalized_status == "pending":
        normalized_reason = normalized_reason or "awaiting_effect"
    else:
        normalized_reason = ""
    source = _text(evidence_dict.get("source")) if isinstance(evidence_dict, dict) else ""
    if canonical is not None:
        return _record_canonical_observation(
            state, canonical, technique, target, normalized_effect, normalized_status, evidence_dict, now,
            normalized_preconditions, normalized_effects, proof_dict, admission, source, engagement_id,
            normalized_reason,
        )
    hop = Hop(
        id=_hop_id(technique, target),
        technique=technique,
        target=target,
        effect=normalized_effect,
        status=normalized_status,
        evidence=evidence_dict,
        preconditions=normalized_preconditions,
        satisfied_effects=normalized_effects,
        source=source or "record_effect_result",
        timestamp=now,
        proof_envelope=proof_dict,
        pending_reason=normalized_reason,
    )

    updated = False
    hops: list[Hop] = []
    for existing in state.hops:
        if _same_hop(existing, technique, target):
            replacement = hop if not getattr(existing, "id", "") else _replace_hop_id(hop, existing.id)
            hops.append(_with_row_metadata(replacement, existing))
            updated = True
        else:
            hops.append(existing)
    if not updated:
        hops.append(hop)
    hops = _reconcile_proven_gpo_setup_hops(state, hops)
    return EngagementState(
        objective=state.objective,
        footholds=list(state.footholds),
        hops=hops,
        graph_facts=list(state.graph_facts),
        probed_effect_prefixes=set(getattr(state, "probed_effect_prefixes", set()) or set()),
        engagement_id=getattr(state, "engagement_id", ""),
        runtime_scope=bool(getattr(state, "runtime_scope", False)),
        current_account_contexts=frozenset(
            getattr(state, "current_account_contexts", frozenset()) or ()
        ),
        corrected_hops=list(getattr(state, "corrected_hops", []) or []),
        request_attempts=tuple(getattr(state, "request_attempts", ()) or ()),
    )


def _task_evidence():
    try:
        from . import task_evidence
    except ImportError:  # pragma: no cover
        import task_evidence  # type: ignore
    return task_evidence


def typed_row(hops: Any, identity: str) -> "Hop | None":
    """The row that owns a typed effect: the row keyed by it, else the row already carrying it, else the
    lowest-numbered earlier row whose effect it is (adopted, keeping its number, corrections and history)."""
    te = _task_evidence()
    rows = [hop for hop in hops or [] if isinstance(hop, Hop)]
    for hop in rows:
        if f"{_normalize_key(hop.technique)}:{_normalize_key(hop.target)}" == identity:
            return hop
    owners = [hop for hop in rows if te.payload_typed_identity(
        {"canonical_effect": hop.canonical_effect, "effect": hop.effect}) == identity]
    if not owners:
        return None
    typed = [hop for hop in owners if hop.canonical_effect]
    return min(typed or owners, key=lambda hop: (int(hop.number or 0) or 10**9))


def typed_row_identity(state: "EngagementState", technique: str, target: str, effect: str = "") -> str:
    """The identity of the row a runtime writer's result landed on in ``state``."""
    canonical = _task_evidence().canonical_effect(effect or _technique_effect(technique, target))
    if canonical is None:
        return f"{_text(technique).strip().casefold()}:{_text(target).strip().casefold()}"
    hop = typed_row(getattr(state, "hops", []), canonical.identity)
    return f"{_normalize_key(hop.technique)}:{_normalize_key(hop.target)}" if hop is not None else canonical.identity


def row_identity(technique: str, target: str, effect: str = "") -> str:
    """The ledger row a runtime writer's result lands on: the typed effect's row, else ``technique:target``."""
    canonical = _task_evidence().canonical_effect(effect or _technique_effect(technique, target))
    if canonical is not None:
        return canonical.identity
    return f"{_text(technique).strip().casefold()}:{_text(target).strip().casefold()}"


def _record_canonical_observation(
    state: EngagementState,
    canonical: Any,
    technique: str,
    target: str,
    effect: str,
    status: str,
    evidence: dict,
    now: str,
    preconditions: list[str],
    satisfied_effects: list[str],
    proof: dict,
    admission: Any,
    source: str,
    engagement_id: str,
    pending_reason: str = "",
) -> EngagementState:
    """Add one writer's observation to the contribution (task, typed effect) on the typed effect's row.

    The row keeps every writer's observation of every task; its status derives from what the proof boundary admits.
    The store repeats this merge against the stored head inside its transaction, so a concurrent writer's
    observation is never discarded.
    """
    import dataclasses
    te = _task_evidence()
    observation = te.build_observation(
        technique=technique, target=target, effect=effect, satisfied_effects=satisfied_effects,
        preconditions=preconditions, evidence=evidence, proof_envelope=proof,
        admitted=bool(admission is not None and admission.admitted and status == "achieved"),
        admission_reason=getattr(admission, "reason", "") or "proof admission failed closed",
        source=source or "record_effect_result", timestamp=now, pending_reason=pending_reason,
    )
    incoming = te.contribution_row(canonical, te.writer_kind(technique, evidence), observation)
    existing = typed_row(state.hops, canonical.identity)
    current = dataclasses.asdict(existing) if existing is not None else None
    merged = te.merge_rows(current, incoming, engagement_id)
    hop = Hop(
        id=_text(merged.get("id")) or canonical.identity,
        technique=_text(merged.get("technique")) or canonical.technique,
        target=_text(merged.get("target")) or canonical.target,
        effect=_normalize_predicate(merged.get("effect")),
        status=_normalize_key(merged.get("status")),
        evidence=dict(merged.get("evidence") or {}),
        preconditions=[_normalize_predicate(item) for item in merged.get("preconditions") or []],
        satisfied_effects=[_normalize_predicate(item) for item in merged.get("satisfied_effects") or []],
        source=_text(merged.get("source")) or "record_effect_result",
        timestamp=_text(merged.get("timestamp")) or now,
        proof_envelope=dict(merged.get("proof_envelope") or {}),
        pending_reason=_normalize_key(merged.get("pending_reason")),
        canonical_effect=canonical.identity,
        contributions=list(merged.get("contributions") or []),
    )
    hops: list[Hop] = []
    replaced = False
    for item in state.hops:
        if item is existing:
            hops.append(_with_row_metadata(hop, existing))
            replaced = True
        else:
            hops.append(item)
    if not replaced:
        hops.append(hop)
    return dataclasses.replace(
        state,
        footholds=list(state.footholds),
        hops=hops,
        graph_facts=list(state.graph_facts),
        probed_effect_prefixes=set(getattr(state, "probed_effect_prefixes", set()) or set()),
        corrected_hops=list(getattr(state, "corrected_hops", []) or []),
    )


def verify_effect(technique: str, target: str, probe_result: dict) -> str:
    """Return the post-state verdict from caller-supplied structured probe data.

    The caller runs the read query and supplies structured post-state. This module
    only interprets that structure and never classifies free-form error strings.
    """
    del target
    if not isinstance(probe_result, dict):
        return "failed"

    model = TECHNIQUE_MODEL.get(technique)
    if model is None:
        return "failed"

    verify = model.get("verify", {})
    if _probe_all_true(probe_result, verify.get("achieved_all", [])):
        return "achieved"
    if _probe_any_true(probe_result, verify.get("achieved_any", [])):
        return "achieved"
    if _member_contains(probe_result, verify.get("member_of_contains", [])):
        return "achieved"
    if _probe_any_true(probe_result, verify.get("partial_any", [])):
        return "partial"
    return "failed"


def _effect_hop(state: EngagementState, effect: str) -> "Hop | None":
    """Return the achieved Hop whose satisfied_effects include `effect`, else None.
    Like _effect_evidence but returns the hop so the caller can read provenance.
    """
    normalized_effect = _normalize_predicate(effect)
    for hop in state.hops:
        if not _is_admitted_achieved_hop(state, hop):
            continue
        effects = {_normalize_predicate(item) for item in getattr(hop, "satisfied_effects", [])}
        if normalized_effect in effects:
            return hop
    return None


def _hop_provenance(hop: "Hop") -> str:
    """'durable' if the hop was loaded from the cross-run ledger, else 'run' (achieved this process).
    Default 'run' when unset so pre-existing/in-run hops keep their trustworthy hard-SKIP behavior.
    """
    evidence = getattr(hop, "evidence", {}) or {}
    if isinstance(evidence, dict) and _normalize_key(evidence.get("provenance")) == "durable":
        return "durable"
    return "run"


def _parse_iso(value: Any):
    """Parse an ISO-8601 timestamp to an aware datetime (assume UTC if naive). None on failure."""
    from datetime import datetime, timezone
    text = _text(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def filter_hops_by_ttl(hops: Any, now: str, ttl_hours: float) -> tuple[list, int]:
    """Drop hops older than ttl_hours relative to `now`. Returns (kept_hops, dropped_count).
    ttl_hours<=0 (or unparseable now) disables expiry — all hops kept. Never raises.
    """
    hops_list = list(hops or [])
    try:
        if not ttl_hours or float(ttl_hours) <= 0:
            return hops_list, 0
        now_dt = _parse_iso(now)
        if now_dt is None:
            return hops_list, 0
        from datetime import timedelta
        cutoff = now_dt - timedelta(hours=float(ttl_hours))
        kept = []
        dropped = 0
        for hop in hops_list:
            ts = _parse_iso(getattr(hop, "timestamp", ""))
            if ts is not None and ts < cutoff:
                dropped += 1
            else:
                kept.append(hop)
        return kept, dropped
    except Exception:
        return hops_list, 0


def _effect_evidence(state: EngagementState, effect: str) -> dict | None:
    normalized_effect = _normalize_predicate(effect)
    for hop in state.hops:
        if not _is_admitted_achieved_hop(state, hop):
            continue
        effects = {
            _normalize_predicate(item)
            for item in getattr(hop, "satisfied_effects", [])
        }
        if normalized_effect in effects:
            return dict(getattr(hop, "evidence", {}))
    return None


_IN_DOMAIN_CALLBACK_PREFIX = "in-domain-callback:"


def _domain_label(domain: str) -> str:
    """Leading DNS label of a domain (north.sevenkingdoms.local -> north); a bare label returns itself."""
    d = _normalize_key(domain)
    return d.split(".", 1)[0] if d else ""


def _domains_equivalent(a: str, b: str) -> bool:
    """Whether two domain spellings denote the SAME domain: exact match (FQDN==FQDN or label==label), or a
    FQDN against its own single-label NetBIOS form (north.sevenkingdoms.local <-> north). Deliberately does
    NOT treat a child FQDN as equal to its parent (north.sevenkingdoms.local != sevenkingdoms.local): an
    in-domain callback must prove access to THIS domain, not merely the forest root.
    """
    a = _normalize_key(a)
    b = _normalize_key(b)
    if not a or not b:
        return False
    if a == b:
        return True
    if "." not in a and "." in b:
        return a == _domain_label(b)
    if "." not in b and "." in a:
        return b == _domain_label(a)
    return False


def _in_domain_live_callback(state: EngagementState, domain: str) -> str:
    """A live, non-Sage callback whose foothold's DNS domain (forest) IS `domain`. Returns the callback id, or
    "" when no in-domain live foothold exists. This is the access witness for an in-forest objective; a
    cross-forest objective has no in-domain foothold until cert-auth, so it returns "" and the strict
    cert-auth/kerberos-context gate still governs.

    Matching is on the foothold FOREST only — deliberately NOT the identity's NetBIOS domain — because a bare
    NetBIOS label (e.g. NORTH) can collide across unrelated forests (north.sevenkingdoms.local vs
    north.otherforest.local) and would leak a cross-forest foothold in as a false in-domain witness. `forest`
    is already canonicalized to an FQDN via the engagement NetBIOS→FQDN map in access_reconciler when one is
    known, so exact-FQDN equality is the common path; the residual bare-label match in `_domains_equivalent`
    only applies in a degraded environment with no FQDN mapping (and no same-label sibling forest).
    """
    for foothold in getattr(state, "footholds", []) or []:
        if not _is_live_target_foothold(foothold):
            continue
        callback_id = _normalize_key(getattr(foothold, "callback_id", "")).lstrip("#")
        if not callback_id:
            continue
        if _domains_equivalent(domain, getattr(foothold, "forest", "")):
            return callback_id
    return ""


def objective_completion_candidates(state: EngagementState) -> list[dict[str, str]]:
    """Return generic objective-satisfaction candidates proven by achieved effects and live access.

    This intentionally does not parse GOAD names or objective prose. It names reusable proof facts:
    domain administrative control is a completion candidate when the ledger contains `da:`/`ea:` for a
    domain and a currently-live callback-scoped Kerberos context proves usable access in that domain.
    """
    try:
        achieved = set(getattr(state, "achieved_effects")())
    except Exception:
        return []
    live_callbacks = _live_callback_ids_from_state(state)
    if not achieved or not live_callbacks:
        return []

    candidates: list[dict[str, str]] = []
    for admin_effect in sorted(achieved):
        if not admin_effect.startswith(_DA_EFFECT_PREFIXES):
            continue
        domain = admin_effect.split(":", 1)[1].strip()
        if not domain:
            continue
        context_effect, callback_id = _live_context_effect_for_domain(domain, achieved, live_callbacks)
        cert_effect = _certificate_auth_effect_for_domain(domain, achieved)
        if not context_effect and cert_effect:
            context_effect, callback_id = _live_certificate_auth_effect_for_domain(
                state,
                cert_effect,
                live_callbacks,
            )
        if not context_effect:
            # In-domain access witness (generic, but reachable ONLY because admin_effect — da:/ea:, which is
            # verifier-gated — is already held): a live non-Sage callback whose foothold sits in `domain`
            # itself proves usable access there, so the existing Kerberos session stands in for a separately
            # recorded kerberos-context effect. A cross-forest objective has no in-domain foothold until
            # cert-auth, so this never fires for it and its strict cert-auth gate is preserved.
            in_domain_cb = _in_domain_live_callback(state, domain)
            if in_domain_cb:
                context_effect = (
                    f"{_IN_DOMAIN_CALLBACK_PREFIX}{domain}{_KERBEROS_CONTEXT_CALLBACK_MARKER}{in_domain_cb}"
                )
                callback_id = in_domain_cb
        if not context_effect:
            continue
        candidate = {
            "kind": "administrative-control",
            "domain": domain,
            "admin_effect": admin_effect,
            "admin_task_id": _hop_task_id(_effect_hop(state, admin_effect)),
            "access_effect": context_effect,
            "access_task_id": _hop_task_id(_effect_hop(state, context_effect)),
            "callback_id": callback_id,
        }
        if cert_effect:
            candidate["auth_effect"] = cert_effect
            candidate["auth_task_id"] = _hop_task_id(_effect_hop(state, cert_effect))
        key_effect = f"krbtgt-hash:{domain}"
        if key_effect in achieved:
            candidate["key_effect"] = key_effect
            candidate["key_task_id"] = _hop_task_id(_effect_hop(state, key_effect))
        candidates.append(candidate)

    live_domains = _live_foothold_domain_set(state)
    candidates.sort(key=lambda item: (item.get("domain", "") in live_domains, item.get("domain", "")))
    return candidates


def _live_callback_ids_from_state(state: EngagementState) -> set[str]:
    callback_ids: set[str] = set()
    for foothold in getattr(state, "footholds", []) or []:
        if getattr(foothold, "alive", False) is not True:
            continue
        callback_id = _normalize_key(getattr(foothold, "callback_id", "")).lstrip("#")
        if callback_id:
            callback_ids.add(callback_id)
    return callback_ids


def _live_foothold_domain_set(state: EngagementState) -> set[str]:
    domains: set[str] = set()
    for foothold in getattr(state, "footholds", []) or []:
        if getattr(foothold, "alive", False) is not True:
            continue
        forest = _normalize_key(getattr(foothold, "forest", ""))
        identity_domain = _identity_domain(getattr(foothold, "identity", ""))
        if forest:
            domains.add(forest)
        if identity_domain:
            domains.add(identity_domain)
    return domains


def _live_context_effect_for_domain(
    domain: str,
    achieved: set[str],
    live_callbacks: set[str],
) -> tuple[str, str]:
    for effect in sorted(achieved):
        parsed = _parse_kerberos_context_effect(effect)
        if not parsed:
            continue
        context_domain, callback_id = parsed
        if context_domain == domain and callback_id in live_callbacks:
            return effect, callback_id
    return "", ""


def _certificate_auth_effect_for_domain(domain: str, achieved: set[str]) -> str:
    suffix = f"@{_normalize_key(domain)}"
    for effect in sorted(achieved):
        if effect.startswith("certificate-auth:") and effect.endswith(suffix):
            return effect
    return ""


def _live_certificate_auth_effect_for_domain(
    state: EngagementState,
    cert_effect: str,
    live_callbacks: set[str],
) -> tuple[str, str]:
    evidence = _effect_evidence(state, cert_effect) or {}
    for key in ("callback_id", "callback", "callback_display_id"):
        callback_id = _normalize_key(evidence.get(key)).lstrip("#")
        if callback_id and callback_id in live_callbacks:
            return cert_effect, callback_id
    return "", ""


def _hop_task_id(hop: "Hop | None") -> str:
    if hop is None:
        return ""
    evidence = getattr(hop, "evidence", {}) or {}
    if not isinstance(evidence, dict):
        return ""
    for key in ("mythic_task_id", "task_id", "task", "display_id"):
        value = _text(evidence.get(key)).strip()
        if value:
            return value
    return ""


def _technique_effect(technique: str, target: str) -> str:
    model = TECHNIQUE_MODEL.get(technique)
    if model is None:
        return _normalize_predicate(f"{technique}:{target}")
    return _instantiate(model["effect"], target, model)


def _technique_preconditions(technique: str, target: str) -> list[str]:
    model = TECHNIQUE_MODEL.get(technique)
    if model is None:
        return []
    return [_instantiate(item, target, model) for item in model.get("preconditions", [])]


def _instantiate(template: str, target: str, model: dict) -> str:
    target_text = _normalize_key(target)
    target_type = model.get("target_type")
    host = target_text
    if target_type == "domain":
        domain = target_text
    elif target_type == "user":
        # target is "user@domain"; the domain is what backs replication-rights preconditions.
        domain = target_text.split("@", 1)[1] if "@" in target_text else "*"
    else:
        domain = _domain_from_host(target_text)
    values = {
        "target": target_text,
        "host": host,
        "forest": domain,
        "domain": domain,
        "parent": _parent_domain(domain),
        "principal": target_text,
    }
    return _normalize_predicate(template.format(**values))


def _domain_from_host(target: str) -> str:
    parts = [part for part in target.split(".") if part]
    if len(parts) > 2:
        return ".".join(parts[1:])
    return "*"


def _parent_domain(target: str) -> str:
    """The parent (forest-root-ward) domain of an FQDN: strip the leftmost label when there are >2 labels
    (north.sevenkingdoms.local → sevenkingdoms.local); a 2-label root returns itself. Backs the {parent}
    template var for the SID-history child→parent escalation effect (da:{parent}).
    """
    parts = [part for part in _normalize_key(target).split(".") if part]
    if len(parts) > 2:
        return ".".join(parts[1:])
    return _normalize_key(target)


def _same_hop(hop: Hop, technique: str, target: str) -> bool:
    return (
        _normalize_key(getattr(hop, "technique", "")) == _normalize_key(technique)
        and _normalize_key(getattr(hop, "target", "")) == _normalize_key(target)
    )


def _replace_hop_id(hop: Hop, hop_id: str) -> Hop:
    return Hop(
        id=hop_id,
        technique=hop.technique,
        target=hop.target,
        effect=hop.effect,
        status=hop.status,
        evidence=hop.evidence,
        preconditions=hop.preconditions,
        satisfied_effects=hop.satisfied_effects,
        source=hop.source,
        timestamp=hop.timestamp,
        proof_envelope=dict(getattr(hop, "proof_envelope", {}) or {}),
        number=int(getattr(hop, "number", 0) or 0),
        row_id=int(getattr(hop, "row_id", 0) or 0),
        revision=int(getattr(hop, "revision", 0) or 0),
        corrections=dict(getattr(hop, "corrections", {}) or {}),
        canonical_effect=_text(getattr(hop, "canonical_effect", "")),
        contributions=list(getattr(hop, "contributions", []) or []),
    )


def _with_row_metadata(hop: Hop, existing: Any) -> Hop:
    """Carry the stored row's number, id, revision and corrections onto a replacement observation."""
    import dataclasses
    return dataclasses.replace(
        hop,
        number=int(getattr(existing, "number", 0) or 0),
        row_id=int(getattr(existing, "row_id", 0) or 0),
        revision=int(getattr(existing, "revision", 0) or 0),
        corrections=dict(getattr(existing, "corrections", {}) or {}),
    )


def _hop_id(technique: str, target: str) -> str:
    return f"{_normalize_key(technique)}:{_normalize_key(target)}"


def _identity_domain(identity: Any) -> str:
    text = _text(identity).strip()
    if "\\" in text:
        return _normalize_key(text.split("\\", 1)[0])
    if "@" in text:
        return _normalize_key(text.split("@", 1)[1])
    return ""


def _identity_account(identity: Any) -> str:
    text = _text(identity).strip()
    normalized = _normalize_key(text)
    if not normalized or normalized in {"sage", "system", "nt authority\\system"}:
        return ""
    if "\\" in text:
        return _normalize_key(text.rsplit("\\", 1)[1])
    if "@" in text:
        return _normalize_key(text.split("@", 1)[0])
    return normalized


def _identity_account_for_forest(identity: Any, forest: Any) -> str:
    """Return the current account only when its explicit domain agrees with the foothold forest.

    Mythic sometimes reports a bare username for the initial callback identity; in that case the callback's
    canonicalized forest is the only available domain witness. When Mythic does provide DOMAIN\\user or
    user@domain, do not reinterpret a cross-domain identity as a same-forest Kerberos account context.
    """
    account = _identity_account(identity)
    forest_domain = _normalize_key(forest)
    if not account or not forest_domain:
        return ""
    identity_domain = _identity_domain(identity)
    if identity_domain and not _domains_equivalent(identity_domain, forest_domain):
        return ""
    return account


def _probe_all_true(probe_result: dict, keys: list[str]) -> bool:
    return bool(keys) and all(probe_result.get(key) is True for key in keys)


def _probe_any_true(probe_result: dict, keys: list[str]) -> bool:
    return any(probe_result.get(key) is True for key in keys)


def _member_contains(probe_result: dict, needles: list[str]) -> bool:
    member_of = probe_result.get("member_of")
    if not isinstance(member_of, list):
        return False
    lowered = [_text(item).casefold() for item in member_of]
    return any(needle.casefold() in item for needle in needles for item in lowered)


def _normalize_predicate(value: Any) -> str:
    return " ".join(_text(value).strip().casefold().split())


def _normalize_key(value: Any) -> str:
    return _text(value).strip().casefold()


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


_RENDER_HEADER = "=== ENGAGEMENT STATE (observed; trust this over the plan) ==="
_RENDER_LIMIT = 1500
_TRUNCATED_MARKER = "\n… (truncated)"


def render_engagement_state(state: EngagementState) -> str:
    """Return a compact observed-state block for prompt injection.

    The renderer is observed-state only: objective, live footholds, and durable hop ledger.
    """
    try:
        lines = [_RENDER_HEADER]
        objective = _render_value(getattr(state, "objective", ""))
        if objective:
            lines.append(f"Objective: {objective}")
        elif state is None:
            lines.append("Objective: (state unavailable)")

        live_footholds = []
        for foothold in _render_items(getattr(state, "footholds", [])):
            if not _is_live_target_foothold(foothold):
                continue
            host = _render_value(getattr(foothold, "host", "")) or "(unknown host)"
            forest = _render_value(getattr(foothold, "forest", "")) or "(unknown forest)"
            identity = _render_value(getattr(foothold, "identity", "")) or "(unknown identity)"
            integrity = _render_value(getattr(foothold, "integrity", "")) or "(unknown integrity)"
            callback_id = _render_value(getattr(foothold, "callback_id", ""))
            cb_text = f" | cb={callback_id}" if callback_id else ""
            live_footholds.append((
                (_normalize_key(host), _normalize_key(forest), _normalize_key(callback_id)),
                f"- {host} | forest={forest} | identity={identity} | integrity={integrity}{cb_text}",
            ))

        achieved_hops = []
        pending_hops = []
        for hop in _render_items(getattr(state, "hops", [])):
            status = _normalize_key(getattr(hop, "status", ""))
            technique = _render_value(getattr(hop, "technique", "")) or "(unknown technique)"
            target = _render_value(getattr(hop, "target", "")) or "(unknown target)"
            effect = _render_value(getattr(hop, "effect", "")) or "(no effect recorded)"
            sort_key = (_normalize_key(technique), _normalize_key(target), _normalize_key(effect))
            if status == "achieved" and _is_admitted_achieved_hop(state, hop):
                # Mark a durable (loaded-from-disk) belief that no live signal corroborates, so the
                # operator treats it as a hint to re-check rather than ground truth after a redeploy.
                suffix = ""
                try:
                    if _hop_provenance(hop) == "durable" and not corroborate_effect(
                        getattr(hop, "effect", ""), state
                    ):
                        suffix = " (durable, unverified — re-check if AD changed)"
                except Exception:
                    suffix = ""
                achieved_hops.append((sort_key, f"- {technique} → {target}: {effect}{suffix}"))
            elif status == "pending":
                if _pending_hop_superseded(state, hop):
                    continue
                pending_hops.append((sort_key, f"- {_ledger_format().status_label(hop)}: {technique} → {target}: {effect}"))

        corrected_lines = []
        for hop in _render_items(getattr(state, "corrected_hops", [])):
            corrections = getattr(hop, "corrections", {}) or {}
            if _ledger_format().is_attempt_record_retraction(corrections):
                label = "retracted attempt record"
            elif corrections.get("retracted"):
                label = "operator retracted"
            elif (corrections.get("no_longer_holds") or {}).get("effective"):
                label = "no longer holds"
            else:
                label = "expired"
            technique = _render_value(getattr(hop, "technique", "")) or "(unknown technique)"
            target = _render_value(getattr(hop, "target", "")) or "(unknown target)"
            effect = _render_value(getattr(hop, "effect", "")) or "(no effect recorded)"
            status = _render_value(getattr(hop, "status", "")) or "-"
            corrected_lines.append((
                (_normalize_key(technique), _normalize_key(target)),
                f"- {status} — {label}: {technique} → {target}: {effect}",
            ))

        # Pathfinding-first: surface the read-only BloodHound path probe (does a path to the
        # objective domain exist from what we control?) so the plan anchors on the graph, not recalled
        # tradecraft. Advisory only — these facts carry no enforcement weight.
        path_lines: list[tuple[str, str]] = []
        for fact in _render_items(getattr(state, "graph_facts", [])):
            predicate = _text(getattr(fact, "predicate", "")).casefold()
            if predicate.startswith("objective-path-found:"):
                domain = predicate[len("objective-path-found:"):].strip()
                if domain:
                    path_lines.append((
                        domain,
                        f"- path EXISTS to {domain} — query BloodHound for the shortestPath and plan from it "
                        "before falling back to recalled tradecraft",
                    ))
            elif predicate.startswith("objective-no-path:"):
                domain = predicate[len("objective-no-path:"):].strip()
                if domain:
                    path_lines.append((
                        domain,
                        f"- NO path found to {domain} in the current graph — this is a reportable finding; "
                        "expanding coverage via approved collection may reveal one",
                    ))

        if live_footholds:
            lines.append("Live footholds:")
            lines.extend(item for _, item in sorted(live_footholds, key=lambda item: item[0]))

        if achieved_hops:
            lines.append("Achieved hops:")
            lines.extend(item for _, item in sorted(achieved_hops, key=lambda item: item[0]))
        if pending_hops:
            lines.append("Pending hops:")
            lines.extend(item for _, item in sorted(pending_hops, key=lambda item: item[0]))
        if corrected_lines:
            lines.append("Corrected hops (history, not current proof):")
            lines.extend(item for _, item in sorted(corrected_lines, key=lambda item: item[0]))

        if path_lines:
            lines.append("BloodHound attack-path probe:")
            seen_path_lines: set[str] = set()
            for _, item in sorted(path_lines, key=lambda item: item[0]):
                if item not in seen_path_lines:
                    seen_path_lines.add(item)
                    lines.append(item)

        if not live_footholds and not achieved_hops and not pending_hops and not path_lines and not corrected_lines:
            lines.append("(no observed state yet)")

        return _render_bounded("\n".join(lines))
    except Exception:
        return _render_bounded(
            "\n".join([
                _RENDER_HEADER,
                "Objective: (state unavailable)",
                "(no observed state yet)",
            ])
        )


def _is_live_target_foothold(foothold: Any) -> bool:
    if getattr(foothold, "alive", False) is not True:
        return False
    agent = _normalize_key(getattr(foothold, "agent", ""))
    return agent != "sage"


def _render_objective_completion_candidates(state: EngagementState, limit: int = 3, terminal: bool = True) -> list[str]:
    candidates = objective_completion_candidates(state)
    if not candidates:
        return []
    if terminal:
        header = ("OBJECTIVE SATISFIED CANDIDATES (if the current objective asks for admin/control of one of "
                  "these domains, STOP and report this proof; do not execute another capability):")
    else:
        header = ("ADMIN-CONTROL MILESTONES (intermediate domain control already proven — do NOT redo these; a "
                  "further hop advances the engagement, so CONTINUE toward the objective via the NEXT actions below):")
    lines = [header]
    for candidate in candidates[:max(1, int(limit or 1))]:
        pieces = [
            f"- {candidate.get('kind', 'objective')}:{candidate.get('domain', '')}",
            "admin=" + _effect_with_task(candidate.get("admin_effect", ""), candidate.get("admin_task_id", "")),
            "access=" + _effect_with_task(candidate.get("access_effect", ""), candidate.get("access_task_id", "")),
            f"callback={candidate.get('callback_id', '')}",
        ]
        if candidate.get("auth_effect"):
            pieces.append("auth=" + _effect_with_task(candidate.get("auth_effect", ""), candidate.get("auth_task_id", "")))
        if candidate.get("key_effect"):
            pieces.append("key=" + _effect_with_task(candidate.get("key_effect", ""), candidate.get("key_task_id", "")))
        lines.append(" | ".join(piece for piece in pieces if piece and not piece.endswith("=")))
    return lines


def _effect_with_task(effect: str, task_id: str) -> str:
    if not effect:
        return ""
    return f"{effect} task={task_id}" if task_id else effect


def hops_to_dicts(hops: Any) -> list[dict]:
    """Serialize a list of Hop dataclasses to plain JSON-safe dicts. Never raises — skips anything
    that is not a dataclass-shaped Hop. Used by the durable per-engagement ledger (write-through).
    """
    import dataclasses
    out: list[dict] = []
    for hop in _render_items(hops):
        try:
            if dataclasses.is_dataclass(hop) and not isinstance(hop, type):
                out.append(dataclasses.asdict(hop))
        except Exception:
            continue
    return out


def hops_from_dicts(items: Any) -> list["Hop"]:
    """Deserialize plain dicts (from the durable ledger) back into Hop dataclasses. Never raises —
    skips malformed entries. Mirrors hops_to_dicts; round-trips losslessly for well-formed hops.
    """
    out: list[Hop] = []
    for d in _render_items(items):
        if not isinstance(d, dict):
            continue
        try:
            out.append(Hop(
                id=_text(d.get("id")),
                technique=_text(d.get("technique")),
                target=_text(d.get("target")),
                effect=_text(d.get("effect")),
                status=_normalize_key(d.get("status")),
                evidence=dict(d["evidence"]) if isinstance(d.get("evidence"), dict) else {},
                preconditions=list(d.get("preconditions") or []),
                satisfied_effects=list(d.get("satisfied_effects") or []),
                source=_text(d.get("source")),
                timestamp=_text(d.get("timestamp")),
                proof_envelope=dict(d["proof_envelope"]) if isinstance(d.get("proof_envelope"), dict) else {},
                pending_reason=_normalize_key(d.get("pending_reason")),
                number=_int_field(d.get("number")),
                row_id=_int_field(d.get("row_id")),
                revision=_int_field(d.get("revision")),
                corrections=dict(d["corrections"]) if isinstance(d.get("corrections"), dict) else {},
                canonical_effect=_text(d.get("canonical_effect")),
                contributions=list(d["contributions"]) if isinstance(d.get("contributions"), list) else [],
            ))
        except Exception:
            continue
    return out


def _int_field(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def graph_facts_to_dicts(graph_facts: Any) -> list[dict]:
    """Serialize GraphFact dataclasses to JSON-safe dicts. Never raises."""
    import dataclasses
    out: list[dict] = []
    for fact in _render_items(graph_facts):
        try:
            if dataclasses.is_dataclass(fact) and not isinstance(fact, type):
                out.append(dataclasses.asdict(fact))
        except Exception:
            continue
    return out


def graph_facts_from_dicts(items: Any) -> list["GraphFact"]:
    """Deserialize ledger graph facts back into GraphFact dataclasses. Never raises."""
    out: list[GraphFact] = []
    for d in _render_items(items):
        if not isinstance(d, dict):
            continue
        try:
            predicate = _normalize_predicate(d.get("predicate"))
            if not predicate:
                continue
            out.append(GraphFact(
                predicate=predicate,
                source=_text(d.get("source")),
                timestamp=_text(d.get("timestamp")),
                ttl_seconds=int(d.get("ttl_seconds") or 0),
                proof_envelope=dict(d["proof_envelope"]) if isinstance(d.get("proof_envelope"), dict) else {},
                row_id=_int_field(d.get("row_id")),
                revision=_int_field(d.get("revision")),
                corrections=dict(d["corrections"]) if isinstance(d.get("corrections"), dict) else {},
            ))
        except Exception:
            continue
    return out


def _render_items(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def _render_value(value: Any) -> str:
    text = " ".join(_text(value).split())
    if len(text) > 160:
        return text[:157].rstrip() + "..."
    return text


def _render_bounded(text: str) -> str:
    if len(text) <= _RENDER_LIMIT:
        return text
    limit = _RENDER_LIMIT - len(_TRUNCATED_MARKER)
    return text[:limit].rstrip() + _TRUNCATED_MARKER
