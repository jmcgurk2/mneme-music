import base64

from fastapi.testclient import TestClient

from mneme import ask, auth, mapview
from mneme.config import Settings
from mneme.main import create_app
from test_explorer import RichMA, seed


class MA2(RichMA):
    async def send(self, command, **args):
        if command == "music/tracks/get":
            self.sent.append((command, args))
            return {"metadata": {"lrc_lyrics": "[00:01.00]Come in here\n[00:05.50]dear boy"}}
        if command == "music/albums/get":
            self.sent.append((command, args))
            return {"name": "Wish You Were Here", "year": 1975,
                    "provider_mappings": [{"provider_domain": "filesystem_smb"}]}
        if command == "music/albums/album_tracks" and args.get("item_id") == "900":
            self.sent.append((command, args))
            return [{"name": "x", "provider_mappings": [{"audio_format": {"content_type": "flac", "bit_depth": 24,
                                                                         "sample_rate": 96000}}]}]
        return await super().send(command, **args)


class FakeLLM:
    def __init__(self, reply):
        self.reply = reply

    async def chat(self, model, messages, **kw):
        self.prompt = messages[-1]["content"]
        return self.reply


def owner_client(app):
    client = TestClient(app)
    client.__enter__()
    state = app.state.maestro
    client.post("/api/auth/redeem", json={"token": auth.bootstrap_owner(state.conn, "Alex")})
    return client, state


