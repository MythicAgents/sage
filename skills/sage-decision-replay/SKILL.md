---
name: sage-decision-replay
description: Repo-local decision replay benchmark. Use to build a dataset of recorded Supervisor handoffs from Sage runtime archives, re-send each recorded model input to a chosen model and prompt, and score every answer through Sage's own handoff consumer (the handoff tool schema and Model._check_handoff_brief) — a cheap per-item pass rate with the consumer's verdict text as feedback, a noise floor from two identical arms (an A/A test) with its clustered minimum detectable effect, and model ranking, without a live range run.
---

# Sage Decision Replay

Use from the repository root with the repo's `.venv`. Three steps, each a script under `scripts/`:

1. **Extract** (read-only, no model calls):
   `extract.py --archive-root <runtime-db-archive> --out <private dataset dir>`.
   An item is one recorded Supervisor handoff: the exact model input (messages, tool schemas, recorded call
   parameters), the consumer state of that moment, the oracle, the recorded verdict and provenance. The recorded
   output is re-judged by today's consumer with the rebuilt state; only decisions whose verdict reproduces are kept
   (the fidelity filter). Items are split by archive folder (one reset = one run group) into train/val/test.
   Excluded decisions are listed with their reason in `excluded.jsonl`.
2. **Score**: `score.py ready --route NAME=ENV_FILE:BLOCK:MODEL ...` proves each route with a keyed
   `GET /models` (status codes only). `--provider-pin ROUTE=TAG` pins an OpenRouter route to one endpoint tag with
   fallbacks off (one model ID is served by backends that answer differently); each sample records `served_by`. `score.py run --items items.jsonl --out samples.jsonl --arm ARM=ROUTE ...
   --budget ROUTE=CALLS:PROMPT_TOKENS:COST` re-sends each item k times per arm (only `model` replaced), interleaved by
   item, resumable, and stops a route at its ceiling or after 10 consecutive errors. `--prompt supervisor=FILE`
   swaps the Supervisor prompt (rendered as Sage renders `prompts/supervisor.md`) and keeps Sage's runtime suffix.
   `score.py pseudo` writes the recorded outputs as samples with no calls (dry runs).
3. **Analyze**: `analyze.py --items items.jsonl --samples samples.jsonl --out analysis.json` reports four checks
   under the keys `scorable` (the share of samples that came back scorable), `noise_floor` (the minimum detectable
   effect between two identical arms over the items that neither always pass nor always fail, clustered by folder),
   `model_order` (the model order, with clustered CIs) and `headroom` (the share of items some model passes only
   sometimes), plus observations.
4. **Rank models**: `ranking_report.py --items items.jsonl --samples samples.jsonl --out report.json --candidate
   NAME=ARM[,ARM] ...` ranks every candidate on the test items with clustered intervals and proposes a development
   model. The incumbent's two identical arms (an A/A test) set the noise floor: `--aa-rule two-bar` (the default)
   requires a non-stretch minimum detectable effect (MDE) of at most 20 points and an all-item MDE of at most 10;
   `--aa-rule all-item` requires the all-item bar alone.
   `--grade MODEL=GRADE.json` (three per selected model) joins their native battery grades.
5. **Compare new models with recorded arms**: `model_comparison.py --items test-items.jsonl --samples run.jsonl
   --controls controls.jsonl --recorded recorded.jsonl --baseline ARM ... --arm ARM=ROUTE:MODEL:API ... --ready
   ready.json --ceiling ROUTE=CALLS:PROMPT_TOKENS:COST --sha items=HEX --sha recorded=HEX --out result.json` reads each
   new arm once: first whether it ran (route listed, test items and scorer unchanged, a control answered with usage,
   the same inputs within its ceiling), then whether it passes (stored answers re-judge the same, every key present
   with at least 95% scored, a folder-clustered interval and paired difference against each recorded arm, a measured
   worker ceiling, no duplicate scored key). An arm that did not run reads `not run`, never a model failure.

## OpenAI's Responses API

