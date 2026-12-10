-- Keep the checker's reasons with each draft, so rejected notes can be explained.
ALTER TABLE dossiers ADD COLUMN problems TEXT NOT NULL DEFAULT '[]';
-- Cached cover art per album (path under /data/art).
ALTER TABLE entities ADD COLUMN art_path TEXT;
