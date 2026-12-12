-- Runs once, when the local database volume is first created. Needs the library preloaded
-- (shared_preload_libraries in compose.yml).
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
