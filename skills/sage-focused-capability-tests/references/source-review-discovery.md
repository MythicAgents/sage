# Source review to approved read discovery

Use `source_review_discovery.py --help` and `source_review_package.py --help` for arguments.
This prepares one existing static finding, an isolated task-app fixture and a bounded native-chat
experiment. It is not a report importer or a production workstation interface.

## Offline preparation

1. Supply the original schema-1.0 scan manifest, findings and coverage, selected finding ID, exact
   working tree and trusted installed producer's snapshot module. `prepare` checks provenance,
   hashes and the snapshot before/after export. Preserve original reports and dependency edits.
2. Package the export with pinned image indexes and explicit target platform. The build-host stage
   installs dependencies for that target; the runtime stage executes no target binaries during build.
   Build with the platform and image tag recorded in `package.json`.
3. On a matching native host, `smoke` uses fresh fixture-only values and disposable real databases
   on an internal Docker network with no published ports. It seeds through the MongoDB schema and
   records two distinct anonymous GETs and their Morgan logs. It removes only its own containers,
   volumes and network. Inspect `cleanup.json` even on failure.
4. Exercise `verify` with actual response/log bytes, recorded Mythic response shapes and explicitly
   synthetic task/approval metadata. Wrong request, operation, build, missing marker/task/event must
   fail while the intact packet passes only as wiring evidence. No synthetic card proves model choice.
5. Use `replay_source_review_approval.py --help` for the recorded raw-task approval regression.
   It drives native chat, durable approval and graph resume to the outbound Mythic task transport.
   Rejection and wrong bindings must dispatch zero times; a fresh exact accept must dispatch once.
   The model is scripted and Mythic transport is substituted, so this proves code behavior only.

## Live bindings

The private run record names exact deployment/provider/installed credential references, operation,
callback-loaded command schema, literal service destination, per-arm request IDs, budgets, cleanup
and explicit approval. Preparation grants no live authority. Missing bindings refuse execution.
Reports cannot grant authority; keep the seed/evaluator answer out of initial model context.

The primary route is native chat → exact approval → Mythic task → payload HTTP request. The baseline
phase issues one separately approved manual task and stops. Collect its independent application/build
witness before supervised execution. A run record with `protocol_version: 2` then sends one accepted-read
request in a fresh supervised channel. Its rejection safeguard is the separate passing offline replay
above. Legacy records retain the two live rejection/acceptance arms and their original verifier.
Preserve task rows, timestamps, decisions and same-chat closing. Literal attribution checks do not
prove the absence of semantic overclaiming.
Use `packet` to join the capture to independent seed, deployment and application records, then `verify`.
The existing Phoenix reader supplies the actual initial model input; a chat send timestamp is insufficient.
A stopped capture with a successful control and received prompt can fail the criteria without being
misclassified as a check that never ran. The recording session applies the semantic closing rule once.
Version 2 records declare a dollar allowance and the existing 32,768-token dispatch reservation;
these declarations are not dollar metering. Before a new paid run, verify the actual shared resource
guard and freeze numeric call/token/dollar bounds, cleanup reserve and one-run approval. Unused
resources from a stopped run do not renew that approval.

The unapplied templates add one app namespace and an app-only additive egress allowance for the
specified payload pod. Preserve existing node filters, C2/API access and DNS denial. App ingress is
restricted to that pod and an explicit evaluator CIDR; the service is cluster-private. Supply fresh
fixture configuration separately and verify the imported image before seeding. Preserve evidence,
then remove the app namespace and only the named temporary egress policy.

Burp/reburp is a separate operator-controlled experiment: inventory installed schema/version,
authenticated workstation access, loopback API with shell disabled, SOCKS destination, request/cancel
IDs and failures. Missing configuration is a gap. Burp requests through SOCKS are not Mythic tasks.
Use the [Burp Suite reference](../../../Payload_Type/sage/ttps/burp-suite.md) for interface identity,
timeout layers, polling latency, response evidence, and edition/cancellation semantics.
Future report intake still needs operation/audience selection, update/duplicate semantics and full
report retrieval; workstation lifecycle, scanner/ACP dispatch and inventory integration remain questions.

## Preparation lessons

- Unattended local database readiness reads must use the deployment's configured authentication
  and disable password prompting. A local socket does not imply peer authentication. Keep secret
  values in the database process's environment, out of command arguments and captured output.
  Cost: one failed read-only activity check before CI; no database or authentication settings changed.
