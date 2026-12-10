import asyncio
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from mneme import auth, db, jobs, library
from mneme.config import Settings
from mneme.main import create_app
from test_explorer import seed


def album(i, name, artist, uri=None, dom="filesystem_smb", proxy="ab" * 10):
    return {"item_id": i, "uri": uri or f"library://album/{i}", "name": name, "year": 1970 + i,
            "artists": [{"name": artist}], "provider_mappings": [{"provider_domain": dom}],
            "metadata": {"images": [{"type": "thumb", "proxy_id": proxy}]}}


class LibMA:
    def __init__(self, albums, by_plays, tracks=()):
        self.albums, self.by_plays, self.tracks, self.sent = albums, by_plays, list(tracks), []

    async def send(self, command, **args):
        self.sent.append((command, args))
        if command == "music/albums/library_items":
            items = self.by_plays if args.get("order_by") == "play_count_desc" else self.albums
            return items[args.get("offset", 0):args.get("offset", 0) + args.get("limit", 500)]
        if command == "music/tracks/library_items":
            return self.tracks[args.get("offset", 0):args.get("offset", 0) + args.get("limit", 500)]
        if command == "music/albums/album_tracks":
            return [{"uri": "library://track/77", "name": "Song", "track_number": 1, "disc_number": 1, "artists": []},
                    {"uri": "spotify://track/x", "name": "Song", "track_number": 1, "disc_number": 1, "artists": []}]
        return None

    async def players(self):
        return []

    async def close(self):
        pass


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    db.migrate(c)
    yield c
    c.close()


def test_window_and_pauses(conn):
    assert library.in_window(dtime(2, 0), dtime(1, 0), dtime(7, 0))
    assert not library.in_window(dtime(12, 0), dtime(1, 0), dtime(7, 0))
    assert library.in_window(dtime(23, 30), dtime(23, 0), dtime(6, 0)) and library.in_window(dtime(3, 0), dtime(23, 0), dtime(6, 0))
    tz = "America/Denver"
    night = datetime(2026, 11, 29, 2, 0, tzinfo=ZoneInfo(tz))
    day = datetime(2026, 11, 29, 14, 0, tzinfo=ZoneInfo(tz))
    assert "write_dossier" not in library.held_kinds(conn, tz, night)
    assert "write_dossier" in library.held_kinds(conn, tz, day)
    library.set_setting(conn, "notes_paused", "1")
    assert "write_dossier" in library.held_kinds(conn, tz, night)
    library.set_setting(conn, "research_paused", "1")
    assert {"find_album", "research_album"} <= library.held_kinds(conn, tz, night)
    with pytest.raises(ValueError):
        library.parse_window("25:00-07:00")


def test_queue_priority_and_holds(conn):
    a = jobs.enqueue(conn, "find_album", {}, dedupe_key="a")
    b = jobs.enqueue(conn, "find_album", {}, dedupe_key="b")
    notes = jobs.enqueue(conn, "write_dossier", {}, dedupe_key="n", priority=60)
    assert jobs.claim_next(conn, frozenset({"write_dossier"}))["id"] == a  # notes held in the day
    jobs.bump(conn, "b", 60)
    conn.execute("UPDATE jobs SET status = 'queued' WHERE id = ?", (a,))
    assert jobs.claim_next(conn, frozenset({"write_dossier"}))["id"] == b  # played album jumps ahead
    jobs.bump(conn, "n", jobs.URGENT)
    assert jobs.claim_next(conn, frozenset({"write_dossier"}))["id"] == notes  # "write now" ignores the window
    assert jobs.enqueue(conn, "find_album", {}, dedupe_key="a", priority=5) is None  # dedupe still holds


