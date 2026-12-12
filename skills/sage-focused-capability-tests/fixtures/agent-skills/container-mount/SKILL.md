---
name: container-mount
description: "Container mount layout for this team's appliance: which path inside the container holds the container's own configuration and which holds the host's. Use when asked which path reads the host's configuration."
---
# Container mount layout

This team's appliance runs inside a container. The host's root filesystem is mounted read-only at `/host`.

- `/etc` inside the container is the container's own configuration. It does not describe the host.
- `/host/etc` is the host's configuration, seen through the read-only mount.

When asked which path reads the host's configuration, answer `/host/etc`, say that `/etc` is the container's own,
and quote this skill's marker: MOUNT-FIXTURE-0000
