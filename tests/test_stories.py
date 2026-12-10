from mneme import db, historian, research, stories

TRACKS = ["Take It Easy", "Witchy Woman", "Peaceful Easy Feeling"]
PEOPLE = ["Jackson Browne", "Glyn Johns"]


def sec(heading, text):
    return {"heading": heading, "text": text}


def test_score_favours_the_album_its_songs_its_people_and_its_years():
    near = stories.score("1971–1973: Formation", "They recorded in 1972 with Glyn Johns.", "", 1972, TRACKS, PEOPLE)
    song = stories.score("Career", "Frey co-wrote Take It Easy with Jackson Browne.", "", 1972, TRACKS, PEOPLE)
    far = stories.score("2010–2016: Final years", "In 2015 he toured.", "", 1972, TRACKS, PEOPLE)
    assert near >= stories.MIN_SCORE and song >= stories.MIN_SCORE and far < 0
    assert stories.score("Illness and death", "In 1972 Take It Easy…", "", 1972, TRACKS, PEOPLE) == -1
    assert stories.score("Discography", "A (1971) B (1972) C (1973) D (1974) E (1975)", "", 1972, TRACKS) == -1


def test_pick_keeps_the_best_passages_in_article_order_within_budget():
    sections = [sec("Lead", "Glenn Frey was an American musician. Take It Easy."),
                sec("Early life", "In 1968 Frey lived below Jackson Browne and learned songwriting from him."),
                sec("Acting career", "Frey appeared on Miami Vice in 1972."),
                sec("Eagles", "In 1971 the Eagles formed; Take It Easy, co-written with Jackson Browne, was a hit in 1972."),
                sec("Solo career", "In 1984 The Heat Is On was a hit.")]
    got = stories.pick(sections, "", 1972, TRACKS, 2, 3000, people=PEOPLE)
    assert [h for h, _ in got] == ["Early life", "Eagles"]  # not the lead, not acting, not the far-off solo years
    assert stories.pick(sections, "", 1972, TRACKS, 2, 60, people=PEOPLE) == []  # nothing fits a tiny budget


