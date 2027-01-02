"""Local OpenAI-compatible entry point with a shared inference lease."""
from contextlib import closing
import fcntl
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import select
import socket
import sqlite3
import subprocess
import sys
from threading import Condition, Event
import time
from urllib.parse import urlsplit
from uuid import uuid4

import dexter_api
import job_store
import jobs_api
import media_refs
from runtime import (
    CHAT_ADDRESS, CHAT_ADMIN_URL, CHAT_MODEL, INFERENCE, chat_health, chat_probe_path,
    chat_profiles, selected_chat, selected_profile,
)
import side_queue


def chat_limit(name, default, *, count=False):
    key = f"STEELBLOOM_CHAT_{name}"
    raw = os.environ.get(key, default)
    try:
        if count:
            value = int(raw)
            if value > 0:
                return value
        else:
            value = float(raw)
            if math.isfinite(value) and value >= 0:
                return value
    except ValueError:
        pass
    expected = "a positive integer" if count else "a finite non-negative number of seconds"
    raise ValueError(f"{key} must be {expected}")


GATE_PORT = 18198
MAX_BODY = 32 * 1024 * 1024
CHAT_WAIT = chat_limit("WAIT_SECONDS", 120)
MAX_PENDING_CHATS = chat_limit("MAX_PENDING", 16, count=True)
# Fallback for disconnects and lease changes outside this process, which cannot notify admission.
QUEUE_POLL_SECONDS = .25
MAX_WINDOW_BODY = 64 * 1024
MAX_UPSTREAM_ERROR = 64 * 1024
TEMPLATE_STEP_OVERFLOW = "chat template error: template execution step limit exceeded"


def choose_chat(pending, selected):
    """Finish the selected profile's group, then start the oldest remaining request."""
    for request, model in pending.items():
        if model == selected:
            return request
    return next(iter(pending), None)


