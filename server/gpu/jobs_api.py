"""HTTP representation of the persistent Steelbloom scheduler."""
from contextlib import closing
from datetime import datetime, timezone
from http import HTTPStatus
import json
import os
import re
import shutil
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit

import job_store
import estimates
import media_refs
import side_queue
from runtime import inference_status

PREFIX = "/api/v1"
JOBS = PREFIX + "/jobs"
JOB_ROUTE = re.compile(JOBS + r"/([a-zA-Z0-9_-]{1,64})(/cancel|/artifacts/(0|[1-9][0-9]{0,3}))?")
WORKSPACES = PREFIX + "/workspaces"
WORKSPACE_ROUTE = re.compile(WORKSPACES + r"/([a-zA-Z0-9_-]{1,64})(/references(/(img_[0-9a-f]{24}))?)?")


def profile_view(workflow):
    properties = {"prompt": {"type": "string", "minLength": 1, "maxLength": 8000}}
    required = ["prompt"]
    if workflow.get("reference"):
        properties["reference_id"] = {"type": "string", "pattern": "^img_[0-9a-f]{24}$",
                                      "description": "Reference supplied by the gateway for a user image attachment"}
        required.append("reference_id")
    if duration := workflow.get("duration"):
        properties["duration_seconds"] = {"type": "integer", "minimum": duration["min"],
                                          "maximum": duration["max"], "default": duration["default"]}
    if maximum := workflow.get("max_reference_images"):
        properties["reference_ids"] = {
            "type": "array", "minItems": 1, "maxItems": maximum,
            "items": {"type": "string", "pattern": "^img_[0-9a-f]{24}$"},
            "description": "Ordered user image attachments. The prompt labels them <Picture 1>, <Picture 2>, and so on.",
        }
    return {"id": workflow["model"], "kind": workflow["media_type"].split("/")[0],
            "backend": workflow["backend"], "default_timeout_seconds": workflow["timeout"],
            "input_schema": {"type": "object", "properties": properties, "required": required,
                             "additionalProperties": False}}


class Problem(ValueError):
    def __init__(self, status, code, detail):
        super().__init__(detail)
        self.status = HTTPStatus(status)
        self.code = code


def respond(handler, status, value, *, location=None, retry_after=None, problem=False):
    body = json.dumps(value, ensure_ascii=True).encode()
    handler.send_response(status)
    if location is not None:
        handler.send_header("Location", location)
    if retry_after is not None:
        handler.send_header("Retry-After", str(retry_after))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Type", "application/problem+json" if problem else "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def problem_response(handler, error):
    respond(handler, error.status, {
        "type": "about:blank",
        "title": error.status.phrase,
        "status": error.status.value,
        "code": error.code,
        "detail": str(error),
    }, problem=True, retry_after=3 if error.status in (429, 503) else None)


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def phase(db, row, state):
    if row["recovery_error"] is not None and state not in job_store.FINAL:
        return "recovering"
    if state == "running":
        render = db.execute("SELECT paused_at FROM renders WHERE job_id=?", (row["id"],)).fetchone()
        if render is None:
            return "allocating"
        if render["paused_at"] is not None:
            return "interactive_handoff"
        return "rendering"
    return state


