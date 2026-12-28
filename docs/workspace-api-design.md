# Steelbloom Workspace API Design

## Overview

Workspace system for organizing image references by project/task, with priority-based storage, TTL, and garbage collection.

## Design Principles

1. **RESTful resource-oriented**: workspaces and references are first-class resources
2. **RFC 7807 problem+json** for errors (already in use)
3. **Stable identifiers** for workspaces and repeat uploads
4. **Workspace grouping** for references and their use in jobs
5. **Explicit lifecycle** for creation, usage and cleanup
6. **Reference retention** with low, normal, high and pinned settings

## Resource Model

### Workspace

A logical container for project/task references.

```
GET    /api/v1/workspaces              # List all workspaces
POST   /api/v1/workspaces              # Create workspace
GET    /api/v1/workspaces/{id}         # Get workspace details
PATCH  /api/v1/workspaces/{id}         # Update workspace metadata
DELETE /api/v1/workspaces/{id}         # Delete workspace (cascade references)
GET    /api/v1/workspaces/{id}/references  # List workspace references
```

**Workspace schema:**
```json
{
  "id": "battle-knights",
  "label": "Battle Knights Project",
  "importance": "normal",  // low | normal | high
  "created_at": "2026-12-27T20:00:00Z",
  "updated_at": "2026-12-27T21:00:00Z",
  "last_used_at": "2026-12-27T21:30:00Z",
  "reference_count": 5,
  "total_bytes": 10485760,
  "href": "/api/v1/workspaces/battle-knights"
}
```

### Reference

An image stored in a workspace, available for job submission.

```
POST   /api/v1/workspaces/{id}/references  # Upload reference
GET    /api/v1/workspaces/{id}/references/{ref_id}  # Get reference metadata
DELETE /api/v1/workspaces/{id}/references/{ref_id}  # Delete reference
```

**Reference schema:**
```json
{
  "id": "img_abc123def456...",
  "workspace_id": "battle-knights",
  "media_type": "image/png",
  "size_bytes": 2097152,
  "importance": "high",  // low | normal | high
  "pinned": false,       // if true, never auto-deleted
  "created_at": "2026-12-27T20:00:00Z",
  "expires_at": "2027-01-03T20:00:00Z",  // TTL based on importance
  "used_by_jobs": ["battle-h3-video-10s"],
  "href": "/api/v1/workspaces/battle-knights/references/img_abc123..."
}
```

## Importance Levels & TTL

| Importance | TTL | Use Case | Auto-deletion |
|------------|-----|----------|---------------|
| `low` | 6 hours | Drafts, tests, experiments | First to delete |
| `normal` | 24 hours | Working references | Standard cleanup |
| `high` | 7 days | Final artifacts, key frames | Protected |
| `pinned=true` | Forever | Critical assets | Never auto-deleted |

**GC Strategy:**
1. Delete `low` refs older than 6h
2. Delete `normal` refs older than 24h
3. Delete `high` refs older than 7d (unless used by active job)
4. Never delete `pinned` refs
5. Delete empty workspaces (no refs, no active jobs) after 24h of inactivity

## API Endpoints

### Create Workspace

```http
POST /api/v1/workspaces
Content-Type: application/json

{
  "id": "battle-knights",
  "label": "Battle Knights Project",
  "importance": "normal"
}
```

**Response:** `201 Created` with workspace object

**Errors:**
- A repeated workspace ID updates the label and importance
- `400 Bad Request` — invalid ID format or missing fields

### Upload Reference

```http
POST /api/v1/workspaces/battle-knights/references?importance=high&pinned=false
Content-Type: image/png

<binary image data>
```

**Response:** `201 Created` with reference object

**Errors:**
- `404 Not Found` — workspace doesn't exist
- `413 Payload Too Large` — image > 8MB
- `415 Unsupported Media Type` — not PNG/JPEG
- Repeated image bytes in the same workspace return the existing reference and preserve its retention policy.

### List Workspace References

```http
GET /api/v1/workspaces/battle-knights/references
```

**Response:**
```json
{
  "items": [/* reference objects */]
}
```

### Delete Reference

```http
DELETE /api/v1/workspaces/battle-knights/references/img_abc123...
```

**Response:** `204 No Content`

**Note:** Cannot delete if referenced by active job (409 Conflict)

### Delete Workspace