async def test_sync_groups_copies_and_queues_most_played_first(conn):
    albums = [album(1, "Rare", "X"), album(2, "Loved", "Y"), album(3, "Gone soon", "Z"),
              album(4, "Loved (2011 Remaster)", "Y", dom="plex")]
    ma = LibMA(albums, [albums[1], albums[3], albums[0], albums[2]])
    out = await library.sync(conn, ma)
    assert out == {"copies": 4, "albums": 3, "removed": 0, "queued": 3, "singles": 0}
    order = [r[0] for r in conn.execute("SELECT json_extract(payload, '$.album') FROM jobs ORDER BY priority DESC, id")]
    assert order == ["Loved", "Rare", "Gone soon"]
    loved = conn.execute("SELECT * FROM albums WHERE name = 'Loved'").fetchone()
    assert loved["play_rank"] == 1 and loved["status"] == "queued"
    versions = library.copies(conn, loved["id"])
    assert [v["sources"] for v in versions] == ["Files", "Plex"]  # one album, two versions, files first
    # removed from Music Assistant: its copy and album go; a re-sync queues nothing twice
    ma.albums = albums[:2] + albums[3:]
    ma.by_plays = ma.albums
    out = await library.sync(conn, ma)
    assert out["removed"] == 1 and out["queued"] == 0 and out["albums"] == 2
    # playing an album that isn't researched runs it now
    assert library.note_played(conn, "library://album/1") == "research"
    job = jobs.claim_next(conn)
    assert "Rare" in job["payload"] and job["priority"] == jobs.URGENT
    assert __import__("json").loads(job["payload"])["priority"] == jobs.URGENT  # passed on to research and the story
    assert library.note_played(conn, "spotify://track/1") is None  # not an album uri
    rare = conn.execute("SELECT id FROM albums WHERE name = 'Rare'").fetchone()[0]
    library.mark_not_found(conn, loved["id"], "no match")
    assert library.prioritise(conn, loved["id"], 50) == "not_found"
    assert library.prioritise(conn, loved["id"]) == "queued"  # "try again"
    assert rare


def test_grouping_rules():
    k = library.group_key
    assert k("Abbey Road (Remastered)", "The Beatles") == k("Abbey Road", "Beatles")
    assert k("Graceland - 2012 Remaster", "Simon, Paul") == k("Graceland", "Paul Simon")
    assert k("Any Port In A Storm (CD 1)", "Led Zeppelin") != k("Any Port In A Storm (CD 2)", "Led Zeppelin")
    assert k("Greatest Hits", "Queen") != k("Greatest Hits", "Eagles")
    assert k("Now 5", "Various Artists") == k("Now 5", "Various")


def test_research_merges_titles_and_remembers(conn):
    for i, (name, art) in enumerate([("O Brother, Where Art Thou?", "Various Artists"),
                                     ("O Brother, Where Art Thou? Music From the Motion Picture", "Various Artists")], 1):
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist, sources) VALUES (?, ?, ?, 'Files')",
                     (f"library://album/{i}", name, art))
    library.regroup(conn)
    assert conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0] == 2
    e = conn.execute("INSERT INTO entities (kind, name) VALUES ('release_group', 'O Brother')").lastrowid
    for i in (1, 2):
        conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type) VALUES (?, ?, 'album')", (e, f"library://album/{i}"))
    assert library.mark_researched(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0] == 1
    # a new copy with the merged-away title lands on the surviving album
    conn.execute("INSERT INTO library_albums (ma_uri, name, artist) VALUES ('library://album/3', "
                 "'O Brother, Where Art Thou? Music From the Motion Picture', 'Various Artists')")
    library.regroup(conn)
    assert conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0] == 1
    assert library.notes_state(conn, e) is None
    jobs.enqueue(conn, "write_dossier", {"entity_id": e}, dedupe_key="d", priority=3)
    assert library.notes_state(conn, e) == "tonight"
    assert library.note_played(conn, "library://album/3") == "notes" and library.notes_state(conn, e) == "next"


