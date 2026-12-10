"""Research: turn MusicBrainz, Wikipedia and Wikidata data into entities, links and evidence.

Everything the Historian may say comes from rows written here: `claims` are numbered
evidence items, each tied to a `sources` row (URL, licence, cached content).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from typing import Any

from . import facets
from .clients.musicbrainz import MusicBrainzClient, credits_from_release
from .clients.wikipedia import WikidataClient, WikipediaClient

# MusicBrainz relationship types -> Mneme relationship types
REL_TYPES = {
    "instrument": "performer", "vocal": "performer", "performer": "performer",
    "performing orchestra": "performer", "conductor": "conductor",
    "producer": "producer", "co-producer": "producer", "executive producer": "producer",
    "engineer": "engineer", "audio": "engineer", "recording": "engineer", "sound": "engineer",
    "mix": "mixer", "mastering": "mastering", "remixer": "remixer",
    "arranger": "arranger", "orchestrator": "arranger", "instrument arranger": "arranger",
    "vocal arranger": "arranger",
    "composer": "composer", "lyricist": "lyricist", "writer": "composer",
    "design/illustration": "artwork", "design": "artwork", "illustration": "artwork",
    "photography": "artwork", "art direction": "artwork", "graphic design": "artwork",
    "artwork": "artwork", "liner notes": "liner notes",
}
SKIP_SECTIONS = {"track listing", "personnel", "references", "external links", "notes", "sources",
                 "citations", "bibliography", "further reading", "see also", "charts", "certifications",
                 "weekly charts", "year-end charts", "credits", "release history", "footnotes"}
CHUNK_CHARS = 1400
MB_LICENCE = "CC0 (MusicBrainz core data)"
WP_LICENCE = "CC BY-SA 4.0 (Wikipedia)"


def upsert_entity(conn: sqlite3.Connection, kind: str, name: str, mbid: str | None = None,
                  year: int | None = None, extra: dict | None = None) -> int:
    if mbid:
        row = conn.execute("SELECT id FROM entities WHERE mbid = ?", (mbid,)).fetchone()
        if row:
            conn.execute("UPDATE entities SET name = ?, kind = ?, year = COALESCE(?, year), "
                         "updated_at = datetime('now') WHERE id = ?", (name, kind, year, row["id"]))
            return row["id"]
    else:
        row = conn.execute("SELECT id FROM entities WHERE kind = ? AND name = ? AND mbid IS NULL",
                           (kind, name)).fetchone()
        if row:
            return row["id"]
    return conn.execute("INSERT INTO entities (kind, name, mbid, year, extra) VALUES (?, ?, ?, ?, ?)",
                        (kind, name, mbid, year, json.dumps(extra or {}))).lastrowid


def add_source(conn: sqlite3.Connection, kind: str, url: str, title: str, licence: str,
               content: Any = None) -> int:
    body = content if isinstance(content, str) or content is None else json.dumps(content)
    row = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
    if row:
        conn.execute("UPDATE sources SET title = ?, licence = ?, content = ?, retrieved_at = datetime('now') "
                     "WHERE id = ?", (title, licence, body, row["id"]))
        return row["id"]
    return conn.execute("INSERT INTO sources (kind, url, title, licence, content) VALUES (?, ?, ?, ?, ?)",
                        (kind, url, title, licence, body)).lastrowid


def add_rel(conn: sqlite3.Connection, source_id: int, type_: str, target_id: int, role: str | None,
            evidence_id: int | None, begin: str | None = None, end: str | None = None) -> None:
    conn.execute("INSERT OR IGNORE INTO relationships (source_id, type, target_id, role, begin_date, end_date, "
                 "evidence_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (source_id, type_, target_id, role, begin, end, evidence_id))


def add_claim(conn: sqlite3.Connection, entity_id: int, statement: str, source_id: int) -> int:
    return conn.execute("INSERT INTO claims (entity_id, statement, source_id) VALUES (?, ?, ?)",
                        (entity_id, statement, source_id)).lastrowid


def _year(date: str | None) -> int | None:
    return int(date[:4]) if date and date[:4].isdigit() else None


def _join(items: list[str], limit: int = 6) -> str:
    items = list(dict.fromkeys(items))
    if len(items) > limit:
        items = items[:limit] + [f"{len(items) - limit} more"]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def ingest_release(conn: sqlite3.Connection, release: dict[str, Any]) -> int:
    """Store one MusicBrainz release lookup. Returns the release group's entity id."""
    rg = release.get("release-group") or {}
    year = _year(rg.get("first-release-date") or release.get("date"))
    rg_id = upsert_entity(conn, "release_group", rg.get("title") or release["title"], rg.get("id"), year,
                          {"primary_type": rg.get("primary-type"), "secondary_types": rg.get("secondary-types")})
    conn.execute("DELETE FROM claims WHERE entity_id = ?", (rg_id,))  # research is re-runnable
    src = add_source(conn, "musicbrainz", f"https://musicbrainz.org/release/{release['id']}",
                     f"MusicBrainz release: {release.get('title')}", MB_LICENCE, release)

    credit_names = []
    for ac in release.get("artist-credit") or []:
        art = ac.get("artist") or {}
        if art.get("id"):
            a_id = upsert_entity(conn, "artist", art.get("name"), art["id"])
            add_rel(conn, a_id, "artist_of", rg_id, None, src)
            credit_names.append(art.get("name"))
    label = ", ".join(sorted({(li.get("label") or {}).get("name") for li in release.get("label-info") or []
                              if (li.get("label") or {}).get("name")}))
    head = f"“{rg.get('title') or release['title']}” is an album by {_join(credit_names) or 'various artists'}"
    head += f", first released in {year}" if year else ""
    head += f" ({label})." if label else "."
    add_claim(conn, rg_id, head, src)

    tracks = []
    for medium in release.get("media") or []:
        for t in medium.get("tracks") or []:
            rec = t.get("recording") or {}
            if not rec.get("id"):
                continue
            r_id = upsert_entity(conn, "recording", rec.get("title") or t.get("title"), rec["id"])
            add_rel(conn, r_id, "track_on", rg_id, f"{medium.get('position', 1)}-{t.get('position')}", src)
            tracks.append(rec.get("title") or t.get("title"))
            for rel in rec.get("relations") or []:
                work = rel.get("work")
                if rel.get("type") == "performance" and work and work.get("id"):
                    w_id = upsert_entity(conn, "work", work.get("title"), work["id"])
                    add_rel(conn, r_id, "performance_of", w_id, None, src)
                    writers = defaultdict(list)
                    for wrel in work.get("relations") or []:
                        wart = wrel.get("artist") or {}
                        kind = REL_TYPES.get(wrel.get("type"))
                        if wart.get("id") and kind in ("composer", "lyricist"):
                            p_id = upsert_entity(conn, "person", wart.get("name"), wart["id"])
                            add_rel(conn, p_id, kind, w_id, None, src)
                            writers[kind].append(wart.get("name"))
                    if writers:
                        parts = [f"{'music' if k == 'composer' else 'words'} by {_join(v)}" for k, v in writers.items()]
                        add_claim(conn, rg_id, f"“{work.get('title')}”: {'; '.join(parts)}.", src)
    if tracks:
        add_claim(conn, rg_id, f"Track list: {'; '.join(f'{i + 1}. {t}' for i, t in enumerate(tracks))}.", src)

    # Credits: who did what, grouped per person and role so evidence stays readable
    grouped: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for c in credits_from_release(release):
        kind = REL_TYPES.get(c["type"] or "")
        if not kind:
            continue
        p_id = upsert_entity(conn, "person", c["person_name"], c["person_mbid"])
        role = c["role"] or (c["type"] if c["type"] not in ("instrument", "vocal", "performer") else None)
        if c["scope"] == "recording":
            target = conn.execute("SELECT id FROM entities WHERE mbid = ?", (c["scope_mbid"],)).fetchone()
            add_rel(conn, p_id, kind, target["id"] if target else rg_id, role, src)
            grouped[(c["person_name"], kind, role or kind)].append(c["scope_title"])
        else:
            add_rel(conn, p_id, kind, rg_id, role, src)
            grouped[(c["person_name"], kind, role or kind)].append("")
    for (name, kind, role), on in grouped.items():
        on_tracks = [t for t in on if t]
        where = f" on {_join([f'“{t}”' for t in on_tracks])}" if on_tracks and len(on_tracks) < len(tracks) else ""
        whole = " (whole album)" if not on_tracks or len(on_tracks) >= len(tracks) else ""
        add_claim(conn, rg_id, f"{name}: {role}{where}{whole}.", src)

    for rel in release.get("relations") or []:
        place = rel.get("place")
        if place and place.get("id"):
            pl_id = upsert_entity(conn, "studio", place.get("name"), place["id"])
            add_rel(conn, rg_id, rel.get("type", "recorded at").replace(" ", "_"), pl_id, None, src,
                    rel.get("begin"), rel.get("end"))
            when = f" ({rel.get('begin')}{'–' + rel['end'] if rel.get('end') and rel.get('end') != rel.get('begin') else ''})" if rel.get("begin") else ""
            add_claim(conn, rg_id, f"{rel.get('type', 'recorded at').capitalize()} {place.get('name')}{when}.", src)
    facets.ingest_labels_and_places(conn, rg_id, release, src)
    conn.execute("UPDATE entities SET extra = json_set(extra, '$.facets', 1) WHERE id = ?", (rg_id,))
    return rg_id


