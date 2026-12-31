"""Run bounded GPU jobs and restore the managed interactive runtime."""
import argparse
from contextlib import closing
import fcntl
from http.client import HTTPException
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Thread
import time
import traceback
import uuid
from urllib.request import Request, urlopen

from model_api import create_server, take_exclusive
from comfy_checkpoint import checkpoint_request
import comfy_workflows
import dexter_api
import estimates
import media_refs
import side_queue
import job_store
import power_drain
from job_store import FINAL, WORKFLOWS, get_job, media_kind, update
from runtime import CHAT_ADMIN_URL, CHAT_UNIT, CHAT_URL, chat_health, chat_probe_path
from runtime import chat_settings, select_chat, selected_profile, write_chat_settings

HERE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("STEELBLOOM_GPU_STATE", "~/.local/state/steelbloom/gpu")).expanduser()
COMFY = "steelbloom-comfyui.service"
COMFY_URL = "http://127.0.0.1:8188"
COMFY_READY_SECONDS = 45
MIN_RENDER_BETWEEN_TURNS = 15
NINFER_START_SECONDS = 150


def connect():
    return job_store.connect(STATE)


class MediaCheckpointError(RuntimeError):
    """The CUDA process stayed locked after a failed checkpoint."""


def unit(action, name):
    result = subprocess.run(
        ["systemctl", "--user", action, name], text=True, capture_output=True, timeout=40
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"{action} {name} failed")


def active(name):
    result = subprocess.run(
        ["systemctl", "--user", "show", "--property=ActiveState", "--value", name],
        text=True, capture_output=True, timeout=10,
    )
    state = result.stdout.strip()
    if result.returncode or state not in {"active", "inactive", "failed"}:
        raise RuntimeError(f"Cannot confirm stable systemd state for {name}: {state or 'unknown'}")
    return state == "active"


def unit_identity(name):
    try:
        pid = int(subprocess.check_output(
            ["systemctl", "--user", "show", "--property=MainPID", "--value", name],
            text=True, timeout=10,
        ).strip())
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"Cannot confirm the main PID for {name}") from exc
    if pid <= 0:
        raise RuntimeError(f"No running main process for {name}")
    ticks = int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[19])
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return f"{boot}:{pid}:{ticks}"


def request(url, data=None, *, timeout=4, extra_headers=None):
    payload = json.dumps(data).encode() if data is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    headers.update(extra_headers or {})
    try:
        with urlopen(Request(url, data=payload, headers=headers), timeout=timeout) as response:
            return json.load(response)
    except (HTTPException, ValueError, RecursionError) as exc:
        raise OSError("Incomplete or invalid upstream JSON response") from exc


def wait_for(probe, seconds, description):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if probe():
                return
        except OSError:
            pass
        time.sleep(1)
    raise TimeoutError(description)


def chat_probe(profile):
    model, engine = profile
    if engine == "llamacpp":
        props = request(CHAT_URL + "/props")
        slots = request(CHAT_URL + "/slots")
        ready = props.get("model_alias") == model and isinstance(slots, list) and bool(slots)
        states = [slot.get("is_processing") for slot in slots] if ready else []
        ready = ready and all(type(value) is bool for value in states)
        return {"ready": ready, "idle": ready and not any(states)}
    payload = request(CHAT_URL + chat_probe_path(engine))
    return chat_health(model, engine, payload)


def wait_chat_ready(seconds, description):
    profile = selected_profile(STATE)

    def ready():
        if not active(CHAT_UNIT):
            raise RuntimeError(f"Chat profile {profile[0]} exited during startup")
        return chat_probe(profile)["ready"]

    wait_for(ready, NINFER_START_SECONDS if profile[1] == "ninfer" else seconds, description)


def chat_idle():
    return chat_probe(selected_profile(STATE))["idle"]


