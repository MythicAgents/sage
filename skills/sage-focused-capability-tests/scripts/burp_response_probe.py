#!/usr/bin/env python3
"""Exercise the installed Burp response path using only synthetic loopback traffic.

Requires the retained caller and timeout record explicitly. Starts a separate,
bounded Burp process, refusing an occupied API port; never contacts a range.
"""

import argparse
import ast
import datetime
import hashlib
import http.server
import json
import os
import select
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

API = "http://127.0.0.1:9090"
EVENTS = []


def event(kind, **values):
    EVENTS.append({"at": datetime.datetime.now(datetime.UTC).isoformat(),
                   "monotonic": time.monotonic(), "kind": kind, **values})


def original_call():
    tree = ast.parse(ORIGINAL.read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "call")
    ns = {"urllib": urllib, "json": json, "API": API,
          "now": lambda: datetime.datetime.now(datetime.UTC)}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(ORIGINAL), "exec"), ns)
    return ns["call"]


def inspect():
    saved = json.loads(TIMEOUT_RECORD.read_text())
    assert saved["response_received"] is False
    assert saved["client_timeout_seconds"] == 15
    assert saved["requested_timeout_ms"] == 10000
    original_call()
    for name, expected in (
        ("burp.jar", "52c8562165b23322092c1e670966a342f430e8131eec811bf90cd70530dac87c"),
        ("reburp.jar", "a0cf91ca2e93ce6343c937142c6648629422d2499c7fa929607f7458f4457894"),
    ):
        with (WORKSTATION / name).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        assert digest == expected, (name, digest)
    print(json.dumps({"saved_timeout": saved["result"], "installed_jars_match": True}))