def chunk_sections(sections: list[dict[str, str]]) -> list[tuple[str, str]]:
    """Split article sections into evidence-sized chunks on paragraph boundaries."""
    out = []
    for s in sections:
        if s["heading"].strip().lower() in SKIP_SECTIONS:
            continue
        buf = ""
        for para in [p.strip() for p in s["text"].split("\n") if p.strip()]:
            if buf and len(buf) + len(para) > CHUNK_CHARS:
                out.append((s["heading"], buf))
                buf = ""
            buf = f"{buf}\n{para}".strip()
        if buf:
            out.append((s["heading"], buf))
    return out


def wikidata_qid(relations: list[dict[str, Any]]) -> str | None:
    for rel in relations or []:
        res = (rel.get("url") or {}).get("resource", "")
        if rel.get("type") == "wikidata" and "/wiki/Q" in res:
            return res.rstrip("/").rsplit("/", 1)[-1]
    return None


def wikipedia_title(relations: list[dict[str, Any]], lang: str = "en") -> str | None:
    for rel in relations or []:
        res = (rel.get("url") or {}).get("resource", "")
        m = re.match(rf"https?://{lang}\.wikipedia\.org/wiki/(.+)", res)
        if m:
            from urllib.parse import unquote
            return unquote(m.group(1)).replace("_", " ")
    return None


