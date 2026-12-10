"""Structural scope for a supervised delegation, checked before dispatch.

A brief names what one delegated step acts on: the callback, the targets, the capability classes, the inputs it
uses by reference, and the result it should produce. Validation is structural only. Required fields must be
present, the callback and targets must be ones Sage already knows or the operator named, and references must
resolve within data Sage already holds. Wording is never judged, and the brief grants no authority: the worker
still receives the exact operator input, and every guarded action still needs the operator's approval. A catalog step
that binds one current candidate (`catalog_binding`) runs that candidate's action, so its targets are only recorded.

The operator may have named a target in an earlier input of the same live chat generation ("collect essos.local",
then "Yes, run it"). Those retained inputs are exact-name evidence for targets only: they never name a callback,
task or credential, never become an observed host or domain, and never combine into a derived name.

Pure and offline: the caller passes in what Sage holds; nothing here queries Mythic.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any, Iterable, Mapping

try:
    from . import capabilities
    from .mechanic_repair import canonical_command_name
except ImportError:  # pragma: no cover - flat import layout
    import capabilities
    from mechanic_repair import canonical_command_name

CONTROL_PLANE = "control_plane"
# Catalog procedures whose step Sage compiles from the brief alone (`step_bounds.BRIEF_BOUND_PROCEDURES`); every other
# catalog step in an ordinary supervised request binds one current candidate (`catalog_binding`).
BRIEF_COMPILED_PROCEDURES = frozenset({"collect-graph"})
TARGET_FACING_WORKERS = frozenset({"Mythic_Operator"})
# Guarded tools whose one action acts on no callback or target, so a step scoped to them alone names neither.
# `download_tool` fetches a pinned, hash-checked binary into Sage's own tools/ and issues no Mythic task.
UNTARGETED_TOOLS = frozenset({"download_tool"})
# The guarded tool that issues one payload command. A step that may use it names that command (`command`).
RAW_TASK_TOOL = "issue_task_and_waitfor_task_output"
# The guarded tool that runs a catalog procedure. Only a worker holding it may be briefed with one.
PROCEDURE_TOOL = "execute_capability"
REJECTIONS_BEFORE_STOP = 2


def untargeted_tools_text() -> str:
    """`UNTARGETED_TOOLS` as the brief's rejection text and the handoff tool's argument descriptions name them."""
    return " or ".join(f"`{name}`" for name in sorted(UNTARGETED_TOOLS))

_REFERENCE_RE = re.compile(r"^(task|@?cred):(\d+)$")
_TASK_IN_TEXT_RE = re.compile(r"\btask\s*#?\s*(\d+)\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9._\\@$-]*", re.IGNORECASE)
# A command named in a brief: its leading identifier, after any backticks, quotes or whitespace around it. Arguments
# written after the name are dropped, never stored: the worker writes them and the card shows them.
_COMMAND_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}")


def _items(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, int)):
        value = [value]
    return tuple(text for text in (str(item).strip() for item in value) if text)


def _callback(value: Any) -> str:
    text = str(value if value is not None else "").strip().lstrip("#")
    return str(int(text)) if text.isdigit() else text


def _name(value: Any) -> str:
    return str(value or "").strip().strip("'\"").rstrip(".").casefold()


def command_name(value: Any) -> str:
    """The command a brief names: the leading identifier of the value, or "" when it starts with none."""
    match = _COMMAND_NAME_RE.match(str(value or "").strip().strip("`'\"").strip())
    return match.group(0).rstrip(".") if match else ""


def catalog_names() -> tuple[str, ...]:
    """Capability classes as the catalog defines them now; read at each graph build, never copied here."""
    return tuple(item["name"] for item in capabilities.capability_catalog())


def capability_choices() -> tuple[str, ...]:
    """Every value a brief may name in `allowed_capabilities`: a catalog procedure, or control-plane reads only.

    Work outside the catalog names its guarded tools in `allowed_tools` instead, so it is always scoped.
    """
    return (*catalog_names(), CONTROL_PLANE)


def capability_legend() -> str:
    """The catalog rendered as an argument legend for the delegation tool; generated from the catalog at each
    graph build so a new capability appears automatically."""
    return capabilities.capability_legend()


@dataclass(frozen=True)
class HandoffBrief:
    targets: tuple[str, ...] = ()
    callback_display_id: str = ""
    allowed_capabilities: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    inputs_by_reference: tuple[str, ...] = ()
    expected_result: str = ""
    # The current catalog candidate a non-collection catalog step selects (`catalog_binding`); empty otherwise.
    candidate_ref: str = ""
    # A host the operator named for the bound procedure's service proof (`catalog_binding.qualified_proof_host`);
    # admission keeps it only when an operator input of this chat names it, else drops it, never refusing the step.
    proof_host: str = ""
    # The one payload command a raw-task step runs (`RAW_TASK_TOOL` in `allowed_tools`); empty for any other step.
    # Admission replaces it with the loaded command's own spelling when the callback's loaded commands are known.
    command: str = ""
    # Admission's (host, reason) for a dropped `proof_host`, carried only to the delegated message; never metadata.
    dropped_proof_host: tuple[str, ...] = field(default=(), compare=False)
    # Reserved: step budgets are enforced by the step-bounds work and plan identity by the plan work.
    budget: str = ""
    step_id: str = ""
    plan_revision: str = ""

    @classmethod
    def from_args(cls, *, targets: Any = None, callback_display_id: Any = None, allowed_capabilities: Any = None,
                  allowed_tools: Any = None, inputs_by_reference: Any = None,
                  expected_result: Any = None, candidate_ref: Any = None,
                  proof_host: Any = None, command: Any = None) -> "HandoffBrief":
        return cls(
            targets=_items(targets),
            callback_display_id=_callback(callback_display_id),
            allowed_capabilities=tuple(dict.fromkeys(item.casefold() for item in _items(allowed_capabilities))),
            allowed_tools=tuple(dict.fromkeys(_items(allowed_tools))),
            inputs_by_reference=tuple(item.casefold() for item in _items(inputs_by_reference)),
            expected_result=str(expected_result or "").strip(),
            candidate_ref=str(candidate_ref or "").strip(),
            proof_host=str(proof_host or "").strip(),
            command=command_name(command),
        )

    @property
    def control_plane_only(self) -> bool:
        return self.allowed_capabilities == (CONTROL_PLANE,)

    @property
    def untargeted(self) -> bool:
        """A step that names no procedure and only guarded tools that act on no callback or target."""
        return bool(self.allowed_tools) and not self.allowed_capabilities and set(self.allowed_tools) <= UNTARGETED_TOOLS

    @property
    def off_catalog(self) -> bool:
        """Work that is not a catalog procedure: the step names its guarded tools instead of a procedure."""
        return bool(self.allowed_tools)

    def as_metadata(self) -> dict[str, Any]:
        return {
            "targets": list(self.targets),
            "callback_display_id": self.callback_display_id,
            "allowed_capabilities": list(self.allowed_capabilities),
            "allowed_tools": list(self.allowed_tools),
            "inputs_by_reference": list(self.inputs_by_reference),
            "expected_result": self.expected_result,
            **({"candidate_ref": self.candidate_ref} if self.candidate_ref else {}),
            **({"proof_host": self.proof_host} if self.proof_host else {}),
            **({"command": self.command} if self.command else {}),
        }


@dataclass(frozen=True)
class OperatorTargetInput:
    """One operator input this chat generation already received: its request, revision and exact text."""

    request_id: str
    revision: int
    text: str


@dataclass(frozen=True)
class KnownScope:
    """What Sage already holds for this request, normalized for comparison."""

    operator_input: str = ""
    # Earlier authenticated operator inputs, oldest first; exact target names only (see the module docstring).
    operator_target_inputs: tuple[OperatorTargetInput, ...] = ()
    bound_callback: str = ""
    callbacks: frozenset[str] = frozenset()
    hosts: frozenset[str] = frozenset()
    domains: frozenset[str] = frozenset()
    principals: frozenset[str] = frozenset()
    tasks: frozenset[str] = frozenset()
    credentials: frozenset[str] = frozenset()
    objects: frozenset[str] = frozenset()
    # Each callback's loaded payload commands, as the issue path's live lookup last read them; a callback absent here
    # has no known list, and the brief check leaves whether its command is loaded to task preparation.
    loaded_commands: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def names_target(self, target: str) -> bool:
        return self.names_current(target) or self.operator_target_source(target) is not None

    def operator_target_source(self, target: str) -> OperatorTargetInput | None:
        """The newest retained operator input that names `target` exactly; None when none does.

        Each input is matched on its own, so a short host in one input and its domain in another never form a full
        host name, and a bare label never stands for the full name it abbreviates."""
        name = _name(target)
        if not name:
            return None
        return next((item for item in reversed(self.operator_target_inputs) if _named_in(name, item.text)), None)

    def names_current(self, target: str) -> bool:
        """Whether the current operator input or Sage's observed state names `target`; history is not consulted."""
        name = _name(target)
        if not name:
            return False
        if name in self.hosts or name in self.domains or name in self.principals or name in self.objects:
            return True
        if _named_in(name, self.operator_input):
            return True
        if "." not in name and len([d for d in self.domains if d.split(".", 1)[0] == name]) == 1:
            return True
        # A bare label names a host only when exactly one known full host name carries it, so a label seen in one
        # domain is never admitted in another.
        if "." not in name and len([h for h in self.hosts if "." in h and h.split(".", 1)[0] == name]) == 1:
            return True
        label, _, rest = name.partition(".")
        if rest and label in self.hosts and rest in self.domains:
            return True
        for separator in ("\\", "@"):
            left, found, right = name.partition(separator)
            if found:
                user, domain = (right, left) if separator == "\\" else (left, right)
                if (user in self.principals or user in self.objects) and (
                        domain in self.domains or self.names_current(domain)):
                    return True
        return False


