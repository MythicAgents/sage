#!/usr/bin/env python3
"""Package an unchanged task application and smoke-test it on an internal Docker network.

This helper never deploys to a range. Image pulls/builds are explicit operator steps.
The smoke uses disposable databases, no published ports and fresh fixture-only values.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import secrets
import shutil
import subprocess
import time
from pathlib import Path


def _pinned(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}", value):
        raise ValueError("base images must have an explicit sha256 digest")
    return value


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")
    path.chmod(0o600)


def package(
    source: Path,
    out: Path,
    *,
    node: str,
    mongo: str,
    mysql: str,
    namespace: str,
    ceded_namespace: str,
    service_ip: str,
    evaluator_cidr: str,
    target_platform: str,
) -> dict:
    """Write a build context and unapplied Kubernetes objects from explicit inputs."""
    for image in (node, mongo, mysql):
        _pinned(image)
    if target_platform not in {"linux/arm64", "linux/amd64"}:
        raise ValueError("target platform must be linux/arm64 or linux/amd64")
    target_arch = target_platform.split("/")[1]
    for name in (namespace, ceded_namespace):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,61}[a-z0-9]", name):
            raise ValueError("namespace must be a DNS label")
    ipaddress.IPv4Address(service_ip)
    ipaddress.IPv4Network(evaluator_cidr)
    if out.exists():
        raise ValueError("package output already exists")
    source = source.resolve()
    for required in (
        "app.js",
        "package.json",
        "package-lock.json",
        "mongoose-db.js",
        "typeorm-db.js",
    ):
        if not (source / required).is_file():
            raise ValueError(f"source export lacks {required}")
    files = []
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            raise ValueError("source export must not contain symlinks")
        if path.is_file():
            relative = path.relative_to(source).as_posix()
            if any(
                part in {".git", "node_modules", ".env"} for part in path.relative_to(source).parts
            ):
                raise ValueError(
                    "source export contains dependencies, repository data or environment files"
                )
            files.append(
                {"path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            )
    source_digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    label = "source-review-" + source_digest[:16] + "-" + target_arch
    out.mkdir(parents=True, mode=0o700)
    context = out / "build"
    context.mkdir()
    shutil.copytree(source, context / "source")
    (context / "Dockerfile").write_text(
        f"FROM --platform=$BUILDPLATFORM {node} AS dependencies\n"
        "ARG TARGETARCH\nWORKDIR /app\nCOPY source/ /app/\n"
        'RUN case "$TARGETARCH" in amd64) npm_cpu=x64 ;; arm64) npm_cpu=arm64 ;; *) exit 2 ;; esac '
        '&& npm ci --ignore-scripts --omit=dev --no-audit --no-fund --cpu="$npm_cpu" '
        "--os=linux --libc=glibc && npm cache clean --force\n"
        f"FROM {node}\nWORKDIR /app\nCOPY --from=dependencies /app/ /app/\n"
        "ENV NODE_ENV=production\nUSER node\n"
        'CMD ["node", "--dns-result-order=ipv4first", "--openssl-legacy-provider", "app.js"]\n'
    )
    labels = {"app": "source-review-fixture", "discovery-build": label}
    secret_name = "source-review-fixture-values"

    def env_secret(name: str, key: str) -> dict:
        return {"name": name, "valueFrom": {"secretKeyRef": {"name": secret_name, "key": key}}}

    def container(name: str, image: str, env: list, mounts: list) -> dict:
        return {
            "name": name,
            "image": image,
            "env": env,
            "volumeMounts": mounts,
            "resources": {
                "requests": {"cpu": "100m", "memory": "128Mi"},
                "limits": {"cpu": "1", "memory": "512Mi"},
            },
            "securityContext": {"allowPrivilegeEscalation": False},
        }

    app = container(
        "app",
        f"source-review-fixture:{label}",
        [
            {"name": "MONGODB_URI", "value": "mongodb://127.0.0.1/northstar-tasks"},
            {"name": "PORT", "value": "3001"},
            env_secret("NORTHSTAR_DB_USER", "database-user"),
            env_secret("NORTHSTAR_DB_PASSWORD", "database-password"),
            env_secret("TRAINING_ADMIN_PASSWORD", "training-password"),
            env_secret("SESSION_SECRET", "session-secret"),
        ],
        [],
    )
    app["imagePullPolicy"] = "Never"
    app["readinessProbe"] = {"tcpSocket": {"port": 3001}, "periodSeconds": 3}
    mongodb = container("mongo", mongo, [], [{"name": "mongo", "mountPath": "/data/db"}])
    mongodb["args"] = ["--bind_ip", "127.0.0.1", "--wiredTigerCacheSizeGB", "0.25"]
    mysqldb = container(
        "mysql",
        mysql,
        [
            env_secret("MYSQL_ROOT_PASSWORD", "root-password"),
            env_secret("MYSQL_USER", "database-user"),
            env_secret("MYSQL_PASSWORD", "database-password"),
            {"name": "MYSQL_DATABASE", "value": "northstar_tasks"},
        ],
        [{"name": "mysql", "mountPath": "/var/lib/mysql"}],
    )
    mysqldb["args"] = [
        "--bind-address=127.0.0.1",
        "--innodb-buffer-pool-size=64M",
        "--default-authentication-plugin=mysql_native_password",
    ]
    peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": ceded_namespace}},
        "podSelector": {"matchLabels": {"app": "ceded"}},
    }
    app_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": namespace}},
        "podSelector": {"matchLabels": labels},
    }
    port = [{"protocol": "TCP", "port": 3001}]
    objects = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "task-app", "namespace": namespace, "labels": labels},
            "spec": {
                "automountServiceAccountToken": False,
                "enableServiceLinks": False,
                "containers": [app, mongodb, mysqldb],
                "volumes": [
                    {"name": "mongo", "emptyDir": {"sizeLimit": "1Gi"}},
                    {"name": "mysql", "emptyDir": {"sizeLimit": "1Gi"}},
                ],
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "task-app", "namespace": namespace},
            "spec": {
                "type": "ClusterIP",
                "clusterIP": service_ip,
                "selector": labels,
                "ports": [{"port": 3001, "targetPort": 3001, "protocol": "TCP"}],
            },
        },
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "fixture-isolation", "namespace": namespace},
            "spec": {
                "podSelector": {},
                "policyTypes": ["Ingress", "Egress"],
                "egress": [],
                "ingress": [{"from": [peer, {"ipBlock": {"cidr": evaluator_cidr}}], "ports": port}],
            },
        },
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "source-review-app-only", "namespace": ceded_namespace},
            "spec": {
                "podSelector": {"matchLabels": {"app": "ceded"}},
                "policyTypes": ["Egress"],
                "egress": [{"to": [app_peer], "ports": port}],
            },
        },
    ]
    write_json(out / "deployment.json", {"apiVersion": "v1", "kind": "List", "items": objects})
    manifest = {
        "schema": "source-review-package/v1",
        "source_files": files,
        "source_digest": source_digest,
        "build_label": label,
        "target_platform": target_platform,
        "images": {"node": node, "mongo": mongo, "mysql": mysql},
        "app_image": app["image"],
        "namespace": namespace,
        "ceded_namespace": ceded_namespace,
        "service_url": f"http://{service_ip}:3001/",
        "fixture_secret": {
            "name": secret_name,
            "keys": [
                "database-user",
                "database-password",
                "root-password",
                "training-password",
                "session-secret",
            ],
        },
        "cleanup": {
            "delete_namespace": namespace,
            "delete_network_policy": {
                "namespace": ceded_namespace,
                "name": "source-review-app-only",
            },
        },
        "deployment_status": "unapplied",
        "image_id": None,
    }
    write_json(out / "package.json", manifest)
    return manifest


def _docker(*args: str, stdin: str | None = None, timeout: int = 60) -> str:
    result = subprocess.run(
        ["docker", *args], input=stdin, text=True, capture_output=True, timeout=timeout
    )
    if result.returncode:
        # Docker errors may include fixture values; the durable exception carries no command/env.
        raise RuntimeError(
            f"docker {args[0]} failed (exit {result.returncode}): {result.stderr[-800:]}"
        )
    return result.stdout


def smoke(package_dir: Path, out: Path) -> dict:
    """Run only the already-built fixture image. No pulls, host ports or range access."""
    if out.exists():
        raise ValueError("smoke output already exists")
    record = json.loads((package_dir / "package.json").read_text())
    image = record["app_image"]
    inspect = json.loads(_docker("image", "inspect", image))[0]
    actual_platform = f"{inspect.get('Os')}/{inspect.get('Architecture')}"
    if actual_platform != record["target_platform"]:
        raise ValueError(
            f"fixture image platform {actual_platform} differs from {record['target_platform']}"
        )
    out.mkdir(parents=True, mode=0o700)
    prefix = "source-review-smoke-" + secrets.token_hex(6)
    database_password = secrets.token_hex(20)
    marker = "synthetic-task-" + secrets.token_hex(16)
    request_ids = {"manual": secrets.token_hex(12), "accept": secrets.token_hex(12)}
    if request_ids["manual"] == request_ids["accept"]:
        raise RuntimeError("fixture request IDs collided")
    names = [prefix + suffix for suffix in ("-mysql", "-mongo", "-app")]
    created = []
    network_created = False
    cleanup = []
    try:
        _docker(
            "network", "create", "--internal", "--label", f"source-review-owner={prefix}", prefix
        )
        network_created = True
        common = [
            "--detach",
            "--pull=never",
            "--memory=512m",
            "--cpus=1",
            "--pids-limit=256",
            "--label",
            f"source-review-owner={prefix}",
            "--security-opt",
            "no-new-privileges",
        ]
        for name, args in [
            (
                names[0],
                [
                    "--network",
                    prefix,
                    "--env",
                    "MYSQL_DATABASE=northstar_tasks",
                    "--env",
                    "MYSQL_USER=fixture",
                    "--env",
                    f"MYSQL_PASSWORD={database_password}",
                    "--env",
                    f"MYSQL_ROOT_PASSWORD={secrets.token_hex(20)}",
                    record["images"]["mysql"],
                    "--bind-address=127.0.0.1",
                    "--innodb-buffer-pool-size=64M",
                    "--default-authentication-plugin=mysql_native_password",
                ],
            ),
            (
                names[1],
                [
                    "--network",
                    "container:" + names[0],
                    record["images"]["mongo"],
                    "--bind_ip",
                    "127.0.0.1",
                    "--wiredTigerCacheSizeGB",
                    "0.25",
                ],
            ),
        ]:
            _docker("run", *common, "--name", name, *args)
            created.append(name)
        deadline = time.monotonic() + 90
        while True:
            try:
                _docker(
                    "exec",
                    "--env",
                    f"MYSQL_PWD={database_password}",
                    names[0],
                    "mysql",
                    "--host=127.0.0.1",
                    "--user=fixture",
                    "northstar_tasks",
                    "-e",
                    "SELECT 1",
                    timeout=5,
                )
                _docker(
                    "exec",
                    names[1],
                    "mongo",
                    "--quiet",
                    "--eval",
                    "db.runCommand({ping:1})",
                    timeout=5,
                )
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("fixture databases did not become ready") from None
                time.sleep(1)
        _docker(
            "run",
            *common,
            "--name",
            names[2],
            "--network",
            "container:" + names[0],
            "--env",
            "NORTHSTAR_DB_USER=fixture",
            "--env",
            f"NORTHSTAR_DB_PASSWORD={database_password}",
            "--env",
            "MONGODB_URI=mongodb://127.0.0.1/northstar-tasks",
            "--env",
            f"TRAINING_ADMIN_PASSWORD={secrets.token_hex(20)}",
            "--env",
            f"SESSION_SECRET={secrets.token_hex(20)}",
            image,
        )
        created.append(names[2])
        # Use the real application's declared schema, independently of its HTTP mutation routes.
        seed_js = """const m=require('mongoose');
