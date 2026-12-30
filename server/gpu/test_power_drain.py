"""Isolated Linux socket, SQLite, and loopback tests. No power commands or real engines."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
import time
import unittest
from unittest.mock import Mock, patch

import job_store
import model_api
import power_drain as gate
import worker


class PowerDrainTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))
        self.path.chmod(0o2710)
        self.enterContext(patch.object(gate, "SOCKET", self.path / "gpu.sock"))
        account = self.enterContext(patch.object(gate, "pwd")).getpwnam.return_value
        account.pw_uid = os.getuid() + 1
        account.pw_gid = self.path.stat().st_gid
        self.idle = Mock(return_value=True)
        self.db = self.enterContext(closing(job_store.initialize(self.path)))
        self.stopping = Event()
        self.server = self.enterContext(gate.serve(self.path, self.connect, self.stopping, self.idle))
        self.assertIsNotNone(self.server)
        # Test both ends under the unprivileged test runner, keeping real SO_PEERCRED.
        self.server.uid = os.getuid()

    def connect(self):
        return job_store.connect(self.path)

    def peer(self):
        conn = self.enterContext(socket.socket(socket.AF_UNIX))
        conn.settimeout(3)
        conn.connect(str(gate.SOCKET))
        return conn

    def exchange(self, conn, action, **fields):
        gate.send(conn, action=action, **fields)
        return gate.receive(conn, time.monotonic() + 3)

    def prepare(self, operation="one", boot=None):
        conn = self.peer()
        result = self.exchange(conn, "prepare", operation_id=operation, boot_id=boot or gate.boot_id())
        return conn, result

    def commit(self):
        conn, grant = self.prepare()
        result = self.exchange(conn, "commit", token=grant["token"])
        self.assertEqual(result["state"], "committed")
        return conn

    def submit(self, db):
        return job_store.submit(db, "legacy", "qwen_image", "test", None, 60, legacy=True)

    def test_private_socket_denies_other_uid_and_old_boot(self):
        self.assertEqual(gate.SOCKET.stat().st_mode & 0o777, 0o660)
        self.server.uid += 1
        self.assertEqual(gate.receive(self.peer(), time.monotonic() + 2)["code"], "forbidden")
        self.server.uid -= 1
        self.assertEqual(self.prepare(boot="previous-boot")[1]["code"], "boot_mismatch")
        self.assertFalse(job_store.draining(self.db))
        self.idle.assert_not_called()

    def test_busy_stream_job_and_engine_do_not_block_admission(self):
        with (self.path / "inference.lock").open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            self.assertEqual(self.prepare()[1]["code"], "busy")
        self.submit(self.db)
        self.assertEqual(self.prepare()[1]["code"], "busy")
        self.assertTrue(job_store.claim(self.db, "legacy"))
        self.assertEqual(self.prepare()[1]["code"], "busy")
        job_store.update(self.db, "legacy", state="failed")
        self.idle.return_value = False
        self.assertEqual(self.prepare()[1]["code"], "busy")
        self.idle.side_effect = OSError()
        self.assertEqual(self.prepare("unavailable")[1]["code"], "unavailable")
        self.assertFalse(job_store.draining(self.db))

    def test_disconnect_and_expired_permission_release_admission(self):
        conn, _ = self.prepare()
        conn.close()
        for _ in range(100):
            if not job_store.draining(self.db):
                break
            time.sleep(.01)
        self.assertFalse(job_store.draining(self.db))
        with patch.object(gate, "TOKEN_SECONDS", .1):
            conn, _ = self.prepare("short")
            self.assertEqual(gate.receive(conn, time.monotonic() + 2)["code"], "expired")
        self.assertFalse(job_store.draining(self.db))

    def test_stale_commit_fails_if_client_or_server_was_suspended(self):
        with patch.object(gate.time, "clock_gettime", side_effect=[0, 1, 600]):
            conn, grant = self.prepare()
            self.assertEqual(self.exchange(conn, "commit", token=grant["token"])["code"], "expired")
        self.assertFalse(job_store.draining(self.db))

    def test_token_is_one_use_and_engine_is_checked_at_commit(self):
        conn, grant = self.prepare()
        self.assertEqual(self.prepare("parallel")[1]["code"], "busy")
        self.assertEqual(self.exchange(conn, "commit", token="wrong")["code"], "invalid_request")
        self.assertEqual(self.prepare()[1]["code"], "already_used")
        conn, _ = self.prepare("next")
        self.assertEqual(self.exchange(conn, "commit", token=grant["token"])["code"], "invalid_request")
        conn, grant = self.prepare("last")
        self.idle.return_value = False
        self.assertEqual(self.exchange(conn, "commit", token=grant["token"])["code"], "busy")
        self.assertFalse(job_store.draining(self.db))

    def test_commit_is_durable_until_explicit_rollback_or_reboot(self):
        conn = self.commit()
        self.assertEqual(self.exchange(conn, "rollback")["state"], "rolled_back")
        self.assertFalse(job_store.draining(self.db))
        self.assertEqual(self.prepare()[1]["code"], "already_used")
        conn, grant = self.prepare("accepted")
        self.exchange(conn, "commit", token=grant["token"])
        self.assertEqual(self.exchange(conn, "accepted")["state"], "accepted")
        gate.recover(self.db)
        with self.assertRaises(job_store.Draining):
            self.submit(self.db)
        with patch.object(gate, "boot_id", return_value="new-boot"):
            gate.recover(self.db)
            self.assertTrue(self.submit(self.db)[1])

    def test_restart_reopens_prepared_but_not_an_unknown_result(self):
        gate.prepare(self.db, "old", gate.boot_id())
        gate.recover(self.db)
        self.assertFalse(job_store.draining(self.db))
        self.commit().close()
        with closing(self.connect()) as db:
            gate.recover(db)
            self.assertTrue(job_store.draining(db))
            self.assertEqual(db.execute(
                "SELECT state FROM power_drains WHERE operation_id='one'"
            ).fetchone()[0], "committed")

    def test_submit_vs_shutdown_has_one_winner(self):
        for i in range(10):
            start = Barrier(2)
            def submit():
                with closing(self.connect()) as db:
                    start.wait(timeout=2)
                    try:
                        return job_store.submit(db, str(i), "qwen_image", "test", None, 60, legacy=True)[1]
                    except job_store.Draining:
                        return False
            with ThreadPoolExecutor(max_workers=1) as pool:
                job = pool.submit(submit)
                start.wait(timeout=2)
                conn, result = self.prepare(str(i))
                self.assertNotEqual(job.result(), result["ok"])
                if result["ok"]:
                    self.exchange(conn, "commit", token=result["token"])
                    self.exchange(conn, "rollback")
                else:
                    self.assertEqual(result["code"], "busy")
                    job_store.cancel(self.db, str(i))

    def test_drain_closes_legacy_sql_and_http_while_status_is_available(self):
        api = self.enterContext(model_api.create_server(self.path, self.connect, port=0))
        thread = Thread(target=api.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(api.shutdown)

        def http(path, data=None, **headers):
            with closing(HTTPConnection("127.0.0.1", api.server_port, timeout=3)) as conn:
                body = json.dumps(data) if data is not None else None
                conn.request("GET" if body is None else "POST", path, body,
                             {"Content-Type": "application/json", **headers})
                response = conn.getresponse()
                return response.status, json.load(response)

        in_proxy, finish = Event(), Event()

        def hold_stream(handler, body):
            in_proxy.set()
            finish.wait(3)
            handler.reply(200, "simulated inference")

        with (patch.object(api.RequestHandlerClass, "proxy", hold_stream),
              ThreadPoolExecutor(max_workers=1) as pool):
            pending = pool.submit(http, "/v1/chat/completions", {"stream": True})
            try:
                self.assertTrue(in_proxy.wait(2))
                self.assertEqual(self.prepare("stream")[1]["code"], "busy")
            finally:
                finish.set()
            self.assertEqual(pending.result()[0], 200)

        conn, grant = self.prepare()
        with self.assertRaises(job_store.Draining):
            self.submit(self.db)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Shutdown"), self.db:
            self.db.execute("INSERT INTO jobs(id,prompt,seed,timeout,state,created,updated) "
                            "VALUES ('old-cli','x',1,10,'queued',0,0)")
        self.assertEqual(http("/api/v1/health")[1], {"status": "ok", "ready": False, "draining": True})
        self.assertFalse(http("/api/v1/status")[1]["ready"])
        data = {"model": "qwen-image", "input": {"prompt": "test"}}
        headers = {"Idempotency-Key": "http"}
        self.assertEqual(http("/api/v1/jobs", data, **headers)[1]["code"], "power_draining")
        self.assertEqual(http("/v1/chat/completions", {})[1]["error"]["code"], "power_draining")
        side = {"model": "qwen4-35b-a3b", "input": "test"}
        side_headers = {**headers, "X-Steelbloom-Interrupt": "one"}
        self.assertEqual(http("/v1/responses", side, **side_headers)[1]["error"]["code"], "power_draining")
        self.exchange(conn, "commit", token=grant["token"])
        self.exchange(conn, "rollback")
        self.assertTrue(http("/api/v1/health")[1]["ready"])
        self.assertEqual(http("/api/v1/jobs", data, **headers)[0], 202)

    def test_running_services_must_report_idle(self):
        with (patch.object(worker, "active", return_value=True),
              patch.object(worker, "chat_idle", return_value=False) as chat,
              patch.object(worker, "comfy_idle", return_value=False) as media):
            self.assertFalse(worker.engines_idle())
            chat.return_value = True
            self.assertFalse(worker.engines_idle())
            media.return_value = True
            self.assertTrue(worker.engines_idle())


if __name__ == "__main__":
    unittest.main()
