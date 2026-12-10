"""Read models for the explorer pages: albums, tracks, credits, people, notes."""

from __future__ import annotations

import html
import json
import re
import sqlite3
from collections import defaultdict
from typing import Any

from . import headshots, historian

ROLE_ORDER = ["artist_of", "member_of", "performer", "composer", "lyricist", "producer", "arranger", "conductor",
              "engineer", "mixer", "mastering", "artwork", "liner notes"]
ROLE_LABEL = {"artist_of": "Artist", "member_of": "Band member", "performer": "Performer", "composer": "Composer", "lyricist": "Lyricist",
              "producer": "Producer", "arranger": "Arranger", "conductor": "Conductor", "engineer": "Engineer",
              "mixer": "Mix", "mastering": "Mastering", "artwork": "Artwork", "liner notes": "Liner notes"}


# Every credit, tied to every album it applies to: direct album credits; recording credits on each album the
# recording appears on; song (work) credits on each album with a recording of the song; and band members on
# the band's albums from the years they were in it. Columns: who, type, role, album, track (or NULL).
CREDITS_SQL = """
  SELECT r.source_id AS who, r.type, r.role, r.target_id AS album, NULL AS track
    FROM relationships r JOIN entities t ON t.id = r.target_id AND t.kind = 'release_group'
  UNION ALL
  SELECT r.source_id, r.type, r.role, x.target_id, t.name
    FROM relationships r JOIN entities t ON t.id = r.target_id AND t.kind = 'recording'
    JOIN relationships x ON x.source_id = t.id AND x.type = 'track_on'
  UNION ALL
  SELECT r.source_id, r.type, r.role, x2.target_id, rec.name
    FROM relationships r JOIN entities w ON w.id = r.target_id AND w.kind = 'work'
    JOIN relationships x1 ON x1.target_id = w.id AND x1.type = 'performance_of'
    JOIN relationships x2 ON x2.source_id = x1.source_id AND x2.type = 'track_on'
    JOIN entities rec ON rec.id = x1.source_id
  UNION ALL
  SELECT m.source_id, 'member_of', COALESCE(m.role, 'member of ' || band.name), ao.target_id, NULL
    FROM relationships m JOIN entities band ON band.id = m.target_id
    JOIN relationships ao ON ao.source_id = m.target_id AND ao.type = 'artist_of'
    JOIN entities alb ON alb.id = ao.target_id
    WHERE m.type = 'member_of' AND (alb.year IS NULL OR (
      (m.begin_date IS NULL OR CAST(substr(m.begin_date, 1, 4) AS INTEGER) <= alb.year) AND
      (m.end_date IS NULL OR CAST(substr(m.end_date, 1, 4) AS INTEGER) >= alb.year)))
      -- with no dates, trust the album's own Personnel list when it has one
      AND (m.begin_date IS NOT NULL OR IFNULL(json_extract(alb.extra, '$.personnel'), 0) = 0
           OR EXISTS (SELECT 1 FROM relationships x WHERE x.source_id = m.source_id AND x.target_id = alb.id))
"""


def initials(name: str) -> str:
    parts = [w for w in re.split(r"[\s\-]+", name or "") if w and w[0].isalnum()]
    return "".join(p[0] for p in parts[:2]).upper() or "?"


