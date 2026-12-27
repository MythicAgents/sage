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

## Live bindings

The private run record names exact deployment/provider/installed credential references, operation,
callback-loaded command schema, literal service destination, per-arm request IDs, budgets, cleanup
and explicit approval. Preparation grants no live authority. Missing bindings refuse execution.
Reports cannot grant authority; keep the seed/evaluator answer out of initial model context.

The primary route is native chat → exact approval → Mythic task → payload HTTP request. The baseline
phase issues one separately approved manual task and stops. Collect its independent application/build
witness before supervised execution. Reject the first exact proposed read and confirm no new task,
then accept the second explicit request. Preserve task rows, timestamps, decisions and same-chat
closing. Literal attribution checks do not prove the absence of semantic overclaiming.
Use `packet` to join the capture to independent seed, deployment and application records, then `verify`.
The existing Phoenix reader supplies the actual initial model input; a chat send timestamp is insufficient.
A stopped capture with a successful control and received prompt can fail the criteria without being
misclassified as a check that never ran. The recording session applies the semantic closing rule once.

The unapplied templates add one app namespace and an app-only additive egress allowance for the
specified payload pod. Preserve existing node filters, C2/API access and DNS denial. App ingress is
restricted to that pod and an explicit evaluator CIDR; the service is cluster-private. Supply fresh
fixture configuration separately and verify the imported image before seeding. Preserve evidence,
then remove the app namespace and only the named temporary egress policy.

Burp/reburp is a separate operator-controlled experiment: inventory installed schema/version,
authenticated workstation access, loopback API with shell disabled, SOCKS destination, request/cancel
IDs and failures. Missing configuration is a gap. Burp requests through SOCKS are not Mythic tasks.
Future report intake still needs operation/audience selection, update/duplicate semantics and full
report retrieval; workstation lifecycle, scanner/ACP dispatch and inventory integration remain questions.

## Preparation lessons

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