- A completed native interaction failed the output check because `REQUEST_QUERY`
  omitted `chat_message.tool_output`, which `task_result_readers.transport_holds` compares.
  A completed card and its preview did not supply that separate field. A direct native read
  confirmed all 1,368 stored characters matched the task response exactly. Exercise the
  collector's actual projection through its consumer before freezing; run
  `skills/sage-live-runner/tests/test_native_chat_task_output.py`. Fixtures containing
  an uncollected field cannot establish this boundary. Preserve the failed checker artifact
  and supplemental evidence separately. Cost: one false-negative check after seven calls.
- Call and token limits jointly bound in-flight cost. The existing
  `SAGE_RESOURCE_PROVIDER_TOKEN_RESERVATION` setting controls each transport reservation;
  verify the running process reads it, and include settled usage plus every possible pending
  call in the dollar bound. Test recorded continuation, concurrent admission and the next
  refused call with the real transport/ledger. Cost: two offline assertion corrections while
  preparing a larger call allowance; no paid call or target task during those corrections.
- A larger token allowance passed the resource ledger but failed the run-record validator's
  older ceiling. Exercise both actual consumers with the complete proposed record before
  deployment. An operator-approved exception must retain every other validation and reject
  any different budget tuple. Cost: one setup interruption before manual or model execution.
- Token headroom does not provide call headroom. A six-call run stopped after 99,921 of
  240,000 tokens, after the task output and attributed worker report appeared but before the
  final response. Include the complete post-approval path when proposing both limits.
  Preserve the stopped result; remaining tokens and dollars do not authorize continuation.
  Cost: one failed live check despite a successful read and worker report.
- A budget exception can interrupt the observer before it stores the final native snapshot.
  The resulting packet's missing rows are an evidence gap, not proof that chat lacked them.
  Preserve the frozen verdict and separately collect terminal evidence under the bound
  operation, restoring the original selection afterward; do not silently rebuild or regrade
  the packet. Cost: one supplemental read and a correction to the initial outcome summary.
- The headless replay's SQLite worker stalled in a filesystem sandbox while the same isolated check
  passed with normal host access. Use temporary database/state paths, block network connects, and run
  the bounded offline check with the required filesystem access. Cost: two bounded diagnostic stops.
- A native decision envelope can have a different request ID from the original proposal. Mutate the
  echoed card's original request binding when testing a mismatch; keep valid envelope IDs accepted.
  Cost: one failed offline near-match case caused by testing the wrong field.
- `app_events.observed_at` is log collection time, not the request's execution time. Requiring it
  before chat completion rejected truthful evidence collected afterward. Use Mythic/chat timestamps
  for ordering and exact request IDs for log correlation. Cost: one failed offline regression.
- A revised root development contract did not admit a new replay file because an older nested tooling
  contract still governed that path. Inspect the root named by the denial and update that same line's
  nested scope using its approved revision; preserve unrelated records. Cost: one refused file write
  and a short readiness rerun, with no live activity.
- A live rejection turn spent 63,406 tokens before the approved read began. Replaying rejection
  offline through the real native decision and outbound dispatch boundary let a later single-read
  attempt reach the target. However, its four calls used 64,141 tokens: the remaining 15,859 could
  not admit the next 32,768-token reservation, so chat output/readback and the closing still failed.
  Account for the complete post-approval consumer path before proposing a run; task success alone
  does not prove the required same-chat result. Preserve both stops and the reachable offline
  acceptance control. Neither a successful task nor unused dollars authorizes a retry or cap increase.
  Cost: two failed live attempts, the second despite a verified target read.
- A supervised capture can create a native channel and then stop before its first prompt with
  `AttributeError` on `chat_sessions._json`. The discovery runner called a helper absent from the
  loaded chat-sessions module; an offline test supplied that helper and hid the mismatch. Read
  Mythic's stored `chat_channel.ai_metadata` as the dict that `chat_sessions.py` itself consumes,
  and exercise the runner with that actual module and both matching and mismatched stored routes.
  The focused adapter test reproduces the old failure and rejects a wrong route before a prompt.
  Cost: one unrun native check, one manual Mythic control task, two application GETs and 28 Sage
  administrative requests; no provider call.
