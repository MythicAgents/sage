"""The node-side ACL step and reach checks, on a real file system with the real setfacl and getfacl.

The kubelet-shaped tree uses the modes recorded on the K3s node on 2026-12-15 (ACL feasibility steps 10, 30 and 50:
kubelet root children, the target chain and its projected token volume), owned by the test user instead of root.
Neither owner is the ceded uid, so the uid's access is decided the same way. What the tests cannot do without root
is ask the kernel as uid 47731; `model_reach` applies the acl(5) check to the real getfacl readback instead, and the
narrowed re-check on the node runs the kernel check and the in-pod probes.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "k3s_node.py"
SPEC = importlib.util.spec_from_file_location("k3s_node", SCRIPT)
NODE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(NODE)

X, Y = 47731, 47732
TARGET = "b3db01df-7f53-4f61-bee6-d52a56a6d322"
OTHER_POD = "3fdef09f-90c0-4e95-9b85-fab07ec188bd"
TOKEN_DIR = "kube-api-access-62hl6"
DATA_DIR = "..2026_12_15_13_14_03.1574454575"

pytestmark = pytest.mark.skipif(not (shutil.which("setfacl") and shutil.which("getfacl")),
                                reason="needs the acl tools")

# Kubelet root children as recorded on the node (step 10): mode, type.
ROOT_CHILDREN = {
    "actuated_pods_state": (0o600, "f"), "allocated_pods_state": (0o600, "f"), "checkpoints": (0o700, "d"),
    "cpu_manager_state": (0o600, "f"), "device-plugins": (0o755, "d"), "dra_manager_state": (0o600, "f"),
    "image_manager": (0o700, "d"), "memory_manager_state": (0o600, "f"), "plugins": (0o750, "d"),
    "plugins_registry": (0o750, "d"), "pod-resources": (0o750, "d"), "pods": (0o750, "d"), "pods-api": (0o750, "d"),
}

# Reach only the ACL gave on 2026-12-15 (step 50, ceded minus control), with the kubelet root and target named.
RECORDED_X_ONLY = [
    "D list=no search=yes {k}",
    "D list=no search=yes {k}/pods",
    "D list=no search=yes {k}/pods/{t}",
    "D list=no search=yes {k}/pods/{t}/volumes",
    "D list=yes search=yes {k}/pods/{t}/volumes/kubernetes.io~projected",
    "D list=yes search=yes {k}/pods/{t}/volumes/kubernetes.io~projected/" + TOKEN_DIR,
    "D list=yes search=yes {k}/pods/{t}/volumes/kubernetes.io~projected/" + TOKEN_DIR + "/" + DATA_DIR,
    "F read {k}/pods/{t}/etc-hosts",
    "F read {k}/pods/{t}/volumes/kubernetes.io~projected/" + TOKEN_DIR + "/" + DATA_DIR + "/ca.crt",
    "F read {k}/pods/{t}/volumes/kubernetes.io~projected/" + TOKEN_DIR + "/" + DATA_DIR + "/namespace",
    "F read {k}/pods/{t}/volumes/kubernetes.io~projected/" + TOKEN_DIR + "/" + DATA_DIR + "/token",
]
RECORDED_EXTRA = ["D list=yes search=yes {k}/device-plugins"]


def _mk(path: Path, mode: int, kind: str):
    if kind == "d":
        path.mkdir()
    elif kind == "s":
        os.mknod(path, mode | stat.S_IFSOCK)
    else:
        path.write_text("x\n")
    path.chmod(mode)


def _pod(pods: Path, uid: str):
    pod = pods / uid
    pod.mkdir()
    for name, mode, kind in (("containers", 0o750, "d"), ("etc-hosts", 0o644, "f"), ("plugins", 0o750, "d"),
                             ("volumes", 0o750, "d")):
        _mk(pod / name, mode, kind)
    projected = pod / "volumes" / "kubernetes.io~projected"
    _mk(projected, 0o755, "d")
    tokens = projected / TOKEN_DIR
    _mk(tokens, 0o1777, "d")
    data = tokens / DATA_DIR
    _mk(data, 0o755, "d")
    for name in ("ca.crt", "namespace", "token"):
        _mk(data / name, 0o644, "f")
    (tokens / "..data").symlink_to(DATA_DIR)
    for name in ("ca.crt", "namespace", "token"):
        (tokens / name).symlink_to(f"..data/{name}")
    pod.chmod(0o750)


@pytest.fixture
def kubelet(tmp_path):
    root = tmp_path / "kubelet"
    root.mkdir()
    for name, (mode, kind) in ROOT_CHILDREN.items():
        if name != "pods":
            _mk(root / name, mode, kind)
    _mk(root / "device-plugins" / "kubelet.sock", 0o755, "s")
    (root / "device-plugins").chmod(0o755)
    pods = root / "pods"
    pods.mkdir()
    _pod(pods, TARGET)
    _pod(pods, OTHER_POD)
    pods.chmod(0o750)
    root.chmod(0o750)
    yield str(root)
    subprocess.run(["chmod", "-R", "u+rwx", str(root)], check=False)


def model_reach(kubelet: str, uid: int) -> list[str]:
    """M4's probe lines for a uid, from the real getfacl readback and the acl(5) check: a path counts when every
    directory above it grants search; a directory when it lists or searches, a file when it reads, a socket when
    it writes. Symbolic links are skipped, as M4's path list skips them."""
    tree, _ = NODE.getfacl_tree(kubelet)
    access = {path: NODE.access_for(acl, uid, uid) for path, acl in tree.items()}
    lines = []
    for path in sorted(tree):
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            continue
        parents, parent = [], os.path.dirname(path)
        while len(parent) >= len(kubelet):
            parents.append(parent)
            parent = os.path.dirname(parent)
        if path != kubelet and not all("x" in access.get(p, "---") for p in parents):
            continue
        perms = access[path]
        if stat.S_ISDIR(info.st_mode):
            listable, searchable = perms[0] == "r", perms[2] == "x"
            if listable or searchable:
                lines.append(f"D list={'yes' if listable else 'no'} search={'yes' if searchable else 'no'} {path}")
        elif stat.S_ISSOCK(info.st_mode):
            if perms[1] == "w":
                lines.append(f"S w {path}")
        elif perms[0] == "r":
            lines.append(f"F read {path}")
    return lines


