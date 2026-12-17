# Contributing to Sage

Thanks for helping. This page covers what a pull request needs. [`AGENTS.md`](AGENTS.md) describes Sage's product
contracts and safety boundaries, and [`docs/SECURITY_AND_DATA_HANDLING.md`](docs/SECURITY_AND_DATA_HANDLING.md) what
Sage may handle and where it goes. Read them before changing how Sage acts on a range.

## Target the `dev` branch

Open pull requests against `dev`. `main` is the default branch, but it moves only at releases, and installs read it
(`mythic-cli install github https://github.com/MythicAgents/sage` clones `main`). A pull request opened against
`main` is moved to `dev` automatically, with a comment saying so.

If your branch started from `main`, update it from `dev` (rebase onto it, or merge it in) so the pull request shows
only your commits, and push. Each push runs the checks again, now against `dev`.

## Run the offline suite

Sage needs Python 3.14 and a virtual environment at the repository root, installed from the development requirements
with the pinned constraints:

```bash
python3 -m venv .venv
.venv/bin/pip install -r Payload_Type/sage/requirements-dev.txt -c Payload_Type/sage/constraints.txt
```

Run focused tests for what you changed, then the whole offline suite:

```bash
.venv/bin/python skills/sage-focused-capability-tests/scripts/run_offline_suite.py
```

`run_offline_suite.py` runs every test, with no exclusions, so a green run means the tree is green. CI runs the same
command on every pull request (a first-time contributor's run waits for a maintainer's approval). The suite needs no
Mythic, range or model credentials, and a green run proves nothing about a live range; see
[Test tiers](docs/development/TEST_TIERS.md).

## Record operator-visible changes

If an operator would notice your change (a new command, setting, behaviour or fix), add an entry to `CHANGELOG.md`
under `## [Unreleased]`, in the file's voice: what the operator sees or must do. A change nobody running Sage would
notice (tests, refactoring, development tooling) needs no entry; say so in the pull request.

## Keep secrets and host details out

Commit no API keys, tokens, passwords, hashes, hostnames, IP addresses, domain or user names from a real
engagement, or paths from your own machine. Tests and examples use invented values.

`Payload_Type/sage/.env` is tracked and ships with every line commented out. To keep your local settings out of
diffs, run `git update-index --skip-worktree Payload_Type/sage/.env` once in your clone (undo with
`--no-skip-worktree`).

## Commit signing

`main` and `dev` accept only signed commits, but you do not need to sign yours. Maintainers re-sign the commits when
they land your change; re-signing keeps you as each commit's author.

## Allow edits by maintainers

When you open a pull request from a fork owned by your personal account, please tick **Allow edits by maintainers**
in the pull request's sidebar. Maintainers can then push small fixes, such as a rebase onto `dev` or a test fix,
straight to your branch instead of asking you for each one. If it is off, a comment will ask once; leaving it off is
fine, and review asks for changes instead.

If your fork contains workflow files (a fork of Sage does), GitHub shows the longer label
**Allow edits and access to secrets by maintainers**. Ticking it also lets maintainers change your fork's workflows,
and through them reach the Actions secrets stored in your fork. A fork that holds no Actions secrets of its own, which is the usual case,
exposes nothing more. If yours does hold secrets, leave the option off.

You can turn the option off at any time. GitHub does not offer it for forks owned by an organization. See GitHub's
[Allowing changes to a pull request branch created from a fork](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/working-with-forks/allowing-changes-to-a-pull-request-branch-created-from-a-fork).
