"""Which step Sage takes itself in a supervised request toward the operator's one typed objective.

A request is armed when the operator's input states exactly one typed objective (`objective`): a goal domain, an
account's credentials or remote execution on a host, all in one domain, plus any effect the goal explicitly requires;
or when a bare continuation (no target, procedure, tool or command) follows an armed request. Advisory input arms
nothing. When the input also names a step, the request is armed *ordered*: Sage only puts the goal domain's graph
before the ordered step. At each delegation the caller checks current evidence; the step Sage takes is the next
catalog candidate on a route toward the objective, chosen here from the candidates the catalog already derived. Sage
does not judge any other step futile, and a step the operator orders runs as ordered. A goal BloodHound links to the
domains Sage holds only by `CrossForestTrust` edges keeps its own return text.

Pure and offline: the caller passes in what Sage holds; nothing here reads Mythic, the ledger or a model.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

try:
    from . import engagement_state, knowledge_sources, objective_contract
    from .handoff_brief import catalog_names
except ImportError:  # pragma: no cover - flat import layout
    import engagement_state
    import knowledge_sources
    import objective_contract
    from handoff_brief import catalog_names

CROSS_FOREST = "crossforesttrust"
TRUST_EDGE_PREFIX = "trust-edge:"
# Command and tool words an operator uses to order one step; generic tradecraft, never a range identity.
_COMMAND_WORDS = (
    "dcsync", "mimikatz", "rubeus", "sharphound", "make_token", "steal_token", "execute_pe", "execute_assembly",
    "powerpick", "psexec", "wmiexec", "kerberoast", "asreproast", "golden ticket", "silver ticket", "pass-the-hash",
    "pass-the-ticket", "collect", "forge",
)
_TARGET_RE = re.compile(
    r"[a-z0-9-]+(?:\.[a-z0-9-]+)+|[\w.-]+\\[\w.$-]+|[\w.-]+@[\w.-]+|\b[\w.-]+\$|\bcallback\s*#?\s*\d+", re.IGNORECASE)
# Verbs whose negation ("Don't run anything") makes an input advisory.
_EXECUTION_VERBS = ("run", "running", "execute", "executing", "issue", "issuing", "task", "tasks", "act")
# A question opening with one of these asks whether something holds ("Do we have access to ...?"); "can you ...?"
# and "would you ...?" stay requests.
_YES_NO_RE = re.compile(r"^\s*(?:do|does|did|is|are|am|was|were|has|have|had)\b[^?]*\?\s*$", re.IGNORECASE)
# A request that asks for a plan, a list or a recommendation rather than ordering the work ("List the procedures
# needed to ...", "Recommend the next step toward ...").
_PLANNING_LEAD_RE = re.compile(
    r"^\s*(?:(?:(?:can|could|would|will)\s+you(?:\s+please)?|please)\s+)?"
    r"(?:list|outline|plan|recommend|suggest|walk\s+me\s+through|work\s+out|"
    r"give\s+me\s+(?:a|an|the)\s+(?:plan|list|outline|rundown|steps|options))\b", re.IGNORECASE)
# The operator holds the work back for a later go-ahead ("wait for my go-ahead", "hold off", "no tasks yet", "before
# running anything"); "before running it" (an order to name each step first) is not one.
_DEFERRAL_RE = re.compile(
    r"\bwait\s+for\s+(?:my|the|your|an?)\s+(?:go[- ]ahead|approval|confirmation|ok(?:ay)?|signal)\b"
    r"|\bhold\s+off\b|\bnot\s+yet\b|\bno\s+(?:tasks?|actions?|commands?)\s+yet\b"
    r"|\bbefore\s+(?:running|executing|doing|tasking|touching)\s+anything\b", re.IGNORECASE)


@dataclass(frozen=True)
class Objective:
    """One typed objective in `domain`: its control (`control`), credentials (account, domain), remote execution
    (host, domain) and effects the goal explicitly requires. `ordered`: the input also names the step to take."""

    domain: str
    control: bool = False
    credentials: tuple[tuple[str, str], ...] = ()
    remote_exec: tuple[tuple[str, str], ...] = ()
    required: tuple[str, ...] = ()
    ordered: bool = False

    def describe(self) -> str:
        parts = ([f"control of {self.domain}"] if self.control else []) + [
            f"credentials for {account}@{domain}" for account, domain in self.credentials] + [
            f"remote execution on {host}" for host, _domain in self.remote_exec] + list(self.required)
        return ", ".join(parts) or self.domain


def _norm(value: Any) -> str:
    return str(value or "").strip().rstrip(".").casefold()


def _named(word: str, text: str) -> bool:
    return re.search(r"(?<![\w-])" + re.escape(word) + r"(?![\w-])", text) is not None


def names_step(text: Any, tool_names: Iterable[str] = ()) -> bool:
    """Whether the input names a catalog procedure (as written or with spaces), a guarded tool or a command."""
    lowered = str(text or "").casefold()
    words = [*_COMMAND_WORDS, *map(str.casefold, tool_names)]
    for name in catalog_names():
        words += [name, name.replace("-", " ")]
    return any(_named(word, lowered) for word in words)


def advisory(text: Any) -> bool:
    """An input that asks without ordering work: a question (`_objective_is_informational`, or a yes/no question), a
    request for a plan, list or recommendation, a negated run, or work held back for a later go-ahead."""
    lowered = str(text or "").casefold()
    _ordered, negated = objective_contract._action_polarity(lowered, _EXECUTION_VERBS)
    return (objective_contract._objective_is_informational(lowered) or bool(_YES_NO_RE.match(lowered)) or negated
            or bool(_PLANNING_LEAD_RE.match(lowered)) or bool(_DEFERRAL_RE.search(lowered)))


def objective(text: Any, known_domains: Iterable[str], tool_names: Iterable[str] = (),
              known_hosts: Iterable[str] = ()) -> Objective | None:
    """The one typed objective the input states, read by the existing goal, credential, remote-execution and
    required-effect parsers; None for advisory input or when its targets lie in no or several domains. Any other
    qualified domain name in the input (a list of goals, or a second domain) also leaves it unarmed; a host's name does
    not. An input that also names a step is ordered, and only its goal phrase counts as the larger outcome."""
    if advisory(text):
        return None
    goals = [_norm(goal) for goal in knowledge_sources.resolve_objective_domains(text, known_domains)]
    named = {_norm(token) for token in re.findall(engagement_state._OBJECTIVE_DOMAIN_RE, str(text or "").casefold())}
    named -= {_norm(host) for host in known_hosts}
    if names_step(text, tool_names):
        return Objective(goals[0], control=True, ordered=True) if len(goals) == 1 and named <= {goals[0]} else None
    credentials = engagement_state._objective_credential_targets(text)
    remote = engagement_state._objective_remote_exec_targets(text)
    domains = {*goals, *(_norm(domain) for _account, domain in credentials),
               *(_norm(domain) for _host, domain in remote if domain)}
    if len(domains) != 1 or named - domains - {_norm(f"{host}.{domain}") for host, domain in remote}:
        return None
    domain = domains.pop()
    return Objective(
        domain, control=bool(goals), credentials=tuple(sorted(credentials)),
        remote_exec=tuple(sorted((host, _norm(found) or domain) for host, found in remote)),
        required=tuple(sorted(engagement_state._objective_required_effects(text, domain))) if goals else ())


def satisfied(goal: Objective, achieved: set[str], admin_domains: Iterable[str]) -> bool:
    """Whether current evidence already meets every part of `goal` (`engagement_state`'s satisfaction checks)."""
    return ((not goal.control or goal.domain in {_norm(item) for item in admin_domains})
            and all(engagement_state._credential_effect_satisfied(account, domain, achieved)
                    for account, domain in goal.credentials)
            and all(engagement_state._remote_exec_effect_satisfied(host, domain, achieved)
                    for host, domain in goal.remote_exec)
            and all(engagement_state._effect_satisfied(effect, achieved) for effect in goal.required))


def bare_continuation(text: Any, known_domains: Iterable[str], tool_names: Iterable[str] = ()) -> bool:
    """An input that names no target (no qualified, account or callback name, no known domain's label), procedure,
    tool or command, such as "Proceed."."""
    lowered = str(text or "").casefold()
    labels = {_norm(domain).split(".", 1)[0] for domain in known_domains if _norm(domain)}
    return (not _TARGET_RE.search(lowered) and not any(_named(label, lowered) for label in labels)
            and not names_step(lowered, tool_names))


def cross_forest_only(facts: Iterable[str], held: Iterable[str], domain: str) -> bool:
    """Whether at least one typed trust edge joins `domain` to a domain Sage holds and every such edge is a
    `CrossForestTrust`. Untyped reachability rows are ignored, so a graph read before edge types were recorded arms
    nothing."""
    goal = _norm(domain)
    others = {_norm(item) for item in held} - {goal, ""}
    kinds = set()
    for fact in facts:
        text = _norm(fact)
        if not text.startswith(TRUST_EDGE_PREFIX):
            continue
        parts = text[len(TRUST_EDGE_PREFIX):].split(":")
        if len(parts) == 3 and goal in parts[:2] and set(parts[:2]) & others:
            kinds.add(parts[2])
    return kinds == {CROSS_FOREST}


def _effect_in(effect: Any, domain: str) -> bool:
    return domain in re.split(r"[:@;=|,\s]+", _norm(effect))


def route(candidates: Iterable[Any], domain: str, accounts: Iterable[tuple[str, str]]) -> tuple[Any, ...]:
    """The candidates on a route into `domain`, in the catalog's order: those whose own effect lies there, and account
    steps for an account that a downstream route into it requires (`capabilities.route_accounts_into`)."""
    goal = _norm(domain)
    return tuple(candidate for candidate in candidates
                 if any(_effect_in(effect, goal) for effect in candidate.effects) or _account_step(candidate, accounts))


def _account_step(candidate: Any, accounts: Iterable[tuple[str, str]]) -> bool:
    intent = candidate.action.get("intent") if isinstance(candidate.action.get("intent"), Mapping) else {}
    account = (_norm(intent.get("domain")), _norm(intent.get("account")))
    return bool(account[1]) and account in {(_norm(domain), _norm(name)) for domain, name in accounts}


def objective_route(candidates: Iterable[Any], goal: Objective, accounts: Iterable[tuple[str, str]],
                    achieved: Iterable[str] = (), domains: Iterable[str] = ()) -> tuple[Any, ...]:
    """The candidates toward `goal`, in the catalog's order within each group: those whose own effects meet a typed
    credential, remote-execution or required effect; then the rest of `route` into its domain; then the candidates
    that meet one unmet precondition of a step that would meet the objective (`prerequisites`)."""
    candidates = list(candidates)
    found: dict[str, Any] = {}
    for group in ([candidate for candidate in candidates if _meets(candidate, goal)],
                  route(candidates, goal.domain, accounts), prerequisites(candidates, goal, achieved, domains)):
        found.update((candidate.ref, candidate) for candidate in group if candidate.ref not in found)
    return tuple(found.values())


def prerequisites(candidates: Iterable[Any], goal: Objective, achieved: Iterable[str],
                  domains: Iterable[str]) -> list[Any]:
    """Candidates whose own effects meet an unmet precondition of a technique (`engagement_state.TECHNIQUE_MODEL`,
    instantiated for a domain Sage observed or a targeted account) whose effect would meet `goal`: one step back.
    For example, control of a parent domain needs the child krbtgt the SID-history forge consumes."""
    achieved = set(achieved)
    wanted = ([f"da:{goal.domain}"] if goal.control else []) + [
        f"creds:{account}@{domain}" for account, domain in goal.credentials] + list(goal.required)
    targets = [("domain", _norm(domain)) for domain in {*domains, goal.domain} if _norm(domain)] + [
        ("user", f"{_norm(account)}@{_norm(domain)}") for account, domain in goal.credentials]
    needed: set[str] = set()
    for technique, model in engagement_state.TECHNIQUE_MODEL.items():
        for kind, target in targets:
            if model.get("target_type") != kind:
                continue
            effect = engagement_state._technique_effect(technique, target)
            if any(engagement_state._effect_satisfied(want, {effect}) for want in wanted):
                needed |= {item for item in engagement_state._technique_preconditions(technique, target)
                           if "*" not in item and not engagement_state._effect_satisfied(item, achieved)}
    return [candidate for candidate in candidates
            if any(engagement_state._effect_satisfied(item, set(candidate.effects)) for item in needed)]


def _meets(candidate: Any, goal: Objective) -> bool:
    """Whether the candidate's own effects meet one typed part of `goal`, by the same satisfaction checks."""
    effects = set(candidate.effects)
    return (any(engagement_state._credential_effect_satisfied(account, domain, effects)
                for account, domain in goal.credentials)
            or any(engagement_state._remote_exec_effect_satisfied(host, domain, effects)
                   for host, domain in goal.remote_exec)
            or any(engagement_state._effect_satisfied(effect, effects) for effect in goal.required))


def return_text(domain: str, why: str) -> str:
    """Sage's text when it returns a request armed for `domain` to the operator instead of choosing a step."""
    return (
        f"{domain} is in another forest: BloodHound links it to the domains Sage holds only by a `CrossForestTrust` "
        "edge, and SID filtering at a forest boundary removes SIDs with a RID below 1000 (such as Enterprise Admins) "
        f"from a ticket that crosses it. {why} No approval card was offered and no Mythic task was issued. Sage "
        "proposes a catalog step here only when the graph shows its preconditions; evidence that would open a route "
        f"is a collected edge from an account Sage holds to an object in {domain} (for example a managed local "
        f"administrator secret it can read, an ADCS enrollment right or a writable object), or a credential for an "
        f"account in {domain}. How should Sage proceed? A step you order runs as ordered, through its own approval card."
    )


def objective_return_text(goal: Objective, why: str) -> str:
    """Sage's text when it returns a request armed for `goal` (not across a forest boundary) to the operator."""
    return (
        f"Sage chose no step toward the objective ({goal.describe()}). {why} No approval card was offered and no "
        "Mythic task was issued. Sage proposes a catalog step toward an objective only when current evidence supports "
        f"one; evidence that would open a route is a collected graph for {goal.domain} or a credential, right or "
        "foothold a catalog step can use there. How should Sage proceed? A step you order runs as ordered, through its "
        "own approval card."
    )