def _named_in(name: str, text: str) -> bool:
    pattern = r"(?<![\w.\\@-])" + re.escape(name) + r"(?![\w\\@-]|\.\w)"
    return re.search(pattern, text.casefold()) is not None


# A UNC path `\\host[\share...]` names its host.
_UNC_RE = re.compile(r"\\\\([^\\\s]+)(?:\\[^\s]*)?")


def operator_host_source(host: str, inputs: Iterable[OperatorTargetInput]) -> OperatorTargetInput | None:
    """The newest operator input that names the qualified `host` exactly, by its full name or its first label, alone
    or as a UNC path's host; None when none does. Matching is `_named_in`'s, so a label inside another name, a longer
    label or a `DOMAIN\\name` never counts."""
    name = _name(host)
    label = name.split(".", 1)[0]
    for item in reversed(tuple(inputs)):
        text = _UNC_RE.sub(lambda match: f" {match.group(1)} ", item.text)
        if name and (_named_in(name, text) or _named_in(label, text)):
            return item
    return None


# Graph facts that name a host and the GPO applying to it, as `graph_reconciler` writes them:
# `<kind>:{gpo}:{short_host}:{domain}`.
_GPO_HOST_FACTS = ("gpo-affects-computer", "gpo-affects-dc")
# `domain-controller:{short_host}:{domain}`: a DC observed in the collected graph.
_DC_FACT = "domain-controller"


