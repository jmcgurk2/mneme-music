import copy

from fastapi.testclient import TestClient

from mneme import explorer, facets, library
from mneme.config import Settings
from mneme.main import create_app
from test_explorer import seed
from test_phase1 import RELEASE

EMI = "11111111-1111-1111-1111-111111111111"
BRITANNIA = "22222222-2222-2222-2222-222222222222"


def release_with_facets():
    rel = copy.deepcopy(RELEASE)
    rel["label-info"] = [{"catalog-number": "SHVL 814", "label": {"id": EMI, "name": "Harvest"}},
                         {"catalog-number": None, "label": {"id": "x", "name": "[no label]"}}]
    track = rel["media"][0]["tracks"][0]
    track["recording"].setdefault("relations", []).append(
        {"type": "mixed at", "place": {"id": BRITANNIA, "name": "Britannia Row Studios"}})
    return rel


def test_facets_pages_filters_and_songs(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        conn = app.state.maestro.conn
        rg = seed(conn)
        out = facets.ingest_labels_and_places(conn, rg, release_with_facets(), None)
        assert out == {"labels": 1, "places": 1}  # "[no label]" is skipped
        from mneme import research
        room = research.upsert_entity(conn, "studio", "Britannia Row Studios: Studio 2", "33333333-3333-3333-3333-333333333333")
        research.add_rel(conn, rg, "recorded_at", room, None, None)
        assert facets.ingest_genres(conn, rg, [{"id": "g1", "name": "progressive rock", "count": 9},
                                              {"id": "g2", "name": "art rock", "count": 3},
                                              {"id": "g3", "name": "nothing", "count": 0}]) == 2
        conn.execute("INSERT INTO library_albums (ma_uri, name, artist, year, sources) VALUES "
                     "('library://album/803', 'Wish You Were Here', 'Pink Floyd', 1975, 'Files')")
        library.regroup(conn)
        label = conn.execute("SELECT id FROM entities WHERE kind = 'label'").fetchone()[0]
        genre = conn.execute("SELECT id FROM entities WHERE name = 'progressive rock'").fetchone()[0]
        studio = conn.execute("SELECT id FROM entities WHERE name = 'Britannia Row Studios'").fetchone()[0]

        f = explorer.facet(conn, label)
        assert f["albums"][0]["name"] == "Wish You Were Here" and f["albums"][0]["detail"] == "SHVL 814"
        assert explorer.facet(conn, genre)["related"][0]["name"] == "art rock"
        assert explorer.facet(conn, studio)["albums"][0]["detail"] == "mixed"
        assert explorer.era(conn, 1970)["albums"][0]["name"] == "Wish You Were Here"
        a = explorer.album(conn, rg)
        assert a["labels"][0]["catalog"] == ["SHVL 814"] and a["genres"][0]["name"] == "progressive rock"
        brit = next(pl for pl in a["places"] if pl["name"] == "Britannia Row Studios")
        assert brit["rooms"] == ["Studio 2"] and brit["id"] == studio and set(brit["how"]) == {"mixed", "recorded"}
        assert any(t["work_id"] for t in a["tracks"])
        work = next(t["work_id"] for t in a["tracks"] if t["work_id"])
        sg = explorer.song(conn, work)
        assert sg["versions"][0]["album"]["id"] == rg and sg["writers"]
        assert explorer.search(conn, "harvest")["things"][0]["href"] == f"/label/{label}"

        assert library.browse(conn, genre=genre)["total"] == 1 and library.browse(conn, genre=studio)["total"] == 0
        assert library.browse(conn, decade=1970)["total"] == 1 and library.browse(conn, decade=1980)["total"] == 0
        assert library.browse(conn, label=label)["total"] == 1
        assert library.facet_options(conn)["decades"] == [{"decade": 1970, "n": 1}]

        client.post("/api/auth/guest")
        page = client.get(f"/album/{rg}").text
        assert f'href="/label/{label}"' in page and "SHVL 814" in page and f'href="/genre/{genre}"' in page
        assert f'href="/studio/{studio}"' in page and 'href="/era/1970"' in page and 'class="songlink"' in page
        assert "Harvest" in client.get(f"/label/{label}").text
        assert client.get(f"/genre/{label}").status_code == 404  # a label isn't a genre
        assert "Britannia Row Studios" in client.get(f"/studio/{studio}").text
        assert "The 1970s" in client.get("/era/1970").text and client.get("/era/1975").status_code == 404
        assert "Wish You Were Here" in client.get(f"/song/{work}").text
        home = client.get("/", params={"genre": genre, "decade": 1970}).text
        assert "progressive rock ✕" in home and "1970s ✕" in home and "Wish You Were Here" in home


def test_backfill_reads_stored_release(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app):
        conn = app.state.maestro.conn
        rg = seed(conn)
        conn.execute("UPDATE entities SET extra = json_remove(extra, '$.facets') WHERE id = ?", (rg,))
        conn.execute("UPDATE sources SET content = ? WHERE kind = 'musicbrainz'",
                     (__import__("json").dumps(release_with_facets()),))
        assert facets.backfill(conn)["labels"] == 1
        assert facets.backfill(conn)["albums"] == 0  # done once


def test_personnel_lists_set_the_lineup(tmp_path):
    from mneme import research
    sections = [{"heading": "Lead", "text": "Trace is the debut album by Son Volt."},
                {"heading": "Personnel", "text": ""},
                {"heading": "Son Volt", "text": "Jay Farrar – vocals, guitar, harmonica\nJim Boquist – bass, backing vocals\nMike Heidorn – drums"},
                {"heading": "Additional musicians", "text": "Dan Newton – accordion (on track 4)"},
                {"heading": "Technical", "text": "Brian Paulson – producer, engineer\nRoger Seibel – mastering"},
                {"heading": "Charts", "text": "Billboard 200 – 166"}]
    rows = facets.parse_personnel(sections)
    assert ("Jay Farrar", "performer", "vocals, guitar, harmonica") in rows
    assert ("Dan Newton", "performer", "accordion") in rows
    assert ("Roger Seibel", "mastering", "mastering") in rows and ("Brian Paulson", "producer", "producer, engineer") in rows
    assert not any(n == "Billboard 200" for n, _, _ in rows)  # charts aren't people
    odd = facets.parse_personnel([{"heading": "Personnel", "text": "Stereo remix – Wyn Davis and Steve Ornest\n"
        "James Guthrie, Joel Plante – 2011 remastering\nSchnee Studios – recording\nBranford Marsalis – tenor saxophone (3, 4\n"
        "Drums – Beat Ash"}])
    names = {n for n, _, _ in odd}
    assert names == {"Wyn Davis", "Steve Ornest", "James Guthrie", "Joel Plante", "Branford Marsalis", "Beat Ash"}
    assert ("Branford Marsalis", "performer", "tenor saxophone") in odd and ("Beat Ash", "performer", "drums") in odd
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app):
        conn = app.state.maestro.conn
        band = research.upsert_entity(conn, "artist", "Son Volt", "sv")
        album = research.upsert_entity(conn, "release_group", "Trace", "tr", 1995)
        research.add_rel(conn, band, "artist_of", album, None, None)
        for who in ("Jay Farrar", "Jim Boquist", "Brad Rice"):  # Brad joined later; MusicBrainz has no dates
            research.add_rel(conn, research.upsert_entity(conn, "person", who, who.lower().replace(" ", "")), "member_of", band, None, None)
        before = {c["name"] for c in explorer.album(conn, album)["credits"]}
        assert "Brad Rice" in before  # without a lineup, every member shows
        assert facets.ingest_personnel(conn, album, sections, None) == 6
        after = {c["name"]: c for c in explorer.album(conn, album)["credits"]}
        assert "Brad Rice" not in after and "Jay Farrar" in after
        assert any("vocals, guitar, harmonica" in r["label"] for r in after["Jay Farrar"]["roles"])


