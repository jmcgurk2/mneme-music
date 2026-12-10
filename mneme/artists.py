"""Artists: the library by artist, each artist's page, and the research behind their bio and story.

- The list: every album artist in the library, researched or not. Researched albums name their artist through
  MusicBrainz (an artist entity, with a page); others only have Music Assistant's artist text, which is matched
  to a known artist by name where it can be.
- The bio: the opening of the artist's Wikipedia article, shown with its licence.
- The story: written overnight by the historian from the artist's whole article and the members' biographies,
  with the same citations and checks as an album's (stored as the artist's dossier).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from typing import Any

from . import explorer, headshots, jobs, library
from .clients.musicbrainz import MusicBrainzClient
from .clients.wikipedia import WikidataClient, WikipediaClient
from .research import WP_LICENCE, add_claim, add_source, chunk_sections
from .stories import SKIP_MORE, article_title

log = logging.getLogger(__name__)

VARIOUS = "89ad4ac3-39f7-470e-963a-56509c546377"   # MusicBrainz's "Various Artists"
BIO_CHARS = 1600
ARTICLE_CHARS = 26000                               # the artist's own article (the writer's main evidence)
MEMBER_LIMIT, MEMBER_CHARS = 6, 1800                # the members' biographies, a passage each
RESEARCH_PRIORITY, STORY_PRIORITY = 1, 1            # after albums' research and rewrites


def fold(text: str | None) -> str:
    return library._fold(text)


def key(name: str | None) -> str:
    return library.artist_key(name)


def _credits(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Each artist entity credited as the artist of an album in the library, with that album."""
    return conn.execute("""
        SELECT e.id, e.name, e.extra, e.mbid, a.id AS album, a.single, a.play_rank
        FROM albums a JOIN relationships r ON r.target_id = a.entity_id AND r.type = 'artist_of'
        JOIN entities e ON e.id = r.source_id
        WHERE e.kind IN ('artist', 'person') AND (e.mbid IS NULL OR e.mbid != ?)""", (VARIOUS,)).fetchall()