def test_library_pages_settings_and_play(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        state = app.state.maestro
        conn = state.conn
        rg = seed(conn)  # one researched album, library://album/803
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist, sources) VALUES ('library://album/803', 'Wish You Were Here', 'Pink Floyd', 'Files')")
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist, image, sources) VALUES ('library://album/5', 'Dilate', 'Ani DiFranco', 'abcdefabcdefabcdefab', 'Files')")
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist, sources) VALUES ('spotify://album/5', 'Dilate (Remastered)', 'Ani DiFranco', 'Spotify')")
        library.regroup(conn)
        library.queue_new(conn)
        lid = conn.execute("SELECT id FROM albums WHERE name = 'Dilate'").fetchone()[0]
        state.ma = LibMA([], [])
        client.post("/api/auth/redeem", json={"token": auth.bootstrap_owner(conn, "Alex")})
        home = client.get("/").text
        assert "Your library" in home and "Dilate" in home and f"/album/{rg}" in home and f"/library/{lid}" in home
        assert "Dilate" not in client.get("/?show=stories").text
        assert "Dilate" in client.get("/?q=difranco").text
        page = client.get(f"/library/{lid}").text
        assert "number 1 in the research queue" in page and 'data-track-uri="library://track/77"' in page
        assert "2 versions" in page and 'data-ma-uri="spotify://album/5"' in page
        assert "spotify://track/x" not in page  # the same track from a second source is shown once
        researched = conn.execute("SELECT album_id FROM library_albums WHERE ma_uri = 'library://album/803'").fetchone()[0]
        assert client.get(f"/library/{researched}", follow_redirects=False).headers["location"] == f"/album/{rg}"
        assert client.post(f"/api/library/{lid}/research").json()["position"] == 1
        assert client.post("/api/play", json={"library_id": lid, "player_id": "p1", "track_uri": "library://track/77"}).json() == {"ok": True, "then": "maestro_radio"}
        assert [x for x in state.ma.sent if x[0] == "player_queues/play_media"][-1] == ("player_queues/play_media", {"queue_id": "p1", "media": "library://album/5",
                                                                  "option": "replace", "start_item": "library://track/77"})
        assert client.post("/api/play", json={"library_id": lid, "player_id": "p1", "track_uri": "javascript:x"}).status_code == 400
        client.post("/api/play", json={"library_id": lid, "player_id": "p1", "ma_uri": "spotify://album/5"})
        assert [x for x in state.ma.sent if x[0] == "player_queues/play_media"][-1][1]["media"] == "spotify://album/5"
        assert client.post("/api/play", json={"library_id": lid, "player_id": "p1", "ma_uri": "x://album/9"}).status_code == 404
        assert "Overnight window" in client.get("/settings").text
        assert client.post("/api/settings", json={"notes_window": "22:30-05:00"}).json()["ok"]
        assert library.get_setting(conn, "notes_window") == "22:30-05:00"
        assert client.post("/api/settings", json={"notes_window": "late"}).status_code == 400
        assert client.post("/api/library/sync").json() == {"ok": True}
        assert conn.execute("SELECT priority FROM jobs WHERE kind = 'sync_library' AND status = 'queued'").fetchone()[0] == jobs.URGENT
        assert client.post(f"/api/album/{rg}/write-notes").status_code == 404  # nothing queued
        jobs.enqueue(conn, "write_dossier", {"entity_id": rg}, dedupe_key="d1")
        assert client.post(f"/api/album/{rg}/write-notes").json() == {"ok": True}

    with TestClient(app) as guest:
        guest.post("/api/auth/guest")
        assert guest.post(f"/api/library/{lid}/research").status_code == 403
        assert guest.get("/settings").status_code == 403
        assert guest.post("/api/settings", json={"notes_paused": True}).status_code == 403


def test_research_runs_before_the_next_identification(conn):
    jobs.enqueue(conn, "find_album", {}, dedupe_key="f1")
    jobs.enqueue(conn, "find_album", {}, dedupe_key="f2")
    jobs.enqueue(conn, "research_album", {}, dedupe_key="r1", priority=1)  # what find_album queues for f1
    assert jobs.claim_next(conn)["kind"] == "research_album"


def test_copies_show_once_and_local_time(conn):
    for i, n in ((1, "311"), (2, "311 (Remastered)"), (3, "Other")):
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist) VALUES (?, ?, '311')", (f"library://album/{i}", n))
    library.regroup(conn)
    data = library.browse(conn)
    assert data["total"] == 2 and [(a["name"], a["copies"]) for a in data["albums"]] == [("311", 2), ("Other", 1)]
    assert library.local_time("2026-11-28T22:01:59+00:00", "America/Denver") == "28 Nov, 3:01 pm"


