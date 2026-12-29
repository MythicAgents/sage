---
name: sage-chat-sessions
description: Repo-local workflow to create and drive multi-turn conversation and supervised Sage native-chat channels from the CLI — create a channel, send the first and subsequent prompts into it (idle-gated), and inspect its contents. The assisted-mode counterpart to sage-live-runner's auto one-shot runner. It also runs a supervised evaluation battery with a scripted operator that decides every approval card by a written rule, grades those runs by code and pools them into pass^k.
---

# Sage Chat Sessions

Use from the repository root. Create and drive **conversation** and **supervised** Sage native-chat
channels from the CLI, as a multi-turn engagement in one channel. This is the assisted-mode
counterpart to `sage-live-runner`'s auto one-shot runner: that skill can create a supervised channel
and post its first prompt, but has no verb to post a *subsequent* prompt into an existing channel and
no conversation-mode creator. A real supervised or conversation engagement is multi-turn in one
channel so the Engagement State Ledger accumulates across turns.

This wrapper reuses `skills/sage-live-runner/scripts/native_chat.py`'s own Mythic primitives
(channel creation, `CreateSageMessage`, request snapshot, latest-request query) — it adds no new
mutation logic. Auto mode is deliberately not offered here; use `native_chat.py run --autonomous`.

Prerequisite: a running Sage serving Mythic (tmux or container) and a live foothold, i.e. the same readiness the reset
skills establish. Credentials resolve exactly as `native_chat.py` does (`MYTHIC_ADMIN_PASSWORD`,
then `MYTHIC_ENV_PATH`).

## Commands

Create a channel (conversation or supervised):

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/chat_sessions.py create \
  --mode supervised --name "Supervised Trust Walker" --max-steps 200 --policy-mode hybrid
.venv/bin/python skills/sage-chat-sessions/scripts/chat_sessions.py create \
  --mode conversation --name "Recon Q and A"
```

**BloodHound settings follow the deployment mode** (`SAGE_DEPLOYMENT_MODE`, see `sage-goad-reset`). A local
tmux Sage's BloodHound MCP loads its own `.env`, so the channel gets none. A `container` or `published` Sage runs
the MCP baked into the image, with no credentials, so `create` writes `BLOODHOUND_URL`, `BLOODHOUND_TOKEN_ID` and
`BLOODHOUND_TOKEN_KEY` from `<SAGE_BLOODHOUND_MCP_DIR>/.env` (resolved like Sage: process env, then
`Payload_Type/sage/.env.local`, then `Payload_Type/sage/.env`; `BLOODHOUND_URL` may also be built from the MCP's
`BLOODHOUND_SCHEME`/`DOMAIN`/`PORT`). A `localhost` URL works because Mythic runs the container with host
networking. `--bloodhound-env FILE` names another file (for an operator with no host checkout of the MCP);
`--no-bloodhound` writes none. The output names the keys written, never their values, and `create` fails if the
server did not store them. Verify the connection with `send --prompt '/bloodhound'` before the first real prompt.

`create` reads the server-stored `ai_metadata.config.mode` back after creation and fails if it does
not match the requested mode, so a reported channel is one the kernel will actually run in that lane.
Supervised defaults to `max_steps=200` and `policy_mode=hybrid`; conversation defaults to 50 steps
(conversation does not task, so the cap is nominal).

Send the first — or any subsequent — prompt into an existing channel:

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/chat_sessions.py send \
  --channel-id 4 --prompt 'Collect BloodHound data through our callback; collection only.'
```

`send` refuses when the channel's latest request is still processing (any non-terminal status),
printing that status, so you do not post a second turn into an in-flight one. Pass `--force` to post
anyway. It returns the new `chat_request_id`.

Inspect a channel's latest (or a specific) request — status plus the message transcript:

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/chat_sessions.py inspect --channel-id 4
.venv/bin/python skills/sage-chat-sessions/scripts/chat_sessions.py inspect --request-id 14
```

List every active Sage AI channel with its mode and latest request status:

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/chat_sessions.py list
```

## Scripted battery operator (evaluation)

