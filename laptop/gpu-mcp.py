# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.26.0"]
# ///

"""Local stdio tool adapter for the Steelbloom GPU worker."""
import asyncio
import base64
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

mcp = FastMCP("steelbloom-gpu")
BASE_URL = os.getenv("STEELBLOOM_GPU_API", "http://127.0.0.1:18198/api/v1").rstrip("/")
HTTP = build_opener(ProxyHandler({}))
ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
READ_ONLY = ToolAnnotations(readOnlyHint=True)
REGISTER = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
CANCEL = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True)


def job_path(request_id):
    if not ID.fullmatch(request_id):
        raise ValueError("request_id must contain 1–64 ASCII letters, digits, underscores or dashes")
    return "/jobs/" + request_id


def request(path, data=None, *, request_id=None, timeout=12, accept="application/json",
            method=None, content_type="application/json"):
    headers = {"Accept": accept}
    if data is not None:
        headers["Content-Type"] = content_type
    if request_id is not None:
        headers["Idempotency-Key"] = request_id
    body = data if data is None or isinstance(data, bytes) else json.dumps(data).encode()
    try:
        return HTTP.open(Request(BASE_URL + path, data=body, headers=headers, method=method), timeout=timeout)
    except HTTPError as error:
        code = None
        with error:
            try:
                problem = json.load(error)
                detail = problem.get("detail", error.reason)
                code = problem.get("code")
            except (ValueError, AttributeError):
                detail = error.reason
        label = f" ({code})" if code else ""
        raise RuntimeError(f"Scheduler HTTP {error.code}{label}: {detail}") from error


def get_json(path, timeout=12):
    with request(path, timeout=timeout) as response:
        return json.load(response)


def submit(model, inputs, request_id, seed, timeout_seconds):
    job_path(request_id)
    data = {"model": model, "input": inputs}
    if seed is not None:
        data["seed"] = seed
    if timeout_seconds is not None:
        data["timeout_seconds"] = timeout_seconds
    with request("/jobs", data, request_id=request_id) as response:
        return json.load(response)


@mcp.tool(annotations=READ_ONLY)
async def list_models() -> dict[str, object]:
    """Return chat, background job, and action model profiles from the scheduler."""
    return await asyncio.to_thread(get_json, "/models")


def dexter_screenshot(instruction, file_path, cursor_x, cursor_y):
    if not instruction.strip() or len(instruction) > 1024:
        raise ValueError("instruction must contain 1–1024 characters")
    if not all(math.isfinite(value) and 0 <= value <= 1 for value in (cursor_x, cursor_y)):
        raise ValueError("Cursor coordinates must be normalized between 0 and 1")
    path = Path(file_path).expanduser()
    limit = 2 * 1024 * 1024
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("The screenshot must be a regular file")
        data = source.read(limit + 1)
    if len(data) > limit or not data.startswith(b"\xff\xd8"):
        raise ValueError("Use a baseline JPEG screenshot of 2 MiB or less")
    frame = base64.b64encode(data).decode("ascii")
    cursor = [cursor_x, cursor_y, 0, 0, 0]
    payload = {
        "model": "dexter-0.8b-int8",
        "instruction": instruction,
        "observations": [{"t": 1, "state": cursor, "frame": frame}],
    }
    with request("/actions/dexter/step", payload, timeout=360) as response:
        return json.load(response)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
async def dexter_suggest(
    instruction: str, file_path: str, cursor_x: float = 0.5, cursor_y: float = 0.5,
) -> dict[str, object]:
    """Get Dexter mouse suggestions for a user-provided local baseline JPEG screenshot.

    Cursor coordinates are fractions of the screenshot, measured from its top left.
    The tool runs one inference step and returns predicted movements and buttons.
    """
    return await asyncio.to_thread(dexter_screenshot, instruction, file_path, cursor_x, cursor_y)


