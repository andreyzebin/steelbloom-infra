#!/usr/bin/python3
"""Restricted SSH entry point for graceful Steelbloom power-off."""
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time

ENTRY = "/usr/local/libexec/steelbloom-poweroff"
SOCKET = "/run/steelbloom-power/gpu.sock"
COMMAND = (
    "/usr/bin/sudo", "-n", "/usr/bin/systemctl", "--no-ask-password",
    "--check-inhibitors=auto", "poweroff",
)
REQUEST = re.compile(r"shutdown ([a-zA-Z0-9_-]{1,64}) ([a-f0-9-]{36})")


def exchange(stream, message):
    stream.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
    stream.flush()
    line = stream.readline(1025)
    if len(line) > 1024 or not line.endswith(b"\n"):
        raise OSError("Invalid power handshake frame")
    result = json.loads(line)
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        raise OSError("Invalid power handshake response")
    return result


def poweroff(stream, operation_id, boot_id):
    result = exchange(stream, {"action": "prepare", "operation_id": operation_id, "boot_id": boot_id})
    if not result["ok"]:
        return result
    if result.get("state") != "prepared" or result.get("boot_id") != boot_id or result.get("operation_id") != operation_id:
        raise OSError("Unexpected prepared operation")
    token = result.get("token")
    if not isinstance(token, str) or not 16 <= len(token) <= 256:
        raise OSError("Missing power grant")
    deadline = time.clock_gettime(time.CLOCK_BOOTTIME) + 10
    result = exchange(stream, {"action": "commit", "token": token})
    if not result["ok"]:
        return result
    if result.get("state") != "committed" or result.get("boot_id") != boot_id or result.get("operation_id") != operation_id:
        raise OSError("Unexpected committed operation")
    if time.clock_gettime(time.CLOCK_BOOTTIME) >= deadline:
        exchange(stream, {"action": "rollback"})
        return {"ok": False, "code": "expired"}
    try:
        completed = subprocess.run(COMMAND, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, text=True, errors="replace", timeout=15)
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": "outcome_unknown"}
    except OSError:
        exchange(stream, {"action": "rollback"})
        return {"ok": False, "code": "poweroff_unavailable"}
    if completed.returncode < 0:
        return {"ok": False, "code": "outcome_unknown"}
    if completed.returncode:
        exchange(stream, {"action": "rollback"})
        detail = completed.stderr.strip()[:1600]
        print(f"Power-off refused (exit {completed.returncode}): {detail or 'no diagnostic'}",
              file=sys.stderr, flush=True)
        return {"ok": False, "code": "poweroff_refused"}
    exchange(stream, {"action": "accepted"})
    return {"ok": True, "state": "accepted", "operation_id": operation_id}


def main():
    original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    command = REQUEST.fullmatch(original)
    if sys.argv[1:] != ["-c", ENTRY] or not command:
        return {"ok": False, "code": "forbidden"}
    with socket.socket(socket.AF_UNIX) as gate:
        gate.settimeout(20)
        gate.connect(SOCKET)
        _, uid, _ = struct.unpack("3i", gate.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.stat(os.path.dirname(SOCKET), follow_symlinks=False).st_uid:
            return {"ok": False, "code": "forbidden"}
        with gate.makefile("rwb") as stream:
            return poweroff(stream, *command.groups())


if __name__ == "__main__":
    try:
        reply = main()
    except (KeyError, OSError, ValueError):
        reply = {"ok": False, "code": "gate_unavailable_or_outcome_unknown"}
    print(json.dumps(reply, separators=(",", ":")), flush=True)
    sys.exit(0 if reply["ok"] else 1)