def albums(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("""
        SELECT e.id, e.name, e.year,
          (SELECT a.name FROM relationships r JOIN entities a ON a.id = r.source_id
             WHERE r.target_id = e.id AND r.type = 'artist_of' LIMIT 1) AS artist,
          (SELECT status FROM dossiers d WHERE d.entity_id = e.id AND d.length = 'short') AS notes
        FROM entities e WHERE e.kind = 'release_group'
          AND EXISTS (SELECT 1 FROM library_items li WHERE li.entity_id = e.id)
        ORDER BY artist COLLATE NOCASE, e.year""").fetchall()
    return [dict(r) for r in rows]


def album(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any] | None:
    ent = conn.execute("SELECT id, name, year, mbid, extra FROM entities WHERE id = ? AND kind = 'release_group'",
                       (entity_id,)).fetchone()
    if ent is None:
        return None
    artists = [dict(r) | {"face": headshots.face_url(r["extra"], r["id"])} for r in conn.execute(
        "SELECT DISTINCT a.id, a.name, a.extra FROM relationships r JOIN entities a ON a.id = r.source_id "
        "WHERE r.target_id = ? AND r.type = 'artist_of'", (entity_id,))]
    tracks = []
    for r in conn.execute(
            "SELECT t.id, t.name, r.role AS pos FROM relationships r JOIN entities t ON t.id = r.source_id "
            "WHERE r.target_id = ? AND r.type = 'track_on'", (entity_id,)):
        disc, _, num = (r["pos"] or "1-0").partition("-")
        tracks.append({"id": r["id"], "title": r["name"], "disc": int(disc or 1), "n": int(num or 0)})
    tracks.sort(key=lambda t: (t["disc"], t["n"]))
    discs = len({t["disc"] for t in tracks})
    track_ids = [t["id"] for t in tracks]

    # who did what, on the album or on its tracks
    people: dict[int, dict[str, Any]] = {}
    for r in conn.execute(
            f"SELECT p.id, p.name, p.kind, p.extra, c.type, c.role, c.track FROM ({CREDITS_SQL}) c "
            f"JOIN entities p ON p.id = c.who WHERE p.kind IN ('person', 'artist') AND c.type != 'artist_of' "
            f"AND c.album = ?", (entity_id,)):
        p = people.setdefault(r["id"], {"id": r["id"], "name": r["name"], "initials": initials(r["name"]),
                                        "face": headshots.face_url(r["extra"], r["id"]),
                                        "roles": defaultdict(set), "kinds": set()})
        label = r["role"] or ROLE_LABEL.get(r["type"], r["type"])
        if r["type"] in ("composer", "lyricist") and not r["role"]:
            label = ROLE_LABEL[r["type"]]
        elif r["type"] == "member_of":  # "Band member: lead vocals, guitar" when MusicBrainz says what they play
            label = ROLE_LABEL["member_of"] + (f": {r['role']}" if r["role"] and not r["role"].startswith("member of") else "")
        p["roles"][label].add(r["track"] or "")
        p["kinds"].add(r["type"])
    credits = []
    for p in people.values():
        roles = []
        for label, ons in sorted(p["roles"].items()):
            named = sorted(o for o in ons if o)
            whole = "" in ons or len(named) >= max(1, len(tracks) - 1)
            roles.append({"label": label, "on": [] if whole else named})
        rank = min((ROLE_ORDER.index(k) if k in ROLE_ORDER else 99) for k in p["kinds"])
        credits.append({**{k: v for k, v in p.items() if k not in ("roles", "kinds")}, "roles": roles,
                        "rank": rank, "breadth": sum(len(r["on"]) or len(tracks) for r in roles)})
    credits.sort(key=lambda c: (c["rank"], -c["breadth"], c["name"]))

    notes = {r["length"]: dict(r) for r in conn.execute(
        "SELECT length, body, status, model, created_at FROM dossiers WHERE entity_id = ?", (entity_id,))}
    _, mapping = historian.build_evidence(conn, entity_id)
    sources = []
    for n, cid in mapping.items():
        r = conn.execute("SELECT c.statement, s.url, s.kind, s.licence FROM claims c JOIN sources s "
                         "ON s.id = c.source_id WHERE c.id = ?", (cid,)).fetchone()
        sources.append({"n": n, **dict(r)})
    studios = [r[0] for r in conn.execute(
        "SELECT s.name FROM relationships r JOIN entities s ON s.id = r.target_id "
        "WHERE r.source_id = ? AND s.kind = 'studio'", (entity_id,))]
    copies = [dict(r) for r in conn.execute("SELECT ma_uri, path FROM library_items WHERE entity_id = ?", (entity_id,))]
    extra = json.loads(ent["extra"] or "{}")
    works = track_works(conn, track_ids)
    from .songs import with_notes
    noted = with_notes(conn, list(works.values()))
    for t in tracks:
        t["work_id"] = works.get(t["id"])
        t["song_notes"] = t["work_id"] in noted
    return {**album_facets(conn, entity_id), "id": ent["id"], "name": ent["name"], "year": ent["year"], "mbid": ent["mbid"], "artists": artists,
            "tracks": tracks, "discs": discs, "credits": credits, "notes": notes, "sources": sources,
            "studios": studios, "copies": copies, "category": extra.get("test_category"),
            "identity": (extra.get("identity") or {}).get("method")}


def person(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any] | None:
    p = conn.execute("SELECT id, name, kind, extra, wikidata, mbid FROM entities WHERE id = ? AND kind IN ('person', 'artist')",
                     (entity_id,)).fetchone()
    if p is None:
        return None
    by_album: dict[int, dict[str, Any]] = {}
    for r in conn.execute(f"SELECT type, role, album FROM ({CREDITS_SQL}) WHERE who = ?", (entity_id,)):
        a = by_album.setdefault(r["album"], {"roles": set()})
        a["roles"].add(ROLE_LABEL[r["type"]] if r["type"] in ("composer", "lyricist", "member_of", "artist_of")
                       else (r["role"] or ROLE_LABEL.get(r["type"], r["type"])))
    albums_out = []
    for aid, info in by_album.items():
        a = conn.execute("SELECT id, name, year FROM entities WHERE id = ?", (aid,)).fetchone()
        owned = conn.execute("SELECT 1 FROM library_items WHERE entity_id = ?", (aid,)).fetchone() is not None
        albums_out.append({"id": a["id"], "name": a["name"], "year": a["year"], "owned": owned,
                           "roles": sorted(info["roles"])})
    albums_out.sort(key=lambda a: (a["year"] or 9999, a["name"]))
    return {"id": p["id"], "name": p["name"], "kind": p["kind"], "initials": initials(p["name"]), "albums": albums_out,
            "face": headshots.face_url(p["extra"], p["id"]), "credit": headshots.credit(conn, p["id"]),
            "wikidata": p["wikidata"], "mbid": p["mbid"]}


CITE = re.compile(r"\[E(\d+)\]")


STORY_SECTIONS = ("the story", "the songs")


def split_notes(body: str) -> tuple[str, str]:
    """A write-up in two parts: the background stories ("The story", "The songs") and the notes,
    the official write-up (recording, who played, reception, what to listen for)."""
    story, notes, into_story = [], [], True
    for b in historian.blocks(body or ""):
        if b.startswith("#"):
            into_story = b.lstrip("#").strip().lower() in STORY_SECTIONS
        (story if into_story else notes).append(b)
    return "\n\n".join(story), "\n\n".join(notes)


def render_parts(body: str) -> tuple[str, str]:
    story, notes = split_notes(body)
    return render_notes(story), render_notes(notes)


def render_notes(body: str) -> str:
    """Minimal Markdown (headings, paragraphs, *italic*, **bold**) with [E#] turned into source links."""
    def inline(b: str) -> str:
        t = html.escape(b)
        t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
        t = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"<em>\1</em>", t)
        # the space before a citation goes too, so hiding citations leaves no gap before punctuation
        return re.sub(r"\s*\[E(\d+)\]", lambda m: f"<sup><a class='cite' href='#src-{m.group(1)}'>{m.group(1)}</a></sup>", t)

    out, items = [], []
    def close_list() -> None:
        if items:
            out.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
            items.clear()
    for b in historian.blocks(body or ""):
        if re.match(r"[-*] ", b):
            items.append(inline(b[2:].strip()))
            continue
        close_list()
        if b.startswith("#"):
            out.append(f"<h3>{html.escape(b.lstrip('#').strip())}</h3>")
        else:
            out.append(f"<p>{inline(b)}</p>")
    close_list()
    return "\n".join(out)


