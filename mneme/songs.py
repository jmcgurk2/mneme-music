"""What a song's own Wikipedia article says: where it came from, how it was written and recorded, how it was
received. Found while an album is researched (or later, by a `song_notes` job for albums researched before),
stored once per song (MusicBrainz work) and shown on the song page, the album's track list and Now playing."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from typing import Any

from . import jobs
from .clients.wikipedia import WikipediaClient
from .stories import fold, song_article
from .research import SKIP_SECTIONS, WP_LICENCE, add_source

log = logging.getLogger("mneme.songs")

TRACK_LIMIT = 40  # tracks looked up per album (box sets stop here)
HIDE = SKIP_SECTIONS | {"music video", "music videos", "track listing", "track listings", "formats and track listings",
                        "chart performance", "chart positions", "charts and certifications", "sales and certifications",
                        "year-end charts", "all-time charts", "decade-end charts", "certifications and sales"}
LABEL = re.compile(r"^\[The song “(.+?)” — ")


def save(conn: sqlite3.Connection, work_id: int, title: str, sections: list[dict[str, str]]) -> int:
    url = f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
    src = add_source(conn, "wikipedia_song", url, f"Wikipedia: {title}", WP_LICENCE, sections)
    conn.execute("INSERT OR REPLACE INTO song_notes (work_id, source_id, title) VALUES (?, ?, ?)", (work_id, src, title))
    return src


def mark_none(conn: sqlite3.Connection, work_id: int) -> None:
    conn.execute("INSERT OR IGNORE INTO song_notes (work_id, source_id, title) VALUES (?, NULL, NULL)", (work_id,))


def checked(conn: sqlite3.Connection, work_id: int) -> bool:
    return conn.execute("SELECT 1 FROM song_notes WHERE work_id = ?", (work_id,)).fetchone() is not None


def with_notes(conn: sqlite3.Connection, work_ids: list[int]) -> set[int]:
    ids = [w for w in work_ids if w]
    if not ids:
        return set()
    return {r[0] for r in conn.execute(
        f"SELECT work_id FROM song_notes WHERE source_id IS NOT NULL AND work_id IN ({','.join('?' * len(ids))})", ids)}


def works_on(conn: sqlite3.Connection, entity_id: int) -> list[tuple[str, int]]:
    """(track title, song) for each song on an album, in track order, each song once."""
    out, seen = [], set()
    for r in conn.execute("""
        SELECT rec.name, pf.target_id FROM relationships t JOIN entities rec ON rec.id = t.source_id
        JOIN relationships pf ON pf.source_id = rec.id AND pf.type = 'performance_of'
        WHERE t.target_id = ? AND t.type = 'track_on'
        ORDER BY CAST(substr(t.role, 1, instr(t.role, '-') - 1) AS INTEGER),
                 CAST(substr(t.role, instr(t.role, '-') + 1) AS INTEGER)""", (entity_id,)):
        if r[1] not in seen:
            seen.add(r[1])
            out.append((r[0], r[1]))
    return out


def album_artist(conn: sqlite3.Connection, entity_id: int) -> str:
    row = conn.execute(
        "SELECT a.name FROM relationships r JOIN entities a ON a.id = r.source_id WHERE r.target_id = ? "
        "AND r.type = 'artist_of' AND a.mbid IS NOT NULL AND a.mbid != '89ad4ac3-39f7-470e-963a-56509c546377' "
        "ORDER BY r.id LIMIT 1", (entity_id,)).fetchone()
    return row[0] if row else ""


def paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n+", text or "") if len(p.strip()) > 1]


def about(conn: sqlite3.Connection, work_id: int) -> dict[str, Any] | None:
    """The song's article: its opening, then each section worth reading (no charts, track lists or references)."""
    row = conn.execute("SELECT s.url, s.title, s.licence, s.content FROM song_notes n JOIN sources s ON s.id = n.source_id "
                       "WHERE n.work_id = ?", (work_id,)).fetchone()
    if row is None or not row["content"]:
        return None
    try:
        sections = json.loads(row["content"])
    except ValueError:
        return None
    lead: list[str] = []
    parts = []
    for i, s in enumerate(sections):
        heading = (s.get("heading") or "").strip()
        paras = paragraphs(s.get("text", ""))
        if not paras:
            continue
        if i == 0 and heading.lower() in ("lead", ""):
            lead = paras
        elif heading.lower() not in HIDE and not heading.lower().endswith(" charts"):
            parts.append({"heading": heading, "paras": paras})
    if not lead and not parts:
        return None
    return {"title": row["title"].removeprefix("Wikipedia: "), "url": row["url"], "licence": row["licence"],
            "lead": lead, "sections": parts}


def backfill_from_sources(conn: sqlite3.Connection) -> int:
    """Song articles already read for album stories: file each under its song. No network. Returns how many."""
    n = 0
    for r in conn.execute("""
        SELECT DISTINCT c.entity_id, s.id AS source_id, s.title, substr(c.statement, 1, 300) AS head
        FROM claims c JOIN sources s ON s.id = c.source_id
        WHERE s.kind = 'wikipedia_context' AND c.statement LIKE '[The song “%'""").fetchall():
        m = LABEL.match(r["head"])
        if not m:
            continue
        want = fold(m.group(1))
        for track, work_id in works_on(conn, r["entity_id"]):
            if fold(track) == want:
                cur = conn.execute("INSERT INTO song_notes (work_id, source_id, title) VALUES (?, ?, ?) "
                                   "ON CONFLICT(work_id) DO UPDATE SET source_id = excluded.source_id, title = excluded.title "
                                   "WHERE song_notes.source_id IS NULL",
                                   (work_id, r["source_id"], r["title"].removeprefix("Wikipedia: ")))
                n += cur.rowcount
                break
    return n


async def research_album_songs(conn: sqlite3.Connection, entity_id: int, wikipedia: WikipediaClient) -> dict[str, int]:
    """Look up each song on an album not looked up yet."""
    artist = album_artist(conn, entity_id)
    counts = {"found": 0, "none": 0}
    for track, work_id in works_on(conn, entity_id)[:TRACK_LIMIT]:
        if checked(conn, work_id):
            continue
        found = await song_article(wikipedia, track, artist) if artist else None
        if found:
            save(conn, work_id, *found)
            counts["found"] += 1
        else:
            mark_none(conn, work_id)
            counts["none"] += 1
    return counts


def enqueue_missing(conn: sqlite3.Connection) -> int:
    """A `song_notes` job for each researched album with songs not looked up yet; albums you've played first."""
    rows = conn.execute("""
        SELECT a.entity_id, MAX(a.played_at IS NOT NULL) AS played FROM albums a
        WHERE a.status = 'researched' AND a.entity_id IS NOT NULL AND EXISTS (
          SELECT 1 FROM relationships t JOIN relationships pf ON pf.source_id = t.source_id AND pf.type = 'performance_of'
          WHERE t.target_id = a.entity_id AND t.type = 'track_on'
            AND pf.target_id NOT IN (SELECT work_id FROM song_notes))
        GROUP BY a.entity_id""").fetchall()
    n = 0
    for r in rows:
        prio = 2 if r["played"] else 1
        if jobs.enqueue(conn, "song_notes", {"entity_id": r["entity_id"]}, dedupe_key=f"songs:{r['entity_id']}",
                        priority=prio):
            n += 1
    return n