class ChatRequest:
    """Track only scheduling and transport metadata for a queued chat."""

    def __init__(self, model):
        self.model = model
        self.request_id = uuid4().hex
        self.accepted_at = time.time()
        self.accepted = time.monotonic()
        self.admitted = None
        self.serving = None
        self.switched = False
        self.status = None
        self.outcome = None

    def allocation(self):
        result = {"kind": "inference", "model": self.model, "phase": "serving"}
        if self.switched and self.serving is None:
            result.update(phase="switching", elapsed_seconds=time.monotonic() - self.admitted)
        return result

    def finish(self):
        outcome = self.outcome
        if outcome is None:
            if self.status is None:
                outcome = "no_response"
            else:
                outcome = "http_error" if self.status >= 400 else "response"
        event = {
            "request_id": self.request_id,
            "model": self.model,
            "accepted_at": self.accepted_at,
            "admitted_after_s": self.admitted - self.accepted if self.admitted is not None else None,
            "serving_after_s": self.serving - self.accepted if self.serving is not None else None,
            "elapsed_s": time.monotonic() - self.accepted,
            "switched": self.switched,
            "status": self.status,
            "outcome": outcome,
        }
        sys.stdout.write("chat_request " + json.dumps(event, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def create_server(state, connect, port=GATE_PORT, *, switch_chat=None, run_action=None):
    quiescing = Event()
    admission = Condition()
    current_round = {}
    pending = {}
    active = None
    last_work = time.monotonic()

    def mark_work():
        nonlocal last_work
        with admission:
            last_work = time.monotonic()

    def idle_seconds():
        with admission:
            if active is not None or current_round or pending:
                return 0
            return max(0, time.monotonic() - last_work)

    def inference_count(*, include_allocation=False):
        with admission:
            waiting = len(current_round) + len(pending)
            streams = int(active is not None)
            if include_allocation:
                return waiting, streams, active.allocation() if active is not None else None
            return waiting, streams

    def native_health(model, engine):
        try:
            with closing(HTTPConnection(CHAT_ADDRESS, timeout=.5)) as upstream:
                upstream.request("GET", chat_probe_path(engine))
                response = upstream.getresponse()
                if response.status == 200:
                    return chat_health(model, engine, json.load(response))
        except (OSError, ValueError, HTTPException):
            pass
        return {"ready": False, "model": model}

    def inference_activity():
        if selected_profile(state)[1] != "seppia":
            return None
        try:
            key = (state / "seppia-admin.key").read_text().strip()
            admin = urlsplit(CHAT_ADMIN_URL)
            with closing(HTTPConnection(admin.netloc, timeout=.4)) as upstream:
                upstream.request("GET", "/admin/requests", headers={"X-Admin-Key": key})
                response = upstream.getresponse()
                if response.status != 200:
                    return None
                requests = json.load(response)["requests"]
            active = [item for item in requests if item["phase"] == "prefill"]
            if len(active) != 1:
                return None
            item = active[0]
            prompt, total, done = (item[field] for field in ("prompt_tokens", "prefill_total", "prefill_done"))
            if not all(type(count) is int for count in (prompt, total, done)) or not 0 <= done <= total <= prompt:
                return None
            return {"phase": "prefill", "prompt_tokens": prompt, "prefill_done": done,
                    "prefill_total": total, "cached_tokens": prompt - total if total else None}
        except (OSError, ValueError, TypeError, KeyError, HTTPException):
            pass
        return None

    class Handler(BaseHTTPRequestHandler):
        chat_request = None

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def allowed(self):
            host = self.headers.get("Host")
            port = self.server.server_port
            if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin == f"http://{host}"

        def reply(self, status, message, *, code="gateway_error", retry=True):
            body = json.dumps({"error": {"message": message, "type": "steelbloom_error", "code": code}}).encode()
            self.send_response(status)
            self.send_header("X-Steelbloom-Scheduler", "/api/v1/status")
            if not retry:
                self.send_header("x-should-retry", "false")
            elif status in (429, 503):
                self.send_header("Retry-After", "3")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith(jobs_api.PREFIX + "/"):
                jobs_api.dispatch(self, connect, quiescing, inference_count)
                return
            if not self.allowed():
                self.reply(403, "Use the loopback endpoint")
                return
            if self.path == "/v1/models":
                self.models()
                return
            if self.path != "/health":
                self.reply(404, "Unknown endpoint")
                return
            self.forward(None)

        def models(self):
            installed = [CHAT_MODEL, *chat_profiles(state)] if switch_chat else [CHAT_MODEL]
            selected = selected_chat(state)
            models = {
                name: {"id": name, "object": "model", "owned_by": "steelbloom",
                       "state": "unavailable" if name == selected else "unloaded"}
                for name in installed
            }
            try:
                with closing(HTTPConnection(CHAT_ADDRESS, timeout=1)) as upstream:
                    upstream.request("GET", "/v1/models")
                    response = upstream.getresponse()
                    if response.status == 200:
                        for item in json.load(response).get("data", []):
                            if item.get("id") in models:
                                models[item["id"]].update(item)
                                models[item["id"]]["state"] = "ready"
            except (OSError, ValueError, HTTPException):
                pass
            for model in models.values():
                model.update(managed_by=INFERENCE["managed_by"], scheduler_status=INFERENCE["status"])
            jobs_api.respond(self, 200, {"object": "list", "data": list(models.values())})

        def do_POST(self):
            if self.path == dexter_api.STEP and run_action is not None:
                mark_work()
                try:
                    dexter_api.dispatch(self, state, quiescing, run_action)
                finally:
                    mark_work()
                return
            if self.path.startswith(jobs_api.PREFIX + "/"):
                jobs_api.dispatch(self, connect, quiescing, inference_count)
                return
            if not self.allowed():
                self.reply(403, "Use the loopback endpoint")
                return
            if self.headers.get_content_type() != "application/json":
                self.reply(415, "Expected application/json")
                return
            if self.path not in {"/v1/chat/completions", "/v1/responses"}:
                self.reply(404, "Unknown endpoint")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if not 0 < length <= MAX_BODY or self.headers.get("Transfer-Encoding"):
                self.reply(400, "Expected a bounded JSON request with Content-Length")
                return
            body = self.rfile.read(length)
            if len(body) != length:
                self.reply(400, "Incomplete request")
                return
            self.forward(body)

        def do_PATCH(self):
            jobs_api.dispatch(self, connect, quiescing, inference_count)

        do_DELETE = do_PATCH

        def forward(self, body):
            nonlocal active
            target = self.headers.get("X-Steelbloom-Interrupt")
            window_target = self.headers.get("X-Steelbloom-Window")
            if body is not None and (target is not None or window_target is not None):
                if quiescing.is_set():
                    self.reply(503, "GPU gateway is updating", retry=False)
                elif target is not None and window_target is not None:
                    self.reply(400, "Choose an immediate turn or an automatic window", retry=False)
                else:
                    self.interactive_turn(body, window_target if target is None else target, auto=target is None)
                return
            if body is None:
                self.schedule(None)
                return

            requested = CHAT_MODEL
            if switch_chat:
                try:
                    requested = json.loads(body).get("model", CHAT_MODEL)
                    if not isinstance(requested, str):
                        raise ValueError()
                except (AttributeError, UnicodeError, ValueError, RecursionError):
                    self.reply(400, "Expected a model request", retry=False)
                    return
                if requested != CHAT_MODEL and requested not in chat_profiles(state):
                    self.reply(404, "Unknown inference profile", code="unknown_model", retry=False)
                    return

            with admission:
                full = len(current_round) + len(pending) >= MAX_PENDING_CHATS
                if not full:
                    trace = ChatRequest(requested)
                    self.chat_request = trace
                    deadline = trace.accepted + CHAT_WAIT if CHAT_WAIT else None
                    pending[self] = requested
            if full:
                self.reply(429, "The chat queue is full", code="chat_queue_full")
                return
            try:
                self.schedule(body, requested, deadline)
            finally:
                with admission:
                    current_round.pop(self, None)
                    pending.pop(self, None)
                    if active is trace:
                        active = None
                    mark_work()
                    admission.notify_all()
                self.chat_request = None
                trace.finish()

        def eligible(self, selected, deadline):
            # Called under admission before probing the GPU and again when committing the slot.
            return (active is None and (deadline is None or time.monotonic() < deadline)
                    and choose_chat(current_round or pending, selected) is self)

        def schedule(self, body, requested=None, deadline=None):
            # A health probe always gets one immediate lease attempt, outside the chat queue.
            try:
                with closing(connect()) as db, (state / "inference.lock").open("a") as lease:
                    while True:
                        if quiescing.is_set():
                            self.reply(503, "GPU gateway is updating")
                            return
                        if body is not None and self.disconnected():
                            return
                        if deadline is not None and time.monotonic() >= deadline:
                            break
                        turn = True
                        if body is not None:
                            with admission:
                                if active is not None:
                                    if deadline is None:
                                        break
                                    admission.wait(min(QUEUE_POLL_SECONDS, deadline - time.monotonic()))
                                    continue
                            selected = selected_chat(state)
                            with admission:
                                turn = self.eligible(selected, deadline)
                        if turn:
                            if job_store.draining(db):
                                self.reply(503, "Shutdown in progress", code="power_draining", retry=False)
                                return
                            if job_store.next_job(db) is None and take_shared(lease):
                                if self.serve_with_lease(db, lease, body, requested, deadline):
                                    return
                                fcntl.flock(lease, fcntl.LOCK_UN)
                        if deadline is None or time.monotonic() >= deadline:
                            break
                        with admission:
                            admission.wait(min(QUEUE_POLL_SECONDS, deadline - time.monotonic()))
            except sqlite3.OperationalError as error:
                if not job_store.is_busy(error):
                    raise
                self.reply(503, "The scheduler's state store is busy", code="scheduler_busy")
                return
            self.reply(503, "The GPU is reserved by the scheduler", code="gpu_busy")

        def serve_with_lease(self, db, lease, body, requested, deadline):
            """Recheck the winner after taking the GPU lease. Never wait in the queue holding it."""
            nonlocal active, current_round, pending
            selected, engine = selected_profile(state)
            switching = requested is not None and switch_chat is not None and (
                requested != selected or
                (engine in ("ninfer", "basalt") and not native_health(selected, engine)["ready"])
            )
            if switching:
                fcntl.flock(lease, fcntl.LOCK_UN)
                if not take_exclusive(lease, 0) or selected_profile(state) != (selected, engine):
                    return False

            if quiescing.is_set() or job_store.draining(db) or job_store.next_job(db) is not None:
                return False
            if dexter_api.recovery_pending(state):
                self.reply(503, "The chat runtime is recovering after a Dexter step", code="chat_recovering")
                return True
            if body is not None:
                with admission:
                    if not self.eligible(selected, deadline):
                        return False
                    # Freeze membership at the first grant. Later arrivals cannot extend this round.
                    if not current_round:
                        current_round, pending = pending, {}
                    del current_round[self]
                    trace = self.chat_request
                    trace.admitted = time.monotonic()
                    trace.switched = switching
                    if not switching:
                        trace.serving = trace.admitted
                    active = trace
                if self.disconnected():
                    return True
                if switching:
                    try:
                        switch_chat(requested)
                    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                        self.reply(503, str(error), code="model_switch_failed", retry=False)
                        return True
                    if self.disconnected():
                        return True
                    with admission:
                        trace.serving = time.monotonic()
            if body is None and engine in ("ninfer", "basalt"):
                health = native_health(selected, engine)
                jobs_api.respond(self, 200 if health["ready"] else 503, health)
            else:
                self.proxy(body)
            return True

        def disconnected(self):
            if not select.select([self.connection], [], [], 0)[0]:
                return False
            try:
                disconnected = self.connection.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                disconnected = True
            if disconnected and self.chat_request is not None:
                self.chat_request.outcome = "disconnected"
            return disconnected

        def interactive_turn(self, body, target, *, auto=False):
            key = self.headers.get("Idempotency-Key", "")
            header = "X-Steelbloom-Window" if auto else "X-Steelbloom-Interrupt"
            if auto and len(body) > MAX_WINDOW_BODY:
                self.reply(400, "A short-window request is limited to 64 KiB", code="window_request_too_large", retry=False)
                return
            try:
                if (not job_store.JOB_ID.fullmatch(target) or not job_store.JOB_ID.fullmatch(key)
                        or len(self.headers.get_all(header, [])) != 1
                        or len(self.headers.get_all("Idempotency-Key", [])) != 1):
                    raise ValueError()
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError()
                content = data.get("input" if self.path == "/v1/responses" else "messages")
                choices = (str, list) if self.path == "/v1/responses" else (list,)
                if not isinstance(content, choices) or not content:
                    raise ValueError()
                current, engine = selected_profile(state)
                if engine != "seppia":
                    self.reply(409, "This inference profile does not support a render window",
                               code="window_unavailable", retry=False)
                    return
                if data.get("model") != current:
                    self.reply(400, f"The render can resume the active inference profile {current}", retry=False)
                    return
                limit = "max_output_tokens" if self.path == "/v1/responses" else "max_tokens"
                tokens = data.pop("max_completion_tokens", data.get(limit, 256))
                if type(tokens) is not int or tokens < 1:
                    raise ValueError()
                if auto and (tokens > 512 or data.get("reasoning_effort", "off") != "off"
                             or b"data:image/" in body or data.get("n", 1) != 1):
                    self.reply(400, "A short window allows one text answer of up to 512 tokens with reasoning off",
                               code="window_request_ineligible", retry=False)
                    return
                data[limit] = min(tokens, 512)
                if auto:
                    data["reasoning_effort"] = "off"
                body = json.dumps(data).encode()
            except (UnicodeError, ValueError, RecursionError):
                self.reply(400, "Expected a render ID, an idempotency key, and a valid model request", retry=False)
                return
            with closing(connect()) as db:
                if job_store.draining(db):
                    self.reply(503, "Shutdown in progress", code="power_draining", retry=False)
                    return
                request_id = side_queue.enqueue(db, target, "http-" + key, auto=auto, profile=current)
                if request_id is None:
                    self.reply(409, "The render cannot accept the requested turn",
                               code="window_unavailable" if auto else "interrupt_conflict", retry=False)
                    return
                deadline = time.monotonic() + side_queue.WAIT_SECONDS
                try:
                    while time.monotonic() < deadline and not self.disconnected():
                        turn = side_queue.read(db, request_id)
                        if turn["state"] == "ready":
                            ttl = side_queue.AUTO_TURN_SECONDS if auto else side_queue.TURN_SECONDS
                            accepted = side_queue.transition(db, request_id, ("ready",), "streaming", ttl=ttl)
                            if accepted:
                                try:
                                    self.proxy(body, timeout=ttl, retry=False)
                                finally:
                                    side_queue.transition(db, request_id, ("streaming",), "released")
                                return
                        elif turn["state"] in ("cancelled", "failed"):
                            self.reply(503, turn["error"] or "Interactive request expired", retry=False)
                            return
                        time.sleep(0.2)
                finally:
                    side_queue.transition(db, request_id, ("waiting", "ready"), "cancelled")
                if not self.disconnected():
                    self.reply(503, "Interactive request expired", retry=False)

        def proxy(self, body, timeout=3600, retry=True):
            headers = {"Accept-Encoding": "identity"}
            if body is not None:
                headers["Content-Type"] = "application/json"
                if b"data:image/" in body:
                    try:
                        with closing(connect()) as db:
                            body = media_refs.attach_references(db, body)
                    except sqlite3.Error as error:
                        print(f"Could not register image references: {type(error).__name__}", flush=True)
            with closing(HTTPConnection(CHAT_ADDRESS, timeout=5)) as upstream:
                try:
                    upstream.connect()
                    upstream.sock.settimeout(timeout)
                    upstream.request(self.command, self.path, body, headers)
                    response = upstream.getresponse()
                except (OSError, HTTPException):
                    self.reply(503, "Model API unavailable", retry=retry)
                    return
                prefix = b""
                if response.status == 400 and "application/json" in response.getheader("Content-Type", ""):
                    try:
                        prefix = response.read(MAX_UPSTREAM_ERROR)
                    except (OSError, HTTPException):
                        self.reply(503, "Model API unavailable", retry=retry)
                        return
                    try:
                        error = json.loads(prefix)["error"]["message"]
                    except (ValueError, KeyError, TypeError, RecursionError):
                        error = None
                    if error == TEMPLATE_STEP_OVERFLOW:
                        self.reply(400, f"The request exceeds the available context size of the chat template: {error}",
                                   code="context_length_exceeded", retry=False)
                        return
                self.send_response(response.status)
                self.send_header("X-Steelbloom-Scheduler", "/api/v1/status")
                if not retry and response.status >= 400:
                    self.send_header("x-should-retry", "false")
                for name in ("Content-Type", "Content-Length"):
                    if response.getheader(name) is not None:
                        self.send_header(name, response.getheader(name))
                self.end_headers()
                try:
                    if prefix:
                        self.wfile.write(prefix)
                    while chunk := response.read1(64 * 1024):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (OSError, HTTPException):
                    if self.chat_request is not None:
                        self.chat_request.outcome = "stream_interrupted"

        def send_response(self, code, message=None):
            super().send_response(code, message)
            if self.chat_request is not None:
                self.chat_request.status = code

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.quiescing = quiescing
    server.gpu_state = state
    server.idle_seconds = idle_seconds
    server.dexter_active = Event()
    server.dexter_model = None
    server.action_catalog = lambda: dexter_api.catalog(state) if run_action is not None else []
    server.action_recovering = lambda: dexter_api.recovery_pending(state)
    server.inference_activity = inference_activity
    return server


def take_shared(lease):
    try:
        fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def take_exclusive(lease, seconds):
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)
