"""Short-lived, content-addressed references for images sent to the gateway."""
import base64
import binascii
import hashlib
import json
import re
import time

REFERENCE = re.compile(r"img_[0-9a-f]{24}")
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_STORED = 32
LIFETIME = 24 * 60 * 60
EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg"}

# Workspace importance levels and their TTLs (seconds)
IMPORTANCE_TTL = {
    "low": 6 * 60 * 60,        # 6 hours
    "normal": 24 * 60 * 60,    # 24 hours
    "high": 7 * 24 * 60 * 60,  # 7 days
}


def setup(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS workspaces (
            id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            importance TEXT NOT NULL DEFAULT 'normal',
            created REAL NOT NULL,
            updated REAL NOT NULL,
            last_used REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS image_refs (
            id TEXT PRIMARY KEY,
            workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
            media_type TEXT NOT NULL,
            payload BLOB NOT NULL,
            importance TEXT NOT NULL DEFAULT 'normal',
            pinned INTEGER NOT NULL DEFAULT 0,
            created REAL NOT NULL,
            expires_at REAL NOT NULL,
            transient INTEGER NOT NULL DEFAULT 0,
            seen REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS job_inputs (
            job_id TEXT PRIMARY KEY, reference_id TEXT NOT NULL, duration_seconds INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS job_reference_images (
            job_id TEXT NOT NULL, position INTEGER NOT NULL, reference_id TEXT NOT NULL,
            PRIMARY KEY (job_id, position)
        );
    """)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='idx_workspace_reference_storage'").fetchone():
        with db:
            db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in db.execute("PRAGMA table_info(image_refs)")}
            now = time.time()
            db.execute("""
                INSERT OR IGNORE INTO workspaces (id,label,created,updated,last_used)
                VALUES ('default','Default Workspace',?,?,?)
            """, (now, now, now))
            additions = {
                "workspace_id": "TEXT REFERENCES workspaces(id)",
                "importance": "TEXT NOT NULL DEFAULT 'normal'",
                "pinned": "INTEGER NOT NULL DEFAULT 0",
                "created": "REAL",
                "expires_at": "REAL",
                "transient": "INTEGER NOT NULL DEFAULT 1",
            }
            for name, definition in additions.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE image_refs ADD COLUMN {name} {definition}")
            db.execute("""
                UPDATE image_refs SET created=COALESCE(created,seen),
                    expires_at=COALESCE(expires_at,seen + ?), workspace_id=COALESCE(workspace_id,'default')
            """, (LIFETIME,))
            db.execute("CREATE INDEX IF NOT EXISTS idx_workspace_reference_storage ON image_refs(workspace_id,transient)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_image_refs_expires ON image_refs(expires_at)")


ACTIVE_REFS = """
    SELECT ref.reference_id FROM job_inputs ref JOIN jobs j ON j.id=ref.job_id
    WHERE j.state IN ('queued','starting','running','restoring')
    UNION
    SELECT ref.reference_id FROM job_reference_images ref JOIN jobs j ON j.id=ref.job_id
    WHERE j.state IN ('queued','starting','running','restoring')
"""


def parse_inline_image(url):
    if not isinstance(url, str) or not url.startswith("data:image/"):
        return None
    header, _, encoded = url.partition(",")
    if len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
        return None
    content_type = header.removeprefix("data:").removesuffix(";base64")
    if content_type not in EXTENSIONS or header != f"data:{content_type};base64":
        return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    magic = b"\x89PNG\r\n\x1a\n" if content_type == "image/png" else b"\xff\xd8\xff"
    if len(raw) > MAX_IMAGE_BYTES or not raw.startswith(magic):
        return None
    reference = "img_" + hashlib.sha256(raw).hexdigest()[:24]
    return reference, content_type, raw


def attach_references(db, body):
    # Reuse the same short identifier in every turn, so historical prefixes
    # stay identical across requests. Only inline user images are retained.
    if b'data:image/' not in body:
        return body
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return body
    if not isinstance(data, dict):
        return body
    messages = data.get("messages", data.get("input"))
    if not isinstance(messages, list):
        return body
    references = {}
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        parts = message.get("content")
        if not isinstance(parts, list):
            continue
        annotated = []
        for part in parts:
            annotated.append(part)
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind == "image_url":
                image_url = part.get("image_url")
                url = image_url.get("url") if isinstance(image_url, dict) else None
            elif kind == "input_image":
                url = part.get("image_url")
            else:
                continue
            image = parse_inline_image(url)
            if image is None:
                continue
            ref, content_type, raw = image
            references.pop(ref, None)
            references[ref] = (content_type, raw)
            annotated.append({"type": "input_text" if kind == "input_image" else "text",
                              "text": f"[Steelbloom image reference_id: {ref}]"})
        message["content"] = annotated
    if not references:
        return body
    now = time.time()
    with db:
        db.executemany("""
            INSERT INTO image_refs (id,workspace_id,media_type,payload,importance,pinned,created,expires_at,seen,transient)
            VALUES (?, 'default', ?, ?, 'normal', 0, ?, ?, ?, 1)
            ON CONFLICT(id) DO UPDATE SET seen=excluded.seen, expires_at=excluded.expires_at
        """, [(ref, mime, raw, now, now + LIFETIME, time.time()) for ref, (mime, raw) in references.items()])
        db.execute(f"""
            DELETE FROM image_refs WHERE pinned=0 AND id NOT IN ({ACTIVE_REFS}) AND (
                expires_at < ? OR (transient=1 AND id NOT IN (
                    SELECT id FROM image_refs WHERE transient=1 ORDER BY seen DESC,rowid DESC LIMIT ?
                ))
            )
        """, (now, MAX_STORED))
    return json.dumps(data, ensure_ascii=True).encode()


# Workspace management functions

def create_workspace(db, workspace_id, label, importance="normal"):
    """Create or update a workspace."""
    now = time.time()
    with db:
        db.execute("""
            INSERT INTO workspaces (id, label, importance, created, updated, last_used)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                label=excluded.label,
                importance=excluded.importance,
                updated=excluded.updated
        """, (workspace_id, label, importance, now, now, now))
    return get_workspace(db, workspace_id)


def get_workspace(db, workspace_id):
    """Get workspace by ID."""
    row = db.execute("SELECT * FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
    if row is None:
        return None
    # Count references and total bytes
    stats = db.execute("""
        SELECT COUNT(*) as count, COALESCE(SUM(LENGTH(payload)), 0) as bytes
        FROM image_refs WHERE workspace_id=?
    """, (workspace_id,)).fetchone()
    return {
        "id": row["id"],
        "label": row["label"],
        "importance": row["importance"],
        "created_at": row["created"],
        "updated_at": row["updated"],
        "last_used_at": row["last_used"],
        "reference_count": stats["count"],
        "total_bytes": stats["bytes"],
    }


def list_workspaces(db):
    """List all workspaces with statistics."""
    rows = db.execute("""
        SELECT w.*,
               COUNT(r.id) as ref_count,
               COALESCE(SUM(LENGTH(r.payload)), 0) as total_bytes
        FROM workspaces w
        LEFT JOIN image_refs r ON r.workspace_id = w.id
        GROUP BY w.id
        ORDER BY w.last_used DESC
    """).fetchall()
    return [{
        "id": row["id"],
        "label": row["label"],
        "importance": row["importance"],
        "created_at": row["created"],
        "updated_at": row["updated"],
        "last_used_at": row["last_used"],
        "reference_count": row["ref_count"],
        "total_bytes": row["total_bytes"],
    } for row in rows]


def update_workspace(db, workspace_id, label=None, importance=None):
    """Update workspace metadata."""
    workspace = get_workspace(db, workspace_id)
    if workspace is None:
        return None
    now = time.time()
    updates = []
    params = []
    if label is not None:
        updates.append("label=?")
        params.append(label)
    if importance is not None:
        updates.append("importance=?")
        params.append(importance)
    if updates:
        updates.append("updated=?")
        params.append(now)
        params.append(workspace_id)
        with db:
            db.execute(f"UPDATE workspaces SET {', '.join(updates)} WHERE id=?", params)
    return get_workspace(db, workspace_id)


def delete_workspace(db, workspace_id):
    """Delete an unused workspace with its references."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if workspace_id == "default":
            raise ValueError("The default workspace is reserved for chat attachments")
        if db.execute(f"""
            SELECT 1 FROM image_refs WHERE workspace_id=? AND (pinned=1 OR id IN ({ACTIVE_REFS}))
        """, (workspace_id,)).fetchone():
            raise ValueError("The workspace contains a pinned reference or a reference in an active job")
        db.execute("DELETE FROM image_refs WHERE workspace_id=?", (workspace_id,))
        return db.execute("DELETE FROM workspaces WHERE id=?", (workspace_id,)).rowcount == 1


def upload_reference(db, workspace_id, media_type, payload, importance="normal", pinned=False):
    """Store a content-addressed image in one workspace."""
    if len(payload) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the payload limit")
    magic = b"\x89PNG\r\n\x1a\n" if media_type == "image/png" else b"\xff\xd8\xff"
    if media_type not in EXTENSIONS or not payload.startswith(magic):
        raise ValueError("Image signature does not match the media type")
    ref_id = "img_" + hashlib.sha256(workspace_id.encode() + b"\0" + payload).hexdigest()[:24]
    now = time.time()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM workspaces WHERE id=?", (workspace_id,)).fetchone():
            return None
        db.execute("""
            INSERT INTO image_refs (id,workspace_id,media_type,payload,importance,pinned,created,expires_at,seen,transient)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(id) DO NOTHING
        """, (ref_id, workspace_id, media_type, payload, importance, int(pinned), now, now + IMPORTANCE_TTL[importance], now))
        db.execute("UPDATE workspaces SET last_used=? WHERE id=?", (now, workspace_id))
    return ref_id


def get_reference(db, ref_id):
    """Get reference metadata by ID."""
    row = db.execute("SELECT * FROM image_refs WHERE id=?", (ref_id,)).fetchone()
    if row is None:
        return None
    # Check if used by any jobs
    used_by = db.execute("""
        SELECT job_id FROM job_inputs WHERE reference_id=?
        UNION ALL
        SELECT job_id FROM job_reference_images WHERE reference_id=?
    """, (ref_id, ref_id)).fetchall()
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "media_type": row["media_type"],
        "size_bytes": len(row["payload"]),
        "importance": row["importance"],
        "pinned": bool(row["pinned"]),
        "created_at": row["created"],
        "expires_at": None if row["pinned"] else row["expires_at"],
        "used_by_jobs": [r["job_id"] for r in used_by],
    }


def list_references(db, workspace_id=None):
    """List references, optionally filtered by workspace."""
    if workspace_id:
        rows = db.execute("""
            SELECT id,workspace_id,media_type,LENGTH(payload) AS size_bytes,importance,pinned,created,expires_at
            FROM image_refs WHERE workspace_id=? AND (pinned=1 OR expires_at>=?) ORDER BY created DESC
        """, (workspace_id, time.time())).fetchall()
    else:
        rows = db.execute("""
            SELECT id,workspace_id,media_type,LENGTH(payload) AS size_bytes,importance,pinned,created,expires_at
            FROM image_refs WHERE pinned=1 OR expires_at>=? ORDER BY created DESC
        """, (time.time(),)).fetchall()
    return [{
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "media_type": row["media_type"],
        "size_bytes": row["size_bytes"],
        "importance": row["importance"],
        "pinned": bool(row["pinned"]),
        "created_at": row["created"],
        "expires_at": None if row["pinned"] else row["expires_at"],
    } for row in rows]


def delete_reference(db, workspace_id, ref_id):
    """Delete an unused reference in its owning workspace."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM image_refs WHERE id=? AND workspace_id=?",
                          (ref_id, workspace_id)).fetchone():
            return False
        if db.execute(f"SELECT 1 WHERE ? IN ({ACTIVE_REFS})", (ref_id,)).fetchone():
            raise ValueError("An active job uses this reference")
        db.execute("DELETE FROM image_refs WHERE id=?", (ref_id,))
    return True


def garbage_collect(db):
    """Run garbage collection on expired references and empty workspaces."""
    now = time.time()
    deleted_refs = 0
    deleted_workspaces = 0
    with db:
        # Delete expired non-pinned references not used by active jobs
        cursor = db.execute("""
            DELETE FROM image_refs
            WHERE expires_at IS NOT NULL AND expires_at < ? AND pinned = 0
            AND id NOT IN (
                SELECT reference_id FROM job_inputs WHERE job_id IN (
                    SELECT id FROM jobs WHERE state IN ('queued','starting','running','restoring')
                )
                UNION ALL
                SELECT reference_id FROM job_reference_images WHERE job_id IN (
                    SELECT id FROM jobs WHERE state IN ('queued','starting','running','restoring')
                )
            )
        """, (now,))
        deleted_refs = cursor.rowcount
        # Delete empty workspaces (no references, no active jobs, older than 24h)
        cursor = db.execute("""
            DELETE FROM workspaces
            WHERE id NOT IN (SELECT DISTINCT workspace_id FROM image_refs)
            AND id != 'default'
            AND last_used < ?
        """, (now - 24 * 60 * 60,))
        deleted_workspaces = cursor.rowcount
    return {"deleted_references": deleted_refs, "deleted_workspaces": deleted_workspaces}
