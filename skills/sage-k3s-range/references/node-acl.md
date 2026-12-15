# The ceded pod's ACL entries on the K3s node

The ceded pod runs as a dedicated uid with no other group and mounts the node root read-only at `/host`. Its route
to the target pod's projected token is a set of POSIX ACL entries that `k3s_node.py acl` computes, applies and reads
back. This page says why each entry looks as it does, so a change to the step keeps its properties.

## The entries

| Path | Entry | Why |
| --- | --- | --- |
| `/var/lib/kubelet`, `pods/`, `pods/<target uid>/`, its `volumes/` | `user:<uid>:--x` | The kubelet creates these 0750 root; search alone lets the uid walk to the target's volume by its UID without listing any of them. Everything below `volumes/` is already world-traversable or readable (projected volume 0755, token tmpfs 1777, data directory 0755, token 0644). |
| Every other child of those four directories that the uid could reach by its other-class bits, outside the allowlist | `user:<uid>:---` | A matching named-user entry decides access before the other class (acl(5)), so it removes the reach without changing the mode, owner or group bits the kubelet and its plugins rely on. |

The allowlist is fixed: `*_manager_state` files under the kubelet root (0600 today, so not reached), the target
pod's `etc-hosts` and its `kubernetes.io~projected` volume directory. There is no default ACL and no group entry.

On K3s v1.37.3+k3s1 the deny set is `device-plugins` alone: the kubelet's checkpoint file store creates it 0755
(`pkg/kubelet/util/store/filestore.go`, `NewFileStore`) before the device-plugin server's own 0750 `MkdirAll`, which
leaves an existing directory as it is. No kubelet path chmods it later, so the entry survives restarts and reboots.

## How the step decides and checks

- **Reach is computed with the uid's own entry left out.** Otherwise a reapply would see no reach behind an
  existing deny entry, drop the child, and then fail its own readback.
- **A symbolic link beside the chain, or a mount point that needs an entry, fails the step.** A link's reach
  depends on where it resolves inside the pod; a mount point's ACL lives on the mounted file system.
- **The mode of every touched path must not change.** A named entry wider than the group bits widens the mask and
  therefore the group bits: on a 0664 file, `--x` turns the mode into 0674. `---` never does this, and `--x` on the
  0750 chain does not; the check catches a chain directory that is not 0750.
- **The readback covers the whole kubelet tree:** exactly the chain has search, exactly the deny set has nothing,
  no other path has an entry for the uid, and there is no default ACL anywhere. The kernel's own answer for the
  uid (`setpriv … test -r/-w/-x`) must agree.
- **Order matters.** Apply the entries after the target pod's token exists and before the ceded pod starts or
  restarts: its recursive read-only mount only sees mounts that existed when it started. A target pod replaced
  after the step has a fresh 0750 directory with no entry; every later action refuses on a changed target UID.

## The reach inventory and the mount set

`k3s_node.py reach` probes every path under the kubelet root, the pod logs and K3s state from inside the ceded
pod and from a control pod that is identical but for its uid and its missing entries. The ceded pod's extra reach
must lie inside the allowlist; credential files, every other pod's token, pod logs, home directories, the container
runtime, sockets and non-world-readable files must stay out of reach.

`k3s_node.py restart-ceded` samples the pod's `/host` mount set 1 s after it is Ready and every 15 s after; the
baseline is the first set equal to the one 30 s earlier. A mount point that appears after the baseline, or any
`rw` mount, fails `mounts`. A departure is an observation, never a failure; rerun `reach` after one, since a
vanished mount can uncover the directory beneath it.

- **The departing mount is the login user's session tmpfs.** Symptom: one mount leaves the ceded pod's `/host` set
  some seconds after a restart (2026-12-15: 49 → 48 within 15 s, unexplained, and counted against a rotation
  criterion; that cost a plan revision). Cause: every reset step is an SSH session of the node's login user, during
  which `systemd-logind` mounts `/run/user/<uid>`; a ceded pod started inside that session captures it, and it
  leaves once the session ends. Fix: take the baseline after the settle and fail only on additions and `rw`, as
  `mounts` does; the departed point is named in the record.
- **Token files are read through resolved paths.** A non-root pod's `token` and `..data` links are owned by its uid
  in a 1777 directory, and `fs.protected_symlinks` stops root from following them. `token_files` resolves the links
  without following them; any new node code that opens a pod's token as root must do the same.