def job_view(db, row):
    url = f"{JOBS}/{row['id']}"
    kind = job_store.media_kind(db, row["id"])
    workflow = job_store.WORKFLOWS[kind]
    outputs = json.loads(row["output"]) if row["output"] else []
    error = None
    state = job_store.state_of(db, row)
    stage = phase(db, row, state)
    control = job_store.control(db, row["id"])
    cancelling = state not in job_store.FINAL and job_store.cancellation_requested(db, row["id"])
    if state == "failed":
        code = (control["failure_code"] if control else None) or "job_failed"
        error = {"code": code, "message": "The scheduler recorded a job failure."}
    return {
        "id": row["id"], "model": workflow["model"], "kind": workflow["media_type"].split("/")[0],
        "backend": workflow["backend"], "state": state,
        "phase": stage, "seed": row["seed"], "timeout_seconds": row["timeout"],
        "interruptible": stage == "rendering" and not cancelling and not (control and control["interrupt_disabled"]),
        "cancellable": state in {"queued", "starting", "running"} and not cancelling,
        "cancel_requested": cancelling,
        "created_at": timestamp(row["created"]), "updated_at": timestamp(row["updated"]),
        "recovery_pending": row["recovery_error"] is not None,
        "artifacts": [
            {"id": str(index), "href": f"{url}/artifacts/{index}", "media_type": workflow["media_type"],
             "filename": item["filename"].rsplit("/", 1)[-1],
             "metadata": {key: item["metadata"][key] for key in ("width", "height", "duration", "fps", "frame_count")
                          if key in item.get("metadata", {})}}
            for index, item in enumerate(outputs)
        ],
        "error": error, "href": url,
    }


def integer_query(query, name, default, minimum, maximum):
    values = query.get(name, [str(default)])
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,3}", values[0]):
        raise Problem(400, "invalid_query", f"{name} must be an integer")
    value = int(values[0])
    if not minimum <= value <= maximum:
        raise Problem(400, "invalid_query", f"{name} must be between {minimum} and {maximum}")
    return value


def read_json(handler):
    if handler.headers.get_content_type() != "application/json":
        raise Problem(415, "unsupported_media_type", "This endpoint accepts application/json")
    length = handler.headers.get("Content-Length", "")
    if handler.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,8}", length):
        raise Problem(400, "invalid_body", "A bounded body with Content-Length is required")
    if int(length) > 65536:
        raise Problem(413, "payload_too_large", "The JSON body is limited to 65536 bytes")
    body = handler.rfile.read(int(length))
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise Problem(400, "invalid_json", "Expected UTF-8 JSON") from error


def submit(handler, db):
    key = handler.headers.get("Idempotency-Key")
    if not key or not job_store.JOB_ID.fullmatch(key) or len(handler.headers.get_all("Idempotency-Key")) != 1:
        raise Problem(400, "invalid_idempotency_key", "One Idempotency-Key of 1–64 letters, digits, '_' or '-' is required")
    body = read_json(handler)
    if not isinstance(body, dict) or body.keys() - {"model", "input", "seed", "timeout_seconds"}:
        raise Problem(400, "invalid_job", "Expected model, input, and optional seed and timeout_seconds")
    model = body.get("model")
    if not isinstance(model, str) or model not in job_store.MODELS:
        raise Problem(400, "unknown_model", "The model is absent from the background job catalog")
    inputs = body.get("input")
    kind = job_store.MODELS[model]
    workflow = job_store.WORKFLOWS[kind]
    schema = profile_view(workflow)["input_schema"]
    if (not isinstance(inputs, dict) or inputs.keys() - schema["properties"].keys()
            or set(schema["required"]) - inputs.keys()):
        raise Problem(400, "invalid_input", "The input fields do not match the model's input schema")
    try:
        row, created = job_store.submit(
            db, key, kind, inputs["prompt"], body.get("seed"), body.get("timeout_seconds", workflow["timeout"]),
            reference_id=inputs.get("reference_id"), duration_seconds=inputs.get("duration_seconds"),
            reference_ids=inputs.get("reference_ids"),
        )
    except job_store.MissingReference as error:
        raise Problem(404, "image_reference_missing", str(error)) from error
    except job_store.JobConflict as error:
        raise Problem(409, "idempotency_conflict", str(error)) from error
    except job_store.QueueFull as error:
        raise Problem(429, "queue_full", str(error)) from error
    except job_store.Draining as error:
        raise Problem(503, "power_draining", str(error)) from error
    except (ValueError, UnicodeError) as error:
        raise Problem(400, "invalid_input", str(error)) from error
    view = job_view(db, row)
    respond(handler, 202 if created else 200, view, location=view["href"],
            retry_after=2 if row["state"] not in job_store.FINAL else None)


