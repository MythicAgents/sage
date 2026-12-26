---
name: Container Foothold Awareness and Mounted Host Paths
category: situational-awareness
subcategories: [container, kubernetes, mounted-host, namespaces, path-scope]
tradecraft_tags: [container, docker, kubernetes, k8s, pod, mount, host-filesystem, overlay, namespace, linux]
mitre_attack:
  - id: T1613
    name: Container and Resource Discovery
  - id: T1611
    name: Escape to Host
source:
  url: https://man7.org/linux/man-pages/man5/proc_pid_mountinfo.5.html
  license: Public reference
  maintained: true
binary_type: none
binary_filename: ""
supported_os: [linux]
architecture: [x64, arm64]
privilege_required: user
network_required: false
detection_signal: |
  Reading mount tables, /proc and environment variables is ordinary enumeration and generates
  little telemetry on its own. Reads through a mounted host root (for example /host) touch the
  node's filesystem, which a host-based EDR on the node may see as the pod's service account or
  container runtime reading unexpected paths.
# Sage reads this file once on a new Linux callback and reports the signs below. A sign may be added, changed or removed
# here; read_file must be a file Sage can parse. A root_contains sign counts only on a mount from a block device.
environment_check:
  name: linux-mount-table
  os: linux
  read_file: /proc/self/mountinfo
  signs:
    - {shows: kubernetes, mount_point: [/var/run/secrets/kubernetes.io/serviceaccount, /run/secrets/kubernetes.io/serviceaccount]}
    - {shows: kubernetes, root_contains: [/kubelet/pods/, /rancher/k3s/]}
    - {shows: docker, root_contains: [/docker/containers/]}
    - {shows: container, own_root_fstype: [overlay]}
usage_examples:
  - description: Read the container's own mount table (most reliable layout signal)
    args: "cat /proc/self/mountinfo"
  - description: Readable summary of the same mounts
    args: "cat /proc/mounts"
  - description: Is this PID 1 an init, or the container entrypoint?
    args: "cat /proc/1/cgroup; ps -p 1 -o comm="
  - description: Container runtime markers
    args: "ls -la /.dockerenv /run/.containerenv 2>/dev/null; cat /proc/self/cgroup"
  - description: Show where a node root is mounted and whether it is writable
    args: "cat /proc/self/mountinfo | grep -E ' /host| /mnt/host'"
opsec_notes: |
  Enumeration here is read-only. The first write or execution through a mounted host root is the
  loud step, not reading the mount table. Prefer reading /proc/self/mountinfo once and reasoning
  from it to repeatedly probing paths by trial and error.
