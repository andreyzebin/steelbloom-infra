"""Loopback HTTP facade for the Steelbloom SSH forward and Wake-on-LAN."""
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import select
from pathlib import Path
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

HOST, PORT = "127.0.0.1", 18197
BACKEND_PORT = 18198
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
PANEL = Path(__file__).with_name("local_gateway.html")
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "steelbloom" / "gateway-models.json"
CATALOGS = {"/v1/models", "/api/v1/models"}
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade", "host", "expect"}
WAKE_TIMEOUT = 100
MAX_BODY = 64 * 1024**2


class PowerConnection(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(RUNTIME / "steelbloom-power.sock"))


def probe(path="/api/v1/health"):
    try:
        with closing(HTTPConnection(HOST, BACKEND_PORT, timeout=1.5)) as connection:
            connection.request("GET", path)
            response = connection.getresponse()
            if response.status == 200:
                return json.load(response)
    except (OSError, ValueError, HTTPException):
        pass
    return None


class Gateway:
    def __init__(self):
        self.condition = threading.Condition()
        self.waking = False
        self.last_error = None
        self.catalog_lock = threading.Lock()
        try:
            self.catalogs = json.loads(CACHE.read_text())
        except (OSError, ValueError):
            self.catalogs = {}

    def catalog(self, path, value=None):
        with self.catalog_lock:
            if value is not None and value != self.catalogs.get(path):
                self.catalogs[path] = value
                try:
                    CACHE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    temporary = CACHE.with_suffix(".tmp")
                    temporary.write_text(json.dumps(self.catalogs))
                    temporary.replace(CACHE)
                except OSError:
                    pass
            return self.catalogs.get(path)

    def start_wake(self):
        with self.condition:
            if self.waking:
                return
            self.waking, self.last_error = True, None
            threading.Thread(target=self.wake, daemon=True).start()

    def wake(self):
        error = "Сервер не вышел на связь за отведённое время"
        try:
            subprocess.run(["systemctl", "--user", "start", "steelbloom-ssh-tunnel.service"],
                           check=True, timeout=8, stdout=subprocess.DEVNULL)
            deadline = time.monotonic() + WAKE_TIMEOUT
            wake_requested = False
            while time.monotonic() < deadline:
                health = probe()
                if health and health.get("ready"):
                    error = None
                    return
                if health is None and not wake_requested:
                    with closing(PowerConnection("localhost", timeout=5)) as connection:
                        connection.request("POST", "/api/v1/power/wake", body=b"",
                                           headers={"Idempotency-Key": uuid4().hex})
                        response = connection.getresponse()
                        response.read()
                        if response.status not in (200, 202, 409):
                            raise OSError("Wake request refused")
                        wake_requested = response.status != 409
                time.sleep(2)
        except (OSError, HTTPException, subprocess.SubprocessError):
            error = "Не удалось запустить туннель или обратиться к локальному Power API"
        finally:
            with self.condition:
                self.waking, self.last_error = False, error
                self.condition.notify_all()

    def wait_ready(self):
        self.start_wake()
        with self.condition:
            self.condition.wait_for(lambda: not self.waking, WAKE_TIMEOUT + 12)
            return not self.waking and self.last_error is None


class Handler(BaseHTTPRequestHandler):
    gateway = Gateway()

    def log_message(self, *_):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(25)

    def send_body(self, status, data, mime="application/json"):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def error(self, code, message):
        self.send_body(code, {"error": {"message": message, "type": "steelbloom_gateway"}})

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def do_DELETE(self):
        self.dispatch()

    do_PATCH = do_DELETE

    def dispatch(self):
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        if (host not in (f"localhost:{PORT}", f"{HOST}:{PORT}")
                or (origin and origin != f"http://{host}")
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            self.error(403, "Use the local Steelbloom address")
            return
        path = urlsplit(self.path).path
        if self.command == "GET" and path == "/":
            self.send_body(200, PANEL.read_bytes(), "text/html; charset=utf-8")
        elif self.command == "GET" and path == "/local/status":
            status = probe("/api/v1/status")
            self.send_body(200, {"reachable": status is not None, "waking": self.gateway.waking,
                                 "error": self.gateway.last_error, "scheduler": status})
        elif path.startswith(("/v1/", "/api/v1/")):
            self.forward(path)
        else:
            self.error(404, "Unknown Steelbloom route")

    def forward(self, path):
        if self.command == "GET" and path in CATALOGS:
            value = probe(path)
            catalog = self.gateway.catalog(path, value)
            if catalog is not None:
                self.send_body(200, catalog)
                return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = -1
        if self.headers.get("Transfer-Encoding") or not 0 <= size <= MAX_BODY:
            self.error(413, "Request body exceeds the local gateway limit or uses unsupported framing")
            return
        try:
            body = self.rfile.read(size) if size else None
        except OSError:
            return
        if size and len(body) != size:
            return
        ready = probe()
        wakes_server = self.command != "GET" or "/artifacts/" in path
        if wakes_server and not (ready or {}).get("ready"):
            if not self.gateway.wait_ready():
                self.error(503, self.gateway.last_error or "Steelbloom is not ready")
                return
            try:
                if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                    return
            except OSError:
                return
        if not wakes_server and ready is None:
            self.error(503, "Steelbloom is offline")
            return
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in HOP_HEADERS | {"origin", "cookie"}}
        response_started = False
        try:
            with closing(HTTPConnection(HOST, BACKEND_PORT, timeout=720)) as upstream:
                upstream.request(self.command, self.path, body, headers)
                response = upstream.getresponse()
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in HOP_HEADERS | {"set-cookie", "server", "date"}:
                        self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                response_started = True
                self.close_connection = True
                while data := response.read1(65536):
                    self.wfile.write(data)
                    self.wfile.flush()
        except (OSError, HTTPException):
            if not response_started:
                try:
                    self.error(503, "Соединение со Steelbloom прервалось")
                except OSError:
                    pass


if __name__ == "__main__":
    os.umask(0o077)
    with ThreadingHTTPServer((HOST, PORT), Handler) as server:
        server.serve_forever()