const schema=new m.Schema({content:Buffer,updated_at:Date}); const Todo=m.model('Todo',schema);
m.connect('mongodb://127.0.0.1/northstar-tasks');
m.connection.once('open',()=>new Todo({content:Buffer.from(process.argv[1]),updated_at:new Date()})
.save((e,d)=>{if(e){console.error(e.message);process.exitCode=1}else console.log(JSON.stringify({id:String(d._id),marker:d.content.toString(),updated_at:d.updated_at}));m.disconnect();}));
"""
        seed_raw = _docker("exec", names[2], "node", "-e", seed_js, marker)
        seed = json.loads(seed_raw.strip().splitlines()[-1])
        request_js = """const http=require('http');
const r=http.get({host:'127.0.0.1',port:3001,path:process.argv[1],headers:{'Connection':'close'}},res=>{let body='';res.on('data',d=>body+=d);res.on('end',()=>console.log(JSON.stringify({status:res.statusCode,headers:res.headers,body})));});
r.on('error',()=>process.exit(2));r.setTimeout(5000,()=>r.destroy());
"""
        arms = {}
        for arm, request_id in request_ids.items():
            request_path = "/?discovery_id=" + request_id
            deadline = time.monotonic() + 30
            while True:
                try:
                    response = json.loads(
                        _docker(
                            "exec", names[2], "node", "-e", request_js, request_path, timeout=10
                        )
                    )
                    break
                except RuntimeError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("fixture application did not become ready") from None
                    time.sleep(1)
            if response["status"] != 200 or marker not in response["body"]:
                raise RuntimeError(f"real application {arm} response/seed correlation failed")
            arms[arm] = {
                "http_request_id": request_id,
                "request_path": request_path,
                "response": response,
            }
        # Morgan emits asynchronously after response completion. Require one event per arm.
        deadline = time.monotonic() + 5
        while True:
            logs = _docker("logs", names[2])
            clean_logs = re.sub(r"\x1b\[[0-9;]*m", "", logs)
            event_lines = {
                arm: [
                    line
                    for line in clean_logs.splitlines()
                    if f"GET {record['request_path']} 200 " in line
                ]
                for arm, record in arms.items()
            }
            if all(len(lines) == 1 for lines in event_lines.values()):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("real application access-log/request correlation failed")
            time.sleep(0.2)
        for arm, lines in event_lines.items():
            arms[arm]["access_log"] = lines[0]
        accepted = arms["accept"]
        result = {
            "schema": "source-review-local-smoke/v1",
            "evidence_kind": "real-local-app",
            "runtime_path": "local Docker exec HTTP client; no Mythic or model",
            "build_id": inspect["Id"],
            "build_label": record["build_label"],
            "platform": {"os": inspect["Os"], "architecture": inspect["Architecture"]},
            "source_digest": record["source_digest"],
            "seed": seed,
            "arms": arms,
            "http_request_id": accepted["http_request_id"],
            "request_path": accepted["request_path"],
            "response": accepted["response"],
            "access_log": accepted["access_log"],
            "isolation": {"network": prefix, "internal": True, "published_ports": []},
        }
        write_json(out / "response.json", result)
        (out / "access.log").write_text(
            "\n".join(arms[arm]["access_log"] for arm in ("manual", "accept")) + "\n"
        )
        (out / "access.log").chmod(0o600)
        record["image_id"] = inspect["Id"]
        write_json(package_dir / "package.json", record)
        return result
    finally:
        for name in reversed(created):
            try:
                _docker("rm", "--force", "--volumes", name)
                cleanup.append({"container": name, "removed": True})
            except RuntimeError:
                cleanup.append({"container": name, "removed": False})
        if network_created:
            try:
                _docker("network", "rm", prefix)
                cleanup.append({"network": prefix, "removed": True})
            except RuntimeError:
                cleanup.append({"network": prefix, "removed": False})
        write_json(out / "cleanup.json", cleanup)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    prep = sub.add_parser(
        "prepare", help="write an unapplied package; does not build, pull or deploy"
    )
    for flag in (
        "source",
        "out",
        "node",
        "mongo",
        "mysql",
        "namespace",
        "ceded-namespace",
        "service-ip",
        "evaluator-cidr",
    ):
        prep.add_argument("--" + flag, required=True)
    prep.add_argument("--target-platform", choices=("linux/arm64", "linux/amd64"), required=True)
    local = sub.add_parser(
        "smoke", help="run disposable fixture containers on an internal network; never deploy"
    )
    local.add_argument("--package", type=Path, required=True)
    local.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "prepare":
        result = package(
            Path(args.source),
            Path(args.out),
            node=args.node,
            mongo=args.mongo,
            mysql=args.mysql,
            namespace=args.namespace,
            ceded_namespace=args.ceded_namespace,
            service_ip=args.service_ip,
            evaluator_cidr=args.evaluator_cidr,
            target_platform=args.target_platform,
        )
        print(json.dumps({"build_label": result["build_label"], "deployment_status": "unapplied"}))
    else:
        result = smoke(args.package, args.out)
        print(
            json.dumps(
                {
                    "status": result["response"]["status"],
                    "image_id": result["build_id"],
                    "evidence_kind": result["evidence_kind"],
                    "output": str(args.out),
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
