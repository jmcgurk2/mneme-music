-- Every album in Music Assistant's library, researched or not, so the whole library is browsable.
CREATE TABLE library_albums (
  id          INTEGER PRIMARY KEY,
  ma_uri      TEXT NOT NULL UNIQUE,
  name        TEXT NOT NULL,
  artist      TEXT,
  year        INTEGER,
  image       TEXT,                     -- Music Assistant image proxy id
  sources     TEXT,                     -- e.g. "Files", "Plex + Spotify"
  play_rank   INTEGER,                  -- 1 = most played, from Music Assistant
  status      TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'queued', 'researched', 'not_found')),
  note        TEXT,                     -- why identification failed
  played_at   TEXT,                     -- last time it played anywhere, while not yet researched
  seen_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX library_albums_status ON library_albums(status);

-- Higher runs first. Notes (write_dossier) also wait for the overnight window unless priority >= 100.
ALTER TABLE jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
DROP INDEX jobs_ready;
CREATE INDEX jobs_ready ON jobs(status, priority DESC, id);

-- Owner settings, e.g. notes_window = "01:00-07:00", notes_paused = "0".
CREATE TABLE settings (
  key         TEXT PRIMARY KEY,
  value       TEXT NOT NULL,
  updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
