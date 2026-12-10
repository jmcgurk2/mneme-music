-- Your verdicts on stories: approved, or flagged with a note that goes to the model for the rewrite.
CREATE TABLE story_reviews (
  id          INTEGER PRIMARY KEY,
  entity_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
  verdict     TEXT NOT NULL CHECK (verdict IN ('approve', 'flag')),
  note        TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX story_reviews_entity ON story_reviews(entity_id, id);