def _graph_fact_names(predicate: str) -> tuple[set[str], set[str]]:
    """The full host names and directory objects (GPOs) one graph fact names; empty sets for any other shape.

    Only facts whose layout is known are read. `generic-write:computer:{short_host}` is skipped: it carries no
    domain, and a bare label would otherwise be admitted in every known domain.
    """
    kind, _, rest = predicate.partition(":")
    parts = [_name(part) for part in rest.split(":")]
    if kind in _GPO_HOST_FACTS and len(parts) == 3 and all(parts) and "." in parts[2]:
        gpo, host, domain = parts
        return {host if "." in host else f"{host}.{domain}"}, {gpo}
    if kind == _DC_FACT and len(parts) == 2 and all(parts) and "." not in parts[0] and "." in parts[1]:
        # A domain controller the collected graph observed (`graph_reconciler`), named with its own domain.
        return {f"{parts[0]}.{parts[1]}"}, set()
    if kind == "generic-write" and len(parts) == 2 and parts[0] == "gpo" and parts[1]:
        return set(), {parts[1]}
    return set(), set()


# Structured `key=value;...` records that name a host with its domain, in the exact field sets their producers write.
# Capability rows as `capabilities` records them (`capability:{name}` with the action's target):
_HOST_CAPABILITY_FIELDS = {
    "capability:read-managed-local-admin-secret": frozenset(
        {"account", "account_domain", "target", "target_domain", "callback"}),
    "capability:use-managed-local-admin-secret": frozenset({"target", "target_domain", "callback"}),
    "capability:execute-as-local-admin": frozenset({"target", "target_domain", "callback"}),
}
# and the graph fact `graph_reconciler` writes for a readable managed local admin secret.
_MANAGED_SECRET_FACT = "can-read-managed-local-admin-secret"
_MANAGED_SECRET_FACT_FIELDS = frozenset({"account", "account_domain", "target", "target_domain"})
# Whitespace and the field, principal, path and predicate delimiters never occur in a host or domain name.
_NOT_IN_IDENTITY = re.compile(r"[\s;=@\\/:]")


def _encoded(text: str) -> bool:
    """Whether a target or fact segment is a structured record rather than one name."""
    return "=" in text or ";" in text


