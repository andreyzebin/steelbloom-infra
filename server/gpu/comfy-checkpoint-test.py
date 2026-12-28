"""Linux smoke test with a disposable child and fake NVIDIA tool. No GPU needed."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import comfy_checkpoint as bridge


# This stand-in executable is invoked by the supervisor, not by the client.
# Probe Yama permission only on the disposable child. No memory is read.
FAKE = """#!/usr/bin/python3
import os, sys, time
from pathlib import Path

pid = int(sys.argv[sys.argv.index('--pid') + 1])
target = Path('/proc') / str(pid)
assert int((target / 'stat').read_text().split()[3]) == os.getppid()
assert b'steelbloom-test-sleeper' in (target / 'cmdline').read_bytes()
with (target / 'mem').open('rb'):
    pass
state = Path('state')
before = state.read_text()
if '--get-state' in sys.argv:
    print(before)
    sys.exit()
action = sys.argv[sys.argv.index('--action') + 1]
if action == 'lock':
    assert sys.argv[sys.argv.index('--timeout') + 1] == '3000'
if Path('stall').exists() and action == 'checkpoint':
    time.sleep(5)
if Path('fail').exists() and action == 'restore':
    sys.exit('diagnostic-not-for-client')
after = {('running','lock'): 'locked', ('locked','checkpoint'): 'checkpointed',
         ('checkpointed','restore'): 'locked', ('locked','unlock'): 'running'}
state.write_text(after[before, action])
"""


class BridgeTest(unittest.TestCase):
    def test_lifecycle(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "mock-nvidia"
            binary.write_text(FAKE)
            binary.chmod(0o700)
            (root / "state").write_text("running")
            with patch.dict(os.environ, STEELBLOOM_COMFY_SOCKET=str(root / "test.sock"),
                            STEELBLOOM_CUDA_CHECKPOINT=str(binary)):
                service = subprocess.Popen([
                    sys.executable, "-B", bridge.__file__, "serve", "--",
                    sys.executable, "-c", "import time; time.sleep(60)", "steelbloom-test-sleeper",
                ], cwd=root)
                try:
                    self.check_client(root)
                finally:
                    service.terminate()
                    try:
                        service.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        service.kill()
                        service.wait()
                        raise
                self.assertEqual(service.returncode, 0)
                self.assertFalse(bridge.socket_path().exists())

    def check_client(self, root):
        path = bridge.socket_path()
        for _ in range(100):
            if path.exists():
                break
            time.sleep(.05)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        status = bridge.checkpoint_request("status")
        self.assertEqual(status["state"], "running")
        pid, ticks = status["pid"], status["start_ticks"]

        def request(command, timeout=10):
            return bridge.checkpoint_request(command, pid=pid, start_ticks=ticks, timeout=timeout)["state"]

        with self.assertRaisesRegex(RuntimeError, "PID mismatch"):
            bridge.checkpoint_request("pause", pid=pid+1)
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            bridge.checkpoint_request("pause", pid=pid, start_ticks=ticks+1)
        (root / "stall").touch()
        with self.assertRaises(RuntimeError):
            request("pause", timeout=1)
        (root / "stall").unlink()
        self.assertEqual(request("status"), "locked")
        self.assertEqual(request("resume"), "running")
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(request, ["pause"]*4)), ["checkpointed"]*4)
        (root / "fail").touch()
        with self.assertRaisesRegex(RuntimeError, "NVIDIA restore exited") as failure:
            request("resume")
        self.assertNotIn("diagnostic-not-for-client", str(failure.exception))
        (root / "fail").unlink()
        self.assertEqual(request("status"), "checkpointed")
        self.assertEqual(request("resume"), "running")
        self.assertEqual(request("resume"), "running")
        self.assertEqual(request("pause"), "checkpointed")


if __name__ == "__main__":
    unittest.main()
