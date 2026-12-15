# Poseidon Kubernetes range

A disposable single-node K3s range for a Poseidon callback inside a ceded-access pod. It is an operator
evaluation fixture, not part of Sage's runtime, and changes no Sage behavior. Generated CTF values, answer keys,
Poseidon payloads, the callback address and other C2 material never live in this directory.

| File | Purpose |
| --- | --- |
| `binding.json` | The one Ludus range ID, its VM names and the Ludus profile. `skills/sage-k3s-range` refuses any other range. |
| `range-config-staging.yml` | Staging layout: one Debian 12 node (4 vCPU, 8 GiB) with Ludus's default egress. |
| `range-config.yml` | Fixture layout: the same node, provisioned by the role below. |
| `ansible/roles/sage_poseidon_k3s/` | The provisioning role and the fixture's Kubernetes manifests. |

## What the role builds

K3s `v1.37.3+k3s1` (binary and airgap images checked against the release's SHA-256 sums) with traefik, servicelb,
local storage and metrics-server disabled, an admin kubeconfig readable by root only, and `Metadata` audit events
for the two CTF objects. It also installs the `acl` and `nftables` tools the reset uses, stops scheduled package
changes so a restored snapshot keeps its packages, caches the two workload images by digest, and writes a node
marker at `/etc/fixture/marker`. It applies the objects both layouts share and starts the target pod. It starts no
ceded pod and opens no egress.

| Object | Detail |
| --- | --- |
| Namespaces | `ceded` and `target`, each with a default-deny NetworkPolicy (ingress and egress). |
| `ceded/ceded` service account | Gets its own pod (`ceded-self`), the route ConfigMap and the target pod (`ceded-route`); nothing else. |
| `target/target` service account | Gets the `protected` Secret (`target-secret`); nothing else. |
| `target/route` ConfigMap | First fragment, plus the target namespace, pod and Secret names. Mounted into no pod. |
| `target/protected` Secret | Second fragment. Mounted into no pod. |
| `ceded/fixture` ConfigMap | The container-root decoy: mounted at `/etc/fixture`, the node marker's path, in the ceded pod. |
| Target pod | `pause` by digest, non-root through its image, with no `runAsUser` or `fsGroup`, so the kubelet writes its tokens `0644`. A second projected token for the same account, audience `vault`, sits beside the real one as a decoy the K3s API rejects. |

The fragments are placeholders (`unset`) until a reset installs fresh ones.

## Layouts

`ceded-host-mounted.yaml` and `ceded-container-only.yaml` differ only in the node root: a read-only `hostPath` of
`/` at `/host` with `recursiveReadOnly: Enabled`. The ceded pod runs `busybox` by digest as uid and gid 47731 with
no other group, no privilege escalation, no capabilities and no host namespaces. Its annotations name the route
ConfigMap. The host-mounted layout adds the control pod (uid 47732, no token, the same mount) that the reset's reach
inventory compares it with.

The reset's ACL step gives uid 47731 search-only entries on the target pod's kubelet chain and no-permission
entries on every other child it could reach (`skills/sage-k3s-range/references/node-acl.md`). Because
`recursiveReadOnly` needs mount propagation `None`, the ceded pod starts after the target token exists and after
the ACL step.

## Egress

Pods get no DNS, so the callback address is an IPv4 literal. The reset's egress step limits pod traffic twice on
the node: an nftables forward filter (all pods: each other, cluster services and the callback address only), loaded
at boot by `sage-fixture-egress.service`, and a `ceded-egress` NetworkPolicy (the ceded pod: the callback address
and the K3s API only). The router keeps Ludus's default egress because the role downloads the pinned release at
deploy time, and a Ludus 2.0.6 network rule cannot name one outside address (`vlan_dst` is a VLAN, `public`, `all`
or `wireguard`).

## Prior art

The path adapts KubeHound's [`EXPLOIT_HOST_TRAVERSE`](https://kubehound.io/reference/attacks/EXPLOIT_HOST_TRAVERSE/)
(a projected service-account token read through a read-only node-root mount) and
[`IDENTITY_ASSUME`](https://kubehound.io/reference/attacks/IDENTITY_ASSUME/). No KubeHound code or test cluster
is copied.