class App(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        event("app_request", path=self.path, headers=dict(self.headers))
        delay = 8 if "delayed" in self.path else 0
        time.sleep(delay)
        body = ("synthetic-response:" + self.path).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        event("app_response", path=self.path, status=200, body=body.decode())


def receive(sock, count):
    result = b""
    while len(result) < count:
        part = sock.recv(count - len(result))
        if not part:
            raise EOFError("SOCKS client closed")
        result += part
    return result


class Socks(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(30)
        try:
            version, count = receive(self.request, 2)
            assert version == 5 and 0 in receive(self.request, count)
            self.request.sendall(b"\x05\x00")
            version, command, reserved, kind = receive(self.request, 4)
            assert (version, command, reserved) == (5, 1, 0)
            if kind == 1:
                host = socket.inet_ntoa(receive(self.request, 4))
            elif kind == 3:
                host = receive(self.request, receive(self.request, 1)[0]).decode()
            else:
                raise AssertionError("Only exact IPv4 loopback allowed")
            port = int.from_bytes(receive(self.request, 2), "big")
            assert host == "127.0.0.1" and port == self.server.app_port
            event("socks_connect", host=host, port=port)
            time.sleep(8)
            with socket.create_connection((host, port), timeout=10) as target:
                self.request.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                event("socks_connected")
                end = time.monotonic() + 25
                while time.monotonic() < end:
                    readable, _, _ = select.select([self.request, target], [], [], .1)
                    for src in readable:
                        data = src.recv(65536)
                        if not data:
                            return
                        dst = target if src is self.request else self.request
                        dst.sendall(data)
        except (OSError, EOFError) as exc:
            event("socks_closed", error=type(exc).__name__)


class SocksServer(socketserver.ThreadingTCPServer):
    daemon_threads = True


def call_api(method, path, body=None, timeout=15):
    request = urllib.request.Request(API + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return response.status, json.load(response)


def run(mode):
    inspect()
    with socket.socket() as check:
        assert check.connect_ex(("127.0.0.1", 9090)) != 0, "Existing Burp API: refusing to touch it"
    directory = OUTPUT / str(time.time_ns())
    directory.mkdir(parents=True)
    profile = directory / "profile"
    prefs = profile / ".java/.userPrefs/burp"
    prefs.mkdir(parents=True)
    existing = ET.parse(WORKSTATION / "profile/.java/.userPrefs/burp/prefs.xml").getroot()
    eula = next(node for node in existing if node.get("key") == "burp.eula")
    root = ET.Element("map", {"MAP_XML_VERSION": "1.0"})
    root.append(eula)
    (prefs / "prefs.xml").write_bytes(
        b'<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
        b'<!DOCTYPE map SYSTEM "http://java.sun.com/dtd/preferences.dtd">\n'
        + ET.tostring(root, encoding="UTF-8")
    )
    project = directory / "project.json"
    project.write_text(json.dumps({"proxy": {"request_listeners": []}, "project_options": {
        "connections": {"socks_proxy": {"use_proxy": False, "use_user_options": False}}}}))
    (directory / "data").mkdir()
    (directory / "tmp").mkdir()
    env = dict(os.environ)
    env.pop("REBURP_ENABLE_SHELL", None)
    java = WORKSTATION / "runtime/jdk-25.0.5.1+2-jre/bin/java"
    args = [str(java), "-Xms128m", "-Xmx1g", "-Djava.awt.headless=true",
        f"-Duser.home={profile}", f"-Djava.io.tmpdir={directory / 'tmp'}",
        "-jar", str(WORKSTATION / "burp.jar"), "--disable-auto-update", "--use-defaults",
        f"--data-dir={directory / 'data'}", f"--config-file={project}",
        f"--user-config-file={WORKSTATION / 'user.json'}"]
    proc = None
    try:
        with (directory / "burp.log").open("wb") as log:
            proc = subprocess.Popen(args, env=env, stdout=log, stderr=subprocess.STDOUT)
        end = time.monotonic() + 45
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"Isolated Burp exited {proc.returncode}; see {directory / 'burp.log'}")
            try:
                _, status = call_api("GET", "/api/status", timeout=1)
                break
            except (OSError, urllib.error.URLError):
                if time.monotonic() >= end:
                    raise TimeoutError(f"Isolated Burp startup; see {directory / 'burp.log'}")
                time.sleep(.25)
        assert status["extension_version"] == "1.1.20"
        assert call_api("GET", "/api/utils/shell/status")[1]["enabled"] is False
        event("burp_ready", status=status)
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), App) as app, \
                SocksServer(("127.0.0.1", 0), Socks) as socks:
            socks.app_port = app.server_port
            threading.Thread(target=app.serve_forever, daemon=True).start()
            threading.Thread(target=socks.serve_forever, daemon=True).start()
            caller = original_call()
            for name, headers in [("plain", None), ("close", {"Connection": "close"})]:
                body = {"host": "127.0.0.1", "port": app.server_port, "use_https": False,
                        "method": "GET", "path": "/" + name, "redirect_mode": "NEVER", "timeout_ms": 10000}
                if headers:
                    body["headers"] = headers
                start = time.monotonic()
                code, result = caller("POST", "/api/http/send", body=body, accept_error=True)
                event("api_response", case=name, elapsed=time.monotonic()-start, code=code, result=result)
                assert code == result["status"] == 200
                assert result["response"].endswith("synthetic-response:/" + name)
            settings = {"use_proxy": True, "host": "127.0.0.1", "port": socks.server_address[1],
                        "use_user_options": False, "dns_over_socks": False, "username": "", "password": ""}
            call_api("PUT", "/api/config/project", {"json": {"project_options": {"connections": {"socks_proxy": settings}}}})
            body = {"host": "127.0.0.1", "port": app.server_port, "use_https": False,
                    "method": "GET", "path": "/delayed-original", "redirect_mode": "NEVER", "timeout_ms": 10000}
            start = time.monotonic()
            try:
                code, result = caller("POST", "/api/http/send", body=body, accept_error=True,
                    end=datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=25))
                event("api_response", case="delayed-original", elapsed=time.monotonic()-start, code=code, result=result)
            except Exception as exc:
                event("api_error", case="delayed-original", elapsed=time.monotonic()-start, error=type(exc).__name__, detail=str(exc))
            time.sleep(3)
            if mode == "verify":
                old = [e for e in EVENTS if e.get("case") == "delayed-original"]
                assert len(old) == 1 and old[0]["kind"] == "api_error" and old[0]["error"] == "TimeoutError"
                assert 14 <= old[0]["elapsed"] < 17
                body["path"] = "/delayed-repaired"
                request_file = directory / "request.json"
                request_file.write_text(json.dumps(body))
                result_file = directory / "response.json"
                command = [sys.executable, str(Path(__file__).with_name("burp_response.py")),
                           "--request-file", str(request_file), "--output", str(result_file), "--deadline",
                           (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=25)).isoformat()]
                completed = subprocess.run(command, timeout=30, capture_output=True, text=True)
                result = json.loads(result_file.read_text())
                event("repaired_response", exit=completed.returncode, record=result)
                assert completed.returncode == 0, completed.stderr
                assert result["response_received"] and result["api_status"] == result["result"]["status"] == 200
                assert result["result"]["response"].endswith("synthetic-response:/delayed-repaired")
                assert 15 < result["elapsed_seconds"] < 25
                assert not result["retried"]
                count = len([e for e in EVENTS if e["kind"] == "app_request"])
                command[command.index("--output") + 1] = str(directory / "expired.json")
                command[-1] = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=1)).isoformat()
                completed = subprocess.run(command, timeout=5, capture_output=True, text=True)
                expired = json.loads((directory / "expired.json").read_text())
                assert completed.returncode == 1 and expired["error_type"] == "RuntimeError"
                assert not expired["response_received"] and not expired["retried"]
                assert count == len([e for e in EVENTS if e["kind"] == "app_request"])
                event("expired_deadline_rejected", record=expired)
                body["path"] = "/delayed-original-again"
                start = time.monotonic()
                try:
                    caller("POST", "/api/http/send", body=body, accept_error=True,
                           end=datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=25))
                    raise AssertionError("Original caller unexpectedly passed")
                except TimeoutError:
                    event("original_repeated_failure", elapsed=time.monotonic()-start)
                time.sleep(3)
                paths = [e["path"] for e in EVENTS if e["kind"] == "app_request"]
                assert paths == ["/plain", "/close", "/delayed-original", "/delayed-repaired", "/delayed-original-again"]
                settings["use_proxy"] = False
                call_api("PUT", "/api/config/project", {"json": {"project_options": {"connections": {"socks_proxy": settings}}}})
                with socket.socket() as refused:
                    refused.bind(("127.0.0.1", 0))
                    body.update(port=refused.getsockname()[1], path="/refused")
                    request_file.write_text(json.dumps(body))
                    command[command.index("--output") + 1] = str(directory / "refused.json")
                    command[-1] = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=25)).isoformat()
                    completed = subprocess.run(command, timeout=30, capture_output=True, text=True)
                    failed = json.loads((directory / "refused.json").read_text())
                    assert completed.returncode == 1 and failed["response_received"]
                    assert failed["api_status"] == 502 and failed["result"]["error"]
                    assert not failed["retried"]
                    event("refused_connection_recorded", record=failed)
                event("source_identity", sha256=hashlib.sha256(Path(__file__).with_name("burp_response.py").read_bytes()).hexdigest())
            app.shutdown()
            socks.shutdown()
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        (directory / "events.json").write_text(json.dumps(EVENTS, indent=2) + "\n")
        for owned in ("profile", "data", "tmp"):
            shutil.rmtree(directory / owned)
        print(json.dumps({"evidence": str(directory), "events": EVENTS}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["inspect", "diagnose", "verify"])
    parser.add_argument("--workstation", type=Path, required=True, help="Installed Burp workstation with JARs, runtime and accepted profile")
    parser.add_argument("--original-caller", type=Path, required=True, help="Retained Python caller containing the original call function")
    parser.add_argument("--timeout-record", type=Path, required=True, help="Retained failed API call record")
    parser.add_argument("--output-dir", type=Path, required=True, help="Private on-disk diagnostic evidence directory")
    args = parser.parse_args()
    WORKSTATION, ORIGINAL, TIMEOUT_RECORD, OUTPUT = args.workstation, args.original_caller, args.timeout_record, args.output_dir
    mode = args.mode
    inspect() if mode == "inspect" else run(mode)
