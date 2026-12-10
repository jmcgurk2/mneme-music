from fastapi.testclient import TestClient

from mneme import auth, journey, recommend, taste
from mneme.config import Settings
from mneme.main import create_app
from mneme.mapview import Atlas
from test_explorer import RichMA, seed


def add_hq(conn):
    """A second owned album where Roy Harper is the artist and David Gilmour plays guitar."""
    ids = {n: conn.execute("SELECT id FROM entities WHERE name = ?", (n,)).fetchone()[0] for n in ("Roy Harper", "David Gilmour")}
    hq = conn.execute("INSERT INTO entities (kind, name, year) VALUES ('release_group', 'HQ', 1975)").lastrowid
    game = conn.execute("INSERT INTO entities (kind, name) VALUES ('recording', 'The Game')").lastrowid
    conn.execute("INSERT INTO relationships (source_id, type, target_id, role) VALUES (?, 'track_on', ?, '1-1')", (game, hq))
    conn.execute("INSERT INTO relationships (source_id, type, target_id) VALUES (?, 'artist_of', ?)", (ids["Roy Harper"], hq))
    conn.execute("INSERT INTO relationships (source_id, type, target_id, role) VALUES (?, 'performer', ?, 'lead vocals')", (ids["Roy Harper"], game))
    conn.execute("INSERT INTO relationships (source_id, type, target_id, role) VALUES (?, 'performer', ?, 'guitar')", (ids["David Gilmour"], game))
    conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type, path) VALUES (?, 'library://album/900', 'album', 'filesystem_smb')", (hq,))
    return hq, game


def owner(app):
    client = TestClient(app)
    client.__enter__()
    state = app.state.maestro
    client.post("/api/auth/redeem", json={"token": auth.bootstrap_owner(state.conn, "Alex")})
    return client, state, auth.get_user(state.conn, client.get("/api/me").json()["id"])


