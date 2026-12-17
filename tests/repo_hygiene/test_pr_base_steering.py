"""Pull request base steering: outside pull requests against `main` move to `dev`, and personal forks are asked to
allow edits by maintainers.

Runs the real `.github/scripts/pr_base_steering.py`, through the workflow's own `run:` block, against a local stand-in
for GitHub's REST API, and asserts the exact requests it sends. It also reads the workflow the way the runner would,
to keep it from ever checking out or running pull request code. Nothing here talks to GitHub.

The pull request fixtures follow the shape of a real outside pull request read from the REST API (a fork owned by a
personal account, opened against `main` and moved to `dev` by hand), with every name replaced. Its state before the
move (base `main`) is reconstructed from the pull request's timeline.
"""
from __future__ import annotations

import copy
import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import threading
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "pr_base_steering.py"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "pr-base-steering.yml"
CONTRIBUTING = REPO_ROOT / "CONTRIBUTING.md"
PR_TEMPLATE = REPO_ROOT / ".github" / "pull_request_template.md"
HYGIENE = Path(__file__).resolve().parent / "test_repo_hygiene.py"

REPO = "example-org/sage"
NUMBER = 8
TOKEN = "fake-token-for-the-local-stub"
BOT = "github-actions[bot]"
RETARGET_MARKER = "<!-- pr-base-steering:retarget -->"
EDITS_MARKER = "<!-- pr-base-steering:maintainer-edits -->"
PR_PATH = f"/repos/{REPO}/pulls/{NUMBER}"
COMMENTS_PATH = f"/repos/{REPO}/issues/{NUMBER}/comments"
CONTRIBUTING_URL = f"https://github.com/{REPO}/blob/dev/CONTRIBUTING.md"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def steering():
    assert SCRIPT.is_file(), f"missing {SCRIPT.relative_to(REPO_ROOT)}"
    return _load(SCRIPT, "pr_base_steering")


# --- Pull request fixtures ------------------------------------------------------------------------------------------

BASE_REPO = {
    "full_name": REPO,
    "default_branch": "main",
    "html_url": f"https://github.com/{REPO}",
    "fork": False,
    "owner": {"login": "example-org", "type": "Organization"},
}


def _fork(owner_type: str = "User", name: str = "contributor/sage") -> dict:
    return {
        "full_name": name,
        "default_branch": "main",
        "html_url": f"https://github.com/{name}",
        "fork": True,
        "owner": {"login": name.split("/")[0], "type": owner_type},
    }


def make_pr(*, base: str = "main", head_ref: str = "fix-typo", head_repo="fork", can_modify: bool = False,
            state: str = "open", title: str = "Fix a typo") -> dict:
    if head_repo == "fork":
        head_repo = _fork()
    elif head_repo == "org-fork":
        head_repo = _fork("Organization", "contributor-org/sage")
    elif head_repo == "same":
        head_repo = copy.deepcopy(BASE_REPO)
    return {
        "number": NUMBER,
        "state": state,
        "title": title,
        "maintainer_can_modify": can_modify,
        "author_association": "FIRST_TIME_CONTRIBUTOR",
        "base": {"ref": base, "label": f"example-org:{base}", "repo": copy.deepcopy(BASE_REPO)},
        "head": {"ref": head_ref, "repo": head_repo},
    }


def bot_comment(body: str) -> dict:
    return {"id": 1, "body": body, "user": {"login": BOT, "type": "Bot"}}


# --- 1. Decision cases ----------------------------------------------------------------------------------------------

RETARGET_ONLY = ["retarget", "comment:retarget"]
ASK = ["comment:maintainer-edits"]

