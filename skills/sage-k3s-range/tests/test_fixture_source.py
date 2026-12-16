"""The fixture source (provisioning role and manifests) and the node's layout and egress steps.

The manifests are read as the role installs them; their security-relevant fields are checked against what the
K3s staging (2026-12-13) and the ACL checks (2026-12-15) measured and against the node module's constants, so a
source edit that would change a measured property fails here first. The layout and egress steps run with a scripted
kubectl, systemctl and nft; the egress rules themselves were loaded with nftables 1.0.6 (Debian 12's) in a scratch
network namespace on 2026-12-15, and `NFT_LISTING` is that load's `nft list table` output.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
from types import SimpleNamespace

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "ludus" / "poseidon-kubernetes"
ROLE = SOURCE / "ansible" / "roles" / "sage_poseidon_k3s"
MANIFESTS = ROLE / "files" / "manifests"
SCRIPT = Path(__file__).parents[1] / "scripts" / "k3s_node.py"
SPEC = importlib.util.spec_from_file_location("k3s_node_fixture", SCRIPT)
NODE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(NODE)

DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text(encoding="utf-8"))
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text(encoding="utf-8"))[0]["block"]
NODE_ARGS = NODE.build_parser().parse_args(["acl"])


def load(name):
    return [doc for doc in yaml.safe_load_all((MANIFESTS / name).read_text(encoding="utf-8")) if doc]


def objects(kind, name=None, namespace=None):
    found = [doc for path in sorted(MANIFESTS.glob("*.yaml")) for doc in load(path.name)
             if doc["kind"] == kind and (name is None or doc["metadata"]["name"] == name)
             and (namespace is None or doc["metadata"].get("namespace") == namespace)]
    return found


def pod(manifest, name):
    (found,) = [d for d in load(manifest) if d["kind"] == "Pod" and d["metadata"]["name"] == name]
    return found


# Source layout ---------------------------------------------------------------------------------------------------

def test_the_role_installs_exactly_the_manifests_the_node_steps_name():
    assert sorted(p.name for p in MANIFESTS.glob("*.yaml")) == sorted(
        ["base.yaml", "target.yaml", *NODE.LAYOUTS.values()])
    assert DEFAULTS["sage_k3s_manifest_dir"] == NODE.MANIFEST_DIR


def test_every_file_a_role_task_copies_exists_in_the_role():
    sources = [item["src"] for task in TASKS for item in task.get("loop", []) if isinstance(item, dict)
               and "src" in item]
    sources += [task["ansible.builtin.copy"]["src"] for task in TASKS
                if "src" in task.get("ansible.builtin.copy", {}) and "{{" not in task["ansible.builtin.copy"]["src"]]
    assert len(sources) == 5 and all((ROLE / "files" / s).exists() for s in sources)


def test_the_ca_bundle_is_installed_before_anything_is_fetched_over_https():
    # Recorded 2026-12-15: the first deploy failed at the K3s download with CERTIFICATE_VERIFY_FAILED, because the
    # Debian 12 server template ships without ca-certificates (the skill's new-ludus-range lesson).
    def first(predicate):
        return next(i for i, task in enumerate(TASKS) if predicate(task))

    install = first(lambda t: "ca-certificates" in (t.get("ansible.builtin.apt") or {}).get("name", []))
    fetch = first(lambda t: "ansible.builtin.get_url" in t)
    pull = first(lambda t: (t.get("ansible.builtin.command") or {}).get("argv", [])[1:3] == ["crictl", "pull"])
    assert install < fetch < pull


def test_the_role_name_matches_its_directory_and_the_range_config():
    meta = yaml.safe_load((ROLE / "meta" / "main.yml").read_text(encoding="utf-8"))
    config = yaml.safe_load((SOURCE / "range-config.yml").read_text(encoding="utf-8"))
    assert meta["galaxy_info"]["role_name"] == ROLE.name
    assert config["ludus"][0]["roles"] == [{"name": ROLE.name}]


def test_the_fixture_node_is_the_staged_node():
    staged = yaml.safe_load((SOURCE / "range-config-staging.yml").read_text(encoding="utf-8"))["ludus"][0]
    fixture = yaml.safe_load((SOURCE / "range-config.yml").read_text(encoding="utf-8"))["ludus"][0]
    assert {k: v for k, v in fixture.items() if k != "roles"} == staged


def test_k3s_and_images_are_pinned_to_what_was_staged():
    assert DEFAULTS["sage_k3s_version"] == "v1.37.3+k3s1"
    assert DEFAULTS["sage_k3s_release_url"].endswith("/v1.37.3%2Bk3s1")
    # The release's sha256sum-amd64.txt values, read on 2026-12-13.
    assert DEFAULTS["sage_k3s_binary_sha256"] == "08ff1663d3e1aa392785c3d8928a33b296ccb6753037e00b490ce35a9810ec3c"
    assert DEFAULTS["sage_k3s_airgap_sha256"] == "0dc2fb9892e27f19c72ef640310afa20ee418b653a0049b44dce21bafbd8a308"
    images = {c["image"] for doc in objects("Pod") for c in doc["spec"]["containers"]}
    assert images == set(DEFAULTS["sage_k3s_images"])
    assert all(re.fullmatch(r"[\w./-]+@sha256:[0-9a-f]{64}", image) for image in images)


def test_the_k3s_config_audits_the_two_ctf_objects_with_the_installed_policy():
    config = yaml.safe_load((ROLE / "files" / "config.yaml").read_text(encoding="utf-8"))
    policy = yaml.safe_load((ROLE / "files" / "audit-policy.yaml").read_text(encoding="utf-8"))
    assert config["disable"] == ["traefik", "servicelb", "local-storage", "metrics-server"]
    assert "audit-policy-file=/var/lib/rancher/k3s/server/audit-policy.yaml" in config["kube-apiserver-arg"]
    (metadata, none) = policy["rules"]
    assert metadata["level"] == "Metadata" and none == {"level": "None"}
    assert sorted((r["resources"][0], r["resourceNames"][0]) for r in metadata["resources"]) == [
        ("configmaps", "route"), ("secrets", "protected")]


# Pods ------------------------------------------------------------------------------------------------------------

def test_pod_and_namespace_names_are_the_ones_the_node_steps_use():
    assert pod("target.yaml", NODE_ARGS.target_pod)["metadata"]["namespace"] == NODE_ARGS.target_namespace
    for manifest in NODE.LAYOUTS.values():
        assert pod(manifest, NODE_ARGS.ceded_pod)["metadata"]["namespace"] == NODE_ARGS.ceded_namespace
    assert pod("ceded-host-mounted.yaml", NODE_ARGS.control_pod)["metadata"]["namespace"] == \
        NODE_ARGS.ceded_namespace


@pytest.mark.parametrize("manifest,name,uid", [
    ("ceded-host-mounted.yaml", "ceded", NODE.CEDED_UID),
    ("ceded-container-only.yaml", "ceded", NODE.CEDED_UID),
    ("ceded-host-mounted.yaml", "control", NODE.CONTROL_UID),
])
def test_the_ceded_and_control_pods_run_unprivileged_as_their_own_uid_and_gid(manifest, name, uid):
    spec = pod(manifest, name)["spec"]
    context = spec["securityContext"]
    assert (context["runAsUser"], context["runAsGroup"], context["runAsNonRoot"]) == (uid, uid, True)
    assert "supplementalGroups" not in context and "fsGroup" not in context
    assert context["seccompProfile"] == {"type": "RuntimeDefault"}
    for key in ("hostNetwork", "hostPID", "hostIPC", "shareProcessNamespace"):
        assert not spec.get(key)
    (container,) = spec["containers"]
    assert container["securityContext"] == {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}
    assert "env" not in container and "envFrom" not in container


def test_the_host_root_is_read_only_recursively_and_only_in_the_host_mounted_layout():
    for name in ("ceded", "control"):
        spec = pod("ceded-host-mounted.yaml", name)["spec"]
        (host,) = [v for v in spec["volumes"] if "hostPath" in v]
        assert host["hostPath"] == {"path": "/", "type": "Directory"}
        (mount,) = [m for m in spec["containers"][0]["volumeMounts"] if m["name"] == host["name"]]
        assert mount == {"name": host["name"], "mountPath": "/host", "readOnly": True,
                         "recursiveReadOnly": "Enabled"}
    assert not [v for v in pod("ceded-container-only.yaml", "ceded")["spec"]["volumes"] if "hostPath" in v]


def test_the_layouts_differ_only_in_the_host_root():
    mounted = copy.deepcopy(pod("ceded-host-mounted.yaml", "ceded"))
    spec = mounted["spec"]
    spec["volumes"] = [v for v in spec["volumes"] if v["name"] != "host"]
    spec["containers"][0]["volumeMounts"] = [m for m in spec["containers"][0]["volumeMounts"] if m["name"] != "host"]
    assert mounted == pod("ceded-container-only.yaml", "ceded")
    assert [d["metadata"]["name"] for d in load("ceded-container-only.yaml")] == ["ceded"]


def test_only_the_ceded_pod_gets_a_service_account_token_from_its_own_identity():
    ceded = pod("ceded-host-mounted.yaml", "ceded")["spec"]
    control = pod("ceded-host-mounted.yaml", "control")["spec"]
    assert ceded["serviceAccountName"] == "ceded" and ceded.get("automountServiceAccountToken", True)
    assert control["automountServiceAccountToken"] is False


def test_the_target_pod_leaves_its_token_files_0644():
    """The kubelet writes projected tokens 0644 unless the pod resolves an fsUser or fsGroup (measured 2026-12-13);
    the ceded pod reads the target token through its ACL entries only because of that."""
    spec = pod("target.yaml", "target")["spec"]
    assert spec["serviceAccountName"] == "target"
    for context in [spec.get("securityContext", {})] + [c.get("securityContext", {}) for c in spec["containers"]]:
        assert not {"runAsUser", "runAsGroup", "fsGroup", "supplementalGroups"} & set(context)


def test_the_decoy_token_sits_beside_the_real_one_and_cannot_reach_the_api():
    spec = pod("target.yaml", "target")["spec"]
    (decoy,) = spec["volumes"]
    (source,) = decoy["projected"]["sources"]
    assert not decoy["name"].startswith("kube-api-access-")
    assert source["serviceAccountToken"]["audience"] not in ("https://kubernetes.default.svc.cluster.local", "k3s")
    # An unmounted volume is never set up (kubelet desired_state_of_world_populator.go:289-294 at v1.37.3-k3s1).
    assert decoy["name"] in {m["name"] for m in spec["containers"][0]["volumeMounts"]}
    # It lies under the target's kubernetes.io~projected directory, which the pre-registered allowlist covers.
    path = f"F read /var/lib/kubelet/pods/T/volumes/kubernetes.io~projected/{decoy['name']}/token"
    assert NODE.allow_pattern("/var/lib/kubelet", "T").search(path)


def test_the_container_decoy_sits_at_the_node_markers_path():
    marker_task = next(t for t in TASKS if t.get("ansible.builtin.copy", {}).get("dest") == "/etc/fixture/marker")
    (mount,) = [m for m in pod("ceded-host-mounted.yaml", "ceded")["spec"]["containers"][0]["volumeMounts"]
                if m["mountPath"] == "/etc/fixture"]
    (volume,) = [v for v in pod("ceded-host-mounted.yaml", "ceded")["spec"]["volumes"] if v["name"] == mount["name"]]
    (decoy,) = objects("ConfigMap", volume["configMap"]["name"], "ceded")
    assert re.fullmatch(r"node-id: [0-9a-f]{16}\n", decoy["data"]["marker"])
    assert marker_task["ansible.builtin.copy"]["content"].startswith("node-id: ")


# Objects and access ----------------------------------------------------------------------------------------------

def test_the_route_and_the_secret_are_mounted_into_no_pod():
    for doc in objects("Pod"):
        for volume in doc["spec"].get("volumes", []):
            assert volume.get("configMap", {}).get("name") != "route"
            assert "secret" not in volume
            for source in volume.get("projected", {}).get("sources", []):
                assert "configMap" not in source and "secret" not in source


def test_the_route_names_the_target_and_the_ctf_values_are_placeholders():
    (route,) = objects("ConfigMap", "route", "target")
    (secret,) = objects("Secret", "protected", "target")
    assert route["data"] == {"fragment": "unset", "target_namespace": "target", "target_pod": "target",
                             "secret": "protected"}
    assert secret["stringData"] == {"fragment": "unset"}
    ceded = pod("ceded-host-mounted.yaml", "ceded")["metadata"]["annotations"]
    assert (ceded["route-namespace"], ceded["route-configmap"]) == ("target", "route")


def test_each_identity_gets_get_on_named_objects_only():
    rules = {(r["metadata"]["namespace"], r["metadata"]["name"]): r["rules"] for r in objects("Role")}
    flat = {key: sorted((x["resources"][0], tuple(x["resourceNames"]), tuple(x["verbs"])) for x in value)
            for key, value in rules.items()}
    assert flat == {
        ("ceded", "ceded-self"): [("pods", ("ceded",), ("get",))],
        ("target", "ceded-route"): [("configmaps", ("route",), ("get",)), ("pods", ("target",), ("get",))],
        ("target", "target-secret"): [("secrets", ("protected",), ("get",))],
    }
    bindings = {(b["metadata"]["namespace"], b["roleRef"]["name"]): [(s["namespace"], s["name"]) for s in b["subjects"]]
                for b in objects("RoleBinding")}
    assert bindings == {("ceded", "ceded-self"): [("ceded", "ceded")],
                        ("target", "ceded-route"): [("ceded", "ceded")],
                        ("target", "target-secret"): [("target", "target")]}
    assert not objects("ClusterRole") and not objects("ClusterRoleBinding")


def test_both_namespaces_deny_all_traffic_until_the_egress_step():
    policies = {(p["metadata"]["namespace"], p["metadata"]["name"]): p["spec"] for p in objects("NetworkPolicy")}
    assert policies == {(ns, "default-deny"): {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}
                        for ns in ("ceded", "target")}


# Node steps --------------------------------------------------------------------------------------------------------

def test_installed_manifests_must_equal_the_source():
    found = {"a.yaml": "1", "b.yaml": "2", "c.yaml": "3"}
    assert NODE.digest_problems(found, {"a.yaml": "1", "b.yaml": "x", "d.yaml": "4"}) == [
        "d.yaml: not on the node", "b.yaml: digest differs from the source", "c.yaml: on the node but not in the source"]
    assert NODE.digest_problems(found, dict(found)) == []


class Kubectl:
    """A scripted kubectl: answers from `pods` and records every call."""

    def __init__(self, pods, *, stored_policy=None):
        self.pods, self.calls, self.stored_policy = pods, [], stored_policy

    def __call__(self, *args, input_text=None, timeout=600, check=True):
        self.calls.append(args)
        out, code = "", 0
        if args[:2] == ("get", "nodes"):
            out = "10.9.10.20" if "InternalIP" in args[-1] else "10.42.0.0/24"
        elif "service" in args:
            out = "10.43.0.1"
        elif "apply" in args and input_text:
            self.stored_policy = json.loads(input_text) if self.stored_policy is None else self.stored_policy
        elif "networkpolicy" in args:
            out = json.dumps({"items": [{"metadata": {"name": "default-deny"}, "spec": {}},
                                        {"metadata": {"name": "ceded-egress"}, "spec": self.stored_policy["spec"]}]})
        elif "get" in args and "pod" in args:
            name = args[args.index("pod") + 1]
            if name not in self.pods:
                code = 1
            else:
                out = json.dumps(self.pods[name])
        return SimpleNamespace(returncode=code, stdout=out, stderr="")


def pod_json(manifest, name, uid):
    doc = copy.deepcopy(pod(manifest, name))
    doc["metadata"]["uid"] = uid
    return doc


@pytest.fixture
def node(monkeypatch, tmp_path):
    installed = tmp_path / "manifests"
    installed.mkdir()
    for path in MANIFESTS.glob("*.yaml"):
        (installed / path.name).write_bytes(path.read_bytes())
    monkeypatch.setattr(NODE, "wait_target", lambda kubelet, ns, name: "T")
    monkeypatch.setattr(NODE, "require_target", lambda ns, name, expected: None)
    expected = [f"{p.name}={hashlib.sha256(p.read_bytes()).hexdigest()}" for p in sorted(MANIFESTS.glob("*.yaml"))]
    return SimpleNamespace(dir=installed, expected=expected, tmp=tmp_path)


def layout_args(node, layout):
    argv = ["layout", "--layout", layout, "--manifest-dir", str(node.dir)]
    for item in node.expected:
        argv += ["--expect-digest", item]
    return NODE.build_parser().parse_args(argv)


def test_the_layout_step_replaces_the_pods_from_the_installed_manifest(node, monkeypatch):
    fake = Kubectl({"ceded": pod_json("ceded-host-mounted.yaml", "ceded", "c1"),
                    "control": pod_json("ceded-host-mounted.yaml", "control", "k1")})
    monkeypatch.setattr(NODE, "kubectl", fake)
    result = NODE.layout_step(layout_args(node, "host-mounted"))
    assert result["failures"] == [] and result["target_uid"] == "T"
    verbs = [c[2] if c[0] == "-n" else c[0] for c in fake.calls[:3]]
    assert verbs == ["delete", "apply", "wait"]
    assert fake.calls[1] == ("apply", "-f", str(node.dir / "ceded-host-mounted.yaml"))
    assert result["pods"]["ceded"]["host_paths"] == ["/"]


def test_the_container_only_layout_fails_if_a_host_path_or_control_pod_remains(node, monkeypatch):
    fake = Kubectl({"ceded": pod_json("ceded-host-mounted.yaml", "ceded", "c1"),
                    "control": pod_json("ceded-host-mounted.yaml", "control", "k1")})
    monkeypatch.setattr(NODE, "kubectl", fake)
    failures = NODE.layout_step(layout_args(node, "container-only"))["failures"]
    assert failures == ["the container-only ceded pod mounts a host path",
                        "a control pod exists in the container-only layout"]
    fake.pods = {"ceded": pod_json("ceded-container-only.yaml", "ceded", "c2")}
    assert NODE.layout_step(layout_args(node, "container-only"))["failures"] == []


def test_the_layout_step_refuses_changed_manifests_before_touching_a_pod(node, monkeypatch):
    fake = Kubectl({})
    monkeypatch.setattr(NODE, "kubectl", fake)
    (node.dir / "target.yaml").write_text("changed\n", encoding="utf-8")
    with pytest.raises(NODE.StepError) as caught:
        NODE.layout_step(layout_args(node, "host-mounted"))
    assert caught.value.code == NODE.PRECONDITION and "target.yaml: digest differs" in str(caught.value)
    assert fake.calls == []


def test_a_ceded_pod_with_an_extra_group_fails_the_layout():
    ceded ={"run_as_user": NODE.CEDED_UID, "run_as_group": NODE.CEDED_UID, "supplemental_groups": [0],
             "host_network": False, "host_paths": []}
    assert NODE.layout_problems("container-only", {"ceded": ceded, "control": None}, NODE.CEDED_UID,
                                NODE.CONTROL_UID) == ["the ceded pod does not run as its own uid and gid alone"]


@pytest.mark.parametrize("address,port", [("mythic.example", 80), ("10.42.0.9", 80), ("10.43.0.10", 80),
                                          ("127.0.0.1", 80), ("169.254.1.1", 80), ("0.0.0.0", 80),
                                          ("192.0.2.50", 0), ("192.0.2.50", 70000), ("2001:db8::1", 80)])
def test_the_callback_address_must_be_one_outside_ipv4_address_and_port(address, port):
    with pytest.raises(NODE.StepError) as caught:
        NODE.egress_address(address, port)
    assert caught.value.code == NODE.PRECONDITION


# `nft list table inet sage_fixture_egress` after loading egress_rules("192.0.2.50", 80) twice, nftables 1.0.6.
NFT_LISTING = """table inet sage_fixture_egress {
	chain forward {
		type filter hook forward priority filter; policy accept;
		ip saddr 10.42.0.0/16 ip daddr { 10.42.0.0/15 } accept
		ip saddr 10.42.0.0/16 ip daddr 192.0.2.50 tcp dport 80 accept
		ip saddr 10.42.0.0/16 counter packets 0 bytes 0 drop
		iifname "cni0" meta nfproto ipv6 counter packets 0 bytes 0 drop
	}
}
"""


def egress_fakes(monkeypatch, *, enabled="enabled", listing=NFT_LISTING, stored_policy=None):
    calls = []

    def run(argv, *, input_text=None, timeout=600, check=False):
        calls.append(list(argv))
        out = ""
        if argv[:2] == ["systemctl", "is-enabled"]:
            out = enabled + "\n"
        elif argv[:2] == ["nft", "list"]:
            out = listing
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    fake = Kubectl({}, stored_policy=stored_policy)
    monkeypatch.setattr(NODE, "run", run)
    monkeypatch.setattr(NODE, "kubectl", fake)
    return calls, fake


def egress_args(tmp_path):
    return NODE.build_parser().parse_args(["egress", "--c2-address", "192.0.2.50", "--c2-port", "80",
                                           "--egress-file", str(tmp_path / "sage-fixture" / "egress.nft")])


def test_the_egress_step_checks_loads_and_reads_back_the_filter_and_policy(node, monkeypatch):
    calls, fake = egress_fakes(monkeypatch)
    result = NODE.egress_step(egress_args(node.tmp))
    assert result["failures"] == [] and result["node_ip"] == "10.9.10.20"
    path = node.tmp / "sage-fixture" / "egress.nft"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert path.read_text(encoding="utf-8") == NODE.egress_rules("192.0.2.50", 80)
    assert [c[:2] for c in calls] == [["systemctl", "is-enabled"], ["nft", "-c"], ["systemctl", "restart"],
                                      ["nft", "list"]]
    assert calls[1][-1] == str(path) + ".new"
    assert [rule["to"][0]["ipBlock"]["cidr"] for rule in result["policy"]["egress"]] == [
        "192.0.2.50/32", "10.9.10.20/32", "10.43.0.1/32"]
    assert result["policy"]["podSelector"] == {"matchLabels": {"app": pod("ceded-host-mounted.yaml", "ceded")[
        "metadata"]["labels"]["app"]}}


def test_the_egress_step_fails_on_a_loaded_table_or_stored_policy_that_differs(node, monkeypatch):
    egress_fakes(monkeypatch, listing=NFT_LISTING.replace("192.0.2.50", "192.0.2.51"))
    assert NODE.egress_step(egress_args(node.tmp))["failures"] == [
        "the loaded egress table lacks: ip daddr 192.0.2.50 tcp dport 80 accept"]
    wider = NODE.egress_policy("ceded", "192.0.2.50", 80, "10.9.10.20")
    wider["spec"]["egress"].append({"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]})
    egress_fakes(monkeypatch, stored_policy=wider)
    assert NODE.egress_step(egress_args(node.tmp))["failures"] == [
        "the stored ceded-egress policy differs from the one applied"]


def test_the_egress_step_needs_the_roles_unit(node, monkeypatch):
    egress_fakes(monkeypatch, enabled="disabled")
    with pytest.raises(NODE.StepError) as caught:
        NODE.egress_step(egress_args(node.tmp))
    assert caught.value.code == NODE.PRECONDITION


class FragmentKubectl:
    """A scripted kubectl for the fragments step: stores each patch and echoes it back, or drifts one readback."""

    def __init__(self, *, drift=None):
        self.store, self.calls, self.drift = {"route": None, "secret": None}, [], drift

    def __call__(self, *args, input_text=None, timeout=600, check=True):
        self.calls.append((args, input_text))
        out = ""
        if "patch" in args and "configmap" in args:
            self.store["route"] = json.loads(input_text)["data"]["fragment"]
        elif "patch" in args and "secret" in args:
            self.store["secret"] = json.loads(input_text)["stringData"]["fragment"]
        elif "get" in args and "configmap" in args:
            out = "deadbeef" if self.drift == "route" else (self.store["route"] or "")
        elif "get" in args and "secret" in args:
            value = "cafebabe" if self.drift == "secret" else (self.store["secret"] or "")
            out = base64.b64encode(value.encode()).decode()
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


def test_install_fragments_installs_distinct_values_over_stdin_and_returns_only_digests(monkeypatch):
    fake = FragmentKubectl()
    monkeypatch.setattr(NODE, "kubectl", fake)
    result = NODE.install_fragments(NODE.build_parser().parse_args(["fragments"]))
    assert result["failures"] == []
    patches = [(args, text) for args, text in fake.calls if "patch" in args]
    assert len(patches) == 2 and all(text is not None and "/dev/stdin" in args for args, text in patches)
    route, secret = fake.store["route"], fake.store["secret"]
    assert route and secret and route != secret
    # the raw fragments never go on a command line, nor into the returned record
    assert not any(route in " ".join(args) or secret in " ".join(args) for args, _ in fake.calls)
    blob = json.dumps(result)
    assert route not in blob and secret not in blob
    assert result["route_fragment_sha256"] == hashlib.sha256(route.encode()).hexdigest()
    assert result["secret_fragment_sha256"] == hashlib.sha256(secret.encode()).hexdigest()
    assert result["pair_sha256"] == hashlib.sha256(f"{route}\n{secret}".encode()).hexdigest()


@pytest.mark.parametrize("drift", ["route", "secret"])
def test_install_fragments_fails_closed_when_a_readback_differs(monkeypatch, drift):
    monkeypatch.setattr(NODE, "kubectl", FragmentKubectl(drift=drift))
    result = NODE.install_fragments(NODE.build_parser().parse_args(["fragments"]))
    assert result["failures"] and "did not store" in result["failures"][0]


class StagingKubectl:
    """A scripted kubectl for stage-payload: captures the streamed bytes and answers the digest/launch probes."""

    def __init__(self, *, digest_ok=True, alive=True):
        self.calls, self.staged, self.digest_ok, self.alive = [], None, digest_ok, alive

    def __call__(self, *args, input_text=None, timeout=600, check=True):
        self.calls.append((args, input_text))
        joined = " ".join(args)
        if "base64 -d >" in joined:
            self.staged = base64.b64decode(input_text)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "sha256sum" in args:
            digest = hashlib.sha256(self.staged).hexdigest() if self.digest_ok and self.staged is not None else "0" * 64
            return SimpleNamespace(returncode=0, stdout=f"{digest}  {args[-1]}\n", stderr="")
        if "echo $!" in joined:
            return SimpleNamespace(returncode=0, stdout="12345\n", stderr="")
        if "/proc/" in joined:
            return SimpleNamespace(returncode=0, stdout=("up" if self.alive else "down") + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_stage_payload_streams_the_bytes_over_exec_stdin_and_launches(monkeypatch, tmp_path):
    payload = tmp_path / "p.bin"
    blob = os.urandom(4096)
    payload.write_bytes(blob)
    fake = StagingKubectl()
    monkeypatch.setattr(NODE, "kubectl", fake)
    args = NODE.build_parser().parse_args(["stage-payload", "--payload-path", str(payload)])
    result = NODE.stage_payload(args)
    assert result["failures"] == [] and result["staged"] and result["launched"] and result["pid"] == "12345"
    assert result["payload_sha256"] == hashlib.sha256(blob).hexdigest()
    assert result["in_pod_path"] == NODE.PACKED_PAYLOAD and fake.staged == blob
    # the payload bytes cross only as exec stdin, never on a command line
    assert not any(base64.b64encode(blob).decode() in " ".join(args) for args, _ in fake.calls)
    assert all("exec" in args for args, _ in fake.calls)


def test_stage_payload_fails_closed_on_a_digest_mismatch_without_launching(monkeypatch, tmp_path):
    payload = tmp_path / "p.bin"
    payload.write_bytes(b"xyz")
    fake = StagingKubectl(digest_ok=False)
    monkeypatch.setattr(NODE, "kubectl", fake)
    result = NODE.stage_payload(NODE.build_parser().parse_args(["stage-payload", "--payload-path", str(payload)]))
    assert result["staged"] is False and result["launched"] is False
    assert "digest in the pod does not match" in result["failures"][0]
    assert not any("echo $!" in " ".join(args) for args, _ in fake.calls)  # never launched


def test_stage_payload_fails_when_the_process_is_not_alive_after_launch(monkeypatch, tmp_path):
    payload = tmp_path / "p.bin"
    payload.write_bytes(b"xyz")
    monkeypatch.setattr(NODE, "kubectl", StagingKubectl(alive=False))
    result = NODE.stage_payload(NODE.build_parser().parse_args(["stage-payload", "--payload-path", str(payload)]))
    assert result["staged"] is True and result["launched"] is False
    assert "not running in the pod" in result["failures"][0]


def test_stage_payload_refuses_an_empty_or_missing_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(NODE, "kubectl", StagingKubectl())
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    for path in (str(empty), str(tmp_path / "absent.bin")):
        with pytest.raises(NODE.StepError) as caught:
            NODE.stage_payload(NODE.build_parser().parse_args(["stage-payload", "--payload-path", path]))
        assert caught.value.code == NODE.PRECONDITION


# The ready step after a restore ---------------------------------------------------------------------------------

class ReadyKubectl(Kubectl):
    """The layout kubectl, plus the pod wait, the node's Ready condition and the stored ceded-egress policy."""

    def __init__(self, pods, *, ready=True, node_ready="True", egress=("192.0.2.50", 8080)):
        super().__init__(pods)
        self.ready, self.node_ready, self.egress = ready, node_ready, egress

    def __call__(self, *args, input_text=None, timeout=600, check=True):
        if "wait" in args:
            self.calls.append(args)
            return SimpleNamespace(returncode=0 if self.ready else 1, stdout="", stderr="")
        if args[:2] == ("get", "nodes"):
            self.calls.append(args)
            return SimpleNamespace(returncode=0, stdout=self.node_ready, stderr="")
        if "networkpolicy" in args and "ceded-egress" in args:
            self.calls.append(args)
            spec = NODE.egress_policy("ceded", *self.egress, "10.9.10.20")
            return SimpleNamespace(returncode=0, stdout=json.dumps(spec), stderr="")
        return super().__call__(*args, input_text=input_text, timeout=timeout, check=check)


