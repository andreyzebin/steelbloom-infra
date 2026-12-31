"""Boot-scoped shutdown admission for the dedicated local SSH helper.

No privileged commands run here. A single authenticated socket owns one
prepare/commit/result exchange. A lost result after commit is fail-closed.
"""
from contextlib import closing, contextmanager, suppress
import json
import os
from pathlib import Path
import pwd
import secrets
import socket
import socketserver
import stat
import struct
from threading import Thread
import time
import uuid

import job_store
from model_api import take_exclusive

SOCKET = Path("/run/steelbloom-power/gpu.sock")
ACCOUNT = "steelbloom-power"
TOKEN_SECONDS = 10
RESULT_SECONDS = 30
PEER = struct.Struct("3i")


def boot_id():
    return str(uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))


def recover(db):
    # Only at startup under worker.lock. No previous connection can still commit.
    with db:
        db.execute("DELETE FROM power_drains WHERE boot_id != ?", (boot_id(),))
        db.execute("UPDATE power_drains SET state='rolled_back' WHERE state='prepared'")


class Refusal(Exception):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code


def receive(conn, deadline):
    data = bytearray()
    while len(data) < 1024:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refusal("expired", "Request expired")
        conn.settimeout(remaining)
        try:
            part = conn.recv(1024 - len(data))
        except TimeoutError:
            raise Refusal("expired", "Request expired") from None
        if not part:
            raise ConnectionError()
        data.extend(part)
        if b"\n" in part:
            if data.count(b"\n") == 1 and data.endswith(b"\n"):
                try:
                    message = json.loads(data.decode("utf-8"))
                    if isinstance(message, dict):
                        return message
                except (ValueError, RecursionError):
                    pass
            break
    raise Refusal("invalid_request", "Expected one JSON line")


def send(conn, **fields):
    conn.settimeout(2)
    conn.sendall(json.dumps(fields).encode() + b"\n")


def prepare(db, operation, boot):
    # Submit takes the same SQLite writer lock. No job can cross this boundary.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM power_drains WHERE operation_id=?", (operation,)).fetchone():
            raise Refusal("already_used", "Operation already attempted")
        if job_store.draining(db):
            raise Refusal("busy", "Shutdown already in progress")
        if db.execute("SELECT 1 FROM jobs WHERE state NOT IN ('succeeded','failed','cancelled')").fetchone():
            raise Refusal("busy", "GPU job pending")
        if db.execute("SELECT 1 FROM side_turns WHERE state IN ('waiting','ready','streaming')").fetchone():
            raise Refusal("busy", "Interactive request pending")
        db.execute("INSERT INTO power_drains VALUES (?, ?, 'prepared')", (operation, boot))


def transition(db, operation, before, after):
    with db:
        if db.execute("UPDATE power_drains SET state=? WHERE operation_id=? AND state=?",
                      (after, operation, before)).rowcount != 1:
            raise Refusal("unavailable", "Shutdown admission changed")
    print(f"Shutdown {operation}: {before} -> {after}", flush=True)


def check(server, boot):
    if server.quiescing.is_set():
        raise Refusal("unavailable", "Scheduler is updating")
    if boot != boot_id():
        raise Refusal("boot_mismatch", "Server boot changed")
    if server.idle() is not True:
        raise Refusal("busy", "GPU engine not idle")


