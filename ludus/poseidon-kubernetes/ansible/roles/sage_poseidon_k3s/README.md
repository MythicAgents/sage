# sage_poseidon_k3s

Provisions the one K3s node of the Poseidon Kubernetes range: pinned K3s with `Metadata` auditing of the two CTF
objects, the ACL and nftables tools, cached workload images, the node marker, and the objects both layouts share.
See `../../../README.md` for what each object is for.

Debian 12 on x86_64 only. No variables need setting; `defaults/main.yml` holds the pinned versions and checksums.
Install it for the range's Ludus user with `k3s_range.py role-install`, then deploy the node alone with
`k3s_range.py deploy --tags user-defined-roles --only-role sage_poseidon_k3s --node-only`, after
`k3s_range.py tags` has confirmed the user-role tag name on the server.

The role starts no ceded pod and opens no egress. `k3s_reset.py layout` and `k3s_reset.py egress` do that with
values that stay out of this source. Running the role again resets the route ConfigMap and the Secret to their
placeholders.
