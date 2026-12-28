"""Single-process ComfyUI supervisor and local NVIDIA checkpoint client (Linux)."""
import argparse
import ctypes
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

COMMANDS = ("status", "pause", "resume")
STATES = ("running", "locked", "checkpointed")
PR_SET_PTRACER = 0x59616D61


def socket_path():
    path = os.getenv("STEELBLOOM_COMFY_SOCKET")
    if path:
        return Path(path)
    runtime = os.getenv("XDG_RUNTIME_DIR")
    if not runtime:
        raise RuntimeError("Missing XDG_RUNTIME_DIR")
    return Path(runtime) / "steelbloom-comfy" / "checkpoint.sock"


def receive(conn, deadline):
    data = bytearray()
    while len(data) < 2048:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Checkpoint socket deadline expired")
        conn.settimeout(remaining)
        chunk = conn.recv(2048 - len(data))
        if not chunk:
            break
        data.extend(chunk)
        if b"\n" in data:
            if data.endswith(b"\n"):
                try:
                    message = json.loads(data)
                    if isinstance(message, dict):
                        return message
                except (ValueError, RecursionError):
                    pass
            break
    raise RuntimeError("Invalid checkpoint message")


def send(conn, message):
    conn.sendall(json.dumps(message).encode() + b"\n")


def checkpoint_request(command, *, pid=None, start_ticks=None, timeout=90):
    """Send one request. After transport failures query status before retrying."""
    if command not in COMMANDS or not 0 < timeout <= 90:
        raise RuntimeError("Expected status/pause/resume and timeout of up to 90 seconds")
    if command != "status" and (type(pid) is not int or pid <= 0):
        raise RuntimeError("An owned ComfyUI PID is required")
    deadline = time.monotonic() + timeout
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(timeout)
            conn.connect(str(socket_path()))
            send(conn, {"command": command, "pid": pid, "start_ticks": start_ticks, "deadline": deadline})
            result = receive(conn, deadline)
    except OSError as exc:
        raise RuntimeError(f"ComfyUI checkpoint socket: {exc}") from exc
    if result.get("ok") is not True:
        raise RuntimeError(result.get("error", "ComfyUI checkpoint failed"))
    if (result.get("state") not in STATES or type(result.get("pid")) is not int
            or type(result.get("start_ticks")) is not int):
        raise RuntimeError("Invalid ComfyUI checkpoint response")
    return result


def start_comfy(argv):
    # Only the supervisor and its descendants (the NVIDIA CLI) get Yama's
    # permission. This wrapper is single-threaded, including at fork time.
    supervisor = os.getpid()
    libc = ctypes.CDLL(None, use_errno=True)

    def authorize_parent():
        if os.getppid() != supervisor or libc.prctl(PR_SET_PTRACER, supervisor, 0, 0, 0) != 0:
            os._exit(126)

    return subprocess.Popen(argv, preexec_fn=authorize_parent)


class Controller:
    def __init__(self, child, binary):
        self.child = child
        self.binary = binary
        # /proc stat field 22, after '(comm)' which may itself contain ')'.
        self.start_ticks = int(Path(f"/proc/{child.pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[19])
        self.stopping = False

    def invoke(self, action, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or self.stopping:
            raise RuntimeError("Checkpoint deadline expired or supervisor stopping")
        if self.child.poll() is not None:
            raise RuntimeError("ComfyUI exited")
        # Only this event loop reaps our child, so its PID cannot be reused
        # between the poll above and completion of the helper.
        args = ["--get-state"] if action == "status" else ["--action", action]
        if action == "lock":
            args.extend(["--timeout", "3000"])
        try:
            result = subprocess.run(
                [self.binary, *args, "--pid", str(self.child.pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=min(remaining, 8 if action in ("status", "lock") else 65),
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"NVIDIA {action} timed out; check status") from exc
        except OSError as exc:
            raise RuntimeError(f"Cannot run NVIDIA {action} (errno {exc.errno})") from exc
        if result.returncode:
            raise RuntimeError(f"NVIDIA {action} exited {result.returncode}; check status")
        if action == "status":
            state = result.stdout.strip().decode("ascii", "replace")
            if state not in STATES:
                raise RuntimeError("Unknown NVIDIA checkpoint state")
            return state

    def handle(self, message):
        command = message.get("command")
        pid, ticks = message.get("pid"), message.get("start_ticks")
        if command not in COMMANDS:
            raise RuntimeError("Invalid checkpoint command")
        if command != "status" or pid is not None:
            if type(pid) is not int or pid != self.child.pid:
                raise RuntimeError("ComfyUI PID mismatch")
        if ticks is not None and (type(ticks) is not int or ticks != self.start_ticks):
            raise RuntimeError("ComfyUI process identity changed")
        deadline = message.get("deadline")
        now = time.monotonic()
        if type(deadline) not in (float, int) or not now < deadline <= now + 90:
            raise RuntimeError("Invalid or expired checkpoint deadline")

        # Reconcile from the driver on every request. In particular, a retry
        # after losing an acknowledgement must never toggle the process back.
        state = self.invoke("status", deadline)
        transitions = {
            "status": (),
            "pause": (("running", "lock", "locked"), ("locked", "checkpoint", "checkpointed")),
            "resume": (("checkpointed", "restore", "locked"), ("locked", "unlock", "running")),
        }
        for before, action, after in transitions[command]:
            if state == before:
                self.invoke(action, deadline)
                state = self.invoke("status", deadline)
                if state != after:
                    raise RuntimeError(f"NVIDIA {action} returned unexpected state {state}")
        return {"ok": True, "pid": self.child.pid, "start_ticks": self.start_ticks, "state": state}

    def stop(self, *_):
        self.stopping = True

    def run(self, listener):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        listener.settimeout(.5)
        while self.child.poll() is None:
            if self.stopping:
                # Never restore into a GPU which may now belong to Qwen. A
                # suspended CUDA call can prevent Python from handling TERM.
                self.child.terminate()
                try:
                    self.child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait()
                return 0
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            with conn:
                _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid():
                    continue
                try:
                    result = self.handle(receive(conn, time.monotonic() + 2))
                except (RuntimeError, OSError) as exc:
                    result = {"ok": False, "error": str(exc)}
                try:
                    conn.settimeout(1)
                    send(conn, result)
                except OSError:
                    pass  # The next client can inspect the actual driver state.
        return self.child.returncode if self.child.returncode >= 0 else 128 - self.child.returncode


def serve(argv):
    path = socket_path()
    binary = os.getenv("STEELBLOOM_CUDA_CHECKPOINT", "")
    if not argv or not os.path.isabs(binary) or not os.access(binary, os.X_OK):
        raise RuntimeError("Provide ComfyUI command and absolute STEELBLOOM_CUDA_CHECKPOINT executable")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = path.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise RuntimeError("Expected private user-owned checkpoint socket directory")
    with path.with_suffix(".lock").open("a") as lock, socket.socket(socket.AF_UNIX) as listener:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.is_socket():
            path.unlink()
        listener.bind(str(path))
        try:
            path.chmod(0o600)
            listener.listen(8)
            return Controller(start_comfy(argv), binary).run(listener)
        finally:
            path.unlink(missing_ok=True)


def main():
    if sys.argv[1:2] == ["serve"]:
        return serve(sys.argv[3:] if sys.argv[2:3] == ["--"] else sys.argv[2:])
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--pid", type=int)
    parser.add_argument("--start-ticks", type=int)
    parser.add_argument("--timeout", type=float, default=90)
    args = parser.parse_args()
    print(json.dumps(checkpoint_request(**vars(args))))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        sys.exit(1)
