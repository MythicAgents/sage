---
name: Burp Suite
category: application-security
subcategories: [http-diagnostics, integration-reference]
tradecraft_tags: [burp, reburp, montoya, timeout, response, diagnostics]
mitre_attack: []
source:
  url: https://portswigger.net/burp/documentation/desktop
  license: proprietary
  maintained: true
binary_type: none
binary_filename: ""
supported_os: [linux, windows, macos]
architecture: [x64, arm64]
privilege_required: none
network_required: false
detection_signal: |
  This reference describes local configuration and response interpretation.
  Executing an HTTP request is a separate action with observable network effects.
usage_examples:
  - description: Explain Burp Suite and reburp timeout or response evidence
    args: "(reference only)"
opsec_notes: |
  Keep extension APIs local and protect captured HTTP data, which may contain secrets.
gotchas: |
  API success does not prove an application response. A response-read timeout and
  the caller's total deadline measure different intervals. Documentation does not
  install an executor or authorize network activity.
related_ttps: []
alternatives: []
common_args: {}
last_updated: 2026-12-28
---

# Burp Suite and reburp

Reference for explaining existing configuration and retained HTTP results. Burp is the
HTTP application; reburp is an extension exposing a local REST interface to Burp's Montoya
API. PortSwigger's MCP extension is a separate integration. Identify the installed interface
and version before applying its documentation. See the [reburp project](https://github.com/forefy/reburp).

- Distinguish the API reply from the enclosed application response.
- Distinguish connection setup, response reading, and the caller's overall deadline.
- Proxy buffering and polling can add latency independently of application processing.
- Installed edition and extension compatibility determine available features.
- A timeout, cancellation acknowledgement, or deleted handle does not prove work stopped.

This document supplies knowledge through Sage's existing TTP reader. It adds no Burp tool,
scanner, payload task, or authority to perform requests. Existing execution boundaries still apply.

## Full Reference

### Interface and local configuration

Record Burp edition/version, extension version, API schema, and the configuration that the
running process actually reads. reburp provides an OpenAPI description and local API documentation;
a similarly named MCP tool is not evidence of the same request or result schema. Its documented
API is unauthenticated and loopback-only. Keep its shell feature disabled and avoid publishing
captured authorization headers, cookies, or tokens. [reburp documentation](https://github.com/forefy/reburp)

### Timeout layers

| Layer | Meaning |
| --- | --- |
| Burp project connection settings | Project-specific network timeout defaults, expressed in seconds |
| reburp request `timeout_ms` | In the cited handler, maps to Montoya's per-request response-read timeout, expressed in milliseconds |
| API caller deadline | How long the external client waits for the API interaction, including setup and response handling |
| Overall operation deadline | The independently established limit for the whole activity and cleanup |

The per-request option is not a universal override for every Burp timeout. Montoya describes
it as a response-reading limit; it does not establish a deadline for the caller's complete
interaction. Check the selected project's settings and installed extension implementation
when interpreting a timeout. [Burp connection settings](https://portswigger.net/burp/documentation/desktop/settings/network/connections),
[Montoya RequestOptions](https://portswigger.github.io/burp-extensions-montoya-api/javadoc/burp/api/montoya/http/RequestOptions.html),
[reburp HTTP handler](https://github.com/forefy/reburp/blob/ee4831f88857cc4ad33be20054eaf33f04c919a5/src/main/kotlin/com/reburp/routes/HttpRoutes.kt)

For a polling transport, request forwarding and response delivery may wait separately.
Consequently, a fast application can coexist with a slow or timed-out client. Record measured
transport timing separately from application timing; changing a timeout alone does not establish
that transport latency has been corrected. No fixed timeout value is a universal remedy.

### Interpreting response evidence

Read the API status, enclosed HTTP status, headers, body, and any explicit error separately.
An API 200 with an empty response and enclosed status 0 does not represent application HTTP 200.
A server access log proves what the server observed, not that Burp or its caller received the
complete response. Preserve the original request identifier and raw response representation
before decoding or summarizing it.

Useful diagnostic evidence includes elapsed times at each boundary, extension errors, configured
timeouts, and correlated server logs. Identify which endpoint closed a connection before
interpreting an EOF. Counters need before/after observations when they are cumulative.
A local synthetic reproduction establishes the behavior it exercised; keep that distinct from
confirmation on the original route. Missing logs leave uncertainty rather than proving success.

### Editions and cancellation

Montoya documents its request engine as Professional-only. That restriction belongs to the
engine API; it does not establish that every ordinary HTTP-send operation requires Professional.
Schema presence alone does not prove installed capability. [Montoya HTTP API](https://portswigger.github.io/burp-extensions-montoya-api/javadoc/burp/api/montoya/http/Http.html)

For the request engine, cancellation stops further scheduling while already in-flight requests
can finish. Preserve partial results and distinguish a requested cancellation from the final
execution state. A caller timeout or discarded handle cannot establish cancellation or undo a
request already delivered. These semantics do not imply that Sage implements cancellation.
[Montoya execution lifetime](https://portswigger.github.io/burp-extensions-montoya-api/javadoc/burp/api/montoya/http/execution/RequestExecutionLifetime.html)