@mcp.tool(annotations=REGISTER)
async def submit_job(
    model: str, input: dict[str, object], request_id: str,
    seed: int | None = None, timeout_seconds: int | None = None,
) -> dict[str, object]:
    """Register a background job and return its current state.

    The catalog defines accepted inputs and defaults for each model. The same
    request_id and parameters refer to the same job. Different parameters for
    an existing request_id cause a conflict.
    """
    return await asyncio.to_thread(submit, model, input, request_id, seed, timeout_seconds)


@mcp.tool(annotations=READ_ONLY)
async def job_status(request_id: str) -> dict[str, object]:
    """Return one job's recorded state, phase and artifacts without allocating a model or GPU."""
    return await asyncio.to_thread(get_json, job_path(request_id))


@mcp.tool(annotations=READ_ONLY)
async def scheduler_status() -> dict[str, object]:
    """Return admission state, background queue counts, and the managed inference profile.

    Allocation is the scheduler's current assignment. Inference request counts
    cover requests visible to the gateway at the time of observation.
    """
    return await asyncio.to_thread(get_json, "/status")


@mcp.tool(annotations=CANCEL)
async def cancel_job(request_id: str) -> dict[str, object]:
    """Cancel a queued job and return its state. Cancellation of a claimed job conflicts."""
    return await asyncio.to_thread(cancel, request_id)


def cancel(request_id):
    with request(job_path(request_id) + "/cancel", {}) as response:
        return json.load(response)


@mcp.tool(annotations=READ_ONLY)
async def wait_job(request_id: str, seconds: int = 90) -> dict[str, object]:
    """Observe a job until it reaches a terminal state or the wait window expires.

    The operation waits outside the model runtime without allocating GPU time.
    A nonterminal result is a snapshot at the wait deadline.
    """
    if not 1 <= seconds <= 600:
        raise ValueError("seconds must be between 1 and 600")
    path = job_path(request_id)
    deadline = time.monotonic() + seconds
    while True:
        wait = min(90, max(0, math.ceil(deadline - time.monotonic())))
        job = await asyncio.to_thread(get_json, f"{path}?wait={wait}", timeout=wait + 12)
        if job["state"] in ("succeeded", "failed", "cancelled") or wait == 0:
            return job


@mcp.tool(annotations=REGISTER)
async def run_job(
    model: str, input: dict[str, object], request_id: str, wait_seconds: int = 600,
    seed: int | None = None, timeout_seconds: int | None = None,
) -> dict[str, object]:
    """Register a background job and observe it within the same tool call.

    Returns the job state at completion or the last observation at the wait deadline.
    Expiration of the wait does not cancel the job.
    """
    if not 1 <= wait_seconds <= 600:
        raise ValueError("wait_seconds must be between 1 and 600")
    job = await submit_job(model, input, request_id, seed, timeout_seconds)
    if job["state"] in ("succeeded", "failed", "cancelled"):
        return job
    return await wait_job(request_id, wait_seconds)


@mcp.tool()
async def download_artifact(request_id: str, index: int = 0) -> dict[str, object]:
    """Save a published artifact by its numeric ID and return the local path and media type."""
    if index < 0:
        raise ValueError("index must be nonnegative")
    job = await job_status(request_id)
    artifact = next((item for item in job["artifacts"] if item["id"] == str(index)), None)
    if artifact is None:
        raise ValueError("This job has no published artifact at the requested index")
    media_type = artifact["media_type"]
    path = await asyncio.to_thread(download, request_id, index, media_type)
    return {"path": path, "index": index, "media_type": media_type}


# Use local extensions for passive formats. Never follow a remote filename or href.
SUFFIXES = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif",
    "video/mp4": ".mp4", "video/webm": ".webm", "audio/mpeg": ".mp3", "audio/wav": ".wav",
    "audio/ogg": ".ogg", "audio/flac": ".flac", "application/json": ".json", "text/plain": ".txt",
}