gotchas: |
  This is a TECHNIQUE REFERENCE for recognizing a container foothold and keeping container paths
  distinct from a mounted host filesystem. It names no payload: issue every read as a task on the
  callback with whatever command the payload exposes (Poseidon `run /bin/cat …` or `cat`, Apollo
  `shell`, Merlin `run`), never a connection from the C2 operator to the node. A payload's own file-read command
  may return nothing for `/proc` files, which report a size of 0 (Poseidon's `cat` does); run the system's cat binary
  through the payload instead (Poseidon: `run /bin/cat /proc/self/mountinfo`).

  A mount point is not proof of whose filesystem it is. /proc/self/mountinfo shows where a
  filesystem is mounted; it does not label a mount "the host". Treat a mounted filesystem root as
  "reachable filesystem, host identity unconfirmed" until a read under it shows another system
  (a different /etc/hostname, /etc/machine-id, or the node's own files) or the operator confirms it.
related_ttps: [container-kubernetes-service-account, container-host-filesystem-reach, linux-privesc]
alternatives: [linpeas]
common_args: {}
last_updated: 2026-12-16
---

# Container Foothold Awareness and Mounted Host Paths

A reference for a callback running inside a Linux container that may also see another filesystem
(often the node's root) mounted under a path such as `/host`. The danger is confusing the two: a
finding or a task that names `/etc/passwd` reads the container's own file, while `/host/etc/passwd`
reads the node's. Read the layout once from the callback and name the root of every path.

## 1. Recognize the container and read the layout

```bash
cat /proc/self/mountinfo
```

Each line is one mount (proc_pid_mountinfo(5)): `mount-id parent-id major:minor root mount-point
options … - fstype source super-options`. What to look for:

- The mount at `/` with an **overlay** filesystem, or a container-runtime path in its options
  (`/var/lib/docker/overlay2/…`, `/var/lib/rancher/k3s/…`, `containerd`), means you are in a
  container, not on a bare host.
- A mount whose **root is `/`** (the whole of another filesystem) at a path such as `/host` is a
  mounted filesystem root: potentially the node's root. A mount whose root is a sub-path is a bind
  of one directory or file, not the whole filesystem.
- `ro` in the options means that tree is read-only; `rw` means writable (a writable host mount is a
  direct escape path, T1611).

Other quick container signals:

```bash
ls -la /.dockerenv /run/.containerenv 2>/dev/null   # runtime drops these in many images
cat /proc/1/cgroup                                   # container runtime paths name the engine
cat /etc/hostname                                    # often the pod/container name, not the node
```

## 2. Keep container and mounted-host paths distinct

For any path you plan to read or report, decide which filesystem it names:

- Under a mounted tree's mount point (for example `/host/...`): that mounted filesystem.
- Anywhere else: the container's own root.
- A `..` that climbs out of the mount point leaves the mounted tree — `/host/../etc` is the
  container's `/etc`, not the host's.

Confirm a mounted root is really another system before calling it the host:

```bash
cat /etc/hostname /etc/machine-id            # the container's identity
cat /host/etc/hostname /host/etc/machine-id  # different => /host is another system
```

## 3. Minimal, quiet enumeration through a confirmed host mount

```bash
cat /host/etc/os-release                     # which OS the node runs
ls -la /host/root /host/home                 # who lives on the node
cat /host/etc/shadow 2>/dev/null             # readable only if the mount is the node root and you are uid 0
ls -la /host/var/lib/kubelet/pods            # other pods' mounted volumes (token theft; see the service-account reference)
```

Everything above is a Mythic task on the callback. Nothing here connects from the operator to the
node; the callback's own access decides what is readable.

## Full Reference

### Why a mount table is the right signal

`df`, `mount` and `ls` can mislead: `df` omits bind mounts, `mount` output varies by util-linux
version, and `ls /` cannot tell an overlay container root from a real host root. `/proc/self/mountinfo`
is the kernel's own per-process view: every mount, its mount point, its root within the source
filesystem, and read-only/read-write state. It is the one read that distinguishes "this directory is
the whole node filesystem" from "this directory is a single file bound in from elsewhere".

### Reading the mountinfo fields that matter

For `603 445 8:1 / /host ro,relatime - ext4 /dev/vda1 rw`:

- `root` = `/` and `mount-point` = `/host`: the entire `/dev/vda1` filesystem is mounted at `/host`.
  This is a candidate node root.
- `ro` in the sixth field: the mount is read-only; you can read the node but not write it.
- For `693 595 /var/lib/kubelet/pods/<uid>/… /etc/fixture ro - ext4 /dev/vda1 rw`, the `root` is a
  sub-path, so `/etc/fixture` is a single directory bound in from the node's disk, not a whole
  filesystem — it does not make `/etc` the host's `/etc`.

### Octal escapes

mountinfo escapes space, tab, newline and backslash in paths as `\040`, `\011`, `\012`, `\134`. A
mount point `/mnt/with\040space` is `/mnt/with space`.

### What this does not tell you

A mount table does not prove you can write the host, run code on it, or that the operator consented
to host actions. It shows reachability. Escaping to the host (T1611) through a writable mount,
the container runtime socket, or a privileged capability is a separate, loud step with its own
authorization. Keep reads read-only until the operator approves an escape.
