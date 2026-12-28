-- Apply before deploying the HTTPS upload service to an existing database.
ALTER TABLE managed_upload_sessions
    ADD COLUMN transport TEXT NOT NULL DEFAULT 'mcp_chunks';

CREATE TABLE IF NOT EXISTS managed_upload_grants (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    upload_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('issued','in_progress','used','revoked')),
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL,
    attempt_updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS managed_upload_grant_upload
    ON managed_upload_grants(upload_id,state);