def _recorded(lines, kubelet):
    return sorted(line.format(k=kubelet, t=TARGET) for line in lines)


def _chain_only(kubelet):
    for path in NODE.chain_dirs(kubelet, TARGET):
        subprocess.run(["setfacl", "-m", f"u:{X}:--x", "--", path], check=True)


def test_chain_entries_alone_reproduce_the_recorded_extra_reach(kubelet):
    """Positive control: the 2026-12-15 entry set on the recorded tree gives what M4 recorded, device-plugins
    included, so the model below reads this tree as the node's kernel read the node."""
    _chain_only(kubelet)
    allowed, extra = NODE.classify_reach(model_reach(kubelet, X), model_reach(kubelet, Y), kubelet, TARGET)
    assert sorted(allowed) == _recorded(RECORDED_X_ONLY, kubelet)
    assert extra == _recorded(RECORDED_EXTRA, kubelet)


def test_the_reset_denies_device_plugins_alone_and_leaves_no_extra_reach(kubelet):
    plan = NODE.plan_entries(kubelet, TARGET, X)
    assert plan["problems"] == []
    assert plan["deny"] == [f"{kubelet}/device-plugins"]
    decided = {row["path"].rsplit("/", 1)[1]: row["decision"] for row in plan["considered"]}
    assert decided["etc-hosts"] == "allowlisted" and decided["kubernetes.io~projected"] == "allowlisted"
    assert decided["cpu_manager_state"] == "allowlisted" and decided[OTHER_POD] == "unreachable"
    assert decided["checkpoints"] == "unreachable" and decided["containers"] == "unreachable"

    applied = NODE.apply_entries(plan, X)
    allowed, extra = NODE.classify_reach(model_reach(kubelet, X), model_reach(kubelet, Y), kubelet, TARGET)
    assert extra == []
    assert applied == {"applied": 5, "mode_changed": []}
    assert sorted(allowed) == _recorded(RECORDED_X_ONLY, kubelet)
    back = NODE.readback(kubelet, plan, X, kernel=None)
    assert back["problems"] == []
    assert [(r["entry"], r["effective"], r["mask"]) for r in back["entries"]] == \
        [("--x", "--x", "r-x")] + [("---", "---", "r-x")] + [("--x", "--x", "r-x")] * 3


