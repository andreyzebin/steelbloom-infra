"""One local Dexter observation window per exclusive GPU lease. Never replay actions."""
import base64
from contextlib import closing
import fcntl
from http.client import HTTPConnection, HTTPException
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import subprocess
import time

import job_store
from jobs_api import Problem, problem_response, respond
from runtime import CHAT_MODEL, chat_profiles

STEP = "/api/v1/actions/dexter/step"
RESTORE = "dexter-restore-chat"
PORT = 18102
MAX_BODY = 8 * 1024 * 1024
MAX_OBSERVATIONS = 60
MAX_INSTRUCTION = 1024
START_SECONDS = 60


def recovery_pending(state):
    return (state / RESTORE).exists()


def profile(state):
    try:
        spec = json.loads((state / "dexter-profile.json").read_text())
        model = spec["id"]
        binary = Path(spec["engine_home"]) / "ninfer-serve"
        weights = Path(spec["weights"])
        if (isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", model)
                and model != CHAT_MODEL and model not in job_store.MODELS and model not in chat_profiles(state)
                and binary.is_absolute() and binary.is_file() and os.access(binary, os.X_OK)
                and weights.is_absolute() and weights.is_file()):
            return spec
    except (OSError, ValueError, RecursionError, TypeError, KeyError):
        pass
    return None


def catalog(state):
    spec = profile(state)
    if not spec:
        return []
    observation = {
        "type": "object", "required": ["t", "state"], "additionalProperties": False,
        "properties": {
            "t": {"type": "number", "description": "Time in seconds, oldest observation first"},
            "state": {"type": "array", "minItems": 5, "maxItems": 5, "items": {"type": "number"},
                      "description": "[x, y, left, right, wheel], normalized coordinates and binary buttons"},
            "frame": {"type": "string", "contentEncoding": "base64", "contentMediaType": "image/jpeg",
                      "description": "Baseline JPEG for the last observation and the one 200 ms earlier, if present"},
        },
    }
    return [{"id": spec["id"], "kind": "action", "backend": "ninfer", "endpoint": STEP,
             "input_schema": {"type": "object", "required": ["model", "instruction", "observations"],
                              "additionalProperties": False, "properties": {
                                  "model": {"type": "string", "const": spec["id"]},
                                  "instruction": {"type": "string", "minLength": 1, "maxLength": MAX_INSTRUCTION},
                                  "observations": {"type": "array", "minItems": 1, "maxItems": MAX_OBSERVATIONS,
                                                   "items": observation}}}}]


def number(value):
    try:
        return type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        return False


def cursor(row):
    return (isinstance(row, list) and len(row) == 5 and all(number(v) for v in row)
            and 0 <= row[0] <= 1 and 0 <= row[1] <= 1 and row[2] in (0, 1)
            and row[3] in (0, 1) and abs(row[4]) <= 3.4e38)


def read_step(handler):
    if handler.headers.get_content_type() != "application/json":
        raise Problem(415, "unsupported_media_type", "Dexter accepts application/json")
    lengths = handler.headers.get_all("Content-Length", [])
    if (handler.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
            or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 9):
        raise Problem(400, "invalid_body", "Expected one Content-Length")
    size = int(lengths[0])
    if size > MAX_BODY:
        raise Problem(413, "payload_too_large", f"The JSON body is limited to {MAX_BODY} bytes")
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise Problem(400, "invalid_body", "Incomplete request")
    try:
        body = json.loads(raw.decode("utf-8"))
        if not isinstance(body, dict) or set(body) != {"model", "instruction", "observations"}:
            raise ValueError()
        model, task, observations = body["model"], body["instruction"], body["observations"]
        if not isinstance(model, str) or not isinstance(task, str) or not task.strip() or len(task) > MAX_INSTRUCTION:
            raise ValueError()
        task.encode("utf-8")
        if not isinstance(observations, list) or not 1 <= len(observations) <= MAX_OBSERVATIONS:
            raise ValueError()
        previous = -math.inf
        for obs in observations:
            if (not isinstance(obs, dict) or obs.keys() - {"t", "state", "frame"}
                    or not number(obs.get("t")) or obs["t"] < previous or not cursor(obs.get("state"))):
                raise ValueError()
            previous = obs["t"]
            if "frame" in obs:
                jpeg = base64.b64decode(obs["frame"], validate=True)
                if not jpeg.startswith(b"\xff\xd8\xff") or not jpeg.endswith(b"\xff\xd9"):
                    raise Problem(400, "invalid_frame", "Expected a base64-encoded baseline JPEG")
        if "frame" not in observations[-1]:
            raise Problem(400, "missing_frame", "The last observation must include a JPEG frame")
    except Problem:
        raise
    except (ValueError, RecursionError, TypeError) as error:
        raise Problem(400, "invalid_input", "Expected a model, instruction and ordered Dexter observations") from error
    return model, {"session_id": secrets.token_hex(16), "instruction": task, "observations": observations}