DECISION_CASES = [
    ("personal fork to main, edits off", make_pr(), set(), RETARGET_ONLY + ASK),
    ("personal fork to main, edits on", make_pr(can_modify=True), set(), RETARGET_ONLY),
    ("organization fork to main, edits off", make_pr(head_repo="org-fork"), set(), RETARGET_ONLY),
    ("personal fork to dev, edits off", make_pr(base="dev"), set(), ASK),
    ("personal fork to dev, edits on", make_pr(base="dev", can_modify=True), set(), []),
    ("same-repo dev to main (release)", make_pr(head_ref="dev", head_repo="same"), set(), []),
    ("same-repo release/1.2 to main", make_pr(head_ref="release/1.2", head_repo="same"), set(), []),
    ("same-repo feature/x to main", make_pr(head_ref="feature/x", head_repo="same"), set(), RETARGET_ONLY),
    # Rejected near-matches of the release exemption: each is still retargeted.
    ("fork's own branch named dev", make_pr(head_ref="dev"), set(), RETARGET_ONLY + ASK),
    ("fork's own branch named release/x", make_pr(head_ref="release/x"), set(), RETARGET_ONLY + ASK),
    ("same-repo release (no slash)", make_pr(head_ref="release", head_repo="same"), set(), RETARGET_ONLY),
    ("same-repo release-x", make_pr(head_ref="release-x", head_repo="same"), set(), RETARGET_ONLY),
    ("same-repo dev2", make_pr(head_ref="dev2", head_repo="same"), set(), RETARGET_ONLY),
    ("same-repo Dev (case differs)", make_pr(head_ref="Dev", head_repo="same"), set(), RETARGET_ONLY),
    ("deleted fork (head repo null)", make_pr(head_ref="dev", head_repo=None), set(), RETARGET_ONLY),
    ("closed pull request", make_pr(state="closed"), set(), []),
    ("closed same-repo feature", make_pr(state="closed", head_ref="feature/x", head_repo="same"), set(), []),
    # Comments already posted are not posted again; the base still moves if it is still main.
    ("both markers present", make_pr(), {RETARGET_MARKER, EDITS_MARKER}, ["retarget"]),
    ("retarget marker present, already on dev", make_pr(base="dev", can_modify=True), {RETARGET_MARKER}, []),
    ("ask marker present, still off", make_pr(base="dev"), {EDITS_MARKER}, []),
]


@pytest.mark.parametrize("label,pr,markers,expected", DECISION_CASES, ids=[c[0] for c in DECISION_CASES])
def test_decide(steering, label, pr, markers, expected):
    assert steering.decide(pr, markers) == expected, label


# --- 2. The script end to end against a local stand-in for the REST API ---------------------------------------------

class StubGitHub:
    """Serves one pull request and its comments, applies writes to that state, and records every request."""

    def __init__(self, pr: dict, comments: list[dict] | None = None):
        self.pr = copy.deepcopy(pr)
        self.comments = list(comments or [])
        self.requests: list[dict] = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status: int, payload) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                url = urlsplit(self.path)
                body = json.loads(raw) if raw else None
                stub.requests.append({
                    "method": self.command, "path": url.path, "query": parse_qs(url.query), "body": body,
                    "raw": raw.decode(), "authorization": self.headers.get("Authorization"),
                })
                if self.command == "GET" and url.path == PR_PATH:
                    return self._reply(200, stub.pr)
                if self.command == "GET" and url.path == COMMENTS_PATH:
                    query = parse_qs(url.query)
                    per_page = int(query.get("per_page", ["30"])[0])
                    page = int(query.get("page", ["1"])[0])
                    return self._reply(200, stub.comments[(page - 1) * per_page: page * per_page])
                if self.command == "PATCH" and url.path == PR_PATH:
                    stub.pr["base"]["ref"] = body["base"]
                    return self._reply(200, stub.pr)
                if self.command == "POST" and url.path == COMMENTS_PATH:
                    stub.comments.append(bot_comment(body["body"]))
                    return self._reply(201, stub.comments[-1])
                return self._reply(404, {"message": "Not Found"})

            do_GET = do_PATCH = do_POST = do_PUT = do_DELETE = _handle

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def writes(self) -> list[dict]:
        return [r for r in self.requests if r["method"] != "GET"]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stubs():
    made = []
    yield lambda *args, **kwargs: made.append(StubGitHub(*args, **kwargs)) or made[-1]
    for stub in made:
        stub.close()


