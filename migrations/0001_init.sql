-- 0001_init.sql — core schema (design doc §4)

CREATE TABLE IF NOT EXISTS mr_reviews (
  mr_id          TEXT NOT NULL,
  commit_hash    TEXT NOT NULL,
  repo_id        TEXT NOT NULL,
  mr_url         TEXT NOT NULL,
  author         TEXT NOT NULL,
  diff_blob_ref  TEXT,
  status         TEXT NOT NULL DEFAULT 'received',
  lease_owner    TEXT,
  lease_expires  TIMESTAMPTZ,
  attempts       INT NOT NULL DEFAULT 0,
  error          TEXT,
  coverage       JSONB,
  skill_versions JSONB,
  deadline_at    TIMESTAMPTZ,
  tokens_in      BIGINT NOT NULL DEFAULT 0,
  tokens_out     BIGINT NOT NULL DEFAULT 0,
  latency_ms     BIGINT,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (mr_id, commit_hash)
);
CREATE INDEX IF NOT EXISTS idx_reviews_status ON mr_reviews (status);
CREATE INDEX IF NOT EXISTS idx_reviews_lease  ON mr_reviews (lease_expires)
  WHERE status IN ('claimed','reviewing','consolidating','persisting','posting');

CREATE TABLE IF NOT EXISTS findings (
  id            BIGSERIAL PRIMARY KEY,
  mr_id         TEXT NOT NULL,
  commit_hash   TEXT NOT NULL,
  fingerprint   TEXT NOT NULL,
  category      TEXT NOT NULL,
  severity      TEXT NOT NULL CHECK (severity IN ('critical','major','minor')),
  description   TEXT NOT NULL,
  suggested_fix TEXT,
  file_path     TEXT,
  line_start    INT,
  line_end      INT,
  diff_side     TEXT,
  dedup_group_id TEXT,
  source_agent  TEXT NOT NULL,
  confidence    REAL,
  is_consolidated BOOLEAN NOT NULL DEFAULT FALSE, -- raw rows kept for eval
  lifecycle     TEXT NOT NULL DEFAULT 'detected',
  post_status   TEXT NOT NULL DEFAULT 'pending',
  github_comment_id TEXT,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_findings_mr ON findings (mr_id, commit_hash);
CREATE INDEX IF NOT EXISTS idx_findings_fp ON findings (mr_id, fingerprint);

CREATE TABLE IF NOT EXISTS skills (
  skill_id   TEXT NOT NULL,
  repo_id    TEXT,                       -- NULL = global
  version    INT NOT NULL,
  content    TEXT NOT NULL,
  enabled    BOOLEAN NOT NULL DEFAULT TRUE,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (skill_id, version)
);

CREATE TABLE IF NOT EXISTS finding_feedback (
  id          BIGSERIAL PRIMARY KEY,
  fingerprint TEXT NOT NULL,
  mr_id       TEXT NOT NULL,
  event       TEXT NOT NULL, -- resolved|reaction_up|reaction_down|reply_fp|reply_other
  actor       TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Outbox doubles as the Drop-1 queue (SKIP LOCKED). topic = logical queue.
CREATE TABLE IF NOT EXISTS outbox (
  id            BIGSERIAL PRIMARY KEY,
  topic         TEXT NOT NULL,           -- 'review' | 'comment'
  partition_key TEXT NOT NULL,           -- mr_id (FIFO-per-MR for 'comment')
  event_type    TEXT NOT NULL,
  payload       JSONB NOT NULL,
  available_at  TIMESTAMPTZ NOT NULL DEFAULT now(),  -- debounce via delay
  claimed_by    TEXT,
  claimed_until TIMESTAMPTZ,
  done_at       TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_outbox_poll
  ON outbox (topic, available_at) WHERE done_at IS NULL;

CREATE TABLE IF NOT EXISTS dlq (
  id         BIGSERIAL PRIMARY KEY,
  mr_id      TEXT NOT NULL,
  commit_hash TEXT NOT NULL,
  reason     TEXT NOT NULL,
  payload    JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS schema_migrations (
  filename   TEXT PRIMARY KEY,
  applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
