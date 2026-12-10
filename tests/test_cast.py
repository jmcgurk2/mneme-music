import pytest
from fastapi.testclient import TestClient

from mneme import auth, cast
from mneme.config import Settings
from mneme.main import create_app
from test_playback import owner


def test_networks_and_addresses():
    assert [str(n) for n in cast.networks("192.168.1.0/24; 192.168.20.7/24")] == ["192.168.1.0/24", "192.168.20.0/24"]
    with pytest.raises(ValueError):
        cast.networks("10.0.0.0/16")  # too many addresses
    with pytest.raises(ValueError):
        cast.networks("kitchen")
    assert cast.address(" 192.168.1.52 ") == "192.168.1.52"
    for bad in ("127.0.0.1", "0.0.0.0", "nope", "224.0.0.1"):
        with pytest.raises(ValueError):
            cast.address(bad)


def test_tv_url_and_key(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        c = app.state.maestro.conn
        assert not cast.key_ok(c, "anything")
        key = cast.display_key(c)
        assert cast.display_key(c) == key and cast.key_ok(c, key) and not cast.key_ok(c, key + "x")
        url = cast.tv_url("http://192.168.1.10/", key, "media_player.office", "lyrics")
        assert url.startswith("http://192.168.1.10/tv?key=") and "player=media_player.office" in url and url.endswith("show=lyrics")
        # the TV page needs the key; with it, no sign-in
        assert client.get("/tv?key=wrong").status_code == 403
        assert client.get("/api/tv/now?key=wrong&player=x").status_code == 403
        page = client.get(f"/tv?key={key}&player=p1")
        assert page.status_code == 200 and 'data-player="p1"' in page.text
        cast.display_key(c, reset=True)
        assert client.get(f"/tv?key={key}").status_code == 403


def test_tv_management_and_cast(tmp_path, monkeypatch):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner(app)
    found = [{"ip": "192.168.1.52", "name": "Bedroom TV", "model": "Google TV"}]

    async def fake_scan(nets, timeout=0.7):
        assert [str(n) for n in nets] == ["192.168.1.0/24"]
        return found
    shown = []

    async def fake_show(ip, url):
        shown.append((ip, url))
        return "Bedroom TV"
    monkeypatch.setattr(cast, "scan", fake_scan)
    monkeypatch.setattr(cast, "show", fake_show)
    assert client.post("/api/tvs/scan", json={"networks": "10.0.0.0/8"}).status_code == 400
    d = client.post("/api/tvs/scan", json={"networks": "192.168.1.0/24"}).json()
    assert d["tvs"] == found
    assert client.get("/api/tvs").json()["networks"] == "192.168.1.0/24"
    assert client.post("/api/cast", json={"ip": "10.9.9.9", "player_id": "p1"}).status_code == 404
    d = client.post("/api/cast", json={"ip": "192.168.1.52", "player_id": "p1", "show": "story"}).json()
    assert d["ok"] and "Bedroom TV" in d["detail"]
    ip, url = shown[0]
    assert ip == "192.168.1.52" and cast.key_ok(state.conn, url.split("key=")[1].split("&")[0])
    assert client.post("/api/tvs/remove", json={"ip": "192.168.1.52"}).json()["tvs"] == []
    # guests can't cast
    guest = TestClient(app)
    guest.post("/api/auth/guest")
    assert guest.get("/api/tvs").status_code in (401, 403)
    client.__exit__(None, None, None)


async def test_describe_skips_speakers():
    import httpx

    def handler(request):
        if request.url.host == "10.0.0.2":
            return httpx.Response(200, json={"name": "Kitchen speaker", "device_info": {"capabilities": {"multizone_supported": True}}})
        return httpx.Response(200, json={"name": "Den TV"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await cast.describe("10.0.0.1", client))["name"] == "Den TV"
        assert await cast.describe("10.0.0.2", client) is None


def test_tv_view_switches_without_recasting(tmp_path, monkeypatch):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner(app)

    async def fake_show(ip, url):
        return "TV"
    monkeypatch.setattr(cast, "show", fake_show)
    from test_explorer import RichMA
    state.ma = RichMA()
    c = state.conn
    cast.save_tvs(c, [{"ip": "testclient", "name": "Den TV", "model": ""}])
    assert client.post("/api/cast", json={"ip": "testclient", "player_id": "p1", "show": "story"}).json()["ok"]
    assert client.get("/api/tvs").json()["tvs"][0]["show"] == "story"
    assert client.post("/api/tvs/view", json={"ip": "testclient", "show": "lyrics"}).json()["show"] == "lyrics"
    assert client.post("/api/tvs/view", json={"ip": "testclient", "show": "karaoke"}).status_code == 400
    for v in ("cycle", "notes", "map"):
        assert client.post("/api/tvs/view", json={"ip": "testclient", "show": v}).json()["show"] == v
    client.post("/api/tvs/view", json={"ip": "testclient", "show": "lyrics"})
    assert client.get("/api/tvs").json()["tvs"][0]["show"] == "lyrics"
    # the TV (here the test client's address) picks up the switch on its next look
    d = client.get(f"/api/tv/now?key={cast.display_key(c)}&player=p1").json()
    assert d["show"] == "lyrics"
    client.__exit__(None, None, None)


def test_universe_on_a_tv(tmp_path, monkeypatch):
    """The TV's read-only key opens the Universe (presenting, no controls); without it the Universe needs a sign-in."""
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        c = app.state.maestro.conn
        key = cast.display_key(c)
        assert client.get("/api/universe").status_code == 401
        assert client.get("/api/universe?key=wrong").status_code == 403
        assert client.get("/universe?key=wrong").status_code == 403
        assert client.get(f"/api/universe?key={key}").status_code == 200
        page = client.get(f"/universe?key={key}&player=p1")
        assert page.status_code == 200 and 'class="uni ontv"' in page.text and 'data-player="p1"' in page.text
        assert 'id="ushow"' not in page.text  # no controls on a TV
        # the key still can't do anything else
        assert client.get(f"/api/tvs?key={key}").status_code == 401
    client2, state = owner(app)

    async def fake_show(ip, url):
        return "TV"
    monkeypatch.setattr(cast, "show", fake_show)
    cast.save_tvs(state.conn, [{"ip": "testclient", "name": "Den TV", "model": ""}])
    assert client2.post("/api/cast", json={"ip": "testclient", "player_id": "p1", "show": "universe"}).json()["ok"]
    assert client2.post("/api/tvs/view", json={"ip": "testclient", "show": "universe"}).json()["show"] == "universe"
    signed_in = client2.get("/universe")
    assert signed_in.status_code == 200 and 'id="ushow"' in signed_in.text
    client2.__exit__(None, None, None)


def test_tv_that_cant_draw_the_universe(tmp_path, monkeypatch):
    """A TV whose browser can't run the 3D code reports it; Mneme then shows the usual views there and says so."""
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    client, state = owner(app)

    async def fake_show(ip, url):
        return "TV"
    monkeypatch.setattr(cast, "show", fake_show)
    c = state.conn
    cast.save_tvs(c, [{"ip": "testclient", "name": "Den TV", "model": ""}])
    client.post("/api/cast", json={"ip": "testclient", "player_id": "p1", "show": "universe"})
    key = cast.display_key(c)
    assert client.post("/api/tv/report?key=wrong", json={"msg": "x", "failed": True}).status_code == 403
    assert client.post(f"/api/tv/report?key={key}", json={"msg": "SyntaxError"}).json()["ok"]
    assert cast.view(c, "testclient")["show"] == "universe"  # an error alone changes nothing
    assert cast.view(c, "testclient")["problems"][-1].endswith("SyntaxError")  # kept across restarts
    assert "browser" in cast.view(c, "testclient")
    client.post(f"/api/tv/report?key={key}", json={"msg": "didn't start", "failed": True})
    assert cast.view(c, "testclient")["show"] == "cycle"
    tv = client.get("/api/tvs").json()["tvs"][0]
    assert tv["universe"] is False and tv["show"] == "cycle"
    assert client.post("/api/tvs/view", json={"ip": "testclient", "show": "universe"}).status_code == 400
    client.post("/api/cast", json={"ip": "testclient", "player_id": "p1", "show": "universe"})
    assert cast.view(c, "testclient")["show"] == "cycle"
    client.__exit__(None, None, None)