async def research_wikipedia(conn: sqlite3.Connection, entity_id: int, relations: list[dict[str, Any]],
                             wikidata: WikidataClient, wikipedia: WikipediaClient,
                             lead_only: bool = False, label: str = "") -> int:
    """Attach Wikipedia text for an entity as evidence. Returns the number of chunks added."""
    title = wikipedia_title(relations)
    qid = wikidata_qid(relations)
    if qid:
        if not label:  # the entity's own article; a band's (label set) must not overwrite the album's id
            conn.execute("UPDATE entities SET wikidata = ? WHERE id = ?", (qid, entity_id))
        if not title:
            ent = await wikidata.entity(qid)
            title = ((ent.get("sitelinks") or {}).get("enwiki") or {}).get("title")
    if not title:
        return 0
    sections = await wikipedia.sections(title)
    if lead_only:
        sections = sections[:1]
    if not sections:
        return 0
    url = f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
    src = add_source(conn, "wikipedia", url, f"Wikipedia: {title}", WP_LICENCE, sections)
    if not lead_only and not label:  # the album's own article: its Personnel list is the lineup
        facets.ingest_personnel(conn, entity_id, sections, src)
    n = 0
    for heading, text in chunk_sections(sections):
        prefix = f"[{label} — {heading}]" if label else f"[{heading}]"
        add_claim(conn, entity_id, f"{prefix} {text}", src)
        conn.execute("INSERT INTO search_text (title, body, entity_id, kind) VALUES (?, ?, ?, 'wikipedia')",
                     (f"{title}: {heading}", text, entity_id))
        n += 1
    return n


async def research_album(conn: sqlite3.Connection, release_mbid: str, mb: MusicBrainzClient,
                         wikidata: WikidataClient, wikipedia: WikipediaClient) -> dict[str, Any]:
    """Full research for one album: MusicBrainz credits, the album's article, the artist's lead."""
    release = await mb.release(release_mbid)
    rg_mbid = (release.get("release-group") or {}).get("id")
    old = conn.execute("SELECT id FROM entities WHERE mbid = ?", (rg_mbid,)).fetchone() if rg_mbid else None
    if old:
        conn.execute("DELETE FROM search_text WHERE entity_id = ?", (old["id"],))
    conn.execute("BEGIN")
    try:
        rg_id = ingest_release(conn, release)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    album_chunks = artist_chunks = 0
    if rg_mbid:
        rg = await mb.release_group(rg_mbid)
        facets.ingest_genres(conn, rg_id, rg.get("genres") or [])
        album_chunks = await research_wikipedia(conn, rg_id, rg.get("relations") or [], wikidata, wikipedia)
    for ac in (release.get("artist-credit") or [])[:1]:
        art = ac.get("artist") or {}
        if art.get("id") and art.get("id") != "89ad4ac3-39f7-470e-963a-56509c546377":  # Various Artists
            artist = await mb.artist(art["id"])
            a_id = conn.execute("SELECT id FROM entities WHERE mbid = ?", (art["id"],)).fetchone()
            if a_id:
                facets.ingest_members(conn, a_id[0], artist)
            artist_chunks = await research_wikipedia(conn, rg_id, artist.get("relations") or [], wikidata,
                                                     wikipedia, lead_only=True, label=art.get("name", "Artist"))
    claims = conn.execute("SELECT COUNT(*) FROM claims WHERE entity_id = ?", (rg_id,)).fetchone()[0]
    return {"entity_id": rg_id, "album_chunks": album_chunks, "artist_chunks": artist_chunks, "claims": claims}