def _structured_fields(text: str, required: frozenset[str]) -> dict[str, str] | None:
    """Exactly the `required` keys as `key=value` segments joined by `;`, in any order; None for any other shape.

    Duplicate, missing or extra keys, empty values, segments without `=` and a second `=` in a value all reject the
    whole record rather than being skipped or overwritten.
    """
    fields: dict[str, str] = {}
    for segment in text.split(";"):
        key, found, value = segment.partition("=")
        key = key.casefold()
        if not found or not value or "=" in value or key in fields:
            return None
        fields[key] = value
    return fields if fields.keys() == required else None


def _host_identity(fields: Mapping[str, str]) -> tuple[str, str] | None:
    """The full host name and its domain from explicit `target` and `target_domain` fields; None unless both are
    well formed and agree. A short target is qualified by its stated domain; a qualified one must already end in
    exactly that domain. Nothing is resolved, searched or inferred."""
    host = fields["target"].casefold().rstrip(".")
    domain = fields["target_domain"].casefold().rstrip(".")
    if not host or not domain or _NOT_IN_IDENTITY.search(host) or _NOT_IN_IDENTITY.search(domain):
        return None
    if "." not in domain or not all(domain.split(".")) or not all(host.split(".")):
        return None
    if "." not in host:
        return f"{host}.{domain}", domain
    return (host, domain) if host.split(".", 1)[1] == domain else None


def _capability_host(hop: Any) -> tuple[str, str] | None:
    """The host an achieved capability row names in its structured target; None for any other row."""
    required = _HOST_CAPABILITY_FIELDS.get(str(getattr(hop, "technique", "") or "").strip().casefold())
    if required is None or str(getattr(hop, "status", "") or "").strip().casefold() != "achieved":
        return None
    fields = _structured_fields(str(getattr(hop, "target", "") or ""), required)
    return _host_identity(fields) if fields else None


def _managed_secret_host(predicate: str) -> tuple[str, str] | None:
    """The target computer a managed-secret graph fact names; None for any other fact. Its account is not a host."""
    kind, _, rest = predicate.partition(":")
    if kind.strip().casefold() != _MANAGED_SECRET_FACT:
        return None
    fields = _structured_fields(rest, _MANAGED_SECRET_FACT_FIELDS)
    return _host_identity(fields) if fields else None


def _fact_names(predicate: str) -> tuple[set[str], set[str], set[str]]:
    """The hosts, domains and directory objects one graph fact names, by the parsers above."""
    hosts, objects = _graph_fact_names(predicate)
    domains = {_name(segment) for segment in predicate.split(":")[1:] if "." in segment and not _encoded(segment)}
    identity = _managed_secret_host(predicate)
    if identity:
        hosts.add(identity[0])
        domains.add(identity[1])
    return hosts, domains, objects


