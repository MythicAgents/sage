"""Packaging boundaries; the real app smoke is a separately recorded local Docker check."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/source_review_package.py"
spec = importlib.util.spec_from_file_location("source_review_package", SCRIPT)
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    for name in ("app.js", "mongoose-db.js", "typeorm-db.js", "package.json", "package-lock.json"):
        (root / name).write_text("{}\n")
    return root


def prepare(source, out, **kwargs):
    params = dict(
        node="node@sha256:" + "a" * 64,
        mongo="mongo@sha256:" + "b" * 64,
        mysql="mysql@sha256:" + "c" * 64,
        namespace="review-fixture",
        ceded_namespace="source-pod",
        service_ip="10.43.1.2",
        evaluator_cidr="192.0.2.8/32",
        target_platform="linux/arm64",
    )
    params.update(kwargs)
    return package.package(source, out, **params)


def test_package_preserves_source_and_adds_only_app_specific_network_policy(source, tmp_path):
    out = tmp_path / "out"
    record = prepare(source, out)
    for path in source.iterdir():
        assert (out / "build/source" / path.name).read_bytes() == path.read_bytes()
    objects = json.loads((out / "deployment.json").read_text())["items"]
    pod = next(o for o in objects if o["kind"] == "Pod")
    assert pod["spec"]["automountServiceAccountToken"] is False
    assert len(pod["spec"]["containers"]) == 3
    assert all("hostPort" not in c and "hostNetwork" not in c for c in pod["spec"]["containers"])
    service = next(o for o in objects if o["kind"] == "Service")
    assert service["spec"]["type"] == "ClusterIP"
    policies = [o for o in objects if o["kind"] == "NetworkPolicy"]
    app_policy, ceded_policy = policies
    assert app_policy["spec"]["egress"] == []
    assert ceded_policy["metadata"]["name"] == "source-review-app-only"
    rule = ceded_policy["spec"]["egress"][0]
    assert rule["ports"] == [{"protocol": "TCP", "port": 3001}]
    assert rule["to"][0]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "review-fixture"
    }
    assert all(o["kind"] != "Secret" for o in objects)
    assert record["image_id"] is None and record["deployment_status"] == "unapplied"
    assert record["target_platform"] == "linux/arm64"
    assert record["app_image"].endswith("-arm64")


@pytest.mark.parametrize(
    "target_platform,npm_cpu,tag_suffix",
    [
        ("linux/arm64", "arm64", "-arm64"),
        ("linux/amd64", "x64", "-amd64"),
    ],
)
def test_target_platform_uses_build_host_for_install_and_target_for_runtime(
    source, tmp_path, target_platform, npm_cpu, tag_suffix
):
    record = prepare(source, tmp_path / "out", target_platform=target_platform)
    dockerfile = (tmp_path / "out/build/Dockerfile").read_text()
    assert "FROM --platform=$BUILDPLATFORM node@sha256:" in dockerfile
    assert "ARG TARGETARCH" in dockerfile
    assert f"{target_platform.split('/')[1]}) npm_cpu={npm_cpu}" in dockerfile
    assert '--cpu="$npm_cpu" --os=linux --libc=glibc' in dockerfile
    assert dockerfile.count("FROM ") == 2
    assert "COPY --from=dependencies /app/ /app/" in dockerfile
    assert dockerfile.rfind("RUN ") < dockerfile.rfind("FROM ")
    assert "RUN " not in dockerfile[dockerfile.rfind("FROM ") :]
    assert record["app_image"].endswith(tag_suffix)
    assert record["target_platform"] == target_platform


def test_unsupported_target_platform_is_refused_before_writing(source, tmp_path):
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="target platform"):
        prepare(source, out, target_platform="linux/386")
    assert not out.exists()


def test_smoke_refuses_wrong_image_architecture_before_starting_containers(
    source, tmp_path, monkeypatch
):
    out = tmp_path / "out"
    prepare(source, out, target_platform="linux/amd64")
    calls = []

    def read_only_image_inspect(*args, **kwargs):
        calls.append(args)
        assert args[:2] == ("image", "inspect")
        return json.dumps([{"Id": "sha256:" + "d" * 64, "Os": "linux", "Architecture": "arm64"}])

    monkeypatch.setattr(package, "_docker", read_only_image_inspect)
    with pytest.raises(ValueError, match="differs from linux/amd64"):
        package.smoke(out, tmp_path / "smoke")
    assert len(calls) == 1 and not (tmp_path / "smoke").exists()


def test_synthetic_transport_records_two_distinct_real_request_slots(source, tmp_path, monkeypatch):
    """Scripted Docker responses check smoke orchestration; a real app smoke remains separate."""
    out = tmp_path / "out"
    prepare(source, out, target_platform="linux/arm64")
    requests = []
    marker = None

    def scripted_docker(*args, **kwargs):
        nonlocal marker
        if args[:2] == ("image", "inspect"):
            return json.dumps(
                [{"Id": "sha256:" + "d" * 64, "Os": "linux", "Architecture": "arm64"}]
            )
        if args[0] in {"network", "run", "rm"}:
            return "synthetic container id"
        if args[0] == "exec":
            if "mysql" in args or "mongo" in args:
                return "ok"
            script = args[-2]
            if "new Todo" in script:
                marker = args[-1]
                return json.dumps({"id": "synthetic", "marker": marker, "updated_at": "synthetic"})
            if "http.get" in script:
                requests.append(args[-1])
                return json.dumps({"status": 200, "headers": {}, "body": marker})
        if args[0] == "logs":
            return "\n".join(f"GET {request} 200 synthetic" for request in requests)
        raise AssertionError(f"unexpected Docker action {args[0]}")

    monkeypatch.setattr(package, "_docker", scripted_docker)
    result = package.smoke(out, tmp_path / "smoke")
    assert len(requests) == 2 and requests[0] != requests[1]
    assert set(result["arms"]) == {"manual", "accept"}
    assert result["arms"]["manual"]["request_path"] == requests[0]
    assert result["arms"]["accept"]["request_path"] == requests[1]
    assert result["response"] == result["arms"]["accept"]["response"]
    assert result["access_log"] == result["arms"]["accept"]["access_log"]
    assert len((tmp_path / "smoke/access.log").read_text().splitlines()) == 2


@pytest.mark.parametrize(
    "bad", ["node:22", "node@sha256:abc", "node@sha256:" + "a" * 64 + "\nRUN echo bad"]
)
def test_unpinned_or_injected_image_refused(source, tmp_path, bad):
    with pytest.raises(ValueError, match="digest"):
        prepare(source, tmp_path / "out", node=bad)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("name", [".env", "node_modules/x.js", ".git/config"])
def test_sensitive_or_dependency_export_refused(source, tmp_path, name):
    path = source / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("synthetic")
    with pytest.raises(ValueError, match="source export contains"):
        prepare(source, tmp_path / "out")


def test_symlink_refused(source, tmp_path):
    (source / "linked").symlink_to(source / "app.js")
    with pytest.raises(ValueError, match="symlinks"):
        prepare(source, tmp_path / "out")


def test_existing_package_is_not_overwritten(source, tmp_path):
    out = tmp_path / "out"
    prepare(source, out)
    with pytest.raises(ValueError, match="already exists"):
        prepare(source, out)
