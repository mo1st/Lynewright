-- ImageQA.ensure_schema applies this idempotently at service startup.
-- Record of the change; do not run it against a database the service has started on.
CREATE TABLE IF NOT EXISTS image_qa_item_budget (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0 CHECK (used >= 0 AND used <= 25),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, project_id, run_id)
);
