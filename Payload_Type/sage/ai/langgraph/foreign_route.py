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
# A blanket abstention: a clause that as a whole forbids every action. It is a negation cue (`objective_contract`'s),
# an optional act verb and a universal object ("Don't take any action"); an act verb and a negative quantifier ("Do
# nothing"); or the quantifier alone ("No tasks"). Only "please" or "actually" may lead and only a temporal tail may
# follow, so a clause that limits the action ("don't do anything noisy", "... without my approval") stays an order.
_CLAUSE_END_RE = re.compile(r"[,;.!?]|\bbut\b|\bhowever\b|\bwhile\b|\bthen\b|\band\b")
_ACT = r"(?:do|doing|take|taking|perform|performing|touch|touching)"
_UNITS = r"(?:actions?|steps?|tasks?)"
_ABSTENTION_RE = re.compile(
    rf"(?:(?:please|actually) )?(?:(?:do not|don't|dont|never|without|avoid(?:ing)?|refrain from) (?:{_ACT} )?"
    rf"(?:anything(?: else)?|any {_UNITS})|{_ACT} nothing|(?:{_ACT} )?no {_UNITS})"
    r"(?: (?:yet|just yet|now|for now|right now|at all|at this point|at the moment))?")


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
    negated run, or a clause that abstains from every action (`_ABSTENTION_RE`)."""
    lowered = str(text or "").casefold()
    _ordered, negated = objective_contract._action_polarity(lowered, _EXECUTION_VERBS)
    abstains = any(_ABSTENTION_RE.fullmatch(" ".join(clause.split())) for clause in _CLAUSE_END_RE.split(lowered))
    return (objective_contract._objective_is_informational(lowered) or bool(_YES_NO_RE.match(lowered)) or negated
            or abstains)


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


def satisfied(goal: Objective, achieved: set[str], admin_domains: Iterable[str], requirements: Iterable[str] = (),
              proved: Iterable[str] = (), live_callbacks: Iterable[str] | None = None) -> bool:
    """Whether current evidence already meets every part of `goal` (`engagement_state`'s satisfaction checks), and
    `proved` (the effects this request's own tasks proved) meets each of its control `requirements`."""
    proved = set(proved)
    return ((not goal.control or goal.domain in {_norm(item) for item in admin_domains})
            and all(engagement_state._credential_effect_satisfied(account, domain, achieved)
                    for account, domain in goal.credentials)
            and all(engagement_state._remote_exec_effect_satisfied(host, domain, achieved)
                    for host, domain in goal.remote_exec)
            and all(engagement_state._effect_satisfied(effect, achieved) for effect in goal.required)
            and all(requirement_met(item, proved, live_callbacks) for item in requirements))


ACCESS_PREFIX = "kerberos-context:"
KEY_PREFIX = "krbtgt-hash:"


def control_requirements(goal: Objective, live_domains: Iterable[str], facts: Iterable[str]) -> tuple[str, ...]:
    """What control of `goal`'s domain needs beyond Domain Admins membership when a live foothold of Sage's sits in
    that domain: exercised administrative access on a live callback (`kerberos-context:{domain}`), and, when the graph
    holds a trust within the forest from the domain to another (`within_forest_trusts`), the domain's krbtgt
    (`krbtgt-hash:{domain}`): the authority a SID-history forge reuses across that trust
    (`engagement_state.TECHNIQUE_MODEL["sid-history-escalation"]`). A goal with no foothold in its domain (a parent
    or another forest's domain) has none, so its satisfaction is unchanged; so has an ordered request (one naming its
    step), which runs as ordered."""
    if not goal.control or goal.ordered or goal.domain not in {_norm(item) for item in live_domains}:
        return ()
    needs = [f"{ACCESS_PREFIX}{goal.domain}"]
    if within_forest_trusts(facts, goal.domain):
        needs.append(f"{KEY_PREFIX}{goal.domain}")
    return tuple(needs)


def requirement_met(requirement: str, effects: Iterable[str], live_callbacks: Iterable[str] | None = None) -> bool:
    """Whether `effects` meet one control requirement: a Kerberos context in its domain (on a callback in
    `live_callbacks`, or on any callback when None, as a candidate's declared effect), else by
    `engagement_state._effect_satisfied`."""
    effects = set(effects)
    if requirement.startswith(ACCESS_PREFIX):
        domain = requirement[len(ACCESS_PREFIX):]
        if live_callbacks is not None:
            live = {str(item).strip().lstrip("#") for item in live_callbacks}
            return bool(engagement_state._live_context_effect_for_domain(domain, effects, live)[0])
        return any((engagement_state._parse_kerberos_context_effect(effect) or ("", ""))[0] == domain
                   for effect in effects)
    return engagement_state._effect_satisfied(requirement, effects)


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
    kinds = {kind for source, target, kind in _trust_edges(facts) if goal in (source, target) and {source, target} & others}
    return kinds == {CROSS_FOREST}


def within_forest_trusts(facts: Iterable[str], domain: str) -> set[str]:
    """The other domains a typed trust edge joins to `domain` with a type other than `CrossForestTrust`."""
    goal = _norm(domain)
    return {other for source, target, kind in _trust_edges(facts) if kind != CROSS_FOREST and goal in (source, target)
            for other in (source, target) if other and other != goal}


def _trust_edges(facts: Iterable[str]) -> list[tuple[str, str, str]]:
    """The typed trust edges among `facts` (`trust-edge:<source>:<target>:<type>`), as (source, target, type)."""
    edges = []
    for fact in facts:
        text = _norm(fact)
        if text.startswith(TRUST_EDGE_PREFIX):
            parts = text[len(TRUST_EDGE_PREFIX):].split(":")
            if len(parts) == 3:
                edges.append((parts[0], parts[1], parts[2]))
    return edges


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
                    achieved: Iterable[str] = (), domains: Iterable[str] = (),
                    requirements: Iterable[str] = ()) -> tuple[Any, ...]:
    """The candidates toward `goal`, in the catalog's order within each group: those whose own effects meet a typed
    credential, remote-execution or required effect, or one of the goal's control `requirements` not yet met; then
    the rest of `route` into its domain; then the candidates that meet one unmet precondition of a step that would
    meet the objective (`prerequisites`)."""
    candidates = list(candidates)
    unmet = [item for item in requirements if not requirement_met(item, achieved)]
    found: dict[str, Any] = {}
    for group in ([candidate for candidate in candidates if _meets(candidate, goal)
                   or any(requirement_met(item, candidate.effects) for item in unmet)],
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


def control_gap_text(domain: str, missing: Iterable[tuple[str, str]], membership_task: str = "") -> str:
    """Sage's line when a request armed for control of `domain` ends `completed` while `missing` control evidence
    ((requirement, the earlier task that proved it, "-" when that evidence names no task, else "")) is not proved by
    the objective's own tasks."""
    names = {"da": "Domain Admins membership", "kerberos-context": "exercised administrative access on a live callback",
             "krbtgt-hash": "the domain's krbtgt, the authority a forged ticket reuses across its trust"}
    items = []
    for requirement, earlier in missing:
        kind = requirement.split(":", 1)[0]
        item = f"{names.get(kind, kind)} (`{kind}`)"
        if earlier == "-":
            item += ", recorded without a task, which does not count"
        elif earlier:
            item += f", proved by task {earlier} in an earlier request, which Sage does not repeat"
        items.append(item)
    held = f" Domain Admins membership is recorded (task {membership_task})." if membership_task else ""
    return (f"**Sage has not recorded control of {domain} as complete.**{held} Still needed from a task this request "
            f"issues: {'; '.join(items)}.")