def test_now_playing_has_track_credits_note_and_lyrics(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner_client(app)
    try:
        rg = seed(state.conn)
        state.ma = MA2()
        now = client.get("/api/player/living/now").json()
        assert now["entity_id"] == rg and now["credits"]["title"] == "Have a Cigar"
        assert "Roy Harper" in [p["name"] for p in now["credits"]["people"]]
        assert "<p>" in now["story"] and now["story_state"] is None and now["album_art"] == f"/art/{rg}"
        ly = client.get("/api/lyrics", params={"uri": "library://track/2"}).json()
        assert ly["lrc"].startswith("[00:01.00]")
        assert client.get("/api/lyrics", params={"uri": "nonsense"}).status_code == 400
        page = client.get("/now").text
        assert "nowapp" in page and 'id="tab-story" aria-selected="true"' in page  # the story leads, lyrics are a tab
    finally:
        client.__exit__(None, None, None)


def test_versions_prefer_and_play_a_chosen_copy(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner_client(app)
    try:
        rg = seed(state.conn)
        state.conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type, path) VALUES (?, 'library://album/900', 'album', 'filesystem_smb')", (rg,))
        state.ma = MA2()
        vs = client.get(f"/api/album/{rg}/versions").json()
        hi = next(v for v in vs if v["uri"] == "library://album/900")
        assert hi["format"] == "FLAC 24-bit/96 kHz" and hi["sources"] == ["Files"]
        assert "2 versions" in client.get(f"/album/{rg}").text
        assert client.post(f"/api/album/{rg}/versions/prefer", json={"uri": "library://album/900"}).json() == {"ok": True}
        client.post("/api/play", json={"entity_id": rg, "player_id": "living"})
        assert [a for c, a in state.ma.sent if c == "player_queues/play_media"][-1]["media"] == "library://album/900"
        client.post("/api/play", json={"entity_id": rg, "player_id": "living", "ma_uri": "library://album/803"})
        assert [a for c, a in state.ma.sent if c == "player_queues/play_media"][-1]["media"] == "library://album/803"
        assert client.post("/api/play", json={"entity_id": rg, "player_id": "living", "ma_uri": "spotify://album/zz"}).status_code == 404
        assert client.post(f"/api/album/{rg}/versions/prefer", json={"uri": "nope"}).status_code == 404
    finally:
        client.__exit__(None, None, None)


def test_related_albums_and_collaborators(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner_client(app)
    try:
        conn = state.conn
        rg = seed(conn)
        harper = conn.execute("SELECT id FROM entities WHERE name = 'Roy Harper'").fetchone()[0]
        floyd = conn.execute("SELECT id FROM entities WHERE name = 'Pink Floyd'").fetchone()[0]
        hq = conn.execute("INSERT INTO entities (kind, name, year) VALUES ('release_group', 'HQ', 1975)").lastrowid
        conn.execute("INSERT INTO relationships (source_id, type, target_id) VALUES (?, 'artist_of', ?)", (harper, hq))
        conn.execute("INSERT INTO relationships (source_id, type, target_id, role) VALUES (?, 'performer', ?, 'guitar')", (floyd, hq))
        atlas = mapview.Atlas.load(conn)
        rel = atlas.related_albums(rg)
        assert rel[0]["name"] == "HQ" and "Roy Harper" in rel[0]["why"] and rel[0]["owned"] is False
        assert [c["name"] for c in atlas.collaborators(harper)][0] == "Pink Floyd"
        page = client.get(f"/album/{rg}").text
        assert "Connected albums" in page and "HQ" in page
        assert "Often works with" in client.get(f"/person/{harper}").text
    finally:
        client.__exit__(None, None, None)


async def test_ask_cites_or_declines(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app):
        conn = app.state.maestro.conn
        rg = seed(conn)
        good = await ask.answer(conn, FakeLLM("Roy Harper sang lead on Have a Cigar [E2]."), "m", rg, "Who sang Have a Cigar?")
        assert good["ok"] and "<sup>" in good["html"]
        made_up = await ask.answer(conn, FakeLLM("It sold 99 million copies [E2]."), "m", rg, "How many sold?")
        assert not made_up["ok"]
        nothing = await ask.answer(conn, FakeLLM("NOT IN SOURCES"), "m", rg, "Favourite colour?")
        assert not nothing["ok"] and "couldn't find" in nothing["html"]
        fake_cite = await ask.answer(conn, FakeLLM("It was great [E999]."), "m", rg, "Was it good?")
        assert not fake_cite["ok"]


def test_grouped_citations_are_split():
    assert ask.split_citations("Dick Parry played sax [E22, E23].") == "Dick Parry played sax [E22][E23]."
    assert ask.split_citations("x [E4; 9] y [E5]") == "x [E4][E9] y [E5]"


def test_select_keeps_numbers_and_relevance():
    ev = "\n".join(f"E{i} (wikipedia): filler line {i}" for i in range(1, 40)) + "\nE40 (wikipedia): Dick Parry played saxophone"
    text, allowed = ask.select(ev, "who played sax", budget=400)
    assert "E40 (wikipedia): Dick Parry" in text and 40 in allowed and 1 in allowed


def test_app_manifest_and_icons(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        m = client.get("/manifest.webmanifest").json()
        assert m["display"] == "standalone" and m["icons"][0]["src"] == "/icon-192.png"
        png = client.get("/icon-180.png")
        assert png.headers["content-type"] == "image/png" and png.content[:8] == base64.b64decode("iVBORw0KGgo=")
        assert client.get("/icon-77.png").status_code == 404
        client.post("/api/auth/guest")
        assert 'rel="apple-touch-icon"' in client.get("/").text


class MA3(MA2):
    async def send(self, command, **args):
        if command == "providers":
            return [{"domain": "filesystem_smb", "instance_id": "fs--hd", "name": "Filesystem (remote share) [MusicHD]"},
                    {"domain": "filesystem_smb", "instance_id": "fs--mp3", "name": "Filesystem (remote share) [music]"}]
        if command == "music/albums/get":
            return {"name": "Wish You Were Here", "year": 1975, "provider_mappings": [
                {"provider_domain": "filesystem_smb", "provider_instance": "fs--hd", "in_library": True},
                {"provider_domain": "filesystem_smb", "provider_instance": "fs--mp3", "in_library": True},
                {"provider_domain": "spotify", "provider_instance": "spotify--x", "in_library": False}]}
        if command == "music/albums/album_tracks" and args.get("item_id") == "900":
            return [{"name": "x", "provider_mappings": [
                {"provider_instance": "fs--hd", "audio_format": {"content_type": "flac", "bit_depth": 24, "sample_rate": 96000}},
                {"provider_instance": "fs--mp3", "audio_format": {"content_type": "mp3", "bit_rate": 320, "sample_rate": 44100}},
                {"provider_instance": "spotify--x", "audio_format": {"content_type": "ogg", "bit_rate": 320}}]}]
        return await super().send(command, **args)


def test_versions_name_the_share_tag_the_quality_and_mark_streaming_matches(tmp_path):
    from mneme import library
    library.SHARES.clear()
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner_client(app)
    try:
        rg = seed(state.conn)
        state.conn.execute("INSERT INTO library_items (entity_id, ma_uri, media_type, path) VALUES (?, 'library://album/900', 'album', 'filesystem_smb')", (rg,))
        state.ma = MA3()
        hi = next(v for v in client.get(f"/api/album/{rg}/versions").json() if v["uri"] == "library://album/900")
        assert hi["have"] == [{"label": "MusicHD share", "quality": {"text": "FLAC 24/96", "hires": True}},
                              {"label": "Music share", "quality": {"text": "MP3 320", "hires": False}}]
        assert hi["streaming"] == ["Spotify"] and hi["sources"] == ["Music share", "MusicHD share"]
        page = client.get(f"/album/{rg}").text
        assert "a streaming match, not your files" in page and "qtag" in page
    finally:
        client.__exit__(None, None, None)
        library.SHARES.clear()


def test_quality_tags_name_the_codec_and_skip_impossible_bitrates():
    from mneme.library import quality
    assert quality({"content_type": "mp3", "bit_rate": 564})["text"] == "MP3"
    assert quality({"content_type": "m4a", "codec_type": "alac", "bit_depth": 16, "sample_rate": 44100})["text"] == "ALAC 16/44.1"
    assert quality({"content_type": "m4a", "codec_type": "aac", "bit_rate": 256})["text"] == "AAC 256"
    assert quality({"content_type": "flac", "bit_depth": 24, "sample_rate": 192000}) == {"text": "FLAC 24/192", "hires": True}


class LateLyricsMA(MA2):
    """Music Assistant answers "no lyrics" until it has looked them up in the background."""
    def __init__(self):
        super().__init__()
        self.asked = []

    async def send(self, command, **args):
        if command == "music/tracks/get":
            self.asked.append(args["item_id"])
            return {"metadata": {}} if self.asked.count(args["item_id"]) < 3 else {"metadata": {"lrc_lyrics": "[00:01.00]Late"}}
        if command == "player_queues/get_active_queue":
            q = await super().send(command, **args)
            return q | {"next_item": {"name": "Wish You Were Here", "media_item": {"uri": "library://track/77"}}}
        return await super().send(command, **args)


def test_lyrics_that_music_assistant_is_still_fetching(tmp_path, monkeypatch):
    from mneme import web
    monkeypatch.setattr(web, "LYRICS_RETRY", (0, 0, 0))
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner_client(app)
    try:
        seed(state.conn)
        state.ma = LateLyricsMA()
        assert client.get("/api/lyrics", params={"uri": "library://track/5"}).json()["lrc"] == "[00:01.00]Late"
        assert state.ma.asked == ["5", "5", "5"]
        # what's playing also asks about the next track, once, so its lyrics are ready when it starts
        client.get("/api/player/living/now"); client.get("/api/player/living/now")
        assert state.ma.asked.count("77") == 1
    finally:
        client.__exit__(None, None, None)
