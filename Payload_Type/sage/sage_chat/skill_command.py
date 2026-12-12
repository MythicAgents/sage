"""`/skill <name> <request>`: parse Mythic's invocation and resolve the name before any model turn.

Mythic accepts `/skill` because Sage declares it, and hands Sage the line split once: the command name, and the rest of
the line as the argument, trimmed at both ends with inner newlines kept (`operator_alias.go`). The skill name is the
argument's first whitespace-separated field and the request is everything after it. Only the exact listed name or
`<source>/<name>` resolves (`SkillCatalog.resolve`); anything else ends the request with a fixed message.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

try:
    from ai.langgraph import skill_packages as sp
except ImportError:  # pragma: no cover
    from ..ai.langgraph import skill_packages as sp  # type: ignore

SKILL_COMMAND = "skill"


@dataclass(frozen=True)
class SkillCommand:
    """One parsed `/skill` line: the name as typed, the request text, and the package it resolved to."""

    name: str = ""
    request: str = ""
    package: "sp.SkillPackage | None" = None
    refusal: str = ""


def is_skill_command(slash: Any) -> bool:
    return slash is not None and str(getattr(slash, "Name", "") or "").lower().lstrip("/") == SKILL_COMMAND


def resolve_skill_command(slash: Any, catalog: "sp.SkillCatalog", *, resolve: Any = None) -> SkillCommand:
    """Parse the invocation and resolve its name against ``catalog`` (``resolve`` overrides the lookup, for a
    running session that must also be able to load it). A refusal is the fixed text to end the request with."""
    try:
        from ai.langgraph import skill_activation as sa
    except ImportError:  # pragma: no cover
        from ..ai.langgraph import skill_activation as sa  # type: ignore

    parts = str(getattr(slash, "Argument", "") or "").strip().split(None, 1)
    if len(parts) != 2 or not parts[1].strip():
        return SkillCommand(refusal=sa.SKILL_COMMAND_USAGE)
    name, request = parts[0], parts[1].strip()
    package = (resolve or catalog.resolve)(name)
    if package is None:
        return SkillCommand(name=name, refusal=sa.skill_command_refusal(catalog, name))
    return SkillCommand(name=name, request=request, package=package)
