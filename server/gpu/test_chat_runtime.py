"""Profile selection and GPU handoff with isolated state and simulated engines."""
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import job_store
import runtime
import side_queue
import worker


class ChatRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        job_store.initialize(self.state).close()
        self.enterContext(patch.object(worker, "STATE", self.state))
        self.binary = self.state / "ninfer-serve"
        self.binary.touch(mode=0o700)
        self.model = self.state / "model with spaces.ninfer"
        self.table = self.state / "engram.ninfer"
        self.model.touch()
        self.table.touch()
        self.base = self.state / "chat-profiles.json"
        self.extra = self.state / "ninfer-profiles.json"
        self.seppia = {"weights": [str(self.model)], "kv_disk": str(self.state / "kv")}
        self.ninfer = {"engine": "ninfer", "engine_home": str(self.state),
                       "weights": [str(self.model), str(self.table)],
                       "expert_residency": "disk", "max_context": 65536}
        self.base.write_text(json.dumps({"seppia-test": self.seppia}))
        self.extra.write_text(json.dumps({"ninfer-test": self.ninfer}))
        (self.state / "seppia-admin.key").write_text("fixture")

        self.running = {worker.CHAT_UNIT}
        self.events = []
        self.admitted = 0
        self.enterContext(patch.object(worker, "unit", side_effect=self.unit))
        self.enterContext(patch.object(worker, "active", side_effect=self.running.__contains__))
        self.enterContext(patch.object(worker, "unit_identity", side_effect=lambda name: f"boot:{name}:fixture"))
        self.enterContext(patch.object(worker, "request", side_effect=self.request))

    def unit(self, action, name):
        self.events.append((action, name))
        if action == "start":
            self.assertFalse(self.running - {name}, "simultaneous GPU owners")
            self.running.add(name)
        else:
            self.running.discard(name)

    def request(self, url, data=None, **options):
        if url == worker.COMFY_URL + "/queue":
            self.assertIn(worker.COMFY, self.running)
            return {"queue_running": [], "queue_pending": []}
        self.assertIn(worker.CHAT_UNIT, self.running)
        model, engine = runtime.selected_profile(self.state)
        if engine == "ninfer":
            self.assertEqual(url, worker.CHAT_URL + "/v1/load")
            return {"model": model, "requests": {"admitted": self.admitted, "running": 0, "waiting": 0}}
        if url == worker.CHAT_ADMIN_URL + "/admin/cache/park":
            self.assertEqual(data, {"model": model})
            self.assertEqual(options["extra_headers"], {"X-Admin-Key": "fixture"})
            self.events.append(("park", model))
            return {"status": "ok", "parked": 1}
        self.assertEqual(url, worker.CHAT_URL + "/health")
        return {"ready": True, "model": model, "running": 0, "waiting": 0}

    def test_strict_catalog_and_precedence(self):
        self.extra.write_text(json.dumps({
            "ninfer-test": self.ninfer, runtime.CHAT_MODEL: self.ninfer, "seppia-test": self.ninfer,
            "unknown": {**self.ninfer, "engine": "other"}, "seppia-in-extras": self.seppia,
            "absent-engine": {"weights": [str(self.model)], "max_context": 2048},
            "bad-window": {**self.ninfer, "max_context": False},
            "bad-id\nX=1": self.ninfer,
        }))
        profiles = runtime.chat_profiles(self.state)
        self.assertEqual(profiles, {"seppia-test": self.seppia, "ninfer-test": self.ninfer})
        self.binary.chmod(0o600)
        self.assertNotIn("ninfer-test", runtime.chat_profiles(self.state))
        self.binary.chmod(0o700)
        self.table.unlink()
        self.assertNotIn("ninfer-test", runtime.chat_profiles(self.state))
        self.extra.write_text("{")
        self.assertEqual(runtime.chat_profiles(self.state), {"seppia-test": self.seppia})

    def test_atomic_env_and_return_to_default(self):
        runtime.select_chat(self.state, "ninfer-test")
        env = runtime.chat_settings(self.state)
        self.assertEqual(runtime.selected_profile(self.state), ("ninfer-test", "ninfer"))
        self.assertIn(f'STEELBLOOM_WEIGHTS="{self.model}"', env)
        self.assertIn(f'STEELBLOOM_NINFER_ENGRAM="{self.table}"', env)
        self.assertIn("STEELBLOOM_NINFER_EXPERT_RESIDENCY=disk", env)
        self.assertIn("STEELBLOOM_NINFER_MAX_CONTEXT=65536", env)
        self.assertIn("STEELBLOOM_NINFER_VISION=0", env)
        self.assertNotIn("KV_DISK", env)
        self.extra.write_text(json.dumps({"vision": {**self.ninfer, "weights": [str(self.model)], "vision": True}}))
        runtime.select_chat(self.state, "vision")
        self.assertNotIn("NINFER_ENGRAM", runtime.chat_settings(self.state))
        self.assertIn("NINFER_VISION=1", runtime.chat_settings(self.state))
        with patch.object(Path, "replace", side_effect=OSError("read-only")):
            with self.assertRaises(OSError):
                runtime.select_chat(self.state, "seppia-test")
        self.assertEqual(runtime.selected_chat(self.state), "vision")
        runtime.select_chat(self.state, "seppia-test")
        self.assertEqual(runtime.selected_profile(self.state), ("seppia-test", "seppia"))
        self.assertNotIn("NINFER_", runtime.chat_settings(self.state))
        runtime.select_chat(self.state, runtime.CHAT_MODEL)
        self.assertIsNone(runtime.chat_settings(self.state))
        self.assertEqual(runtime.selected_engine(self.state), "seppia")

    def test_ninfer_probe_fails_closed(self):
        counts = {"admitted": 0, "running": 0, "waiting": 0}
        for payload in (None, {}, {"status": "ok"}, {"model": "other", "requests": counts},
                        {"model": "x", "requests": {**counts, "admitted": False}}):
            self.assertFalse(runtime.chat_health("x", "ninfer", payload)["ready"])
        for field in counts:
            payload = {"model": "x", "requests": {**counts, field: 1}}
            status = runtime.chat_health("x", "ninfer", payload)
            self.assertTrue(status["ready"])
            self.assertFalse(status["idle"])

    def test_basalt_probe_distinguishes_loaded_from_idle(self):
        counts = {"running": 0, "queued": 0, "preempted": 0}
        payload = {"service": "basalt", "model": "glimmer", "loaded": True, "loading": False,
                   "asleep": False, "concurrency": counts, "activity": {"in_flight": 0}}
        self.assertTrue(runtime.chat_health("glimmer", "basalt", payload)["idle"])
        for field in counts:
            status = runtime.chat_health("glimmer", "basalt", {**payload, "concurrency": {**counts, field: 1}})
            self.assertTrue(status["ready"])
            self.assertFalse(status["idle"])
        for change in ({"model": "other"}, {"loading": True}, {"asleep": True},
                       {"concurrency": {"running": 0}}, {"activity": {"in_flight": False}}):
            self.assertFalse(runtime.chat_health("glimmer", "basalt", {**payload, **change})["ready"])

    def test_adapter_profile_requires_file_and_clears_on_switch(self):
        adapter = self.state / "adapter with spaces.gguf"
        self.extra.write_text(json.dumps({
            "base": self.ninfer,
            "with-adapter": {**self.ninfer, "adapter": str(adapter)},
        }))
        self.assertNotIn("with-adapter", runtime.chat_profiles(self.state))
        adapter.touch()
        runtime.select_chat(self.state, "with-adapter")
        self.assertIn(f'STEELBLOOM_NINFER_ADAPTER="{adapter}"', runtime.chat_settings(self.state))
        runtime.select_chat(self.state, "base")
        self.assertNotIn("STEELBLOOM_NINFER_ADAPTER", runtime.chat_settings(self.state))

    def test_roundtrip_drains_and_parks_only_seppia(self):
        worker.switch_chat_profile("ninfer-test")
        self.admitted = 1
        self.assertFalse(worker.engines_idle())
        self.admitted = 0
        self.assertTrue(worker.engines_idle())
        worker.switch_chat_profile(runtime.CHAT_MODEL)
        cycle = [("stop", worker.CHAT_UNIT), ("start", worker.CHAT_UNIT)]
        self.assertEqual(self.events, [("park", runtime.CHAT_MODEL)] + cycle + cycle)

    def test_same_profile_recovers_dead_unit_and_waits_for_warmup(self):
        runtime.select_chat(self.state, "ninfer-test")
        self.running.clear()
        with patch.object(worker, "wait_for", wraps=worker.wait_for) as wait:
            worker.switch_chat_profile("ninfer-test")
            self.assertEqual(wait.call_args.args[1], 150)
            worker.switch_chat_profile("ninfer-test")
        self.assertEqual(self.events, [("start", worker.CHAT_UNIT)])

    def test_rollback_restores_exact_previous_environment_after_catalog_replacement(self):
        runtime.select_chat(self.state, "ninfer-test")
        previous = runtime.chat_settings(self.state)

        def fail_start(action, name):
            self.unit(action, name)
            if action == "start" and runtime.selected_engine(self.state) == "seppia":
                self.extra.unlink()
                raise RuntimeError("test startup failed")

        with patch.object(worker, "unit", side_effect=fail_start):
            with self.assertRaisesRegex(RuntimeError, "Could not load seppia-test"):
                worker.switch_chat_profile("seppia-test")
        self.assertEqual(runtime.chat_settings(self.state), previous)
        self.assertTrue(worker.engines_idle())
        self.assertEqual(self.events, [("stop", worker.CHAT_UNIT), ("start", worker.CHAT_UNIT)] * 2)

    def test_startup_timeout_restores_seppia(self):
        wait_for = worker.wait_for

        def timeout(probe, seconds, description):
            if seconds == 150:
                raise TimeoutError("test cold load")
            wait_for(probe, seconds, description)

        with patch.object(worker, "wait_for", side_effect=timeout):
            with self.assertRaisesRegex(RuntimeError, "test cold load"):
                worker.switch_chat_profile("ninfer-test")
        self.assertEqual(runtime.selected_profile(self.state), (runtime.CHAT_MODEL, "seppia"))
        self.assertTrue(worker.engines_idle())
        self.assertEqual(self.events.count(("park", runtime.CHAT_MODEL)), 1)

    def test_media_admission_waits_for_existing_comfy_listener(self):
        self.running.add(worker.COMFY)
        with closing(job_store.connect(self.state)) as db:
            job_store.submit(db, "render", "qwen_image", "fixture", 7, 240)
            self.assertTrue(job_store.claim(db, "render"))
            with (patch.object(worker, "comfy_idle", side_effect=[ConnectionRefusedError(), True, True]) as idle,
                  patch.object(worker.time, "sleep"),
                  patch.object(worker, "start_media") as start):
                worker.execute(db, job_store.get_job(db, "render"))
            self.assertEqual(idle.call_count, 3)
            start.assert_called_once()
            self.assertEqual(job_store.get_job(db, "render")["state"], "running")

    def test_ninfer_comfy_recovery_skips_park_and_disables_checkpoint(self):
        runtime.select_chat(self.state, "ninfer-test")
        with closing(job_store.connect(self.state)) as db:
            job_store.submit(db, "render", "qwen_image", "fixture", 7, 240)
            self.assertTrue(job_store.claim(db, "render"))
            with patch.object(worker, "start_media") as start:
                worker.execute(db, job_store.get_job(db, "render"))
                start.assert_called_once()
            self.assertEqual(self.running, {worker.COMFY})
            self.assertTrue(job_store.control(db, "render")["interrupt_disabled"])
            job_store.update(db, "render", state="restoring", error="fixture")
            worker.recover(db, job_store.get_job(db, "render"))
            self.assertEqual(job_store.get_job(db, "render")["state"], "failed")
        self.assertEqual(runtime.selected_chat(self.state), "ninfer-test")
        self.assertEqual(self.events, [("stop", worker.CHAT_UNIT), ("start", worker.COMFY),
                                       ("stop", worker.COMFY), ("start", worker.CHAT_UNIT)])

    def test_restart_rejects_stale_ninfer_interrupt_before_checkpoint(self):
        runtime.select_chat(self.state, "ninfer-test")
        with closing(job_store.connect(self.state)) as db:
            job_store.submit(db, "render", "qwen_image", "fixture", 7, 240)
            job_store.update(db, "render", state="running", prompt_id="prompt")
            with db:
                db.execute("INSERT INTO renders VALUES ('render',42,84,340,NULL)")
            self.assertEqual(side_queue.enqueue(db, "render", "stale"), "stale")
            with patch.object(worker, "checkpoint_request") as checkpoint:
                worker.handle_side_turn(db, worker.render_record(db, "render"), side_queue.waiting(db, "render"), "prompt")
                checkpoint.assert_not_called()
            self.assertEqual(side_queue.read(db, "stale")["state"], "failed")


if __name__ == "__main__":
    unittest.main()
