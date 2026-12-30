"""Loopback action contract, GPU ownership, and recovery without a GPU or systemd."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

import dexter_api
import job_store
import model_api
import worker

MODEL = "dexter-0.8b-int8"
OBS = {"t": 1.2, "state": [.25, .75, 0, 0, 0], "frame": "/9j/2Q=="}
STEP = {"model": MODEL, "instruction": "Locate Save", "observations": [OBS]}

# This executable substitutes the pinned ninfer-serve process, including its auth and readiness.
STUB = r"""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json, os, pathlib, sys
def arg(name):
    return sys.argv[sys.argv.index(name) + 1]
root = pathlib.Path(__file__).parent
assert any(path.resolve() == root / "inference.lock" for path in pathlib.Path("/proc/self/fd").iterdir())
(root / "pid").write_text(str(os.getpid()))
class Handler(BaseHTTPRequestHandler):
    def send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())
    def do_GET(self):
        if self.path == "/health":
            if not (root / "health").exists():
                (root / "health").touch()
                return self.send(503, {"status": "loading"})
            return self.send(200, {"status": "ok"})
        assert self.headers["Authorization"] == "Bearer " + arg("--api-key")
        assert self.path == "/v1/models"
        model = "other" if (root / "wrong").exists() else arg("--model-id")
        self.send(200, {"data": [{"id": model}]})
    def do_POST(self):
        assert self.headers["Authorization"] == "Bearer " + arg("--api-key")
        assert self.path == "/v1/step" and self.headers["Content-Type"] == "application/json"
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        (root / "request").write_text(json.dumps(data))
        if (root / "reject").exists():
            return self.send(400, {"error": {"message": "Unsupported capture size"}})
        self.send(200, {"first_t": 1.23, "rows": [[.4, .2, 0, 0, 0]] * 4,
                        "step_status": "none", "inference_ms": 31, "extra": "private"})
    def log_message(self, *_):
        pass