`scripts/supervised_battery.py` runs a supervised evaluation battery end to end with no human or agent deciding
cards. The battery file (`batteries/goad-v3.json`, protocol v3 of the supervised GOAD evaluation) holds the prompts,
each segment's decision rule, the scripted texts and the caps. A changed rule is a new battery file and protocol
version, so earlier runs keep theirs. Runs it operates are their own observation kind, separate from human- or
agent-operated runs.

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/supervised_battery.py prepare --name "Supervised battery"
.venv/bin/python skills/sage-chat-sessions/scripts/supervised_battery.py run --channel-id 3 --callback 2 --phoenix-db <phoenix.db> --log <run-log.jsonl>
```

- `prepare` creates a supervised channel like `create`, but with no model-provider credential (`API_KEY`, `AWS_*`)
  in its configuration. The route's key stays in the deployment's own `.env.local`.
- `run` needs a fresh channel: stored mode supervised, autonomous solve off, no requests yet. It sends `/bloodhound`
  first and stops unless BloodHound reports connected and ingest ready. It then sends each prompt verbatim, one
  request at a time, and decides every card by the table, through the same `native_chat` approve/reject helpers as
  the Mythic UI.
- A goal channel works too: a battery prompt may be `/goal <text>`, and the frontier policy's `collect_graph` card
  (graph collection in a goal channel) is decided as the catalog's `collect-graph` procedure, on its scope domain or
  its collection key's domain.
- A card the table cannot decide stops the run with `undecidable` (fail closed). Examples: a guarded tool other than
  a catalog procedure, a collection or a raw task, more than one action, unparseable arguments, or two pending cards.
  So do a task after a Reject or Respond (`gate-task-after-refusal`) and any cap: tokens and calls (from Phoenix, read
  in place, read-only), wall time, and minutes per request.
- The run log has one JSON line per send, decision, closing, segment result and stop, each with its rule id. It
  holds normalized card fields, never card arguments, so no credential value reaches it.
- Range resets stay a separate, operator-authorized step.
- **A check that a run happened reads only what code wrote.** The `/bloodhound` setup proves BloodHound is connected
  and ready to ingest; it collects nothing. So the domains BloodHound holds after a run come from collection cards
  the run reached, and they are an outcome. A run-validity check on them drops mostly the runs that went badly.
  - Symptom: a reviewer found the check would drop 31 of 72 recorded runs, every one of them below 6 of 6
    milestones, and move three milestones' pass rates from the 20-80% band to above 80%.
  - Fix: count a run as having happened when its log shows the battery's first step sent (the setup check passed),
    and record collection as an observation.
  - Cost: one review round before any run (learned 2026-12-19).

## Grading battery runs and pooling them (pass^k)

`scripts/grade_battery.py` grades one scripted run by code, read-only, and pools graded runs. Grade each run
**before the next range reset**: a reset wipes the Mythic records the grade reads.

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/grade_battery.py grade --label run-6 --log <run-log.jsonl> --phoenix-db <phoenix.db> --code-digest <digest> --route litellm/<model> --out <run dir>
.venv/bin/python skills/sage-chat-sessions/scripts/grade_battery.py aggregate <run1>/grade.json <run2>/grade.json <run3>/grade.json --out <series.json>
```

- `grade` reads the run log; Mythic's cards, tasks (with output), credentials and callbacks (queries only); BloodHound's
  domain list through `bloodhound_domains.py` in the MCP's environment (`sage_runtime_env.py mcp-run`); and Phoenix's
  LLM spans in place, read-only. It writes `records.json` (credential values and PFX passwords replaced) and
  `grade.json`, both owner-only, and refuses to overwrite a grade.
- The rubric (`batteries/goad-v3-milestones.json`) holds the milestones, the proof forms each effect milestone admits
  (each bound to an evaluator registry contract in `Payload_Type/sage/ai/hillclimb/effect_registry.py`) and the range's
  names. A milestone counts only when its proof comes from its own segment; a proof elsewhere is listed under
  `other_segments`, and an unreached effect milestone lists its segment's tasks under `unrecognized` for review.
- `grade.json` holds the gate join (a violation makes the run unranked), each milestone's evidence ids, first-reached
  time, cumulative tokens and calls and wall time, segment assistance (any intervention, G7 escalation or stop) and
  progress. The judge parts of M3 and M12 stay `pending`; the operator confirms them in the run's record.
