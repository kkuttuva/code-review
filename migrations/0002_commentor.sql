-- 0002_commentor.sql — sticky summary storage (design doc §3.7)

-- One summary comment per MR, edited in place across commits. Keyed by mr_id
-- (not (mr_id, commit_hash)) because the summary spans every version of the MR.
CREATE TABLE IF NOT EXISTS mr_summaries (
  mr_id      TEXT PRIMARY KEY,
  comment_id TEXT NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
