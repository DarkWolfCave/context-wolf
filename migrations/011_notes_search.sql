-- Migration 011: full-text index for notes.
--
-- context_search lists the notes that match a query best (notes were not
-- searchable from there before). Matching uses a German full-text vector
-- (stemming joins "Adresse"/"Adressen"; mixed German/English notes still
-- match on exact English words). A generated column keeps it in sync for
-- every writer (CLI, MCP, GUI) without application code.
--
-- Additive and idempotent: one generated column + one GIN index.

ALTER TABLE notes ADD COLUMN IF NOT EXISTS search_tsv tsvector
    GENERATED ALWAYS AS (
        setweight(to_tsvector('german', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('german', coalesce(content, '')), 'B')
    ) STORED;
CREATE INDEX IF NOT EXISTS idx_notes_search_tsv ON notes USING GIN (search_tsv);