```http
DELETE /api/v1/workspaces/battle-knights
```

**Response:** `204 No Content`

**Cascade:** Deletes the workspace and its references. The default workspace, pinned references, and references used by active jobs cause `409 Conflict` without deletion.

## MCP Tools

Add to `gpu-mcp.py`:

```python
@mcp.tool(annotations=REGISTER)
async def create_workspace(workspace_id: str, label: str, importance: str = "normal") -> dict:
    """Create or update a workspace for organizing references."""
    ...

@mcp.tool(annotations=READ_ONLY)
async def list_workspaces() -> dict:
    """List all workspaces with statistics."""
    ...

@mcp.tool(annotations=REGISTER)
async def upload_reference(workspace_id: str, file_path: str, importance: str = "normal", pinned: bool = False) -> dict:
    """Upload a local file as a reference to a workspace."""
    ...

@mcp.tool(annotations=READ_ONLY)
async def list_references(workspace_id: str) -> dict:
    """List references in a workspace."""
    ...

@mcp.tool(annotations=CANCEL)
async def delete_reference(workspace_id: str, reference_id: str) -> dict:
    """Delete a reference (if not used by active jobs)."""
    ...
```

## Database Schema

```sql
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
    seen REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_image_refs_workspace ON image_refs(workspace_id);
CREATE INDEX IF NOT EXISTS idx_image_refs_expires ON image_refs(expires_at);
```

## Migration from Current Schema

Current `image_refs` table:
```sql
CREATE TABLE image_refs (
    id TEXT PRIMARY KEY,
    media_type TEXT NOT NULL,
    payload BLOB NOT NULL,
    seen REAL NOT NULL
);
```

Migration steps:
1. Add `workspaces` table
2. Add workspace and retention columns to `image_refs` before creating indexes
3. Create default workspace `default` for existing refs
4. Update existing refs: `workspace_id='default'`, `importance='normal'`, `expires_at=seen+86400`

A release candidate opens a consistent SQLite copy during Ansible preflight. Releases before workspace support write inline image rows using the old layout. Preserve the pre-migration backup and any newer jobs before a schema downgrade.

## Usage Example

```bash
# 1. Create workspace
curl -X POST http://127.0.0.1:18198/api/v1/workspaces \
  -H "Content-Type: application/json" \
  -d '{"id":"battle-knights","label":"Battle Knights","importance":"high"}'

# 2. Upload reference
curl -X POST http://127.0.0.1:18198/api/v1/workspaces/battle-knights/references \
  -H "Content-Type: image/png" \
  --data-binary @battle-frame-minimax-ref-v1.0.png

# 3. Use in job
curl -X POST http://127.0.0.1:18198/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: job-h3-video-001" \
  -d '{
    "model": "minimax-h3-video",
    "input": {
      "prompt": "...",
      "reference_id": "img_abc123...",
      "duration_seconds": 10
    }
  }'

# 4. List workspaces
curl http://127.0.0.1:18198/api/v1/workspaces

# 5. Cleanup (manual or automatic GC)
curl -X DELETE http://127.0.0.1:18198/api/v1/workspaces/battle-knights
```

## Security Considerations

- **Loopback only**: All endpoints require loopback connection (already enforced)
- **Workspace scope**: Resource URLs validate that the reference belongs to the named workspace. Workspaces organize assets within one trusted scheduler; they do not grant separate access rights.
- **Job idempotency**: Submission to `/jobs` uses `Idempotency-Key`. Workspace and reference creation use their resource identifiers.
- **Size limits**: 8MB max per image (already enforced)
- **Rate limiting**: Consider adding per-workspace quotas (future)

## Future Enhancements

1. **Workspace quotas**: Limit total bytes/references per workspace
2. **Access control**: Multi-user support with workspace ownership
3. **Workspace templates**: Predefined importance/TTL profiles
4. **Backup/export**: Export workspace references as archive
5. **Webhook notifications**: Notify on GC events
6. **Search**: Filter references by metadata/tags

## Implementation Priority

**Phase 1 (MVP):**
- Workspace CRUD
- Reference upload/list/delete
- Importance-based TTL
- Basic GC

**Phase 2:**
- MCP tools
- Migration from current schema
- Workspace statistics

**Phase 3:**
- Quotas, access control, templates
- Advanced GC policies
- Backup/export