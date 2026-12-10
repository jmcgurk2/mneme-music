-- Which copy of an album plays by default (MP3 vs FLAC vs remaster), chosen on the album page.
ALTER TABLE library_items ADD COLUMN preferred INTEGER NOT NULL DEFAULT 0;