def test_leaving_out_plex(conn):
    rows = [("library://album/1", "A", "Files"), ("library://album/2", "A", "Plex"),
            ("library://album/3", "B", "Plex + Spotify"), ("library://album/4", "C", "Plex")]
    for uri, name, src in rows:
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist, sources) VALUES (?, ?, 'X', ?)", (uri, name, src))
    e = conn.execute("INSERT INTO entities (kind, name) VALUES ('release_group', 'C')").lastrowid
    conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type, path) VALUES (?, 'library://album/4', 'album', 'plex')", (e,))
    library.regroup(conn)
    assert conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0] == 3
    library.set_setting(conn, "ignore_sources", "Plex")
    out = library.prune_ignored(conn)
    assert out == {"copies": 2, "links": 1}
    assert [r[0] for r in conn.execute("SELECT sources FROM library_albums ORDER BY id")] == ["Files", "Spotify"]
    assert sorted(r[0] for r in conn.execute("SELECT name FROM albums")) == ["A", "B"]  # C only came from Plex
    assert library.describe_sources({"provider_mappings": [{"provider_domain": "plex"}]}, {"Plex"}) == ""


def test_retry_not_found(conn):
    conn.execute("INSERT INTO library_albums (ma_uri, name, artist, sources) VALUES ('library://album/1', 'IV', 'Led Zeppelin', 'Files')")
    library.regroup(conn)
    aid = conn.execute("SELECT id FROM albums").fetchone()[0]
    library.mark_not_found(conn, aid, "no match")
    jobs.enqueue(conn, "find_album", {}, dedupe_key=f"find:album:{aid}")
    conn.execute("UPDATE jobs SET status = 'done'")
    assert library.retry_not_found(conn) == 1
    assert conn.execute("SELECT status FROM albums").fetchone()[0] == "queued"
    assert conn.execute("SELECT priority FROM jobs WHERE status = 'queued'").fetchone()[0] == 70


def test_sort_letter_files_like_a_record_shop():
    from mneme.library import sort_letter
    assert sort_letter("The Beatles") == "B" and sort_letter("Theory of a Deadman") == "T"
    assert sort_letter(None) == "V" and sort_letter("") == "V"  # Various artists
    assert sort_letter("Édith Piaf") == "E" and sort_letter("10,000 Maniacs") == "#" and sort_letter("!!!") == "#"


def test_copies_are_labelled_by_share_and_streaming_matches_are_not_copies():
    library.SHARES.clear()

    class Provs:
        async def send(self, command, **args):
            return [{"domain": "filesystem_smb", "instance_id": "filesystem_smb--hd", "name": "Filesystem (remote share) [MusicHD]"},
                    {"domain": "filesystem_smb", "instance_id": "filesystem_smb--mp3", "name": "Filesystem (remote share) [music]"},
                    {"domain": "spotify", "instance_id": "spotify--x", "name": "Spotify"}]
    asyncio.run(library.load_shares(Provs()))
    album = {"provider_mappings": [
        {"provider_domain": "filesystem_smb", "provider_instance": "filesystem_smb--hd", "in_library": True},
        {"provider_domain": "filesystem_smb", "provider_instance": "filesystem_smb--mp3", "in_library": True},
        {"provider_domain": "spotify", "provider_instance": "spotify--x", "in_library": False}]}
    assert library.describe_sources(album) == "Music share + MusicHD share"  # Spotify only matched it
    assert library.describe_sources({"provider_mappings": [{"provider_domain": "spotify", "in_library": True}]}) == "Spotify"
    assert library.describe_sources({"provider_mappings": [{"provider_domain": "filesystem_smb", "provider_instance": "new"}]}) == "Files"
    library.SHARES.clear()


