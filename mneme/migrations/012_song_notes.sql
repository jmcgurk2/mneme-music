-- Songs' own Wikipedia articles: background, writing, recording, reception. One row per song (MusicBrainz work)
-- once Mneme has looked; source_id is NULL when it looked and found no article.
CREATE TABLE song_notes (
  work_id     INTEGER PRIMARY KEY REFERENCES entities(id) ON DELETE CASCADE,
  source_id   INTEGER REFERENCES sources(id) ON DELETE SET NULL,
  title       TEXT,
  checked_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
