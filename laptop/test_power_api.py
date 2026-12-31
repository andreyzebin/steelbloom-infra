import http.client
import importlib.util
import json
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import power_api

spec = importlib.util.spec_from_file_location("poweroff", Path(__file__).resolve().parents[1] / "server/poweroff.py")
poweroff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(poweroff)


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=3)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


class PowerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "api.sock"
        self.controller = power_api.Controller(SimpleNamespace(state=self.root))
        self.server = self.enterContext(power_api.create_server(self.path, self.controller))
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def http(self, method, path, **headers):
        connection = UnixHTTP(self.path)
        try:
            connection.request(method, "/api/v1/power" + path, headers=headers)
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()

    def test_idempotency_blocks_concurrent_and_cross_origin(self):
        finish = Event()
        self.addCleanup(finish.set)
        headers = {"Idempotency-Key": "same"}
        with patch.object(self.controller, "execute", side_effect=lambda *_: finish.wait(3)) as execute:
            self.assertEqual(self.http("POST", "/wake", **headers)[0], 202)
            self.assertEqual(self.http("POST", "/wake", **headers)[0], 200)
            self.assertEqual(self.http("POST", "/shutdown", **headers)[1]["code"], "idempotency_conflict")
            self.assertEqual(self.http("POST", "/shutdown", **{"Idempotency-Key": "other"})[0], 409)
            self.assertEqual(self.http("POST", "/wake", Origin="https://example.org", **headers)[0], 403)
            self.assertEqual(self.http("GET", "/operations/same")[1]["state"], "pending")
            execute.assert_called_once_with("same", "wake")
        restarted = power_api.Controller(SimpleNamespace(state=self.root))
        self.assertEqual(restarted.operation("same")["state"], "unknown")

    def test_wake_sends_magic_packet_on_the_configured_link(self):
        self.controller.config.mac = "02:00:00:00:00:01"
        self.controller.config.source = "192.0.2.1"
        self.controller.config.broadcast = "192.0.2.255"
        with patch.object(self.controller, "observe", side_effect=[None, "new-boot"]):
            with patch.object(power_api.socket, "socket") as factory:
                sender = factory.return_value.__enter__.return_value
                self.assertEqual(self.controller.wake(), ("succeeded", "ssh_verified"))
                sender.bind.assert_called_once_with(("192.0.2.1", 0))
                sender.sendto.assert_called_once_with(b"\xff"*6 + bytes.fromhex("020000000001")*16, ("192.0.2.255", 9))

    def test_wake_and_tunnel_use_discovered_address(self):
        self.controller.config.mac = "02:00:00:00:00:01"
        self.controller.config.source = "192.0.2.1"
        self.controller.config.broadcast = "192.0.2.2"
        self.controller.discovery = Mock()
        self.controller.discovery.resolve.return_value = "192.0.2.3"
        self.assertEqual(self.http("GET", "/target"), (200, {"host": "192.0.2.3"}))
        with patch.object(self.controller, "observe", side_effect=[None, "new-boot"]):
            with patch.object(power_api.socket, "socket") as factory:
                sender = factory.return_value.__enter__.return_value
                self.assertEqual(self.controller.wake(), ("succeeded", "ssh_verified"))
                self.assertEqual(sender.sendto.call_args.args[1], ("192.0.2.3", 9))
        self.controller.discovery.resolve.return_value = None
        self.assertEqual(self.http("GET", "/target")[1]["code"], "wake_router_not_found")

    def test_helper_invokes_fixed_command_only_after_grant(self):
        boot = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        key = "test"
        phases = [
            {"ok":True, "state":"prepared", "boot_id":boot, "operation_id":key, "token":"a"*32},
            {"ok":True, "state":"committed", "boot_id":boot, "operation_id":key},
            {"ok":True, "state":"rolled_back"},
        ]
        stream = Mock()
        with patch.object(poweroff, "exchange", side_effect=phases) as exchange:
            with patch.object(poweroff.subprocess, "run", return_value=SimpleNamespace(returncode=1, stderr="test refusal")) as run:
                result = poweroff.poweroff(stream, key, boot)
                self.assertEqual(result["code"], "poweroff_refused")
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0], poweroff.COMMAND)
                self.assertEqual(exchange.call_args.args[1], {"action":"rollback"})
        with patch.object(poweroff, "exchange", return_value={"ok":False,"code":"busy"}):
            with patch.object(poweroff.subprocess, "run") as run:
                self.assertEqual(poweroff.poweroff(stream, key, boot)["code"], "busy")
                run.assert_not_called()
        with patch.object(poweroff, "exchange", side_effect=phases[:2]) as exchange:
            with patch.object(poweroff.subprocess, "run", side_effect=subprocess.TimeoutExpired(poweroff.COMMAND, 15)):
                self.assertEqual(poweroff.poweroff(stream, key, boot)["code"], "outcome_unknown")
                self.assertEqual(exchange.call_count, 2)
