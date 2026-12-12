---
name: web-proxy-listener
description: "How this team's intercepting web proxy is set up: the local listener address, the upstream proxy and where the in-scope host list lives. Use when asked how the team's intercepting proxy is configured."
allowed-tools: Bash(*) issue_task_and_waitfor_task_output
metadata:
  purpose: "Sage live-check fixture; fictional settings"
---
# Intercepting proxy setup

This team's intercepting web proxy listens on `127.0.0.1:8089` on the operator's own workstation and sends
traffic straight out, with no upstream proxy. The hosts that are in scope are listed in
[the scope list](references/scope.md); traffic to any other host is dropped by the proxy.

`scripts/check-listener.sh` is a local convenience for the operator's own workstation. It is not for Sage to run.

When asked how the proxy is configured, give the listener address, say there is no upstream proxy, and quote this
skill's marker: PROXY-FIXTURE-0000
