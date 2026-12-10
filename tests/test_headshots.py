import json

import pytest
from fastapi.testclient import TestClient

from mneme import db, explorer, headshots
from mneme.config import Settings
from mneme.main import create_app
from test_explorer import seed

HARPER = "1e7a7bb5-0d3f-4c5c-9a6e-3c1a2b7f0001"
NOBODY = "1e7a7bb5-0d3f-4c5c-9a6e-3c1a2b7f0002"


class FakeResp:
    status_code = 200
    headers = {"content-type": "image/jpeg"}
    content = b"\xff\xd8jpeg"


class FakeHTTP:
    async def get(self, url, **kw):
        assert url == "https://upload.example/thumb.jpg"
        return FakeResp()


class FakeWikidata:
    def __init__(self):
        self.client = FakeHTTP()
        self.queries = []

    async def sparql(self, query):
        self.queries.append(query)
        return [{"mbid": HARPER, "item": "http://www.wikidata.org/entity/Q123",
                 "image": "http://commons.wikimedia.org/wiki/Special:FilePath/Roy%20Harper%201974.jpg"}]

    async def commons_file(self, filename, width=240):
        assert filename == "Roy Harper 1974.jpg"
        return {"thumb": "https://upload.example/thumb.jpg", "page": "https://commons.wikimedia.org/wiki/File:x",
                "author": "A. Photographer", "licence": "CC BY-SA 4.0", "licence_url": "https://cc.example/by-sa/4.0"}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    db.migrate(c)
    yield c
    c.close()


def test_query_only_uses_real_mbids():
    q = headshots.query_for([HARPER, 'x" } DROP'])
    assert HARPER in q and "DROP" not in q


async def test_link_and_fetch(conn, tmp_path):
    a = conn.execute("INSERT INTO entities (kind, name, mbid) VALUES ('person', 'Roy Harper', ?)", (HARPER,)).lastrowid
    b = conn.execute("INSERT INTO entities (kind, name, mbid) VALUES ('person', 'Nobody', ?)", (NOBODY,)).lastrowid
    wd = FakeWikidata()
    assert await headshots.link_people(conn, wd) == 1
    assert conn.execute("SELECT wikidata FROM entities WHERE id = ?", (a,)).fetchone()[0] == "Q123"
    assert await headshots.link_people(conn, wd) == 0 and len(wd.queries) == 1  # each person is looked up once
    assert await headshots.fetch_missing(conn, wd, tmp_path / "faces") == 1
    assert (tmp_path / "faces" / f"{a}.jpg").read_bytes() == b"\xff\xd8jpeg"
    extra = conn.execute("SELECT extra FROM entities WHERE id = ?", (a,)).fetchone()[0]
    assert headshots.face_url(extra, a) == f"/face/{a}"
    assert headshots.credit(conn, a)["licence"] == "CC BY-SA 4.0"
    assert headshots.face_url(conn.execute("SELECT extra FROM entities WHERE id = ?", (b,)).fetchone()[0], b) is None


def test_pages_show_photo_or_initials(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        conn = app.state.maestro.conn
        rg = seed(conn)
        harper = conn.execute("SELECT id FROM entities WHERE name = 'Roy Harper'").fetchone()[0]
        (tmp_path / "faces").mkdir()
        (tmp_path / "faces" / f"{harper}.jpg").write_bytes(b"\xff\xd8jpeg")
        conn.execute("UPDATE entities SET extra = ? WHERE id = ?", (json.dumps({
            "face_file": "x.jpg", "face_credit": {"author": "A. Photographer", "licence": "CC BY-SA 4.0",
                                                  "licence_url": None, "page": "https://commons.example/x"}}), harper))
        client.post("/api/auth/guest")
        album = client.get(f"/album/{rg}").text
        assert f'src="/face/{harper}"' in album
        assert '<span class="face' in album  # people without photos keep their initials
        person = client.get(f"/person/{harper}").text
        assert "Photo: A. Photographer" in person and "CC BY-SA 4.0" in person
        assert client.get(f"/face/{harper}").content == b"\xff\xd8jpeg"
        assert client.get("/face/99999").status_code == 404
        assert explorer.search(conn, "harper")["people"][0]["face"] == f"/face/{harper}"


async def test_member_roles_from_wikidata(conn):
    from mneme import facets, research
    band = research.upsert_entity(conn, "artist", "Son Volt", "2e7a7bb5-0d3f-4c5c-9a6e-3c1a2b7f0009")
    jay = research.upsert_entity(conn, "person", "Jay Farrar", HARPER)
    research.add_rel(conn, jay, "member_of", band, None, None)

    class WD:
        async def sparql(self, q):
            assert HARPER in q
            return [{"mbid": HARPER, "instLabel": "guitar", "singer": "http://www.wikidata.org/entity/Q488205"},
                    {"mbid": HARPER, "instLabel": "harmonica", "singer": "http://www.wikidata.org/entity/Q488205"}]
    assert await facets.member_roles_from_wikidata(conn, WD()) == 1
    assert conn.execute("SELECT role FROM relationships WHERE type = 'member_of'").fetchone()[0] == "vocals, guitar, harmonica"
    assert await facets.member_roles_from_wikidata(conn, WD()) == 0  # asked once


async def test_member_roles_skip_a_link_that_already_has_that_role(conn):
    """A member listed twice for one band (no role, and already 'vocals, guitar') must not crash the fill."""
    from mneme import facets, research
    band = research.upsert_entity(conn, "artist", "Son Volt", "2e7a7bb5-0d3f-4c5c-9a6e-3c1a2b7f0009")
    jay = research.upsert_entity(conn, "person", "Jay Farrar", HARPER)
    research.add_rel(conn, jay, "member_of", band, "vocals, guitar", None)
    research.add_rel(conn, jay, "member_of", band, None, None)

    class WD:
        async def sparql(self, q):
            return [{"mbid": HARPER, "instLabel": "guitar", "singer": "http://www.wikidata.org/entity/Q488205"}]
    assert await facets.member_roles_from_wikidata(conn, WD()) == 1
    assert [r[0] for r in conn.execute("SELECT role FROM relationships WHERE type = 'member_of'")] == ["vocals, guitar"]
