"""Persistent job admission, state and artifacts for the local scheduler."""
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time

import media_refs
import side_queue

FINAL = {"succeeded", "failed", "cancelled"}
WORKFLOWS = json.loads(Path(__file__).with_name("workflows.json").read_text())
JOB_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
MAX_QUEUED = 8
MODELS = {workflow["model"]: kind for kind, workflow in WORKFLOWS.items()}


class JobNotFound(ValueError):
    pass


class JobConflict(ValueError):
    pass


class QueueFull(ValueError):
    pass


class Draining(ValueError):
    pass


class MissingReference(ValueError):
    pass


def connect(state):
    """Open the initialized store without running migrations in request handlers."""
    return _open_database(state, "rw")


def initialize(state):
    """Create or upgrade the database before serving requests."""
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    db = _open_database(state, "rwc")
    try:
        setup(db)
    except BaseException:
        db.close()
        raise
    return db


def _open_database(state, mode):
    uri = (state / "jobs.sqlite3").absolute().as_uri()
    db = sqlite3.connect(f"{uri}?mode={mode}", uri=True)
    db.row_factory = sqlite3.Row
    return db


def is_busy(error):
    return getattr(error, "sqlite_errorname", "").startswith("SQLITE_BUSY")


def setup(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, prompt TEXT NOT NULL, seed INTEGER NOT NULL,
            timeout INTEGER NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
            updated REAL NOT NULL, comfy_was_running INTEGER, prompt_id TEXT,
            output TEXT, error TEXT, recovery_error TEXT, qwen_ready INTEGER
        )
    """)
    db.execute("CREATE TABLE IF NOT EXISTS job_media (job_id TEXT PRIMARY KEY, kind TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS job_requests (job_id TEXT PRIMARY KEY, seed INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS job_cancellations (job_id TEXT PRIMARY KEY)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS job_control (
            job_id TEXT PRIMARY KEY, cancelled INTEGER NOT NULL DEFAULT 0,
            restore_chat INTEGER, pause_phase TEXT, next_interrupt_at REAL NOT NULL DEFAULT 0,
            comfy_released INTEGER NOT NULL DEFAULT 0, run_until REAL, failure_code TEXT,
            interrupt_disabled INTEGER NOT NULL DEFAULT 0, comfy_identity TEXT, side_chat_identity TEXT
        )
    """)
    side_queue.setup(db)
    media_refs.setup(db)
    # The trigger also covers a legacy CLI using an older release and the same DB.
    db.executescript("""
        CREATE TABLE IF NOT EXISTS power_drains (
            operation_id TEXT PRIMARY KEY, boot_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('prepared','committed','accepted','rolled_back'))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_drain
        ON power_drains ((1)) WHERE state != 'rolled_back';
        CREATE TRIGGER IF NOT EXISTS reject_jobs_during_shutdown BEFORE INSERT ON jobs
        WHEN EXISTS (SELECT 1 FROM power_drains WHERE state != 'rolled_back')
        BEGIN SELECT RAISE(ABORT, 'Shutdown in progress'); END;
    """)


def draining(db):
    return db.execute("SELECT 1 FROM power_drains WHERE state != 'rolled_back'").fetchone() is not None


