"""One live HTTP turn at a time, with an optional one-shot automatic window."""
import os
import time

from runtime import CHAT_MODEL

WAIT_SECONDS = 150
TURN_SECONDS = 90
AUTO_RENDER_SECONDS = 30
AUTO_TURN_SECONDS = 30
# Count startup against the window, and reserve room for KV park and GPU return.
# Recovery still runs to completion if the driver exceeds the reservation.
AUTO_WINDOW_SECONDS = 60
AUTO_RESERVE_SECONDS = 90
OPEN = ("waiting", "ready", "streaming")


def setup(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS renders (
            job_id TEXT PRIMARY KEY, pid INT NOT NULL, start_ticks INT NOT NULL,
            deadline REAL NOT NULL, paused_at REAL
        );
        CREATE TABLE IF NOT EXISTS side_turns (
            id TEXT PRIMARY KEY, job_id TEXT NOT NULL, state TEXT NOT NULL,
            expires REAL NOT NULL, error TEXT
        );
        CREATE TABLE IF NOT EXISTS auto_windows (
            job_id TEXT PRIMARY KEY, not_before REAL, request_id TEXT,
            profile TEXT, started_at REAL, resumed_at REAL
        );
        CREATE TABLE IF NOT EXISTS render_timings (
            job_id TEXT PRIMARY KEY, revision TEXT NOT NULL, seconds REAL NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_interactive_turn
        ON side_turns ((1)) WHERE state IN ('waiting', 'ready', 'streaming');
    """)


def auto_enabled(model, profile):
    models = os.environ.get("STEELBLOOM_AUTO_WINDOW_MODELS", "")
    profiles = os.environ.get("STEELBLOOM_AUTO_WINDOW_PROFILES", CHAT_MODEL)
    return bool(model and profile and model in (m.strip() for m in models.split(","))
                and profile in (p.strip() for p in profiles.split(",")))


def note_running(db, job_id):
    """Start the clock only after ComfyUI shows this prompt actually running."""
    with db:
        db.execute("""
            INSERT INTO auto_windows (job_id, not_before) VALUES (?,?)
            ON CONFLICT(job_id) DO UPDATE SET not_before=excluded.not_before
            WHERE auto_windows.not_before IS NULL
        """, (job_id, time.time() + AUTO_RENDER_SECONDS))


def auto_status(db, job_id, profile, *, request_id=None):
    # job_store initializes the side queue schema before serving requests.
    import job_store

    workflow = job_store.WORKFLOWS.get(job_store.media_kind(db, job_id), {})
    enabled = auto_enabled(workflow.get("model"), profile)
    row = db.execute("""
        SELECT w.not_before, w.started_at, w.resumed_at, c.run_until, r.deadline, r.paused_at,
               j.state, j.prompt_id, c.interrupt_disabled,
               EXISTS(SELECT 1 FROM job_cancellations WHERE job_id=j.id) AS cancelling
        FROM jobs j JOIN renders r ON r.job_id=j.id
        JOIN job_control c ON c.job_id=j.id LEFT JOIN auto_windows w ON w.job_id=j.id
        WHERE j.id=?
    """, (job_id,)).fetchone()
    now = time.time()
    used = row is not None and row["started_at"] is not None
    budget = 0
    if row and row["run_until"] is not None:
        paused = max(0, now - row["paused_at"]) if row["paused_at"] is not None else 0
        budget = max(0, row["run_until"] - row["deadline"] - paused)
    available = bool(enabled and row and not used and row["state"] == "running"
                     and row["prompt_id"] and row["paused_at"] is None
                     and not row["interrupt_disabled"] and not row["cancelling"]
                     and row["deadline"] > max(now, row["not_before"] or now)
                     and budget >= AUTO_WINDOW_SECONDS + AUTO_RESERVE_SECONDS)
    if available and db.execute("""
        SELECT 1 FROM side_turns WHERE id IS NOT ? AND
        (state='streaming' OR (state IN ('waiting','ready') AND expires>?))
    """, (request_id, now)).fetchone():
        available = False
    return {"enabled": enabled, "available": available, "used": used,
            "not_before": row["not_before"] if row else None, "budget_seconds": int(budget),
            "turn_seconds": AUTO_TURN_SECONDS, "started_at": row["started_at"] if row else None,
            "resumed_at": row["resumed_at"] if row else None}


def enqueue(db, job_id, request_id, *, auto=False, profile=None):
    with db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        if auto and not auto_status(db, job_id, profile)["available"]:
            return None
        row = db.execute("""
            SELECT j.id FROM jobs j JOIN renders r ON r.job_id = j.id
            LEFT JOIN job_control c ON c.job_id=j.id
            WHERE j.id=? AND j.state='running' AND j.prompt_id IS NOT NULL
            AND COALESCE(c.interrupt_disabled,0)=0
            AND NOT EXISTS (SELECT 1 FROM job_cancellations WHERE job_id=j.id)
        """, (job_id,)).fetchone()
        if row is None:
            return None
        db.execute("UPDATE side_turns SET state='cancelled' WHERE state IN ('waiting','ready') AND expires<=?", (now,))
        if db.execute("SELECT 1 FROM side_turns WHERE state IN ('waiting','ready','streaming')").fetchone():
            return None
        accepted = db.execute(
            "INSERT INTO side_turns VALUES (?, ?, 'waiting', ?, NULL) ON CONFLICT(id) DO NOTHING",
            (request_id, job_id, now + WAIT_SECONDS),
        ).rowcount
        if accepted and auto:
            db.execute("""
                INSERT INTO auto_windows (job_id,request_id,profile) VALUES (?,?,?)
                ON CONFLICT(job_id) DO UPDATE SET request_id=excluded.request_id,profile=excluded.profile
            """, (job_id, request_id, profile))
    return request_id if accepted else None


def read(db, request_id):
    return db.execute("SELECT * FROM side_turns WHERE id=?", (request_id,)).fetchone()


def waiting(db, job_id):
    return db.execute(
        """SELECT t.*, w.profile AS auto_profile, w.not_before
           FROM side_turns t LEFT JOIN auto_windows w ON w.job_id=t.job_id AND w.request_id=t.id
           WHERE t.job_id=? AND t.state='waiting' AND t.expires>?""",
        (job_id, time.time()),
    ).fetchone()


def begin_pause(db, job_id, request_id, profile):
    """Claim the live waiter and the automatic allowance in the same commit."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        turn = waiting(db, job_id)
        if not turn or turn["id"] != request_id:
            return False
        now = time.time()
        if db.execute("SELECT 1 FROM job_cancellations WHERE job_id=?", (job_id,)).fetchone():
            return False
        if turn["auto_profile"] is not None:
            if turn["not_before"] is None or now < turn["not_before"]:
                return False
            status = auto_status(db, job_id, profile, request_id=request_id)
            if turn["auto_profile"] != profile or not status["available"]:
                db.execute("UPDATE side_turns SET state='cancelled' WHERE id=?", (request_id,))
                return False
            db.execute("UPDATE auto_windows SET started_at=? WHERE job_id=?", (now, job_id))
        db.execute("UPDATE renders SET paused_at=? WHERE job_id=?", (now, job_id))
        db.execute("""
            INSERT INTO job_control (job_id,pause_phase) VALUES (?,'pausing')
            ON CONFLICT(job_id) DO UPDATE SET pause_phase='pausing'
        """, (job_id,))
        return True


def transition(db, request_id, before, after, error=None, ttl=None):
    states = ",".join("?" for _ in before)
    now = time.time()
    parameters = (after, error, now + ttl if ttl is not None else None, request_id, *before)
    unexpired = """
        AND expires>? AND NOT EXISTS (
            SELECT 1 FROM job_cancellations WHERE job_id=side_turns.job_id
        )
    """ if after in ("ready", "streaming") else ""
    if unexpired:
        parameters += (now,)
    with db:
        result = db.execute(
            f"UPDATE side_turns SET state=?, error=?, expires=COALESCE(?,expires)"
            f" WHERE id=? AND state IN ({states}){unexpired}",
            parameters,
        )
    return result.rowcount == 1


def cancel_open(db, job_id, message):
    with db:
        db.execute(
            "UPDATE side_turns SET state='failed',error=? WHERE job_id=? AND state IN ('waiting','ready','streaming')",
            (message, job_id),
        )


def cancel_stale(db):
    with db:
        db.execute("""
            UPDATE side_turns SET state='failed',error='The scheduler restarted'
            WHERE state IN ('waiting','ready','streaming')
        """)