def _workflow() -> dict:
    assert WORKFLOW.is_file(), f"missing {WORKFLOW.relative_to(REPO_ROOT)}"
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steering_step() -> dict:
    steps = _workflow()["jobs"]["steer"]["steps"]
    runs = [step for step in steps if "run" in step]
    assert len(runs) == 1, "the steering job has exactly one run step"
    return runs[0]


def run_workflow_step(stub: StubGitHub, tmp_path: Path, action: str = "opened", extra_event: dict | None = None,
                      pr: dict | None = None):
    """Run the workflow's own `run:` block the way the runner does (`bash -e`), with the runner's own variables."""
    event = {"action": action, "number": NUMBER, "pull_request": pr or stub.pr}
    event.update(extra_event or {})
    event_path = tmp_path / f"event-{len(stub.requests)}.json"
    event_path.write_text(json.dumps(event))
    step = _steering_step()
    env = {key: value for key, value in os.environ.items() if not key.startswith("GITHUB_")}
    env.update({key: str(value) for key, value in step.get("env", {}).items()})
    assert env["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    env.update({
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_API_URL": stub.url,
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_EVENT_NAME": "pull_request_target",
    })
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60
    )


def _comment_bodies(stub: StubGitHub) -> list[str]:
    return [r["body"]["body"] for r in stub.writes() if r["method"] == "POST"]


def test_personal_fork_against_main_is_moved_with_both_comments_then_left_alone(stubs, tmp_path):
    stub = stubs(make_pr())
    result = run_workflow_step(stub, tmp_path)
    assert result.returncode == 0, result.stderr

    writes = [(r["method"], r["path"], r["body"]) for r in stub.writes()]
    assert writes[0] == ("PATCH", PR_PATH, {"base": "dev"})
    assert [(m, p) for m, p, _ in writes] == [("PATCH", PR_PATH), ("POST", COMMENTS_PATH), ("POST", COMMENTS_PATH)]
    assert all(set(body) == {"body"} for m, _, body in writes if m == "POST")
    retarget, ask = _comment_bodies(stub)
    assert retarget.startswith(RETARGET_MARKER) and "`dev`" in retarget and CONTRIBUTING_URL in retarget
    assert ask.startswith(EDITS_MARKER) and "Allow edits by maintainers" in ask and CONTRIBUTING_URL in ask
    assert all(r["authorization"] == f"Bearer {TOKEN}" for r in stub.requests)

    # A second run on the same pull request, and a title-only edit after the move, write nothing.
    before = len(stub.writes())
    assert run_workflow_step(stub, tmp_path, "reopened").returncode == 0
    edited = {"changes": {"title": {"from": "Fix a typo"}}}
    assert run_workflow_step(stub, tmp_path, "edited", edited).returncode == 0
    assert len(stub.writes()) == before


def test_a_stale_event_payload_is_judged_by_the_live_pull_request(stubs, tmp_path):
    """A re-run carries the old payload (base main); the script reads the live base (dev) and does nothing."""
    stub = stubs(make_pr(base="dev", can_modify=True), [bot_comment(RETARGET_MARKER + "\nMoved.")])
    result = run_workflow_step(stub, tmp_path, pr=make_pr(base="main"))
    assert result.returncode == 0, result.stderr
    assert stub.writes() == []


def test_switching_a_pull_request_back_to_main_moves_it_without_a_second_comment(stubs, tmp_path):
    stub = stubs(make_pr(can_modify=True), [bot_comment(RETARGET_MARKER + "\nMoved.")])
    edited = {"changes": {"base": {"ref": {"from": "dev"}}}}
    assert run_workflow_step(stub, tmp_path, "edited", edited).returncode == 0
    assert [(r["method"], r["path"], r["body"]) for r in stub.writes()] == [("PATCH", PR_PATH, {"base": "dev"})]


