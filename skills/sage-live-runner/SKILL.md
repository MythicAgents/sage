---
name: sage-live-runner
description: Repo-local Sage native Mythic v4 chat execution and inspection workflow. Use for strict one-shot GOAD solves, chat readiness probes, channel/request monitoring, or legacy payload-task diagnosis.
---

# Sage Live Runner

Use from the repository root. Sage is a Mythic v4 chat container. A normal solve does not require a Sage
payload or Sage callback.

## Native Chat

Check the running chat container and reusable API token:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py inspect
```

Prepare the visible empty channel used by the next run:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py prepare
```

Run the stock strict one-shot objective through a fresh locked AI channel:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py run --autonomous --prompt 'From the current foothold, achieve administrative control of essos.local.' --timeout 5400
```

`--output-mode full` is the default and returns the complete operator-visible message record. Automated
evaluation consumers may select `--output-mode eval` to receive only the versioned, positive-allowlist runtime
evidence projection. Eval mode does not alter what Sage sees or what Mythic stores and displays.
While a request is in flight, the runner now emits JSONL request-start/progress/terminal events on stderr so
the channel ID, request ID, and evolving status are visible immediately without waiting for the terminal JSON.
The observer deadline also bounds each status query. Expiration raises `RequestWaitTimeout` (a `TimeoutError`)
and emits `request_wait_timeout`; this stops observation and does not attest that remote execution stopped.
The exception retains the last observed snapshot for private evidence capture. Cancellation or independent
quiescence verification remains a separate caller responsibility.
Pass `--manifest-path <path>` to write a redacted demo manifest that binds clean/resumed status, runtime identity,
range/snapshot context, callback/channel/request identity, tasks/proofs, and artifact hashes when those inputs are
available. Allocate that path with `sage-artifact-retention` and record it after the run; a decision-bearing demo
manifest must not live only in `/tmp`.

**`--manifest-path` has two preconditions, and both fail the run in under a second if unmet.** It
requires `--runtime-dbs-archived`, and it runs a demo-manifest preflight that requires the *whole*
shared readiness contract to be ready — including a prepared chat channel, which unlike the
`readiness` subcommand it will not waive. So a manifest-writing run needs `native_chat.py prepare`
first. Without `--manifest-path`, `run` creates its own locked channel and neither precondition
applies.

The first invocation after a full reset consumes the empty `Sage GOAD Ready` channel created by bootstrap.
Later invocations create fresh locked channels and report `chat_channel_id`, `chat_request_id`, terminal status,
and messages. A prepared channel is reused only when its stored configuration is actually `mode=auto` with
`autonomous_solve=true` and its backing token, with Sage's channel scopes, belongs to the current operation's own bot;
otherwise the run creates a fresh correctly configured channel. Fresh channels remain locked by the invoking
operator, while their backing token belongs to that bot so derived chat credentials and callback tasks are
attributed to Sage. Use `--new-channel` to
bypass a prepared channel. The helper configures autonomous mode explicitly.
New channels default to Mythic's `expanded; max=15` metadata display; an explicit caller override remains authoritative.
It resolves credentials in this order:
`MYTHIC_ADMIN_PASSWORD`, then `MYTHIC_ENV_PATH`. No checkout-name default — see `.env.example`.

Do not reuse an old channel for a seeded proof. Do not add route hints, callback IDs, hostnames, credentials, or
intermediate goals to the objective.

## Request Inspection And Transcript Export

Inspect one request without waiting, or follow it through terminal completion or a native HITL pause:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py status --request-id <id>
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py follow --latest --channel-id <channel-id>
```

`--latest` is restricted to active Sage AI channels and may be narrowed to one channel. `follow` emits the same
redacted progress heartbeats as `run` and stops at `operator_input_requested` only for an unresolved card whose
input status is exactly `pending`. Historical accepted, rejected, responded, or selected cards do not pause it.

Export a full-fidelity, ordered request transcript for offline analysis:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py transcript --request-id <id>
```

The default export is a private, manifested file under `.sage_history/<year>/<month>/transcripts/native-chat/`.
Use `--output <path>` only for an explicitly temporary or externally managed copy. The export is intentionally
operator-sensitive and is not the allowlisted evaluator projection.
Export fails closed unless the request, channel, and every returned message carry one consistent request identity.
Snapshots collect `chat_message.tool_output` separately from card metadata and previews. Before using a
snapshot in an output check, execute its actual GraphQL projection over recorded rows and pass the result
through the real consumer (`tests/test_native_chat_task_output.py`). Handcrafted responses once supplied
a field the query omitted, causing a false-negative after seven paid model calls. Full output and preview
are distinct; a matching preview cannot replace missing or different stored output.

## Supervised Canary

Create a fresh supervised, non-autonomous channel and stop at the first native approval request:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py canary --prompt 'Run pwd on callback 1.' --max-steps 20
```

The canary never reuses a prepared Auto channel and never posts an approval response. It may still perform
control-plane reads needed to construct the proposed action. Approval or rejection remains an explicit Mythic UI
action. The existing `run` command remains Auto and autonomous by default, and it **refuses without an explicit `--autonomous` acknowledgement** (exit 2) and points at `canary`. That guard exists because prose warnings like this one, and the matching one in `AGENTS.md`, do not prevent a `run` invoked as a "read-only probe" from executing a full autonomous solve against the live range.

