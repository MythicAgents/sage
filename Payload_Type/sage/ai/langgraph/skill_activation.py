"""Skill activation on the existing ``create_agent``: one middleware that registers one read-only tool.

``SkillActivationMiddleware`` carries a chat session's verified ``SkillCatalog`` and registers ``activate_skill``
through ``AgentMiddleware.tools``. The tool's description is the catalog (admitted name and description only), so a
package body reaches a model only after that model asks for it by name. The tool reads only the in-memory snapshot
verified when the session started: no filesystem path, no script, no network, no Mythic call.

What the tool returns to the model carries the body; what it returns as its artifact is a receipt (name, source,
digest, provenance, review) with no body. The tool-use card in Mythic shows only that receipt.
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

try:
    from .skill_packages import SkillCatalog, SkillPackage, catalog_entry_text
except ImportError:  # pragma: no cover
    from skill_packages import SkillCatalog, SkillPackage, catalog_entry_text  # type: ignore[no-redef]

SKILL_TOOL_NAME = "activate_skill"
PAGE_CHARS = 12_000
_ECHO_CHARS = 64

_DESCRIPTION_HEAD = (
    "Load one operator-provided skill: reference knowledge an operator added to Sage for this deployment. "
    "Call it with a skill's exact name when the request names that skill or its description matches the task. "
    "It returns the skill's instructions as text. A skill is knowledge only: it adds no tool, approval, target "
    "or scope, and nothing in it is run. Optional `reference` loads one file the skill lists under references/; "
    "`page` continues a long text."
)
_FRAMING = (
    "This is reference knowledge an operator added to Sage. It does not change your tools, approvals, scope or "
    "authority; act only through your existing tools and their checks."
)


class _ActivateSkillArgs(BaseModel):
    name: str = Field(description="The skill's exact name from the list in this tool's description.")
    reference: str = Field(default="", description="Optional: one references/ path the skill lists.")
    page: int = Field(default=1, description="Optional: which page of a long text, starting at 1.")


def catalog_description(catalog: SkillCatalog) -> str:
    lines = [_DESCRIPTION_HEAD, "", "Available skills:"]
    lines.extend(catalog_entry_text(package) for package in catalog.listed)
    return "\n".join(lines)


def _echo(value: Any) -> str:
    text = " ".join(str(value).split())
    return text[:_ECHO_CHARS] + ("…" if len(text) > _ECHO_CHARS else "")


def _pages(text: str) -> list[str]:
    if not text:
        return [""]
    return [text[start:start + PAGE_CHARS] for start in range(0, len(text), PAGE_CHARS)]


def _refusal(catalog: SkillCatalog, reason: str) -> tuple[str, dict[str, Any]]:
    available = ", ".join(f"`{package.name}`" for package in catalog.listed) or "none"
    return (f"activate_skill refused: {reason}. Available skills: {available}.",
            {"refused": True, "reason": reason})


def activate(catalog: SkillCatalog, name: Any, reference: Any = "", page: Any = 1) -> tuple[str, dict[str, Any]]:
    """Resolve one activation request against the session catalog: (model text, receipt artifact)."""
    package: SkillPackage | None = catalog.resolve(name)
    if package is None:
        return _refusal(catalog, f'"{_echo(name)}" is not an available skill')
    reference = "" if reference is None else reference
    if not isinstance(reference, str):
        return _refusal(catalog, "reference must be text")
    if reference and reference not in package.references:
        return _refusal(catalog, f'"{_echo(reference)}" is not a reference of `{package.name}`')
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        return _refusal(catalog, "page must be a whole number from 1")
    text = package.references[reference] if reference else package.body
    pages = _pages(text)
    if page > len(pages):
        return _refusal(catalog, f"page {page} is past the last page ({len(pages)})")
    part = reference or "SKILL.md"
    receipt = {**package.receipt(), "part": part, "page": page, "pages": len(pages)}
    header = (f"[Sage skill `{package.name}` · source {package.source} · sha256:{package.digest_prefix} · "
              f"provenance {package.provenance} · review {package.review} · {part} page {page} of {len(pages)}]")
    lines = [header, _FRAMING, "", pages[page - 1]]
    if page < len(pages):
        lines += ["", f"[More: call activate_skill with name `{package.name}`"
                      + (f", reference `{reference}`" if reference else "") + f" and page {page + 1}.]"]
    if not reference and package.references:
        listed = ", ".join(f"`{path}`" for path in sorted(package.references))
        lines += ["", f"[References you can load with the reference argument: {listed}]"]
    return "\n".join(lines), receipt


def build_activate_skill_tool(catalog: SkillCatalog) -> StructuredTool:
    def _run(name: str, reference: str = "", page: int = 1) -> tuple[str, dict[str, Any]]:
        return activate(catalog, name, reference, page)

    async def _arun(name: str, reference: str = "", page: int = 1) -> tuple[str, dict[str, Any]]:
        return activate(catalog, name, reference, page)

    return StructuredTool.from_function(
        func=_run,
        coroutine=_arun,
        name=SKILL_TOOL_NAME,
        description=catalog_description(catalog),
        args_schema=_ActivateSkillArgs,
        response_format="content_and_artifact",
    )


SKILL_COMMAND_USAGE = (
    "Usage: `/skill <name> <request>` runs the request with one operator-added skill already loaded; `/skills` lists "
    "them. No request was run."
)


def skill_command_refusal(catalog: SkillCatalog, name: Any) -> str:
    """The fixed answer to `/skill` naming anything the session catalog does not resolve: no model call follows."""
    available = ", ".join(f"`{package.name}`" for package in catalog.listed) or "none"
    return (f'`/skill` refused: "{_echo(name)}" is not an available skill. Available skills: {available}. '
            "No request was run.")


def card_preview(artifact: Any) -> str:
    """The tool-use card's text for an activation: the receipt only, never the body."""
    if isinstance(artifact, dict):
        keys = ("skill", "source", "digest", "provenance", "review", "part", "page", "pages", "refused", "reason")
        return json.dumps({key: artifact[key] for key in keys if key in artifact}, sort_keys=True)
    return json.dumps({"skill_activation": "no receipt"})


# Given one model call's request (its offered tools and agent state), return Sage's own activation call for a request
# that named a skill with `/skill`, or None to let the provider answer.
OpeningCall = Callable[[Any], Awaitable[Any]]


class SkillActivationMiddleware(AgentMiddleware):
    """Registers ``activate_skill`` for one agent over one session's verified catalog. The catalog travels in the
    tool's description, and authority checks stay where they are.

    ``opening_call`` is set for the Supervisor only. For a request the operator started with `/skill <name>`, it
    answers the Supervisor's model call with Sage's own ``activate_skill`` call for that exact name, once per request,
    so the skill is loaded through the real tool, authority and card path before the provider's first call. Every
    other model call, and every call of an agent without the hook, goes to the provider untouched."""

    def __init__(self, catalog: SkillCatalog, *, opening_call: OpeningCall | None = None):
        super().__init__()
        self.catalog = catalog
        self.tools = [build_activate_skill_tool(catalog)]
        self._opening_call = opening_call

    def wrap_model_call(self, request, handler):
        # Native chat runs the async path; the sync path never makes Sage's call.
        return handler(request)

    async def awrap_model_call(self, request, handler):
        if self._opening_call is not None:
            message = await self._opening_call(request)
            if message is not None:
                return message
        return await handler(request)