def fold(text: str) -> str:
    """Lower-case letters and digits only, for loose title matching."""
    import unicodedata
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def track(conn: sqlite3.Connection, album_id: int, track_id: int) -> dict[str, Any] | None:
    r = conn.execute("SELECT t.name, r.role FROM relationships r JOIN entities t ON t.id = r.source_id "
                     "WHERE r.source_id = ? AND r.target_id = ? AND r.type = 'track_on'", (track_id, album_id)).fetchone()
    if r is None:
        return None
    disc, _, num = (r["role"] or "1-0").partition("-")
    return {"title": r["name"], "disc": int(disc or 1), "n": int(num or 0)}


def match_album(conn: sqlite3.Connection, uri: str | None, name: str | None, artists: list[str]) -> int | None:
    """The Mneme album for something Music Assistant is playing: by library URI, then by title and artist."""
    if uri:
        row = conn.execute("SELECT entity_id FROM library_items WHERE ma_uri = ?", (uri,)).fetchone()
        if row:
            return row[0]
    if not name:
        return None
    wanted, who = fold(name), {fold(a) for a in artists}
    for a in albums(conn):
        if fold(a["name"]) == wanted and (not who or fold(a["artist"] or "") in who or not a["artist"]):
            return a["id"]
    return None


def fts_query(q: str) -> str:
    """Turn what someone typed into a safe FTS5 query: every word must appear, the last may be a prefix."""
    words = re.findall(r"[\w']+", q)
    if not words:
        return ""
    parts = ['"' + w.replace('"', "") + '"' for w in words]
    parts[-1] += "*"
    return " ".join(parts)