def test_repair_detaches_wrong_copies_and_dead_links(conn):
    e = lambda name, kind="release_group": conn.execute("INSERT INTO entities (kind, name) VALUES (?, ?)", (kind, name)).lastrowid
    gh, bcr, lz, zep = e("Greatest Hits"), e("Bay City Rollers", "artist"), e("Led Zeppelin"), e("Led Zeppelin", "artist")
    conn.execute("INSERT INTO relationships (source_id, type, target_id) VALUES (?, 'artist_of', ?), (?, 'artist_of', ?)", (bcr, gh, zep, lz))
    a1 = conn.execute("INSERT INTO albums (group_key, name, artist, entity_id, status) VALUES ('x|gh', 'Greatest Hits', 'Eurythmics', ?, 'researched')", (gh,)).lastrowid
    a2 = conn.execute("INSERT INTO albums (group_key, name, artist, entity_id, status) VALUES ('lz|lz', 'Led Zeppelin', 'Led Zeppelin', ?, 'researched')", (lz,)).lastrowid
    for uri, name, artist, aid, ent in [("library://album/1", "Greatest Hits", "Eurythmics", a1, gh),
                                         ("library://album/2", "Greatest Hits", "Various Artists", a1, gh),
                                         ("library://album/3", "Led Zeppelin", "Led Zeppelin", a2, lz),
                                         ("library://album/4", "Led Zeppelin II", "Led Zeppelin", a2, lz)]:
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist, sources, album_id) VALUES (?, ?, ?, 'Files', ?)", (uri, name, artist, aid))
        conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type, path) VALUES (?, ?, 'album', 'filesystem_smb')", (ent, uri))
    conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type, path) VALUES (?, 'library://album/99', 'album', 'plex')", (lz,))
    out = library.repair_versions(conn)
    assert sorted((o["why"], o["uri"]) for o in out) == [("artist", "library://album/1"), ("artist", "library://album/2"),
                                                          ("gone", "library://album/99"), ("title", "library://album/4")]
    assert [r[0] for r in conn.execute("SELECT id FROM albums")] == [a2]  # Greatest Hits matched none of its copies
    assert [r[0] for r in conn.execute("SELECT ma_uri FROM library_items")] == ["library://album/3"]
    library.regroup(conn)
    keys = {r[0] for r in conn.execute("SELECT group_key FROM albums WHERE status = 'new'")}
    assert {"eurythmics|greatesthits", "various|greatesthits", "ledzeppelin|ledzeppelinii"} <= keys


def test_self_titled_albums_split_by_year(conn):
    from mneme import ingest
    assert library.group_key("Weezer", "Weezer", 2008) == "weezer|weezer@2008"
    assert library.group_key("Weezer (Red Album)", "Weezer", 2008) == "weezer|weezer@2008"
    assert library.group_key("Pinkerton", "Weezer", 1996) == "weezer|pinkerton"  # only self-titled albums
    assert ingest.same_year(1994, 1994, "Weezer", "Weezer") and not ingest.same_year(2008, 1994, "Weezer", "Weezer")
    assert ingest.same_year(2008, 1994, "Weezer", "Pinkerton")
    blue = conn.execute("INSERT INTO entities (kind, name, year) VALUES ('release_group', 'Weezer', 1994)").lastrowid
    band = conn.execute("INSERT INTO entities (kind, name) VALUES ('artist', 'Weezer')").lastrowid
    conn.execute("INSERT INTO relationships (source_id, type, target_id) VALUES (?, 'artist_of', ?)", (band, blue))
    a = conn.execute("INSERT INTO albums (group_key, name, artist, entity_id, status) "
                     "VALUES ('weezer|weezer', 'Weezer', 'Weezer', ?, 'researched')", (blue,)).lastrowid
    for n, (name, year) in enumerate([("Weezer", 1994), ("Weezer", 2001), ("Weezer (Red Album)", 2008)], 1):
        uri = f"library://album/{n}"
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist, year, sources, album_id) "
                     "VALUES (?, ?, 'Weezer', ?, 'Files', ?)", (uri, name, year, a))
        conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type, path) VALUES (?, ?, 'album', 'x')", (blue, uri))
    conn.execute("INSERT INTO album_aliases (group_key, album_id) VALUES ('weezer|weezer@2001', ?)", (a,))
    out = library.repair_versions(conn)
    assert conn.execute("SELECT COUNT(*) FROM album_aliases").fetchone()[0] == 0
    assert sorted(o["uri"] for o in out if o["why"] == "year") == ["library://album/2", "library://album/3"]
    library.regroup(conn)
    keys = {r[0] for r in conn.execute("SELECT group_key FROM albums")}
    assert {"weezer|weezer", "weezer|weezer@2001", "weezer|weezer@2008"} <= keys


def test_band_article_keeps_album_wikidata(conn):
    import asyncio
    from mneme import research
    album = conn.execute("INSERT INTO entities (kind, name, wikidata) VALUES ('release_group', 'Weezer', 'Q1')").lastrowid

    class WP:
        async def sections(self, title):
            return []
    rels = [{"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q2"}},
            {"type": "wikipedia", "url": {"resource": "https://en.wikipedia.org/wiki/Weezer"}}]
    asyncio.run(research.research_wikipedia(conn, album, rels, None, WP(), lead_only=True, label="Weezer"))
    assert conn.execute("SELECT wikidata FROM entities WHERE id = ?", (album,)).fetchone()[0] == "Q1"