def known_scope(mythic_client: Any, *, operator_input: str = "", bound_callback: Any = "",
                operator_target_inputs: Iterable[OperatorTargetInput] = ()) -> KnownScope:
    """Collect callbacks, names, tasks and credentials Sage already holds in memory. Never queries Mythic.

    `operator_target_inputs` are the earlier operator inputs the caller validated; they are carried for exact
    target names and contribute nothing else (no callbacks, tasks, credentials, hosts or domains)."""
    callbacks: set[str] = set()
    hosts: set[str] = set()
    domains: set[str] = set()
    principals: set[str] = set()
    tasks: set[str] = set(_TASK_IN_TEXT_RE.findall(operator_input or ""))
    credentials: set[str] = set()
    objects: set[str] = set()

    def principal(value: Any) -> None:
        text = _name(value)
        if text:
            principals.add(text)
            principals.add(re.split(r"[\\]", text)[-1].split("@", 1)[0])

    def attr(name: str, kind: type) -> Any:
        value = getattr(mythic_client, name, None)
        return value if isinstance(value, kind) else kind()

    # One fresh ledger snapshot for this scope. An unavailable ledger contributes no names, which narrows (never
    # widens) what a brief may name.
    ledger_hops: list = []
    ledger_facts: list = []
    view_fn = getattr(mythic_client, "_ledger_view", None)
    if callable(view_fn):
        try:
            view = view_fn()
            ledger_hops, ledger_facts = list(view.hops), list(view.graph_facts)
        except Exception:
            ledger_hops, ledger_facts = [], []
    else:
        ledger_hops, ledger_facts = attr("_engagement_hops", list), attr("_engagement_graph_facts", list)

    snapshots = attr("_recon_snapshot_cache", dict).get(("list_callbacks", "all"))
    for row in snapshots if isinstance(snapshots, list) else []:
        if isinstance(row, Mapping):
            callbacks.add(_callback(row.get("id")))
            hosts.add(_name(row.get("host")))
            principal(row.get("user"))
    for foothold in attr("_engagement_footholds", list):
        callbacks.add(_callback(getattr(foothold, "callback_id", "")))
        host = _name(getattr(foothold, "host", ""))
        forest = _name(getattr(foothold, "forest", ""))
        hosts.add(host)
        domains.add(forest)
        if host and forest and "." not in host:
            hosts.add(f"{host}.{forest}")
        principal(getattr(foothold, "identity", ""))
    for hop in ledger_hops:
        target = _name(getattr(hop, "target", ""))
        if _encoded(target):
            # A structured target is never one name; only a supported achieved row contributes its host.
            identity = _capability_host(hop)
            if identity:
                hosts.add(identity[0])
                domains.add(identity[1])
        else:
            (domains if "." in target and "\\" not in target and "@" not in target else hosts).add(target)
        evidence = getattr(hop, "evidence", None)
        if isinstance(evidence, Mapping):
            tasks.update(_items(evidence.get(key) for key in ("mythic_task_id", "task_id", "display_id")
                                if evidence.get(key) is not None))
    for fact in ledger_facts:
        fact_hosts, fact_domains, fact_objects = _fact_names(str(getattr(fact, "predicate", "") or ""))
        hosts.update(fact_hosts)
        domains.update(fact_domains)
        objects.update(fact_objects)
    for cache in ("_task_source_request_ids", "_task_output_record_cache", "_task_output_cache"):
        tasks.update(str(key) for key in attr(cache, dict))
    last_task = getattr(mythic_client, "_last_issued_task_display_id", None)
    if isinstance(last_task, (int, str)) and str(last_task).strip():
        tasks.add(str(last_task).strip())
    last_callback = getattr(mythic_client, "_last_issued_callback_id", None)
    if isinstance(last_callback, (int, str)):
        callbacks.add(_callback(last_callback))
    for row in attr("_cred_cache", list):
        if isinstance(row, Mapping) and row.get("id") is not None:
            credentials.add(str(row.get("id")))
    for reference in attr("_credential_reference_bindings", dict).values():
        match = _REFERENCE_RE.match(str(reference))
        if match:
            credentials.add(match.group(2))
    bound = _callback(bound_callback)
    if bound:
        callbacks.add(bound)
    loaded: dict[str, tuple[str, ...]] = {}
    for key, cached in attr("_callback_command_surface_cache", dict).items():
        surface = cached[1] if isinstance(cached, tuple) and len(cached) == 2 else None
        if isinstance(surface, list):
            loaded[_callback(key)] = tuple(str(row.get("cmd") or "").strip() for row in surface
                                           if isinstance(row, Mapping) and str(row.get("cmd") or "").strip())
    return KnownScope(
        operator_input=str(operator_input or ""),
        operator_target_inputs=tuple(item for item in operator_target_inputs or ()
                                     if isinstance(item, OperatorTargetInput)),
        bound_callback=bound,
        callbacks=frozenset(callbacks - {""}),
        hosts=frozenset(hosts - {""}),
        domains=frozenset(domains - {""}),
        principals=frozenset(principals - {""}),
        tasks=frozenset(tasks - {""}),
        credentials=frozenset(credentials - {""}),
        objects=frozenset(objects - {""}),
        loaded_commands=loaded,
    )


def loaded_command(brief: HandoffBrief, scope: KnownScope) -> str | None:
    """The brief's command as its callback loads it (the issue path's own match), "" when the callback's loaded
    commands are known and it is not among them, or None when they are not known."""
    surface = scope.loaded_commands.get(brief.callback_display_id)
    if surface is None:
        return None
    return canonical_command_name([{"cmd": name} for name in surface], brief.command)


