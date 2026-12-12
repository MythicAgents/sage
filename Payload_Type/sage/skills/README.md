# Skills

Put operator skill packages here, one folder per skill, in the
[Agent Skills](https://agentskills.io/specification) format: `SKILL.md` with `name` and `description` in its
YAML header, plus any `references/`, `assets/` or `scripts/` it brings. The folder name must equal the `name`.

Sage reads skills as knowledge only. It never runs a skill's scripts, and a skill's `allowed-tools` grants
nothing. A skill reaches the model only after it is approved in `reviews.yaml` (or signed by a key that
`trust.yaml` lists as `official`). Type `/skills` in a Sage chat to see what a new chat would load, each
package's digest and provenance, and the exact `reviews.yaml` line that approves a package waiting for review.

A running chat keeps the skills it started with; start a new chat after changing a skill.
A Mythic reinstall replaces this folder: download your skills, `trust.yaml` and `reviews.yaml` first.