def test_plays_are_logged_once_and_credited(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state, alex = owner(app)
    try:
        conn = state.conn
        rg = seed(conn)
        item = {"uri": "library://track/2", "name": "Have a Cigar", "disc_number": 1, "track_number": 2,
                "artists": [{"name": "Pink Floyd"}], "album": {"name": "Wish You Were Here", "uri": "library://album/803"}}
        assert taste.log_track(conn, "living", "q1", item) and not taste.log_track(conn, "living", "q1", item)  # once
        assert taste.history(conn, alex)[0]["user_id"] is None  # started elsewhere: a household play
        auth.record_play(conn, alex, "library://album/803", "living", rg)  # Alex starts the album in Mneme
        taste.log_track(conn, "living", "q2", item)
        h = taste.history(conn, alex)
        assert h[0]["user_id"] == alex.id and h[0]["title"] == "Have a Cigar" and h[0]["entity_id"] == rg
        assert taste.played_albums(conn, alex)[rg] > 0
    finally:
        client.__exit__(None, None, None)


def test_prefs_journeys_and_recommendations(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state, alex = owner(app)
    try:
        conn = state.conn
        rg = seed(conn)
        hq, game = add_hq(conn)
        cigar = conn.execute("SELECT id FROM entities WHERE name = 'Have a Cigar'").fetchone()[0]

        g = journey.JourneyGraph.load(conn)
        steps = g.walk(cigar, seed=1)
        assert [s["title"] for s in steps][:2] == ["Have a Cigar", "The Game"]
        assert steps[1]["note"] == "Roy Harper sang lead vocals on “Have a Cigar”, and this one too."
        assert g.walk(cigar, never={hq}) == [g.step(cigar, None, None)]  # never-play: nowhere to go
        assert g.start_track(hq) == game
        assert journey.does("performer", "performer") == "plays on"
        assert journey.did("performer", "12 string guitar, acoustic guitar, pedal steel guitar") == "played 12 string guitar, acoustic guitar and more on"
        assert journey.did("engineer", "engineer") == "engineered" and journey.does("composer", None) == "wrote"

        # likes and never-play are exclusive, and drive recommendations
        assert client.post("/api/pref", json={"entity_id": hq, "kind": "never_play"}).json() == {"prefs": ["never_play"]}
        assert client.post("/api/pref", json={"entity_id": hq, "kind": "like"}).json() == {"prefs": ["like"]}
        assert client.post("/api/pref", json={"entity_id": hq, "kind": "like", "on": False}).json() == {"prefs": []}
        assert client.post("/api/pref", json={"entity_id": hq, "kind": "bogus"}).status_code == 400
        auth.record_play(conn, alex, "library://album/803", "living", rg)
        conn.execute("UPDATE play_history SET played_at = datetime('now', '-20 days')")  # played, but not lately
        atlas = Atlas.load(conn)
        recs = recommend.for_you(conn, atlas, alex)
        assert recs and recs[0]["id"] == hq and recs[0]["because"] == "Wish You Were Here"
        taste.set_pref(conn, alex, hq, "never_play", True)
        assert recommend.for_you(conn, atlas, alex) == []

        state.ma = RichMA()
        page = client.get(f"/journey/{cigar}").text
        assert "From “Have a Cigar”" in page and "Another route" in page
        assert client.get(f"/journey/album/{hq}", follow_redirects=False).headers["location"] == f"/journey/{game}"
        r = client.post("/api/journey/play", json={"tracks": [cigar], "player_id": "living"}).json()
        assert r == {"ok": True, "queued": 1, "of": 1, "then": "maestro_radio"}
        assert [x for x in state.ma.sent if x[0] == "player_queues/play_media"][-1] == ("player_queues/play_media", {"queue_id": "living", "media": ["library://track/2"], "option": "replace"})
        assert "Your music" in client.get("/me").text
        album = client.get(f"/album/{rg}").text
        assert 'data-pref="like"' in album and "Start a journey" in album
    finally:
        client.__exit__(None, None, None)

    with TestClient(app) as guest:
        guest.post("/api/auth/guest")
        assert guest.post("/api/pref", json={"entity_id": 1, "kind": "like"}).status_code == 403
        assert 'data-pref="like"' not in guest.get("/album/1").text


def test_song_writers_and_band_members_reach_every_album(tmp_path):
    from mneme import explorer, facets, mapview
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app):
        conn = app.state.maestro.conn
        rg = seed(conn)
        hq, game = add_hq(conn)
        # a song written by Roger Waters, recorded on WYWH and again (a cover) on HQ
        waters = conn.execute("SELECT id FROM entities WHERE name = 'Roger Waters'").fetchone()[0]
        work = conn.execute("SELECT r.target_id FROM relationships r WHERE r.type = 'composer' AND r.source_id = ?", (waters,)).fetchone()[0]
        conn.execute("INSERT INTO relationships (source_id, type, target_id) VALUES (?, 'performance_of', ?)", (game, work))
        atlas = mapview.Atlas.load(conn)
        assert atlas.link(waters, hq) and "music" in atlas.link(waters, hq).roles  # writer shows on both albums
        assert any(c["name"] == "Roger Waters" for c in explorer.album(conn, hq)["credits"])
        assert {a["name"] for a in explorer.person(conn, waters)["albums"]} >= {"Wish You Were Here", "HQ"}
        # band members, for the years they were in the band
        floyd = conn.execute("SELECT id FROM entities WHERE name = 'Pink Floyd'").fetchone()[0]
        conn.execute("UPDATE entities SET mbid = 'floyd-mbid' WHERE id = ?", (floyd,))
        n = facets.ingest_members(conn, floyd, {"relations": [
            {"type": "member of band", "direction": "backward", "artist": {"id": "syd", "name": "Syd Barrett"},
             "attributes": ["original", "guitar"], "begin": "1965", "end": "1968"},
            {"type": "member of band", "direction": "backward", "artist": {"id": "nick", "name": "Nick Mason"},
             "attributes": ["drums"], "begin": "1965", "end": None}]})
        assert n == 2
        names = {c["name"]: c for c in explorer.album(conn, rg)["credits"]}
        assert "Nick Mason" in names and "Syd Barrett" not in names  # Syd had left by 1975
        assert any(r["label"] == "Band member: drums" for r in names["Nick Mason"]["roles"])