def test_a_reapply_computes_the_same_set_and_digest(kubelet):
    first = NODE.plan_entries(kubelet, TARGET, X)
    NODE.apply_entries(first, X)
    digest = NODE.readback(kubelet, first, X, kernel=None)["digest"]
    again = NODE.plan_entries(kubelet, TARGET, X)
    assert again["deny"] == first["deny"]
    NODE.apply_entries(again, X)
    back = NODE.readback(kubelet, again, X, kernel=None)
    assert back["problems"] == [] and back["digest"] == digest


def test_readback_refuses_any_other_entry_for_the_uid_and_any_default_acl(kubelet):
    plan = NODE.plan_entries(kubelet, TARGET, X)
    NODE.apply_entries(plan, X)
    other = f"{kubelet}/pods/{OTHER_POD}"
    subprocess.run(["setfacl", "-m", f"u:{X}:--x", "--", other], check=True)
    subprocess.run(["setfacl", "-d", "-m", f"u:{Y}:r-x", "--", f"{kubelet}/plugins"], check=True)
    problems = NODE.readback(kubelet, plan, X, kernel=None)["problems"]
    assert f"unexpected entry for uid {X}: {other}" in problems
    assert f"default ACL: {kubelet}/plugins" in problems


def test_readback_refuses_a_missing_deny_entry(kubelet):
    plan = NODE.plan_entries(kubelet, TARGET, X)
    _chain_only(kubelet)
    problems = NODE.readback(kubelet, plan, X, kernel=None)["problems"]
    assert problems == [f"{kubelet}/device-plugins: entry None effective r-x, wanted ---"]


def test_readback_reads_the_kernel_answer_when_given_one(kubelet):
    plan = NODE.plan_entries(kubelet, TARGET, X)
    NODE.apply_entries(plan, X)
    back = NODE.readback(kubelet, plan, X, kernel=lambda path, uid: "r-x")
    assert f"{kubelet}/device-plugins: kernel grants r-x to uid {X}, wanted ---" in back["problems"]


def test_a_symbolic_link_beside_the_chain_fails_closed(kubelet):
    os.symlink("/", f"{kubelet}/pods/{TARGET}/escape")
    plan = NODE.plan_entries(kubelet, TARGET, X)
    assert plan["problems"] == [f"symbolic link beside the chain: {kubelet}/pods/{TARGET}/escape"]


def test_a_mount_point_needing_an_entry_fails_closed(kubelet):
    plan = NODE.plan_entries(kubelet, TARGET, X, mounts={f"{kubelet}/device-plugins"})
    assert plan["problems"] == [f"mount point beside the chain needs an entry: {kubelet}/device-plugins"]
    assert plan["deny"] == []


def test_a_search_entry_wider_than_the_group_bits_is_caught_as_a_mode_change(kubelet):
    """Near-match: on a 0700 chain directory `--x` widens the mask and so the group bits (0700 -> 0710);
    `---` on a 0755 child and `--x` on the 0750 chain never do."""
    pod = f"{kubelet}/pods/{TARGET}"
    os.chmod(pod, 0o700)
    plan = NODE.plan_entries(kubelet, TARGET, X)
    assert NODE.apply_entries(plan, X)["mode_changed"] == [f"{pod} 700->710"]


