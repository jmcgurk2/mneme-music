-- One record per album. Each Music Assistant copy (MP3, FLAC, remaster, Plex, Spotify ...) points at it.
CREATE TABLE albums (
  id          INTEGER PRIMARY KEY,
  group_key   TEXT NOT NULL UNIQUE,     -- artist + title, folded, editions and remaster tags removed
  name        TEXT NOT NULL,
  artist      TEXT,
  year        INTEGER,
  image       TEXT,                     -- Music Assistant image proxy id
  play_rank   INTEGER,                  -- best rank among its copies (1 = most played)
  entity_id   INTEGER REFERENCES entities(id) ON DELETE SET NULL,
  status      TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'queued', 'researched', 'not_found')),
  note        TEXT,
  played_at   TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX albums_entity ON albums(entity_id);
CREATE INDEX albums_status ON albums(status);
-- titles that research showed to be another album (e.g. two titles of one soundtrack)
CREATE TABLE album_aliases (
  group_key   TEXT PRIMARY KEY,
  album_id    INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE
);
ALTER TABLE library_albums ADD COLUMN album_id INTEGER REFERENCES albums(id) ON DELETE SET NULL;
CREATE INDEX library_albums_album ON library_albums(album_id);
-- identification was queued once per copy; it is re-queued once per album
DELETE FROM jobs WHERE kind = 'find_album' AND status = 'queued'
  AND json_extract(payload, '$.library_uri') IS NOT NULL;
