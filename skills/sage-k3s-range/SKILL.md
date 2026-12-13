---
name: sage-k3s-range
description: Lifecycle of the one Ludus range that hosts the single-node K3s CTF fixture with a Poseidon callback in a ceded-access pod. Use to preflight it read-only, create, configure, deploy, snapshot, roll back or power that range. It refuses every other range ID and never touches GOAD or another range.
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
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> snapshot <name> --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> rollback <name> --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> poweroff all --yes
.venv/bin/python skills/sage-k3s-range/scripts/k3s_range.py --range-id <bound-id> router-repair-command
```

The command reads the Ludus key of the binding's user from the private env file named by
`SAGE_K3S_LUDUS_ENV` (`LUDUS_URL`, `LUDUS_API_KEY`; mode 0600, owned by you) and pins the server certificate from
the binding's TLS profile. `router-repair-command` is read-only: it prints the operator's one-line repair for the
range's Debian 11 router after a failed first deploy (see the reference).

`preflight` is read-only. It records the Ludus server, user, accessible ranges and, for every other accessible
range, its VM power state and a digest of its snapshot list. `--expect-baseline` compares those with an earlier
record and exits 4 on any difference, so a run can show it left the other ranges as they were. Keep the records
in private history, not in the repository.

## Tests

```bash
.venv/bin/python -m pytest -q skills/sage-k3s-range/tests
```