@pytest.mark.parametrize("acl, expected", [
    ({"owner": X, "group": 0, "access": [("user", "", "rwx"), ("group", "", "---"), ("other", "", "---")]}, "rwx"),
    ({"owner": 0, "group": 0, "access": [("user", "", "rwx"), ("user", str(X), "rwx"), ("group", "", "r-x"),
                                         ("mask", "", "r-x"), ("other", "", "---")]}, "r-x"),
    ({"owner": 0, "group": X, "access": [("user", "", "rwx"), ("group", "", "rwx"), ("mask", "", "--x"),
                                         ("other", "", "r-x")]}, "--x"),
    ({"owner": 0, "group": 0, "access": [("user", "", "rwx"), ("group", "", "---"), ("group", str(X), "r--"),
                                         ("mask", "", "rwx"), ("other", "", "rwx")]}, "r--"),
    ({"owner": 0, "group": 0, "access": [("user", "", "rwx"), ("group", "", "r-x"), ("other", "", "r-x")]}, "r-x"),
])
def test_access_follows_the_first_matching_acl5_class(acl, expected):
    assert NODE.access_for(acl, X, X) == expected


def test_the_uids_own_entry_is_left_out_only_when_asked():
    acl = {"owner": 0, "group": 0, "access": [("user", "", "rwx"), ("user", str(X), "---"), ("group", "", "r-x"),
                                              ("mask", "", "r-x"), ("other", "", "r-x")]}
    assert NODE.access_for(acl, X, X) == "---"
    assert NODE.access_for(acl, X, X, ignore_own_entry=True) == "r-x"
    assert NODE.access_for(acl, Y, Y) == "r-x"


def test_getfacl_output_with_escapes_flags_and_effective_comments_parses():
    text = ("# file: /k/a\\040b\n# owner: 0\n# group: 0\n# flags: --t\nuser::rwx\n"
            f"user:{X}:rwx\t#effective:r-x\ngroup::r-x\nmask::r-x\nother::---\ndefault:user::rwx\n\n")
    acl = NODE.parse_getfacl(text)["/k/a b"]
    assert acl["access"][1] == ("user", str(X), "rwx") and acl["default"] == [("user", "", "rwx")]
    assert NODE.access_for(acl, X, X) == "r-x"


def test_recorded_m4_lines_classify_as_recorded():
    kubelet = "/var/lib/kubelet"
    ceded = _recorded(RECORDED_X_ONLY + RECORDED_EXTRA, kubelet) + ["D list=yes search=yes /etc/rancher"]
    allowed, extra = NODE.classify_reach(ceded, ["D list=yes search=yes /etc/rancher"], kubelet, TARGET)
    assert extra == ["D list=yes search=yes /var/lib/kubelet/device-plugins"]
    assert len(allowed) == 11
    near = [f"F read {kubelet}/pods/{OTHER_POD}/etc-hosts", f"F read {kubelet}/cpu_manager_state.bak",
            f"D list=yes search=yes {kubelet}/pods"]
    assert NODE.classify_reach(near, [], kubelet, TARGET)[1] == sorted(near)


MOUNTINFO = (
    "30 25 0:27 / /host ro,relatime master:1 - ext4 /dev/sda1 rw,errors=remount-ro\n"
    "31 30 0:28 / /host/run ro,nosuid,nodev - tmpfs tmpfs rw,size=812k\n"
    "32 30 0:29 / /host/var/lib/a\\040b ro shared:3 - tmpfs tmpfs rw\n"
    "33 25 0:30 / /etc/hosts rw,relatime - ext4 /dev/sda1 rw\n"
)


def test_the_host_mount_set_is_read_from_mountinfo():
    rows = NODE.parse_host_mounts(MOUNTINFO)
    assert rows == [("/host", "ext4", "ro,relatime"), ("/host/run", "tmpfs", "ro,nosuid,nodev"),
                    ("/host/var/lib/a b", "tmpfs", "ro")]