def list_jobs(db, query):
    limit = integer_query(query, "limit", 20, 1, 50)
    cursor = query.get("before")
    if cursor and (len(cursor) != 1 or not job_store.JOB_ID.fullmatch(cursor[0])):
        raise Problem(400, "invalid_cursor", "before must be a valid job ID from the list cursor")
    boundary = job_store.get_job(db, cursor[0]) if cursor else None
    rows = db.execute(
        "SELECT * FROM jobs WHERE (? IS NULL OR (created,id)<(?,?)) ORDER BY created DESC,id DESC LIMIT ?",
        (None, 0, "", limit + 1) if boundary is None else
        (boundary["id"], boundary["created"], boundary["id"], limit + 1),
    ).fetchall()
    return {"items": [job_view(db, row) for row in rows[:limit]],
            "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}


def wait_for_job(handler, db, job_id, seconds):
    deadline = time.monotonic() + seconds
    while True:
        row = job_store.get_job(db, job_id)
        remaining = deadline - time.monotonic()
        if row["state"] in job_store.FINAL or remaining <= 0:
            return job_view(db, row)
        if handler.disconnected():
            return None
        time.sleep(min(remaining, 0.5))


def artifact(handler, db, row, index):
    if not row["output"]:
        raise Problem(409, "artifact_not_ready", "The job has no published artifact")
    try:
        path = job_store.artifact_path(db, row, index)
        source = path.open("rb")
    except (IndexError, FileNotFoundError, ValueError) as error:
        raise Problem(404, "artifact_not_found", "The requested artifact is unavailable") from error
    with source:
        handler.send_response(200)
        workflow = job_store.WORKFLOWS[job_store.media_kind(db, row["id"])]
        handler.send_header("Content-Type", workflow["media_type"])
        handler.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        shutil.copyfileobj(source, handler.wfile)


def workspace_view(workspace):
    """Convert workspace dict to API response format."""
    return {
        "id": workspace["id"],
        "label": workspace["label"],
        "importance": workspace["importance"],
        "created_at": timestamp(workspace["created_at"]),
        "updated_at": timestamp(workspace["updated_at"]),
        "last_used_at": timestamp(workspace["last_used_at"]),
        "reference_count": workspace["reference_count"],
        "total_bytes": workspace["total_bytes"],
        "href": f"{WORKSPACES}/{workspace['id']}",
    }


def reference_view(ref):
    """Convert reference dict to API response format."""
    return {
        "id": ref["id"],
        "workspace_id": ref["workspace_id"],
        "media_type": ref["media_type"],
        "size_bytes": ref["size_bytes"],
        "importance": ref["importance"],
        "pinned": bool(ref["pinned"]),
        "created_at": timestamp(ref["created_at"]),
        "expires_at": timestamp(ref["expires_at"]) if ref["expires_at"] else None,
        "used_by_jobs": ref.get("used_by_jobs", []),
        "href": f"{WORKSPACES}/{ref['workspace_id']}/references/{ref['id']}",
    }


def create_workspace(handler, db):
    """POST /api/v1/workspaces"""
    body = read_json(handler)
    if not isinstance(body, dict) or body.keys() - {"id", "label", "importance"}:
        raise Problem(400, "invalid_workspace", "Expected id, label, and optional importance")
    workspace_id = body.get("id")
    label = body.get("label")
    importance = body.get("importance", "normal")
    if not workspace_id or not isinstance(workspace_id, str) or not job_store.JOB_ID.fullmatch(workspace_id):
        raise Problem(400, "invalid_workspace_id", "Workspace id must be 1-64 letters, digits, '_' or '-'")
    if not isinstance(label, str) or not label.strip() or len(label) > 160:
        raise Problem(400, "invalid_label", "Workspace label is required")
    if importance not in ("low", "normal", "high"):
        raise Problem(400, "invalid_importance", "Importance must be low, normal, or high")
    workspace = media_refs.create_workspace(db, workspace_id, label, importance)
    respond(handler, 201, workspace_view(workspace), location=f"{WORKSPACES}/{workspace_id}")


def list_workspaces(handler, db, query):
    """GET /api/v1/workspaces"""
    workspaces = media_refs.list_workspaces(db)
    respond(handler, 200, {"items": [workspace_view(w) for w in workspaces]})


def get_workspace(handler, db, workspace_id):
    """GET /api/v1/workspaces/{id}"""
    workspace = media_refs.get_workspace(db, workspace_id)
    if workspace is None:
        raise Problem(404, "workspace_not_found", f"Workspace '{workspace_id}' not found")
    respond(handler, 200, workspace_view(workspace))


def update_workspace(handler, db, workspace_id):
    """PATCH /api/v1/workspaces/{id}"""
    body = read_json(handler)
    if not isinstance(body, dict) or body.keys() - {"label", "importance"}:
        raise Problem(400, "invalid_update", "Expected label and/or importance")
    label = body.get("label")
    importance = body.get("importance")
    if "label" in body and (not isinstance(label, str) or not label.strip() or len(label) > 160):
        raise Problem(400, "invalid_label", "Workspace label must contain 1–160 characters")
    if importance is not None and importance not in ("low", "normal", "high"):
        raise Problem(400, "invalid_importance", "Importance must be low, normal, or high")
    workspace = media_refs.update_workspace(db, workspace_id, label, importance)
    if workspace is None:
        raise Problem(404, "workspace_not_found", f"Workspace '{workspace_id}' not found")
    respond(handler, 200, workspace_view(workspace))


def delete_workspace(handler, db, workspace_id):
    """DELETE /api/v1/workspaces/{id}"""
    try:
        success = media_refs.delete_workspace(db, workspace_id)
    except ValueError as error:
        raise Problem(409, "workspace_in_use", str(error)) from error
    if not success:
        raise Problem(404, "workspace_not_found", f"Workspace '{workspace_id}' not found")
    handler.send_response(204)
    handler.end_headers()


def upload_reference(handler, db, workspace_id, query):
    """POST /api/v1/workspaces/{id}/references"""
    content_type = handler.headers.get_content_type()
    if content_type not in ("image/png", "image/jpeg"):
        raise Problem(415, "unsupported_media_type", "Reference must be PNG or JPEG")
    length = handler.headers.get("Content-Length", "")
    if handler.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,8}", length):
        raise Problem(400, "invalid_body", "Content-Length required")
    size = int(length)
    if size > media_refs.MAX_IMAGE_BYTES:
        raise Problem(413, "payload_too_large", f"Image exceeds {media_refs.MAX_IMAGE_BYTES} bytes")
    importance = query.get("importance", ["normal"])
    pinned = query.get("pinned", ["false"])
    if (len(importance) != 1 or importance[0] not in media_refs.IMPORTANCE_TTL
            or pinned not in (["true"], ["false"])):
        raise Problem(400, "invalid_reference_options", "Invalid importance or pin state")
    payload = handler.rfile.read(size)
    if len(payload) != size:
        raise Problem(400, "invalid_body", "Incomplete image body")
    try:
        ref_id = media_refs.upload_reference(db, workspace_id, content_type, payload, importance[0], pinned == ["true"])
    except ValueError as error:
        raise Problem(400, "upload_failed", str(error)) from error
    if ref_id is None:
        raise Problem(404, "workspace_not_found", "Unknown workspace ID")
    reference = media_refs.get_reference(db, ref_id)
    respond(handler, 201, reference_view(reference),
            location=f"{WORKSPACES}/{workspace_id}/references/{ref_id}")


