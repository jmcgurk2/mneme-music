import json
import time

from fastapi.testclient import TestClient

from mneme import auth, explorer, research
from mneme.config import Settings
from mneme.main import create_app
from test_phase1 import FULL, RELEASE


class FakeMA:
    def __init__(self):
        self.sent = []

    async def players(self):
        return [{"player_id": "living", "display_name": "Living room", "available": True,
                 "playback_state": "playing", "volume_level": 30,
                 "current_media": {"title": "Have a Cigar", "artist": "Pink Floyd"}},
                {"player_id": "hidden", "name": "Hidden", "hidden": True}]

    async def send(self, command, **args):
        self.sent.append((command, args))
        return None

    async def close(self):
        pass


def make_app(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    return app


def seed(conn):
    rg = research.ingest_release(conn, RELEASE)
    conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type, path) VALUES (?, 'library://album/803', 'album', 'filesystem_smb')", (rg,))
    conn.execute("INSERT INTO dossiers (entity_id, length, body, status) VALUES (?, 'full', ?, 'draft')", (rg, FULL))
    conn.execute("INSERT INTO dossiers (entity_id, length, body, status) VALUES (?, 'short', 'Short [E1].', 'draft')", (rg,))
    return rg


def test_album_model_groups_credits_and_tracks(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app):
        conn = app.state.maestro.conn
        rg = seed(conn)
        a = explorer.album(conn, rg)
        assert [t["title"] for t in a["tracks"]] == ["Shine On You Crazy Diamond (Parts I–V)", "Have a Cigar"]
        harper = next(c for c in a["credits"] if c["name"] == "Roy Harper")
        assert harper["roles"] == [{"label": "lead vocals", "on": ["Have a Cigar"]}] or harper["roles"][0]["label"] == "lead vocals"
        assert a["studios"] == ["Abbey Road Studios"]
        assert a["artists"][0]["name"] == "Pink Floyd"
        p = explorer.person(conn, harper["id"])
        assert p["albums"][0]["name"] == "Wish You Were Here" and p["albums"][0]["owned"]