def enable_queue(db):
    # Called by the new daemon while it holds worker.lock.
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS one_running_job
            ON jobs ((1)) WHERE state IN ('starting', 'running', 'restoring')
        """)
        db.execute("DROP INDEX IF EXISTS one_gpu_job")


def update(db, job_id, **values):
    values["updated"] = time.time()
    assignments = ", ".join(f"{field} = ?" for field in values)
    with db:
        db.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", (*values.values(), job_id))


def get_job(db, job_id):
    row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise JobNotFound(f"Unknown job {job_id}")
    return row


def media_kind(db, job_id):
    row = db.execute("SELECT kind FROM job_media WHERE job_id=?", (job_id,)).fetchone()
    return row["kind"] if row else "image"


def media_input(db, job_id):
    return db.execute("SELECT reference_id,duration_seconds FROM job_inputs WHERE job_id=?", (job_id,)).fetchone()


def reference_images(db, job_id):
    return tuple(row["reference_id"] for row in db.execute(
        "SELECT reference_id FROM job_reference_images WHERE job_id=? ORDER BY position", (job_id,),
    ))


def submit(db, job_id, kind, prompt, seed, timeout, *, legacy=False, reference_id=None,
           duration_seconds=None, reference_ids=None):
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError("The job ID must contain 1–64 ASCII letters, digits, underscores or dashes")
    if kind not in WORKFLOWS:
        raise ValueError("Unknown job kind")
    duration = WORKFLOWS[kind].get("duration")
    if duration:
        if not isinstance(reference_id, str) or not media_refs.REFERENCE.fullmatch(reference_id):
            raise ValueError("Expected a Steelbloom image reference_id")
        if duration_seconds is None:
            duration_seconds = duration["default"]
        if type(duration_seconds) is not int or not duration["min"] <= duration_seconds <= duration["max"]:
            raise ValueError("Duration is outside this model's supported range")
    elif reference_id is not None or duration_seconds is not None:
        raise ValueError("This model does not take a reference image or custom duration")
    if reference_ids is not None:
        limit = WORKFLOWS[kind].get("max_reference_images", 0)
        if not isinstance(reference_ids, list) or not 1 <= len(reference_ids) <= limit:
            raise ValueError("Invalid number of reference images for this model")
        if any(not isinstance(ref, str) or not media_refs.REFERENCE.fullmatch(ref) for ref in reference_ids):
            raise ValueError("Each reference must be a Steelbloom image ID")
    references = tuple(reference_ids or ())
    prompt = prompt.strip() if isinstance(prompt, str) else ""
    if not prompt or len(prompt) > 8000 or type(timeout) is not int or not 10 <= timeout <= 1800:
        raise ValueError("Expected a prompt of 1–8000 characters and a timeout of 10–1800 seconds")
    prompt.encode("utf-8")
    if seed is not None and (type(seed) is not int or not 0 <= seed < 2**63):
        raise ValueError("Seed out of range")
    with db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if prior is not None:
            original = db.execute("SELECT seed FROM job_requests WHERE job_id = ?", (job_id,)).fetchone()
            seed_matches = seed == original["seed"] if original and not legacy else seed in (None, prior["seed"])
            original_input = media_input(db, job_id)
            options = tuple(original_input) if original_input else (None, None)
            if ((prior["prompt"], prior["timeout"], media_kind(db, job_id)) != (prompt, timeout, kind)
                    or not seed_matches or options != (reference_id, duration_seconds)
                    or reference_images(db, job_id) != references):
                raise JobConflict("This key already identifies a different job request")
            return prior, False
        if draining(db):
            raise Draining("Shutdown in progress")
        old_worker = db.execute("SELECT 1 FROM sqlite_master WHERE name='one_gpu_job'").fetchone()
        queued = db.execute("SELECT COUNT(*) FROM jobs WHERE state='queued'").fetchone()[0]
        if queued >= MAX_QUEUED or (old_worker and next_job(db) is not None):
            raise QueueFull("The GPU job queue is full")
        required_refs = references if reference_id is None else (reference_id,)
        now = time.time()
        if any(not db.execute("SELECT 1 FROM image_refs WHERE id=? AND (pinned=1 OR expires_at>=?)", (ref, now)).fetchone()
               for ref in required_refs):
            raise MissingReference("No current image matches the reference.")
        actual_seed = seed if seed is not None else secrets.randbits(63)
        db.execute(
            "INSERT INTO jobs (id, prompt, seed, timeout, state, created, updated) "
            "VALUES (?, ?, ?, ?, 'queued', ?, ?)",
            (job_id, prompt, actual_seed, timeout, now, now),
        )
        db.execute("INSERT INTO job_media VALUES (?,?)", (job_id, kind))
        db.execute("INSERT INTO job_requests VALUES (?,?)", (job_id, seed))
        if reference_id:
            db.execute("INSERT INTO job_inputs VALUES (?,?,?)", (job_id, reference_id, duration_seconds))
        db.executemany("INSERT INTO job_reference_images VALUES (?,?,?)",
                       ((job_id, index, ref) for index, ref in enumerate(references)))
        return get_job(db, job_id), True


def next_job(db):
    return db.execute("""
        SELECT * FROM jobs WHERE state IN ('queued', 'starting', 'running', 'restoring')
        ORDER BY (state = 'queued'), created, id LIMIT 1
    """).fetchone()


def claim(db, job_id):
    with db:
        return db.execute(
            "UPDATE jobs SET state='starting',updated=? WHERE id=? AND state='queued'",
            (time.time(), job_id),
        ).rowcount == 1


def control(db, job_id):
    return db.execute("SELECT * FROM job_control WHERE job_id=?", (job_id,)).fetchone()


def state_of(db, row):
    settings = control(db, row["id"])
    return "cancelled" if settings and settings["cancelled"] else row["state"]


def cancellation_requested(db, job_id):
    return db.execute("SELECT 1 FROM job_cancellations WHERE job_id = ?", (job_id,)).fetchone() is not None


def cancel(db, job_id, *, allow_running=False):
    with db:
        changed = db.execute(
            "UPDATE jobs SET state='failed',updated=? WHERE id=? AND state='queued'",
            (time.time(), job_id),
        ).rowcount
        # Store cancellation separately so an older worker sees a terminal row.
        if changed:
            db.execute("INSERT INTO job_control (job_id,cancelled) VALUES (?,1)", (job_id,))
        row = get_job(db, job_id)
        if state_of(db, row) == "cancelled":
            return row
        if allow_running and row["state"] in {"starting", "running"}:
            db.execute("INSERT OR IGNORE INTO job_cancellations (job_id) VALUES (?)", (job_id,))
            return row
        if allow_running and cancellation_requested(db, job_id):
            return row
        raise JobConflict("The job has passed the cancellation point" if allow_running
                          else "Only a queued job can be cancelled")


def complete_render(db, job_id, output):
    with db:
        db.execute("BEGIN IMMEDIATE")
        cancelled = cancellation_requested(db, job_id)
        db.execute("UPDATE jobs SET state='restoring', output=?, updated=? WHERE id=?",
                   (None if cancelled else json.dumps(output), time.time(), job_id))
    return not cancelled


def complete_cancellation(db, job_id, chat_ready):
    with db:
        mark_cancelled(db, job_id, chat_ready)


def mark_cancelled(db, job_id, chat_ready):
    db.execute("""INSERT INTO job_control (job_id,cancelled) VALUES (?,1)
                  ON CONFLICT(job_id) DO UPDATE SET cancelled=1""", (job_id,))
    db.execute("""UPDATE jobs SET state='failed', output=NULL, error=NULL, recovery_error=NULL,
                  qwen_ready=?, updated=? WHERE id=?""", (int(chat_ready), time.time(), job_id))


def fail_before_handoff(db, job_id, error, chat_ready):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if cancellation_requested(db, job_id):
            mark_cancelled(db, job_id, chat_ready)
        else:
            db.execute("UPDATE jobs SET state='failed', error=?, updated=? WHERE id=?",
                       (error, time.time(), job_id))


def artifact_path(db, row, index=0):
    if row["output"] is None:
        raise ValueError("The media artifact is not ready")
    image = json.loads(row["output"])[index]
    root = (Path.home() / "comfyui/app/output").resolve()
    base = root / "Steelbloom" / row["id"]
    path = (root / image["subfolder"] / image["filename"]).resolve()
    if not path.is_relative_to(base) or path.suffix.lower() != WORKFLOWS[media_kind(db, row["id"])]["suffix"]:
        raise ValueError("Unexpected output location")
    return path
