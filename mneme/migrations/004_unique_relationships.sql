-- SQLite treats NULLs as distinct in UNIQUE constraints, so links with no role
-- (artist_of, track_on, recorded_at ...) were stored again on every re-ingest.
DELETE FROM relationships WHERE id NOT IN (
  SELECT MIN(id) FROM relationships GROUP BY source_id, type, target_id, IFNULL(role, '')
);
CREATE UNIQUE INDEX relationships_unique ON relationships(source_id, type, target_id, IFNULL(role, ''));
