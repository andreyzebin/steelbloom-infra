"""Exercise the existing gateway contract with the native NInfer load shape."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

import job_store
import model_api
from runtime import CHAT_MODEL, select_chat


class NInferGatewayTest(unittest.TestCase):
    def test_select_health_and_recovery_share_the_inference_lease(self):
        model = "muse-test"
        current = CHAT_MODEL
        switches = []

        def switch(name):
            nonlocal current
            with (state / "inference.lock").open("a") as lease:
                self.assertFalse(model_api.take_shared(lease))
            select_chat(state, name)
            switches.append(name)
            current = name

        class Upstream(BaseHTTPRequestHandler):
            def send_json(self, status, value):
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/v1/load" and current == model:
                    self.send_json(200, {
                        "model": current, "requests": {"admitted": 0, "running": 0, "waiting": 0},
                    })
                elif self.path == "/v1/models":
                    self.send_json(200, {"data": [{"id": current}]})
                else:
                    self.send_json(503, {"status": "loading"})

            def do_POST(self):
                self.send_json(200, {"model": current})

            def log_message(self, *_):
                pass

        def http(method, path, body=None, headers=None):
            options = {"Content-Type": "application/json", **(headers or {})}
            with closing(HTTPConnection("127.0.0.1", gateway.server_port, timeout=5)) as client:
                client.request(method, path, json.dumps(body) if body is not None else None, options)
                response = client.getresponse()
                return response.status, json.load(response)

        state = Path(self.enterContext(TemporaryDirectory()))
        weights = state / "weights.ninfer"
        weights.touch()
        binary = state / "ninfer-serve"
        binary.touch(mode=0o700)
        (state / "ninfer-profiles.json").write_text(json.dumps({model: {
            "engine": "ninfer", "engine_home": str(state), "weights": [str(weights)],
            "max_context": 16384, "vision": True,
        }}))

        def connect():
            return job_store.connect(state)

        with closing(job_store.initialize(state)) as db:
            job_store.enable_queue(db)
        upstream = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Upstream))
        gateway = self.enterContext(model_api.create_server(state, connect, port=0, switch_chat=switch))
        self.enterContext(patch.object(model_api, "CHAT_ADDRESS", f"127.0.0.1:{upstream.server_port}"))
        for server in (upstream, gateway):
            thread = Thread(target=server.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)

        body = {"model": model, "messages": [{"role": "user", "content": "test"}]}
        self.assertIn(model, {item["id"] for item in http("GET", "/v1/models")[1]["data"]})
        self.assertEqual(http("POST", "/v1/chat/completions", body), (200, {"model": model}))
        health = http("GET", "/health")
        self.assertEqual(health[0], 200)
        self.assertTrue(health[1]["ready"])
        self.assertEqual(health[1]["model"], model)
        self.assertEqual(http("POST", "/v1/chat/completions", body)[0], 200)
        self.assertEqual(switches, [model])
        current = ""
        self.assertEqual(http("GET", "/health")[0], 503)
        self.assertEqual(http("POST", "/v1/chat/completions", body)[0], 200)
        self.assertEqual(switches, [model, model])
        status, _ = http("POST", "/v1/chat/completions", body,
                         {"X-Steelbloom-Window": "render", "Idempotency-Key": "request"})
        self.assertEqual(status, 409)
        self.assertEqual(http("POST", "/v1/responses", {"model": CHAT_MODEL, "input": "test"})[0], 200)
        self.assertEqual(switches, [model, model, CHAT_MODEL])
