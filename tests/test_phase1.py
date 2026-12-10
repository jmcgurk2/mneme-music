import json

import pytest

from mneme import db, historian, ingest, research
from mneme.graph import Graph

RELEASE = {
    "id": "rel-1", "title": "Wish You Were Here", "date": "1975-09-12",
    "artist-credit": [{"artist": {"id": "pf", "name": "Pink Floyd"}}],
    "label-info": [{"label": {"name": "Harvest"}}],
    "release-group": {"id": "rg-1", "title": "Wish You Were Here", "first-release-date": "1975-09-12",
                      "primary-type": "Album"},
    "relations": [
        {"type": "engineer", "artist": {"id": "bh", "name": "Brian Humphries"}},
        {"type": "recorded at", "place": {"id": "abbey", "name": "Abbey Road Studios"}, "begin": "1975-01",
         "end": "1975-07"},
    ],
    "media": [{"position": 1, "tracks": [
        {"position": 1, "title": "Shine On You Crazy Diamond (Parts I–V)", "recording": {
            "id": "rec-1", "title": "Shine On You Crazy Diamond (Parts I–V)", "relations": [
                {"type": "instrument", "attributes": ["saxophone"], "artist": {"id": "dp", "name": "Dick Parry"}},
                {"type": "performance", "work": {"id": "w-1", "title": "Shine On You Crazy Diamond", "relations": [
                    {"type": "composer", "artist": {"id": "rw", "name": "Roger Waters"}},
                    {"type": "composer", "artist": {"id": "dg", "name": "David Gilmour"}}]}}]}},
        {"position": 2, "title": "Have a Cigar", "recording": {"id": "rec-3", "title": "Have a Cigar", "relations": [
            {"type": "vocal", "attributes": ["lead vocals"], "artist": {"id": "rh", "name": "Roy Harper"}}]}},
    ]}],
}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "p1.sqlite")
    db.migrate(c)
    yield c
    c.close()


def statements(conn, entity_id):
    return [r[0] for r in conn.execute("SELECT statement FROM claims WHERE entity_id = ? ORDER BY id", (entity_id,))]


def test_ingest_release_builds_graph_and_evidence(conn):
    rg = research.ingest_release(conn, RELEASE)
    facts = statements(conn, rg)
    assert facts[0] == "“Wish You Were Here” is an album by Pink Floyd, first released in 1975 (Harvest)."
    assert "Dick Parry: saxophone on “Shine On You Crazy Diamond (Parts I–V)”." in facts
    assert "Roy Harper: lead vocals on “Have a Cigar”." in facts
    assert "Brian Humphries: engineer (whole album)." in facts
    assert any(f.startswith("“Shine On You Crazy Diamond”: music by Roger Waters and David Gilmour") for f in facts)
    assert any("Abbey Road Studios (1975-01–1975-07)" in f for f in facts)
    g = Graph.load(conn)
    harper = conn.execute("SELECT id FROM entities WHERE mbid = 'rh'").fetchone()[0]
    parry = conn.execute("SELECT id FROM entities WHERE mbid = 'dp'").fetchone()[0]
    path = g.shortest_path(harper, parry)
    assert path and path[-1]["to_name"] == "Dick Parry"
    # re-running replaces evidence instead of duplicating it
    research.ingest_release(conn, RELEASE)
    assert len(statements(conn, rg)) == len(facts)


def test_chunk_sections_skips_lists_and_splits_long_text():
    secs = [{"heading": "Lead", "text": "Intro."}, {"heading": "Track listing", "text": "1. x"},
            {"heading": "Background", "text": "\n".join(["word " * 100] * 5)}]
    chunks = research.chunk_sections(secs)
    assert chunks[0] == ("Lead", "Intro.")
    assert all(h != "Track listing" for h, _ in chunks)
    assert len([c for c in chunks if c[0] == "Background"]) >= 2
    assert all(len(t) <= research.CHUNK_CHARS + 600 for _, t in chunks)