def validate_brief(brief: HandoffBrief, *, worker: str, require_scope: bool, scope: KnownScope,
                   worker_tools: Iterable[str] | None = None, candidate_bound: bool = False) -> tuple[str, ...]:
    """Return one error per failing field; empty when the brief may be dispatched. A `candidate_bound` step's
    candidate decides what it acts on, so its targets are neither required nor checked."""
    errors: list[str] = []
    unknown = [name for name in brief.allowed_capabilities if name not in {*catalog_names(), CONTROL_PLANE}]
    if unknown:
        errors.append(f"allowed_capabilities: {', '.join(unknown)} is not a catalog procedure; name the step's "
                      "guarded tools in allowed_tools for work outside the catalog")
    if brief.allowed_capabilities and brief.allowed_tools:
        errors.append("name either allowed_capabilities or allowed_tools for a step, not both")
    procedures = [name for name in brief.allowed_capabilities if name in catalog_names()]
    if procedures and worker_tools is not None and PROCEDURE_TOOL not in set(worker_tools):
        errors.append(f"allowed_capabilities: {', '.join(procedures)} runs through `{PROCEDURE_TOOL}`, which {worker} "
                      "cannot run here; send a catalog procedure to the worker that runs it")
    if worker_tools is not None:
        unknown = [name for name in brief.allowed_tools if name not in set(worker_tools)]
        if unknown:
            errors.append(f"allowed_tools: {', '.join(unknown)} is not a guarded tool of {worker}")
    if brief.candidate_ref and (not brief.allowed_capabilities or brief.control_plane_only
                                or set(brief.allowed_capabilities) & BRIEF_COMPILED_PROCEDURES):
        errors.append("candidate_ref: only a catalog procedure step other than graph collection selects a candidate")
    if CONTROL_PLANE in brief.allowed_capabilities and not brief.control_plane_only:
        errors.append(f"allowed_capabilities: `{CONTROL_PLANE}` cannot be combined with other classes")
    raw_step = worker in TARGET_FACING_WORKERS and RAW_TASK_TOOL in brief.allowed_tools
    if brief.command and not raw_step:
        errors.append(f"command: only a {', '.join(sorted(TARGET_FACING_WORKERS))} step whose allowed_tools include "
                      f"`{RAW_TASK_TOOL}` names a command")
    elif brief.command:
        errors.extend(_command_errors(brief, scope, worker_tools))
    if require_scope and worker in TARGET_FACING_WORKERS:
        missing = ["expected_result"] if not brief.expected_result else []
        if not brief.control_plane_only:
            missing = [name for name, value in (
                ("callback_display_id", brief.callback_display_id or brief.untargeted),
                ("targets", brief.targets or candidate_bound or brief.untargeted),
                ("allowed_capabilities or allowed_tools", brief.allowed_capabilities or brief.allowed_tools),
                ("command", brief.command or RAW_TASK_TOOL not in brief.allowed_tools),
            ) if not value] + missing
        if missing:
            errors.append(
                f"missing required field(s): {', '.join(missing)}; a supervised {worker} step must name its "
                "callback, targets, what its one guarded action may use (catalog procedures or tools), the one "
                f"payload command it runs when its allowed_tools include `{RAW_TASK_TOOL}`, and its "
                f"expected result (a step whose allowed_tools are only {untargeted_tools_text()} acts on no callback "
                f"or target and names neither), or set allowed_capabilities to [`{CONTROL_PLANE}`] for a step that "
                "only reads Mythic or BloodHound records" + (_loaded_listing(brief, scope) if "command" in missing else "")
            )
    if brief.callback_display_id:
        if scope.bound_callback and brief.callback_display_id != scope.bound_callback:
            errors.append(
                f"callback_display_id: {brief.callback_display_id} is not callback {scope.bound_callback}, "
                "the one this request is bound to"
            )
        elif brief.callback_display_id not in scope.callbacks:
            errors.append(
                f"callback_display_id: callback {brief.callback_display_id} is not one Sage has observed; "
                f"list callbacks first with a `{CONTROL_PLANE}` step"
            )
    unrequested = [] if candidate_bound else [target for target in brief.targets if not scope.names_target(target)]
    if unrequested:
        hosts_in_known_domains = [target for target in unrequested if _host_in_known_domain(_name(target), scope)]
        guidance = ""
        if hosts_in_known_domains:
            # A domain being requested or known does not name the hosts in it. Say what grounds such a host, so the
            # Supervisor runs that discovery instead of re-sending the same target.
            guidance = (
                f"; {', '.join(hosts_in_known_domains)} lies in a known domain but no observation names it: a host "
                "becomes a target only after a read-only Mythic or BloodHound discovery observes it (a domain "
                "controller, once that domain's graph is collected, is recorded as `domain-controller:<host>:"
                "<domain>`); run that discovery first rather than re-sending this target"
            )
        errors.append(
            f"targets: {', '.join(unrequested)} named neither in the operator's request nor in "
            f"engagement state; a step may act only on requested or observed targets{guidance}"
        )
    for reference in brief.inputs_by_reference:
        match = _REFERENCE_RE.match(reference)
        if not match:
            errors.append(f"inputs_by_reference: `{reference}` is not `task:<id>` or `cred:<id>`")
        elif (scope.tasks if match.group(1) == "task" else scope.credentials).isdisjoint({match.group(2)}):
            errors.append(f"inputs_by_reference: `{reference}` does not resolve to a record Sage holds")
    return tuple(errors)


