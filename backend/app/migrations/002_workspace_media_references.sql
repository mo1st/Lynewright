-- ProjectWorkspaces.schema applies these changes idempotently at service startup.
-- This file is a record of the change; do not run it against a database the service has started on.
ALTER TABLE project_workspace_files ADD COLUMN media_id TEXT;
ALTER TABLE project_workspace_files ADD COLUMN size INTEGER;
-- Side tables keep project_workspace_revisions and project_workspace_change_files at their previous column layout,
-- because the previous release inserts into those tables positionally.
CREATE TABLE IF NOT EXISTS project_workspace_revision_hashes(workspace_id TEXT NOT NULL,revision INTEGER NOT NULL,revision_hash TEXT NOT NULL,PRIMARY KEY(workspace_id,revision));
CREATE TABLE IF NOT EXISTS project_workspace_change_file_refs(change_id TEXT NOT NULL,path TEXT NOT NULL,size INTEGER NOT NULL,PRIMARY KEY(change_id,path));