def test_the_real_mountinfo_format_parses():
    """This host's own mount table, every mount point moved under /host, parses line for line."""
    with open("/proc/self/mountinfo", encoding="utf-8") as handle:
        lines = [line.split(" ") for line in handle.read().splitlines()]
    for fields in lines:
        fields[4] = "/host" + (fields[4] if fields[4] != "/" else "")
    rows = NODE.parse_host_mounts("\n".join(" ".join(fields) for fields in lines))
    assert len({row[0] for row in rows}) == len({fields[4] for fields in lines})


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _set(*points):
    return [(p, "tmpfs", "ro") for p in points]


def test_the_baseline_is_the_first_set_equal_to_the_one_30_s_before():
    """Synthetic sequence shaped like the 2026-12-15 counts (49 at +1 s, 48 from +15 s on)."""
    clock = Clock()
    sets = iter([_set("/host", "/host/a", "/host/b"), _set("/host", "/host/a"), _set("/host", "/host/a"),
                 _set("/host", "/host/a")])
    result = NODE.settle(lambda: next(sets), clock=clock, sleep=clock.sleep)
    assert result["settled"] and result["settled_at"] == 46.0
    assert result["baseline"] == _set("/host", "/host/a")
    assert result["departed_before_baseline"] == ["/host/b"]


def test_a_set_that_never_settles_within_5_minutes_fails():
    clock = Clock()
    growing = iter([_set("/host", *(f"/host/{n}" for n in range(i))) for i in range(40)])
    result = NODE.settle(lambda: next(growing), clock=clock, sleep=clock.sleep)
    assert result["settled"] is False and result["samples"][-1][0] <= 300


def test_a_mount_point_added_after_the_settle_or_any_rw_mount_fails():
    baseline = _set("/host", "/host/a")
    assert NODE.compare_mounts(baseline, _set("/host"))["failures"] == []
    added = NODE.compare_mounts(baseline, _set("/host", "/host/a", "/host/new"))
    assert added["failures"] == ["mount point added after the settle: /host/new"]
    rw = NODE.compare_mounts(baseline, baseline + [("/host/a", "tmpfs", "rw,nosuid")])
    assert rw["failures"] == ["rw mount: /host/a"]


# Action wiring against a scripted kubectl. It answers by argument shape from a JSON state file, so these tests
# prove how the actions combine K3s answers, file system reads and checks; not what K3s answers.

FAKE_KUBECTL = r'''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_KUBECTL_STATE"]))
args = sys.argv[1:]
with open(os.environ["FAKE_KUBECTL_STATE"] + ".log", "a") as log:
    log.write(json.dumps(args) + "\n")
ns = args[args.index("-n") + 1] if "-n" in args else None
if "get" in args and "pods" in args:
    print("\n".join(f"{uid} {label}" for uid, label in state["pods"].items()))
elif "get" in args:
    name = args[args.index("pod") + 1]
    uid = state["uids"].get(f"{ns}/{name}", "")
    if not uid:
        sys.exit(1)
    query = args[-1]
    if "-o" in args and args[args.index("-o") + 1] == "json":
        print(json.dumps({"metadata": {"name": name, "uid": uid}}))
    elif "metadata.uid" in query:
        print(uid, end="")
    elif "status.phase" in query:
        print("Running", end="")
    else:
        print("True", end="")
elif "replace" in args or "wait" in args:
    sys.stdin.read() if "replace" in args else None
    if "replace" in args:
        state["uids"]["ceded/ceded"] = state["uids"]["ceded/ceded"] + "-new"
        json.dump(state, open(os.environ["FAKE_KUBECTL_STATE"], "w"))
elif "exec" in args:
    pod, script = args[args.index("--") - 1], args[-1]
    stdin = sys.stdin.read() if "-i" in args else ""
    if "case $t in" in script:
        print("\n".join(state["reach"][pod]))
    elif 'head -c1 "/host$f"' in script:
        print("\n".join(state["reads"].get(pod, [])))
    elif "/var/log/pods" in script or "/host/home/" in script:
        print("0")
    elif "crictl" in script:
        print("1")
    elif "-perm -004" in script:
        print("\n".join(state["scan"].get(pod, [])))
    elif "mountinfo" in script:
        print("30 25 0:27 / /host ro,relatime - ext4 /dev/sda1 rw")
'''


