-- Migration 009: Freshness - keep readers from acting on outdated entries.
--
-- Context entries are an append-only log. When a later entry updates or
-- closes what an earlier one said, a reader who finds the earlier one first
-- has no way to notice. This migration adds the bookkeeping the read tools
-- need to point at the newer state:
--
--   * cw_settings        key/value settings shared by all clients of this DB
--                        (e.g. close_check = off | warn | enforce)
--   * action_supersedes  explicit "entry X is superseded by entry Y" links
--   * action_refs        identifiers an entry mentions (now #N, TODO #N,
--                        commit hashes, issue numbers, codes like "R7"),
--                        extracted by the application from the FULL content
--                        (content > 1 KB is stored compressed, so SQL cannot
--                        scan it). Used to find newer entries on the same topic.
--   * action_ref_index   which entries have been indexed, with the content
--                        hash at indexing time (re-index after edits)
--   * now_items.status_ref  optional pointer to a status document that must be
--                        kept in sync when the item changes
--   * now_items.updated_at  last change of the item itself
--
-- Purely additive and idempotent: no existing column, constraint, view or row
-- is changed. Foreign keys use ON DELETE CASCADE so deleting an entry (CLI,
-- MCP or GUI) removes its bookkeeping rows automatically.

CREATE TABLE IF NOT EXISTS cw_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS action_supersedes (
    old_id      BIGINT NOT NULL REFERENCES actions(id) ON DELETE CASCADE,
    new_id      BIGINT NOT NULL REFERENCES actions(id) ON DELETE CASCADE,
    created_at  BIGINT NOT NULL DEFAULT EXTRACT(EPOCH FROM NOW())::BIGINT,
    PRIMARY KEY (old_id, new_id),
    CONSTRAINT action_supersedes_not_self CHECK (old_id <> new_id)
);
CREATE INDEX IF NOT EXISTS idx_action_supersedes_new ON action_supersedes (new_id);

CREATE TABLE IF NOT EXISTS action_refs (
    action_id   BIGINT NOT NULL REFERENCES actions(id) ON DELETE CASCADE,
    ref         TEXT NOT NULL,
    PRIMARY KEY (action_id, ref)
);
CREATE INDEX IF NOT EXISTS idx_action_refs_ref ON action_refs (ref);

CREATE TABLE IF NOT EXISTS action_ref_index (
    action_id     BIGINT PRIMARY KEY REFERENCES actions(id) ON DELETE CASCADE,
    content_hash  TEXT,
    indexed_at    BIGINT NOT NULL DEFAULT EXTRACT(EPOCH FROM NOW())::BIGINT
);

ALTER TABLE now_items ADD COLUMN IF NOT EXISTS status_ref VARCHAR(300);

-- When the item itself (title, bucket, status) last changed. Lets readers see
-- that an entry mentioning the item is newer than the item's own wording.
-- Existing rows get the newest of their known change times.
ALTER TABLE now_items ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP;
UPDATE now_items
   SET updated_at = GREATEST(created_at, moved_to_bucket_at, COALESCE(done_at, created_at))
 WHERE updated_at IS NULL;
ALTER TABLE now_items ALTER COLUMN updated_at SET DEFAULT NOW();