def search(conn: sqlite3.Connection, q: str, limit: int = 30) -> dict[str, list[dict[str, Any]]]:
    """Albums and people by name, plus passages from notes and Wikipedia that mention the words."""
    like = f"%{q.strip()}%"
    found_albums = [a for a in albums(conn) if q.strip().lower() in (a["name"] + " " + (a["artist"] or "")).lower()]
    people = [dict(r) | {"initials": initials(r["name"]), "face": headshots.face_url(r["extra"], r["id"])}
              for r in conn.execute(
        "SELECT p.id, p.name, p.kind, p.extra, COUNT(r.id) AS links FROM entities p JOIN relationships r ON r.source_id = p.id "
        "WHERE p.kind IN ('person', 'artist') AND p.name LIKE ? GROUP BY p.id ORDER BY links DESC LIMIT ?",
        (like, limit))]
    things = [dict(r) for r in conn.execute(
        "SELECT id, name, kind FROM entities WHERE kind IN ('label', 'genre', 'studio', 'work') AND name LIKE ? "
        "ORDER BY CASE kind WHEN 'genre' THEN 0 WHEN 'label' THEN 1 WHEN 'studio' THEN 2 ELSE 3 END, length(name), name "
        "LIMIT ?", (like, limit))]
    for t in things:
        t["href"] = f"/song/{t['id']}" if t["kind"] == "work" else f"/{t['kind']}/{t['id']}"
        t["what"] = {"work": "Song", "label": "Label", "genre": "Genre", "studio": "Place"}[t["kind"]]
    passages: list[dict[str, Any]] = []
    match = fts_query(q)
    if match:
        seen = set()
        for r in conn.execute(
                "SELECT s.entity_id, s.kind, s.title, snippet(search_text, 1, '\x02', '\x03', '…', 18) AS snip, "
                "e.name AS album, e.kind AS ekind FROM search_text s JOIN entities e ON e.id = s.entity_id "
                "WHERE search_text MATCH ? ORDER BY rank LIMIT ?", (match, limit * 2)):
            key = (r["entity_id"], r["kind"])
            if key in seen or len(passages) >= limit:
                continue
            seen.add(key)
            snip = html.escape(CITE.sub("", r["snip"])).replace("\x02", "<mark>").replace("\x03", "</mark>")
            href = f"/album/{r['entity_id']}" if r["ekind"] == "release_group" else f"/person/{r['entity_id']}"
            passages.append({"href": href, "album": r["album"], "snippet": snip,
                             "source": "Mneme notes" if r["kind"] == "dossier" else f"Wikipedia · {r['title']}"})
    return {"albums": found_albums, "people": people, "things": things, "passages": passages}


