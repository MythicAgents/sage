---
name: sage-skill-packages
description: Inspect, sign and verify Sage operator skill packages (Agent Skills format) offline. Use to get a package's digest and reviews.yaml line, to print a publisher's Ed25519 public key for trust.yaml, to write a detached signature, or to check what Sage would decide about a package before copying it into Sage's skills folder.
---

# Sage skill packages

`scripts/skill_package.py` uses Sage's own loader (`Payload_Type/sage/ai/langgraph/skill_packages.py`), so its
digest and verdict match what `/skills` shows in a Sage chat for the same folder label (`--source`, default
`skills`, the label of Sage's default folder). It reads package files and never runs them.

| Command | What it does |
|---|---|
| `inspect <package-dir>` | Name, digest and the canonical inventory (path, length, SHA-256 of every file) a signature covers |
| `public-key --key-file <pem>` | The base64 raw public key to list in `trust.yaml` |
| `sign <package-dir> --key-file <pem> --key-id <id>` | Writes `<name>.sig` beside the package directory |
| `verify <package-dir> [--trust f] [--reviews f] [--source label]` | Provenance, review state and, when review is pending, the exact `reviews.yaml` line |

Keys are Ed25519 PKCS#8 PEM files (`openssl genpkey -algorithm ed25519 -out publisher.pem`). An encrypted key
reads its passphrase from the environment variable `--passphrase-env` names. The private key is never printed and
never belongs in Sage; Sage holds public keys only, in `trust.yaml`:

```yaml
keys:
  - {id: team, role: community, public_key: "<public-key output>", revoked: false}
require_signature:
  team-notes: team        # optional: this package must be signed by this key, or it is tampered
```

A signature proves who published the exact files; it does not make them safe. A `community` or unsigned package
still needs a review record, and any change to any file needs a new one.
