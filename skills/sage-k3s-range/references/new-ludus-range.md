# Creating a new Ludus range: lessons from Ludus 2.0.6

Read this before creating or deploying any new Ludus range. It collects what range creation on a Ludus 2.0.6
server has cost before, so the next range does not rediscover it. The deployed server's source is the authority
(tag `2.0.6`, commit `f71d5823a202956f2f2a5efd79d30dcee0bf3097`); a newer local `ludus` CLI's help can describe
behavior the server does not have.

## Before the first write

- **One range, one non-admin user.** Bind the range ID and its Ludus user in a file (as
  `ludus/poseidon-kubernetes/binding.json` does) and drive it through a command that refuses every other range ID
  and every other or admin user (`skills/sage-k3s-range/scripts/k3s_range.py --binding <file>`). Do not use the GOAD
  range's key for new ranges.
- **Every request carries `rangeID`.** Ludus applies a request without it to the user's *default* range, and the
  existing `ludus.py` sends a bare path when no range is selected. Read the range back and require Ludus to answer
  with the same `rangeID` before any change.
- **Verified TLS only.** The Tailscale host name is not in the server certificate. Pin the presented certificate and
  use a name that is in its SAN (`LUDUS_CA_FILE`, `LUDUS_TLS_SERVER_NAME`, `LUDUS_CERT_SHA256`). For Proxmox reads,
  use an address that is in the Proxmox certificate's SAN. Never fall back to an unverified connection.
- **Keys stay in mode-0600 files** and travel by environment variable or stdin, never as arguments. Never delete a
  range's generated credential record: a session that did lost the range's only copy. Never copy a Ludus server
  config (`/opt/ludus/ansible/server-config.yml`, `/opt/ludus/config.yml`) to scratch: it holds admin secrets.
- **Shared-host checks, as root, by the operator:** the user's and its `ludus-token`'s rights on any protected VM,
  the `SHARED` pool members, and `prevent_user_ansible_add`. Prefix binaries with their path (`/usr/sbin/pveum`,
  `/usr/bin/pvesh`, `/usr/sbin/qm`). The agents' own host access is a read-only SFTP account; anything that needs a
  shell, `qm` or a Ludus admin key is an operator one-liner.
- **Role upload can run code on the Ludus host** while `prevent_user_ansible_add` is false. Upload no role that has
  not been reviewed line by line.
- **Reaching range guests.** The Ludus host's Tailscale node advertises the range networks (`10.0.0.0/8`) and the
  router control network (`192.0.2.0/24`), so operator and evaluator tooling on the tailnet reaches a range VM's
  `10.<range number>.<vlan>.<octet>` address directly, without the Ludus WireGuard config. Range guests reach tailnet
  addresses (for example a Mythic C2 listener) through the same route under Ludus's default egress. Sage itself
  never connects to a range guest; only its Mythic tasks do.
- **Capacity watch.** Take a sample, then run the watch unbuffered (`python3 -u`) as its own long-lived process and
  check it is alive (`kill -0`, under `set -e`) before every power-on or deploy. A buffered watch loses its samples
  when stopped; a watch started inside a short command session dies with it.
- **Reach Proxmox over the tailnet, not the LAN.** A LAN address of the Proxmox host is reachable only while the
  operator's workstation is on that LAN; on 2026-12-15 the sample timed out there and stalled readiness. The Ludus
  host's short MagicDNS name resolves to its tailnet address, and Proxmox's default node certificate lists the short
  host name and its FQDN in its SAN, so `--base-url https://<node short name>:8006` keeps verified TLS. Confirm with
  `openssl s_client -connect <name>:8006 </dev/null | openssl x509 -noout -ext subjectAltName`.
- **`memory.available` can be absent.** Proxmox 8.4 node status may return only `total`, `used` and `free`; the
  capacity check then refuses until `--allow-derived-ram` is given. Give it only after reading
  `/nodes/<node>/apt/versions` and seeing `libpve-common-perl` at 8.3.1 or later, where `used` already excludes cache.

## Create

- **Name the user in the create.** `CreateRange` grants access only to the users listed in `userID`. Without it the
  range, its pool and network exist with no user, and its creator gets HTTP 403 on every read.
- **Expect HTTP 502 even on success.** The user-facing server proxies `/ranges/create` to the root service on
  `127.0.0.1:8081`, and in 2.0.6 the proxied body arrives doubled (`ContentLength=194 with Body length 388` in the
  `ludus-server` journal). The root service still creates the range; only the answer is lost. Read back before any
  retry: HTTP 404 `not in database` means no record; HTTP 403 `does not have access` means the record exists but
  is not yours.
- **`ludus range assign` cannot fix an undeployed range.** It always runs the access playbook, which needs a running
  router, then rolls the assignment back. Have the operator delete the empty range
  (`ludus range rm-range -r <id> --no-prompt`) and create it again with `userID`.
- **`ludus` admin errors print secrets.** A failed access playbook echoes its environment, including the admin
  Proxmox token secret. Ask the operator to redact such output before pasting it.

## Deploy

- **The Debian 11 router fails its first deploy.** Ludus clones the router from the Debian 11 template, whose
  `bullseye-security` repository moved to `archive.debian.org`. The deploy stops at `Install dbus for systemd
  hostname changes` (`python3-apt` 404, then a `libpam-systemd`/`systemd` version mismatch). A retry also waits for
  SSH on the router's static control address `192.0.2.{100 + range number}` (`ludus.yml:24`), which the failed run
  never set. One operator command inside the router fixes both: point the security source at the signed archive,
  refresh with `APT::Update::Error-Mode=any`, install `python3-apt dbus libpam-systemd`, and add the control address
  as a secondary address. `k3s_range.py ... router-repair-command` prints it for the bound range. Signature checks
  stay on. The added address is lost if the router powers off before the redeploy sets it permanently.
