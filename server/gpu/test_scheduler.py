"""Contract and recovery tests without CUDA, systemd, or production state."""
from concurrent.futures import ThreadPoolExecutor
import base64
from contextlib import closing
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

import job_store
import comfy_workflows
import estimates
import media_refs
import model_api
from runtime import CHAT_MODEL, select_chat, selected_chat
import side_queue
import worker

JOBS = "/api/v1/jobs"
PAYLOAD = {"model": "qwen-image", "input": {"prompt": "A turquoise circle on a cream background"}}


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.path = Path(temporary)
        with closing(job_store.initialize(self.path)) as db:
            job_store.enable_queue(db)
        self.server = self.enterContext(model_api.create_server(self.path, self.connect, port=0))
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def connect(self):
        return job_store.connect(self.path)

    def http(self, method, path, data=None, **headers):
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data)
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=6)) as conn:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            body = response.read()
            if "json" in response.getheader("Content-Type", ""):
                body = json.loads(body)
            return response.status, dict(response.getheaders()), body

    def submit(self, key, data=PAYLOAD):
        return self.http("POST", JOBS, data, **{"Idempotency-Key": key})

    def test_request_connections_do_not_repeat_schema_initialization(self):
        with patch.object(job_store, "setup", side_effect=AssertionError("unexpected schema setup")):
            self.assertEqual(self.http("GET", "/api/v1/status")[0], 200)
            self.assertEqual(self.submit("after-initialization")[0], 202)

    def test_state_store_busy_returns_retryable_chat_error_and_releases_admission(self):
        connect = job_store.connect

        def no_wait(state):
            db = connect(state)
            db.execute("PRAGMA busy_timeout=0")
            return db

        with closing(self.connect()) as writer, patch.object(job_store, "connect", side_effect=no_wait):
            writer.execute("BEGIN EXCLUSIVE")
            try:
                status, headers, body = self.http("POST", "/v1/responses", {"input": "test"})
                self.assertEqual((status, body["error"]["code"]), (503, "scheduler_busy"))
                self.assertIn("Retry-After", headers)
            finally:
                writer.rollback()
        inference = self.http("GET", "/api/v1/status")[2]["inference"]
        self.assertEqual((inference["waiting_requests"], inference["active_requests"]), (0, 0))

    def test_reference_cleanup_contention_does_not_stop_the_worker(self):
        boot = "fixture"
        (self.path / "chat-warmed-boot").write_text(boot)
        with (closing(self.connect()) as db, closing(self.connect()) as writer,
              patch.object(worker, "STATE", self.path),
              patch.object(worker.power_drain, "boot_id", return_value=boot),
              patch.object(worker.time, "sleep", side_effect=StopIteration("worker reached idle wait"))):
            db.execute("PRAGMA busy_timeout=0")
            writer.execute("BEGIN IMMEDIATE")
            try:
                with self.assertRaisesRegex(StopIteration, "worker reached idle wait"):
                    worker.process_jobs(db, Event())
            finally:
                writer.rollback()
            self.assertFalse(db.in_transaction)

    def test_only_chat_template_step_overflow_is_reported_as_context_overflow(self):
        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                body = json.dumps({"error": {"message": request["input"], "code": 400}}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as upstream:
            thread = Thread(target=upstream.serve_forever)
            thread.start()
            try:
                address = f"127.0.0.1:{upstream.server_port}"
                with patch.object(model_api, "CHAT_ADDRESS", address):
                    status, headers, body = self.http("POST", "/v1/responses", {
                        "input": model_api.TEMPLATE_STEP_OVERFLOW,
                    })
                    self.assertEqual(status, 400)
                    self.assertEqual(headers["x-should-retry"], "false")
                    self.assertEqual(body["error"]["code"], "context_length_exceeded")
                    self.assertIn(model_api.TEMPLATE_STEP_OVERFLOW, body["error"]["message"])

                    status, _, body = self.http("POST", "/v1/responses", {"input": "Invalid schema"})
                    self.assertEqual(status, 400)
                    self.assertEqual(body, {"error": {"message": "Invalid schema", "code": 400}})
            finally:
                upstream.shutdown()
                thread.join()

    def test_estimate_uses_nearby_runs_and_ignores_outliers_at_the_median(self):
        samples = [(100, 240, 0, seconds, True) for seconds in (40, 42, 600)]
        samples.append((400, 480, 0, 900, True))
        self.assertEqual(estimates.nearest(100, 240, 0, samples), (42, 3, 3, False))
        self.assertIsNone(estimates.nearest(100, 240, 0, []))
        self.assertGreater(estimates.nearest(100, 480, 0, samples[:3])[0], 42)

    def test_estimate_tracks_active_time_across_pause(self):
        self.assertEqual(estimates.elapsed_seconds({"deadline": 580, "paused_at": 140}, 480, 170), 40)
        self.assertEqual(estimates.elapsed_seconds({"deadline": 610, "paused_at": None}, 480, 170), 40)

    def test_status_uses_render_duration_before_chat_recovery(self):
        self.create_render("measured")
        profile = job_store.WORKFLOWS["qwen_image"]
        graph, _ = estimates.graph_metadata(profile["graph"])
        node = graph[profile["estimate"]["size_node"]]["inputs"]
        with closing(self.connect()) as db:
            measured = job_store.get_job(db, "measured")
            with db:
                db.execute("UPDATE renders SET deadline=? WHERE job_id='measured'", (100 + measured["timeout"],))
                estimates.record(db, measured, profile, 142)
            output = json.dumps([{"metadata": {"width": node["width"], "height": node["height"]}}])
            job_store.update(db, "measured", state="succeeded", output=output)
        self.create_render("active")
        status = self.http("GET", "/api/v1/status")[2]
        self.assertEqual(status["active_job"]["id"], "active")
        self.assertEqual(status["active_job_estimate"]["total_seconds"], 42)
        self.assertEqual(status["active_job_estimate"]["measured_samples"], 1)

    def test_workspace_migration_preserves_existing_reference(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE image_refs (id TEXT PRIMARY KEY, media_type TEXT, payload BLOB, seen REAL)")
            db.execute("INSERT INTO image_refs VALUES ('img_test','image/png',?,123)", (b"fixture",))
            db.commit()
            media_refs.setup(db)
            media_refs.setup(db)
            row = db.execute("SELECT payload,workspace_id,created,expires_at,transient FROM image_refs").fetchone()
            self.assertEqual(tuple(row), (b"fixture", "default", 123, 123 + media_refs.LIFETIME, 1))

    def test_workspace_reference_lifecycle(self):
        root = "/api/v1/workspaces"
        for workspace in ("one", "two"):
            self.assertEqual(self.http("POST", root, {"id": workspace, "label": workspace})[0], 201)
        payload = b"\xff\xd8\xfftest"
        headers = {"Content-Type": "image/jpeg"}
        first = self.http("POST", root + "/one/references?pinned=true&importance=high", payload, **headers)[2]
        second = self.http("POST", root + "/two/references", payload, **headers)[2]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["media_type"], "image/jpeg")
        self.assertEqual(self.http("POST", root + "/one/references", payload, **headers)[2], first)
        self.assertEqual(self.http("PATCH", root + "/one", {"label": "Renamed"})[2]["label"], "Renamed")
        self.assertEqual(self.http("DELETE", root + "/one/references")[0], 405)
        self.assertEqual(self.http("DELETE", root + "/two/references/" + first["id"])[0], 404)
        self.assertEqual(self.http("DELETE", root + "/one")[0], 409)
        self.assertEqual(self.http("GET", first["href"])[2]["id"], first["id"])
        data = {"model": "minimax-h3-image", "input": {"prompt": "Edit", "reference_ids": [first["id"]]}}
        self.assertEqual(self.submit("edit-with-workspace", data)[0], 202)
        self.assertEqual(self.http("DELETE", first["href"])[0], 409)
        self.assertEqual(self.http("POST", JOBS + "/edit-with-workspace/cancel", {})[0], 200)
        self.assertEqual(self.http("DELETE", first["href"])[0], 204)
        self.assertEqual(self.http("GET", first["href"])[0], 404)

    def create_render(self, job="render"):
        self.assertEqual(self.submit(job)[0], 202)
        with closing(self.connect()) as db:
            self.assertTrue(job_store.claim(db, job))
            job_store.update(db, job, state="running", prompt_id="comfy-prompt")
            with db:
                db.execute("INSERT INTO renders VALUES (?,42,84,?,NULL)", (job, time.time() + 60))

    def test_inference_identity_and_allocation(self):
        with patch.object(model_api, "HTTPConnection", side_effect=ConnectionRefusedError):
            model = self.http("GET", "/v1/models")[2]["data"][0]
        status = self.http("GET", "/api/v1/status")[2]
        catalog = self.http("GET", "/api/v1/models")[2]
        self.assertEqual(model["id"], status["inference"]["model"])
        self.assertEqual(catalog["inference"]["model"], CHAT_MODEL)
        started, done = Event(), Event()

        def fake_proxy(handler, body):
            started.set()
            done.wait(3)
            handler.reply(200, "test")

        with patch.object(self.server.RequestHandlerClass, "proxy", new=fake_proxy):
            with ThreadPoolExecutor(max_workers=1) as pool:
                chat = pool.submit(self.http, "POST", "/v1/responses", {"input": "test", "model": CHAT_MODEL})
                try:
                    self.assertTrue(started.wait(2))
                    status = self.http("GET", "/api/v1/status")[2]
                    self.assertEqual(status["allocation"]["model"], CHAT_MODEL)
                    self.assertEqual(status["inference"]["active_requests"], 1)
                finally:
                    done.set()
                self.assertEqual(chat.result()[1]["X-Steelbloom-Scheduler"], "/api/v1/status")
        self.create_render()
        status = self.http("GET", "/api/v1/status")[2]
        self.assertEqual(status["allocation"]["job_id"], "render")
        self.assertFalse(status["inference"]["admission_open"])

    def test_inference_switch_uses_the_same_gpu_lease(self):
        alt = "fixture-q4"
        weights = self.path / "weights.gguf"
        weights.touch()
        (self.path / "chat-profiles.json").write_text(json.dumps({
            alt: {"weights": [str(weights)], "kv_disk": str(self.path / "q4-kv")},
        }))
        switched = []

        def switch(name):
            with (self.path / "inference.lock").open("a") as lease:
                self.assertFalse(model_api.take_shared(lease))
            select_chat(self.path, name)
            switched.append(name)

        self.server = self.enterContext(model_api.create_server(self.path, self.connect, port=0, switch_chat=switch))
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

        def proxy(handler, body):
            handler.reply(200, selected_chat(self.path))

        with patch.object(self.server.RequestHandlerClass, "proxy", new=proxy):
            for name in (alt, alt, CHAT_MODEL):
                status, _, response = self.http("POST", "/v1/responses", {"model": name, "input": "test"})
                self.assertEqual((status, response["error"]["message"]), (200, name))
            self.assertEqual(self.http("POST", "/v1/responses", {"model": "missing", "input": "test"})[0], 404)
            self.create_render()
            with patch.object(model_api, "CHAT_WAIT", 0):
                self.assertEqual(self.http("POST", "/v1/responses", {"model": alt, "input": "test"})[0], 503)
        self.assertEqual(switched, [alt, CHAT_MODEL])

    def test_inference_allocation_exposes_switch_target_and_traces_chat_phases(self):
        alt = "fixture-q4"
        weights = self.path / "weights.gguf"
        weights.touch()
        (self.path / "chat-profiles.json").write_text(json.dumps({
            alt: {"weights": [str(weights)], "kv_disk": str(self.path / "q4-kv")},
        }))
        switching, loaded, serving, finished, logged = (Event() for _ in range(5))
        lines = []

        def switch(name):
            switching.set()
            loaded.wait(3)
            select_chat(self.path, name)

        def proxy(handler, body):
            serving.set()
            finished.wait(3)
            handler.reply(200, "test")

        def record(line):
            if line.startswith("chat_request "):
                lines.append(json.loads(line.removeprefix("chat_request ")))
                logged.set()

        self.server = self.enterContext(model_api.create_server(self.path, self.connect, port=0, switch_chat=switch))
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        activity = {"phase": "prefill"}
        with (patch.object(self.server.RequestHandlerClass, "proxy", new=proxy),
              patch.object(self.server, "inference_activity", return_value=activity) as prefill,
              patch.object(model_api.sys.stdout, "write", side_effect=record),
              ThreadPoolExecutor(max_workers=1) as pool):
            request = pool.submit(self.http, "POST", "/v1/responses", {"model": alt, "input": "private text"})
            try:
                self.assertTrue(switching.wait(2))
                status = self.http("GET", "/api/v1/status")[2]
                wait = status["allocation"]
                self.assertEqual(wait["phase"], "switching")
                self.assertEqual(wait["model"], alt)
                self.assertGreaterEqual(wait["elapsed_seconds"], 0)
                self.assertEqual(status["inference"]["selected_model"], CHAT_MODEL)
                self.assertEqual(status["inference"]["active_requests"], 1)
                self.assertIsNone(status["inference"]["activity"])
                prefill.assert_not_called()
                loaded.set()
                self.assertTrue(serving.wait(2))
                status = self.http("GET", "/api/v1/status")[2]
                self.assertEqual(status["allocation"], {"kind": "inference", "model": alt, "phase": "serving"})
                self.assertEqual(status["inference"]["selected_model"], alt)
                self.assertEqual(status["inference"]["activity"], activity)
            finally:
                loaded.set()
                finished.set()
            self.assertEqual(request.result()[0], 200)
            self.assertTrue(logged.wait(2))
        self.assertEqual(len(lines), 1)
        trace = lines[0]
        self.assertEqual(set(trace), {
            "request_id", "model", "accepted_at", "admitted_after_s", "serving_after_s",
            "elapsed_s", "switched", "status", "outcome",
        })
        self.assertEqual((trace["model"], trace["switched"], trace["status"], trace["outcome"]),
                         (alt, True, 200, "response"))
        self.assertRegex(trace["request_id"], r"^[0-9a-f]{32}$")
        self.assertLessEqual(0, trace["admitted_after_s"])
        self.assertLess(trace["admitted_after_s"], trace["serving_after_s"])
        self.assertLessEqual(trace["serving_after_s"], trace["elapsed_s"])

    def test_chat_round_prefers_the_oldest_request_for_the_loaded_model(self):
        alt = "fixture-q4"
        pending = {"cold": alt, "warm": CHAT_MODEL, "later": CHAT_MODEL}
        self.assertEqual(model_api.choose_chat(pending, CHAT_MODEL), "warm")
        self.assertEqual(model_api.choose_chat(pending, "unrelated-profile"), "cold")

    def test_managed_chat_drains_the_round_before_admitting_new_arrivals(self):
        alt = "fixture-q4"
        weights = self.path / "weights.gguf"
        weights.touch()
        (self.path / "chat-profiles.json").write_text(json.dumps({
            alt: {"weights": [str(weights)], "kv_disk": str(self.path / "q4-kv")},
        }))
        self.server = self.enterContext(model_api.create_server(
            self.path, self.connect, port=0, switch_chat=lambda name: select_chat(self.path, name),
        ))
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        order = []
        gates = {"active": Event(), "warm": Event()}
        started = {name: Event() for name in gates}

        def proxy(handler, body):
            request = json.loads(body)
            name = request["input"]
            order.append(name)
            if name in gates:
                started[name].set()
                gates[name].wait(4)
            handler.reply(200, selected_chat(self.path))

        def wait_for_queue(size):
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                inference = self.http("GET", "/api/v1/status")[2]["inference"]
                if inference["waiting_requests"] == size:
                    self.assertEqual(inference["active_requests"], 1)
                    return
                time.sleep(.02)
            self.fail(f"Expected {size} waiting chat requests")

        with patch.object(self.server.RequestHandlerClass, "proxy", new=proxy):
            with ThreadPoolExecutor(max_workers=4) as pool:
                def queue(name, model=CHAT_MODEL):
                    return pool.submit(self.http, "POST", "/v1/responses", {"model": model, "input": name})

                active = queue("active")
                try:
                    self.assertTrue(started["active"].wait(2))
                    with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)) as abandoned:
                        abandoned.request("POST", "/v1/responses", json.dumps({"model": alt, "input": "abandoned"}),
                                          {"Content-Type": "application/json"})
                        wait_for_queue(1)
                    wait_for_queue(0)
                    cold = queue("cold", alt)
                    wait_for_queue(1)
                    with patch.object(model_api, "MAX_PENDING_CHATS", 1):
                        status, _, error = self.http("POST", "/v1/responses", {"model": CHAT_MODEL, "input": "extra"})
                        self.assertEqual((status, error["error"]["code"]), (429, "chat_queue_full"))
                    warm = queue("warm")
                    wait_for_queue(2)
                    gates["active"].set()
                    self.assertTrue(started["warm"].wait(2))
                    self.assertEqual(order, ["active", "warm"])
                    later = queue("later")
                    wait_for_queue(2)
                    gates["warm"].set()
                    self.assertEqual(cold.result()[2]["error"]["message"], alt)
                    self.assertEqual(later.result()[2]["error"]["message"], CHAT_MODEL)
                    self.assertEqual(order, ["active", "warm", "cold", "later"])
                    self.assertEqual(active.result()[0], 200)
                    self.assertEqual(warm.result()[0], 200)
                finally:
                    for gate in gates.values():
                        gate.set()

    def test_chat_switch_recovers_when_systemd_stop_times_out(self):
        timeout = worker.subprocess.TimeoutExpired("systemctl stop", 40)
        with (patch.object(worker, "STATE", self.path),
              patch.object(worker, "active", return_value=True),
              patch.object(worker, "request", return_value={
                  "ready": True, "model": CHAT_MODEL, "running": 0, "waiting": 0,
              }),
              patch.object(worker, "park_chat_cache"),
              patch.object(worker, "unit", side_effect=[timeout, None]) as unit):
            with self.assertRaisesRegex(RuntimeError, "Could not load fixture-q4"):
                worker.switch_chat_profile("fixture-q4")
        self.assertEqual(selected_chat(self.path), CHAT_MODEL)
        self.assertEqual([item.args for item in unit.call_args_list],
                         [("stop", worker.CHAT_UNIT), ("start", worker.CHAT_UNIT)])

    def test_reference_admission_binding_and_replay(self):
        raw = b"\x89PNG\r\n\x1a\nfixture"
        url = "data:image/png;base64," + base64.b64encode(raw).decode()
        ref = media_refs.parse_inline_image(url)[0]
        request = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}]}
        payload = {"model": "minimax-h3-video", "input": {"prompt": "Camera pans", "reference_id": ref}}
        self.assertEqual(self.submit("anchor", payload)[2]["code"], "image_reference_missing")
        with closing(self.connect()) as db:
            annotated = media_refs.attach_references(db, json.dumps(request).encode())
        self.assertIn(ref.encode(), annotated)
        self.assertEqual(self.submit("anchor", payload)[0], 202)
        self.assertEqual(self.submit("anchor", payload)[0], 200)
        changed = {**payload, "input": {**payload["input"], "duration_seconds": 4}}
        self.assertEqual(self.submit("anchor", changed)[2]["code"], "idempotency_conflict")
        with closing(self.connect()) as db, patch.object(Path, "home", return_value=self.path):
            profile = job_store.WORKFLOWS[job_store.MODELS[payload["model"]]]
            graph = comfy_workflows.build(db, job_store.get_job(db, "anchor"), "minimax_h3_video", profile)
            node, field = profile["bindings"]["frames"][0]
            duration = profile["duration"]
            self.assertEqual(graph[node]["inputs"][field], duration["default"] * duration["fps"] + duration["first_frame"])
            staged = comfy_workflows.input_directory() / "anchor.png"
            self.assertEqual(staged.read_bytes(), raw)
            comfy_workflows.cleanup("anchor")
            self.assertFalse(staged.exists())

    def test_ordered_references_for_image_editing(self):
        fixtures = [b"\x89PNG\r\n\x1a\nfirst", b"\xff\xd8\xffsecond"]
        urls = [f"data:{mime};base64,{base64.b64encode(raw).decode()}"
                for mime, raw in zip(("image/png", "image/jpeg"), fixtures)]
        refs = [media_refs.parse_inline_image(url)[0] for url in urls]
        request = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": url}} for url in urls
        ]}]}
        payload = {"model": "minimax-h3-image", "input": {"prompt": "Edit <Picture 1>", "reference_ids": refs}}
        self.assertEqual(self.submit("edit", payload)[2]["code"], "image_reference_missing")
        with closing(self.connect()) as db:
            media_refs.attach_references(db, json.dumps(request).encode())
        self.assertEqual(self.submit("edit", payload)[0], 202)
        self.assertEqual(self.submit("edit", payload)[0], 200)
        swapped = {**payload, "input": {**payload["input"], "reference_ids": refs[::-1]}}
        self.assertEqual(self.submit("edit", swapped)[2]["code"], "idempotency_conflict")
        with closing(self.connect()) as db, patch.object(Path, "home", return_value=self.path):
            kind = job_store.MODELS[payload["model"]]
            profile = job_store.WORKFLOWS[kind]
            graph = comfy_workflows.build(db, job_store.get_job(db, "edit"), kind, profile)
            conditioning = graph[profile["reference_inputs"]["node"]]["inputs"]
            for index, raw in enumerate(fixtures):
                node, slot = conditioning[f"images.image_{index}"]
                path = self.path / "comfyui/app/input" / graph[node]["inputs"]["image"]
                self.assertEqual(slot, 0)
                self.assertEqual(path.read_bytes(), raw)
            comfy_workflows.cleanup("edit", len(refs))
            self.assertFalse(list(comfy_workflows.input_directory().iterdir()))

    def test_concurrent_submission_and_conflict(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(self.submit, ["one", "one"])
        self.assertEqual({first[0], second[0]}, {200, 202})
        self.assertEqual(first[1]["Location"], JOBS + "/one")
        self.assertEqual(first[2]["seed"], second[2]["seed"])
        self.assertNotIn("prompt", first[2])
        self.assertNotIn("prompt_id", first[2])
        conflict = self.submit("one", {**PAYLOAD, "seed": first[2]["seed"]})
        self.assertEqual(conflict[0], 409)
        self.assertEqual(conflict[1]["Content-Type"], "application/problem+json")
        self.assertEqual(conflict[2]["code"], "idempotency_conflict")
        self.assertEqual(self.http("GET", JOBS)[2]["items"][0]["id"], "one")
        self.assertEqual(len(self.http("GET", JOBS)[2]["items"]), 1)

    def test_fifo_cancel_and_full_queue(self):
        for n in range(job_store.MAX_QUEUED):
            self.assertEqual(self.submit(f"job-{n}")[0], 202)
        status, headers, body = self.submit("excess")
        self.assertEqual((status, body["code"], headers["Retry-After"]), (429, "queue_full", "3"))
        self.assertEqual(self.submit("job-0")[0], 200)
        self.assertEqual(self.http("POST", JOBS + "/job-0/cancel", {})[2]["state"], "cancelled")
        self.assertEqual(self.http("POST", JOBS + "/job-0/cancel", {})[0], 200)
        self.assertEqual(self.submit("job-0")[2]["state"], "cancelled")
        self.assertEqual(self.submit("excess")[0], 202)
        with closing(self.connect()) as db:
            self.assertFalse(job_store.claim(db, "job-0"))
            self.assertEqual(job_store.next_job(db)["id"], "job-1")
            self.assertTrue(job_store.claim(db, "job-1"))
        self.assertEqual(self.http("POST", JOBS + "/job-1/cancel", {})[0], 409)
        first = self.http("GET", JOBS + "?limit=2")[2]
        second = self.http("GET", JOBS + "?limit=2&before=" + first["next_cursor"])[2]
        self.assertFalse({j["id"] for j in first["items"]} & {j["id"] for j in second["items"]})

    def test_running_cancellation_waits_for_gpu_recovery(self):
        self.assertEqual(self.submit("render")[0], 202)
        with closing(self.connect()) as db:
            self.assertTrue(job_store.claim(db, "render"))
            job_store.update(db, "render", state="running")
        route = JOBS + "/render/cancel"
        self.assertEqual(self.http("POST", route, {})[0], 409)
        status, _, view = self.http("POST", route, {"allow_running": True})
        self.assertEqual(status, 200)
        self.assertEqual(view["state"], "running")
        self.assertTrue(view["cancel_requested"])
        self.assertEqual(self.http("POST", route, {"allow_running": True})[0], 200)
        with closing(self.connect()) as db:
            self.assertFalse(job_store.complete_render(db, "render", [{"filename": "late.mp4"}]))
            self.assertEqual(job_store.next_job(db)["state"], "restoring")
            job_store.complete_cancellation(db, "render", True)
        view = self.http("GET", JOBS + "/render")[2]
        self.assertEqual(view["state"], "cancelled")
        self.assertEqual(view["artifacts"], [])
        self.assertFalse(view["cancel_requested"])
        with closing(self.connect()) as db:
            self.assertIsNone(job_store.next_job(db))

    def test_wait_expiry_keeps_job_and_terminal_replay_after_restart(self):
        self.submit("waited")
        start = time.monotonic()
        response = self.http("GET", JOBS + "/waited?wait=1")
        self.assertGreaterEqual(time.monotonic() - start, .9)
        self.assertEqual(response[2]["state"], "queued")
        with closing(self.connect()) as db:
            job_store.cancel(db, "waited")
        self.assertEqual(self.http("GET", JOBS + "/waited?wait=90")[2]["state"], "cancelled")
        with closing(self.connect()) as reopened:
            row, created = job_store.submit(reopened, "waited", "qwen_image", PAYLOAD["input"]["prompt"], None, 240)
            self.assertFalse(created)
            self.assertEqual(job_store.state_of(reopened, row), "cancelled")

    def test_artifact_and_browser_guards(self):
        self.submit("asset")
        path = JOBS + "/asset/artifacts/0"
        self.assertEqual(self.http("GET", path)[0], 409)
        relative = "Steelbloom/asset"
        fake = self.path / "comfyui/app/output" / relative / "image_1.png"
        fake.parent.mkdir(parents=True)
        fake.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        artifact = {"filename": fake.name, "subfolder": relative, "metadata": {"width": 1280}}
        with closing(self.connect()) as db:
            job_store.update(db, "asset", state="succeeded", output=json.dumps([artifact]))
        with patch.object(Path, "home", return_value=self.path):
            status, headers, body = self.http("GET", path)
            self.assertEqual((status, headers["Content-Type"], body), (200, "image/png", fake.read_bytes()))
            self.assertEqual(self.http("GET", JOBS + "/asset/artifacts/1")[0], 404)
        self.assertEqual(self.http("POST", JOBS + "/asset/cancel")[0], 415)
        self.assertEqual(self.http("GET", JOBS, Origin="https://untrusted.example")[0], 403)

    def test_interrupt_is_explicit_scoped_and_idempotent(self):
        self.create_render()
        request = {"model": "qwen4-35b-a3b", "messages": [{"role": "user", "content": "Hello"}]}
        chat = "/v1/chat/completions"
        with patch.object(model_api, "CHAT_WAIT", 0):
            for _ in range(3):
                self.assertEqual(self.http("POST", chat, request)[0], 503)
        invalid = self.http("POST", chat, request, **{"X-Steelbloom-Interrupt": "other", "Idempotency-Key": "turn"})
        self.assertEqual((invalid[0], invalid[1]["x-should-retry"]), (409, "false"))
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM side_turns").fetchone()[0], 0)
            self.assertEqual(side_queue.enqueue(db, "render", "http-turn"), "http-turn")
            side_queue.transition(db, "http-turn", ("waiting",), "released")
        replay = self.http("POST", chat, request, **{"X-Steelbloom-Interrupt": "render", "Idempotency-Key": "turn"})
        self.assertEqual((replay[0], replay[1]["x-should-retry"]), (409, "false"))

    def test_valid_interrupt_releases_the_explicit_lease(self):
        self.create_render()
        headers = {"X-Steelbloom-Interrupt": "render", "Idempotency-Key": "accepted"}

        def fake_proxy(handler, body, **options):
            self.assertEqual(json.loads(body)["max_tokens"], 512)
            handler.reply(200, "simulated reply")

        with patch.object(self.server.RequestHandlerClass, "proxy", new=fake_proxy):
            with ThreadPoolExecutor(max_workers=1) as pool, closing(self.connect()) as db:
                request = pool.submit(
                    self.http, "POST", "/v1/chat/completions",
                    {"model": "qwen4-35b-a3b", "max_tokens": 1000, "messages": [{"role": "user", "content": "Hello"}]},
                    **headers,
                )
                for _ in range(100):
                    if side_queue.transition(db, "http-accepted", ("waiting",), "ready", ttl=10):
                        break
                    time.sleep(.02)
                self.assertEqual(request.result()[0], 200)
                for _ in range(50):
                    if side_queue.read(db, "http-accepted")["state"] == "released":
                        break
                    time.sleep(.02)
                self.assertEqual(side_queue.read(db, "http-accepted")["state"], "released")

    def test_existing_single_job_database_can_switch_to_fifo(self):
        with closing(self.connect()) as db:
            db.execute("CREATE UNIQUE INDEX one_gpu_job ON jobs ((1)) WHERE state IN ('queued','running','restoring')")
        self.assertEqual(self.submit("first")[0], 202)
        self.assertEqual(self.submit("second")[0], 429)
        with closing(self.connect()) as db:
            job_store.enable_queue(db)
        self.assertEqual(self.submit("second")[0], 202)
        with closing(self.connect()) as db:
            self.assertEqual(job_store.next_job(db)["id"], "first")

    def test_restart_discards_stale_interrupts_and_expired_grants(self):
        self.create_render()
        with closing(self.connect()) as db:
            side_queue.enqueue(db, "render", "expired")
            with db:
                db.execute("UPDATE side_turns SET expires=? WHERE id='expired'", (time.time() - 1,))
            self.assertFalse(side_queue.transition(db, "expired", ("waiting",), "ready"))
            side_queue.enqueue(db, "render", "stale")
            side_queue.cancel_stale(db)
            self.assertEqual(side_queue.read(db, "stale")["state"], "failed")
            self.assertIsNone(side_queue.enqueue(db, "render", "stale"))

    def test_truncated_backend_ack_is_a_recoverable_transport_error(self):
        with patch.object(worker, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.side_effect = IncompleteRead(b'{"prompt')
            with self.assertRaises(OSError):
                worker.request("http://127.0.0.1:8188/prompt", {"prompt": {}})

    def test_locked_unconfirmed_checkpoint_is_never_unlocked(self):
        self.create_render()
        with closing(self.connect()) as db:
            with db:
                db.execute("UPDATE renders SET paused_at=? WHERE job_id='render'", (time.time(),))
                db.execute("INSERT INTO job_control (job_id,pause_phase) VALUES ('render','pausing')")
            with patch.object(worker, "checkpoint_state", return_value="locked"), patch.object(worker, "checkpoint_request") as checkpoint:
                with self.assertRaises(worker.MediaCheckpointError):
                    worker.render_media(db, job_store.get_job(db, "render"))
                checkpoint.assert_not_called()

    def test_recovery_does_not_stop_foreign_work_or_start_offline_chat(self):
        self.create_render()
        with closing(self.connect()) as db:
            with db:
                db.execute("INSERT INTO job_control (job_id,restore_chat) VALUES ('render',0)")
            job_store.update(db, "render", state="restoring")
            with (patch.object(worker, "active", side_effect=lambda name: name == worker.COMFY),
                  patch.object(worker, "checkpoint_state", return_value="running"),
                  patch.object(worker, "request", return_value={"queue_running": [[0, "foreign"]], "queue_pending": []}),
                  patch.object(worker, "unit") as unit,
                  patch.object(worker.time, "sleep")):
                worker.recover(db, job_store.get_job(db, "render"))
                unit.assert_not_called()
                self.assertIsNotNone(job_store.get_job(db, "render")["recovery_error"])
            with patch.object(worker, "active", return_value=False), patch.object(worker, "unit") as unit:
                worker.recover(db, job_store.get_job(db, "render"))
                unit.assert_not_called()
                self.assertEqual(job_store.get_job(db, "render")["qwen_ready"], 0)

    def test_chat_boot_warmup_waits_for_work_and_records_ready_boot(self):
        marker = self.path / "chat-warmed-boot"
        with closing(self.connect()) as db, patch.object(worker, "STATE", self.path):
            with (patch.object(worker, "active", return_value=False),
                  patch.object(worker, "unit") as unit,
                  patch.object(worker, "wait_for") as ready):
                self.assertEqual(self.submit("queued")[0], 202)
                self.assertFalse(worker.warm_chat(db, "boot", marker))
                unit.assert_not_called()
                self.assertFalse(marker.exists())
                job_store.cancel(db, "queued")
                self.assertTrue(worker.warm_chat(db, "boot", marker))
                unit.assert_called_once_with("start", worker.CHAT_UNIT)
                ready.assert_called_once()
                self.assertEqual(marker.read_text(), "boot\n")


if __name__ == "__main__":
    unittest.main()
