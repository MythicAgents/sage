---
name: sage-k3s-range
description: Lifecycle of the one Ludus range that hosts the single-node K3s CTF fixture with a Poseidon callback in a ceded-access pod. Use to preflight it read-only, create, configure, install its provisioning role, deploy, snapshot, roll back or power that range, and on its node to start a fixture layout, limit pod egress, apply and check the ceded pod's ACL entries, reach inventory and /host mount set, install fresh CTF fragments, and stage the Poseidon callback. It refuses every other range ID and never touches GOAD or another range.
---

# Sage K3s range

**Before creating or deploying any Ludus range** (this one or another), read
[`references/new-ludus-range.md`](references/new-ludus-range.md): the Ludus 2.0.6 create, assign, router and
capacity-watch failures that earlier ranges already paid for, and the fix for each.

The range is bound in [`ludus/poseidon-kubernetes/binding.json`](../../ludus/poseidon-kubernetes/binding.json).
`scripts/k3s_range.py` acts on that range alone:

- Every command requires `--range-id`, and it must equal the binding's range ID.
- Every range request carries that ID, and every change first reads the range back. If Ludus answers for any
  other range (for example the API user's default range because the ID was ignored), nothing is sent.
- Snapshot and rollback act on the node VM alone (`vmids`); power acts on the node or on the bound range's VMs.
- Requests use verified TLS only (`LUDUS_CA_FILE`, `LUDUS_TLS_SERVER_NAME`, `LUDUS_CERT_SHA256` in the selected
  `.mcp.json` profile). A profile without them is refused.
- There is no delete, no VM-ID removal and no generic API call.

Changes need live authority for the exact step: creating the range, uploading a config, deploying, taking a
snapshot, rolling back and powering VMs all change a shared Proxmox host.

## Commands

From the repository root:

```bash
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> preflight --out <record.json>
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> preflight --expect-baseline <record.json>
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> status
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> create --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> put-config ludus/poseidon-kubernetes/range-config-staging.yml --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> deploy --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> tags
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> role-install --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> deploy --tags <user-role-tag> --only-role sage_poseidon_k3s --node-only --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> snapshot <name> --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> rollback <name> --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> poweroff all --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> router-repair-command
```

The command reads the Ludus key of the binding's user from the private env file named by
`SAGE_K3S_LUDUS_ENV` (`LUDUS_URL`, `LUDUS_API_KEY`; mode 0600, owned by you) and pins the server certificate from
the binding's TLS profile. `router-repair-command` is read-only: it prints the operator's one-line repair for the
range's Debian 11 router after a failed first deploy (see the reference).

`role-install` sends the fixture's provisioning role
([`ludus/poseidon-kubernetes/ansible/roles/sage_poseidon_k3s`](../../ludus/poseidon-kubernetes/ansible/roles/sage_poseidon_k3s))
as the Ludus client would, as a reproducible tar for the binding's user (user scope), and stops unless Ludus then
lists exactly one such role for that user; its record carries the tar's SHA-256. `deploy` without options runs
every play, the router's included; with `--tags`, `--only-role` and `--node-only` it runs only the named user role
on the node VM. `tags` reads the tag names the server accepts.

`preflight` is read-only. It records the Ludus server, user, accessible ranges and, for every other accessible
range, its VM power state and a digest of its snapshot list. `--expect-baseline` compares those with an earlier
record and exits 4 on any difference, so a run can show it left the other ranges as they were. Keep the records
in private history, not in the repository.

## Node steps: layout, egress, ACL entries, reach inventory, mount set

`scripts/k3s_reset.py` runs one action of `scripts/k3s_node.py` as root on the bound range's K3s node over SSH and
writes its JSON record. It reads the guest credential fresh from Ludus's inventory for the bound range (retrying for
`--wait-host` seconds when Ludus serves the inventory without host variables), never prints or stores it, refuses
an inventory address other than the one the range config gives, and checks the host key against the file named by
`SAGE_K3S_KNOWN_HOSTS`. Why the entries look as they do: [`references/node-acl.md`](references/node-acl.md).

```bash
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> layout --layout host-mounted --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> egress --c2 <ipv4>:<port> --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> acl
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> acl --apply --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> restart-ceded --target-uid <uid> --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> reach --target-uid <uid>
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> mounts --target-uid <uid> --baseline <restart-record.json>
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> fragments --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_reset.py --range-id <bound-id> --record <new.json> stage-poseidon --payload-file <prebuilt-poseidon> --yes
```

`acl` without `--apply` and `reach` and `mounts` only read; `layout`, `egress`, `acl --apply`, `restart-ceded`,
`fragments` and `stage-poseidon` change the node and need live authority for that step. `fragments` installs two
fresh, distinct CTF fragments into the route ConfigMap and the protected Secret (generated on the node, sent over
stdin, recorded only as digests). `stage-poseidon` copies a prebuilt static Poseidon binary to the node (scp),
streams it into the ceded pod over `kubectl exec` stdin and launches it detached; the payload comes from the private
run protocol (never the repo) and its callback is confirmed by the range's live check, not this step. The ceded pod
is busybox, which supplies the `base64`, `sha256sum` and `setsid` applets the staging uses. `layout` replaces the ceded pod (and, for `host-mounted`,
the control pod) from the manifests the role installed, and refuses before touching a pod unless every installed
manifest has the digest of this checkout's copy. `egress` takes the callback address from the private run protocol
(an IPv4 literal: pods get no DNS); it writes and loads the node's nftables filter and the ceded pod's NetworkPolicy
and reads both back. Run the ACL steps in this order: `acl --apply` (after the target pod's token exists),
`restart-ceded` with the target UID it reported, then `reach`. Exit 0 means every check held, 3 a missing
precondition (including a target pod replaced since the ACL step), 4 a failed check, 5 nothing ran.

## Tests

```bash
.venv/bin/python -m pytest -q skills/sage-k3s-range/tests
```