def park_chat_cache():
    model, engine = selected_profile(STATE)
    if engine != "seppia":
        return None
    key = (STATE / "seppia-admin.key").read_text().strip()
    response = request(
        CHAT_ADMIN_URL + "/admin/cache/park", {"model": model},
        timeout=75, extra_headers={"X-Admin-Key": key},
    )
    if not isinstance(response, dict) or response.get("status") != "ok" or type(response.get("parked")) is not int:
        raise RuntimeError("Seppia did not acknowledge the KV checkpoint")
    return response["parked"]


def comfy_idle():
    queue = request(COMFY_URL + "/queue")
    return queue.get("queue_running") == queue.get("queue_pending") == []


def switch_chat_profile(requested):
    """Replace the managed chat process while the gateway owns the GPU lease."""
    started_at = time.monotonic()
    previous, _ = selected_profile(STATE)
    was_running = active(CHAT_UNIT)
    if previous == requested and was_running:
        wait_chat_ready(70, f"Chat profile {requested} did not become ready")
        return
    original = chat_settings(STATE)
    if was_running:
        wait_for(chat_idle, 15, "The current chat profile is still busy")
    idle_at = time.monotonic()
    if was_running:
        park_chat_cache()
    parked_at = time.monotonic()

    selection_changed = False
    try:
        if was_running:
            unit("stop", CHAT_UNIT)
        stopped_at = time.monotonic()
        if previous != requested:
            select_chat(STATE, requested)
            selection_changed = True
        launch_at = time.monotonic()
        unit("start", CHAT_UNIT)
        wait_chat_ready(70, f"Chat profile {requested} did not become ready")
    except (OSError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        try:
            if selection_changed or previous == requested:
                try:
                    unit("stop", CHAT_UNIT)
                finally:
                    write_chat_settings(STATE, original)
            if was_running:
                unit("start", CHAT_UNIT)
                wait_chat_ready(70, "The previous chat profile did not recover")
        except (OSError, KeyError, RuntimeError, subprocess.TimeoutExpired) as rollback:
            raise RuntimeError(f"Chat profile switch failed and rollback could not finish: {rollback}") from error
        raise RuntimeError(f"Could not load {requested}: {error}") from error
    ready_at = time.monotonic()
    print(
        f"chat_switch from={previous} to={requested}"
        f" total_s={ready_at - started_at:.3f} idle_s={idle_at - started_at:.3f}"
        f" park_s={parked_at - idle_at:.3f} stop_s={stopped_at - parked_at:.3f}"
        f" select_s={launch_at - stopped_at:.3f} start_s={ready_at - launch_at:.3f}",
        flush=True,
    )


def restore_dexter_chat():
    """Only under the exclusive inference lease. Never change the selected chat profile."""
    marker = STATE / dexter_api.RESTORE
    if marker.read_text().strip() != selected_profile(STATE)[0]:
        raise RuntimeError("The selected chat profile changed during a Dexter step")
    if active(COMFY) and not comfy_idle():
        raise RuntimeError("ComfyUI has active or queued work")
    if not active(CHAT_UNIT):
        unit("start", CHAT_UNIT)
    wait_chat_ready(75, "The chat runtime did not recover after the Dexter step")
    marker.unlink()


def run_dexter(lease, spec, payload):
    """Borrow the GPU for a single step without persisting observations or changing profiles."""
    if active(COMFY) and not comfy_idle():
        raise dexter_api.Problem(503, "gpu_busy", "ComfyUI has active or queued work")
    if not active(CHAT_UNIT):
        return dexter_api.run_child(lease, spec, payload)

    identity = unit_identity(CHAT_UNIT)
    if not chat_idle():
        raise dexter_api.Problem(503, "gpu_busy", "The chat runtime is busy")
    park_chat_cache()
    if unit_identity(CHAT_UNIT) != identity:
        raise RuntimeError("The chat runtime changed during admission")
    marker = STATE / dexter_api.RESTORE
    temp = marker.with_suffix(".tmp")
    temp.write_text(selected_profile(STATE)[0] + "\n")
    temp.replace(marker)
    try:
        unit("stop", CHAT_UNIT)
        return dexter_api.run_child(lease, spec, payload)
    finally:
        try:
            restore_dexter_chat()
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            raise dexter_api.Problem(503, "chat_recovering", "Chat restoration will retry") from error


def engines_idle():
    return (not dexter_api.recovery_pending(STATE)
            and (not active(CHAT_UNIT) or chat_idle()) and (not active(COMFY) or comfy_idle()))


def render_record(db, job_id):
    return db.execute("""
        SELECT r.*, c.pause_phase, c.run_until, c.side_chat_identity,
               COALESCE(c.next_interrupt_at,0) AS next_interrupt_at
        FROM renders r LEFT JOIN job_control c ON c.job_id=r.job_id WHERE r.job_id=?
    """, (job_id,)).fetchone()


def checkpoint_state(render):
    status = checkpoint_request("status", timeout=15)
    if (status["pid"], status["start_ticks"]) != (render["pid"], render["start_ticks"]):
        raise RuntimeError("ComfyUI was replaced during the render")
    return status["state"]


def start_media(db, job):
    if job_store.cancellation_requested(db, job["id"]):
        update(db, job["id"], state="restoring")
        return
    identity = checkpoint_request("status", timeout=15)
    if identity["state"] != "running":
        raise RuntimeError("ComfyUI is not running on CUDA")
    kind = media_kind(db, job["id"])
    graph = comfy_workflows.build(db, job, kind, WORKFLOWS[kind])
    if job_store.cancellation_requested(db, job["id"]):
        update(db, job["id"], state="restoring")
        return
    prompt_id = str(uuid.uuid4())
    deadline = time.time() + job["timeout"]
    with db:
        db.execute(
            "INSERT INTO renders (job_id,pid,start_ticks,deadline) VALUES (?,?,?,?)",
            (job["id"], identity["pid"], identity["start_ticks"], deadline),
        )
        db.execute("UPDATE job_control SET run_until=? WHERE job_id=?", (deadline + 180, job["id"]))
        db.execute("UPDATE jobs SET prompt_id=?,updated=? WHERE id=?", (prompt_id,time.time(),job["id"]))
    try:
        reply = request(COMFY_URL + "/prompt", {
            "prompt": graph, "client_id": job["id"], "prompt_id": prompt_id
        })
    except OSError as exc:
        # A lost acknowledgment is ambiguous. Reconcile by the saved prompt id.
        print(f"{job['id']}: ComfyUI submission needs reconciliation: {exc}", flush=True)
        return
    if reply.get("prompt_id") != prompt_id:
        raise RuntimeError("ComfyUI did not accept the assigned prompt id")


def resume_media(db, render):
    state = checkpoint_state(render)
    if state == "locked" and render["pause_phase"] != "checkpointed":
        raise MediaCheckpointError("ComfyUI is locked without a confirmed CUDA checkpoint")
    if state != "running":
        if active(CHAT_UNIT):
            if render["side_chat_identity"] != unit_identity(CHAT_UNIT):
                raise MediaCheckpointError("The active chat runtime is outside the interactive lease")
            try:
                wait_for(chat_idle, 12, "Chat did not finish the side turn")
                park_chat_cache()
            except (OSError, RuntimeError) as exc:
                print(f"{render['job_id']}: side turn KV checkpoint incomplete: {exc}", flush=True)
            if render["side_chat_identity"] != unit_identity(CHAT_UNIT):
                raise MediaCheckpointError("The chat process changed during the interactive lease")
            unit("stop", CHAT_UNIT)
        checkpoint_request("resume", pid=render["pid"], start_ticks=render["start_ticks"], timeout=90)
        if checkpoint_state(render) != "running":
            raise RuntimeError("ComfyUI did not return to the running CUDA state")
        print(f"{render['job_id']}: resumed ComfyUI PID {render['pid']}", flush=True)
    with db:
        now = time.time()
        db.execute(
            "UPDATE renders SET deadline=deadline+MAX(0,?-paused_at),paused_at=NULL WHERE job_id=? AND paused_at IS NOT NULL",
            (now, render["job_id"]),
        )
        db.execute("""
            INSERT INTO job_control (job_id,next_interrupt_at) VALUES (?,?)
            ON CONFLICT(job_id) DO UPDATE SET pause_phase=NULL,side_chat_identity=NULL,
                                             next_interrupt_at=excluded.next_interrupt_at
        """, (render["job_id"], now + MIN_RENDER_BETWEEN_TURNS))
        db.execute("""
            UPDATE auto_windows SET
                not_before=CASE WHEN started_at IS NULL THEN ? ELSE not_before END,
                resumed_at=CASE WHEN started_at IS NOT NULL THEN COALESCE(resumed_at,?) END
            WHERE job_id=?
        """, (now + side_queue.AUTO_RENDER_SECONDS, now, render["job_id"]))
        db.execute("UPDATE jobs SET recovery_error=NULL WHERE id=?", (render["job_id"],))


def can_pause(queue, prompt_id):
    return not queue["queue_pending"] and [entry[1] for entry in queue["queue_running"]] == [prompt_id]


def handle_side_turn(db, render, turn, prompt_id):
    request_id = turn["id"]
    profile = selected_profile(STATE)
    if profile[1] != "seppia":
        side_queue.transition(db, request_id, side_queue.OPEN, "failed",
                              "The selected chat runtime does not support interactive handoff")
        return
    if job_store.cancellation_requested(db, render["job_id"]):
        side_queue.cancel_open(db, render["job_id"], "The media job is being cancelled")
        return
    try:
        owned = can_pause(request(COMFY_URL + "/queue"), prompt_id)
    except OSError:
        owned = False
    if not owned:
        side_queue.transition(db, request_id, side_queue.OPEN, "failed", "Render ownership could not be confirmed")
        return
    automatic = turn["auto_profile"] is not None
    window_end = time.monotonic() + side_queue.AUTO_WINDOW_SECONDS
    if not side_queue.begin_pause(db, render["job_id"], request_id, profile[0]):
        return
    render = render_record(db, render["job_id"])
    try:
        checkpoint_request("pause", pid=render["pid"], start_ticks=render["start_ticks"], timeout=75)
        if checkpoint_state(render) != "checkpointed":
            raise RuntimeError("The ComfyUI CUDA process still owns the GPU")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        with db:
            db.execute("UPDATE job_control SET interrupt_disabled=1 WHERE job_id=?", (render["job_id"],))
        side_queue.transition(db, request_id, side_queue.OPEN, "failed", str(exc))
        print(f"{render['job_id']}: CUDA preemption failed: {exc}", flush=True)
        if checkpoint_state(render) == "locked":
            raise MediaCheckpointError(f"ComfyUI remained locked after checkpoint failure: {exc}") from exc
        resume_media(db, render)
        return

    with db:
        db.execute("UPDATE job_control SET pause_phase='checkpointed' WHERE job_id=?", (render["job_id"],))
    render = render_record(db, render["job_id"])

    def waiter_present():
        waiting = side_queue.waiting(db, render["job_id"])
        return (waiting is not None and waiting["id"] == request_id
                and not job_store.cancellation_requested(db, render["job_id"]))

    def startup_left():
        return window_end - time.monotonic() - side_queue.AUTO_TURN_SECONDS

    def chat_ready():
        if not waiter_present():
            raise RuntimeError("The interactive request is no longer waiting")
        if not active(CHAT_UNIT):
            raise RuntimeError("The chat service exited before accepting the side turn")
        return chat_probe(profile)["ready"]

    try:
        print(f"{render['job_id']}: CUDA checkpointed ComfyUI PID {render['pid']}", flush=True)
        if not waiter_present() or (automatic and startup_left() <= 0):
            return
        if active(CHAT_UNIT):
            raise MediaCheckpointError("A chat runtime was started outside the interactive lease")
        unit("start", CHAT_UNIT)
        with db:
            db.execute("UPDATE job_control SET side_chat_identity=? WHERE job_id=?",
                       (unit_identity(CHAT_UNIT), render["job_id"]))
        render = render_record(db, render["job_id"])
        wait_for(chat_ready, startup_left() if automatic else 35, "Chat failed to accept the side turn")
        ready_ttl = min(10, startup_left()) if automatic else 10
        if ready_ttl <= 0 or not side_queue.transition(db, request_id, ("waiting",), "ready", ttl=ready_ttl):
            return
        while True:
            item = side_queue.read(db, request_id)
            if item["state"] not in ("ready", "streaming"):
                break
            if item["state"] == "ready" and job_store.cancellation_requested(db, render["job_id"]):
                side_queue.transition(db, request_id, ("ready",), "cancelled")
                break
            if item["expires"] <= time.time() or (automatic and time.monotonic() >= window_end):
                side_queue.transition(db, request_id, ("ready","streaming"), "failed", "Interactive GPU turn timed out")
                break
            time.sleep(0.2)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        side_queue.transition(db, request_id, side_queue.OPEN, "failed", str(exc))
        print(f"{render['job_id']}: side turn failed: {exc}", flush=True)
    finally:
        resume_media(db, render)
        side_queue.transition(db, request_id, side_queue.OPEN, "failed", "Interactive request ended before completion")


def render_media(db, job):
    workflow = WORKFLOWS[media_kind(db, job["id"])]
    output_node = workflow["output_node"]
    model, engine = selected_profile(STATE)
    observe_start = engine == "seppia" and side_queue.auto_enabled(workflow["model"], model)
    render = render_record(db, job["id"])
    if render is None or job["prompt_id"] is None:
        raise RuntimeError("No saved ComfyUI submission to recover")
    if render["paused_at"] is not None:
        side_queue.cancel_open(db, job["id"], "GPU worker restarted during the interactive turn")
        resume_media(db, render)
    missing_since = None
    while True:
        if job_store.cancellation_requested(db, job["id"]):
            return None
        render = render_record(db, job["id"])
        expired = time.time() >= min(render["deadline"], render["run_until"] or render["deadline"])
        try:
            history = request(COMFY_URL + f"/history/{job['prompt_id']}")
            item = history.get(job["prompt_id"])
            if item is None and not expired:
                queue = request(COMFY_URL + "/queue")
                known = any(
                    len(entry) > 1 and entry[1] == job["prompt_id"]
                    for key in ("queue_running", "queue_pending") for entry in queue[key]
                )
                if known:
                    missing_since = None
                else:
                    missing_since = missing_since or time.monotonic()
                    if time.monotonic() - missing_since > 10:
                        raise RuntimeError("ComfyUI has no record of the saved prompt id")
        except OSError:
            if expired:
                raise TimeoutError("ComfyUI did not finish before the render deadline")
            time.sleep(1)
            continue
        if item is not None:
            status = item.get("status", {})
            images = item.get("outputs", {}).get(output_node, {}).get("images", [])
            if status.get("status_str") != "success" or not images:
                raise RuntimeError(f"ComfyUI job {job['prompt_id']} did not produce the expected artifact")
            return images
        if expired:
            raise TimeoutError("ComfyUI did not finish before the render deadline")
        owned = can_pause(queue, job["prompt_id"])
        if observe_start and owned:
            side_queue.note_running(db, job["id"])
            observe_start = False
        turn = side_queue.waiting(db, job["id"])
        now = time.time()
        if (turn is not None and owned and now - job["updated"] >= 1
                and now >= render["next_interrupt_at"]
                and (turn["auto_profile"] is None or
                     (turn["not_before"] is not None and now >= turn["not_before"]))):
            handle_side_turn(db, render, turn, job["prompt_id"])
        else:
            time.sleep(0.35)


def execute(db, job):
    job_id = job["id"]
    chat_was_running = False
    try:
        # A cold NInfer start can outlast the entire interactive checkpoint.
        interrupt_disabled = selected_profile(STATE)[1] != "seppia"
        chat_was_running = active(CHAT_UNIT)
        if job_store.cancellation_requested(db, job_id):
            job_store.complete_cancellation(db, job_id, chat_was_running)
            return
        was_running = active(COMFY)
        prior_comfy = unit_identity(COMFY) if was_running else None
        if was_running:
            def comfy_ready():
                if prior_comfy != unit_identity(COMFY):
                    raise RuntimeError("ComfyUI changed during admission")
                if not comfy_idle():
                    raise RuntimeError("ComfyUI has active or queued work")
                return True

            wait_for(comfy_ready, COMFY_READY_SECONDS, "ComfyUI did not become ready for admission")
            if job_store.cancellation_requested(db, job_id):
                job_store.complete_cancellation(db, job_id, chat_was_running)
                return
        if chat_was_running:
            prior_chat = unit_identity(CHAT_UNIT)
            wait_for(chat_idle, 25, "The chat runtime still has active requests")
            parked = park_chat_cache()
            if parked is not None:
                print(f"{job_id}: Seppia checkpoint entries parked or flushed: {parked}", flush=True)
    except (OSError, TimeoutError, RuntimeError, subprocess.TimeoutExpired) as exc:
        job_store.fail_before_handoff(db, job_id, str(exc), chat_was_running)
        return

    # Persist the original state before touching any process.
    with db:
        db.execute("""
            INSERT INTO job_control (job_id,restore_chat,comfy_identity,interrupt_disabled) VALUES (?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET restore_chat=excluded.restore_chat,
                                             comfy_identity=excluded.comfy_identity,
                                             interrupt_disabled=MAX(interrupt_disabled,excluded.interrupt_disabled)
        """, (job_id, int(chat_was_running), prior_comfy, int(interrupt_disabled)))
        db.execute("UPDATE jobs SET state='running',comfy_was_running=?,updated=? WHERE id=?",
                   (int(was_running), time.time(), job_id))
    try:
        if chat_was_running:
            if prior_chat != unit_identity(CHAT_UNIT):
                raise RuntimeError("The chat runtime changed during admission")
            unit("stop", CHAT_UNIT)
        unit("start", COMFY)
        identity = unit_identity(COMFY)
        if prior_comfy is not None and prior_comfy != identity:
            raise RuntimeError("ComfyUI changed during admission")
        with db:
            db.execute("UPDATE job_control SET comfy_identity=? WHERE job_id=?", (identity, job_id))
        wait_for(comfy_idle, COMFY_READY_SECONDS, "ComfyUI failed to become idle and ready")
        start_media(db, job)
    except Exception as exc:
        update(db, job_id, state="restoring", error=str(exc))


def recover(db, job):
    job_id = job["id"]
    side_queue.cancel_open(db, job_id, "The media job has ended")

    plan = job_store.control(db, job_id)
    restore_chat = plan is None or plan["restore_chat"] != 0
    try:
        if plan is None or not plan["comfy_released"]:
            if active(COMFY):
                render = render_record(db, job_id)
                if plan and plan["comfy_identity"] is not None:
                    if plan["comfy_identity"] != unit_identity(COMFY):
                        raise RuntimeError("ComfyUI process was replaced during the GPU lease")
                elif render is not None:
                    checkpoint_state(render)
                else:
                    raise RuntimeError("ComfyUI ownership could not be confirmed after startup")
                queue = request(COMFY_URL + "/queue")
                if any(entry[1] != job["prompt_id"]
                       for key in ("queue_running", "queue_pending") for entry in queue[key]):
                    raise RuntimeError("ComfyUI contains a job outside the scheduler lease")
                unit("stop", COMFY)
            with db:
                db.execute("""
                    INSERT INTO job_control (job_id,comfy_released) VALUES (?,1)
                    ON CONFLICT(job_id) DO UPDATE SET comfy_released=1
                """, (job_id,))
        references = job_store.reference_images(db, job_id)
        if references or job_store.media_input(db, job_id):
            comfy_workflows.cleanup(job_id, len(references))
        if restore_chat:
            unit("start", CHAT_UNIT)
            wait_chat_ready(75, "The chat runtime did not become ready after GPU handoff")
        elif active(CHAT_UNIT):
            if plan["side_chat_identity"] == unit_identity(CHAT_UNIT):
                unit("stop", CHAT_UNIT)
    except (OSError, TimeoutError, RuntimeError, subprocess.TimeoutExpired) as exc:
        update(db, job_id, recovery_error=str(exc), qwen_ready=0)
        print(f"{job_id}: GPU recovery will retry: {exc}", flush=True)
        time.sleep(15)
        return

    job = get_job(db, job_id)
    error = job["error"]
    if job["comfy_was_running"]:
        try:
            unit("start", COMFY)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            error = f"{error + '; ' if error else ''}Could not restore idle ComfyUI: {exc}"

    if job_store.cancellation_requested(db, job_id):
        job_store.complete_cancellation(db, job_id, restore_chat)
        return
    succeeded = job["output"] is not None
    update(
        db, job_id, state="succeeded" if succeeded else "failed",
        error=error, recovery_error=None, qwen_ready=int(restore_chat),
    )



def automatic_idle(api, db):
    threshold = int(os.environ.get("STEELBLOOM_AUTO_OFF_SECONDS", "0"))
    if threshold <= 0 or api.idle_seconds() < threshold:
        return False
    latest_job, = db.execute("SELECT MAX(updated) FROM jobs").fetchone()
    return latest_job is None or time.time() - latest_job >= threshold

def run():
    # systemd owns the daemon. The lock also rejects accidental manual duplication.
    with (STATE / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(job_store.initialize(STATE)) as db, create_server(
            STATE, connect, switch_chat=switch_chat_profile, run_action=run_dexter
        ) as api:
            job_store.enable_queue(db)
            side_queue.cancel_stale(db)
            power_drain.recover(db)
            thread = Thread(target=api.serve_forever, daemon=True)
            thread.start()
            try:
                with power_drain.serve(STATE, connect, api.quiescing, engines_idle,
                                       lambda db: automatic_idle(api, db)):
                    process_jobs(db, api.quiescing)
            finally:
                api.shutdown()
                thread.join()


def warm_chat(db, boot, marker):
    with (STATE / "inference.lock").open("a") as lease:
        if (not take_exclusive(lease, 0) or job_store.draining(db)
                or job_store.next_job(db) or dexter_api.recovery_pending(STATE)):
            return False
        try:
            if active(COMFY) and not comfy_idle():
                return False
            if not active(CHAT_UNIT):
                unit("start", CHAT_UNIT)
            wait_chat_ready(30, "The chat runtime did not become ready after boot")
            marker.write_text(boot + "\n")
            return True
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"Chat startup will retry: {exc}", flush=True)
            return False


def process_jobs(db, quiescing):
    current = HERE.parent.parent / "current"
    boot = power_drain.boot_id()
    marker = STATE / "chat-warmed-boot"
    try:
        warmed = marker.read_text().strip() == boot
    except FileNotFoundError:
        warmed = False
    next_warm = 0
    next_cleanup = 0
    while True:
        replacing = current.is_symlink() and current.resolve() != HERE
        if replacing:
            quiescing.set()
        job = job_store.next_job(db)
        # A previous worker may have died after parking chat. Never interrupt a running render.
        if (not replacing and (job is None or job["state"] == "queued")
                and dexter_api.recovery_pending(STATE) and not job_store.draining(db)):
            with (STATE / "inference.lock").open("a") as lease:
                if not take_exclusive(lease, 1):
                    continue
                if dexter_api.recovery_pending(STATE) and not job_store.draining(db):
                    try:
                        restore_dexter_chat()
                        warmed = True
                    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                        print(f"Dexter chat recovery will retry: {error}", flush=True)
            if dexter_api.recovery_pending(STATE):
                time.sleep(10)
            continue
        if not replacing and time.monotonic() >= next_cleanup:
            try:
                media_refs.garbage_collect(db)
            except sqlite3.OperationalError as error:
                if not job_store.is_busy(error):
                    raise
                print("Skipping reference cleanup while the state store is busy", flush=True)
            next_cleanup = time.monotonic() + 600
        if job is None or (replacing and job["state"] == "queued"):
            if replacing:
                with (STATE / "inference.lock").open("a") as lease:
                    if take_exclusive(lease, 1):
                        return
            elif not warmed and time.monotonic() >= next_warm:
                warmed = warm_chat(db, boot, marker)
                next_warm = time.monotonic() + 10
            time.sleep(1)
            continue
        with (STATE / "inference.lock").open("a") as lease:
            if not take_exclusive(lease, 25):
                continue
            if job["state"] == "queued":
                # The request that held the lease may have failed to restore chat.
                if dexter_api.recovery_pending(STATE):
                    continue
                if job_store.claim(db, job["id"]):
                    execute(db, job)
            elif job["state"] == "starting":
                execute(db, job)
            elif job["state"] == "running":
                try:
                    result = render_media(db, job)
                    finished = time.time()
                    if job_store.complete_render(db, job["id"], result):
                        try:
                            with db:
                                estimates.record(db, job, WORKFLOWS[media_kind(db, job["id"])], finished)
                        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
                            print(f"{job['id']}: render timing unavailable: {type(error).__name__}", flush=True)
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    render = render_record(db, job["id"])
                    still_recovering = (
                        not isinstance(exc, MediaCheckpointError)
                        and render is not None and render["paused_at"] is not None
                        and time.time() - render["paused_at"] < 225
                    )
                    if still_recovering:
                        # A failed resume still owns the media checkpoint. Retry recovery.
                        side_queue.cancel_open(db, job["id"], str(exc))
                        update(db, job["id"], recovery_error=str(exc))
                        time.sleep(3)
                    else:
                        if isinstance(exc, MediaCheckpointError):
                            code = "cuda_checkpoint_failed"
                        elif isinstance(exc, TimeoutError):
                            code = "render_timeout"
                        else:
                            code = "render_failed"
                        with db:
                            db.execute("""
                                INSERT INTO job_control (job_id,failure_code) VALUES (?,?)
                                ON CONFLICT(job_id) DO UPDATE SET failure_code=excluded.failure_code
                            """, (job["id"], code))
                        update(db, job["id"], state="restoring", error=str(exc))
            else:
                recover(db, job)


def public(db, row):
    result = dict(row)
    result["state"] = job_store.state_of(db, row)
    result["kind"] = media_kind(db, row["id"])
    turn = db.execute(
        "SELECT state,error FROM side_turns WHERE job_id=? ORDER BY rowid DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    if turn is not None:
        result["interactive_turn"] = dict(turn)
    del result["prompt"]
    if result["output"] is not None:
        result["output"] = json.loads(result["output"])
    return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("run")
    create = commands.add_parser("submit")
    create.add_argument("id")
    create.add_argument("--timeout", type=int, default=240)
    create.add_argument("--kind", choices=WORKFLOWS, default="image")
    create.add_argument("--seed", type=int)
    create.add_argument("--reference-id")
    create.add_argument("--duration-seconds", type=int)
    commands.add_parser("status").add_argument("id")
    commands.add_parser("artifact").add_argument("id")
    wait = commands.add_parser("wait")
    wait.add_argument("id")
    wait.add_argument("--seconds", type=int, default=420)
    args = parser.parse_args()

    if args.action == "run":
        STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            return run()
        except sqlite3.Error:
            traceback.print_exc()
            return 1
    with closing(job_store.initialize(STATE)) as db:
        if args.action == "artifact":
            with job_store.artifact_path(db, get_job(db, args.id)).open("rb") as source:
                shutil.copyfileobj(source, sys.stdout.buffer)
            return 0
        if args.action == "submit":
            row, _ = job_store.submit(db, args.id, args.kind, sys.stdin.read(8001), args.seed, args.timeout,
                                      legacy=True, reference_id=args.reference_id, duration_seconds=args.duration_seconds)
        elif args.action == "status":
            row = get_job(db, args.id)
        else:
            deadline = time.monotonic() + args.seconds
            while True:
                row = get_job(db, args.id)
                if row["state"] in FINAL or time.monotonic() >= deadline:
                    break
                time.sleep(2)
        print(json.dumps(public(db, row), ensure_ascii=False))
        if args.action == "wait":
            return {"succeeded": 0, "failed": 1, "cancelled": 1}.get(row["state"], 2)
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
