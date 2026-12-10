-- Maestro schema v1. SQLite is the single source of truth.

-- Anything that can be a node: artist, person, release_group, release,
-- recording, work, studio, label, genre.
CREATE TABLE entities (
  id          INTEGER PRIMARY KEY,
  kind        TEXT NOT NULL,
  name        TEXT NOT NULL,
  sort_name   TEXT,
  mbid        TEXT UNIQUE,              -- MusicBrainz ID when known
  wikidata    TEXT,                     -- Q-id when known
  year        INTEGER,
  extra       TEXT NOT NULL DEFAULT '{}', -- JSON
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX entities_kind_name ON entities(kind, name);

-- IDs in other systems: music_assistant, jellyfin, navidrome, spotify ...
CREATE TABLE external_ids (
  entity_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  system      TEXT NOT NULL,
  external_id TEXT NOT NULL,
  PRIMARY KEY (system, external_id)
);
CREATE INDEX external_ids_entity ON external_ids(entity_id);

-- Where research came from, with licence and retrieval date.
CREATE TABLE sources (
  id           INTEGER PRIMARY KEY,
  kind         TEXT NOT NULL,           -- musicbrainz, wikipedia, wikidata, coverart, manual
  url          TEXT NOT NULL UNIQUE,
  title        TEXT,
  licence      TEXT,
  retrieved_at TEXT NOT NULL DEFAULT (datetime('now')),
  content      TEXT                     -- cached raw text or JSON
);

-- Typed, optionally dated links between entities. One row per fact.
CREATE TABLE relationships (
  id          INTEGER PRIMARY KEY,
  source_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  type        TEXT NOT NULL,            -- performer, producer, engineer, member_of, recorded_at, influenced_by ...
  target_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  role        TEXT,                     -- instrument or detail, e.g. "saxophone"
  begin_date  TEXT,
  end_date    TEXT,
  evidence_id INTEGER REFERENCES sources(id),
  UNIQUE (source_id, type, target_id, role)
);
CREATE INDEX relationships_target ON relationships(target_id, type);
CREATE INDEX relationships_source ON relationships(source_id, type);

-- Single facts used in written text, each tied to a source.
CREATE TABLE claims (
  id          INTEGER PRIMARY KEY,
  entity_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  statement   TEXT NOT NULL,
  source_id   INTEGER NOT NULL REFERENCES sources(id),
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX claims_entity ON claims(entity_id);

-- Written notes: short (for MA/Jellyfin), full (explorer), per entity.
CREATE TABLE dossiers (
  id          INTEGER PRIMARY KEY,
  entity_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  length      TEXT NOT NULL CHECK (length IN ('short', 'full')),
  body        TEXT NOT NULL,            -- markdown with [n] citation markers
  claim_ids   TEXT NOT NULL DEFAULT '[]', -- JSON list of claims cited
  model       TEXT,
  status      TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'rejected')),
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (entity_id, length)
);

-- Full-text search over notes and cached sources.
CREATE VIRTUAL TABLE search_text USING fts5(
  title, body, entity_id UNINDEXED, kind UNINDEXED
);

-- Albums in the playable library (via Music Assistant).
CREATE TABLE library_items (
  entity_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  ma_uri      TEXT NOT NULL UNIQUE,
  media_type  TEXT NOT NULL,            -- album, track, artist
  path        TEXT,
  seen_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX library_items_entity ON library_items(entity_id);

CREATE TABLE play_history (
  id          INTEGER PRIMARY KEY,
  entity_id   INTEGER REFERENCES entities(id) ON DELETE SET NULL,
  ma_uri      TEXT,
  player      TEXT,
  source      TEXT NOT NULL DEFAULT 'music_assistant',
  played_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE preferences (
  entity_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  kind        TEXT NOT NULL CHECK (kind IN ('like', 'dislike', 'never_play')),
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (entity_id, kind)
);

-- Persistent background job queue.
CREATE TABLE jobs (
  id          INTEGER PRIMARY KEY,
  kind        TEXT NOT NULL,
  payload     TEXT NOT NULL DEFAULT '{}',
  status      TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
  attempts    INTEGER NOT NULL DEFAULT 0,
  last_error  TEXT,
  run_after   TEXT NOT NULL DEFAULT (datetime('now')),
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
  dedupe_key  TEXT UNIQUE
);
CREATE INDEX jobs_ready ON jobs(status, run_after);
