import pytest
from fastapi.testclient import TestClient

from mneme import artists, db, library, research
from mneme.config import Settings
from mneme.main import create_app
from test_library import LibMA, album
from test_playback import owner


def track(i, name, artist, album_uri=None, secs=200):
    return {"item_id": i, "uri": f"library://track/{i}", "name": name, "duration": secs,
            "artists": [{"name": artist}], "album": {"uri": album_uri, "name": "?"} if album_uri else None}


def test_what_counts_as_a_single():
    assert library.is_single_copy("single", 5, 1500)
    assert library.is_single_copy("ep", None, None)
    assert library.is_single_copy("album", 1, 240)          # one song taken from a compilation
    assert library.is_single_copy("compilation", 2, 500)
    assert not library.is_single_copy("album", 1, 7200)     # a whole concert in one file
    assert not library.is_single_copy("album", 3, 600)
    assert not library.is_single_copy("album", 0, 0)        # nothing of it in the library (streaming)
    assert not library.is_single_copy(None, None, None)     # not counted yet


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    db.migrate(c)
    yield c
    c.close()


async def test_sync_lists_singles_and_keeps_them_out_of_albums(conn):
    albums = [album(1, "Whole Album", "Band"), album(2, "Big Compilation", "Various Artists"),
              album(3, "Learning to Fly", "Pink Floyd"), album(4, "Live at the O2", "Band")]
    albums[2]["album_type"] = "single"
    tracks = ([track(10 + n, f"Song {n}", "Band", "library://album/1") for n in range(9)]
              + [track(30, "Bad Ones", "Matthew Dear", "library://album/2")]           # one song from a compilation
              + [track(31, "Learning to Fly", "Pink Floyd", "library://album/3"),
                 track(32, "One Slip", "Pink Floyd", "library://album/3")]
              + [track(40, "Whole Show", "Band", "library://album/4", secs=7000)]       # one file, a whole concert
              + [track(50, "Loose Song", "Nobody"), track(51, "Loose Song", "Nobody")])  # no album; twice
    out = await library.sync(conn, LibMA(albums, albums, tracks))
    assert out["singles"] == 4  # Bad Ones, Learning to Fly, One Slip, Loose Song (once)
    singles = {r["name"]: r for r in conn.execute("SELECT * FROM library_tracks")}
    assert set(singles) == {"Bad Ones", "Learning to Fly", "One Slip", "Loose Song"}
    assert singles["Bad Ones"]["album"] == "Big Compilation" and singles["Loose Song"]["album"] is None
    shown = [a["name"] for a in library.browse(conn, per_page=100)["albums"]]
    assert shown == ["Whole Album", "Live at the O2"]  # singles live under Singles
    s = library.singles(conn)
    assert [t["name"] for t in s["tracks"]][:1] == ["Bad Ones"] and "P" in s["letters"]


