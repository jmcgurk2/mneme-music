-- Singles: what each copy is (Music Assistant's album type) and how much of it is in the library.
ALTER TABLE library_albums ADD COLUMN album_type TEXT;      -- album, single, ep, compilation, live, soundtrack, unknown
ALTER TABLE library_albums ADD COLUMN tracks INTEGER;       -- tracks of it in the library
ALTER TABLE library_albums ADD COLUMN seconds INTEGER;      -- their total length
-- 1 when every copy is a single, an EP or only a track or two of an album: listed under Singles, not Albums
ALTER TABLE albums ADD COLUMN single INTEGER NOT NULL DEFAULT 0;

-- The tracks listed under Singles: from singles and EPs, albums with only a track or two, or no album at all.
CREATE TABLE library_tracks (
  ma_uri      TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  artist      TEXT,
  album       TEXT,                     -- the album it comes from, if any
  album_uri   TEXT,
  album_id    INTEGER REFERENCES albums(id) ON DELETE SET NULL,
  year        INTEGER,
  seconds     INTEGER,
  image       TEXT,                     -- Music Assistant image proxy id
  seen_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX library_tracks_album ON library_tracks(album_id);
