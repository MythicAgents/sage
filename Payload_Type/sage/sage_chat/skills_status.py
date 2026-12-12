"""`/skills`: what a new chat would load from the configured skill directories, without a model call.

Shows each package's source label, name, digest prefix, provenance and review state, and why any package is not
available. It never shows package text, an absolute path or key material. Rejected directories appear by name only
when the name is a valid skill name.
"""

from __future__ import annotations

from typing import Any

try:
    from ai.langgraph import skill_packages as sp
except ImportError:  # pragma: no cover
    from ..ai.langgraph import skill_packages as sp  # type: ignore


def _status(package: "sp.SkillPackage") -> str:
    if package.admitted and package.listed:
        return "available"
    if package.provenance == sp.TAMPERED:
        return f"refused: {package.reason}"
    if package.review == sp.REVIEW_REQUIRED:
        return "waiting for review"
    return package.reason or "not available"


def _session_note(model: Any, catalog: "sp.SkillCatalog") -> str:
    session = getattr(model, "_skill_catalog", None) if model is not None else None
    if not isinstance(session, sp.SkillCatalog):
        return ""
    current = {(p.source, p.name, p.digest) for p in catalog.listed}
    running = {(p.source, p.name, p.digest) for p in session.listed}
    if current == running:
        return "This chat uses the same skills."
    return ("This chat started with different skill files and keeps them. Start a new chat to use the skills "
            "listed here.")


def render_skills_status(model: Any = None, *, catalog: "sp.SkillCatalog | None" = None) -> str:
    catalog = sp.load_catalog_from_env() if catalog is None else catalog
    rows = ["**Sage skills**", ""]
    if catalog.sources:
        labels = ", ".join(f"`{source.label}`" for source in catalog.sources)
        rows.append(f"Skill folders: {labels}. A new chat loads what this table shows; a running chat keeps the "
                    "skills it started with.")
    else:
        rows.append("No skill folder is configured.")
    for label, error in (("Skill folders", catalog.config_error), ("Trust file", catalog.trust_error),
                         ("Reviews file", catalog.reviews_error)):
        if error:
            rows.append(f"{label}: unusable ({error}); it is ignored.")
    note = _session_note(model, catalog)
    if note:
        rows.append(note)

    rows.append("")
    if catalog.packages:
        rows.extend(["| Source | Skill | Digest | Provenance | Review | Status |",
                     "| --- | --- | --- | --- | --- | --- |"])
        for package in catalog.packages:
            rows.append(f"| `{package.source}` | `{package.name}` | `sha256:{package.digest_prefix}` | "
                        f"{package.provenance} | {package.review} | {_status(package)} |")
    else:
        rows.append("No operator skill packages were found.")

    if catalog.rejected:
        rows.extend(["", "**Not loaded**", "", "| Source | Folder | Reason |", "| --- | --- | --- |"])
        for item in catalog.rejected:
            rows.append(f"| `{item.source}` | `{item.display_name}` | {item.reason} |")

    waiting = [p for p in catalog.packages if p.review == sp.REVIEW_REQUIRED]
    if waiting:
        rows.extend(["", "To approve a package after reading every file in it, add its line under `reviews:` in "
                         "the reviews file (`reviews.yaml` in the first skill folder by default):", "", "```yaml",
                     "reviews:"])
        rows.extend(sp.review_line(package) for package in waiting)
        rows.append("```")

    if catalog.first_party:
        counts: dict[str, int] = {}
        for package in catalog.first_party:
            counts[package.source] = counts.get(package.source, 0) + 1
        rows.extend(["", "**Built into Sage** (served by Sage's own tools, not loaded as skills)", "",
                     "| Source | Packages | Provenance |", "| --- | --- | --- |"])
        for source, count in counts.items():
            rows.append(f"| `{source}` | {count} | {sp.BUNDLED} |")
    return "\n".join(rows)