def test_artist_pages_and_lists(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner(app)
    c = state.conn
    band = research.upsert_entity(c, "artist", "The Eagles", "f46bd570-5768-462e-b84c-c7c993bbf47e")
    henley = research.upsert_entity(c, "person", "Don Henley", "aaaaaaaa-0000-4000-8000-000000000001")
    rg = research.upsert_entity(c, "release_group", "Eagles", "bbbbbbbb-0000-4000-8000-000000000002")
    c.execute("UPDATE entities SET year = 1972 WHERE id = ?", (rg,))
    research.add_rel(c, band, "artist_of", rg, None, None)
    research.add_rel(c, henley, "member_of", band, "drums, vocals", None, "1971", None)
    c.execute("INSERT INTO albums (group_key, name, artist, year, entity_id, status) VALUES ('eagles', 'Eagles', 'Eagles', 1972, ?, 'researched')", (rg,))
    c.execute("INSERT INTO albums (group_key, name, artist, year, status) VALUES ('desperado', 'Desperado', 'The Eagles', 1973, 'queued')")
    c.execute("INSERT INTO library_tracks (ma_uri, name, artist, year) VALUES ('library://track/9', 'Take It Easy (single)', 'The Eagles', 1972)")
    c.execute("INSERT INTO albums (group_key, name, artist, status) VALUES ('x', 'Kind of Blue', 'Miles Davis', 'queued')")

    d = artists.directory(c)
    names = [a["name"] for a in d["artists"]]
    assert names == ["The Eagles", "Miles Davis"]           # filed under E: "The" ignored
    eagles = d["artists"][0]
    assert eagles["id"] == band and eagles["albums"] == 2 and eagles["singles"] == 1

    page = client.get(f"/artist/{band}").text
    assert "Members" in page and "Don Henley" in page and "drums, vocals" in page
    assert "Desperado" in page and "Take It Easy (single)" in page and "reading about" in page.lower()
    assert c.execute("SELECT 1 FROM jobs WHERE kind = 'research_artist' AND dedupe_key = ?", (f"artist:{band}",)).fetchone()
    # a person-page link to a band goes to the artist page; a name finds the artist
    assert client.get(f"/person/{band}", follow_redirects=False).headers["location"] == f"/artist/{band}"
    assert client.get("/artist?name=the%20eagles", follow_redirects=False).headers["location"] == f"/artist/{band}"
    assert "Kind of Blue" in client.get("/artist?name=Miles%20Davis").text  # not researched: library part only
    assert client.get("/artist?name=Nobody").status_code == 404
    assert "Miles Davis" in client.get("/artists").text and "Take It Easy (single)" in client.get("/singles").text
    home = client.get("/").text
    assert "Artists" in home and "Singles" in home
    client.__exit__(None, None, None)


async def test_artist_research_reads_the_article_and_members(conn):
    band = research.upsert_entity(conn, "artist", "The Police", "9e0e2b01-41db-4008-bd8b-988977d6019a")
    sting = research.upsert_entity(conn, "person", "Sting", "7944ed53-2a58-4035-9b93-140a71e41c34")
    research.add_rel(conn, sting, "member_of", band, "bass, vocals", None, "1977", "1986")

    class MB:
        async def artist(self, mbid):
            rels = [{"type": "wikipedia", "url": {"resource": "https://en.wikipedia.org/wiki/" + ("The_Police" if mbid.startswith("9e0e") else "Sting_(musician)")}}]
            return {"type": "Group" if mbid.startswith("9e0e") else "Person", "life-span": {"begin": "1977", "end": "1986", "ended": True},
                    "area": {"name": "London"}, "relations": rels}

    class WP:
        async def sections(self, title):
            if title == "The Police":
                return [{"heading": "Lead", "text": "The Police were an English rock band formed in London in 1977. " * 3},
                        {"heading": "History", "text": "Sting and Stewart Copeland often argued in the studio."},
                        {"heading": "Discography", "text": "Outlandos d'Amour, Reggatta de Blanc"}]
            return [{"heading": "Lead", "text": "Sting is an English musician from Wallsend."}]
    counts = await artists.research(conn, band, MB(), None, WP())
    assert counts == {"facts": 2, "article": 2, "members": 1}
    statements = [r[0] for r in conn.execute("SELECT statement FROM claims WHERE entity_id = ?", (band,))]
    assert any("argued" in s for s in statements) and not any("Reggatta" in s for s in statements)
    assert any(s.startswith("[Sting — Biography]") for s in statements)
    extra = conn.execute("SELECT json_extract(extra, '$.bio.title'), json_extract(extra, '$.artist_researched') FROM entities WHERE id = ?", (band,)).fetchone()
    assert extra[0] == "The Police" and extra[1] == 1


def test_untagged_files_go_last_and_are_not_an_artist(conn):
    conn.execute("INSERT INTO library_tracks (ma_uri, name, artist) VALUES ('library://track/1', '101_Pink_Floyd_-_Track', '[unknown]')")
    conn.execute("INSERT INTO library_tracks (ma_uri, name, artist) VALUES ('library://track/2', 'Fall Down', 'Toad the Wet Sprocket')")
    s = library.singles(conn)
    assert [t["name"] for t in s["tracks"]] == ["Fall Down"] and [t["name"] for t in s["untagged"]] == ["101_Pink_Floyd_-_Track"]
    assert [a["name"] for a in artists.directory(conn)["artists"]] == ["Toad the Wet Sprocket"]


def test_one_artist_however_the_name_is_written(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner(app)
    c = state.conn
    assert library.artist_key("Eagles, The") == library.artist_key("The Eagles") == library.artist_key("Eagles")
    assert library.artist_key("The The") == "the"                     # a band called The The keeps its name
    band = research.upsert_entity(c, "artist", "Eagles", "f46bd570-5768-462e-b84c-c7c993bbf47e")
    stray = research.upsert_entity(c, "person", "The Eagles", None)   # made from one album's credit
    for n, (name, credit) in enumerate([("Desperado", band), ("The Very Best Of", stray), ("Hell Freezes Over", band)]):
        rg = research.upsert_entity(c, "release_group", name, f"cccccccc-0000-4000-8000-00000000000{n}")
        research.add_rel(c, credit, "artist_of", rg, None, None)
        c.execute("INSERT INTO albums (group_key, name, artist, entity_id, status) VALUES (?, ?, 'Eagles', ?, 'researched')",
                  (f"k{n}", name, rg))
    research.add_rel(c, band, "artist_of", c.execute("SELECT entity_id FROM albums WHERE group_key = 'k2'").fetchone()[0],
                     None, None)  # credited twice: counted once
    c.execute("INSERT INTO albums (group_key, name, artist, status) VALUES ('o', 'On the Border', 'Eagles, The', 'queued')")
    c.execute("INSERT INTO library_tracks (ma_uri, name, artist) VALUES ('library://track/9', 'Victim of Love', 'The Eagles')")

    d = artists.directory(c)
    assert [(a["name"], a["id"], a["albums"], a["singles"]) for a in d["artists"]] == [("Eagles", band, 4, 1)]
    assert artists.find_by_name(c, "Eagles, The") == band
    assert library.singles(c, "", artists.name_index(c))["tracks"][0]["artist_id"] == band
    r = client.get(f"/artist/{stray}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == f"/artist/{band}"
    page = client.get(f"/artist/{band}").text
    assert all(t in page for t in ("Desperado", "The Very Best Of", "Hell Freezes Over", "On the Border", "Victim of Love"))
    client.__exit__(None, None, None)


def test_albums_filed_under_old_keys_join_their_album(conn):
    c = conn
    c.execute("INSERT INTO albums (id, group_key, name, artist, status) VALUES (1, 'eagles|desperado', 'Desperado', 'Eagles', 'researched')")
    c.execute("INSERT INTO albums (id, group_key, name, artist, status) VALUES (2, 'various|desperado', 'Desperado', 'Eagles, The', 'queued')")
    c.execute("INSERT INTO albums (id, group_key, name, artist, status) VALUES (3, 'various|eagles', 'Eagles', 'Eagles, The', 'queued')")
    for i, alb in ((1, 1), (2, 2), (3, 3)):
        c.execute("INSERT INTO library_albums (ma_uri, name, artist, album_id) VALUES (?, 'x', 'y', ?)", (f"library://album/{i}", alb))
    assert library.rekey(c) == 1
    assert c.execute("SELECT album_id FROM library_albums WHERE ma_uri = 'library://album/2'").fetchone()[0] == 1
    assert [tuple(r) for r in c.execute("SELECT id, group_key FROM albums ORDER BY id")] == [(1, "eagles|desperado"), (3, "eagles|eagles")]


def test_a_copy_retagged_from_various_artists_joins_its_album(conn):
    c = conn
    c.execute("INSERT INTO albums (id, group_key, name, artist, status) VALUES (1, 'lylelovett|lylelovettandhislargeband', 'Lyle Lovett and His Large Band', 'Lyle Lovett', 'researched')")
    c.execute("INSERT INTO albums (id, group_key, name, artist, status) VALUES (2, 'various|lylelovettandhislargeband', 'Lyle Lovett And His Large Band', 'Various Artists', 'queued')")
    c.execute("INSERT INTO library_albums (ma_uri, name, artist, album_id) VALUES ('library://album/1', 'Lyle Lovett and His Large Band', 'Lyle Lovett', 1)")
    # the FLAC copy, retagged: Music Assistant now names its artist
    c.execute("INSERT INTO library_albums (ma_uri, name, artist, album_id) VALUES ('library://album/2', 'Lyle Lovett And His Large Band', 'Lyle Lovett', 2)")
    library.regroup(c)
    assert [tuple(r) for r in c.execute("SELECT album_id FROM library_albums ORDER BY ma_uri")] == [(1,), (1,)]


def test_copies_research_finds_to_be_different_albums_are_split(conn):
    c = conn
    debut = research.upsert_entity(c, "release_group", "Lyle Lovett", "dddddddd-0000-4000-8000-000000000001")
    band = research.upsert_entity(c, "release_group", "Lyle Lovett and His Large Band", "dddddddd-0000-4000-8000-000000000002")
    c.execute("INSERT INTO albums (id, group_key, name, artist) VALUES (1, 'lylelovett|lylelovett', 'Lyle Lovett', 'Lyle Lovett')")
    c.execute("INSERT INTO albums (id, group_key, name, artist) VALUES (2, 'various|lylelovettandhislargeband', 'Lyle Lovett and His Large Band', 'Lyle Lovett')")
    c.execute("INSERT INTO album_aliases (group_key, album_id) VALUES ('lylelovett|lylelovettandhislargeband', 1)")
    for n, (name, alb, ent) in enumerate([("Lyle Lovett", 1, debut), ("Lyle Lovett and His Large Band", 1, band),
                                          ("Lyle Lovett and His Large Band", 2, band)]):
        c.execute("INSERT INTO library_albums (ma_uri, name, artist, album_id) VALUES (?, ?, 'Lyle Lovett', ?)", (f"library://album/{n}", name, alb))
        c.execute("INSERT INTO library_items (entity_id, ma_uri, media_type) VALUES (?, ?, 'album')", (ent, f"library://album/{n}"))
    library.regroup(c)
    got = {r["name"]: (r["entity_id"], r["n"]) for r in c.execute(
        "SELECT a.name, a.entity_id, COUNT(l.id) n FROM albums a JOIN library_albums l ON l.album_id = a.id GROUP BY a.id")}
    assert got == {"Lyle Lovett": (debut, 1), "Lyle Lovett and His Large Band": (band, 2)}
    assert c.execute("SELECT album_id FROM album_aliases").fetchone()[0] != 1
