"""Automatic GPU windows against a real temporary scheduler DB and fake engines."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch

import job_store
import model_api
from runtime import CHAT_MODEL
import side_queue
import worker


class Clock:
    now = 100.0

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds
        if self.now > 500:
            raise AssertionError("Unexpected wait")


class InteractiveWindowTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.clock = Clock()
        self.enterContext(patch.dict(os.environ, STEELBLOOM_AUTO_WINDOW_MODELS="qwen-image",
                                     STEELBLOOM_AUTO_WINDOW_PROFILES=CHAT_MODEL))
        self.enterContext(patch.object(worker, "STATE", self.state))
        for module in (job_store, side_queue, worker):
            self.enterContext(patch.object(module, "time", self.clock))
        self.db = self.enterContext(closing(job_store.initialize(self.state)))
        job_store.submit(self.db, "render", "qwen_image", "fixture", 7, 240)
        job_store.update(self.db, "render", state="running", prompt_id="prompt")
        with self.db:
            self.db.execute("INSERT INTO renders VALUES ('render',42,84,340,NULL)")
            self.db.execute("INSERT INTO job_control (job_id,run_until) VALUES ('render',520)")
        self.chat_running = False
        self.cuda = "running"
        self.events = []
        self.eof = True
        self.model = CHAT_MODEL
        self.enterContext(patch.object(worker, "unit_identity", return_value="boot:pid:ticks"))
        self.enterContext(patch.object(worker, "active", side_effect=lambda name: self.chat_running))
        self.enterContext(patch.object(worker, "unit", side_effect=self.unit))
        self.enterContext(patch.object(worker, "park_chat_cache", return_value=0))
        self.enterContext(patch.object(worker, "request", side_effect=self.request))
        self.enterContext(patch.object(worker, "checkpoint_request", side_effect=self.checkpoint))

    def unit(self, action, name):
        self.assertEqual(name, worker.CHAT_UNIT)
        self.assertEqual(self.cuda, "checkpointed")
        self.events.append(action)
        self.chat_running = action == "start"

    def checkpoint(self, action, **kwargs):
        if action != "status":
            self.assertFalse(self.chat_running)
            self.assertEqual((kwargs["pid"], kwargs["start_ticks"]), (42, 84))
            self.events.append(action)
            self.cuda = {"pause": "checkpointed", "resume": "running"}[action]
        return {"pid": 42, "start_ticks": 84, "state": self.cuda}

    def request(self, url):
        if url == worker.COMFY_URL + "/queue":
            name = "queue_running" if self.clock.now >= 110 else "queue_pending"
            return {"queue_running": [], "queue_pending": [], name: [[0, "prompt"]]}
        if url == worker.COMFY_URL + "/history/prompt":
            if self.events or self.clock.now >= 200:
                node = job_store.WORKFLOWS["qwen_image"]["output_node"]
                return {"prompt": {"status": {"status_str": "success"}, "outputs": {node: {"images": ["ok"]}}}}
            return {}
        self.assertEqual(url, worker.CHAT_URL + "/health")
        self.assertTrue(self.chat_running)
        return {"ready": True, "running": 0, "waiting": 0, "model": self.model}

    def enqueue(self, name="first"):
        return side_queue.enqueue(self.db, "render", name, auto=True, profile=CHAT_MODEL)

    def status(self):
        return side_queue.auto_status(self.db, "render", CHAT_MODEL)

    def render(self):
        sleep = self.clock.sleep

        def tick(seconds):
            sleep(seconds)
            turn = side_queue.read(self.db, "first")
            if turn and turn["state"] == "ready":
                self.assertTrue(side_queue.transition(self.db, "first", ("ready",), "streaming",
                                                      ttl=side_queue.AUTO_TURN_SECONDS))
                if self.eof:
                    side_queue.transition(self.db, "first", ("streaming",), "released")

        with patch.object(self.clock, "sleep", side_effect=tick):
            self.assertEqual(worker.render_media(self.db, job_store.get_job(self.db, "render")), ["ok"])

    def test_idle_never_starts_chat(self):
        self.render()
        self.assertEqual(self.events, [])
        self.assertFalse(self.status()["used"])

    def test_http_window_releases_at_eof_and_rejects_replay(self):
        server = self.enterContext(model_api.create_server(self.state, lambda: job_store.connect(self.state), port=0))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def request(key=None, **options):
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as client:
                if key:
                    payload = {"model": CHAT_MODEL, "max_output_tokens": 128, "input": "fixture", **options}
                    client.request("POST", "/v1/responses", json.dumps(payload),
                                   {"Content-Type": "application/json", "X-Steelbloom-Window": "render",
                                    "Idempotency-Key": key})
                else:
                    client.request("GET", "/api/v1/status")
                response = client.getresponse()
                return response.status, json.loads(response.read())

        def reply(handler, body, **options):
            self.assertEqual(options, {"timeout": side_queue.AUTO_TURN_SECONDS, "retry": False})
            self.assertEqual(json.loads(body)["max_output_tokens"], 128)
            self.assertTrue(self.chat_running)
            handler.reply(200, "ok")

        def wait_http(seconds):
            time.sleep(.02)  # let the gateway observe SQLite updates
            self.clock.now += seconds

        self.enterContext(patch.object(server.RequestHandlerClass, "proxy", new=reply))
        side_queue.note_running(self.db, "render")
        self.clock.now = 130
        self.assertTrue(request()[1]["inference"]["automatic_window"]["available"])
        self.assertEqual(request("long", max_output_tokens=1024)[0], 400)
        self.assertEqual(request("huge", input="x" * 65536)[0], 400)
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(request, "question", max_output_tokens=128)
            for _ in range(100):
                turn = side_queue.waiting(self.db, "render")
                if turn:
                    break
                time.sleep(.01)
            self.assertIsNotNone(turn)
            with patch.object(self.clock, "sleep", side_effect=wait_http):
                worker.handle_side_turn(self.db, worker.render_record(self.db, "render"), turn, "prompt")
            self.assertEqual(response.result()[0], 200)
        self.assertEqual(side_queue.read(self.db, turn["id"])["state"], "released")
        self.assertEqual(self.events, ["pause", "start", "stop", "resume"])
        self.assertTrue(request()[1]["inference"]["automatic_window"]["used"])
        self.assertEqual(request("again", max_output_tokens=128)[0], 409)

    def test_only_one_window_after_running_and_immediate_return_on_eof(self):
        self.assertEqual(self.enqueue(), "first")
        self.assertIsNone(self.enqueue("second"))
        self.assertFalse(self.status()["available"])
        self.render()
        status = self.status()
        self.assertGreaterEqual(status["started_at"], 140)
        self.assertLess(status["resumed_at"] - status["started_at"], 1)
        self.assertEqual(self.events, ["pause", "start", "stop", "resume"])
        with closing(job_store.connect(self.state)) as db:
            self.assertTrue(side_queue.auto_status(db, "render", CHAT_MODEL)["used"])
            self.assertIsNone(side_queue.enqueue(db, "render", "again", auto=True, profile=CHAT_MODEL))
            self.assertEqual(side_queue.enqueue(db, "render", "manual"), "manual")

    def test_unmeasured_models_and_profiles_default_to_off(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(self.enqueue())
            os.environ["STEELBLOOM_AUTO_WINDOW_MODELS"] = "minimax-h3-video, qwen-image"
            self.assertIsNone(side_queue.enqueue(self.db, "render", "other", auto=True, profile="fixture-q4"))
            with self.db:
                self.db.execute("UPDATE job_media SET kind='minimax_h3_image'")
            self.assertIsNone(self.enqueue())
            self.assertEqual(side_queue.enqueue(self.db, "render", "manual"), "manual")

    def test_budget_rechecked_before_checkpoint(self):
        self.enqueue()
        side_queue.note_running(self.db, "render")
        self.clock.now = 130
        with self.db:
            self.db.execute("UPDATE job_control SET run_until=489")
        self.assertFalse(side_queue.begin_pause(self.db, "render", "first", CHAT_MODEL))
        self.assertEqual(self.status()["budget_seconds"], 149)
        self.assertFalse(self.status()["used"])
        self.assertIsNone(self.enqueue("retry"))

    def test_timeout_and_disconnect_do_not_consume_unused_window(self):
        side_queue.note_running(self.db, "render")
        self.enqueue()
        self.clock.now = 129.99
        self.assertFalse(side_queue.begin_pause(self.db, "render", "first", CHAT_MODEL))
        side_queue.transition(self.db, "first", ("waiting",), "cancelled")
        self.clock.now = 130
        self.assertFalse(side_queue.begin_pause(self.db, "render", "first", CHAT_MODEL))
        self.assertEqual(self.enqueue("expired"), "expired")
        self.clock.sleep(side_queue.WAIT_SECONDS)
        self.assertFalse(side_queue.begin_pause(self.db, "render", "expired", CHAT_MODEL))
        self.assertTrue(self.status()["available"])

    def test_cancel_during_ownership_probe_prevents_pause(self):
        self.enqueue()
        side_queue.note_running(self.db, "render")
        self.clock.now = 130

        def cancel(url):
            job_store.cancel(self.db, "render", allow_running=True)
            return self.request(url)

        with patch.object(worker, "request", side_effect=cancel):
            worker.handle_side_turn(self.db, worker.render_record(self.db, "render"),
                                    side_queue.waiting(self.db, "render"), "prompt")
        self.assertFalse(self.status()["used"])
        self.assertFalse(self.status()["available"])
        self.assertEqual(self.events, [])

    def test_stalled_stream_returns_gpu(self):
        self.enqueue()
        self.eof = False
        self.render()
        self.assertEqual(side_queue.read(self.db, "first")["state"], "failed")
        self.assertEqual(self.events, ["pause", "start", "stop", "resume"])
        status = self.status()
        self.assertLess(status["resumed_at"] - status["started_at"], 31)

    def test_wrong_profile_never_granted(self):
        self.enqueue()
        self.model = "other"
        self.render()
        self.assertEqual(side_queue.read(self.db, "first")["state"], "failed")
        self.assertEqual(self.events, ["pause", "start", "stop", "resume"])

    def test_chat_exits_before_health_returns_gpu_immediately(self):
        self.enqueue()

        def exit_after_start(action, name):
            self.unit(action, name)
            self.chat_running = False

        with patch.object(worker, "unit", side_effect=exit_after_start):
            self.render()
        self.assertEqual(self.events, ["pause", "start", "resume"])
        self.assertIn("exited", side_queue.read(self.db, "first")["error"])
        status = self.status()
        self.assertLess(status["resumed_at"] - status["started_at"], 1)
        self.assertIsNone(self.enqueue("again"))

    def test_restart_after_checkpoint_consumes_attempt_and_restores_once(self):
        self.enqueue()
        side_queue.note_running(self.db, "render")
        self.clock.now = 130
        self.assertTrue(side_queue.begin_pause(self.db, "render", "first", CHAT_MODEL))
        self.cuda = "checkpointed"
        self.clock.sleep(5)
        side_queue.cancel_stale(self.db)
        self.render()
        self.assertEqual(self.events, ["resume"])
        self.assertEqual(self.status()["budget_seconds"], 175)
        self.assertIsNone(self.enqueue("again"))


if __name__ == "__main__":
    unittest.main()