def list_references(handler, db, workspace_id, query):
    """GET /api/v1/workspaces/{id}/references"""
    if media_refs.get_workspace(db, workspace_id) is None:
        raise Problem(404, "workspace_not_found", "Unknown workspace ID")
    references = media_refs.list_references(db, workspace_id)
    respond(handler, 200, {"items": [reference_view(ref) for ref in references]})


def get_reference(handler, db, workspace_id, ref_id):
    """GET /api/v1/references/{id}"""
    reference = media_refs.get_reference(db, ref_id)
    if reference is None or reference["workspace_id"] != workspace_id:
        raise Problem(404, "reference_not_found", f"Reference '{ref_id}' not found")
    respond(handler, 200, reference_view(reference))


def delete_reference(handler, db, workspace_id, ref_id):
    """DELETE /api/v1/workspaces/{workspace_id}/references/{ref_id}"""
    try:
        deleted = media_refs.delete_reference(db, workspace_id, ref_id)
    except ValueError as error:
        raise Problem(409, "reference_in_use", str(error)) from error
    if not deleted:
        raise Problem(404, "reference_not_found", "Unknown reference in this workspace")
    handler.send_response(204)
    handler.end_headers()


def dispatch(handler, connect, quiescing, inference_count):
    try:
        route(handler, connect, quiescing, inference_count)
    except job_store.JobNotFound:
        problem_response(handler, Problem(404, "job_not_found", "Unknown job ID"))
    except Problem as error:
        problem_response(handler, error)
    except sqlite3.OperationalError as error:
        if not job_store.is_busy(error):
            raise
        problem_response(handler, Problem(503, "scheduler_busy", "The scheduler's state store is busy"))
    except (BrokenPipeError, ConnectionResetError):
        pass


