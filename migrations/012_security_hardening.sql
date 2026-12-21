-- Migration 012: security hardening.
--
--   * test_cases.approval_mac   HMAC of (command, working directory) created by
--                               `cm` with a key that only exists on the user's
--                               machine. Commands without a valid approval are
--                               shown and need an interactive confirmation
--                               before they run.
--   * change_history            previous state of rows that a tool deleted or
--                               overwrote (notes, Now item titles, context
--                               entries, infra hosts/services, supersedes
--                               links), so a destructive call can be undone
--                               with `cm history` / `cm restore`. Kept 90 days.
--
-- Additive and idempotent.

ALTER TABLE test_cases ADD COLUMN IF NOT EXISTS approval_mac TEXT;

CREATE TABLE IF NOT EXISTS change_history (
    id          BIGSERIAL PRIMARY KEY,
    ts          BIGINT NOT NULL DEFAULT EXTRACT(EPOCH FROM NOW())::BIGINT,
    kind        TEXT NOT NULL,      -- note | now_title | action | infra_host | infra_service | supersede
    item_id     BIGINT,
    operation   TEXT NOT NULL,      -- delete | edit | unsupersede
    source      TEXT,               -- tool / command that made the change
    snapshot    TEXT NOT NULL,      -- JSON of the previous state
    restored_at BIGINT
);
CREATE INDEX IF NOT EXISTS idx_change_history_kind_item ON change_history (kind, item_id);
CREATE INDEX IF NOT EXISTS idx_change_history_ts ON change_history (ts);