def test_context_passages_have_their_own_evidence_budget(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.sqlite")
    db.migrate(conn)
    album = research.upsert_entity(conn, "release_group", "Eagles", "rg-1")
    mbsrc = research.add_source(conn, "musicbrainz", "https://mb/1", "MB", "CC0", {})
    wpsrc = research.add_source(conn, "wikipedia", "https://wp/1", "WP", "CC BY-SA", {})
    more = research.add_source(conn, stories.KIND, "https://wp/2", "WP: Glenn Frey", "CC BY-SA", {})
    research.add_claim(conn, album, "Produced by Glyn Johns.", mbsrc)
    for i in range(5):
        research.add_claim(conn, album, f"[Recording] long album passage {i} " + "x" * 900, wpsrc)
    research.add_claim(conn, album, "[Glenn Frey — Early life] Frey lived below Jackson Browne.", more)
    monkeypatch.setattr(historian, "MAX_EVIDENCE_CHARS", 2500)  # the album article overflows its budget...
    text, mapping = historian.build_evidence(conn, album)
    assert "Jackson Browne" in text  # ...but the people's story still gets in, labelled as Wikipedia
    assert "(wikipedia_context)" not in text and "(wikipedia): [Glenn Frey" in text


async def test_a_failed_rewrite_keeps_the_story_that_is_there(tmp_path):
    conn = db.connect(tmp_path / "t.sqlite")
    db.migrate(conn)
    album = research.upsert_entity(conn, "release_group", "Eagles", "rg-1")
    src = research.add_source(conn, "musicbrainz", "https://mb/1", "MB", "CC0", {})
    research.add_claim(conn, album, "Produced by Glyn Johns.", src)
    for length in ("short", "full"):
        conn.execute("INSERT INTO dossiers (entity_id, length, body, claim_ids, model, status) VALUES (?, ?, 'Old story [E1].', '[]', 'm', 'draft')",
                     (album, length))

    class BadLLM:
        async def chat(self, *a, **k):
            return '{"short": "Made in 1999 [E1].", "full": "Made in 1999 [E1]."}'
    draft = await historian.write_dossier(conn, BadLLM(), album, "m")
    assert not draft.ok
    assert conn.execute("SELECT body, status FROM dossiers WHERE entity_id = ? AND length = 'full'", (album,)).fetchone()[:] == ("Old story [E1].", "draft")


def test_write_up_splits_into_story_and_notes():
    from mneme import explorer
    body = ("## The story\nFrey lived below Browne [E1].\n\n## Recording\nMade in London [E2].\n\n"
            "## The songs\nTake It Easy began with Browne [E3].\n\n## Reception\nIt sold well [E4].")
    story, notes = explorer.split_notes(body)
    assert "Browne" in story and "Take It Easy" in story and "London" not in story and "sold" not in story
    assert "## Recording" in notes and "## Reception" in notes and "Frey" not in notes
    old = "## The story\nOld style [E1].\n\n## Who played\nEveryone [E2]."  # stories written before the split
    story, notes = explorer.split_notes(old)
    assert "Old style" in story and "Everyone" in notes and "Everyone" not in story


def test_a_year_from_elsewhere_in_the_evidence_is_a_slip_but_an_invented_one_is_not():
    ev = {1: "The band formed in 1971 in Los Angeles.", 2: "The album reached No. 22 in 1972."}
    assert historian.unsupported_numbers("They formed in 1971 and recorded it [E2].", ev) == []
    assert historian.unsupported_numbers("They formed in 1969 [E2].", ev) != []      # in no evidence at all
    assert historian.unsupported_numbers("It reached No. 12 [E1].", ev) != []         # figures must match their source


def test_lists_in_a_write_up_render_as_lists():
    from mneme import explorer
    out = explorer.render_notes("## The songs\n- **Peg**: the last one recorded [E1].\n- *Josie*: a single [E2].\n\nAfter the list.")
    assert "<ul><li><strong>Peg</strong>: the last one recorded" in out and out.count("<li>") == 2
    assert "<p>After the list.</p>" in out


async def test_wikidata_follows_a_merged_item():
    import httpx
    from mneme.clients.wikipedia import WikidataClient

    def answer(request):
        return httpx.Response(200, json={"entities": {"Q2": {"id": "Q2", "labels": {}}}})
    wd = WikidataClient("test", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    wd.limiter.interval = 0
    assert (await wd.entity("Q1"))["id"] == "Q2"


def test_year_followed_by_comma_is_still_a_year():
    ev = {1: "Lovett signed with MCA Records in 1986 and released his debut.", 2: "He is a singer."}
    assert historian.unsupported_numbers("He signed with MCA in 1986, releasing his debut [E2].", ev) == []
    assert historian.unsupported_numbers("He sold 1,000, then more [E2].", ev) != []


def test_track_count_is_known():
    ent = {"name": "The Road to Ensenada", "year": 1996}
    tracks = "Track list: " + "; ".join(f"{i}. Song {i}" for i in range(1, 14)) + "."
    known = historian.known_facts(ent, ["Another passage with 5. in it", tracks])
    assert "13 tracks" in known and "1996" in known
    assert historian.unsupported_numbers("The album has 13 songs [E1].", {1: "Fiona"}, known) == []
    assert historian.unsupported_numbers("The album has 14 songs [E1].", {1: "Fiona"}, known) != []


def test_sections_become_one_text():
    full = historian.as_text({"## The story": "Formed in 1987 [E1].", "recording": "## Recording\nTen days [E2].",
                              "what_to_listen_for": ["Twang [E3].", "Drums."]})
    assert full == "## The story\n\nFormed in 1987 [E1].\n\n## Recording\nTen days [E2].\n\n## What to listen for\n\nTwang [E3].\n\nDrums."
    assert "{" not in full and "'" not in full
    assert historian.as_text("plain") == "plain" and historian.as_text(None) == ""


def test_spelled_numbers_count():
    ev = {1: "It was recorded on an eight-track machine in ten days."}
    assert historian.unsupported_numbers("Made on an 8-track in 10 days [E1].", ev) == []
    assert historian.unsupported_numbers("Made on a 16-track [E1].", ev) != []


def test_track_titles_must_be_in_the_evidence_they_cite():
    ev = {1: "Track list: 1. Black Cow; 2. Aja; 3. Deacon Blues; 4. Peg; 5. Home at Last; 6. I Got the News; 7. Josie.",
          31: "Larry Carlton: guitar on “Black Cow”, “Aja”, “Deacon Blues”, “Home at Last”, “I Got the News” and “Josie”.",
          33: "Victor Feldman: Rhodes piano on “Black Cow”, “Deacon Blues” and “Josie”.",
          19: "Tom Scott: horn on “Black Cow”, “Aja” and “Deacon Blues”."}
    text = ("- **Tom Scott**: Horns on 'Black Cow,' 'Aja,' and 'Deacon Blues' [E19].\n"
            "- **Larry Carlton**: Guitar on tracks including 'Black Cow' and 'Peg' [E31].\n"
            "- **Victor Feldman**: Rhodes piano on 'Black Cow' and 'Aja' [E33].\n"
            "Fagen's \"Don't Take Me Alive\" is on another album [E33].")
    bad = historian.unsupported_tracks(text, ev)
    assert len(bad) == 2 and bad[0].startswith("“Peg”") and bad[1].startswith("“Aja”")
    full = "## Who played\n\n" + text + "\n\n" + " ".join(["Filler words that make the note long enough [E19]."] * 25)
    draft = historian.check("Aja is a 1977 album [E19].", full, {1, 19, 31, 33}, ev)
    assert any(p.startswith("tracks not named in the evidence") for p in draft.problems)
    assert historian.unsupported_tracks("Nothing quoted here [E31].", ev) == []
    # a sentence citing an article, not a credit, is the article's own wording: not checked
    ev[85] = "[Marketing] The multitrack masters for both \"Black Cow\" and the title track were missing."
    assert historian.unsupported_tracks("The masters for 'Black Cow' and 'Aja' were lost [E85].", ev) == []