- **A deploy answer of HTTP 200 only means it started.** Poll the range state until `SUCCESS` or `ERROR`, and read
  the log tail with credential-like values redacted.
- **Inventory addresses can be missing.** Ludus takes guest addresses from the QEMU agent; when it does not answer,
  the inventory IP is `null`. Do not guess an address; wait, or have the operator read the agent.
- **Host variables sit on one group's entry, usually `running`.** The inventory lists each host under several groups
  (the range ID, `<range>_linux_endpoints`, `debian`, `running`, ...) and puts its variables (address, user,
  passwords) on only one of those entries; the others are empty dicts. Ansible merges them; a reader that looks only
  under `children[<range ID>]` sees "no host variables". On 2026-12-13 that misreading was taken for Ludus dropping
  the variables, and a rotation measurement was lost; on 2026-12-15 it cost 20 minutes of retries before the
  merged read worked on the first try. Merge the host's entries across every group of the bound range's inventory,
  then check the address; never fill a gap with a guessed or remembered credential.
- **What a repaired router looks like.** On range 18 (2026-12-13), the repair took the router to `systemd`
  247.3-7+deb11u8 with no version mismatch, and the retried deploy built the router and a Debian 12 node in about
  two minutes (`SUCCESS`).
- **A power-on returns before the VM shows running.** A node step sent seconds after `poweron node` found Ludus
  still reporting the node off and stopped with exit 5 ("nothing ran"); on 2026-12-15 that cost a stop-rule judgement
  in a live build. `k3s_reset.py` now reads the power state again every 10 s for `--wait-host` seconds before it reads
  any credential.
- **One timed-out capacity request ends the watch.** The capacity watch exits nonzero on the first failed sample
  (`status request failed: curl exit 28`), and a contract that names a failed sample as a stop then stops the run,
  even when the next sample, taken by hand, is fine. On 2026-12-15 this stopped a snapshot build between two steps.
  Take every snapshot only after a clean shutdown, so a stop leaves a disk that a resume can snapshot unchanged.
- **Snapshots honor `vmids` on 2.0.6.** A snapshot sent with `vmids: [node]` created it on the node VM alone; the
  router got none. Rollback takes the same list.
- **Guest access after deploy.** `GET /api/v2/range/ansibleinventory?rangeID=<id>` returns YAML text under
  `result`, with each guest's address, user and passwords. Read it in memory, pass the SSH password through
  `SSH_ASKPASS` with a dedicated `known_hosts`, and send the sudo password on stdin to `sudo -S`, never in a command
  line, file or log. Run root scripts from a remote temp file with stdin closed, so no command can read the sudo
  password. Guest credentials are template defaults: treat them as range-local, never as secret-free.
- **Root cannot follow a non-root pod's token links.** A pod with `runAsUser` gets its projected `token` and `..data`
  links owned by that uid inside the 1777 volume directory, and `fs.protected_symlinks=1` stops even root from
  following them (`open ...: permission denied`). A root evaluator reads such a token through the resolved path,
  `readlink -f <volume>/token`. On 2026-12-15 this cost one rerun of a measurement.
- **The Debian 12 server template has no `curl` and no CA bundle.** Install `ca-certificates` (and `curl` if a step
  uses it) before downloading anything, and check every download's SHA-256 against a value fetched separately on the
  dev VM. Without the bundle, Ansible's `get_url` stops with `CERTIFICATE_VERIFY_FAILED: unable to get local issuer
  certificate`, and image pulls fail the same way. On 2026-12-15 the fixture role's first deploy failed this way
  although this lesson already named the package; the role's test now requires the bundle before any download.
- **The ceded pod is busybox; its applets do the staging.** The measured busybox (`a7dbc319…`) supplies `base64`,
  `sha256sum`, `setsid`, `cat`, `sh`, `tar`, `find` and `stat`. The reset streams the payload in as base64 over
  `kubectl exec` stdin (`base64 -d`), verifies it with `sha256sum`, and launches it with `setsid` detached, then
  checks the launched PID under `/proc`. There is no `curl`, no DNS and no `pgrep` guaranteed; the payload's callback
  host is an IPv4 literal and egress is limited to it.
- **Template user IDs.** The template's login user is uid 1000. A pod or service that runs as uid 1000 and sees
  the host filesystem reads that user's private files; pick an unused uid for fixtures.
- **Keep what a failed write said.** Record the HTTP status and Ludus's error text for every failed change; a lost
  error text has cost a whole revision before.
- **Ludus 2.0.6 does not report a role's scope.** `GET /api/v2/ansible` answers rows of `name`, `version` and `type`
  only; the `global` field the current client shows comes from later servers. A readback can confirm that the role
  is listed once for the user, not that the install stayed in user scope. On 2026-12-15 a readback that required
  `global: false` refused a role it had just installed, and the install was run a second time.
- **Read Ludus's schema and client, not its web pages.** The documentation site renders in the browser, so a fetch
  of a page returns an empty shell or 404. The range-config keys are in `https://docs.ludus.cloud/schemas/range-config.json`,
  and request shapes (role upload, deploy body, query parameters) are in the client source, `ludus-client/cmd/` and
  `ludus-client/rest/` in the Ludus GitLab repository. On 2026-12-15 the page fetches cost one research round.

## After

Power off what the next step does not need, confirm it by reading the range back, then stop the capacity watch.
Removing a range is its own decision.