def upstream(path, key, payload=None):
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    with closing(HTTPConnection("127.0.0.1", PORT, timeout=15 if payload else 1)) as conn:
        conn.request("POST" if payload else "GET", path, json.dumps(payload).encode() if payload else None, headers)
        response = conn.getresponse()
        data = response.read(65537)
        if len(data) > 65536 or response.getheader("Content-Type", "").split(";")[0] != "application/json":
            raise ValueError("Invalid Dexter response")
        body = json.loads(data)
        if not isinstance(body, dict):
            raise ValueError("Invalid Dexter response")
        if response.status == 400 and payload:
            reason = body.get("error")
            detail = reason.get("message") if isinstance(reason, dict) else None
            raise Problem(400, "invalid_observation", detail[:300] if isinstance(detail, str) else "Invalid observation")
        if response.status != 200:
            raise ValueError("Dexter unavailable")
        return body


def run_child(lease, spec, payload):
    """The child inherits the open flock description so a worker crash cannot free a live GPU."""
    key = secrets.token_hex(24)
    args = [str(Path(spec["engine_home"]) / "ninfer-serve"), spec["weights"],
            "--host", "127.0.0.1", "--port", str(PORT), "--model-id", spec["id"],
            "--max-concurrency", "1", "--api-key", key]
    with socket.socket() as check:
        check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        check.bind(("127.0.0.1", PORT))
    child = subprocess.Popen(args, pass_fds=(lease.fileno(),), stdin=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + START_SECONDS
        while child.poll() is None:
            if time.monotonic() >= deadline:
                raise Problem(504, "dexter_timeout", "Dexter did not become ready")
            try:
                if upstream("/health", key).get("status") == "ok":
                    break
            except (OSError, HTTPException, ValueError):
                pass
            time.sleep(.2)
        else:
            raise RuntimeError("Dexter exited before becoming ready")
        models = upstream("/v1/models", key).get("data")
        if (not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict)
                or models[0].get("id") != spec["id"] or child.poll() is not None):
            raise RuntimeError("Unexpected Dexter model")
        result = upstream("/v1/step", key, payload)
        rows = result.get("rows")
        if (not isinstance(rows, list) or len(rows) != 4 or not all(cursor(row) for row in rows)
                or result.get("step_status") not in ("none", "complete", "impossible")
                or not number(result.get("first_t")) or not number(result.get("inference_ms"))
                or result["inference_ms"] < 0):
            raise RuntimeError("Invalid Dexter predictions")
        return {"model": spec["id"], **{k: result[k] for k in ("rows", "first_t", "step_status", "inference_ms")}}
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()  # Never reload chat until the child is reaped.


def admit(state, quiescing):
    if quiescing.is_set():
        raise Problem(503, "scheduler_updating", "The scheduler is updating")
    with closing(job_store.connect(state)) as db:
        if job_store.draining(db):
            raise Problem(503, "power_draining", "Shutdown in progress")
        if job_store.next_job(db) or recovery_pending(state):
            raise Problem(503, "gpu_busy", "The scheduler has pending GPU work")


def dispatch(handler, state, quiescing, run_action):
    try:
        if handler.path != STEP or handler.command != "POST":
            raise Problem(404, "route_not_found", "Unknown endpoint")
        if not handler.allowed():
            raise Problem(403, "loopback_required", "Only the loopback endpoint is accepted")
        model, payload = read_step(handler)
        spec = profile(state)
        if not run_action or not spec or spec["id"] != model:
            raise Problem(404, "unknown_model", "The requested action model is unavailable")
        admit(state, quiescing)
        with (state / "inference.lock").open("a") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Problem(503, "gpu_busy", "The GPU is in use") from error
            admit(state, quiescing)
            if handler.disconnected():
                return
            handler.server.dexter_model = spec["id"]
            handler.server.dexter_active.set()
            try:
                result = run_action(lease, spec, payload)
            finally:
                handler.server.dexter_active.clear()
    except Problem as error:
        problem_response(handler, error)
    except sqlite3.Error:
        problem_response(handler, Problem(503, "scheduler_busy", "Cannot verify GPU availability"))
    except (OSError, HTTPException, RuntimeError, subprocess.TimeoutExpired, ValueError, RecursionError):
        problem_response(handler, Problem(502, "dexter_failed", "The action runtime could not complete the step"))
    else:
        respond(handler, 200, result)