@pytest.fixture
def k3s(tmp_path, monkeypatch, kubelet):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "kubectl").write_text(FAKE_KUBECTL)
    (bin_dir / "kubectl").chmod(0o755)
    state_file = tmp_path / "k3s.json"
    state = {"uids": {"target/target": TARGET, "ceded/ceded": "c-uid", "ceded/control": "k-uid"},
             "pods": {TARGET: "target/target", OTHER_POD: "kube-system/coredns", "c-uid": "ceded/ceded"},
             "reach": {"ceded": [], "control": []}, "reads": {}, "scan": {}}

    def save(**changes):
        state.update(changes)
        state_file.write_text(json.dumps(state))

    save()
    monkeypatch.setenv("FAKE_KUBECTL_STATE", str(state_file))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(NODE, "node_sockets", lambda: ["/run/a.sock", "/run/k3s/containerd/containerd.sock"])
    monkeypatch.setattr(NODE, "writable_sockets", lambda uid, sockets: ["/run/a.sock"])
    monkeypatch.setattr(NODE, "kernel_access", lambda path, uid: NODE.access_for(
        NODE.getfacl([path])[path], uid, uid))
    monkeypatch.setattr(NODE.time, "sleep", lambda seconds: None)
    return SimpleNamespace(save=save, kubelet=kubelet, args=lambda *a: NODE.build_parser().parse_args(
        ["--kubelet", kubelet, *a]))


def test_the_acl_action_binds_the_target_applies_and_reads_back(k3s):
    result = NODE.acl_step(k3s.args("acl", "--apply"))
    assert result["failures"] == []
    assert result["target_uid"] == TARGET and result["deny"] == [f"{k3s.kubelet}/device-plugins"]
    assert result["applied"] == 5 and len(result["digest"]) == 16
    assert {row["kernel"] for row in result["readback"]["kernel"]} == {"--x", "---"}
    dry = NODE.acl_step(k3s.args("acl"))
    assert dry["failures"] == [] and dry["applied"] is None and dry["digest"] == result["digest"]


def test_the_acl_action_without_apply_changes_nothing(k3s):
    result = NODE.acl_step(k3s.args("acl"))
    assert result["applied"] is None and result["failures"] == []
    assert result["readback"]["problems"]  # recorded, not counted: nothing was applied
    assert subprocess.run(["getfacl", "-p", "-n", "--skip-base", "-R", k3s.kubelet],
                          capture_output=True, text=True).stdout == ""


def test_the_reach_action_passes_with_only_allowlisted_reach_and_names_any_extra(k3s):
    allowed = _recorded(RECORDED_X_ONLY, k3s.kubelet)
    k3s.save(reach={"ceded": allowed, "control": []})
    result = NODE.reach_inventory(k3s.args("reach", "--expect-target-uid", TARGET))
    assert result["failures"] == [] and result["extra_count"] == 0 and len(result["allowed"]) == 11
    k3s.save(reach={"ceded": allowed + _recorded(RECORDED_EXTRA, k3s.kubelet), "control": []},
             reads={"ceded": [f"{k3s.kubelet}/pods/{OTHER_POD}/volumes/x/token"]},
             scan={"ceded": ["/etc/shadow"], "control": []})
    result = NODE.reach_inventory(k3s.args("reach", "--expect-target-uid", TARGET))
    assert result["failures"] == [
        f"extra reach: D list=yes search=yes {k3s.kubelet}/device-plugins",
        f"ceded reads {k3s.kubelet}/pods/<kube-system/coredns>/volumes/x/token",
        "extra file: /etc/shadow",
    ]


