#!/usr/bin/python3
"""Periodic request to the existing, restricted server-side power gate."""
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

ENTRY = "/usr/local/libexec/steelbloom-poweroff"
BOOT = Path("/proc/sys/kernel/random/boot_id")


def main():
    key = "auto-" + uuid4().hex
    env = dict(os.environ, SSH_ORIGINAL_COMMAND=f"shutdown {key} {BOOT.read_text().strip()}")
    run = subprocess.run([ENTRY, "-c", ENTRY], env=env, capture_output=True, text=True, timeout=40)
    result = json.loads(run.stdout)
    if result.get("ok"):
        print("Steelbloom idle shutdown accepted")
    elif result.get("code") == "poweroff_refused":
        print(run.stderr.strip() or "Steelbloom idle shutdown refused", file=sys.stderr)
    elif result.get("code") not in {"not_idle", "busy", "unavailable"}:
        raise SystemExit(f"Idle shutdown gate returned {result.get('code', 'unknown')}")


if __name__ == "__main__":
    main()