def test_markers_on_a_later_comment_page_are_found(stubs, tmp_path):
    filler = [{"id": n, "body": "LGTM", "user": {"login": "someone", "type": "User"}} for n in range(150)]
    stub = stubs(make_pr(base="dev"), filler + [bot_comment(EDITS_MARKER + "\nPlease allow edits.")])
    assert run_workflow_step(stub, tmp_path).returncode == 0
    assert stub.writes() == []
    pages = [r["query"].get("page") for r in stub.requests if r["path"] == COMMENTS_PATH]
    assert pages == [["1"], ["2"]]


def test_a_marker_pasted_by_someone_else_does_not_suppress_the_comment(stubs, tmp_path):
    pasted = {"id": 2, "body": EDITS_MARKER, "user": {"login": "contributor", "type": "User"}}
    stub = stubs(make_pr(base="dev"), [pasted])
    assert run_workflow_step(stub, tmp_path).returncode == 0
    assert [(r["method"], r["path"]) for r in stub.writes()] == [("POST", COMMENTS_PATH)]
    assert _comment_bodies(stub)[0].startswith(EDITS_MARKER)


@pytest.mark.parametrize("pr", [
    make_pr(head_ref="dev", head_repo="same"),
    make_pr(head_ref="release/1.2", head_repo="same"),
    make_pr(base="dev", can_modify=True),
    make_pr(head_repo="org-fork", base="dev"),
    make_pr(state="closed"),
], ids=["release dev->main", "release/1.2->main", "fork to dev, edits on", "org fork to dev", "closed"])
def test_negatives_send_no_write(stubs, tmp_path, pr):
    stub = stubs(pr)
    result = run_workflow_step(stub, tmp_path)
    assert result.returncode == 0, result.stderr
    assert stub.writes() == []


def test_an_api_error_fails_the_run_visibly(stubs, tmp_path):
    stub = stubs(make_pr())
    stub.server.RequestHandlerClass.do_GET = lambda handler: handler._reply(500, {"message": "Server Error"})
    result = run_workflow_step(stub, tmp_path, pr=make_pr())
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert stub.writes() == []


# --- 3. Injection probe ---------------------------------------------------------------------------------------------

def test_pull_request_values_are_only_ever_data(stubs, tmp_path):
    sentinels = [tmp_path / name for name in ("dollar", "backtick", "quote", "owner")]
    hostile = {
        "title": f"$(touch {sentinels[0]}) `touch {sentinels[1]}`",
        "head_ref": f'x"; touch {sentinels[2]}; "',
        "fork": f"$(touch {sentinels[3]})/sage`id`",
    }
    pr = make_pr(title=hostile["title"], head_ref=hostile["head_ref"])
    pr["head"]["repo"] = _fork(name=hostile["fork"])
    pr["body"] = "::error::forged annotation\n::add-mask::x"
    stub = stubs(pr)
    result = run_workflow_step(stub, tmp_path)
    assert result.returncode == 0, result.stderr

    assert not any(path.exists() for path in sentinels)
    assert [(r["method"], r["path"]) for r in stub.writes()] == [
        ("PATCH", PR_PATH), ("POST", COMMENTS_PATH), ("POST", COMMENTS_PATH)
    ]
    for request in stub.requests:
        for value in (*hostile.values(), "touch", "forged annotation"):
            assert value not in request["path"] and value not in request["raw"]
    # Nothing a contributor wrote reaches the log, where it could be read as a workflow command.
    output = result.stdout + result.stderr
    for value in (*hostile.values(), "touch", "forged", "add-mask"):
        assert value not in output


# --- 4. Workflow structure ------------------------------------------------------------------------------------------

def _triggers(document: dict):
    # YAML 1.1 reads a bare `on` key as boolean true.
    return document.get("on", document.get(True))


def test_workflow_runs_only_on_pull_request_target_with_the_three_activity_types():
    assert _triggers(_workflow()) == {"pull_request_target": {"types": ["opened", "reopened", "edited"]}}


def test_every_job_holds_only_contents_read_and_pull_requests_write():
    document = _workflow()
    assert document.get("permissions", {}) == {}
    assert list(document["jobs"]) == ["steer"]
    for job in document["jobs"].values():
        assert job["permissions"] == {"contents": "read", "pull-requests": "write"}