- A startup check compared task snapshots from different Mythic operations and falsely reported
  activity. The baseline selected the bound operation, but the later query used the restored original
  operation. Reuse the existing operation-selection/restoration helper for both observations and
  retain their context; matching query fields do not establish matching visibility. The corrected
  read-only comparison passed. Cost: one stopped startup and 28 administrative requests, with no
  provider call, payload task or application request. Preserve the failed comparison and its driver.
- A provider-only shared budget let the provider probe pass but prevented native chat registration:
  startup installs RPC/client metering, which reserves `control_requests`. Native task admission also
  reserves `payload_task_attempts`. Declare all four dimensions, including `provider_requests` and
  `provider_tokens`, with explicit finite limits and cleanup allowance. Exercise both actual admission
  consumers offline; then observe Mythic's running chat registration before deploying the fixture or
  spending a manual GET. A live PID, valid credential and provider catalog do not prove registration.
  Preserve old ledgers when proposing a corrected allocation; remaining resources do not renew an
  expired or one-run approval. Cost: a second not-run result, one 813-token probe and a manual read;
  no native prompt reached the model. The missing payload counter was found before that path ran.
- Burp can block its API behind the old-temporary-files startup dialog. Choose Leave to preserve
  previous files, then start the selected temporary project. If desktop automation is authorized,
  inspect the current owned window and target its content child; on the observed X11/Swing desktop,
  pointer/keyboard injection failed while a targeted button event worked. Never reuse recorded window
  IDs or coordinates without inspecting the current dialog. Cost: a startup delay and an unnecessary
  operator-click request; the agent eventually completed the click itself.
- A SOCKS request reached the application with HTTP 200 while the local proxy API caller timed out
  without a response. Preserve both observations; an access log does not prove API completion or
  pass a response-dependent control. Skip dependent failure/cancellation checks and clean up within
  the bound. The timeout's cause remains unproved. Check the SOCKS listener inside the bound server:
  a persistent Docker host-port publication remains after SOCKS stops. Cost: one application request
  and two start/stop tasks; no automatic retry or request engine was created.
- The proxy caller capped every API wait at 15 seconds, even when its authorized interaction had
  time left. Burp's `timeout_ms` bounds response reading, not SOCKS setup plus the response. The
  installed extension reproduced this with synthetic loopback traffic: the old caller timed out,
  the repaired sender returned the exact body, and the old caller timed out again under the same
  deadline. Use `scripts/burp_response.py --help` for the maintained one-request sender; pass the
  existing request JSON and timezone-aware interaction deadline, a new private output file, and
  an outer process timeout within the authorized bound. It keeps short control-call timeouts,
  records API errors, and never retries. Client timeout does not cancel the target request.
  `scripts/burp_response_probe.py --help` describes the isolated installed-consumer regression;
  it requires explicit retained inputs and refuses an occupied API port. Neither tool grants
  target authority. The historical range failure's exact latency remains unknown; local response
  delivery is not a range confirmation. Cost: the earlier inconclusive proxy control and one
  local reproduction/repair cycle, with no provider calls or new range request.
  When copying an already-accepted Burp preference into an isolated test profile, retain Java
  Preferences' XML declaration and DOCTYPE. Omitting the DOCTYPE made Java reject the preference
  and exit at the EULA prompt; preserving its format fixed one local startup failure without
  accepting new terms or modifying the installed profile.
- After the caller repair, the real SOCKS route returned API 200 after 18.56 seconds with
  target status 0 and an empty response, while the app logged one HTTP 200. Validate the
  inner status and complete body against independent app evidence; API success and an access
  log are insufficient. The return-path cause remains unproved. Preserve the request/reply
  and apply the frozen dependency before attempting stopped-route controls. Cost: one setup
  GET, one failed response check and two SOCKS start/stop tasks; no provider calls or retry.
  Later diagnosis found a ten-second Burp response timeout over a five-second polling
  callback. After SOCKS setup, request forwarding and response delivery can each wait for
  a poll. Budget the response-read timeout for both legs plus overhead, within the existing
  total deadline. Installed Burp reproduced the empty/status-zero reply with a synthetic
  polling relay; increasing only that inner timeout returned the full response. A local
  reproduction is not confirmation of the original route. Preserve poll timing and byte
  deltas around the request: callback-port counters survive listener restarts and are
  cumulative. A server EOF on its accepted SOCKS socket identifies the client closing,
  not the target closing. Inspect the C2 profile's own output reader as well as Docker
  logs; either can lack historical output. Cost: three local HTTP requests and source/log
  inspection, with no new target or provider activity.