def exchange(server, conn):
    _, uid, _ = PEER.unpack(conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEER.size))
    if uid != server.uid:
        raise Refusal("forbidden", "Unauthorized peer")
    request = receive(conn, time.monotonic() + 5)
    operation = request.get("operation_id")
    boot = request.get("boot_id")
    if (set(request) != {"action", "operation_id", "boot_id"} or request["action"] != "prepare"
            or not isinstance(operation, str) or not job_store.JOB_ID.fullmatch(operation)):
        raise Refusal("invalid_request", "Expected prepare with operation and boot IDs")
    if boot != boot_id():
        raise Refusal("boot_mismatch", "Server boot changed")
    with closing(server.connect_db()) as db, (server.state / "inference.lock").open("a") as lease:
        if not take_exclusive(lease, 0):
            raise Refusal("busy", "GPU or inference stream active")
        if operation.startswith("auto-") and not server.auto_idle(db):
            raise Refusal("not_idle", "Automatic shutdown idle period has not elapsed")
        prepare(db, operation, boot)
        committed = False
        try:
            check(server, boot)
            token = secrets.token_hex(32)
            deadline = time.monotonic() + TOKEN_SECONDS
            # Include time suspended even though socket timeouts use a monotonic clock.
            expires = time.clock_gettime(time.CLOCK_BOOTTIME) + TOKEN_SECONDS
            send(conn, ok=True, state="prepared", token=token, operation_id=operation, boot_id=boot)
            message = receive(conn, deadline)
            if message != {"action": "commit", "token": token}:
                raise Refusal("invalid_request", "Expected commit for this connection")
            check(server, boot)
            if operation.startswith("auto-") and not server.auto_idle(db):
                raise Refusal("not_idle", "New work arrived during automatic shutdown admission")
            if time.clock_gettime(time.CLOCK_BOOTTIME) >= expires:
                raise Refusal("expired", "Permission expired")
            # Persist BEFORE acknowledging. A crash here must never reopen the GPU.
            transition(db, operation, "prepared", "committed")
            committed = True
        finally:
            if not committed:
                transition(db, operation, "prepared", "rolled_back")
        # A stalled SQLite commit must not hand out an expired grant.
        if time.clock_gettime(time.CLOCK_BOOTTIME) >= expires or server.quiescing.is_set():
            transition(db, operation, "committed", "rolled_back")
            raise Refusal("expired", "Permission expired")
        send(conn, ok=True, state="committed", operation_id=operation, boot_id=boot)
        result = receive(conn, time.monotonic() + RESULT_SECONDS)
        if result == {"action": "accepted"}:
            state = "accepted"
        elif result == {"action": "rollback"}:
            state = "rolled_back"
        else:
            raise Refusal("invalid_request", "Expected accepted or rollback")
        transition(db, operation, "committed", state)
        lease.close()
        send(conn, ok=True, state=state)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            exchange(self.server, self.request)
            return
        except Refusal as exc:
            code, reason = exc.code, str(exc)
            if code != "not_idle":
                print(f"Shutdown declined: {code} ({reason})", flush=True)
        except Exception as exc:
            code, reason = "unavailable", "Cannot verify shutdown safety"
            print(f"Shutdown admission failed: {type(exc).__name__}", flush=True)
        with suppress(OSError):
            send(self.request, ok=False, code=code, reason=reason)


def listener(state, connect, quiescing, idle, auto_idle):
    account = pwd.getpwnam(ACCOUNT)
    directory = SOCKET.parent.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or stat.S_IMODE(directory.st_mode) != 0o2710
            or directory.st_uid != os.geteuid() or directory.st_gid != account.pw_gid
            or account.pw_uid in (0, os.geteuid())):
        raise PermissionError("Unsafe power socket directory or account")
    # Only the scheduler user can write this directory. worker.lock excludes a live peer.
    with suppress(FileNotFoundError):
        old = SOCKET.lstat()
        if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
            raise PermissionError("Unexpected power socket path")
        SOCKET.unlink()
    server = socketserver.ThreadingUnixStreamServer(str(SOCKET), Handler)
    try:
        if SOCKET.lstat().st_gid != account.pw_gid:
            raise PermissionError("Socket did not inherit the power group")
        SOCKET.chmod(0o660)
        server.uid, server.state = account.pw_uid, state
        server.connect_db, server.quiescing, server.idle = connect, quiescing, idle
        server.auto_idle = auto_idle
        return server
    except Exception:
        server.server_close()
        SOCKET.unlink(missing_ok=True)
        raise


@contextmanager
def serve(state, connect, quiescing, idle, auto_idle=lambda db: False):
    try:
        server = listener(state, connect, quiescing, idle, auto_idle)
    except (KeyError, OSError) as exc:
        # Power management is optional and installed by a separate playbook.
        print(f"Shutdown socket disabled: {type(exc).__name__}", flush=True)
        yield
        return
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            quiescing.set()
            server.shutdown()
            thread.join()
            SOCKET.unlink(missing_ok=True)