def _command_errors(brief: HandoffBrief, scope: KnownScope, worker_tools: Iterable[str] | None) -> list[str]:
    """Why a raw step's command cannot be its one payload command: it names a tool or a catalog procedure, or its
    callback's known loaded commands do not include it. An unknown list leaves the last check to task preparation."""
    name = brief.command.casefold()
    tools = {RAW_TASK_TOOL, *UNTARGETED_TOOLS, *(worker_tools or ())}
    if name in {tool.casefold() for tool in tools}:
        return [f"command: `{brief.command}` is a tool, not a payload command; name the one command the step runs "
                f"through `{RAW_TASK_TOOL}`" + _loaded_listing(brief, scope)]
    if name in {item.casefold() for item in catalog_names()}:
        return [f"command: `{brief.command}` is a catalog procedure; name it in allowed_capabilities instead"
                + _loaded_listing(brief, scope)]
    if brief.callback_display_id and loaded_command(brief, scope) == "":
        return [f"command: `{brief.command}` is not loaded on callback {brief.callback_display_id}; name a command "
                "loaded there" + _loaded_listing(brief, scope)]
    return []


def _loaded_listing(brief: HandoffBrief, scope: KnownScope) -> str:
    """For a refused raw step's command: `; loaded on callback N: a, b, ...`, the names the step's callback loads as
    the issue path's live lookup last read them, sorted and nothing else; "" when that list is not known. It only
    informs the Supervisor's next brief, which `loaded_command` still checks."""
    surface = scope.loaded_commands.get(brief.callback_display_id) if brief.callback_display_id else None
    if not surface:
        return ""
    return f"; loaded on callback {brief.callback_display_id}: {', '.join(sorted(set(surface)))}"


def _host_in_known_domain(name: str, scope: KnownScope) -> bool:
    """Guidance only, never admission: a domain the operator named (now or earlier) does not name its hosts."""
    label, _, domain = name.partition(".")
    return bool(label and domain and "." in domain and (
        domain in scope.domains or _named_in(domain, scope.operator_input)
        or scope.operator_target_source(domain) is not None))


def operator_target_sources(brief: HandoffBrief, scope: KnownScope) -> list[dict[str, Any]]:
    """For each brief target that only an earlier operator input names, that input's request and revision.

    Targets the current input or observed state already names are omitted, so a pass caused by existing state is
    distinguishable from one that needed the earlier mention. Carries no input text."""
    sources = []
    for target in brief.targets:
        if scope.names_current(target):
            continue
        source = scope.operator_target_source(target)
        if source is not None:
            sources.append({"target": target, "request_id": source.request_id, "revision": source.revision})
    return sources


def render_scope(brief: Mapping[str, Any] | None, *, candidate_bound: bool = False) -> str:
    """The step's enforced scope, as Sage tells the worker before its step; empty when the brief sets none.

    Only what Sage enforces is rendered: what the one guarded action may use, and the validated callback and
    targets (none for a `candidate_bound` step, whose targets are only recorded). The Supervisor's free-text fields
    stay out of this Sage-authored block.
    """
    if not isinstance(brief, Mapping):
        return ""
    capabilities = [str(item) for item in brief.get("allowed_capabilities") or [] if str(item).strip()]
    tools = [str(item) for item in brief.get("allowed_tools") or [] if str(item).strip()]
    callback = str(brief.get("callback_display_id") or "").strip()
    if capabilities == [CONTROL_PLANE]:
        rule = ("This step only reads Mythic or BloodHound records: it takes no guarded action, and any guarded "
                "call is removed before an approval card and ends the step.")
    elif capabilities:
        example = json.dumps({"capability": capabilities[0], "callback_id": callback or "<callback id>"})
        allowed = ("only `execute_capability`, for " + ", ".join(f"`{name}`" for name in capabilities)
                   + f". Sage runs each as one procedure; name it in the call, e.g. action={example}. "
                   "Sage fills in the context it already holds (your foothold identity and graph-derived "
                   "facts), so you need not restate them. If a procedure needs an input Sage does not hold, "
                   "it tells you which one — supply it or obtain it, and do not invent a value.")
    elif tools:
        allowed = "only " + ", ".join(f"`{name}`" for name in tools)
    else:
        return ""
    command = str(brief.get("command") or "").strip() if RAW_TASK_TOOL in tools else ""
    if command:
        allowed += (f"; a `{RAW_TASK_TOOL}` call runs only the command `{command}`, with the arguments you write "
                    "for it")
    if capabilities != [CONTROL_PLANE]:
        rule = (f"Its one guarded action may use {allowed}. Any other guarded call{' or command' if command else ''} "
                "is removed before an approval card and ends the step.")
    lines = ["<step_scope>", f"Sage checks this step against its brief. {rule}"]
    if callback:
        lines.append(f"Callback: {callback}.")
    if command:
        lines.append(f"Command: {command}.")
    targets = [] if candidate_bound else [str(item) for item in brief.get("targets") or [] if str(item).strip()]
    if targets:
        lines.append("Targets: " + json.dumps(targets, ensure_ascii=False) + ".")
    lines.append("</step_scope>")
    return "\n".join(lines)


