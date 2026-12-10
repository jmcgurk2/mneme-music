from mneme import airplay, cast
from mneme.config import Settings
from mneme.main import create_app
from test_playback import owner

OFFICE = {"player_id": "ap0a0000000001", "name": "Apple TV - office", "provider": "airplay",
          "device_info": {"model": "Apple TV 4K Gen3", "manufacturer": "Apple", "mac_address": "0A:00:00:00:00:01",
                          "ip_address": "192.168.1.50"}}
HOMEPOD = {"player_id": "ap0a0000000002", "name": "Office - HomePod", "provider": "airplay",
           "device_info": {"model": "HomePod", "manufacturer": "Apple", "ip_address": "192.168.1.51"}}


class FakeMA:
    async def players(self):
        return [OFFICE, HOMEPOD]

    async def close(self):
        pass


def test_apple_tvs_come_from_music_assistant():
    tvs = airplay.from_music_assistant([OFFICE, HOMEPOD, {"name": "no info"}])
    assert tvs == [{"ip": "192.168.1.50", "name": "Apple TV - office", "model": "Apple TV 4K Gen3",
                    "kind": "airplay", "device_id": "0A:00:00:00:00:01"}]


def test_stream_is_silent_video_without_a_pointer(tmp_path):
    args = airplay.ffmpeg_args(99, tmp_path)
    assert "-draw_mouse" in args and args[args.index("-draw_mouse") + 1] == "0"
    assert "anullsrc=r=44100:cl=stereo" in args and str(tmp_path / "index.m3u8") == args[-1]


def test_only_stream_files_of_a_live_tv_are_served(tmp_path, monkeypatch):
    monkeypatch.setattr(airplay, "STREAM_ROOT", tmp_path)
    streams = airplay.Streams()
    streams.live["192.168.1.50"] = airplay.Stream("192.168.1.50", 99)
    (tmp_path / "192-168-1-50").mkdir()
    (tmp_path / "192-168-1-50" / "index.m3u8").write_text("#EXTM3U")
    assert streams.file("192-168-1-50", "index.m3u8") is not None
    assert streams.file("192-168-1-50", "index3.ts") is None          # not written yet
    assert streams.file("192-168-1-50", "../mneme.sqlite") is None
    assert streams.file("10-11-11-188", "index.m3u8") is None         # not showing


def test_pairing_and_showing_on_an_apple_tv(tmp_path, monkeypatch):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner(app)
    state.ma = FakeMA()

    async def no_cast_devices(nets, timeout=0.7):
        return []
    monkeypatch.setattr(cast, "scan", no_cast_devices)
    d = client.post("/api/tvs/scan", json={"networks": "192.168.1.0/24"}).json()
    assert [t["name"] for t in d["found"]] == ["Apple TV - office"]   # the HomePod isn't a screen
    assert client.get("/api/tvs").json()["tvs"][0]["paired"] is False

    # not paired yet: Show says so instead of trying
    d = client.post("/api/cast", json={"ip": "192.168.1.50", "player_id": "p1"}).json()
    assert not d["ok"] and "Pair" in d["detail"]

    class FakePairings:
        async def begin(self, tv):
            assert tv["ip"] == "192.168.1.50"

        async def finish(self, ip, pin):
            assert pin == "6403"
            return "secret-pairing-key"
    state.pairings = FakePairings()
    assert client.post("/api/tvs/pair", json={"ip": "192.168.1.50"}).json()["ok"]
    assert not client.post("/api/tvs/pair/finish", json={"ip": "192.168.1.50", "pin": "64"}).json()["ok"]
    assert client.post("/api/tvs/pair/finish", json={"ip": "192.168.1.50", "pin": "6403"}).json()["ok"]
    assert client.get("/api/tvs").json()["tvs"][0]["paired"] is True
    assert "secret-pairing-key" not in client.get("/api/tvs").text

    shown = []

    async def fake_show(tv, credentials, page, stream):
        shown.append((tv["ip"], credentials, page, stream))
    monkeypatch.setattr(state.airplay, "show", fake_show)
    d = client.post("/api/cast", json={"ip": "192.168.1.50", "player_id": "p1", "show": "lyrics"}).json()
    assert d["ok"], d
    ip, credentials, page, stream = shown[0]
    key = cast.display_key(state.conn)
    assert credentials == "secret-pairing-key"
    assert page.startswith("http://127.0.0.1:8770/tv?") and "tv=192.168.1.50" in page and "show=lyrics" in page
    assert stream.endswith(f"/airplay/{key}/192-168-1-50/index.m3u8")
    assert client.get("/airplay/wrong/192-168-1-50/index.m3u8").status_code == 403

    # the page Mneme draws names its TV; anyone else naming one is ignored
    cast.set_view(state.conn, "192.168.1.50", player="p1", show="map")
    assert client.get(f"/api/tv/now?key={key}&player=p1&tv=192.168.1.50").json()["show"] == "cycle"

    # removing the TV forgets its pairing key
    client.post("/api/tvs/remove", json={"ip": "192.168.1.50"})
    assert airplay.key_for(state.conn, "192.168.1.50") is None
    client.__exit__(None, None, None)