def test_wiki_links_from_musicbrainz():
    rels = [{"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q207542"}},
            {"type": "wikipedia", "url": {"resource": "https://en.wikipedia.org/wiki/Wish_You_Were_Here_(Pink_Floyd_album)"}}]
    assert research.wikidata_qid(rels) == "Q207542"
    assert research.wikipedia_title(rels) == "Wish You Were Here (Pink Floyd album)"


def test_album_matching():
    item = {"name": "The Dark Side Of The Moon (Remastered)", "artists": [{"name": "Pink Floyd"}]}
    assert ingest._matches(item, "Pink Floyd", "The Dark Side of the Moon")
    assert not ingest._matches(item, "Pink Floyd", "Animals")
    assert ingest._matches({"name": "ChangesOneBowie", "artists": [{"name": "David Bowie"}]}, "David Bowie", "ChangesOneBowie")
    assert ingest._matches({"name": "O Brother, Where Art Thou?", "artists": [{"name": "Various Artists"}]},
                           "Various Artists", "O Brother, Where Art Thou")
    assert ingest.release_mbid({"external_ids": [["musicbrainz_albumid", "abc"]]}) == "abc"


FULL = ("## The story\n\nIt followed a huge success [E1].\n\n## Who played\n\nRoy Harper sang lead on one song [E3]. "
        + "More words here. " * 60 + "\n\n## What to listen for\n\nListen for the long build at the start.")


def test_check_accepts_cited_and_rejects_invented_citations():
    ok = historian.check("A short story [E1].", FULL, {1, 2, 3})
    assert ok.ok and ok.cited == [1, 3]
    bad = historian.check("A short story [E9].", FULL.replace("[E3]", ""), {1, 2, 3})
    assert any("E9" in p for p in bad.problems)
    assert historian.plain_short("Story [E1] here [E2].").startswith("Story here.")


def test_parse_json_handles_thinking_and_fences():
    reply = "<think>planning…</think>\n```json\n{\"short\": \"s [E1]\", \"full\": \"f\"}\n```"
    assert historian.parse_json(reply) == {"short": "s [E1]", "full": "f"}


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def chat(self, model, messages, **extra):
        self.calls.append((messages, extra))
        return self.replies.pop(0)


async def test_write_dossier_retries_once_then_saves(conn):
    rg = research.ingest_release(conn, RELEASE)
    bad = json.dumps({"short": "Invented [E99].", "full": FULL})
    good = json.dumps({"short": "Pink Floyd's 1975 album [E1].", "full": FULL})
    llm = FakeLLM([bad, good])
    draft = await historian.write_dossier(conn, llm, rg, "qwen3")
    assert draft.ok and len(llm.calls) == 2
    assert "E99" in llm.calls[1][0][-1]["content"]
    assert llm.calls[0][1]["num_ctx"] == historian.NUM_CTX
    rows = {r[0]: r[1] for r in conn.execute("SELECT length, status FROM dossiers WHERE entity_id = ?", (rg,))}
    assert rows == {"short": "draft", "full": "draft"}
    assert conn.execute("SELECT COUNT(*) FROM search_text WHERE kind = 'dossier'").fetchone()[0] == 1


async def test_write_dossier_marks_rejected_after_two_failures(conn):
    rg = research.ingest_release(conn, RELEASE)
    llm = FakeLLM(["not json", "still not json"])
    draft = await historian.write_dossier(conn, llm, rg, "qwen3")
    assert not draft.ok
    row = conn.execute("SELECT status, problems FROM dossiers WHERE entity_id = ? AND length = 'full'", (rg,)).fetchone()
    assert row[0] == "rejected" and "not valid JSON" in row[1]


def test_identity_check_catches_single_tagged_as_album():
    single = {"title": "Wish You Were Here", "release-group": {"primary-type": "Single"},
              "media": [{"track-count": 3}]}
    ok, reason = ingest.identity_ok(single, "Wish You Were Here", 5)
    assert not ok and "single" in reason  # the real case: MP3 tags point at the 1995 CD single
    assert ingest.identity_ok(single, "Wish You Were Here", 3)[0]  # a real 3-track single is fine
    ok, reason = ingest.identity_ok(single, "Wish You Were Here", 9)
    assert not ok and "single" in reason
    album = {"title": "Wish You Were Here", "release-group": {"primary-type": "Album"}, "media": [{"track-count": 5}]}
    assert ingest.identity_ok(album, "Wish You Were Here", 5)[0]
    assert not ingest.identity_ok(album, "Animals", 5)[0]
    rg = {"releases": [{"id": "late", "status": "Official", "date": "2011", "media": [{"track-count": 10}]},
                       {"id": "orig", "status": "Official", "date": "1975-09-12", "media": [{"track-count": 5}]},
                       {"id": "boot", "status": "Bootleg", "date": "1970", "media": [{"track-count": 5}]}]}
    assert ingest.pick_release(rg, 5) == "orig"