def track_credits(conn: sqlite3.Connection, album_id: int, disc: int | None, number: int | None,
                  title: str | None = None) -> dict[str, Any] | None:
    """The recording at a disc and track position (or by title) and everyone credited on it or its song."""
    rec = None
    if number:
        rec = conn.execute("SELECT t.id, t.name FROM relationships r JOIN entities t ON t.id = r.source_id "
                           "WHERE r.target_id = ? AND r.type = 'track_on' AND r.role = ?",
                           (album_id, f"{disc or 1}-{number}")).fetchone()
    if rec is None and title:
        for r in conn.execute("SELECT t.id, t.name FROM relationships r JOIN entities t ON t.id = r.source_id "
                              "WHERE r.target_id = ? AND r.type = 'track_on'", (album_id,)):
            if fold(r["name"]) == fold(title):
                rec = r
                break
    if rec is None:
        return None
    people: dict[int, dict[str, Any]] = {}
    for r in conn.execute("""
        SELECT p.id, p.name, p.extra, r.type, r.role FROM relationships r JOIN entities p ON p.id = r.source_id
        WHERE p.kind IN ('person', 'artist') AND (r.target_id = :rec OR r.target_id IN
          (SELECT target_id FROM relationships WHERE source_id = :rec AND type = 'performance_of'))""",
                          {"rec": rec["id"]}):
        p = people.setdefault(r["id"], {"id": r["id"], "name": r["name"], "initials": initials(r["name"]),
                                        "face": headshots.face_url(r["extra"], r["id"]), "roles": [], "rank": 99})
        for part in (r["role"] or ROLE_LABEL.get(r["type"], r["type"])).split(","):
            part = part.strip()
            if part and part not in p["roles"]:
                p["roles"].append(part)
        p["rank"] = min(p["rank"], ROLE_ORDER.index(r["type"]) if r["type"] in ROLE_ORDER else 50)
    out = sorted(people.values(), key=lambda p: (p["rank"], p["name"]))
    work = conn.execute("SELECT target_id FROM relationships WHERE source_id = ? AND type = 'performance_of' LIMIT 1",
                        (rec["id"],)).fetchone()
    from .songs import with_notes
    song_id = work[0] if work else None
    return {"recording_id": rec["id"], "title": rec["name"], "people": out, "song_id": song_id,
            "song_notes": bool(song_id and with_notes(conn, [song_id]))}


# --- facets: labels, genres, studios, eras, songs ---------------------------
FACET_KINDS = {"label": ("released_by",), "genre": ("has_genre",), "studio": ("recorded_at", "mixed_at", "mastered_at")}
PLACE_VERB = {"recorded_at": "recorded", "mixed_at": "mixed", "mastered_at": "mastered"}


