# Sage Repo-Local Skills — Index

**Tool-agnostic.** These skills are self-contained operational workflows usable by **any** coding assistant
(Claude Code, Codex, Grok, …) or a human operator — they are plain directories of scripts + a `SKILL.md`, not
tied to any one tool's skill-loading mechanism. This `skills/` directory is the **source of truth** for Sage
operational tooling (per `CLAUDE.md` / `AGENTS.md`); do **not** put helper scripts in `Plans/`.

**How to use:** find the skill below, then read its `skills/<name>/SKILL.md` for full usage and run its
`scripts/`. Each `SKILL.md` frontmatter has a `description:` that states exactly when to use it.

| Skill | Purpose | Primary entry |
|-------|---------|---------------|
| **sage-goad-reset** | Full GOAD lab reset + readiness: archive Mythic's records and Sage/Phoenix runtime DBs into one folder per reset, move old archives to another drive, reset Docker-Mythic, reset/verify Ludus GOAD, wipe/check BloodHound, restart local Sage, preflight before a solve. | `scripts/sage_restart.sh`, `scripts/archive_reset_evidence.py`, `scripts/archive_runtime_dbs.py`, `scripts/offload_history.py`, `scripts/ludus.py`, `scripts/bh_reset.py` |
| **sage-callback-bootstrap** | Post-Mythic-reset Sage chat/foothold bootstrap: verify native chat, create Apollo or import retained footholds, run readiness, rediscover Apollo. | `scripts/bootstrap_payloads.py` |
| **sage-k3s-range** | Lifecycle of the one bound Ludus range for the single-node K3s CTF fixture with a Poseidon callback: read-only preflight and baseline, then create, configure, deploy, node-only snapshot and rollback, and power; installing its provisioning role (`ludus/poseidon-kubernetes/ansible/roles/sage_poseidon_k3s`); on the node, a fixture layout, pod egress, the ceded pod's ACL entries, reach inventory and `/host` mount set, fresh CTF fragments and the Poseidon staging; and one reset/readiness entry point that restores a registered snapshot and ends in a newly observed Poseidon callback with one run record. Refuses every other range. **Its `references/new-ludus-range.md` is required reading before creating any Ludus range.** | `scripts/k3s_range.py`, `scripts/k3s_reset.py`, `scripts/k3s_fixture.py` |
| **sage-foothold-launch** | Create a batch-logon Apollo foothold from a genuinely downloadable Mythic payload. Use only when the operation accepts a batch token; staged interactive snapshots use `launch-existing`. | `scripts/foothold_launch.py` |
| **sage-mythic-payload-deploy** | Authoritative snapshot-to-bootstrap decision table plus Mythic payload deploy and pre-staged interactive `launch-existing` workflows. | `scripts/deploy_payload_via_ludus.py`, `scripts/launch_apollo_foothold.sh` |
| **sage-live-runner** | Native Mythic v4 Sage chat runs and monitoring with a fresh locked channel per one-shot solve. | `scripts/native_chat.py` |
| **sage-chat-sessions** | Create and drive multi-turn conversation/supervised channels: create a channel, send first + subsequent prompts (idle-gated) into one channel, inspect its contents. Assisted-mode counterpart to the auto one-shot runner. Also runs a supervised evaluation battery with a scripted operator that decides every card by a written rule, and grades those runs by code and pools them into pass^k. Reports per-milestone rates by runtime build and where failed steps stopped. | `scripts/chat_sessions.py`, `scripts/supervised_battery.py`, `scripts/grade_battery.py`, `scripts/battery_outcomes.py` |
| **sage-conversation-control** | Repeated configured-model perturbation trials for the frozen native-chat conversation-control constitution, with pass^k and event/terminal scoring. | `scripts/run_model_trials.py` |
| **sage-eval-gauge** | Ground-truthed capability gauges, including the maintained Trust Walker Sage-vs-raw matched pilot with independent outcome/lifecycle reporting. | `scripts/run_trust_walker_pilot.py`, `scripts/orchestrate.py` (+ `Payload_Type/sage/ai/hillclimb/`) |
| **sage-focused-capability-tests** | Offline suites and [inert operator/reporting diagnostics](../docs/development/HUMAN_LED_EVAL.md), narrow live/semi-live capability checks (ADCS / DCSync / GPO / LAPS / Kerberos), and the fixed-content Slack findings-delivery probe. | `scripts/run_offline_suite.py`, `scripts/run_operator_prompt_matrix.py`, `scripts/build_capability_smoke.py`, `scripts/run_focused_*.py`, `scripts/probe_slack_findings_webhook.py` |
| **sage-trace-analysis** | Read-only forensics: mine historical failures, inspect Phoenix spans, backfill task IDs, audit solve steps, diagnose ingestion/file/output behavior. | `scripts/mine_failures.py`, `scripts/step_audit.py` |
| **sage-decision-replay** | Decision replay benchmark: extract recorded Supervisor handoffs from runtime archives, re-send each recorded input to a chosen model and prompt, and score every answer through Sage's own handoff consumer; A/A MDE, model ranking, headroom. | `scripts/extract.py`, `scripts/score.py`, `scripts/analyze.py` |
| **sage-trajectory-learning** | Convert retained runs into normalized `state → action → observation → verifier → repair` records; label repeated blocker classes; replay repair-policy decisions. | see `SKILL.md` (module CLI) |
| **sage-artifact-retention** | Keep high-value Sage contracts, handoffs, reviews, transcripts, and evidence in private project-local history; warn when durable artifacts remain only in `/tmp`. | `scripts/artifact_retention.py`, `scripts/retention_guard.py` |
| **sage-architecture-governor** | Scoped approval for actual architecture/authority changes and prompt edits; proportionate verification for ordinary development measurements. | `scripts/open_gate.py`, `scripts/check_arch_budget.py` |
| **sage-forge-ops** | Sage-specific Forge/Codex helper automation. Sage offensive-security code must use the cyber-capable model that `scripts/sage_forge.sh` pins; do not change global Forge defaults from here. | `scripts/sage_forge.sh` |
| **sage-canary-attestation** | Independently attest a bounded native Mythic canary by reconstructing the run from Mythic's own records with a read-only Spectator credential, then diffing them against the frozen conversation-case expected trace — a verdict that does not trust the driver's own manifest. | `scripts/attest_canary.py`, `scripts/egress_probe.py` |
| **sage-skill-packages** | Inspect, sign and verify operator skill packages offline with Sage's own loader: digest, inventory, `trust.yaml` public key, detached signature, and the `reviews.yaml` line `/skills` asks for. | `scripts/skill_package.py` |
| **phoenix-traces** | Read-only analysis of Sage's Phoenix/OpenInference trace store: latest run, per-call token usage, errors, tool-call frequency, and before/after trace comparison. Opens the DB read-only, so it is safe during a live run. | `analyze.ts` (no `scripts/` dir — see note below) |

The focused-capability workflow includes [source-review discovery and its preparation lessons](sage-focused-capability-tests/references/source-review-discovery.md).

> Keep this index in sync when adding/removing a skill: a skill is a directory under `skills/` with a `SKILL.md`
> (frontmatter `name` + `description`) and a `scripts/` directory. Update the row here when you add one.
>
> `phoenix-traces` is the one skill whose entry point is a top-level `analyze.ts` rather than a `scripts/`
> directory; that is a deviation from the convention above, not a licence to add more. It lives here rather
> than in the gitignored `.claude/skills/` so it is tracked, present in every clone, and one source both
> assistants link to.
>
> If you move a skill in or out of here, **its depth changes and relative paths move with it.** `analyze.ts`
> resolved its default database with `../../../`, correct at three levels deep and wrong at two. Run the skill
> after any such move; a file that still parses is not a file that still works.
