-- AssetLibrary.ensure_schema applies this idempotently at service startup.
-- Record of the change; do not run it against a database the service has started on.
CREATE TABLE IF NOT EXISTS asset_items (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    asset_id TEXT NOT NULL PRIMARY KEY,
    media_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    phash TEXT NULL,
    mime TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    width INTEGER NULL,
    height INTEGER NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active','quarantined','retired')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (tenant_id, project_id, sha256),
    CHECK (phash IS NULL OR (length(phash)=16 AND phash NOT GLOB '*[^0-9a-f]*'))
);
CREATE INDEX IF NOT EXISTS asset_items_project_status ON asset_items (tenant_id, project_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS asset_items_project_kind ON asset_items (tenant_id, project_id, kind, width);
CREATE TABLE IF NOT EXISTS asset_versions (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    version_id TEXT NOT NULL PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES asset_items(asset_id) ON DELETE CASCADE,
    parent_version_id TEXT NULL REFERENCES asset_versions(version_id),
    transform TEXT NOT NULL,
    style_profile TEXT NULL,
    media_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS asset_versions_asset ON asset_versions (tenant_id, project_id, asset_id, created_at DESC);
CREATE TABLE IF NOT EXISTS asset_metadata (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    asset_id TEXT NOT NULL PRIMARY KEY REFERENCES asset_items(asset_id) ON DELETE CASCADE,
    display_title TEXT NOT NULL DEFAULT '',
    title_en TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    entities_json TEXT NOT NULL DEFAULT '[]',
    roles_json TEXT NOT NULL DEFAULT '[]',
    style_json TEXT NOT NULL DEFAULT '{}'
);
CREATE VIRTUAL TABLE IF NOT EXISTS asset_fts USING fts5(
    asset_id UNINDEXED, text_ar_norm, text_en, tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS asset_rights (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    asset_id TEXT NOT NULL PRIMARY KEY REFERENCES asset_items(asset_id) ON DELETE CASCADE,
    source_url TEXT NOT NULL DEFAULT '',
    creator TEXT NOT NULL DEFAULT '',
    license_code TEXT NOT NULL DEFAULT 'unknown',
    license_url TEXT NOT NULL DEFAULT '',
    attribution TEXT NOT NULL DEFAULT '',
    restrictions TEXT NOT NULL DEFAULT '',
    retrieved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    verification TEXT NOT NULL CHECK (verification IN ('verified','unverified','rejected'))
);
CREATE TABLE IF NOT EXISTS asset_reviews (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    review_id TEXT NOT NULL PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES asset_items(asset_id) ON DELETE CASCADE,
    version_id TEXT NULL REFERENCES asset_versions(version_id),
    rubric_version TEXT NOT NULL,
    evaluator TEXT NOT NULL,
    scores_json TEXT NOT NULL DEFAULT '{}',
    hard_failures_json TEXT NOT NULL DEFAULT '[]',
    decision TEXT NOT NULL CHECK (decision IN ('pass','repair','replace','needs_review')),
    human_decision TEXT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS asset_reviews_latest ON asset_reviews (tenant_id, project_id, asset_id, created_at DESC);
CREATE TABLE IF NOT EXISTS asset_usage (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    usage_id TEXT NOT NULL PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES asset_items(asset_id),
    version_id TEXT NOT NULL REFERENCES asset_versions(version_id),
    run_id TEXT NOT NULL,
    beat_id TEXT NOT NULL,
    line_id TEXT NOT NULL,
    committed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (run_id, beat_id, version_id)
);
CREATE INDEX IF NOT EXISTS asset_usage_asset ON asset_usage (tenant_id, project_id, asset_id, committed_at DESC);
