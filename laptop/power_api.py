#!/usr/bin/env python3
"""Local operator power API, reachable only through a private Unix socket."""
import argparse
from contextlib import closing
import fcntl
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import socket
from socketserver import ThreadingMixIn, UnixStreamServer
import sqlite3
import stat
import struct
import subprocess
from threading import Thread
import time
import uuid

from cudy_discovery import CudyDiscovery

BASE = "/api/v1/power"
KEY = re.compile(r"[a-zA-Z0-9_-]{1,64}")
BOOT_ID = re.compile(r"[a-f0-9-]{36}")


class PowerError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


class Controller:
    def __init__(self, config):
        self.config = config
        self.database = config.state / "operations.sqlite3"
        self.discovery = (CudyDiscovery(config.source, config.discovery_subnet, config.router_mac,
                                        config.ssh_port, config.host)
                          if getattr(config, "router_mac", None) else None)
        with closing(self.connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, action TEXT NOT NULL, state TEXT NOT NULL,
                    detail TEXT, updated REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_power_operation
                ON operations ((1)) WHERE state='pending'
            """)
            db.execute("""
                UPDATE operations SET state='unknown',detail='controller_restarted'
                WHERE state='pending'
            """)

    def connect(self):
        db = sqlite3.connect(self.database, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def advance(self, key, state, detail):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE operations SET state=?,detail=?,updated=? WHERE id=?",
                       (state, detail, time.time(), key))

    def submit(self, key, action):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()
            if existing is not None:
                if existing["action"] != action:
                    raise PowerError(409, "idempotency_conflict", "This key identifies another operation")
                return dict(existing), False
            if db.execute("SELECT 1 FROM operations WHERE state='pending'").fetchone():
                raise PowerError(409, "power_operation_pending", "A power operation is already in progress")
            record = {"id": key, "action": action, "state": "pending", "detail": None, "updated": time.time()}
            db.execute("INSERT INTO operations VALUES (:id,:action,:state,:detail,:updated)", record)
        Thread(target=self.execute, args=(key, action), daemon=True).start()
        return record, True

    def operation(self, key=None):
        with closing(self.connect()) as db:
            if key is None:
                row = db.execute("SELECT * FROM operations ORDER BY updated DESC LIMIT 1").fetchone()
            else:
                row = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()
            return dict(row) if row else None

    def ssh(self, user, identity, *command, timeout):
        host = self.discovery.resolve() if self.discovery else self.config.host
        if host is None:
            raise OSError("Cudy was not found on the configured link")
        argv = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", "ControlPath=none", "-o", "ConnectTimeout=3",
                "-p", str(self.config.ssh_port), "-i", str(identity)]
        if self.config.host_key_alias:
            argv += ["-o", f"HostKeyAlias={self.config.host_key_alias}"]
        return subprocess.run([*argv, f"{user}@{host}", *command],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)

    def observe(self):
        try:
            result = self.ssh(self.config.observer_user, self.config.observer_key,
                              "cat", "/proc/sys/kernel/random/boot_id", timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        boot = result.stdout.strip()
        return boot if result.returncode == 0 and BOOT_ID.fullmatch(boot) else None

    def wake(self):
        if self.observe():
            return "succeeded", "already_online"
        destination = self.discovery.resolve() if self.discovery else self.config.broadcast
        if destination is None:
            return "failed", "wake_router_not_found"
        packet = b"\xff" * 6 + bytes.fromhex(self.config.mac.replace(":", "")) * 16
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as network:
            network.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            network.bind((self.config.source, 0))
            network.sendto(packet, (destination, 9))
            attempted = {destination}
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline:
                if self.observe():
                    return "succeeded", "ssh_verified"
                if self.discovery:
                    current = self.discovery.resolve()
                    if current and current not in attempted:
                        network.sendto(packet, (current, 9))
                        attempted.add(current)
                time.sleep(2)
        return "unknown", "wake_sent_ssh_not_verified"

    def shutdown_host(self, key):
        boot = self.observe()
        if not boot:
            return "failed", "host_not_verified"
        try:
            result = self.ssh("steelbloom-power", self.config.operator_public_key,
                              "shutdown", key, boot, timeout=50)
            answer = json.loads(result.stdout)
            if not isinstance(answer, dict):
                return "unknown", "unexpected_ssh_response"
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return "unknown", "shutdown_not_acknowledged"
        if not answer.get("ok"):
            code = answer.get("code")
            known = {"busy", "boot_mismatch", "forbidden", "unavailable", "expired",
                     "poweroff_refused", "poweroff_unavailable", "already_used"}
            return ("failed", code) if isinstance(code, str) and code in known else ("unknown", "shutdown_not_acknowledged")
        if answer.get("state") != "accepted" or answer.get("operation_id") != key:
            return "unknown", "unexpected_ssh_response"
        deadline = time.monotonic() + 40
        missed = 0
        while time.monotonic() < deadline:
            current = self.observe()
            if current and current != boot:
                return "succeeded", "different_boot_observed_after_shutdown"
            missed = 0 if current else missed + 1
            if missed >= 2:
                return "succeeded", "ssh_unreachable_after_accepted_shutdown"
            time.sleep(2)
        return "unknown", "shutdown_accepted_host_still_reachable"

    def execute(self, key, action):
        try:
            state, detail = self.wake() if action == "wake" else self.shutdown_host(key)
        except (OSError, ValueError):
            state, detail = "failed", "power_transport_error"
        self.advance(key, state, detail)


def create_server(path, controller):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(8)

        def emit(self, status, data, *, location=None, problem=False):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/problem+json" if problem else "application/json")
            self.send_header("Content-Length", str(len(body)))
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            _, uid, _ = struct.unpack("3i", self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != os.getuid() or self.headers.get("Host") != "localhost" or self.headers.get("Origin") is not None:
                raise PowerError(403, "local_operator_required", "Connect through the private Unix socket")

        def do_GET(self):
            self.dispatch()

        def do_POST(self):
            self.dispatch()

        def dispatch(self):
            try:
                self.allowed()
                self.route()
            except PowerError as error:
                self.emit(error.status, {"type":"about:blank", "status":error.status,
                          "title":HTTPStatus(error.status).phrase, "code":error.code,
                          "detail":str(error)}, problem=True)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def route(self):
            if self.command == "GET":
                if self.path == BASE + "/target":
                    if controller.discovery is None:
                        self.emit(200, {"host": None})
                    elif host := controller.discovery.resolve():
                        self.emit(200, {"host": host})
                    else:
                        raise PowerError(503, "wake_router_not_found", "Cudy was not found on the configured link")
                    return
                if self.path == BASE:
                    self.emit(200, {"reachable": controller.observe() is not None,
                                    "operation": controller.operation()})
                    return
                key = self.path.removeprefix(BASE + "/operations/")
                if self.path.startswith(BASE + "/operations/") and KEY.fullmatch(key):
                    item = controller.operation(key)
                    if item is not None:
                        self.emit(200, item)
                        return
            action = self.path.removeprefix(BASE + "/")
            if self.command == "POST" and action in ("wake", "shutdown") and self.path == f"{BASE}/{action}":
                if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length", "0") != "0":
                    raise PowerError(400, "unexpected_body", "Send an empty request body")
                keys = self.headers.get_all("Idempotency-Key", [])
                if len(keys) != 1 or not KEY.fullmatch(keys[0]):
                    raise PowerError(400, "invalid_idempotency_key", "Supply one valid Idempotency-Key")
                data, created = controller.submit(keys[0], action)
                self.emit(202 if created else 200, data, location=f"{BASE}/operations/{keys[0]}")
                return
            raise PowerError(404, "route_not_found", "Unknown power endpoint")

        def log_message(self, *_):
            pass

    class Server(ThreadingMixIn, UnixStreamServer):
        daemon_threads = True

    return Server(str(path), Handler)


def main():
    os.umask(0o077)
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    info = runtime.lstat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077 or not stat.S_ISDIR(info.st_mode):
        raise SystemExit("Expected a private user runtime directory")
    local_env = Path(__file__).resolve().parents[1] / ".env"
    settings = {}
    if local_env.is_file():
        for line in local_env.read_text().splitlines():
            if line.lstrip().startswith("STEELBLOOM_POWER_"):
                name, value = line.split("=", 1)
                settings[name.strip()] = "".join(shlex.split(value, comments=True))
    settings.update(os.environ)
    parser = argparse.ArgumentParser()
    for flag, kind in (("mac", str), ("host", ipaddress.IPv4Address),
                       ("source", ipaddress.IPv4Address), ("broadcast", ipaddress.IPv4Address),
                       ("observer-user", str)):
        suffix = "USER" if flag == "observer-user" else flag.upper()
        value = settings.get(f"STEELBLOOM_POWER_{suffix}")
        parser.add_argument(f"--{flag}", default=value, type=kind, required=not value)
    parser.add_argument("--observer-key", type=Path, default=Path.home() / ".ssh/id_ed25519")
    parser.add_argument("--operator-public-key", type=Path, default=Path.home() / ".ssh/steelbloom-power.pub")
    parser.add_argument("--ssh-port", type=int, default=settings.get("STEELBLOOM_POWER_SSH_PORT", "22"))
    parser.add_argument("--host-key-alias", default=settings.get("STEELBLOOM_POWER_HOST_KEY_ALIAS"))
    parser.add_argument("--router-mac", default=settings.get("STEELBLOOM_POWER_ROUTER_MAC"))
    parser.add_argument("--discovery-subnet", type=ipaddress.IPv4Network,
                        default=settings.get("STEELBLOOM_POWER_DISCOVERY_SUBNET"))
    config = parser.parse_args()
    if bool(config.router_mac) != bool(config.discovery_subnet):
        parser.error("Provide both a discovery subnet and a router MAC")
    if config.router_mac:
        if not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", config.router_mac):
            parser.error("Expected a colon-separated router MAC")
        if config.discovery_subnet.prefixlen < 24 or config.source not in config.discovery_subnet:
            parser.error("Expected a directly connected /24 or smaller containing the source address")
        if not config.host_key_alias:
            parser.error("Configure a fixed SSH host key alias for a discoverable router")
    if not 1 <= config.ssh_port <= 65535:
        parser.error("Expected an SSH port between 1 and 65535")
    if config.host_key_alias and not re.fullmatch(r"[a-zA-Z0-9._:-]{1,253}", config.host_key_alias):
        parser.error("Expected a single SSH host key alias")
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", config.mac):
        parser.error("Expected a colon-separated MAC address")
    if config.operator_public_key.suffix != ".pub":
        parser.error("Provide a public key, so SSH uses a separately unlocked agent")
    config.source = str(config.source)
    config.broadcast = str(config.broadcast)
    config.state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "steelbloom-power"
    config.state.mkdir(parents=True, exist_ok=True)
    path = runtime / "steelbloom-power.sock"
    with (runtime / "steelbloom-power.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.is_socket():
            path.unlink()
        controller = Controller(config)
        try:
            with create_server(path, controller) as server:
                path.chmod(0o600)
                server.serve_forever()
        finally:
            if path.is_socket():
                path.unlink()


if __name__ == "__main__":
    main()
