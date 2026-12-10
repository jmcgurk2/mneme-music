import asyncio

import pytest

from mneme import db, explorer, jobs, research, songs


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    db.migrate(c)
    yield c
    c.close()


def album_with_songs(conn, titles=("Hotel California", "New Kid in Town")):
    e = lambda kind, name: conn.execute("INSERT INTO entities (kind, name, mbid) VALUES (?, ?, ?)",
                                        (kind, name, f"mb-{kind}-{name}")).lastrowid
    album, band = e("release_group", "Hotel California"), e("artist", "Eagles")
    conn.execute("INSERT INTO relationships (source_id, type, target_id) VALUES (?, 'artist_of', ?)", (band, album))
    works = []
    for n, t in enumerate(titles, 1):
        rec, work = e("recording", t), e("work", t)
        conn.execute("INSERT INTO relationships (source_id, type, target_id, role) VALUES (?, 'track_on', ?, ?)",
                     (rec, album, f"1-{n}"))
        conn.execute("INSERT INTO relationships (source_id, type, target_id) VALUES (?, 'performance_of', ?)", (rec, work))
        works.append(work)
    conn.execute("INSERT INTO albums (group_key, name, artist, entity_id, status) "
                 "VALUES ('eagles|hotelcalifornia', 'Hotel California', 'Eagles', ?, 'researched')", (album,))
    return album, works


ARTICLE = [{"heading": "Lead", "text": "\"Hotel California\" is a song by the Eagles.\nIt was released in 1977."},
           {"heading": "Background", "text": "Don Felder wrote the music on a beach in Malibu."},
           {"heading": "Charts", "text": "Number 1 in the US."},
           {"heading": "Personnel", "text": "Don Henley – vocals"},
           {"heading": "Reception", "text": ""}]


def test_about_shows_the_story_not_charts_or_lists(conn):
    _, (work, _) = album_with_songs(conn)
    songs.save(conn, work, "Hotel California", ARTICLE)
    a = songs.about(conn, work)
    assert a["lead"] == ["\"Hotel California\" is a song by the Eagles.", "It was released in 1977."]
    assert [s["heading"] for s in a["sections"]] == ["Background"]
    assert a["url"] == "https://en.wikipedia.org/wiki/Hotel_California"
    assert songs.about(conn, 999) is None


def test_backfill_files_articles_read_for_album_stories(conn):
    album, (hc, nk) = album_with_songs(conn)
    src = research.add_source(conn, "wikipedia_context", "https://en.wikipedia.org/wiki/Hotel_California_(song)",
                              "Wikipedia: Hotel California (song)", research.WP_LICENCE, ARTICLE)
    research.add_claim(conn, album, "[The song “Hotel California” — Background] Don Felder wrote…", src)
    assert songs.backfill_from_sources(conn) == 1
    assert songs.backfill_from_sources(conn) == 0  # already filed
    assert songs.with_notes(conn, [hc, nk]) == {hc}
    # the album's track list and the song page know
    a = explorer.album(conn, album)
    assert [t["song_notes"] for t in a["tracks"]] == [True, False]
    assert explorer.song(conn, hc)["about"]["title"] == "Hotel California (song)"
    assert explorer.track_credits(conn, album, 1, 1)["song_notes"] is True


def test_lookup_job_checks_each_song_once(conn, monkeypatch):
    album, (hc, nk) = album_with_songs(conn)
    asked = []

    async def fake_article(wikipedia, track, artist):
        asked.append((track, artist))
        return ("Hotel California", ARTICLE) if track == "Hotel California" else None
    monkeypatch.setattr(songs, "song_article", fake_article)
    assert songs.enqueue_missing(conn) == 1
    assert asyncio.run(songs.research_album_songs(conn, album, None)) == {"found": 1, "none": 1}
    assert asked == [("Hotel California", "Eagles"), ("New Kid in Town", "Eagles")]
    assert asyncio.run(songs.research_album_songs(conn, album, None)) == {"found": 0, "none": 0}
    assert songs.with_notes(conn, [hc, nk]) == {hc}
    conn.execute("DELETE FROM jobs")
    assert songs.enqueue_missing(conn) == 0  # nothing left to look up