def restatement(instruction: str, operator_input: str) -> float:
    """Share of the assignment's words that repeat the operator input. A metric only; never a reason to reject."""
    words = [word for word in _WORD_RE.findall(str(instruction or "").casefold()) if len(word) > 2]
    if not words:
        return 0.0
    source = set(_WORD_RE.findall(str(operator_input or "").casefold()))
    return round(sum(word in source for word in words) / len(words), 3)


def scope_signature(allowed_capabilities: Iterable[Any] = (), allowed_tools: Iterable[Any] = (),
                    command: Any = "") -> str:
    """A stable identity for a step's execution scope, so re-sending the SAME scope is detectable.

    Keyed on the scope the Supervisor chose: its tools or procedures and, for a raw step, the command its brief names
    (letter case ignored). Choosing another command is a new scope and resets nothing, while repeating a scope that
    keeps failing at execution is the stuck loop.
    """
    tools = sorted(str(item) for item in (allowed_tools or ()))
    if tools:
        named = command_name(command).casefold()
        return "tools:" + ",".join(tools) + (f";command:{named}" if named else "")
    caps = sorted(str(item).casefold() for item in (allowed_capabilities or ()))
    if caps:
        return "capabilities:" + ",".join(caps)
    return ""


def _event_meta(event: Any, key: str) -> str:
    for name, value in getattr(event, "metadata", ()) or ():
        if name == key:
            return str(value)
    return ""


def _failing_tail(events: Iterable[Any], signature: str) -> list[Any]:
    """The request's latest scope rejections that all refused `signature`, newest first."""
    tail = []
    for event in reversed(tuple(events)):
        if not signature or _event_meta(event, "scope_signature") != signature:
            break
        tail.append(event)
    return tail


def scope_resend_exhausted(events: Iterable[Any], signature: str) -> bool:
    """Whether re-sending `signature` unchanged would only fail again at execution.

    A scope whose own action named an excluded capability is wrong as it stands, so one such rejection ends it. A
    worker calling a tool its step does not offer is a deviation the same scope may retry once; a second ends it.
    Rejections recorded without a kind count as wrong scopes."""
    tail = _failing_tail(events, signature)
    if not tail:
        return False
    return len(tail) >= REJECTIONS_BEFORE_STOP or any(_event_meta(event, "kind") != "not_offered" for event in tail)


def refused_proposals(events: Iterable[Any], signature: str, *, worker: str, callback: str) -> list[dict[str, str]]:
    """The proposals refused under `signature` in the same failing tail `scope_resend_exhausted` reads, from
    `worker`'s steps on `callback` only, oldest first and without repeats.

    Each is the display-safe identity Sage recorded at the refusal (tool, command or capability, form, callback) and
    the refused scope. Events are request-local, so an older request never supplies one."""
    found: list[dict[str, str]] = []
    for event in reversed(_failing_tail(events, signature)):
        if _event_meta(event, "worker") != worker or _event_meta(event, "step_callback") != str(callback or ""):
            continue
        proposal = {key: _event_meta(event, f"proposal_{key}") for key in ("tool", "action", "form", "callback")}
        proposal["scope"] = signature
        if proposal["tool"] and proposal not in found:
            found.append(proposal)
    return found


def rejection_count(events: Iterable[Any]) -> int:
    """Consecutive brief rejections at the end of a request's brief events."""
    count = 0
    for event in events:
        count = count + 1 if getattr(event, "phase", "") == "rejected" else 0
    return count