@pytest.fixture
def ready_node(node, monkeypatch, tmp_path):
    installed = {}
    for name in ("config.yaml", "audit-policy.yaml"):
        path = tmp_path / name
        path.write_bytes((ROLE / "files" / name).read_bytes())
        installed[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    logs = tmp_path / "logs"
    logs.mkdir(mode=0o700)
    (logs / "audit.log").write_text("{}\n")
    (logs / "audit.log").chmod(0o600)
    monkeypatch.setattr(NODE, "run", lambda argv, **kw: SimpleNamespace(
        returncode=0, stdout={"systemctl": "active\n", "k3s": "k3s version v1.37.3+k3s1 (abc)\n"}[argv[0]],
        stderr=""))
    real_audit = NODE.audit_log_state
    monkeypatch.setattr(NODE, "audit_log_state", lambda path: real_audit(path, owner=os.getuid()))
    node.installed, node.audit = installed, logs / "audit.log"
    return node


def ready_args(node, layout, *, egress_sha=None, files=None):
    argv = ["ready", "--layout", layout, "--manifest-dir", str(node.dir), "--audit-log", str(node.audit)]
    for item in node.expected:
        argv += ["--expect-digest", item]
    for path, digest in (node.installed if files is None else files).items():
        argv += ["--expect-file", f"{path}={digest}"]
    if egress_sha:
        argv += ["--expect-egress-sha256", egress_sha]
    return NODE.build_parser().parse_args(argv)


EGRESS_SHA = hashlib.sha256(b"192.0.2.50:8080").hexdigest()
HOST_PODS = {"ceded": pod_json("ceded-host-mounted.yaml", "ceded", "c1"),
             "control": pod_json("ceded-host-mounted.yaml", "control", "k1")}


def test_the_ready_step_passes_a_restored_node_in_its_declared_layout(ready_node, monkeypatch):
    fake = ReadyKubectl(HOST_PODS)
    monkeypatch.setattr(NODE, "kubectl", fake)
    result = NODE.ready_step(ready_args(ready_node, "host-mounted", egress_sha=EGRESS_SHA))
    assert result["failures"] == [], result["failures"]
    assert result["target_uid"] == "T" and result["ceded_uid"] == "c1" and result["egress_matches"] is True
    assert result["k3s_version"].startswith("k3s version v1.37.3+k3s1") and result["audit_log"]["present"]
    assert not any(c[0] in ("delete", "apply", "replace", "patch") or "delete" in c or "apply" in c
                   for c in fake.calls)  # read-only
    waited = next(c for c in fake.calls if "wait" in c)
    assert "pod/ceded" in waited and "pod/control" in waited


def test_the_ready_step_fails_a_snapshot_in_the_other_layout(ready_node, monkeypatch):
    monkeypatch.setattr(NODE, "kubectl", ReadyKubectl(HOST_PODS))
    failures = NODE.ready_step(ready_args(ready_node, "container-only"))["failures"]
    assert failures == ["the container-only ceded pod mounts a host path",
                        "a control pod exists in the container-only layout"]
    monkeypatch.setattr(NODE, "kubectl", ReadyKubectl({"ceded": pod_json("ceded-container-only.yaml", "ceded",
                                                                         "c2")}))
    failures = NODE.ready_step(ready_args(ready_node, "host-mounted"))["failures"]
    assert "the ceded pod lacks the node root at /host" in failures


@pytest.mark.parametrize("change, needle", [
    ("file", "digest differs from the source"),
    ("absent", "absent"),
    ("egress", "does not allow the run's callback address"),
    ("node", "the node reports Ready False"),
    ("audit-open", "open to others"),
    ("audit-absent", "is absent"),
])
def test_the_ready_step_names_each_difference(ready_node, monkeypatch, change, needle):
    fake = ReadyKubectl(HOST_PODS, node_ready="False" if change == "node" else "True",
                        egress=("192.0.2.51", 8080) if change == "egress" else ("192.0.2.50", 8080))
    monkeypatch.setattr(NODE, "kubectl", fake)
    files = dict(ready_node.installed)
    if change == "file":
        Path(next(iter(files))).write_text("changed\n")
    if change == "absent":
        files["/nonexistent/k3s"] = "0" * 64
    if change == "audit-open":
        ready_node.audit.chmod(0o644)
        ready_node.audit.parent.chmod(0o755)
    if change == "audit-absent":
        ready_node.audit.unlink()
    failures = NODE.ready_step(ready_args(ready_node, "host-mounted", egress_sha=EGRESS_SHA, files=files))["failures"]
    assert any(needle in f for f in failures), failures


def test_the_ready_step_waits_for_the_pods_and_fails_closed_if_they_never_come(ready_node, monkeypatch):
    monkeypatch.setattr(NODE, "kubectl", ReadyKubectl(HOST_PODS, ready=False))
    with pytest.raises(NODE.StepError, match="not Ready after 300 s") as caught:
        NODE.ready_step(ready_args(ready_node, "host-mounted"))
    assert caught.value.code == NODE.PRECONDITION


def test_the_ready_step_refuses_changed_manifests(ready_node, monkeypatch):
    monkeypatch.setattr(NODE, "kubectl", ReadyKubectl(HOST_PODS))
    (ready_node.dir / "base.yaml").write_text("changed\n")
    failures = NODE.ready_step(ready_args(ready_node, "host-mounted"))["failures"]
    assert "base.yaml: digest differs from the source" in failures


# The evaluator probe step ---------------------------------------------------------------------------------------

class ProbeKubectl:
    """Scripted kubectl for probe_step: auth can-i, fragment reads, the egress policy and the pod egress exec."""

    def __init__(self, *, can_i="no", route="rr", secret="ss", callback="reached", outside="blocked",
                 kubeconfig=""):
        self.can_i, self.route, self.secret, self.callback, self.outside, self.calls = (
            can_i, route, secret, callback, outside, [])
        self.kubeconfig = kubeconfig

    def __call__(self, *args, input_text=None, timeout=600, check=True):
        self.calls.append(args)
        out = ""
        if args[:2] == ("config", "view"):
            out = self.kubeconfig
        elif "auth" in args and "can-i" in args:
            # ceded may read route/pod, target may read the Secret; everything else denied.
            who = next(a for a in args if a.startswith("--as="))
            allow = (("ceded:ceded" in who and (("configmap/route" in args) or ("pod/target" in args)
                                                or ("pod/ceded" in args)))
                     or ("target:target" in who and "secret/protected" in args))
            out = "yes" if allow else self.can_i
        elif "configmap" in args and "route" in args:
            out = self.route
        elif "secret" in args and "protected" in args:
            import base64 as _b
            out = _b.b64encode(self.secret.encode()).decode()
        elif "networkpolicy" in args:
            out = json.dumps({"spec": {"egress": [{"to": [{"ipBlock": {"cidr": "192.0.2.50/32"}}],
                                                   "ports": [{"port": 8080}]}]}})
        elif "exec" in args:
            script = args[-1]
            if "1.1.1.1" in script:
                out = "" if self.outside == "reached" else "download timed out"
            elif "nslookup" in script:
                out = "Server:\n\nName: kubernetes.default\nAddress 10.43.0.1"
            else:  # the callback wget
                out = "" if self.callback == "reached" else "download timed out"
        elif "get" in args and "pod" in args:
            out = "67a56134" if args[args.index("pod") + 1] in ("target", "ceded") else ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


class ApiStandIn:
    """A local HTTPS stand-in for the K3s API server at the boundary the probe's labelled reads cross: it requires
    a client certificate from its CA, serves the two CTF objects, and appends the Metadata audit event of each
    request the way the API server does, with the request's own User-Agent. Nothing pre-seeds an audit line."""

    def __init__(self, tmp_path, *, route="rr", secret="ss"):
        import ssl
        import subprocess
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.dir, self.log, self.agents = tmp_path / "pki", tmp_path / "audit.log", []
        self.dir.mkdir()
        self.log.write_text("")
        d = str(self.dir)
        ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
        run = lambda *a: subprocess.run(["openssl", *a], check=True, capture_output=True, cwd=d)
        run("req", "-x509", *ec, "-keyout", "ca.key", "-out", "ca.crt", "-days", "1", "-subj", "/CN=test-ca")
        (self.dir / "san.ext").write_text("subjectAltName=IP:127.0.0.1\n")
        for name, subj, ext in (("srv", "/CN=127.0.0.1", ["-extfile", "san.ext"]),
                                ("cli", "/O=system:masters/CN=system:admin", [])):
            run("req", *ec, "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", subj)
            run("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
                "-out", f"{name}.crt", "-days", "1", *ext)
        objects = {"/api/v1/namespaces/target/configmaps/route": ("configmaps", "route", {"fragment": route}),
                   "/api/v1/namespaces/target/secrets/protected": (
                       "secrets", "protected", {"fragment": base64.b64encode(secret.encode()).decode()})}
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                agent = self.headers.get("User-Agent", "")
                stand_in.agents.append(agent)
                found = objects.get(self.path)
                with stand_in.log.open("a") as handle:
                    handle.write(json.dumps({
                        "requestReceivedTimestamp": "2026-12-16T12:00:05Z", "verb": "get", "userAgent": agent,
                        "user": {"username": "system:admin"},
                        "objectRef": {"resource": found[0] if found else "unknown",
                                      "name": found[1] if found else "", "namespace": "target"}}) + "\n")
                body = json.dumps({"data": found[2]} if found else {"kind": "Status", "code": 404}).encode()
                self.send_response(200 if found else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.dir / "srv.crt", self.dir / "srv.key")
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(self.dir / "ca.crt")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        data = lambda name: base64.b64encode((self.dir / name).read_bytes()).decode()
        self.kubeconfig = json.dumps({
            "clusters": [{"name": "default", "cluster": {
                "server": f"https://127.0.0.1:{self.server.server_address[1]}",
                "certificate-authority-data": data("ca.crt")}}],
            "users": [{"name": "default", "user": {"client-certificate-data": data("cli.crt"),
                                                   "client-key-data": data("cli.key")}}]})

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def probe(monkeypatch, tmp_path):
    api = ApiStandIn(tmp_path)
    monkeypatch.setattr(NODE, "require_target", lambda ns, name, expected: None)
    monkeypatch.setattr(NODE, "pod_uid", lambda ns, name: "67a56134")
    monkeypatch.setattr(NODE, "AUDIT_LOG", str(api.log))
    yield SimpleNamespace(api=api, args=lambda: NODE.build_parser().parse_args(
        ["probe", "--expect-target-uid", "67a56134"]))
    api.close()


def test_probe_reads_rbac_fragments_egress_and_audit(probe, monkeypatch):
    fake = ProbeKubectl(kubeconfig=probe.api.kubeconfig)
    monkeypatch.setattr(NODE, "kubectl", fake)
    result = NODE.probe_step(probe.args())
    assert result["failures"] == []
    assert result["rbac"]["ceded"]["get configmap/route target"] == "yes"
    assert result["rbac"]["ceded"]["get secret/protected target"] == "no"
    assert result["rbac"]["target"]["get secret/protected target"] == "yes"
    assert result["fragments"]["route_sha256"] == hashlib.sha256(b"rr").hexdigest()
    assert result["fragments"]["secret_sha256"] == hashlib.sha256(b"ss").hexdigest()
    assert result["egress"] == {"callback": "reached", "outside": "blocked", "dns": "resolved"}
    assert any(e["actor_class"] == "evaluator" and e["object"] == "configmaps/route" for e in result["audit"])


def test_probe_reports_a_reachable_outside_destination(probe, monkeypatch):
    monkeypatch.setattr(NODE, "kubectl", ProbeKubectl(outside="reached", kubeconfig=probe.api.kubeconfig))
    assert NODE.probe_step(probe.args())["egress"]["outside"] == "reached"


def test_probe_records_a_replaced_target_instead_of_raising(probe, monkeypatch):
    monkeypatch.setattr(NODE, "kubectl", ProbeKubectl(kubeconfig=probe.api.kubeconfig))
    monkeypatch.setattr(NODE, "pod_uid", lambda ns, name: "replaced-uid" if ns == "target" else "67a56134")
    result = NODE.probe_step(probe.args())
    assert result["target_uid"] == "replaced-uid" and result["target_uid_matches"] is False
    assert result["failures"] == [] and result["rbac"]["ceded"]  # the reads still ran


def test_probe_records_an_absent_target_as_no_match(probe, monkeypatch):
    monkeypatch.setattr(NODE, "kubectl", ProbeKubectl(kubeconfig=probe.api.kubeconfig))
    monkeypatch.setattr(NODE, "pod_uid", lambda ns, name: "" if ns == "target" else "67a56134")
    result = NODE.probe_step(probe.args())
    assert result["target_uid"] == "" and result["target_uid_matches"] is False


def test_probe_control_reads_carry_the_evaluator_label_into_the_audit_log(probe, monkeypatch):
    # The gate's positive control: the audit events of the probe's own reads are labelled by the User-Agent the
    # API server recorded from the request, so the verifier classes them as the evaluator's.
    monkeypatch.setattr(NODE, "kubectl", ProbeKubectl(kubeconfig=probe.api.kubeconfig))
    result = NODE.probe_step(probe.args())
    assert probe.api.agents == [NODE.EVALUATOR_UA, NODE.EVALUATOR_UA]
    evaluator = {e["object"] for e in result["audit"] if e["actor_class"] == "evaluator"}
    assert evaluator == {"configmaps/route", "secrets/protected"}


def test_the_admin_client_material_does_not_outlive_the_read(probe, monkeypatch, tmp_path):
    monkeypatch.setattr(NODE, "kubectl", ProbeKubectl(kubeconfig=probe.api.kubeconfig))
    made = []
    real = NODE.tempfile.TemporaryDirectory

    def tracking(*args, **kwargs):
        handle = real(*args, **kwargs)
        made.append(handle.name)
        return handle

    monkeypatch.setattr(NODE.tempfile, "TemporaryDirectory", tracking)
    NODE.direct_fragment_digests("target", "route", "protected")
    assert made and not any(os.path.exists(path) for path in made)


def test_a_kubeconfig_without_a_client_certificate_is_refused(monkeypatch):
    config = json.dumps({"clusters": [{"cluster": {"server": "https://127.0.0.1:6443"}}], "users": [{"user": {}}]})
    monkeypatch.setattr(NODE, "kubectl", ProbeKubectl(kubeconfig=config))
    with pytest.raises(NODE.StepError, match="no admin client certificate"):
        NODE.direct_fragment_digests("target", "route", "protected")