HTTPServer((arg("--host"), int(arg("--port"))), Handler).serve_forever()
"""


class DexterTest(unittest.TestCase):
    def setUp(self):
        state = self.state = Path(self.enterContext(TemporaryDirectory()))
        binary = state / "ninfer-serve"
        binary.write_text(f"#!{sys.executable}\n" + STUB)
        binary.chmod(0o700)
        weights = state / "weights.ninfer"
        weights.touch()
        (state / "dexter-profile.json").write_text(json.dumps({
            "id": MODEL, "engine_home": str(state), "weights": str(weights),
        }))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.enterContext(patch.object(dexter_api, "PORT", sock.getsockname()[1]))
        self.enterContext(patch.object(worker, "STATE", state))
        self.enterContext(patch.object(model_api, "CHAT_ADDRESS", "127.0.0.1:0"))
        self.chat = True
        self.actions = []
        self.enterContext(patch.object(worker, "active", lambda name: name == worker.CHAT_UNIT and self.chat))
        self.enterContext(patch.object(worker, "unit_identity", return_value="managed"))
        self.enterContext(patch.object(worker, "chat_idle", return_value=True))
        self.enterContext(patch.object(worker, "park_chat_cache", lambda: self.actions.append("park")))
        self.enterContext(patch.object(worker, "unit", self.unit))
        self.ready = self.enterContext(patch.object(worker, "wait_chat_ready"))
        self.db = self.enterContext(closing(job_store.initialize(state)))
        job_store.enable_queue(self.db)
        self.gateway = self.enterContext(model_api.create_server(
            state, lambda: job_store.connect(state), port=0, switch_chat=lambda _: None, run_action=worker.run_dexter))
        thread = Thread(target=self.gateway.serve_forever, kwargs={"poll_interval": .05})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.gateway.shutdown)

    def unit(self, action, name):
        assert name == worker.CHAT_UNIT and dexter_api.recovery_pending(self.state)
        with (self.state / "inference.lock").open("a") as lease:
            assert not model_api.take_shared(lease)
        if action == "start" and (self.state / "pid").exists():
            assert not Path("/proc", (self.state / "pid").read_text()).exists()
        self.actions.append(action)
        self.chat = action == "start"

    def http(self, path=dexter_api.STEP, data=STEP, **headers):
        with closing(HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=5)) as client:
            client.request("POST" if data else "GET", path, json.dumps(data) if data else None,
                           {"Content-Type": "application/json", **headers})
            response = client.getresponse()
            return response.status, json.load(response)

    def test_catalog_and_one_shot(self):
        catalog = self.http("/api/v1/models", None)[1]
        self.assertEqual([item["id"] for item in catalog["actions"]], [MODEL])
        self.assertNotIn(MODEL, [item["id"] for item in self.http("/v1/models", None)[1]["data"]])
        self.assertEqual(self.http("/v1/chat/completions")[0], 404)
        status, result = self.http()
        self.assertEqual(status, 200, result)
        self.assertEqual(set(result), {"model", "rows", "step_status", "first_t", "inference_ms"})
        self.assertEqual(len(result["rows"]), 4)
        sent = json.loads((self.state / "request").read_text())
        self.assertRegex(sent.pop("session_id"), "^[a-f0-9]{32}$")
        self.assertEqual(sent, {"instruction": STEP["instruction"], "observations": STEP["observations"]})
        self.assertEqual(self.actions, ["park", "stop", "start"])
        self.ready.assert_called_once()
        self.assertFalse(dexter_api.recovery_pending(self.state))
        self.assertFalse(self.gateway.dexter_active.is_set())

    def test_invalid_steps_never_park_chat(self):
        for changes in ({"instruction": ""}, {"session_id": "foreign"}, {"instruction": "x" * 1025},
                        {"observations": []}, {"observations": [OBS] * 61},
                        {"observations": [OBS, dict(OBS, t=0)]}, {"observations": [dict(OBS, frame="bad")]},
                        {"observations": [dict(OBS, t=float("nan"))]},
                        {"observations": [dict(OBS, state=[.2, 1, True, 0, 0])]},
                        {"observations": [{"t": 1, "state": OBS["state"]}]}):
            self.assertEqual(self.http(data={**STEP, **changes})[0], 400)
        self.assertEqual(self.http(Origin="https://other.invalid")[0], 403)
        self.assertEqual(self.http(**{"Content-Type": "application/msgpack"})[0], 415)
        self.assertEqual(self.http(**{"Content-Length": str(dexter_api.MAX_BODY + 1)})[0], 413)
        (self.state / "weights.ninfer").unlink()
        self.assertEqual(self.http()[0], 404)
        self.assertEqual(dexter_api.catalog(self.state), [])
        self.assertFalse(self.actions)

    def test_admission_checks_queue_again_after_lock(self):
        with (self.state / "inference.lock").open("a") as lease:
            self.assertTrue(model_api.take_shared(lease))
            self.assertEqual(self.http()[1]["code"], "gpu_busy")
        self.gateway.quiescing.set()
        self.assertEqual(self.http()[1]["code"], "scheduler_updating")
        self.gateway.quiescing.clear()
        with self.db:
            self.db.execute("INSERT INTO power_drains VALUES ('op','boot','prepared')")
        self.assertEqual(self.http()[1]["code"], "power_draining")
        with self.db:
            self.db.execute("DELETE FROM power_drains")
        original = dexter_api.admit

        def queue_after_first_check(state, quiescing):
            original(state, quiescing)
            with closing(job_store.connect(state)) as db:
                job_store.submit(db, "queued", "qwen_image", "test", 0, 100)

        with patch.object(dexter_api, "admit", queue_after_first_check):
            self.assertEqual(self.http()[1]["code"], "gpu_busy")
        self.assertFalse(self.actions)

    def test_wrong_model_does_not_receive_a_frame(self):
        (self.state / "wrong").touch()
        self.assertEqual(self.http()[0], 502)
        self.assertFalse((self.state / "request").exists())
        self.assertEqual(self.actions, ["park", "stop", "start"])

    def test_native_error_with_cold_chat(self):
        self.chat = False
        (self.state / "reject").touch()
        self.assertEqual(self.http()[1]["code"], "invalid_observation")
        self.assertFalse(self.actions)
        self.assertFalse(dexter_api.recovery_pending(self.state))

    def test_restore_failure_blocks_new_admission_until_recovery(self):
        def step(*_):
            status = self.http("/api/v1/status", None)[1]
            assert status["allocation"]["kind"] == "action"
            assert not status["inference"]["admission_open"]
            assert self.http()[1]["code"] == "gpu_busy"
            raise RuntimeError("native failure")

        self.ready.side_effect = TimeoutError()
        with patch.object(dexter_api, "run_child", step):
            self.assertEqual(self.http()[1]["code"], "chat_recovering")
        self.assertTrue(dexter_api.recovery_pending(self.state))
        self.assertEqual(self.http()[1]["code"], "gpu_busy")
        self.assertEqual(self.http("/health", None)[1]["error"]["code"], "chat_recovering")
        self.assertFalse(worker.engines_idle())
        self.ready.side_effect = None
        self.chat = False
        job_store.submit(self.db, "queued", "qwen_image", "test", 0, 100)
        with patch.object(job_store, "claim", side_effect=StopIteration()), self.assertRaises(StopIteration):
            worker.process_jobs(self.db, self.gateway.quiescing)
        self.assertTrue(self.chat)
        self.assertFalse(dexter_api.recovery_pending(self.state))
        self.assertEqual(self.actions, ["park", "stop", "start", "start"])