def _album_rows(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    out = {}
    for r in conn.execute(f"""
        SELECT e.id, e.name, e.year,
          (SELECT a.name FROM relationships r JOIN entities a ON a.id = r.source_id
             WHERE r.target_id = e.id AND r.type = 'artist_of' LIMIT 1) AS artist,
          EXISTS (SELECT 1 FROM library_items li WHERE li.entity_id = e.id) AS owned,
          (SELECT status FROM dossiers d WHERE d.entity_id = e.id AND d.length = 'short') AS notes
        FROM entities e WHERE e.id IN ({marks})""", ids):
        out[r["id"]] = dict(r)
    return out


def top_people(conn: sqlite3.Connection, album_ids: list[int], limit: int = 16, exclude_artists: bool = False) -> list[dict[str, Any]]:
    """People credited on the most of these albums (on the album or any of its tracks)."""
    if not album_ids:
        return []
    marks = ",".join("?" * len(album_ids))
    rows = conn.execute(f"""
        WITH tracks AS (SELECT source_id AS rec, target_id AS album FROM relationships
                        WHERE type = 'track_on' AND target_id IN ({marks})),
        credits AS (
          SELECT r.source_id AS who, r.target_id AS album FROM relationships r
            WHERE r.target_id IN ({marks}) {"AND r.type != 'artist_of'" if exclude_artists else ""}
          UNION SELECT r.source_id, t.album FROM relationships r JOIN tracks t ON t.rec = r.target_id)
        SELECT p.id, p.name, p.extra, COUNT(DISTINCT c.album) AS albums
        FROM credits c JOIN entities p ON p.id = c.who AND p.kind IN ('person', 'artist')
        GROUP BY p.id HAVING albums >= 2 ORDER BY albums DESC, p.name LIMIT ?""",
                        (*album_ids, *album_ids, limit)).fetchall()
    return [{"id": r["id"], "name": r["name"], "initials": initials(r["name"]), "albums": r["albums"],
             "face": headshots.face_url(r["extra"], r["id"])} for r in rows]


def facet(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any] | None:
    """A label, genre or studio: its albums, the people found there most, and neighbouring genres."""
    ent = conn.execute("SELECT id, name, kind, mbid FROM entities WHERE id = ? AND kind IN ('label', 'genre', 'studio')",
                       (entity_id,)).fetchone()
    if ent is None:
        return None
    types = FACET_KINDS[ent["kind"]]
    links = conn.execute(f"SELECT source_id, type, role FROM relationships WHERE target_id = ? "
                         f"AND type IN ({','.join('?' * len(types))})", (entity_id, *types)).fetchall()
    detail: dict[int, set[str]] = defaultdict(set)
    for l in links:
        if ent["kind"] == "label" and l["role"]:
            detail[l["source_id"]].add(l["role"])
        elif ent["kind"] == "studio":
            detail[l["source_id"]].add(PLACE_VERB.get(l["type"], l["type"]))
        else:
            detail[l["source_id"]]
    albums = _album_rows(conn, list(detail))
    rows = sorted(({**albums[a], "detail": ", ".join(sorted(detail[a]))} for a in detail if a in albums),
                  key=lambda a: (a["year"] or 9999, a["name"]))
    related = []
    if ent["kind"] == "genre" and rows:
        ids = [a["id"] for a in rows]
        related = [dict(r) for r in conn.execute(f"""
            SELECT g.id, g.name, COUNT(*) AS n FROM relationships r JOIN entities g ON g.id = r.target_id
            WHERE r.type = 'has_genre' AND r.source_id IN ({','.join('?' * len(ids))}) AND g.id != ?
            GROUP BY g.id ORDER BY n DESC, g.name LIMIT 12""", (*ids, entity_id))]
    years = [a["year"] for a in rows if a["year"]]
    return {"id": ent["id"], "name": ent["name"], "kind": ent["kind"], "mbid": ent["mbid"], "albums": rows,
            "people": top_people(conn, [a["id"] for a in rows], exclude_artists=ent["kind"] != "studio"),
            "related": related, "span": (min(years), max(years)) if years else None}


def era(conn: sqlite3.Connection, decade: int) -> dict[str, Any]:
    """Every library album from a decade (researched or not), with its genres and busiest people."""
    rows = [dict(r) for r in conn.execute("""
        SELECT a.id AS album_id, a.entity_id, a.name, a.artist, a.year, a.image,
          (SELECT status FROM dossiers d WHERE d.entity_id = a.entity_id AND d.length = 'short') AS notes
        FROM albums a WHERE a.year BETWEEN ? AND ? ORDER BY a.year, a.artist COLLATE NOCASE, a.name""",
                                            (decade, decade + 9))]
    ids = [r["entity_id"] for r in rows if r["entity_id"]]
    genres = []
    if ids:
        genres = [dict(r) for r in conn.execute(f"""
            SELECT g.id, g.name, COUNT(*) AS n FROM relationships r JOIN entities g ON g.id = r.target_id
            WHERE r.type = 'has_genre' AND r.source_id IN ({','.join('?' * len(ids))})
            GROUP BY g.id ORDER BY n DESC, g.name LIMIT 16""", ids)]
    decades = [r[0] for r in conn.execute("SELECT DISTINCT (year / 10) * 10 FROM albums WHERE year IS NOT NULL ORDER BY 1")]
    return {"decade": decade, "albums": rows, "genres": genres, "people": top_people(conn, ids, exclude_artists=True),
            "decades": decades}


def song(conn: sqlite3.Connection, work_id: int) -> dict[str, Any] | None:
    """A song (MusicBrainz work): who wrote it, and every recording of it in the albums Mneme knows."""
    w = conn.execute("SELECT id, name, mbid FROM entities WHERE id = ? AND kind = 'work'", (work_id,)).fetchone()
    if w is None:
        return None
    writers: dict[int, dict[str, Any]] = {}
    for r in conn.execute("SELECT p.id, p.name, p.extra, r.type FROM relationships r JOIN entities p ON p.id = r.source_id "
                          "WHERE r.target_id = ? AND r.type IN ('composer', 'lyricist', 'writer')", (work_id,)):
        p = writers.setdefault(r["id"], {"id": r["id"], "name": r["name"], "initials": initials(r["name"]),
                                         "face": headshots.face_url(r["extra"], r["id"]), "roles": []})
        word = {"composer": "music", "lyricist": "words", "writer": "written"}[r["type"]]
        if word not in p["roles"]:
            p["roles"].append(word)
    writer_names = {fold(p["name"]) for p in writers.values()}
    versions = []
    for r in conn.execute("""
        SELECT rec.id AS rec_id, rec.name AS title, t.target_id AS album_id, t.role AS pos
        FROM relationships pf JOIN entities rec ON rec.id = pf.source_id
        JOIN relationships t ON t.source_id = rec.id AND t.type = 'track_on'
        WHERE pf.target_id = ? AND pf.type = 'performance_of'""", (work_id,)):
        album = _album_rows(conn, [r["album_id"]]).get(r["album_id"])
        if not album:
            continue
        singers = [x[0] for x in conn.execute(
            "SELECT DISTINCT p.name FROM relationships c JOIN entities p ON p.id = c.source_id WHERE c.target_id = ? "
            "AND c.type = 'performer' AND (c.role LIKE '%vocal%') LIMIT 3", (r["rec_id"],))]
        disc, _, num = (r["pos"] or "1-0").partition("-")
        # the writer's own recording if the album is theirs or any writer plays on it (Harrison on "Something")
        players = {fold(x[0]) for x in conn.execute(
            "SELECT p.name FROM relationships c JOIN entities p ON p.id = c.source_id WHERE c.target_id = ?", (r["rec_id"],))}
        versions.append({"title": r["title"], "album": album, "disc": int(disc or 1), "n": int(num or 0),
                         "track_id": r["rec_id"], "singers": singers,
                         "by_writer": fold(album["artist"] or "") in writer_names or bool(players & writer_names)})
    versions.sort(key=lambda v: (v["album"]["year"] or 9999, v["album"]["name"]))
    from .songs import about
    return {"id": w["id"], "name": w["name"], "mbid": w["mbid"], "writers": list(writers.values()), "versions": versions,
            "about": about(conn, work_id)}


def songs_written(conn: sqlite3.Connection, person_id: int, limit: int = 40) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("""
        SELECT w.id, w.name, GROUP_CONCAT(DISTINCT r.type) AS roles,
          (SELECT COUNT(*) FROM relationships pf WHERE pf.target_id = w.id AND pf.type = 'performance_of') AS recordings
        FROM relationships r JOIN entities w ON w.id = r.target_id AND w.kind = 'work'
        WHERE r.source_id = ? AND r.type IN ('composer', 'lyricist', 'writer')
        GROUP BY w.id ORDER BY recordings DESC, w.name LIMIT ?""", (person_id, limit))]