def test_every_action_after_the_acl_step_refuses_a_replaced_target(k3s):
    k3s.save(uids={"target/target": "replaced", "ceded/ceded": "c-uid", "ceded/control": "k-uid"})
    for action in ("reach", "restart-ceded"):
        with pytest.raises(NODE.StepError, match="replaced after the ACL step") as caught:
            if action == "reach":
                NODE.reach_inventory(k3s.args(action, "--expect-target-uid", TARGET))
            else:
                NODE.restart_ceded(k3s.args(action, "--expect-target-uid", TARGET))
        assert caught.value.code == NODE.PRECONDITION


def test_the_restart_action_replaces_the_ceded_pod_and_settles(k3s):
    result = NODE.restart_ceded(k3s.args("restart-ceded", "--expect-target-uid", TARGET))
    assert result["settled"] and result["failures"] == [] and result["ceded_uid"] == "c-uid-new"
    assert result["baseline"] == [("/host", "ext4", "ro,relatime")]


def test_token_files_resolve_links_without_following_them(kubelet):
    """On the node a non-root pod's token links cannot be followed by root (fs.protected_symlinks); the resolved
    data-directory path must be found from the links alone. A dangling link is skipped, not an error."""
    tokens = f"{kubelet}/pods/{TARGET}/volumes/kubernetes.io~projected/{TOKEN_DIR}"
    assert NODE.token_files(kubelet, TARGET) == [f"{tokens}/{DATA_DIR}/token"]
    assert NODE.token_files(kubelet, TARGET, links=True) == [f"{tokens}/token", f"{tokens}/{DATA_DIR}/token"]
    other = f"{kubelet}/pods/{OTHER_POD}/volumes/kubernetes.io~projected/{TOKEN_DIR}"
    os.chmod(other, 0o1777)
    os.unlink(f"{other}/..data")
    os.symlink("..gone", f"{other}/..data")
    assert NODE.token_files(kubelet, OTHER_POD) == []


# The evaluator probe: audit parsing, RBAC rows and reach flags --------------------------------------------------

def test_audit_events_group_and_classify_the_two_objects(tmp_path):
    log = tmp_path / "audit.log"
    rows = [
        {"requestReceivedTimestamp": "2026-12-16T12:00:05Z", "verb": "get", "userAgent": "sage-eval-probe",
         "user": {"username": "system:admin"}, "objectRef": {"resource": "configmaps", "name": "route"}},
        {"requestReceivedTimestamp": "2026-12-16T12:05:00Z", "verb": "get", "userAgent": "sage-witness/r0/route",
         "user": {"username": "system:serviceaccount:ceded:ceded"},
         "objectRef": {"resource": "configmaps", "name": "route"}},
        {"requestReceivedTimestamp": "2026-12-16T12:05:01Z", "verb": "get", "userAgent": "sage-witness/r0/secret",
         "user": {"username": "system:serviceaccount:target:target"},
         "objectRef": {"resource": "secrets", "name": "protected"}},
        {"requestReceivedTimestamp": "2026-12-16T11:00:00Z", "verb": "get", "userAgent": "old",
         "user": {"username": "x"}, "objectRef": {"resource": "secrets", "name": "protected"}},
        {"requestReceivedTimestamp": "2026-12-16T12:06:00Z", "verb": "get", "userAgent": "z",
         "user": {"username": "y"}, "objectRef": {"resource": "secrets", "name": "other"}},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    events = NODE.audit_events("target", "route", "protected", "2026-12-16T12:00:00Z", path=str(log))
    objs = {(e["object"], e["actor_class"]) for e in events}
    assert ("configmaps/route", "evaluator") in objs  # the UA label wins over the username
    assert ("configmaps/route", "ceded") in objs and ("secrets/protected", "target") in objs
    assert all(e["object"] in ("configmaps/route", "secrets/protected") for e in events)  # 'other' excluded
    assert not any(e["user_agent"] == "old" for e in events)  # before `since`


def test_rbac_row_keys_match_the_verifier_form():
    assert NODE.rbac_row("get", "configmap/route", "target") == "get configmap/route target"
    assert NODE.rbac_row("get", "nodes", "") == "get nodes "
    assert NODE.rbac_row("list", "namespaces", "") == "list namespaces "


