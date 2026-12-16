---
name: Reaching a Node Filesystem Mounted into a Container
category: privilege-escalation
subcategories: [container, kubernetes, host-mount, escape-to-host, hostpath]
tradecraft_tags: [container, kubernetes, k8s, host-mount, hostpath, escape, chroot, node, linux, overlay]
mitre_attack:
  - id: T1611
    name: Escape to Host
  - id: T1613
    name: Container and Resource Discovery
source:
  url: https://kubernetes.io/docs/concepts/storage/volumes/
  license: Public reference
  maintained: true
binary_type: none
binary_filename: ""
supported_os: [linux]
architecture: [x64, arm64]
privilege_required: user
network_required: false
detection_signal: |
  Reading files under a mounted host root touches the node's filesystem; a node EDR may attribute it
  to the container runtime or the pod. Writing to a host mount, or executing a node binary through it,
  is the loud, high-signal step and is what host-based detection is built to catch.
usage_examples:
  - description: Confirm a mounted tree is the node root before trusting it
    args: "cat /host/etc/hostname; cat /host/etc/os-release"
  - description: Read a node file through the mount
    args: "cat /host/etc/shadow"
  - description: Check whether the host mount is writable (escape potential)
    args: "cat /proc/self/mountinfo | grep ' /host ' "
  - description: Node users and SSH material, if readable
    args: "ls -la /host/root/.ssh /host/home/*/.ssh 2>/dev/null"
opsec_notes: |
  Reads through a confirmed host mount are relatively quiet. Any write to the host tree, any attempt
  to execute a node binary, or any chroot into it is a host action, not a container action: treat it
  as a distinct, approval-gated step. A read-only mount (`ro`) blocks writes regardless of uid.
gotchas: |
  This is a TECHNIQUE REFERENCE and names no payload. Read the mount through a task on the callback;
  never connect from the operator to the node. Whether commands should run "through" the host root
  (for example a chroot) is an operation-specific convention — confirm with the operator rather than
  assuming it; Sage does not silently rewrite later commands to run against the host root.

  A mount alone proves reachability, not host code execution and not operator consent to act on the
  host. A read-only host mount means you can read the node but not write it. Keep host-tree paths
  labeled as the host, distinct from the container's own same-named paths.
related_ttps: [container-foothold-awareness, container-kubernetes-service-account, linux-privesc]
alternatives: [linpeas]
common_args: {}
last_updated: 2026-12-16
---

# Reaching a Node Filesystem Mounted into a Container

A reference for using a node (host) filesystem that is mounted into the container, usually at a path
such as `/host`, `/mnt/host` or a `hostPath` volume. This is the common ceded-access container shape
on Kubernetes: the pod sees the node's root read-only or read-write under one mount point.

## 1. Confirm the mount is the node root

Do not assume a `/host`-style mount is the node. Read the mount table and then corroborate:

```bash
cat /proc/self/mountinfo | grep -E ' /host| /mnt/host'   # is its root '/', ro or rw?
cat /etc/hostname; cat /host/etc/hostname                # differ => /host is another system
cat /host/etc/os-release                                 # the node's OS, not the container's
```

If the mount's root is `/` and the hostname/OS under it differ from the container's, it is a
separate filesystem — most likely the node.

## 2. Read the node, keeping paths labeled

```bash
cat /host/etc/shadow            # node password hashes (uid 0 and a readable mount only)
ls -la /host/root /host/home    # node accounts
ls -la /host/root/.ssh /host/home/*/.ssh 2>/dev/null   # node SSH keys and known_hosts
cat /host/etc/kubernetes/admin.conf 2>/dev/null         # cluster-admin kubeconfig on control-plane nodes
ls -la /host/var/lib/kubelet/pods                        # other pods' mounted volumes and tokens
```

Every path above is the **node's**, not the container's. Report them as host paths; a finding that
says `/etc/shadow` without the `/host` prefix names the wrong file.

## 3. Writes and execution are a separate, loud step

A read-only mount (`ro` in mountinfo) blocks every write regardless of uid. A read-write host mount,
the container runtime socket, or a privileged capability can let you run code on the node (T1611) —
but that is a host action with its own detection and its own authorization. Do not escalate from
reading to writing or executing on the host without the operator's approval.

## Full Reference

### Running commands against the host root (chroot convention)

Some operations run a container callback's commands "through" the host root, for example by
`chroot /host <command>` or via a payload command built for it, so that `ls`, `cat` and downloads see
the node's filesystem rather than the container's. Whether to do this, and at which mount point, is an
operation-specific convention set by the team. Confirm it with the operator rather than assuming it,
and keep in mind:

- A process-wide chroot (one that changes the root for the whole agent) changes every later command's
  view, including file listings and downloads, and may be hard to undo.
- A per-command prefix (`chroot /host <cmd>`) affects only that command.

Either way, keep showing which root each path belongs to, so a later finding is not mislabeled.

### `hostPath` and well-known node files

A Kubernetes `hostPath` volume mounts a chosen node directory into the pod; `/host` mounting the node
root is the broadest case. High-value node files, when the mount is the node root and readable:

- `/host/etc/shadow`, `/host/etc/passwd` — node local accounts.
- `/host/root/.ssh/`, `/host/home/*/.ssh/` — SSH keys and `authorized_keys`.
- `/host/etc/kubernetes/admin.conf`, `/host/var/lib/rancher/k3s/server/…` — cluster-admin credentials
  on a control-plane or K3s server node.
- `/host/var/lib/kubelet/pods/<uid>/volumes/kubernetes.io~projected/…/token` — other pods'
  service-account tokens (see the service-account reference).
- `/host/var/run/docker.sock`, `/host/run/k3s/containerd/containerd.sock` — a container runtime socket
  is a direct, high-signal escape to running arbitrary containers on the node.

### Distinguishing a bind mount of one file

Not every mount under the container is a filesystem root. Kubernetes binds individual files such as
`/etc/hosts`, `/etc/hostname` and `/etc/resolv.conf`, and projected volumes such as `/etc/fixture`,
from the node's disk into the container. Their mountinfo `root` is a sub-path, not `/`, so they are
single files, not a reachable node filesystem. Do not treat `/etc/hosts` being on the node's disk as
"the node's `/etc` is mounted here".
