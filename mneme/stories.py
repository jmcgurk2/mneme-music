"""More of the story: the people around an album, from Wikipedia.

An album's own article often leaves out the best stories, which live elsewhere: in the band's
history (how they formed, who fell out), the members' biographies (who they lived next door to,
who taught them to write songs) and the songs' own articles (what inspired them). This reads
those articles and keeps only the passages about this album's time: passages naming the album
or its songs, under headings spanning its years, or mentioning years close to its release.

The passages become evidence for the story writer like any other, cited and licensed
(CC BY-SA 4.0), under the source kind 'wikipedia_context' so they have their own budget.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
from typing import Any

from .clients.musicbrainz import MusicBrainzClient
from .clients.wikipedia import WikidataClient, WikipediaClient
from .research import SKIP_SECTIONS, WP_LICENCE, add_claim, add_source, chunk_sections, wikidata_qid, wikipedia_title

log = logging.getLogger("mneme.stories")

KIND = "wikipedia_context"
YEAR = re.compile(r"\b(19[3-9]\d|20[0-4]\d)\b")
BAND_CHUNKS, BAND_CHARS = 5, 6000       # the band's history around the album
MEMBER_LIMIT, MEMBER_CHUNKS = 6, 2      # members active then, a couple of passages each
SONG_LIMIT, SONG_CHUNKS = 16, 1         # songs with their own article, the background passage
TOTAL_CHARS = 12000                     # all of it; the writer reads about 36,000 characters in all
MIN_SCORE = 3
SONG_SECTIONS = re.compile(r"background|writing|composition|recording|inspiration|origin|history|lyrics|production|lead",
                           re.I)
SKIP_MORE = SKIP_SECTIONS | {"discography", "awards and nominations", "filmography", "tours", "band members",
                             "members", "legacy", "accolades", "videography", "bibliography"}


def fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", text.lower())).strip()


SKIP_HEADING = re.compile(r"death|illness|legacy|tribute|equipment|gear|discograph|filmograph|acting|television|"
                          r"awards|honou?rs|accolades|singles|as band member|selected|endorsement|philanthrop|politic",
                          re.I)
LISTED_YEAR = re.compile(r"\((?:19|20)\d\d\)")


def score(heading: str, text: str, album: str, year: int | None, tracks: list[str],
          people: list[str] | None = None) -> int:
    """How much a passage is about this album and its time. Negative means leave it out."""
    if SKIP_HEADING.search(heading) or len(LISTED_YEAR.findall(text)) >= 5:  # obituaries, lists of records
        return -1
    body = f" {fold(text)} "
    s = 0
    if album and len(fold(album)) > 2 and f" {fold(album)} " in body:
        s += 4
    named = sum(1 for t in tracks if len(fold(t)) > 3 and f" {fold(t)} " in body)
    s += 2 * min(named, 3)
    # people who worked on this album: a co-writer, the producer, a guest
    met = sum(1 for p in people or [] if len(fold(p)) > 4 and f" {fold(p)} " in body)
    s += 2 * min(met, 2)
    if year:
        span = [int(y) for y in YEAR.findall(heading)]
        if span and min(span) <= year + 1 and max(span) >= year - 4:  # e.g. "1971–1973: Formation and debut"
            s += 3
        elif span and (min(span) > year + 2 or max(span) < year - 6):
            s -= 4  # a part of the career far from this album
        s += min(3, sum(1 for y in YEAR.findall(text) if year - 4 <= int(y) <= year + 1))
    return s


def pick(sections: list[dict[str, str]], album: str, year: int | None, tracks: list[str], limit: int,
         max_chars: int, skip_lead: bool = True, min_score: int = MIN_SCORE,
         people: list[str] | None = None) -> list[tuple[str, str]]:
    """The passages most about this album, best first, within a size budget, kept in article order."""
    chunks = [(i, h, t) for i, (h, t) in enumerate(chunk_sections(sections))
              if h.strip().lower() not in SKIP_MORE and not (skip_lead and h == "Lead")]
    scored = sorted(((score(h, t, album, year, tracks, people), i, h, t) for i, h, t in chunks),
                    key=lambda x: (-x[0], x[1]))
    out, used = [], 0
    for s, i, h, t in scored:
        if s < min_score or len(out) >= limit:
            break
        if used + len(t) > max_chars:
            continue
        out.append((i, h, t))
        used += len(t)
    return [(h, t) for i, h, t in sorted(out)]


async def article_title(relations: list[dict[str, Any]], wikidata: WikidataClient) -> str | None:
    title = wikipedia_title(relations)
    if title:
        return title
    qid = wikidata_qid(relations)
    if not qid:
        return None
    ent = await wikidata.entity(qid)
    return ((ent.get("sitelinks") or {}).get("enwiki") or {}).get("title")


def store(conn: sqlite3.Connection, entity_id: int, title: str, label: str, passages: list[tuple[str, str]],
          sections: list[dict[str, str]]) -> int:
    if not passages:
        return 0
    url = f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
    src = add_source(conn, KIND, url, f"Wikipedia: {title}", WP_LICENCE, sections)
    for heading, text in passages:
        add_claim(conn, entity_id, f"[{label} — {heading}] {text}", src)
        conn.execute("INSERT INTO search_text (title, body, entity_id, kind) VALUES (?, ?, ?, 'wikipedia_more')",
                     (f"{title}: {heading}", text, entity_id))
    return sum(len(t) for _, t in passages)


async def song_article(wikipedia: WikipediaClient, track: str, artist: str) -> tuple[str, list[dict[str, str]]] | None:
    """The Wikipedia article for a song by this artist, if there is one (not a cover's, not another song's)."""
    want = fold(track)
    if len(want) < 2:
        return None
    for title in await wikipedia.search(f'"{track}" {artist} song', limit=4):
        base = fold(re.sub(r"\s*\(.*\)$", "", title))
        qualifier = (re.search(r"\((.*)\)$", title) or [None, ""])[1].lower()
        if base != want or (qualifier and "song" not in qualifier):
            continue
        sections = await wikipedia.sections(title)
        lead = fold(sections[0]["text"]) if sections else ""
        if fold(artist) and f" {fold(artist)} " not in f" {lead} ":
            continue  # a different song with the same name
        return title, sections
    return None


async def research_context(conn: sqlite3.Connection, entity_id: int, mb: MusicBrainzClient,
                           wikidata: WikidataClient, wikipedia: WikipediaClient) -> dict[str, Any]:
    """Add the band's history, members' biographies and song backgrounds for one researched album."""
    ent = conn.execute("SELECT name, year FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if ent is None:
        raise ValueError(f"unknown album {entity_id}")
    album, year = ent["name"], ent["year"]
    tracks = [r[0] for r in conn.execute(
        "SELECT DISTINCT e.name FROM relationships r JOIN entities e ON e.id = r.source_id "
        "WHERE r.target_id = ? AND r.type = 'track_on'", (entity_id,))]
    artist = conn.execute(
        "SELECT a.id, a.name, a.mbid FROM relationships r JOIN entities a ON a.id = r.source_id "
        "WHERE r.target_id = ? AND r.type = 'artist_of' AND a.mbid IS NOT NULL "
        "AND a.mbid != '89ad4ac3-39f7-470e-963a-56509c546377' ORDER BY r.id LIMIT 1", (entity_id,)).fetchone()
    if artist and fold(album) == fold(artist["name"]):
        album_signal = ""  # self-titled: every passage names the band, so the title tells nothing
    else:
        album_signal = album
    credited = [r[0] for r in conn.execute("""
        WITH recs AS (SELECT source_id AS id FROM relationships WHERE target_id = ? AND type = 'track_on'),
             works AS (SELECT target_id AS id FROM relationships WHERE type = 'performance_of' AND source_id IN (SELECT id FROM recs))
        SELECT DISTINCT p.name FROM relationships r JOIN entities p ON p.id = r.source_id
        WHERE p.kind IN ('person', 'artist') AND r.type NOT IN ('artist_of', 'member_of')
          AND (r.target_id = ? OR r.target_id IN (SELECT id FROM recs) OR r.target_id IN (SELECT id FROM works))""",
        (entity_id, entity_id))]
    # start again if this runs twice
    old = [r[0] for r in conn.execute(
        "SELECT DISTINCT c.source_id FROM claims c JOIN sources s ON s.id = c.source_id "
        "WHERE c.entity_id = ? AND s.kind = ?", (entity_id, KIND))]
    if old:
        conn.execute(f"DELETE FROM claims WHERE entity_id = ? AND source_id IN ({','.join('?' * len(old))})",
                     (entity_id, *old))
    conn.execute("DELETE FROM search_text WHERE entity_id = ? AND kind = 'wikipedia_more'", (entity_id,))
    budget = TOTAL_CHARS
    counts = {"band": 0, "members": 0, "songs": 0}
    if artist:
        # the band's (or artist's) history around this album
        info = await mb.artist(artist["mbid"])
        title = await article_title(info.get("relations") or [], wikidata)
        if title:
            sections = await wikipedia.sections(title)
            others = [p for p in credited if fold(p) != fold(artist["name"])]
            passages = pick(sections, album_signal, year, tracks, BAND_CHUNKS, min(BAND_CHARS, budget), people=others)
            used = store(conn, entity_id, title, artist["name"], passages, sections)
            budget -= used
            counts["band"] = len(passages)
        # members of the band around then: their own biographies tell what the band's article doesn't
        members = conn.execute(
            "SELECT p.id, p.name, p.mbid, r.begin_date, r.end_date FROM relationships r JOIN entities p ON p.id = r.source_id "
            "WHERE r.target_id = ? AND r.type = 'member_of' AND p.mbid IS NOT NULL", (artist["id"],)).fetchall()

        def active(m: sqlite3.Row) -> bool:
            if not year:
                return True
            b = int((m["begin_date"] or "0")[:4] or 0)
            e = int((m["end_date"] or "9999")[:4] or 9999)
            return b <= year + 1 and e >= year - 1
        for m in [m for m in members if active(m)][:MEMBER_LIMIT]:
            if budget < 800:
                break
            info = await mb.artist(m["mbid"])
            title = await article_title(info.get("relations") or [], wikidata)
            if not title:
                continue
            sections = await wikipedia.sections(title)
            others = [p for p in credited if fold(p) not in (fold(m["name"]), fold(artist["name"]))]
            passages = pick(sections, album_signal, year, tracks, MEMBER_CHUNKS, min(3000, budget), people=others)
            budget -= store(conn, entity_id, title, m["name"], passages, sections)
            counts["members"] += len(passages)
    # the songs' own articles: background, writing and recording
    from . import songs
    name = artist["name"] if artist else ""
    work_of = {fold(t): w for t, w in songs.works_on(conn, entity_id)}
    used_songs = 0
    for track in tracks[:songs.TRACK_LIMIT]:
        wid = work_of.get(fold(track))
        for_album = budget >= 600 and used_songs < SONG_LIMIT
        if not for_album and (wid is None or songs.checked(conn, wid)):
            continue
        found = await song_article(wikipedia, track, name) if name else None
        if wid is not None:  # the song page shows its article too
            if found:
                songs.save(conn, wid, *found)
            else:
                songs.mark_none(conn, wid)
        if not found or not for_album:
            continue
        used_songs += 1
        title, sections = found
        keep = [s for s in sections if SONG_SECTIONS.search(s["heading"])]
        passages = pick(keep, album_signal, year, tracks, SONG_CHUNKS, min(1800, budget), skip_lead=False, min_score=0)
        budget -= store(conn, entity_id, title, f"The song “{track}”", passages, sections)
        counts["songs"] += len(passages)
    conn.execute("UPDATE entities SET extra = json_set(COALESCE(extra, '{}'), '$.context', 1) WHERE id = ?", (entity_id,))
    counts["chars"] = TOTAL_CHARS - budget
    return counts