For an explicitly authorized engineering check of real-provider invocation and same-channel memory, use
`scripts/live_model_smoke.py --live-test`. It creates one fresh supervised/non-autonomous channel, posts two
harmless nonce prompts, refuses on HITL/task/identity/trace drift, and manifests both transcripts plus its report.
It never submits an approval response.

## BHUSA Demo Helpers

Create a locked BHUSA demo channel owned by the current operation's own bot account. The helper selects or creates
that bot's API token with Sage's channel scopes, then fixes the channel metadata to supervised mode, `autonomous_solve=false`,
`policy_mode=hybrid`, `max_steps=200`, and metadata display `expanded; max=15`:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py demo-prepare
```

When a supervised request pauses on exactly one unresolved approval card, accept that exact card through Mythic's
native `chatInputResponse` mutation:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py approve-pending --request-id <id>
```

Deny exactly one unresolved approval card:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py reject-pending --request-id <id>
```

`--response '<text>'` records operator guidance as the rejection message, and the helper submits it as Mythic
action **`respond`**, not `reject`. That distinction is load-bearing: Sage's
`resume_steer_message_for_request` reads `InputResponse.Response` only on `respond`/`select` and returns `""`
for `accept`/`reject`, so a `reject` carrying text drops it silently — the agent sees only the default
`[DENIED by operator] <tool> was not executed.` Omitting `--response` sends a bare `reject`, which is the
shape that can leave the agent in a re-proposal loop. Use the bare form when deliberately exercising the
loop-guard or the post-denial path. Either form: the guarded action is never executed.

Pick one choice on a card that offers several, such as the file card of `/uploads`:

```bash
.venv/bin/python skills/sage-live-runner/scripts/native_chat.py select-pending --request-id <id> --choice <choice id>
```

`approve-pending` names no choice, so Sage treats it as Cancel on such a card. The helper refuses a choice that the
pending card does not offer.

All of these commands share one implementation and one set of fail-closed preconditions: the
selected request must be exactly `streaming`, every returned message must match that request and channel, there
must be exactly one unresolved card, and Mythic's response must echo the exact request/message IDs. None
bypasses HITL; each submits the same explicit Mythic action the UI submits, and a rejection carries the same
operator weight as an approval. Mythic's own mapping is authoritative for the action strings
(`sage_chat/hitl.py`: `accept`->`accepted`, `reject`->`rejected`).
Mythic conditionally updates only a still-pending card, but the request can become terminal between this helper's
preflight and Mythic's later request-status check. That upstream race can leave the card resolved while the
approval returns failure; the helper reports the failure and does not retry.

## Chat Restoration Check

`scripts/chat_restoration_check.py` runs the existing-chat restoration live check as ordered steps that share
one `--run-file` (keep it under `.sage_history/`), so each step survives the Sage restarts between them. Only
`readiness` (also `--readiness`) and `verify` are read-only; every other step creates channels, sends prompts,
decides cards, deploys, stops or kills the Sage container, and needs its own live authorization. Run
`readiness --callback <id>` first: it requires the callback active with `pwd` loaded, a ready container
deployment and no open chat request, and records the source identity, route, case ids and task baseline. Seed
the legacy chat before `deploy`. The step order is in the script's `--help`: recall, a post-restart proposal,
decisions queued while Sage boots (`queued`), decisions made while it is stopped followed by Continue (`down`),
and a kill after an approved task (`crash`). `verify` applies the pass rules written in the script to Mythic's
own rows; a queued case whose Continue/Stop card never appeared is reported `not run`, not passed. Sage's
database is never the proof.

`scripts/chat_in_flight_restart_check.py` checks that a message sent while the Sage container restarts is answered
once, with no restart notice, while a message the killed process had already received is still closed at startup.
`self-test` and `readiness` are read-only (`readiness --dry-run` on the base, where `sage-line check-attempt` may
refuse). `run` kills and starts the `sage` container twice (a phase probe, then the attempt), creates two
conversation channels from `--route-file` with no credential, and sends four prompts. It needs its own live
authorization and never re-runs from the same run file. `verify` reads the run file once; its gate and pass rules
are in the script's docstring.

## Readiness

The proof path requires:

- a running `sage` consuming container of type `chat`
- an active Mythic API token of the operation's own bot carrying Sage's channel scopes (`_CHANNEL_TOKEN_SCOPES`
  in `sage_chat/models.py`); Mythic's chat token delegation inherits the backing token's scopes, so the UI-minimum
  `apitoken.write` and `chat-ai.write` pair cannot drive autonomous operator tools, and Mythic refuses `*`
- a live Apollo callback on CASTELBLACK as Samwell
- archived Sage/Phoenix runtime databases followed by a clean Sage restart
- a clean BloodHound database and reset GOAD range

Use the shared callback-bootstrap readiness command before a solve:

```bash
.venv/bin/python skills/sage-callback-bootstrap/scripts/bootstrap_payloads.py readiness --runtime-dbs-archived
```

`native_chat.py inspect` delegates to that same readiness contract instead of claiming readiness from only a
running chat container and token.

## Legacy Tools

`sage_task.py`, guided runners, and callback task helpers remain for historical payload-path diagnosis. They are
not valid evidence for the native-chat one-shot GOAD proof.
