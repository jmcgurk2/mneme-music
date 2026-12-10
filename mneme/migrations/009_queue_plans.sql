-- What a speaker should do when what Maestro queued runs out.
CREATE TABLE queue_plans (
  queue_id     TEXT PRIMARY KEY,
  mode         TEXT NOT NULL CHECK (mode IN ('maestro_radio', 'ma_autoplay', 'stop')),
  user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
  seed         INTEGER,                 -- last recording the radio walked from
  known        TEXT NOT NULL DEFAULT '[]',  -- uris Maestro queued here (tracks and albums), to tell its queue from others
  extended_at  INTEGER,                 -- queue index at which Maestro last added tracks
  updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