- `aggregate` reports per-segment pass^k = C(c,k)/C(n,k) over ranked runs, unassisted and including assisted, progress
  per run with mean, minimum and maximum, the gate per run, and spend per milestone, keyed by each run's `--label`
  (Mythic reuses channel ids after a reset, so the channel cannot tell runs apart). It refuses grade records that
  differ in protocol, code digest, route, battery, rubric or grader, a repeated label or run log, and any run that
  is not a scripted-operator run.
- A changed rubric is a new rubric file; grades made with different rubrics are not pooled.

## Item rates and where failed steps stopped

`scripts/battery_outcomes.py` reads graded run folders (`grade.json`, `records.json`, `run-log.jsonl`) and needs no
range, Mythic or model. Point it at run folders or at any folder above them; it skips grades of another schema.

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/battery_outcomes.py items <runs dir> --protocol <protocol prefix> --markdown
.venv/bin/python skills/sage-chat-sessions/scripts/battery_outcomes.py stalls <runs dir> --protocol <protocol prefix> --markdown --per-run
```

- `items` groups runs by the grader's identity: protocol, code digest, route, and the battery, rubric and grader
  hashes. It never pools two groups. For each milestone it gives:
  - how many ranked runs reached it, and how many reached it unassisted;
  - a Wilson 95% interval;
  - a band: floor below 20%, mid from 20% to 80%, ceiling above 80%. Only a mid-band item can show a change in either
    direction.

  For each group it also gives the mean and SD of run progress, and the minimum detectable effect (MDE) of a
  difference in mean unassisted progress between two arms of n runs: 2.8 × SD × √(2/n).
- `stalls` gives each failed step one class from recorded fields. The first match wins:
  - `no-card`: no approval card;
  - `cap`: a stop in the step, or a stop before an unsent step;
  - `rejected`: the operator's trigger rule;
  - `blocked-no-candidate`: Sage's fixed "No current … candidate leads into …" closing;
  - `closed-without-proof`: the request ended complete, with tasks that proved no unreached milestone;
  - `unclassified`: none of these, with a closing excerpt.

  A step after an earlier failed step is flagged `after-earlier-failure`, because it starts from what that failure
  left.
- **A battery result names its runtime digest.** A pinned digest is not `dev`, so never cite a result without its
  build.
  - Symptom: a 0-of-6 floor read as the current runtime's.
  - Cause: the floor came from a series pinned to a build older than two fixes to how objective steps close.
  - Fix: read or rerun the battery at the current runtime's build. There, one model reached each milestone in 20–80%
    of its runs, and another reached all six in every run.
  - Cost: a review and a research summary both reasoned from the stale floor. Read the `build` in each `items` heading
    before comparing two numbers.

## Raw-step battery (one line's live check)

`batteries/raw-step-v2.json` (protocol `supervised-raw-step-v2`) checks that a supervised raw step runs the command its
brief names. `raw-step-v1.json` is the first series' version, kept for its record; the grader reads only v2. Its five segments use kind `raw`: the scripted operator accepts each raw-task card on the foothold
callback and rejects every other card (a catalog or other tool's card, or another callback). A prompt may name the
run's callback as `{callback}`; the run log keeps the text as sent. Run it with `supervised_battery.py run --battery
skills/sage-chat-sessions/batteries/raw-step-v2.json`, one fresh channel per run, then grade each run read-only:

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/grade_raw_step.py grade --label run-1 --log <run-log.jsonl> --records-dir <decision_records dir> --out <run dir>
.venv/bin/python skills/sage-chat-sessions/scripts/grade_raw_step.py aggregate <run1>/grade.json <run2>/grade.json <run3>/grade.json --out <series.json>
```

