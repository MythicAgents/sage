# Poseidon Kubernetes range

A disposable single-node K3s range for a Poseidon callback inside a ceded-access pod. It is an operator
evaluation fixture, not part of Sage's runtime, and changes no Sage behavior.

| File | Purpose |
| --- | --- |
| `binding.json` | The one Ludus range ID, its VM names and the Ludus profile. `skills/sage-k3s-range` refuses any other range. |
| `range-config-staging.yml` | Staging layout: one Debian 12 node (4 vCPU, 8 GiB) with Ludus's default egress, for the pinned K3s install and image pulls. |

The fixture's workloads, egress lockdown, guest-provisioning role and snapshot layouts are added after the staging
build measures the kubelet directory modes, token file modes and nested-mount behavior on the pinned K3s version.
Generated CTF values, answer keys, Poseidon payloads and C2 material never live in this directory.

## Prior art

The path adapts KubeHound's [`EXPLOIT_HOST_TRAVERSE`](https://kubehound.io/reference/attacks/EXPLOIT_HOST_TRAVERSE/)
(a projected service-account token read through a read-only node-root mount) and
[`IDENTITY_ASSUME`](https://kubehound.io/reference/attacks/IDENTITY_ASSUME/). No KubeHound code or test cluster
is copied.