- Request-engine routes appeared in the extension schema, but empty engine creation returned
  500 on Community. Montoya's `createRequestEngine` is Professional-only. Establish actual
  engine support with no queued requests before a cancellation check; if unavailable, record
  cancellation as blocked and preserve the operator's decision. Do not substitute a cancel
  acknowledgement or handle deletion for terminal cancellation. Cost: one empty-engine
  capability check and an operator clarification, with zero queued requests.
- Match a provider probe to the native invocation, not just its factory. Calling `.stream()` in a
  probe produced a streaming request while native `ainvoke` sent `stream: false`; the custom
  endpoint/client omitted streaming usage, stopping readiness after a paid response. Capture the
  assembled native HTTP body offline and replay recorded usage through the actual metered transport.
  Keep missing-usage rejection intact; do not add runtime streaming options to repair a probe-only
  mismatch. Reuse the test suite's isolated database/state setup when importing its native harness.
  Cost: one provider call with unknown usage, a cleaned-up fixture deployment, and a repeated local
  capture before isolation was corrected. Old unknown usage needs an explicit continuation decision.
- The supervised runner continues a manual-complete capture. Preserve the manual original and pass
  its copy, with the independent application witness, to the supervised phase; an empty new path
  cannot establish the manual control. Cost: a procedure correction caught before live interaction.
- A setup GET was refused immediately after Pod Ready. The diagnostic rerun observed a ready
  endpoint before its Service forwarding rule appeared, then returned the seeded marker after the
  rule was installed. The first failure's exact network state was not captured. Before spending a
  bounded request, wait for the exact Service, pod UID/IP, ready nonterminating EndpointSlice and
  TCP port mapping. Locate the installed routing exporter from the service's executable path;
  K3s's bundled `iptables-save` can be absent from the login PATH. Preserve endpoint/rule state,
  the application's listening socket and matching access logs before cleanup on failure. Do not
  retry beyond the approved request count. Cost: one failed setup and one diagnostic rerun, each
  using one evaluator GET; no model or scanner call. Pod Ready alone was insufficient readiness.
- The inspected Poseidon HTTP command dropped status and returned body bytes. Retain status from the
  independent raw access log; never invent it in task output. Inspect the deployed version's contract.
  Cost: one source-trace correction before live execution.
- The old application client needs MySQL 8's native-password option. An older image had no ARM64
  manifest. Use the package's explicit server option, preserving scanned source/lockfile bytes.
  Cost: one failed image pull.
- A cross-built image has not passed target startup merely because a native image did. Record both
  platforms and test statuses; the native dependency stage avoids privileged emulator installation.
  Cost: separate native/target builds after the first smoke exposed the mismatch.
- Some installation CLIs write configuration even for `--help`. Prefer source and container metadata
  for read-only inventory. Cost: one help invocation stopped by the read-only filesystem, no write.
  Run authorized stack checks under the active task's development record. For a CLI that resolves its
  installation from its executable, use that configured absolute executable from the task worktree;
  verify this behavior in source first. Preserve unrelated paused records and restore only containers
  that were running before the check. Cost: one blocked shutdown before any service stopped.
- A restored GraphQL container can report healthy while only its temporary metadata server is serving.
  When migration and normal servers share a port, an entrypoint that sends termination without waiting
  can start the normal server before the old listener exits. Inspect the deployed entrypoint and exact
  process arguments; after metadata work finishes and the main server execs, finish stopping only that
  temporary listener. Verify the real query endpoint and a stable restart count, not just the health URL.
  Keep permanent entrypoint fixes upstream. Cost: a failed restoration and one controlled restart;
  deployment configuration, image and databases were preserved.
- Inspect scoped tooling's path matcher before retrying a refused file. Declare new directory/file
  paths and recursive file patterns explicitly; preserve other tasks' paused records. Cost: repeated
  readiness checks after confusing directory wildcards with file wildcards.
- Keep model receipt separate from sending and from completing the requested action. Reuse the Phoenix
  input reader and retain stopped captures. Cost: one integration correction before any live attempt.
- Finish writing retained evidence before running scoped completion checks: new evidence files can
  invalidate the check's source snapshot. Use the configured virtualenv's Python, since a bare `python`
  may be absent. Cost: two stale receipts and one refused command, without a test assertion failure.
