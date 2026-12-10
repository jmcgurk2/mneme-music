import time
import json

from fastapi.testclient import TestClient

from mneme import auth, db, journey, library, playback, setup
from mneme.config import Settings
from mneme.main import create_app
from test_explorer import RichMA, seed
from test_phase4 import add_hq


class QueueMA(RichMA):
    async def send(self, command, **args):
        if command == "music/albums/album_tracks" and args.get("item_id") == "900":
            self.sent.append((command, args))
            return [{"name": "The Game", "disc_number": 1, "track_number": 1, "uri": "library://track/9001"}]
        return await super().send(command, **args)


def owner(app):
    client = TestClient(app)
    client.__enter__()
    state = app.state.maestro
    client.post("/api/auth/redeem", json={"token": auth.bootstrap_owner(state.conn, "Alex")})
    return client, state


async def test_radio_tops_up_and_steps_aside(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app):
        state = app.state.maestro
        conn = state.conn
        rg = seed(conn)
        hq, game = add_hq(conn)
        ma = QueueMA()
        g = journey.JourneyGraph.load(conn)
        mode = await playback.set_plan(conn, ma, "living", None, ["library://album/803"])
        assert mode == "maestro_radio" and ma.sent[-2] == ("player_queues/autoplay", {"queue_id": "living", "autoplay_enabled": False})
        assert ma.sent[-1] == ("player_queues/repeat", {"queue_id": "living", "repeat_mode": "off"})  # plays through
        cigar = {"uri": "library://track/2", "name": "Have a Cigar", "disc_number": 1, "track_number": 2,
                 "album": {"uri": "library://album/803", "name": "Wish You Were Here"}, "artists": [{"name": "Pink Floyd"}]}
        queue = {"queue_id": "living", "current_index": 0, "items": 5, "current_item": {"media_item": cigar}}
        assert await playback.on_queue(conn, ma, g, queue) == 0  # plenty left
        queue["current_index"] = 4  # last track
        assert await playback.on_queue(conn, ma, g, queue) == 1
        assert ma.sent[-1] == ("player_queues/play_media", {"queue_id": "living", "media": ["library://track/9001"], "option": "add"})
        assert await playback.on_queue(conn, ma, g, queue) == 0  # once per position
        # someone starts something else on this speaker from the Music Assistant app: Mneme steps aside
        other = {"queue_id": "living", "current_index": 9, "items": 10,
                 "current_item": {"media_item": {"uri": "spotify://track/x", "album": {"uri": "spotify://album/y"}}}}
        assert await playback.on_queue(conn, ma, g, other) == 0
        assert conn.execute("SELECT COUNT(*) FROM queue_plans").fetchone()[0] == 0
        library.set_setting(conn, "after_album", "ma_autoplay")
        await playback.set_plan(conn, ma, "living", None, [])
        assert ma.sent[-2][1]["autoplay_enabled"] is True
        assert playback.radio_seed(conn, g, "album", hq) == game
        harper = conn.execute("SELECT id FROM entities WHERE name = 'Roy Harper'").fetchone()[0]
        assert playback.radio_seed(conn, g, "person", harper) in g.tracks


def test_radio_mixes_and_setup_pages(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False, ma_token="from-env"))
    client, state = owner(app)
    try:
        conn = state.conn
        rg = seed(conn)
        add_hq(conn)
        state.ma = QueueMA()
        r = client.post("/api/radio", json={"player_id": "living", "kind": "album", "entity_id": rg}).json()
        assert r["ok"] and r["then"] == "maestro_radio" and r["queued"] >= 1
        assert client.post("/api/radio", json={"player_id": "living", "kind": "album", "entity_id": 999999}).status_code == 404
        assert "Today's mixes" in client.get("/mixes").text

        page = client.get("/settings").text
        assert "Setup" in page and "Saved (from .env)" in page and "from-env" not in page  # keys never shown
        bad = client.post("/api/setup", json={"changes": {"ma_url": "http://not-a-websocket"}})
        assert bad.status_code == 400
        assert client.post("/api/setup", json={"changes": {"llm_key": "has space"}}).status_code == 400
        ok = client.post("/api/setup", json={"changes": {"llm_key": "sk-new", "contact": "me@example.org",
                                                         "timezone": "Europe/London", "llm_writer_model": "local-qwen3"}}).json()
        assert ok == {"ok": True, "changed": ["contact", "llm_key", "llm_writer_model", "timezone"]}
        s = state.settings
        assert s.llm_key == "sk-new" and s.timezone == "Europe/London" and s.user_agent == "Mneme/0.1 ( me@example.org )"
        assert state.llm().client is not None  # rebuilt for the new key
        audit = conn.execute("SELECT detail FROM audit WHERE action = 'setup.change'").fetchone()[0]
        assert "sk-new" not in audit
        assert "sk-new" not in client.get("/settings").text
        assert client.post("/api/setup/playback", json={"after_album": "stop"}).json() == {"ok": True}
        assert playback.after_album_mode(conn) == "stop"
        assert client.post("/api/setup/test", json={"what": "llm", "url": "ftp://x"}).json()["ok"] is False
    finally:
        client.__exit__(None, None, None)
    # saved values outlive a restart
    fresh = Settings(data_dir=tmp_path, workers_enabled=False)
    setup.apply(db.connect(fresh.db_path), fresh)
    assert fresh.timezone == "Europe/London"

    with TestClient(app) as guest:
        guest.post("/api/auth/guest")
        assert guest.post("/api/setup", json={"changes": {"timezone": "UTC"}}).status_code == 403


class TVSourceMA(RichMA):
    async def players(self):
        tv = {"player_id": "bedroom", "display_name": "Bedroom", "available": True, "playback_state": "playing",
              "active_source": "tv", "source_list": [{"id": "tv", "name": "tv"}, {"id": "line_in", "name": "Line-in"}],
              "current_media": {"title": "TV Audio"}}
        own = {"player_id": "office", "display_name": "Office", "available": True, "playback_state": "playing",
               "active_source": "office"}
        grouped = {"player_id": "den", "display_name": "Den", "available": True, "playback_state": "paused",
                   "active_source": "living"}  # following another Mneme speaker is not an outside source
        return (await super().players()) + [tv, own, grouped]


def test_players_mark_outside_sources(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner(app)
    state.ma = TVSourceMA()
    by_id = {p["id"]: p for p in client.get("/api/players").json()}
    assert by_id["bedroom"]["source"] == "TV" and by_id["bedroom"]["state"] == "playing"
    assert by_id["office"]["source"] is None and by_id["den"]["source"] is None and by_id["living"]["source"] is None
    client.__exit__(None, None, None)


class FlowModeMA(RichMA):
    """A speaker in flow mode: its own position counts from when the stream began."""
    async def players(self):
        return [{"player_id": "fosi", "display_name": "Fosi", "available": True, "playback_state": "playing",
                 "active_source": "fosi", "elapsed_time": 3635.0, "elapsed_time_last_updated": time.time(),
                 "current_media": {"title": "You Are the Everything", "duration": 224}}]

    async def send(self, command, **args):
        if command == "player_queues/all":
            return [{"queue_id": "fosi", "state": "playing", "elapsed_time": 74.0, "elapsed_time_last_updated": time.time(),
                     "current_item": {"duration": 224}}]
        return await super().send(command, **args)


def test_position_comes_from_the_queue_in_flow_mode(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner(app)
    state.ma = FlowModeMA()
    p = client.get("/api/players").json()[0]
    assert 73 <= p["elapsed"] <= 76 and p["duration"] == 224
    client.__exit__(None, None, None)