def album_facets(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any]:
    """Labels (with catalogue numbers), genres and places for the album page."""
    labels: dict[int, dict[str, Any]] = {}
    for r in conn.execute("SELECT l.id, l.name, r.role FROM relationships r JOIN entities l ON l.id = r.target_id "
                          "WHERE r.source_id = ? AND r.type = 'released_by'", (entity_id,)):
        lab = labels.setdefault(r["id"], {"id": r["id"], "name": r["name"], "catalog": []})
        if r["role"] and r["role"] not in lab["catalog"]:
            lab["catalog"].append(r["role"])
    genres = [dict(r) for r in conn.execute(
        "SELECT g.id, g.name FROM relationships r JOIN entities g ON g.id = r.target_id WHERE r.source_id = ? "
        "AND r.type = 'has_genre' ORDER BY CAST(r.role AS INTEGER) DESC", (entity_id,))]
    places: dict[int, dict[str, Any]] = {}
    for r in conn.execute("SELECT s.id, s.name, r.type FROM relationships r JOIN entities s ON s.id = r.target_id "
                          "WHERE r.source_id = ? AND s.kind = 'studio'", (entity_id,)):
        pl = places.setdefault(r["id"], {"id": r["id"], "name": r["name"], "how": []})
        verb = PLACE_VERB.get(r["type"], "recorded")
        if verb not in pl["how"]:
            pl["how"].append(verb)
    # MusicBrainz lists rooms as places of their own ("Abbey Road Studios: Studio 2"): fold them into the building
    buildings: dict[str, dict[str, Any]] = {}
    for pl in places.values():
        base, _, room = pl["name"].partition(": ")
        b = buildings.setdefault(base, {"id": pl["id"], "name": base, "rooms": [], "how": []})
        if room:
            b["rooms"].append(room)
        else:
            b["id"] = pl["id"]  # link to the building itself when Mneme knows it
        b["how"] += [h for h in pl["how"] if h not in b["how"]]
    for b in buildings.values():
        b["rooms"].sort()
    return {"labels": list(labels.values()), "genres": genres, "places": list(buildings.values())}