`score.py --api ROUTE=responses` sends that route to `<endpoint>/responses` with the body Sage's own OpenAI provider
sends: `ChatOpenAI` with `ai/openai_api.adapter_options` (`store: false`, `include: ["reasoning.encrypted_content"]`,
`access_programs`), the recorded history converted by langchain-openai's own Responses conversion, and `extra_body`
merged as the OpenAI SDK merges it. `--access-program ROUTE=PROGRAM` and `--reasoning-effort ROUTE=EFFORT` set the two
values Sage reads from `SAGE_OPENAI_ACCESS_PROGRAM` and `SAGE_REASONING_EFFORT`; Sage's own route validation refuses
what Sage refuses. The differences from a running Sage are its streaming (replay sends `stream: false` and reads the
whole response) and the single request per item (replay sends the recorded history once, so returned encrypted
reasoning is never sent back, and it is never stored). A history the conversion would change (any message, call or
reply not carried unchanged, arguments compared as JSON) fails its row with `request not built` and sends nothing.

The answer is read by the same adapter: the OpenAI SDK's lenient `Response` construction and langchain-openai's
Responses conversion, in Sage's output version, before `consumer.judge`. An answer is a function call, non-blank
output text or a refusal; reasoning alone, blank text, an error body or no output is not scorable. A refusal is a
scored answer (it fails). Each row stores the answer in chat-completions form (`raw`: text, calls with their ids and
argument strings, refusal), so `detectability.py rescore` re-judges it like any other row; the two forms agree on pass,
move and failure class (only a malformed call's error wording differs between the two adapters). Usage is
`input_tokens`/`output_tokens`, kept as `prompt_tokens`/`completion_tokens` for the meter, with `cached_tokens`,
`cache_write_tokens` and `reasoning_tokens` beside them. OpenAI returns no cost, so a metered Responses route needs
`--price`.

### Provider cybersecurity safeguards

Replayed Supervisor conversations are authorized offensive-security work, so a provider's cybersecurity safeguard
decides whether a model answers at all. How a refusal shows up decides what the scorer does with it:

- **A refusal sent as an HTTP error** (OpenAI's 400) leaves the row unscorable. Ten in a row stop the route.
- **A safeguard's empty HTTP 200 on the Chat Completions route** is scored as a failed answer ("empty response"). It
  never stops the route, and the meter keeps charging whatever usage it reports. Only `model_comparison.py` keeps it
  out of a result: its `model_answered` and `complete` checks do not count an empty reply as an answer.

Passing controls do not show that test items will pass. Before a paid run, send a few test items once and read only
whether they were answered, not their verdicts.

- **OpenAI.** On the default access program (`standard`), `gpt-5.6-luna` answered the three outside-test controls.
  OpenAI then refused 31 of the 35 test calls a run sent, with HTTP 400 `cyber_policy`, covering every one of the 12
  items it reached. The ten-error stop ended the route, and the run cost a live attempt. The meter charges each
  refused call its full reservation.
  - Send Sol, Terra and Luna models with `--access-program ROUTE=daybreak_blue`, and `gpt-5.6-cyber` with
    `daybreak_red`.
  - Each tier must be enabled on the key's project; otherwise the request gets 403 `access_program_not_enabled`.
  - On Blue, a few calls still came back HTTP 400 "Request blocked" (5 of Luna's 1,746 keys and 1 of Terra's). The
    retry pass answered every one.
- **Claude 5 models on Amazon Bedrock**, through a LiteLLM gateway, return replay items as HTTP 200 with
  `finish_reason: content_filter`, empty content and zero usage. A trivial request answers normally.
  - That is the model's own safeguard, not the gateway's.
  - Claude Sonnet 5 instead bills the input and returns an empty answer.
  - The scorer records these as scored failures and keeps sending, and the route never stops on them. On Sonnet 5 it
    keeps paying for the input until a ceiling is reached.
  - The verifier then refuses the arm as unanswered. Send one replay item before planning a Claude 5 arm.

The meter counts only its own `--out` file. A run that writes a new file starts from a fresh `--budget`, so subtract
what earlier files already charged to the route when the limit is meant to cover all of them.

## Throughput and the worker ceiling

Every row records `workers`, the call's `run_started` and its own `finished_at`, and the last attempt's
`x-ratelimit-*` headers (`rate_limit`; no other header is kept). A throughput step is a bounded call: `score.py run
--rows N --concurrency W` sends N new samples per route and stops, writing into the run's own sample file, so the
measured rows count as samples; the next call resumes. Open-ended metered runs are capped at `METERED_MAX_WORKERS`; a
step may test up to `MEASURE_MAX_WORKERS`, and its reservations bound spend the same way. `throughput.py --samples
run.jsonl --out throughput.json` reports each step's rows an hour, latency, 429 waits and rate-limit headers, and
chooses the highest worker count reached by stepping up while each step is clean (at most 2% of rows waited on a
429, none failed on one, no budget-accounting fault) and gains at least 10% on the step below. Run separate calls
per route when routes need different worker counts: `--concurrency` applies to every route in a call.

## What judges an answer

Nothing in this skill restates a rule. `consumer.judge` validates the call against the production handoff tool's own
argument schema (`model._create_handoff_tool`), normalizes it with `HandoffBrief.from_args`, and calls
`Model._check_handoff_brief` on a Model whose state is the recorded moment's: the request lane and operator inputs
from the sealed decision record, the catalog candidates parsed from the candidate section the Supervisor was shown,
and a stand-in Mythic client holding what Sage had observed (listed callbacks, live footholds, the ESL as of the
decision, task and credential ids from Sage's own step records, loaded-command listings). Responses are parsed by
langchain-openai's own conversion, so malformed arguments become invalid tool calls exactly as in Sage.

Oracles, decided by code from the record: `confirmed_reference` (the recorded step was admitted and did what it was
for: a later guarded action settled, or for a control-plane or plain step the next turn did not re-send it; pass =
admitted with the same worker, step class and candidate or command), `repair` (recorded rejected; pass = admitted)
and `admit_only` (pass = admitted). A response with no handoff fails, naming what came back.

## Replay oracle v1: admissible moves per item

`build_v1.py --v0 <v0 dataset> --flywheel <items.jsonl> --archive-root DIR ... --runs DIR ... --test-runs DIR
--out <new private dir>` builds a new dataset version and never writes v0's files. Each v1 item carries
`oracle_version: 1`, `labels` (per move class: admissible or not, the rule ID and its basis, `evidence` or `rule`) and
`admissible`. `oracle_v1.move_of` classifies a response as a handoff, an answer (one lone `respond_to_user` that the
production tool's own schema and argument rules accept, or non-blank plain text), a `list_callbacks` or
`read_engagement_state` read, or `other`. Handoffs stay judged by `consumer.judge` and `consumer.passes`; answers and
reads by the item's labels, which read only the item (its input, state, v0 oracle and lane) and were written before
any arm was scored. Answer items are recorded Supervisor answers that ended their request (the delivered final
response holds the answer text), kept when a battery grade credits the request's segment (E1), right after Sage's
refusal or the operator's rejection (E2), or in a conversational request with no delegation (C1); every other answer
is excluded with its reason. The split puts every item of the `--test-runs` folders in test and deals the rest to
train and val by chat request within (lane, worker or answer, item kind) strata. `score.py` and `analyze.py` dispatch
on `oracle_version`; a v1 sample also records its move class and failure class (handoff not admitted, admitted but
different, answer not admissible, redundant read, other), and nothing leaves the denominator. The build also writes a
seeded spot-check sheet of `rule`-basis labels for the operator.

## Detectability: a larger test pool, per-item repeats and the noise-run check

`detectability.py` grows the test pool and measures how small a change the benchmark can detect, without changing
v1's labels or scoring. A noise run (an A/A test) sends the same model and prompt as two arms, so any difference
between them is noise. Its minimum detectable effect (MDE) is the smallest real change that a comparison of two
different arms at the same size would detect. The command line names the two identical arms `--aa`.

1. `sources --runs DIR ... --archive-root DIR ... --held-out-root DIR --search-items FILE --search-splits FILE`
   proves which archive folder holds each graded battery run: the one folder whose Phoenix database holds exactly
   the LLM span rows the grader recorded (`records.json`), whose decision records name only the run's channel, in no
   held-out root and named by no prompt search's items or splits. It lists every run with its checks and the
   eligible folders in chronological order. The time window `build_v1.run_of` uses can also admit a foreign
   session archived just after a run; span identity cannot.
2. `extend --v1 DIR --sources FILE --take N --runs DIR ... --out NEW` writes dataset version 1.1: every v1 item
   unchanged plus `candidate_review` metadata (`continuation_answer`, `callbacks_read`: label categories whose v1
   rule a reviewer disputed, reported apart and never scored), and test items from the first N eligible folders v1
   lacks, extracted and labelled by v1's own code. Those N folders are the frozen set, fixed before any sample is
   scored. It refuses a pool missing v1's test folders or holding a train/val one.
3. `core --samples pilot.jsonl --arm ARM --k 3` marks core items from an independent pilot of the incumbent (the
   model and prompt in use today): an item is core when its pass rate is strictly between 0.2 and 0.8, and `depth --core core.json --k-core 16 --k-other 3` gives each item its repeats.
   `score.py run --depth depth.json` sends each item its own depth per arm; `--retry-unscorable` re-sends only keys
   whose rows are all unscorable (the failed rows stay and count toward the ceiling).
   **Choosing the depth.** A three-sample pilot cannot tell a varying item from a saturated one: an item that passes
   90% of the time reads 3 of 3 in 73% of pilots. A 16/3 split from such a pilot leaves most of the noise run's noise
   on the items at three samples. Size a noise run from a projection that draws each item's rate from a prior fitted across
   all items, so that an item unanimous in a few samples still carries variance, and run it through `analyze.paired`
   and `analyze.mde`. Use one depth for every item (`score.py run --k N`, `verify --k N`) unless that projection
   shows an uneven allocation does as well. (Learned 2026-12-15: a 16/3 noise run on 582 items measured an MDE of 2.21
   points against a 1.6 target, after a projection from point rates had given 1.23. It cost a paid pilot and noise run
   of about US$36 and a day. Projected with a fitted prior, 16 on every item gives a median of about 1.28.)
4. `rescore` re-judges every stored sample's raw response with today's scorer (a changed verdict fails it; it is
   the recorded positive control). `verify` first checks that the run happened as declared (the same items in both arms, complete
   scorable output at the declared depth, one scorable row per key, the pinned model, provider, served backend and
   prompt, the frozen folders, the positive control), then the equally weighted mean of paired item differences
   with its folder-clustered CR1 SE and MDE `(t_0.975,G-1 + t_0.80,G-1) * SE`, against `--max-mde`. A failed check
   reads `not run` and prints no estimate.

## Safety and data

- Archives are opened with SQLite `mode=ro`; nothing is written to them. The dataset holds engagement data: keep it
  under Sage's private `.sage_history/`, never in the repo.
- Credential files are read for one provider block; keys are sent only to that block's endpoint and never printed.
  TLS uses Sage's `ssl_bootstrap` selection, with the combined bundle written to `--scratch`.
- Paid calls happen only in `score.py run`, inside the budget set for the run.
- **A LiteLLM route has two budgets.** `score.py ready` proves the key and its models, not its money. A key with no
  `max_budget` (`GET /key/info`) can still be refused by its owner's user budget (`GET /user/info`: `max_budget`,
  `budget_duration`, `budget_reset_at`); LiteLLM then answers every inference with HTTP 422 `budget_exceeded` while
  `GET /models` still passes, and `score.py run` stops after 10 consecutive errors. Before a long run, read both
  budgets and size the run to the smaller headroom, leaving room for any other work that shares the route (a live
  check on the same key). Learned 2026-12-12: a noise run sized only against the key spent the user budget's last
  US$200, which baseline runs on a held-out range needed on the same route, and its val split stopped at 288 of 2,412 samples.
- **Held-out archives must stay out of the replay roots, and a shared container misfiles them.** `build_v1.py`
  discovers runs by `reset-*` folder name under each `--archive-root` and has no held-out marker, so the only safe
  exclusion is keeping held-out data out of the roots it is given. When held-out runs and the battery runs that feed
  this replay set share one Mythic container, every reset archives the *previous* run's state into the resetting
  side's own `.sage_history/runtime-db-archive/`; so the first reset after each switch files the other side's data
  under the wrong tree. Classify a doubtful archive by its Phoenix `installed/.phoenix/phoenix.db`:
  `select count(*) from spans where span_kind='LLM'` is >0 for a model-driven GOAD solve and 0 for a 0-call
  (symbolic or gate-only) held-out run; `decision_records/*.jsonl` count is a second signal. Move the misfiled folder
  to the right tree and leave a `reset-*.MOVED.txt` marker (the move is reversible). Learned 2026-12-13: interleaving
  held-out runs with replay-source battery runs misfiled one archive at each of four switches; one held-out run in
  the replay root would have contaminated the noise floor and MDE.
- **A metered run's stops are permanent, so a long run must never reach one by accident.** With `--reserve`, a
  stop (cost, token or call ceiling, the `--wall-seconds` deadline, or 10 consecutive errors) is written into every
  row that settles after it as `budget_stop`, and a resumed run restores it and sends nothing. The retry pass in
  the same file is blocked too. Only a stop by signal writes no stop row: `kill -TERM <score.py pid>` (a bare
  SIGINT waits for the whole queue) leaves complete rows, and rerunning the same command resumes from them.
  Before a long run, set `--wall-seconds` well above the projected time (throughput can fall by half during
  the day). Stop by `SIGTERM` before anything that could cut the network, such as a laptop move, VPN change or
  sleep on the VM's host. Ten failed calls in a row would end the run for good (a rate limit no longer counts:
  it waits, below). Check the rows afterwards:
  every line parses, and `budget_stop` is empty. Learned 2026-12-15: a noise run's 12-hour wall came within an
  hour of its projected time, and a network move would have ended it on errors. Each needed a stop and resume; a
  wall stop would have left the run incomplete and its result unreadable.
- **A wrapper around a metered run must resume through the same command.** A check script that runs `score.py run`
  usually gates the first paid call: a check that the experiment may still start (which can refuse once its
  deadline passes) and a key-headroom check sized to the whole cost ceiling. When the rows file already exists, the
  run is a resume. Skip the start check, which already ran. Size the headroom to the ceiling minus the
  `charge_cost` already in the rows, keeping the same floor. Refuse to start while another scorer writes the same
  file. Match it with a pattern that cannot match the shell doing the check, such as `pgrep -f 'score[.]py run'`
  or the file's `--out` argument. To stop one, find its pid in one command and `kill -TERM <pid>` in the next:
  a `kill $(pgrep -f …)` whose own command line holds the pattern also ends the shell running it. Learned 2026-12-15: a check script
  that repeated both checks on every rerun would have refused to resume after a few dollars were spent, or after its
  deadline. A review caught it before the run, at the cost of a fix and a second review.
- **Pick the worker count by rows an hour; 8 is the measured default.** A metered run takes `--concurrency` up to
  16. An HTTP 429 now waits (honouring `Retry-After`, at most 60 s a wait and 30 minutes in all) and releases that
  attempt's reservation, so a rate-limit burst spends nothing and never counts toward the 10-error stop; rows record
  `rate_limited` and the wait. Other retryable errors retry once after a 2-20 s jittered delay, so a shared outage
  settles its failed rows seconds apart. Measured on pinned GLM-5.3-flash via `mistral/fp8`: about 1,150 rows an hour
  at 4 workers and 1,500-1,780 at 8 (per-call latency rose from about 12 s to 17 s), with no 429 in 13,600 rows at
  8; 12 and 16 were not measured. Compare levels by rows an hour or mean latency, not prompt tokens an hour: latency
  does not follow prompt size here (37k-token rows took 16.8 s, 49k-token rows 11.8 s), so a token rate depends on
  which items a short window held. Learned 2026-12-15/16: a script that stepped workers by tokens an hour sent a noise run
  from 8 workers back to 4 on a 1.05x token gain while rows an hour were 1.48x; moving it back to 8 by hand saved about
  3.5 hours.
- Runtime code never imports this skill.

## Limits

A replayed answer is judged one decision ahead; the trajectory is never continued, so an admissible step that differs
from a confirmed reference fails that item (reported separately as admitted-but-different). Candidate actions and
inputs are not rendered to the Supervisor, so a parsed candidate carries none (`candidates_partial`); binding, proof
host and reference use read only what the candidate line holds. Decisions recorded under an older consumer whose
tool schema lacked a field today's check requires are excluded by the fidelity filter.