def test_rank_release_groups_prefers_exact_original():
    groups = [{"score": 100, "title": "Wish You Were Here", "first-release-date": "2013"},
              {"score": 100, "title": "Wish You Were Here (Immersion)", "first-release-date": "2011"},
              {"score": 100, "title": "Wish You Were Here", "first-release-date": "1975-09-12"},
              {"score": 40, "title": "Wish You Were Here", "first-release-date": "1960"}]
    ranked = ingest.rank_release_groups(groups, "Wish You Were Here")
    assert [g["first-release-date"] for g in ranked] == ["1975-09-12", "2011", "2013"]


async def test_wikipedia_backs_off_on_429():
    import httpx

    from mneme.clients.http import RateLimiter
    from mneme.clients.wikipedia import polite_get

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    resp = await polite_get(client, RateLimiter(100), "https://en.wikipedia.org/w/api.php")
    assert resp.json() == {"ok": True} and len(calls) == 3


def test_numbers_must_come_from_cited_evidence():
    ev = {1: "Mostly an instrumental 20-minute-plus piece similar to Echoes.",
          2: "It sold 13,000,000 copies by 2004 and was released on 12 September 1975."}
    bad = historian.unsupported_numbers("The 23-minute suite opens the album [E1].", ev)
    assert bad and bad[0].startswith("23")
    assert historian.unsupported_numbers("It is a 20-minute-plus piece [E1].", ev) == []
    assert historian.unsupported_numbers("It sold 13,000,000 copies by 2004 [E2]. Released 12 September 1975 [E2].", ev) == []
    assert historian.unsupported_numbers("A sentence with no citation from 1999.", ev) == []
    d = historian.check("Short [E1].", FULL.replace("[E1]", "[E1] in 1931"), {1, 2, 3},
                        {1: "x", 2: "y", 3: "z"})
    assert any("1931" in p for p in d.problems)


def test_album_title_and_year_need_no_citation():
    ev = {1: "The band formed in London."}
    text = "Their 1978 debut [E1]. The First Ten Years: 1986 / 1995 collects it [E1]."
    assert historian.unsupported_numbers(text, ev, known="The First Ten Years: 1986 / 1995 1978") == []
    assert historian.unsupported_numbers("It sold 20 copies [E1].", ev, known="Dire Straits 1978") != []


def test_pick_release_skips_releases_without_tracks():
    rg = {"releases": [{"id": "stub", "status": "Official", "date": "1973", "media": []},
                       {"id": "real", "status": "Official", "date": "1973-03-01", "media": [{"track-count": 10}]}]}
    assert ingest.pick_release(rg, 10) == "real"


def test_blocks_split_headings_glued_to_paragraphs():
    body = "## The story\nIt began here [E1].\nStill the same paragraph.\n\n## Reception\nCritics liked it [E2]."
    assert historian.blocks(body) == ["## The story", "It began here [E1]. Still the same paragraph.",
                                      "## Reception", "Critics liked it [E2]."]
    glued = "## The story\n" + "Words without any citation. " * 40 + "\n\n## More\n" + "Also uncited. " * 40
    assert any("factual paragraphs have no citation" in p for p in historian.check("S [E1].", glued, {1}).problems)