def test_pages_require_sign_in_and_render(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        conn = app.state.maestro.conn
        rg = seed(conn)
        assert client.get(f"/album/{rg}").status_code == 401
        client.post("/api/auth/guest")
        home = client.get("/")
        assert home.status_code == 200 and "Wish You Were Here" in home.text and "Notes ready" in home.text
        page = client.get(f"/album/{rg}").text
        assert "AI-written" in page and "href='#src-1'" in page and "Roy Harper" in page and "Abbey Road Studios" in page
        assert 'id="src-toggle"' in page and '<section id="sources-box" hidden>' in page  # sources are behind a button
        harper = conn.execute("SELECT id FROM entities WHERE name = 'Roy Harper'").fetchone()[0]
        assert "Wish You Were Here" in client.get(f"/person/{harper}").text
        assert client.get("/static/app.css").status_code == 200
        assert client.get(f"/art/{rg}").status_code == 200  # placeholder when offline


def test_player_api_drives_music_assistant(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        state = app.state.maestro
        rg = seed(state.conn)
        state.ma = FakeMA()
        token = auth.bootstrap_owner(state.conn, "Alex")
        client.post("/api/auth/redeem", json={"token": token})
        players = client.get("/api/players").json()
        assert [p["name"] for p in players] == ["Living room"] and players[0]["title"] == "Have a Cigar"
        assert client.post("/api/play", json={"entity_id": rg, "player_id": "living"}).json() == {"ok": True}
        assert client.post("/api/player/living/volume", json={"level": 140}).json() == {"ok": True}
        assert client.post("/api/player/living/explode").status_code == 404
        sent = [x for x in state.ma.sent if x[0] != "player_queues/all"]  # reads aside
        assert sent[0] == ("player_queues/play_media", {"queue_id": "living", "media": "library://album/803", "option": "replace"})
        assert sent[1] == ("player_queues/autoplay", {"queue_id": "living", "autoplay_enabled": False})  # Mneme radio follows
        assert sent[2] == ("player_queues/repeat", {"queue_id": "living", "repeat_mode": "off"})  # plays through
        assert sent[3] == ("players/cmd/volume_set", {"player_id": "living", "volume_level": 100})
        assert state.conn.execute("SELECT COUNT(*) FROM play_history WHERE user_id IS NOT NULL").fetchone()[0] == 1


def test_render_notes_escapes_and_links():
    out = explorer.render_notes("## Story\n\nA *great* <script>x</script> album [E3].")
    assert "<h3>Story</h3>" in out and "<em>great</em>" in out and "&lt;script&gt;" in out
    assert "href='#src-3'" in out


def test_render_notes_handles_heading_without_blank_line():
    out = explorer.render_notes("## The story\n*Dark Side* began [E2][E5].\n\n## Recording\nAt Abbey Road [E9].")
    assert out.count("<h3>") == 2 and "<em>Dark Side</em>" in out and out.count("class='cite'") == 3


class RichMA(FakeMA):
    """A fake Music Assistant with album tracks, a queue and image proxy URLs."""

    async def players(self):
        return [{"player_id": "living", "display_name": "Living room", "available": True, "playback_state": "playing",
                 "volume_level": 30, "group_volume": 34, "supported_features": ["seek", "set_members", "volume_set"],
                 "can_group_with": ["kitchen"],
                 "group_members": ["living", "kitchen"], "elapsed_time": 10, "elapsed_time_last_updated": time.time() - 5,
                 "current_media": {"title": "Have a Cigar", "artist": "Pink Floyd", "album": "Wish You Were Here",
                                   "duration": 308, "image_url": "http://10.0.0.1:8095/imageproxy/abcdef0123456789abcd?size=512"}},
                {"player_id": "kitchen", "display_name": "Kitchen", "available": True, "synced_to": "living"}]

    async def send(self, command, **args):
        self.sent.append((command, args))
        if command == "music/albums/album_tracks":
            return [{"name": "Shine On You Crazy Diamond (Parts I-V)", "disc_number": 1, "track_number": 1, "uri": "library://track/1"},
                    {"name": "Have a Cigar", "disc_number": 1, "track_number": 2, "uri": "library://track/2"}]
        if command == "player_queues/get_active_queue":
            return {"current_item": {"media_item": {"name": "Have a Cigar", "disc_number": 1, "track_number": 2,
                                                    "artists": [{"name": "Pink Floyd"}],
                                                    "album": {"name": "Wish You Were Here", "uri": "spotify://album/x"}}}}
        return None


def test_track_play_seek_rooms_and_now_playing(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        state = app.state.maestro
        rg = seed(state.conn)
        state.ma = RichMA()
        client.post("/api/auth/redeem", json={"token": auth.bootstrap_owner(state.conn, "Alex")})
        living = next(p for p in client.get("/api/players").json() if p["id"] == "living")
        assert living["members"] == ["kitchen"] and living["can_seek"] and living["art"] == "/ma-image/abcdef0123456789abcd"
        assert living["elapsed"] > 10  # playing, so time has moved on since the last update
        cigar = next(t for t in explorer.album(state.conn, rg)["tracks"] if t["title"] == "Have a Cigar")
        assert client.post("/api/play", json={"entity_id": rg, "player_id": "living", "track_id": cigar["id"]}).json() == {"ok": True}
        play = [a for c, a in state.ma.sent if c == "player_queues/play_media"][-1]
        assert play["start_item"] == "library://track/2" and play["media"] == "library://album/803"
        assert living["group_volume"] == 34 and living["can_volume"]
        client.post("/api/player/living/group_volume", json={"level": 55})
        assert state.ma.sent[-1] == ("players/cmd/group_volume", {"player_id": "living", "volume_level": 55})
        client.post("/api/player/kitchen/volume", json={"level": -5})
        assert state.ma.sent[-1] == ("players/cmd/volume_set", {"player_id": "kitchen", "volume_level": 0})
        client.post("/api/player/living/seek", json={"position": 95})
        assert state.ma.sent[-1] == ("players/cmd/seek", {"player_id": "living", "position": 95})
        client.post("/api/player/living/rooms", json={"remove": ["kitchen"]})
        assert state.ma.sent[-1] == ("players/cmd/set_members", {"target_player": "living", "player_ids_to_add": None,
                                                                  "player_ids_to_remove": ["kitchen"]})
        now = client.get("/api/player/living/now").json()
        assert now["entity_id"] == rg and now["track"] == 2  # matched by title and artist
        assert client.post("/api/play", json={"entity_id": rg, "player_id": "living", "track_id": 999999}).status_code == 404
        assert client.get("/ma-image/not-hex").status_code == 404


def test_guests_cannot_regroup(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        state = app.state.maestro
        seed(state.conn)
        state.ma = RichMA()
        client.post("/api/auth/guest")
        assert client.post("/api/player/living/rooms", json={"add": ["kitchen"]}).status_code == 403


def test_search_finds_albums_people_and_passages(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        conn = app.state.maestro.conn
        rg = seed(conn)
        conn.execute("INSERT INTO search_text (title, body, entity_id, kind) VALUES ('Wish You Were Here', "
                     "'Roy Harper sang lead on Have a Cigar at Abbey Road [E2].', ?, 'dossier')", (rg,))
        r = explorer.search(conn, "harper")
        assert [p["name"] for p in r["people"]] == ["Roy Harper"]
        assert r["passages"] and "<mark>Harper</mark>" in r["passages"][0]["snippet"] and "[E2]" not in r["passages"][0]["snippet"]
        assert explorer.search(conn, "wish you")["albums"][0]["id"] == rg
        assert explorer.search(conn, '"); DROP TABLE x; --')["passages"] == []  # odd input is quoted, not run
        client.post("/api/auth/guest")
        page = client.get("/search", params={"q": "cigar"}).text
        assert "In the stories" in page and f"/album/{rg}" in page


def test_fts_query_quotes_words():
    assert explorer.fts_query("abbey ro") == '"abbey" "ro"*'
    assert explorer.fts_query("  ") == ""


def test_citation_takes_its_leading_space():
    out = explorer.render_notes("Sold 30 million copies [E3]. Then more [E1] [E2].")
    assert "copies<sup>" in out and "</sup>." in out and "more<sup>" in out