def test_pseudonyms_and_nicknames_in_personnel_lists(tmp_path):
    import json
    from mneme import research
    sections = [{"heading": "Personnel", "text": "Michael Phalen (Walter Becker & Donald Fagen), Stephen Diener – liner notes\n"
                 "Dave Ferguson, \"Cowboy\" Jack Clement – recording (12, 13)\nWalter Becker – bass"}]  # as Wikipedia writes them
    names = {n for n, _, _ in facets.parse_personnel(sections)}
    assert names == {"Michael Phalen", "Stephen Diener", "Dave Ferguson", "\"Cowboy\" Jack Clement", "Walter Becker"}
    assert facets._unquote('"Jack Clement"') == "Jack Clement"
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app):
        conn = app.state.maestro.conn
        album = research.upsert_entity(conn, "release_group", "Aja", "aja", 1977)
        src = conn.execute("INSERT INTO sources (kind, url, content) VALUES ('wikipedia', 'https://en.wikipedia.org/wiki/Aja', ?)",
                           (json.dumps(sections),)).lastrowid
        conn.execute("INSERT INTO claims (entity_id, statement, source_id) VALUES (?, '[Lead] Aja is an album.', ?)", (album, src))
        for bad in ("Donald Fagen)", "Michael Phalen (Walter Becker", "Cowboy\" Jack Clement"):  # what the old parser made
            pid = conn.execute("INSERT INTO entities (kind, name) VALUES ('person', ?)", (bad,)).lastrowid
            research.add_rel(conn, pid, "liner notes", album, "liner notes", src)
        fagen = research.upsert_entity(conn, "person", "Donald Fagen", "df")  # a real person with the same name is kept
        done = facets.repair_names(conn)
        assert set(done["removed"]) == {"Donald Fagen)", "Michael Phalen (Walter Becker", "Cowboy\" Jack Clement"}
        assert done["album_ids"] == [album] and done["credits"] == 5
        people = {r[0] for r in conn.execute("SELECT name FROM entities WHERE kind = 'person'")}
        assert {"Michael Phalen", "\"Cowboy\" Jack Clement", "Walter Becker", "Donald Fagen"} <= people
        assert not any(")" in p and "(" not in p for p in people)
        assert conn.execute("SELECT 1 FROM entities WHERE id = ?", (fagen,)).fetchone()


def test_role_words_that_are_part_of_other_words():
    rows = facets.parse_personnel([{"heading": "Personnel", "text": "Karen Stanley – covert operations\n"
        "Ann Lee – recorder, flute\nDan Fox – cover photo\nSam Ray – recording engineer\nJo Kim – remix"}])
    kinds = {n: k for n, k, _ in rows}
    assert kinds["Karen Stanley"] != "artwork" and kinds["Ann Lee"] == "performer"
    assert kinds["Dan Fox"] == "artwork" and kinds["Sam Ray"] == "engineer" and kinds["Jo Kim"] == "mixer"
