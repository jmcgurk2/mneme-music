from fastapi.testclient import TestClient

from mneme import mapview
from mneme.config import Settings
from mneme.main import create_app
from test_explorer import seed


def ids(conn, *names):
    return [conn.execute("SELECT id FROM entities WHERE name = ?", (n,)).fetchone()[0] for n in names]


def test_atlas_folds_tracks_into_album_links(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app):
        conn = app.state.maestro.conn
        rg = seed(conn)
        harper, floyd = ids(conn, "Roy Harper", "Pink Floyd")
        atlas = mapview.Atlas.load(conn)
        assert atlas.nodes[rg]["kind"] == "album" and atlas.nodes[rg]["owned"]
        assert "Have a Cigar" in atlas.describe(harper, rg)  # credited on one track
        assert "artist" in atlas.link(floyd, rg).groups
        view = atlas.around(rg)
        names = {n["name"] for n in view["nodes"]}
        assert {"Wish You Were Here", "Roy Harper", "Pink Floyd"} <= names
        only_artist = atlas.around(rg, {"artist"})
        assert {n["name"] for n in only_artist["nodes"]} == {"Wish You Were Here", "Pink Floyd"}
        steps = atlas.path(harper, floyd)
        assert [s["to"]["name"] for s in steps] == ["Wish You Were Here", "Pink Floyd"]
        assert atlas.path(harper, harper) == [] and atlas.path(harper, 999999) is None
        assert atlas.find("harp")[0]["name"] == "Roy Harper" and atlas.find("h") == []
        conn.execute("INSERT INTO relationships (source_id, type, target_id, role) VALUES (?, 'performer', ?, 'Lead vocals,  guest')",
                     (harper, rg))
        assert {"lead vocals", "guest"} <= mapview.Atlas.load(conn).link(harper, rg).roles


def test_map_pages_and_api(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        conn = app.state.maestro.conn
        rg = seed(conn)
        harper, floyd = ids(conn, "Roy Harper", "Pink Floyd")
        assert client.get(f"/api/map/{rg}").status_code == 401
        client.post("/api/auth/guest")
        assert client.get("/map", follow_redirects=False).headers["location"] == f"/map/{rg}"
        page = client.get(f"/map/{rg}").text
        assert "Around" in page and "/static/map.js" in page and 'id="groupList"' in page
        focus = client.get(f"/api/map/{rg}/focus").json()
        keys = [g["key"] for g in focus["groups"]]
        assert keys[0] == "artist" and "performer" in keys  # fixed order, empty groups left out
        artist = focus["groups"][0]
        assert artist["items"][0]["name"] == "Pink Floyd" and artist["items"][0]["role"]
        harper_view = client.get(f"/api/map/{harper}/focus").json()
        assert harper_view["groups"][0]["items"][0]["id"] == rg  # a person's ring is their albums
        assert client.get("/api/map/999999/focus").status_code == 404
        data = client.get(f"/api/map/{rg}", params={"groups": "artist,bogus"}).json()
        assert {n["name"] for n in data["nodes"]} == {"Wish You Were Here", "Pink Floyd"}
        assert client.get("/api/map/path", params={"start": harper, "goal": floyd}).json()["steps"][0]["to"]["id"] == rg
        assert client.get("/api/map/find", params={"q": "floyd"}).json()[0]["id"] == floyd
        assert client.get("/api/map/999999").status_code == 404
        assert client.get("/map/999999").status_code == 404
        assert f'href="/map/{rg}"' in client.get(f"/album/{rg}").text


def test_menu_map_keeps_context(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        conn = app.state.maestro.conn
        rg = seed(conn)
        harper, = ids(conn, "Roy Harper")
        client.post("/api/auth/guest")
        assert f'href="/map/{rg}" id="nav-map" data-fixed="1"' in client.get(f"/album/{rg}").text
        assert f'href="/map/{harper}" id="nav-map" data-fixed="1"' in client.get(f"/person/{harper}").text
        assert 'href="/map" id="nav-map" data-fixed="0"' in client.get("/search").text  # filled in from what's playing
        assert 'id="np-map-link"' in client.get("/now").text


def test_universe_data_and_page(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        conn = app.state.maestro.conn
        rg = seed(conn)
        assert client.get("/api/universe").status_code == 401
        client.post("/api/auth/guest")
        page = client.get("/universe").text
        assert 'id="space"' in page and "/static/universe.js" in page and 'class="top"' not in page  # full screen: no header
        assert 'id="now-title"' in page  # the player bar stays
        data = client.get("/api/universe", params={"everyone": True}).json()
        kinds = {n["k"] for n in data["nodes"]}
        assert "album" in kinds and data["links"] and data["version"]
        harper = next(n for n in data["nodes"] if n["name"] == "Roy Harper")
        assert harper["g"] in ("performer", "writer") and harper["deg"] == 1
        assert not [n for n in client.get("/api/universe").json()["nodes"] if n["name"] == "Roy Harper"]  # one album only
        assert client.get(f"/art/{rg}/thumb").status_code in (200, 404)  # offline in tests: 404, no crash
        # each album carries its main artist and play count, so the tour can favour what's listened to
        conn.execute("INSERT INTO play_history (entity_id, player, source, title) VALUES (?, 'p1', 'ma', 'Song')", (rg,))
        album = next(n for n in client.get("/api/universe").json()["nodes"] if n["id"] == rg)
        assert album["plays"] == 1 and "artist" in album
        js = client.get("/static/vendor/3d-force-graph.min.js", headers={"Accept-Encoding": "gzip"})
        assert js.status_code == 200 and js.headers.get("content-encoding") == "gzip"
