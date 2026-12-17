#!/usr/bin/env python3
"""Steer outside pull requests from `main` to `dev`, and ask personal forks to allow edits by maintainers.

Sage takes changes on `dev`; `main`, the default branch, moves only at releases. GitHub opens pull requests against the
default branch, so this script, run by `.github/workflows/pr-base-steering.yml` on `pull_request_target`, moves an open
pull request based on the default branch to `dev` and comments once to say why. Pull requests from this repository's
own `dev` or `release/*` branches are left alone: they are releases. A pull request from a fork owned by a personal
account, with maintainer edits off, gets one comment asking for them.

The script never reads or runs pull request code. It takes only the pull request number from the event file, then
reads the live pull request and its comments from the REST API, so a re-run with an old event payload is still judged
on the current state. Every value a contributor controls (title, body, branch, fork name) stays data: it is never
printed and never sent back in a request. Standard library only, so it runs on the runner's own Python.

Inputs, all set by the runner except the token, which the workflow passes in `env`:
GITHUB_TOKEN, GITHUB_API_URL, GITHUB_REPOSITORY and GITHUB_EVENT_PATH.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

TARGET_BRANCH = "dev"
RELEASE_PREFIX = "release/"
BOT_LOGIN = "github-actions[bot]"
RETARGET_MARKER = "<!-- pr-base-steering:retarget -->"
EDITS_MARKER = "<!-- pr-base-steering:maintainer-edits -->"
PER_PAGE = 100
FORK_EDITS_DOCS = (
    "https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/working-with-forks/"
    "allowing-changes-to-a-pull-request-branch-created-from-a-fork"
)


def decide(pr: dict, markers: set[str]) -> list[str]:
    """The actions for one pull request's live state, given the markers this workflow's earlier comments carry.

    Returns, in order, any of "retarget", "comment:retarget" and "comment:maintainer-edits". Branch names are
    compared exactly: no case folding, and only `release/` with its slash counts as a release branch.
    """
    if pr.get("state") != "open":
        return []
    base, head = pr["base"], pr["head"]
    base_repo, head_repo = base["repo"], head.get("repo")
    same_repo = head_repo is not None and head_repo.get("full_name") == base_repo["full_name"]
    head_ref = head.get("ref") or ""
    release = same_repo and (head_ref == TARGET_BRANCH or head_ref.startswith(RELEASE_PREFIX))

    actions = []
    if base["ref"] == base_repo["default_branch"] and base["ref"] != TARGET_BRANCH and not release:
        actions.append("retarget")
        if RETARGET_MARKER not in markers:
            actions.append("comment:retarget")
    personal_fork = (
        head_repo is not None and not same_repo and (head_repo.get("owner") or {}).get("type") == "User"
    )
    if personal_fork and pr.get("maintainer_can_modify") is not True and EDITS_MARKER not in markers:
        actions.append("comment:maintainer-edits")
    return actions


def comment_body(kind: str, pr: dict) -> str:
    """A fixed comment. The only value taken from the pull request is this repository's own address."""
    guide = f"{pr['base']['repo']['html_url']}/blob/{TARGET_BRANCH}/CONTRIBUTING.md"
    default_branch = pr["base"]["repo"]["default_branch"]
    if kind == "retarget":
        return "\n".join([
            RETARGET_MARKER,
            f"Thanks for the pull request. Sage takes changes on the `{TARGET_BRANCH}` branch: "
            f"`{default_branch}` moves only at releases, and installs read it. This pull request was opened "
            f"against `{default_branch}`, so it has been moved to `{TARGET_BRANCH}` automatically.",
            "",
            f"Checks that already ran here tested it against `{default_branch}`. To run them against "
            f"`{TARGET_BRANCH}`, update your branch from `{TARGET_BRANCH}` (rebase onto it, or merge it in) and "
            "push. Any new push runs the checks again.",
            "",
            f"The [contributing guide]({guide}) covers the rest: the offline suite, the CHANGELOG entry and "
            "commit signing.",
        ])
    if kind == "maintainer-edits":
        return "\n".join([
            EDITS_MARKER,
            "Please consider ticking **Allow edits by maintainers** in this pull request's sidebar. It lets "
            "maintainers push small fixes to your branch instead of asking for each one.",
            "",
            "If your fork has workflow files, GitHub labels the option **Allow edits and access to secrets by "
            f"maintainers**. The [contributing guide]({guide}#allow-edits-by-maintainers) explains what that "
            "grants and when it is safe to allow. Leaving it off is fine: review will ask for changes instead. "
            f"GitHub's help: [allowing changes to a pull request branch created from a fork]({FORK_EDITS_DOCS}).",
        ])
    raise ValueError(kind)


class ApiError(RuntimeError):
    pass


class Api:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "pr-base-steering")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = response.read()
        except urllib.error.HTTPError as error:
            raise ApiError(f"{method} {path.split('?')[0]} returned HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise ApiError(f"{method} {path.split('?')[0]} failed: {error.reason}") from None
        return json.loads(payload) if payload else None


def bot_markers(api: Api, repo: str, number: int) -> set[str]:
    """Markers in this workflow's own earlier comments. A marker pasted by anyone else does not count."""
    markers: set[str] = set()
    page = 1
    while True:
        comments = api.request("GET", f"/repos/{repo}/issues/{number}/comments?per_page={PER_PAGE}&page={page}")
        for comment in comments:
            if (comment.get("user") or {}).get("login") != BOT_LOGIN:
                continue
            body = comment.get("body") or ""
            markers.update(marker for marker in (RETARGET_MARKER, EDITS_MARKER) if marker in body)
        if len(comments) < PER_PAGE:
            return markers
        page += 1


def pull_request_number(event_path: str) -> int:
    with open(event_path, encoding="utf-8") as handle:
        number = json.load(handle)["pull_request"]["number"]
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ValueError("the event carries no pull request number")
    return number


def steer(environ) -> list[str]:
    repo = environ["GITHUB_REPOSITORY"]
    number = pull_request_number(environ["GITHUB_EVENT_PATH"])
    api = Api(environ["GITHUB_API_URL"], environ["GITHUB_TOKEN"])
    pr = api.request("GET", f"/repos/{repo}/pulls/{number}")
    actions = decide(pr, bot_markers(api, repo, number))
    # The base moves before any comment, so no comment claims a move that failed.
    for action in actions:
        if action == "retarget":
            api.request("PATCH", f"/repos/{repo}/pulls/{number}", {"base": TARGET_BRANCH})
        else:
            api.request("POST", f"/repos/{repo}/issues/{number}/comments",
                        {"body": comment_body(action.split(":", 1)[1], pr)})
    # Only the number and fixed action names are printed: contributor text in the log could be read as a
    # workflow command.
    print(f"pull request {number}: " + (", ".join(actions) if actions else "nothing to do"))
    return actions


def main() -> int:
    try:
        steer(os.environ)
    except (ApiError, KeyError, ValueError, OSError) as error:
        print(f"::error::pull request base steering failed: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
