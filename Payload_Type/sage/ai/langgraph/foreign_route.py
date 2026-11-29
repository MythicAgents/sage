"""Which step Sage takes itself in a supervised request whose goal is a domain in another forest.

A request is armed when the operator's input states a goal for exactly one domain and names no catalog procedure,
guarded tool or command, or when a bare continuation (no target, procedure, tool or command) follows an armed
request. At each delegation the caller also checks the graph: BloodHound links the goal to the domains Sage holds
only by `CrossForestTrust` edges, and Sage holds no domain authority there. Then the step Sage takes is the next
catalog candidate on a route into the goal, chosen here from the candidates the catalog already derived; Sage does
not judge any other step futile, and a step the operator orders runs as ordered.

Pure and offline: the caller passes in what Sage holds; nothing here reads Mythic, the ledger or a model.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

try:
    from . import knowledge_sources
    from .handoff_brief import catalog_names
except ImportError:  # pragma: no cover - flat import layout
    import knowledge_sources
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


def goal_domain(text: Any, known_domains: Iterable[str], tool_names: Iterable[str] = ()) -> str:
    """The one domain the input states as its goal when it names no step; "" otherwise."""
    domains = knowledge_sources.resolve_objective_domains(text, known_domains)
    return domains[0] if len(domains) == 1 and not names_step(text, tool_names) else ""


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
    required = {(_norm(account_domain), _norm(account)) for account_domain, account in accounts}
    found = []
    for candidate in candidates:
        intent = candidate.action.get("intent") if isinstance(candidate.action.get("intent"), Mapping) else {}
        account = (_norm(intent.get("domain")), _norm(intent.get("account")))
        if any(_effect_in(effect, goal) for effect in candidate.effects) or (account[1] and account in required):
            found.append(candidate)
    return tuple(found)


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