def test_checkout_takes_the_default_branch_commit_without_credentials():
    steps = _workflow()["jobs"]["steer"]["steps"]
    checkouts = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1
    options = checkouts[0].get("with", {})
    assert options.get("persist-credentials") is False
    for forbidden in ("ref", "repository", "allow-unsafe-pr-checkout", "token", "ssh-key"):
        assert forbidden not in options, forbidden


def test_every_action_is_pinned_to_a_full_commit():
    text = WORKFLOW.read_text(encoding="utf-8")
    uses = re.findall(r"^\s*(?:-\s*)?uses:\s*(\S+)", text, re.MULTILINE)
    assert uses, "the workflow uses no actions"
    for reference in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", reference), reference


def test_no_expression_inside_run_and_no_secret_but_the_token():
    document = _workflow()
    for job in document["jobs"].values():
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), step
    text = WORKFLOW.read_text(encoding="utf-8")
    assert re.findall(r"secrets\.\w+", text) == ["secrets.GITHUB_TOKEN"]
    assert _steering_step()["env"] == {"GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}
    for banned in ("actions/cache", "upload-artifact", "download-artifact"):
        assert banned not in text, banned


# --- 5. Only this workflow uses pull_request_target -----------------------------------------------------------------

def _events(document: dict) -> set[str]:
    triggers = _triggers(document)
    if isinstance(triggers, str):
        return {triggers}
    return set(triggers)


def test_the_existing_workflows_parse_and_declare_triggers():
    files = {path.name: path for path in WORKFLOWS.glob("*.y*ml")}
    assert set(files) >= {"ci.yml", "codeql.yml", "container.yml", "version-check.yml"}
    for path in files.values():
        assert _events(yaml.safe_load(path.read_text(encoding="utf-8"))), path.name


def test_no_other_workflow_uses_pull_request_target():
    """The repository policy allows the event for the steering workflow's file only; keep every other off it."""
    users = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        if path.name == WORKFLOW.name:
            continue
        text = path.read_text(encoding="utf-8")
        if "pull_request_target" in _events(yaml.safe_load(text)) or "pull_request_target" in text:
            users.append(path.name)
    assert users == []


def test_the_event_scan_catches_a_second_user(tmp_path):
    """The scan above can fail: a workflow that names the event in any trigger form is reported."""
    for form in ("on: pull_request_target\n", "on: [push, pull_request_target]\n",
                 "on:\n  pull_request_target:\n    types: [opened]\n"):
        assert "pull_request_target" in _events(yaml.safe_load(form)), form


# --- 6. Contributor files -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", [CONTRIBUTING, PR_TEMPLATE], ids=["CONTRIBUTING.md", "pull_request_template.md"])
def test_contributor_files_name_the_rules(path):
    assert path.is_file(), f"missing {path.relative_to(REPO_ROOT)}"
    text = path.read_text(encoding="utf-8")
    for required in ("`dev`", "run_offline_suite.py", "CHANGELOG.md", "[Unreleased]", "maintainer"):
        assert required in text, f"{path.name} does not name {required}"


def test_contributing_guide_names_githubs_longer_label_and_signing():
    text = CONTRIBUTING.read_text(encoding="utf-8")
    assert "Allow edits by maintainers" in text
    assert "Allow edits and access to secrets by maintainers" in text
    assert "skip-worktree" in text
    assert re.search(r"sign", text, re.IGNORECASE)


def test_contributor_files_carry_no_private_context_or_personal_paths():
    hygiene = _load(HYGIENE, "repo_hygiene_rules")
    for path in (CONTRIBUTING, PR_TEMPLATE, SCRIPT, WORKFLOW):
        relative = str(path.relative_to(REPO_ROOT))
        text = path.read_text(encoding="utf-8")
        assert hygiene._private_context_offenders(relative, text) == []
        assert not hygiene._LAYOUT_PATH_RE.search(text), relative