def track_works(conn: sqlite3.Connection, track_ids: list[int]) -> dict[int, int]:
    if not track_ids:
        return {}
    return {r[0]: r[1] for r in conn.execute(
        f"SELECT source_id, target_id FROM relationships WHERE type = 'performance_of' "
        f"AND source_id IN ({','.join('?' * len(track_ids))})", track_ids)}


def heyday(conn: sqlite3.Connection, person: dict[str, Any]) -> dict[str, Any] | None:
    """A person's span in your library, their busiest decade there, and which of their albums play most."""
    years = [a["year"] for a in person["albums"] if a["year"]]
    if not years:
        return None
    decades: dict[int, int] = defaultdict(int)
    for y in years:
        decades[y // 10 * 10] += 1
    busiest = max(decades, key=lambda d: (decades[d], -d))
    ids = [a["id"] for a in person["albums"]]
    marks = ",".join("?" * len(ids))
    played = [dict(r) for r in conn.execute(f"""
        SELECT e.id, e.name, COUNT(*) AS plays FROM play_history h JOIN entities e ON e.id = h.entity_id
        WHERE h.entity_id IN ({marks}) AND h.title IS NOT NULL GROUP BY e.id ORDER BY plays DESC LIMIT 3""", ids)]
    return {"first": min(years), "last": max(years), "busiest": busiest, "in_busiest": decades[busiest],
            "decades": sorted(decades.items()), "played": played}