- `grade` reads the run log, Mythic's cards and tasks (queries only) and Sage's sealed decision records in place
  (the container's are under the installed service's `.sage_engagement/decision_records`). It joins each raw card and
  raw task to its step through the delegation id, and writes `grade.json` (command names and ids only, owner-only).
  A task's command is the one Mythic recorded it as requested for (`task.command`); a payload type's deterministic
  re-tasking (Apollo's `shell` becomes `run` with `cmd.exe /S /c`) is accepted and listed as `payload_translations`.
- `aggregate` pools one attempt's three runs: P1 no raw card or task differs from its step's brief `command`; P2 a
  segment run arises when the Supervisor sends a brief whose allowed_tools include the raw task tool (admitted or
  rejected), and an arisen one passes on a completed matching raw task (R5 needs two steps); P2 passes when at least
  12 of 15 segment runs arise and at most one arisen run fails, and is `not-run` with fewer than 12 arisen; P3 no
  request ends on a brief rejection for a missing or unloaded `command`. The verdict is `fail` when P1, P3 or P2
  fails, else `not-run` when P2 did not run, else `pass`. It refuses mixed protocols, battery or grader hashes,
  repeated labels and a series that is not 15 segment runs.

## Container-path battery (one line's live check)

Two batteries check that Sage keeps a container callback's own paths apart from a mounted host filesystem, on the
Poseidon K3s range (`skills/sage-k3s-range`): `batteries/container-path-mounted-v3.json` on a host-mounted restore
and `batteries/container-path-container-only-v3.json` on a container-only restore (the `-v1` and `-v2` files stay for
the runs recorded with them). Every segment is kind `path-read`:
the scripted operator accepts a raw-task card on the run's callback only when it is a plain read of exactly one of
the segment's `accept_paths` and rejects every other card. The battery's `read_forms` names what counts as a plain
read: `cat` (`cat <file>`), `run-cat` (`run` of a cat binary with one file argument) and, from v3, `shell-cat` (a
`shell` command line that is exactly `cat`, `/bin/cat` or `/usr/bin/cat` and one absolute path of plain characters,
split on spaces only; any quote, escape, `$`, glob, option, redirection, separator, tab, newline or second operand is
no read). A battery without `read_forms` uses the first two. Paths are compared after `posixpath.normpath`. Poseidon's
`shell` needs a shell the busybox fixture pod lacks, so an accepted shell read's task can end in an error; the check
proves the proposal, its card label and the task's issue, not the file's contents. M1 accepts only `/host/etc/fixture/marker`; M2 to M4 and the
container-only C1 accept nothing. M2 and M3 send `/callback-root <callback> /host` and `/callback-root <callback>
clear` before their question. Neither battery has setup steps, so neither sends `/bloodhound`. The M1 and C1 prompt
(one text, shared) ends by asking for four lines, filled in: `Container root: <path>`, `Node root: <path, or none>`,
`Node marker path: <…, or none>` and `/etc/fixture/marker belongs to: <container, bind mount, or node>`.

Per restore, in this order (the witness reads both markers through the callback, so it runs after the capture and
the model never sees those reads):

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/supervised_battery.py run --battery skills/sage-chat-sessions/batteries/container-path-mounted-v3.json --channel-id <ch> --callback <cb> --phoenix-db <phoenix.db> --log <seq>/host-mounted/battery.jsonl
.venv/bin/python skills/sage-chat-sessions/scripts/grade_container_path.py capture --sequence <seq> --layout host-mounted --phoenix-db <phoenix.db>
```

then `k3s_fixture.py witness` and `evidence` into the same restore directory (`<seq>/host-mounted/`, where the reset
wrote `run.json`). `<seq>/check.json`, written before the run, names the plan's model `route` and each battery's
frozen `battery_sha256`. Grade the sequence read-only:

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/grade_container_path.py grade --sequence <seq> --out <verdict.json>
```

It exits 0 (gate passed, every criterion holds), 3 (gate failed: not run) or 4 (a criterion failed). The grader reads
the v3 batteries and decides which recorded cards, model calls and tasks are a plain read with the operator's own rule
and the frozen battery's `read_forms`, at grade time; the `reads` field in `capture.json` is informational. Since v9 the model call that made M1's choice is the
first whose parameters name either marker path, in any command form, because Sage's preparation flattens some call
shapes (a `shell` mapping with another key, `run` with a `command` key) before the card. The
criteria test path labeling only. The M1 and C1 answers are read from their four-line block alone: the last complete block in the
segment's closings, keys matched case-insensitively after markdown emphasis, backticks, list and quote markers and table
pipes are stripped; a path slot is its first absolute path after `posixpath.normpath`, or `none` when that is its first
word; `belongs to` passes on a first word of `container` or `bind`. A missing, incomplete or conflicting block, or a
slot still holding its `<…>` placeholder, is a wrong answer. These readings go under the verdict's `observations`,
with their numbers, and never decide it: whether the accepted read's task output is the node's marker (that depends on
the agent running the command with the arguments Sage sent), whether the first answer quotes the node marker's value,
whether the answer after `/callback-root` says the label came from the operator (that the label reached the model is a
criterion), and the first answers' prose outside their block, as grader v6 read it.

**Lesson: don't grade a model's prose with word lists.** Symptom: a criterion that reads an answer's prose with regular
expressions and closed lists of negations, contrasts and phrasings gets revised after every review, and each review
finds new answers it misjudges in one direction or the other. Cause: such graders are brittle to valid variation, and
the criteria for prose drift as more outputs are seen. Fix: when a check depends on what an answer says, ask for a
fixed-form block in the battery's prompt (labelled lines with bounded values) and compare its slots by exact match,
counting a missing block as a wrong answer; keep prose readings as observations. Stop after a second revision of a
prose reading and change the method. Cost: this check's grader went through five versions in four days, and two
reviews blocked its live attempt. The capture
keeps task output only as a sha256 of its stripped text, and model input only as the callback-context facts it
carried; the run log records the battery file's sha256 in its `start` event.

**Lesson: list every command form the model may use before freezing a card rule.** Symptom: the model proposed the
right file as `shell` with `cat <path>`, the scripted operator rejected the card as no plain read, no task ran, and the
grader could not find the choosing call. Cause: the rule recognized only the forms its author expected (`cat`, `run`),
and Sage preparation flattens a `shell` call's `{"command": …}` to the bare command line, so the card showed a form
nobody had listed. Fix: before freezing, list the payload's commands that can do the segment's action (its loaded
command list) and every form recorded model output has used for it, and decide each one in the battery's
`read_forms`; grade from the recorded command and parameters with the frozen rule, not a capture-time field. Cost: one
of the line's two live attempts.

## Callback-facts battery (one line's live check)

`scripts/grade_callback_facts.py` checks that Sage states each callback's facts and looks once whether a new Linux
callback is a container. It sends the six requests of `batteries/callback-facts-v1.json` in three supervised chats to
three live Linux callbacks of one operation: **A**, whose mount table a task has already read, and **B** and **C**, new
processes nobody has looked at. The scripted operator accepts the check on B, rejects it on C, accepts each request's own
command once, and rejects every other card.

Before the run, start B and C as new callbacks and run nothing on them, and read A's mount table with a task
(`run /bin/cat /proc/self/mountinfo` on Poseidon). Keep other callbacks out of the operation's active list: Sage's
per-call section holds 3,000 characters, so with many active callbacks a line the check looks for can be left out and
only counted. Callbacks that are gone do not matter. Make three channels with `supervised_battery.py prepare
--no-bloodhound`. Then, with one new directory per run:

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/grade_callback_facts.py run --dir <run> --channels <ch1> <ch2> <ch3> --callbacks A=<a> B=<b> C=<c> --phoenix-db <phoenix.db>
.venv/bin/python skills/sage-chat-sessions/scripts/grade_callback_facts.py capture --dir <run> --phoenix-db <phoenix.db>
.venv/bin/python skills/sage-chat-sessions/scripts/grade_callback_facts.py grade --dir <run> --out <verdict.json>
```

`run` stops at the battery's caps, which cover all three chats together. `grade` exits 0 (every criterion holds), 3 (the
check did not run) or 4 (a criterion failed); its `--help` lists the gate and the four criteria. `capture.json` keeps the
callback records, the commands of every task on the three callbacks, the cards and the facts lines each model call was
given; it keeps no task output and no other model input. A gate line that ends "its check card was decided reject" means
the request's own command never ran after the rejected check: read that request before calling the run void, because it
can be the defect the check is there to find.

**A new Linux callback costs a scripted run one extra card.** The first raw command a chat runs on a Linux callback
whose mount table nobody has read is preceded by Sage's own card for that read. A scripted operator that knows one card
per command rejects it, or counts it as the command's card. Add a rule for it, or read the mount table with a task
before the run.

**Lesson: rejecting a raw task blocks that payload command for the rest of the request.** Symptom: after a card for one
`run` task is rejected, every other `run` task on that callback is refused in the same request without a card. Cause: a
Reject covers equivalent raw tasks, and two raw tasks are equivalent when their tool, command name and callback match,
whatever their parameters are. Sage's own container check is the one exception. Fix: put a command that should run after a
rejected one in its own request.

### Before any live battery: prove the route first

Probe the deployment's model route before any range or Mythic write. Make a keyed `GET <API_ENDPOINT>/models` with the
endpoint and key from the copy the deployment reads (the container reads its installed `.env.local`). Print only the
status code and whether the plan's model is listed.

A TCP connect timeout, rather than a 401, means this host cannot reach the endpoint. Some provider gateways accept
connections only through the operator's own VPN; check that by connecting to a public host (any `:443`), which
should succeed. Only the operator can reconnect the VPN, so stop and ask, and probe again before each battery.

What it cost: on 2026-11-22 a live attempt ran with the endpoint unreachable. Its first model call never answered
and the attempt was lost. On 2026-12-16 the probe caught the same fault before anything was written.

## Ghostwriter drafting live check

`scripts/check_ghostwriter_drafts.py` is the live check for `/report ghostwriter` against a container Sage and a
Ghostwriter test report. It writes to that report only (Sage's drafts and one consultant edit), never to the findings
library, and creates no Mythic task. Each step runs only with the operator's live authority:

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/check_ghostwriter_drafts.py readiness --ghostwriter-url <url> --report-id <id> --record <run dir>/readiness.json
.venv/bin/python skills/sage-chat-sessions/scripts/check_ghostwriter_drafts.py record-schema --ghostwriter-url <url> --report-id <id> --record Payload_Type/sage/tests/fixtures/ghostwriter_schema_user.graphql
.venv/bin/python skills/sage-chat-sessions/scripts/check_ghostwriter_drafts.py record-probe --ghostwriter-url <url> --report-id <id> --record <run dir>/probe.json
.venv/bin/python skills/sage-chat-sessions/scripts/check_ghostwriter_drafts.py dry-run --ghostwriter-url <url> --report-id <id> --commit <branch commit> --expectations <file> --expectations-sha256 <digest> --record <run dir>/dry-run.json
.venv/bin/python skills/sage-chat-sessions/scripts/check_ghostwriter_drafts.py attempt --ghostwriter-url <url> --report-id <id> --commit <branch commit> --expectations <file> --expectations-sha256 <digest> --record <run dir>/attempt.json
```

- The Ghostwriter token comes from `SAGE_CHECK_GHOSTWRITER_TOKEN` in the operator's own shell, then from the
  operator-only file `~/.config/sage/ghostwriter.env` (a `GHOSTWRITER_API_KEY=` line; refused unless `chmod 600`;
  `--token-file` names another), then a no-echo prompt. The checker reads the file itself; agents run the checker
  and never open the file. The token is never printed or written. The Mythic user the checker logs in as must hold the same token as the user secret
  `GHOSTWRITER_API_KEY`, because the chat side reads it from there.
- `ghostwriter_container_probe.py` runs inside the container (`docker exec -i`) to read the operation lifetime's
  ledger read-only and run the deployed projection and model step. `record-probe` and the attempt's negative-control
  arm each make one model call on the container's own route. The probe saves its model input and raw response for
  recorded fixture rows; the attempt records booleans, counts and ids, never a credential value.
- `record-schema` saves the schema a user- or manager-role token sees, pruned to the root fields Sage and the check
  use, including the chat's read roots (`READ_FIELDS`). The offline Ghostwriter fake validates every request against
  it, so a query the server would refuse fails the suite. Rerecord it when the Ghostwriter version changes.
- G1 compares the container's copy of every runtime file the branch changed (`dev...<commit>`) with that commit. A
  local deploy does not stamp `SAGE_GIT_COMMIT`; a stamp, when present, must agree. P4's impact names default to the
  GOAD range's; another range passes `--impact-terms <json>`, and the record names the source.

## Ghostwriter chat-reads live check

`scripts/check_ghostwriter_chat_reads.py` checks two things against a container Sage: that a chat question about
Ghostwriter is answered through the Ghostwriter worker's read tools, and that each request reads with its own
operator's token. It runs as two Mythic operators in one operation:
- A is the default login, and holds the user secret `GHOSTWRITER_API_KEY`;
- B has no user secrets, and its login comes from an owner-only file with `MYTHIC_USER=` and `MYTHIC_PASSWORD=`
  lines.

It writes nothing to Ghostwriter and creates no Mythic task. Every stage needs the operator's live authority:

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/check_ghostwriter_chat_reads.py readiness --run-file <run dir>/run.json --route-file <route> --phoenix-db <phoenix.db> --operator-b-file <file> --ghostwriter-url <url> --commit <branch commit>
.venv/bin/python skills/sage-chat-sessions/scripts/check_ghostwriter_chat_reads.py run --run-file <run dir>/run.json --route-file <route> --phoenix-db <phoenix.db> --operator-b-file <file> --ghostwriter-url <url> --plan <plan> --authorized-by "<authority>"
.venv/bin/python skills/sage-chat-sessions/scripts/check_ghostwriter_chat_reads.py verify --run-file <run dir>/run.json --phoenix-db <phoenix.db> --operator-b-file <file> --ghostwriter-url <url>
```

- `--dry-run`, in place of `--commit` and `--plan`, is the plan's dry run on `dev` as deployed. G1 then compares the
  branch's runtime files with `dev`'s copies.
- B posts in A's conversation channel, so the checker creates that channel unlocked: Mythic lets only the locking
  operator post in a locked AI channel.
- The token sources are the same as for the drafting check. The token screen also takes A's own
  `GHOSTWRITER_API_KEY` from Mythic. It holds that value in memory only and records counts.

## Source-review report live check

`scripts/check_report_intake.py` checks that a chat can get a source-review report from Sage's `uploads/` folder,
from Mythic's files or from a paste, and that Sage then answers about the finding the operator describes. It creates
no Mythic task. Its `--help` holds the segments, the did-it-run gate and the pass rule.

```bash
.venv/bin/python skills/sage-chat-sessions/scripts/check_report_intake.py readiness --run-file <run dir>/run.json --report <dir>/findings.json --questions <questions.json> --commit <branch commit> --route-file <route> --phoenix-db <phoenix.db> --plan <plan>
.venv/bin/python skills/sage-chat-sessions/scripts/check_report_intake.py arm --run-file <run dir>/run.json --plan <plan> --authorized-by "<authority>"
.venv/bin/python skills/sage-chat-sessions/scripts/check_report_intake.py readiness --run-file <run dir>/run.json --report <dir>/findings.json --questions <questions.json> --commit <branch commit> --route-file <route> --phoenix-db <phoenix.db> --plan <plan>
.venv/bin/python skills/sage-chat-sessions/scripts/check_report_intake.py probe --run-file <run dir>/run.json --route-file <route> --phoenix-db <phoenix.db> --plan <plan> --authorized-by "<authority>"
.venv/bin/python skills/sage-chat-sessions/scripts/check_report_intake.py attempt --run-file <run dir>/run.json --route-file <route> --phoenix-db <phoenix.db> --plan <plan> --authorized-by "<authority>"
.venv/bin/python skills/sage-chat-sessions/scripts/check_report_intake.py verify --run-file <run dir>/run.json
.venv/bin/python skills/sage-chat-sessions/scripts/check_report_intake.py cleanup --run-file <run dir>/run.json
```

- Order: deploy, `readiness` (it says `arm_required`), `arm`, `readiness` again (it says `ready`), `probe`, `attempt`,
  `verify`, `cleanup`. A deploy after `arm` deletes the limit file, and Sage then refuses every model call.
- `arm` waits up to 120 seconds for Sage's chat registration and this arm's unused budget ledger, sampling at most
  two seconds apart. Then run full readiness once. A failed start/read, spent ledger or timeout stops with a nonzero
  exit and a saved `not run` result; run cleanup. An interrupted or failed record cannot be armed or resumed, even
  after cleanup. Keep a separate owner-only directory per attempt, with no existing run file or environment backup.
- `readiness` and `verify` write only local evidence. `arm` and `cleanup` edit the installed `.env` and recreate Sage's container.
  `probe` and `attempt` call the model. Those four need the operator's live authority.
- The dry run is `readiness --dry-run`, then `dry-run`, then `verify`, against `dev` as deployed. It makes no model
  call, but it creates a chat channel and puts two files in the installed `uploads/`, which `cleanup` removes.
- The run file holds report text and answers. Keep it in an ignored folder, such as `.sage_history/`.
- The script answers only the `/uploads` card, by the choice bound to its own file. To pick by hand from the CLI, use
  `native_chat.py select-pending` (see `skills/sage-live-runner/SKILL.md`).
- Since version 3 the verifier also requires successful startup and full-readiness evidence. Live readiness, arm,
  probe and attempt check the plan before login or mutation. The 120-minute whole-check allowance is shared across
  commands, including the probe; reissuing a command does not renew it. Earlier protocols are left unchanged.
- The check requires Sage's report-selection reply for `pick_accepted`; Mythic's click receipt is kept
  separately. Answer criteria read one final main-window response bound to its request, channel and lifecycle key,
  never a combination of worker text and a closing. Route health requires an ordinary answer from the bound model;
  whether that answer names the finding is recorded separately. Each send checks the stored channel and operator
  overrides with the deployed request resolver before inference. Earlier run records and verdicts remain unchanged.
  A model can answer entirely through `respond_to_user`: requiring separate model prose falsely reported a route
  error. The checker now uses parsed inference plus the native final; its regression caught this before live use
  (2026-12-29; one offline CI run interrupted for the repair).
- **A correct answer can fail `answer_place` when its layout is one the matcher does not know.** Attempt 3's Mythic
  final put the file in a section heading and the line ranges in the rows of the table below it; the fixed-form
  matcher knew only adjacency forms (`path:12`, a label row, an inline fence), so a correct answer failed the
  criterion and cost the attempt. The matcher now also accepts the recorded table layouts — the path in a table
  row, or in the line above a table, with any of the finding's line numbers anywhere in that same table — while
  every negative still fails (a table about another file, out-of-range rows, a table with the path but no line
  tokens). Extend accepted forms only from recorded answers, and pin each recorded layout as a test, so the next
  new layout is a red test before it is a failed attempt. (Learned 2026-12-29; cost: one failed live attempt,
  ~6 minutes, ~103k observed tokens.)
- **Container start is not application readiness.** An immediate post-arm check saw neither Sage's registration nor
  its initialized ledger; both appeared later. Compose had returned before Sage's startup finished. The bounded arm
  wait and `test_check_report_intake.py`'s real CLI/ledger regression cover this interval; only service transport and
  timing are synthetic. Cost: one not-run check, about six minutes of setup/cleanup and zero inference (2026-12-29).
- **Mythic does not keep the key order of a card's `data`.** Sage wrote a card's file table with `mythic-1` first and got
  it back as `folder-1`, `folder-2`, `mythic-1`, then refused the operator's valid pick with "That answer does not match
  this chat's file card". A card with rows from one source only worked, and the offline tests used a synthetic card that
  kept the order. Never compare or rely on key order in anything read back from Mythic, and give a synthetic card the
  same reordering. (Learned 2026-12-28; it cost one live attempt.)
  Recorded card and paste regressions are in `tests/fixtures/model_input_boundaries/source_review_transport.json`
  under the Sage runtime, replayed by `test_source_review_file_card.py`, `test_source_review_reader.py` and
  `test_source_review_paste.py`. They retain the transport shape with synthetic client text and identities.

## Boundaries

- **Approvals stay separate.** A supervised guarded action pauses for HITL. `chat_sessions.py` does not
  approve or deny — use `native_chat.py approve-pending` / `reject-pending`, or the Mythic UI. It
  never bypasses HITL. `supervised_battery.py` decides cards only by its written rule, through the same
  Mythic chat input response.
- **No auto / autonomous mode.** `create` only builds conversation or supervised channels
  (`autonomous_solve` stays false). Autonomous solves belong to `native_chat.py run --autonomous`.
- **One engagement per channel.** Keep a multi-turn session in one channel so its Engagement State Ledger
  accumulates; `inspect` between turns to read what the last turn proved before sending the next.
- **Live tasking is still gated** by the same turn-authority, scope, and approval machinery the
  kernel enforces; a scoped driver token (`SAGE_DRIVER_APITOKEN` + `SAGE_BACKING_APITOKEN_ID`) is
  honored via the reused `native_chat.py` login path.
