-- Index tool calls by time, so `--since` windows read only the window.
--
-- `stats tools`, `summary` and `diff` filter tool calls on `started_at`. With
-- no index on it, every windowed query scanned the whole table, so its cost
-- grew with the total history whatever the window. The read commands work
-- without this index (they need schema 4), just slower.
--
-- Additive only: one index, no table rebuilt, no trigger fires.

CREATE INDEX IF NOT EXISTS idx_tool_calls_started ON tool_calls(started_at);
