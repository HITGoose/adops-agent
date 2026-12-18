CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS policy_embedding (
    id UUID PRIMARY KEY,
    embedding VECTOR(512) NOT NULL,
    category VARCHAR(64) NOT NULL DEFAULT '',
    effective_from INTEGER NOT NULL DEFAULT 0,
    effective_to INTEGER NOT NULL DEFAULT 99991231,
    policy_version VARCHAR(32) NOT NULL DEFAULT ''
);

ALTER TABLE policy_embedding ADD COLUMN IF NOT EXISTS category VARCHAR(64) NOT NULL DEFAULT '';
ALTER TABLE policy_embedding ADD COLUMN IF NOT EXISTS effective_from INTEGER NOT NULL DEFAULT 0;
ALTER TABLE policy_embedding ADD COLUMN IF NOT EXISTS effective_to INTEGER NOT NULL DEFAULT 99991231;
ALTER TABLE policy_embedding ADD COLUMN IF NOT EXISTS policy_version VARCHAR(32) NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS ix_policy_embedding_cosine
    ON policy_embedding USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);

CREATE INDEX IF NOT EXISTS ix_policy_embedding_filter
    ON policy_embedding (category, effective_from, effective_to);

CREATE INDEX IF NOT EXISTS ix_policy_embedding_dates
    ON policy_embedding (effective_from, effective_to);