def download(request_id, index, media_type, folder="artifacts"):
    path = job_path(request_id) + f"/artifacts/{index}"
    suffix = SUFFIXES.get(media_type, ".bin")
    data = Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser()
    output = data / "steelbloom" / folder
    output.mkdir(parents=True, mode=0o700, exist_ok=True)
    name = f"{request_id}.{index}" if folder == "artifacts" else request_id
    target = output / f"{name}{suffix}"
    temporary = None
    try:
        with request(path, timeout=60, accept="*/*") as response:
            if not response.headers.get("Content-Type") or response.headers.get_content_type() != media_type:
                raise RuntimeError("Artifact media type differs from the job description")
            signature = response.read(8)
            if ((suffix == ".png" and signature != b"\x89PNG\r\n\x1a\n")
                    or (suffix == ".mp4" and signature[4:8] != b"ftyp")):
                raise RuntimeError("Artifact has a different media format")
            with NamedTemporaryFile(dir=output, delete=False) as temp:
                temporary = Path(temp.name)
                temp.write(signature)
                shutil.copyfileobj(response, temp)
                if temp.tell() != int(response.headers["Content-Length"]):
                    raise RuntimeError("Artifact transfer was incomplete")
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return str(target)


def workspace_path(workspace_id):
    if not ID.fullmatch(workspace_id):
        raise ValueError("workspace_id must contain 1–64 ASCII letters, digits, underscores or dashes")
    return "/workspaces/" + workspace_id


def workspace_request(path, data=None, **options):
    with request(path, data, **options) as response:
        return json.load(response)


@mcp.tool(annotations=REGISTER)
async def create_workspace(workspace_id: str, label: str, importance: str = "normal") -> dict[str, object]:
    """Create or update a named workspace for image references."""
    workspace_path(workspace_id)
    data = {"id": workspace_id, "label": label, "importance": importance}
    return await asyncio.to_thread(workspace_request, "/workspaces", data)


@mcp.tool(annotations=READ_ONLY)
async def list_workspaces() -> dict[str, object]:
    """Return workspaces, their reference counts and stored bytes."""
    return await asyncio.to_thread(get_json, "/workspaces")


@mcp.tool(annotations=READ_ONLY)
async def get_workspace(workspace_id: str) -> dict[str, object]:
    """Return a workspace by ID."""
    return await asyncio.to_thread(get_json, workspace_path(workspace_id))


def upload_workspace_file(scope, file_path, importance, pinned):
    path = Path(file_path).expanduser()
    content_type = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(path.suffix.lower())
    if content_type is None:
        raise ValueError("The file extension must be .png, .jpg or .jpeg")
    limit = 8 * 1024 * 1024
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("The source must be a regular file")
        payload = source.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("The reference size limit is 8 MiB")
    query = urlencode({"importance": importance, "pinned": str(pinned).lower()})
    return workspace_request(f"{scope}?{query}", payload, content_type=content_type)


@mcp.tool(annotations=REGISTER)
async def upload_reference(workspace_id: str, file_path: str, importance: str = "normal",
                           pinned: bool = False) -> dict[str, object]:
    """Transfer a local PNG or JPEG into a workspace and return its reference ID."""
    scope = workspace_path(workspace_id) + "/references"
    return await asyncio.to_thread(upload_workspace_file, scope, file_path, importance, pinned)


@mcp.tool(annotations=READ_ONLY)
async def list_references(workspace_id: str) -> dict[str, object]:
    """Return the references stored in a workspace."""
    return await asyncio.to_thread(get_json, workspace_path(workspace_id) + "/references")


def remove_workspace_reference(scope):
    with request(scope, method="DELETE"):
        pass


@mcp.tool(annotations=CANCEL)
async def delete_reference(workspace_id: str, reference_id: str) -> dict[str, object]:
    """Delete an unused reference from its workspace."""
    if not re.fullmatch(r"img_[0-9a-f]{24}", reference_id):
        raise ValueError("Invalid image reference ID")
    await asyncio.to_thread(remove_workspace_reference, workspace_path(workspace_id) + "/references/" + reference_id)
    return {"deleted": True, "reference_id": reference_id}


if __name__ == "__main__":
    mcp.run(transport="stdio")
