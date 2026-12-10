-- Users, guests and per-user history (modelled on hestly.ai's household-api).
-- One household. Roles: owner (manages people and settings), member (own history
-- and preferences), guest (browse and play; nothing personal is kept).
-- No passwords: invite links and device links; only token hashes are stored.

CREATE TABLE users (
  id           INTEGER PRIMARY KEY,
  display_name TEXT NOT NULL,
  role         TEXT NOT NULL CHECK (role IN ('owner', 'member', 'guest')),
  avatar       TEXT,                    -- colour or image path
  settings     TEXT NOT NULL DEFAULT '{}', -- JSON: default room, note length, radio host on/off ...
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  disabled_at  TEXT
);

-- The shared guest profile: always present, never personalised.
INSERT INTO users (id, display_name, role) VALUES (1, 'Guest', 'guest');

CREATE TABLE sessions (
  token_hash  TEXT PRIMARY KEY,
  user_id     INTEGER NOT NULL REFERENCES users(id),
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at  TEXT NOT NULL,
  last_seen   TEXT,
  user_agent  TEXT,
  revoked_at  TEXT
);
CREATE INDEX sessions_user ON sessions(user_id);

-- One-time links: an invite creates a new person; a device link (for_user set)
-- signs another phone or tablet in as an existing person.
CREATE TABLE invites (
  token_hash   TEXT PRIMARY KEY,
  role         TEXT NOT NULL CHECK (role IN ('owner', 'member')),
  display_name TEXT NOT NULL,
  for_user     INTEGER REFERENCES users(id),
  created_by   INTEGER REFERENCES users(id),
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at   TEXT NOT NULL,
  used_at      TEXT,
  revoked_at   TEXT
);

-- Append-only record of sign-ins, invites and changes.
CREATE TABLE audit (
  id       INTEGER PRIMARY KEY,
  at       TEXT NOT NULL DEFAULT (datetime('now')),
  user_id  INTEGER,
  action   TEXT NOT NULL,
  detail   TEXT
);

-- History and preferences become per person. Nothing has been stored yet, so the
-- v1 tables are recreated rather than migrated.
DROP TABLE play_history;
CREATE TABLE play_history (
  id          INTEGER PRIMARY KEY,
  user_id     INTEGER REFERENCES users(id),  -- NULL: started outside Maestro (MA app, Home Assistant)
  entity_id   INTEGER REFERENCES entities(id) ON DELETE SET NULL,
  ma_uri      TEXT,
  player      TEXT,
  source      TEXT NOT NULL DEFAULT 'music_assistant',
  played_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX play_history_user ON play_history(user_id, played_at);

DROP TABLE preferences;
CREATE TABLE preferences (
  user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  entity_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  kind        TEXT NOT NULL CHECK (kind IN ('like', 'dislike', 'never_play')),
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (user_id, entity_id, kind)
);
