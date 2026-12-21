-- Migration 010: Freshness events - make the freshness layer measurable.
--
-- Records what the close check and the read hints actually did, so the
-- thresholds can be judged on real use: how often a save was refused or
-- warned, how often items were closed in the same call, how often readers
-- were pointed at a newer / superseding entry. Aggregated counts only; the
-- detail column holds ids (no entry content). Rows older than 180 days are
-- pruned by the application.
--
-- Additive and idempotent.

CREATE TABLE IF NOT EXISTS freshness_events (
    id          BIGSERIAL PRIMARY KEY,
    ts          BIGINT NOT NULL DEFAULT EXTRACT(EPOCH FROM NOW())::BIGINT,
    kind        TEXT NOT NULL,      -- refused | warned | soft_hint | closed | renamed | superseded | hint_newer | hint_superseded | hint_status
    source      TEXT,               -- tool / command that produced it (context_save, context_search, cm save, ...)
    project     TEXT,
    count       INTEGER NOT NULL DEFAULT 1,
    detail      TEXT                -- ids involved, e.g. "now:21,todo:12" (never content)
);
CREATE INDEX IF NOT EXISTS idx_freshness_events_ts ON freshness_events (ts);
CREATE INDEX IF NOT EXISTS idx_freshness_events_kind ON freshness_events (kind, ts);