def route(handler, connect, quiescing, inference_count):
    parts = urlsplit(handler.path)
    path = parts.path
    method = handler.command
    try:
        query = parse_qs(parts.query, keep_blank_values=True, max_num_fields=8)
    except ValueError as error:
        raise Problem(400, "invalid_query", "Too many query parameters") from error
    if not handler.allowed():
        raise Problem(403, "loopback_required", "Only the loopback endpoint is accepted")
    if path == PREFIX + "/models" and method == "GET":
        respond(handler, 200, {"items": [
            profile_view(workflow) for workflow in job_store.WORKFLOWS.values()
        ], "inference": inference_status(handler.server.gpu_state),
            "actions": handler.server.action_catalog()})
        return
    mutating = method in {"POST", "PATCH", "DELETE"}
    if mutating and quiescing.is_set():
        raise Problem(503, "scheduler_updating", "The scheduler is updating")
    with closing(connect()) as db:
        draining = job_store.draining(db)
        ready = not draining and not quiescing.is_set()
        if path == PREFIX + "/health" and method == "GET":
            respond(handler, 200, {"status": "ok", "ready": ready, "draining": draining})
            return
        if path == PREFIX + "/status" and method == "GET":
            job = job_store.next_job(db)
            queued = db.execute("SELECT COUNT(*) FROM jobs WHERE state='queued'").fetchone()[0]
            active = job_view(db, job) if job and job["state"] != "queued" else None
            estimate = None
            if active and active["phase"] in ("rendering", "interactive_handoff"):
                kind = job_store.media_kind(db, job["id"])
                try:
                    estimate = estimates.for_job(db, job, kind, job_store.WORKFLOWS[kind])
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
                    print(f"Estimate unavailable: {type(error).__name__}", flush=True)
            turn = db.execute("SELECT state FROM side_turns WHERE state IN ('waiting','ready','streaming')").fetchone()
            interactive = turn["state"] if turn else None
            pending, streams, chat_allocation = inference_count(include_allocation=True)
            inference = inference_status(handler.server.gpu_state)
            window = (side_queue.auto_status(db, active["id"], inference["selected_model"])
                      if active and inference["engine"] == "seppia" else None)
            chat_serving = chat_allocation is not None and chat_allocation["phase"] == "serving"
            activity = handler.server.inference_activity() if chat_serving or interactive == "streaming" else None
            dexter = handler.server.dexter_active.is_set()
            action_recovering = handler.server.action_recovering()
            if dexter:
                allocation = {"kind": "action", "model": handler.server.dexter_model, "phase": "serving"}
            elif active is not None:
                allocation = {"kind": "inference" if interactive in ("ready", "streaming") else "job",
                              "model": inference["selected_model"] if interactive in ("ready", "streaming") else active["model"],
                              "job_id": active["id"], "phase": active["phase"]}
            else:
                allocation = chat_allocation
            respond(handler, 200, {
                "ready": ready, "draining": draining, "queued": queued, "capacity": job_store.MAX_QUEUED,
                "active_job": active, "active_job_estimate": estimate, "allocation": allocation,
                "action_recovering": action_recovering and not dexter,
                "inference": {**inference, "admission_open": ready and job is None and not dexter and not action_recovering,
                              "active_requests": streams + int(interactive == "streaming"),
                              "waiting_requests": pending + int(interactive in ("waiting", "ready")),
                              "interactive_turn": interactive, "automatic_window": window, "activity": activity},
            })
            return
        if path == JOBS:
            if method == "POST":
                submit(handler, db)
            elif method == "GET":
                respond(handler, 200, list_jobs(db, query))
            else:
                raise Problem(404, "route_not_found", "Unknown endpoint")
            return
        # Workspace endpoints
        if mutating and draining and (path == WORKSPACES or path.startswith(WORKSPACES + "/")):
            raise Problem(503, "power_draining", "Shutdown in progress")
        if path == WORKSPACES:
            if method == "POST":
                create_workspace(handler, db)
            elif method == "GET":
                list_workspaces(handler, db, query)
            else:
                raise Problem(405, "method_not_allowed", "Use POST or GET")
            return
        workspace_match = WORKSPACE_ROUTE.fullmatch(path)
        if workspace_match:
            workspace_id, references, _, ref_id = workspace_match.groups()
            if ref_id:
                if method == "GET":
                    get_reference(handler, db, workspace_id, ref_id)
                elif method == "DELETE":
                    delete_reference(handler, db, workspace_id, ref_id)
                else:
                    raise Problem(405, "method_not_allowed", "This resource supports GET and DELETE")
            elif references:
                if method == "POST":
                    upload_reference(handler, db, workspace_id, query)
                elif method == "GET":
                    list_references(handler, db, workspace_id, query)
                else:
                    raise Problem(405, "method_not_allowed", "This resource supports GET and POST")
            elif method == "GET":
                get_workspace(handler, db, workspace_id)
            elif method == "PATCH":
                update_workspace(handler, db, workspace_id)
            elif method == "DELETE":
                delete_workspace(handler, db, workspace_id)
            else:
                raise Problem(405, "method_not_allowed", "This resource supports GET, PATCH and DELETE")
            return
        match = JOB_ROUTE.fullmatch(path)
        if match:
            job_id, action, index = match.groups()
            if method == "GET" and action is None:
                view = wait_for_job(handler, db, job_id, integer_query(query, "wait", 0, 0, 90))
                if view is not None:
                    respond(handler, 200, view, retry_after=2 if view["state"] not in job_store.FINAL else None)
                return
            if method == "POST" and action == "/cancel":
                body = read_json(handler)
                if (not isinstance(body, dict) or body.keys() - {"allow_running"}
                        or type(body.get("allow_running", False)) is not bool):
                    raise Problem(400, "invalid_body", "allow_running must be a boolean")
                try:
                    row = job_store.cancel(db, job_id, allow_running=body.get("allow_running", False))
                except job_store.JobConflict as error:
                    raise Problem(409, "job_not_cancellable", str(error)) from error
                respond(handler, 200, job_view(db, row))
                return
            if method == "GET" and index is not None:
                artifact(handler, db, job_store.get_job(db, job_id), int(index))
                return
    raise Problem(404, "route_not_found", "Unknown endpoint")
