-- Every track that plays (anywhere in Music Assistant), with enough to show it in a history list.
ALTER TABLE play_history ADD COLUMN title TEXT;
ALTER TABLE play_history ADD COLUMN artist TEXT;
ALTER TABLE play_history ADD COLUMN album_id INTEGER REFERENCES albums(id) ON DELETE SET NULL;
ALTER TABLE play_history ADD COLUMN recording_id INTEGER REFERENCES entities(id) ON DELETE SET NULL;
ALTER TABLE play_history ADD COLUMN queue_item TEXT;  -- Music Assistant's id for this play, to log it once
CREATE INDEX play_history_time ON play_history(played_at);
CREATE INDEX play_history_entity ON play_history(entity_id);
CREATE UNIQUE INDEX play_history_once ON play_history(player, queue_item) WHERE queue_item IS NOT NULL;
CREATE INDEX preferences_entity ON preferences(entity_id, kind);