def _owned(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """The library's album artists by name key. Records that share a name ('Eagles' and a stray 'The Eagles'
    made from one album's credit) are one artist: the researched record (with a MusicBrainz id, then the most
    albums) speaks for it, and its page gathers every album of all of them."""
    groups: dict[str, dict[int, dict[str, Any]]] = {}
    for r in _credits(conn):
        ent = groups.setdefault(key(r["name"]), {}).setdefault(
            r["id"], {"id": r["id"], "name": r["name"], "extra": r["extra"], "mbid": r["mbid"], "albums": {}})
        ent["albums"][r["album"]] = r["single"]
    out = {}
    for k, ents in groups.items():
        lead = max(ents.values(), key=lambda e: (e["mbid"] is not None, len(e["albums"]), -e["id"]))
        albums: dict[int, int] = {}
        for e in ents.values():
            albums |= e["albums"]
        out[k] = lead | {"ids": sorted(ents), "albums": sum(1 for v in albums.values() if not v)}
    return out


def directory(conn: sqlite3.Connection, q: str = "") -> dict[str, Any]:
    """Every album artist in the library, A-Z, with photos and how many albums and singles each has."""
    out: dict[str, dict[str, Any]] = {}
    for k, r in _owned(conn).items():
        out[k] = {"id": r["id"], "name": r["name"], "albums": r["albums"], "singles": 0,
                  "face": headshots.face_url(r["extra"], r["id"]), "initials": explorer.initials(r["name"])}
    # albums not researched yet, and singles: by Music Assistant's artist text
    for r in conn.execute("SELECT artist, single, COUNT(*) n FROM albums WHERE entity_id IS NULL GROUP BY artist, single"):
        _add_by_name(out, r["artist"], "singles" if r["single"] else "albums", r["n"])
    for r in conn.execute("SELECT artist, COUNT(*) n FROM library_tracks GROUP BY artist"):
        _add_by_name(out, r["artist"], "singles", r["n"])
    items = list(out.values())
    if q.strip():
        want = fold(q)
        items = [a for a in items if want in fold(a["name"])]
    for a in items:
        a["letter"] = library.sort_letter(a["name"])
        a["sort"] = _sort_name(a["name"])
    items.sort(key=lambda a: (a["letter"] != "#", a["sort"]))
    return {"artists": items, "letters": sorted({a["letter"] for a in items}), "total": len(items)}


def _add_by_name(out: dict, artist: str | None, what: str, n: int) -> None:
    name = (artist or "").strip()
    if not name or fold(name) in ("various artists", "various") or library.untagged(name):
        return
    k = key(name)
    if k not in out:  # known only by name: show it the way it's usually written ('Eagles, The' as 'The Eagles')
        shown = f"The {name[:-5]}" if name.lower().endswith(", the") else name
        out[k] = {"id": None, "name": shown, "albums": 0, "singles": 0, "face": None,
                  "initials": explorer.initials(shown)}
    out[k][what] += n


def _sort_name(name: str) -> str:
    n = name.strip()
    return (n[4:] if n.lower().startswith("the ") and len(n) > 4 else n).lower()


def name_index(conn: sqlite3.Connection) -> dict[str, int]:
    """The library's known artists by name key, to link Music Assistant's artist text to their pages."""
    return {k: r["id"] for k, r in _owned(conn).items()}


def find_by_name(conn: sqlite3.Connection, name: str) -> int | None:
    """The artist entity for Music Assistant's artist text, when one of the library's artists has that name."""
    return name_index(conn).get(key(name))


def lead_for(conn: sqlite3.Connection, entity_id: int) -> int:
    """The record that speaks for an artist known by several ('The Eagles' -> 'Eagles')."""
    owned = _owned(conn)
    for r in owned.values():
        if entity_id in r["ids"]:
            return r["id"]
    ent = conn.execute("SELECT name FROM entities WHERE id = ? AND kind IN ('artist', 'person')", (entity_id,)).fetchone()
    lead = owned.get(key(ent["name"])) if ent else None  # a record made from a credit ('The Eagles', arranger)
    return lead["id"] if lead else entity_id


# --- the artist's page -----------------------------------------------------------------------------------
def page(conn: sqlite3.Connection, entity_id: int | None, name: str | None = None) -> dict[str, Any] | None:
    """Everything on an artist's page. An artist Mneme hasn't researched yet (no entity) gets the library part."""
    ent = None
    if entity_id is not None:
        ent = conn.execute("SELECT id, name, kind, extra, mbid, wikidata FROM entities WHERE id = ? "
                           "AND kind IN ('artist', 'person')", (entity_id,)).fetchone()
        if ent is None:
            return None
        name = ent["name"]
    if not name:
        return None
    names = {key(name)}
    albums, seen = [], set()
    if ent is not None:  # researched albums credited to this artist, or to another record of the same name
        ids = (_owned(conn).get(key(name)) or {}).get("ids") or [ent["id"]]
        for r in conn.execute(f"""
            SELECT DISTINCT a.* FROM albums a JOIN relationships r ON r.target_id = a.entity_id AND r.type = 'artist_of'
            WHERE r.source_id IN ({",".join("?" * len(ids))})""", ids):
            if r["id"] not in seen:
                albums.append(dict(r)); seen.add(r["id"])
    for r in conn.execute("SELECT * FROM albums WHERE entity_id IS NULL"):  # not researched: match the artist text
        if r["id"] not in seen and key(r["artist"]) in names:
            albums.append(dict(r)); seen.add(r["id"])
    albums.sort(key=lambda a: (a["year"] or 9999, a["name"].lower()))
    singles = [dict(r) for r in conn.execute("SELECT * FROM library_tracks ORDER BY year IS NULL, year, name")
               if key(r["artist"]) in names or (r["album_id"] in seen)]
    out: dict[str, Any] = {
        "id": ent["id"] if ent else None, "name": name, "initials": explorer.initials(name),
        "albums": [a for a in albums if not a["single"]],
        "singles": singles, "members": [], "bio": None, "story": None, "elsewhere": [], "other_albums": [],
        "face": None, "credit": None, "mbid": None, "wikidata": None, "researched": False,
    }
    if ent is None:
        return out
    extra = json.loads(ent["extra"] or "{}")
    out.update(face=headshots.face_url(ent["extra"], ent["id"]), credit=headshots.credit(conn, ent["id"]),
               mbid=ent["mbid"], wikidata=ent["wikidata"], bio=extra.get("bio"),
               researched=bool(extra.get("artist_researched")), kind=ent["kind"])
    out["members"] = [dict(r) | {"face": headshots.face_url(r["extra"], r["id"]), "initials": explorer.initials(r["name"])}
                      for r in conn.execute("""
        SELECT p.id, p.name, p.extra, r.role, r.begin_date, r.end_date FROM relationships r
        JOIN entities p ON p.id = r.source_id WHERE r.target_id = ? AND r.type = 'member_of'
        ORDER BY r.begin_date IS NULL, r.begin_date, p.name""", (ent["id"],))]
    # merge a member listed twice (two spells in the band) into one line
    merged: dict[int, dict[str, Any]] = {}
    for m in out["members"]:
        if m["id"] in merged:
            had = merged[m["id"]]
            had["role"] = had["role"] or m["role"]
            had["end_date"] = None if not m["end_date"] or not had["end_date"] else max(had["end_date"], m["end_date"])
        else:
            merged[m["id"]] = m
    out["members"] = list(merged.values())
    known = explorer.person(conn, ent["id"]) or {"albums": []}
    out["other_albums"] = [a for a in known["albums"] if not a["owned"] and "Artist" in a["roles"]]
    out["elsewhere"] = [a for a in known["albums"] if a["owned"] and "Artist" not in a["roles"]]
    notes = conn.execute("SELECT body, status FROM dossiers WHERE entity_id = ? AND length = 'full'",
                         (ent["id"],)).fetchone()
    if notes and notes["status"] in ("draft", "approved"):
        out["story"] = explorer.render_notes(notes["body"])
        out["story_status"] = notes["status"]
    return out


# --- research -----------------------------------------------------------------------------------------------
async def research(conn: sqlite3.Connection, entity_id: int, mb: MusicBrainzClient, wikidata: WikidataClient,
                   wikipedia: WikipediaClient) -> dict[str, int]:
    """Read the artist's Wikipedia article (the bio and most of the evidence) and the members' biographies."""
    ent = conn.execute("SELECT id, name, mbid FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if ent is None or not ent["mbid"]:
        raise ValueError(f"artist {entity_id} has no MusicBrainz id")
    info = await mb.artist(ent["mbid"])
    # start again if this runs twice
    old = [r[0] for r in conn.execute("SELECT DISTINCT source_id FROM claims WHERE entity_id = ?", (entity_id,))]
    if old:
        conn.execute(f"DELETE FROM claims WHERE entity_id = ? AND source_id IN ({','.join('?' * len(old))})",
                     (entity_id, *old))
    counts = {"facts": 0, "article": 0, "members": 0}
    # MusicBrainz: when and where
    facts = []
    life = info.get("life-span") or {}
    kind = (info.get("type") or "").lower()
    if life.get("begin"):
        facts.append(f"{ent['name']} {'formed' if kind == 'group' else 'was born'} in {life['begin'][:4]}"
                     + (f" in {(info.get('begin-area') or info.get('area') or {}).get('name')}"
                        if (info.get("begin-area") or info.get("area") or {}).get("name") else "") + ".")
    if life.get("ended") and life.get("end"):
        facts.append(f"{ent['name']} {'broke up' if kind == 'group' else 'died'} in {life['end'][:4]}.")
    if facts:
        src = add_source(conn, "musicbrainz", f"https://musicbrainz.org/artist/{ent['mbid']}",
                         f"MusicBrainz: {ent['name']}", "CC0 (MusicBrainz)")
        for f in facts:
            add_claim(conn, entity_id, f, src)
        counts["facts"] = len(facts)
    bio = None
    title = await article_title(info.get("relations") or [], wikidata)
    if title:
        sections = await wikipedia.sections(title)
        url = f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
        lead = sections[0]["text"] if sections else ""
        bio = {"text": _clip(lead, BIO_CHARS), "url": url, "title": title}
        src = add_source(conn, "wikipedia", url, f"Wikipedia: {title}", WP_LICENCE, sections)
        used = 0
        keep = [s for s in sections if s["heading"].strip().lower() not in SKIP_MORE]
        for heading, text in chunk_sections(keep):
            if used + len(text) > ARTICLE_CHARS:
                break
            add_claim(conn, entity_id, f"[{ent['name']} — {heading}] {text}", src)
            used += len(text)
            counts["article"] += 1
    # members: the opening of each biography (who they are, where they came from)
    members = conn.execute("""
        SELECT p.id, p.name, p.mbid, MIN(r.begin_date) AS b FROM relationships r JOIN entities p ON p.id = r.source_id
        WHERE r.target_id = ? AND r.type = 'member_of' AND p.mbid IS NOT NULL
        GROUP BY p.id ORDER BY b IS NULL, b LIMIT ?""", (entity_id, MEMBER_LIMIT)).fetchall()
    for m in members:
        minfo = await mb.artist(m["mbid"])
        mtitle = await article_title(minfo.get("relations") or [], wikidata)
        if not mtitle:
            continue
        msections = await wikipedia.sections(mtitle)
        murl = f"https://en.wikipedia.org/wiki/{mtitle.replace(' ', '_')}"
        msrc = add_source(conn, "wikipedia_context", murl, f"Wikipedia: {mtitle}", WP_LICENCE, msections)
        picked = [s for s in msections[:3] if s["heading"].strip().lower() not in SKIP_MORE]
        text = _clip(" ".join(s["text"] for s in picked), MEMBER_CHARS)
        if text:
            add_claim(conn, entity_id, f"[{m['name']} — Biography] {text}", msrc)
            counts["members"] += 1
    conn.execute("UPDATE entities SET extra = json_set(COALESCE(extra, '{}'), '$.artist_researched', 1"
                 + (", '$.bio', json(?)" if bio else "") + ") WHERE id = ?",
                 ((json.dumps(bio), entity_id) if bio else (entity_id,)))
    return counts


def _clip(text: str, limit: int) -> str:
    """Whole sentences up to about `limit` characters."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[:end + 1] if end > limit // 3 else cut.rsplit(" ", 1)[0] + "…"


def enqueue_research(conn: sqlite3.Connection) -> int:
    """Artists in the library not yet researched, the most played first."""
    n = 0
    rows = conn.execute("""
        SELECT e.id, MIN(COALESCE(a.play_rank, 1e9)) AS rank FROM albums a
        JOIN relationships r ON r.target_id = a.entity_id AND r.type = 'artist_of'
        JOIN entities e ON e.id = r.source_id
        WHERE e.mbid IS NOT NULL AND e.mbid != ? AND json_extract(e.extra, '$.artist_researched') IS NULL
        GROUP BY e.id ORDER BY rank""", (VARIOUS,)).fetchall()
    for r in rows:
        if jobs.enqueue(conn, "research_artist", {"entity_id": r["id"]}, dedupe_key=f"artist:{r['id']}",
                        priority=RESEARCH_PRIORITY):
            n += 1
    return n


def hurry(conn: sqlite3.Connection, entity_id: int) -> None:
    """Someone opened the page: read about the artist now (the story still waits for the overnight window)."""
    extra = conn.execute("SELECT json_extract(extra, '$.artist_researched') FROM entities WHERE id = ?",
                         (entity_id,)).fetchone()
    if extra and extra[0]:
        return
    jobs.enqueue(conn, "research_artist", {"entity_id": entity_id}, dedupe_key=f"artist:{entity_id}",
                 priority=jobs.URGENT - 1)
    conn.execute("UPDATE jobs SET priority = MAX(priority, ?) WHERE dedupe_key = ? AND status = 'queued'",
                 (jobs.URGENT - 1, f"artist:{entity_id}"))