def test_identification_cases_from_the_library():
    from mneme import ingest
    assert ingest.search_title("The Song Remains The Same [SHM-CD WPCR-13138], Disc 1") == "The Song Remains The Same"
    assert ingest.disc_of("BBC Sessions (CD 2)") == 2 and ingest.disc_of("Lift (disc01)") == 1 and ingest.disc_of("Abbey Road") is None
    assert ingest.search_title("Toy Matinee: Special Edition") == "Toy Matinee"
    assert ingest.search_title("Invisible (RED) Edit Version") == "Invisible (RED)"
    assert ingest.search_title("Learning To Fly CDS") == "Learning To Fly"
    assert ingest.titles_match("Led Zeppelin IV", "IV", "Led Zeppelin")
    assert not ingest.titles_match("Physical Graffiti", "IV", "Led Zeppelin")
    # one track listed once per source still counts once
    tracks = [{"disc_number": 1, "track_number": 1, "name": "Song"}, {"disc_number": 1, "track_number": 1, "name": "Song"},
              {"disc_number": 1, "track_number": 2, "name": "Other"}]
    assert ingest.unique_tracks(tracks) == 2
    two_discs = {"title": "BBC Sessions", "release-group": {"primary-type": "Album"},
                 "media": [{"track-count": 14}, {"track-count": 10}]}
    assert ingest.count_fits(two_discs, 10, disc=2) and ingest.identity_ok(two_discs, "BBC Sessions (CD 2)", 10, "Led Zeppelin", 2)[0]
    assert not ingest.count_fits(two_discs, 3)
    bootleg_only = {"releases": [{"id": "b", "status": "Bootleg", "media": [{"track-count": 9}]}]}
    assert ingest.pick_release(bootleg_only, 9) == "b"
    both = {"releases": [{"id": "b", "status": "Bootleg", "media": [{"track-count": 9}]},
                         {"id": "o", "status": "Official", "media": [{"track-count": 12}]}]}
    assert ingest.pick_release(both, 9) == "o"  # official wins whenever there is one


def test_near_miss_titles():
    from mneme import ingest
    assert ingest.titles_match("[Led Zeppelin IV]", "IV", "Led Zeppelin")
    assert ingest.titles_match("Eagles Greatest Hits, Volume 2", "Eagles Greatest Hits Vol 2")
    assert ingest.titles_match("Rhythm, Country and Blues", "Rhythm Country & Blues")
    assert not ingest.titles_match("Collection, Vol. IV", "IV", "Led Zeppelin")


def test_copies_must_be_the_same_album_by_the_same_artist():
    def item(name, artist):
        return {"name": name, "artists": [{"name": artist}]}
    assert ingest._matches(item("Led Zeppelin [SHM-CD WPCR-13130]", "Led Zeppelin"), "Led Zeppelin", "Led Zeppelin")
    assert not ingest._matches(item("Led Zeppelin II", "Led Zeppelin"), "Led Zeppelin", "Led Zeppelin")
    assert not ingest._matches(item("Greatest Hits", "Fleetwood Mac"), "Various Artists", "Greatest Hits")
    assert not ingest._matches(item("Greatest Hits", "Fleetwood Mac"), "Eurythmics", "Greatest Hits")
    assert ingest._matches(item("Bookends", "Simon & Garfunkel"), "Simon, Paul", "Bookends") is False
    assert ingest._matches(item("Graceland", "Paul Simon"), "Simon, Paul", "Graceland")


async def test_a_busy_model_server_is_not_a_failed_attempt(conn):
    import httpx
    from mneme import jobs
    req = httpx.Request("POST", "http://llm/v1/chat/completions")
    calls = []

    async def handler(p):
        calls.append(p)
        if len(calls) <= 8:
            raise httpx.HTTPStatusError("busy", request=req, response=httpx.Response(429, request=req))

    w = jobs.Worker(conn)
    w.busy_sleep = 0
    w.register("write_dossier", handler)
    jid = jobs.enqueue(conn, "write_dossier", {"entity_id": 1})
    for _ in range(8):  # more refusals than MAX_ATTEMPTS: still queued, no attempts used
        assert await w.run_once()
        conn.execute("UPDATE jobs SET run_after = datetime('now') WHERE id = ?", (jid,))
    row = conn.execute("SELECT status, attempts FROM jobs WHERE id = ?", (jid,)).fetchone()
    assert (row["status"], row["attempts"]) == ("queued", 0)
    assert await w.run_once()
    assert conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()[0] == "done"
