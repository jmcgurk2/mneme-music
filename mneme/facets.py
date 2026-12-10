"""Labels, genres and places (studios, venues) for albums: the facets behind the label, genre,
studio and era pages and the library filters.

Labels and recording places come from the MusicBrainz release lookup research already makes, so they
can be backfilled from stored responses. Genres come from the release group (one extra lookup).
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

PLACE_TYPES = {"recorded at": "recorded_at", "mixed at": "mixed_at", "mastered at": "mastered_at",
               "engineered at": "recorded_at", "produced at": "recorded_at", "edited at": "mixed_at"}
MAX_GENRES = 6


def _upsert(conn: sqlite3.Connection, kind: str, name: str, mbid: str | None) -> int:
    from .research import upsert_entity
    return upsert_entity(conn, kind, name, mbid)


def _rel(conn: sqlite3.Connection, source: int, type_: str, target: int, role: str | None, src: int | None) -> None:
    from .research import add_rel
    add_rel(conn, source, type_, target, role, src)


def ingest_labels_and_places(conn: sqlite3.Connection, rg_id: int, release: dict[str, Any], src: int | None) -> dict[str, int]:
    """Record labels (with catalogue numbers) and every place a track was recorded, mixed or mastered."""
    labels = places = 0
    for li in release.get("label-info") or []:
        label = li.get("label") or {}
        if label.get("id") and label.get("name") and label.get("name") != "[no label]":
            _rel(conn, rg_id, "released_by", _upsert(conn, "label", label["name"], label["id"]),
                 li.get("catalog-number") or None, src)
            labels += 1
    for medium in release.get("media") or []:
        for t in medium.get("tracks") or []:
            for rel in (t.get("recording") or {}).get("relations") or []:
                place = rel.get("place")
                kind = PLACE_TYPES.get(rel.get("type") or "")
                if place and place.get("id") and kind:
                    _rel(conn, rg_id, kind, _upsert(conn, "studio", place["name"], place["id"]), None, src)
                    places += 1
    return {"labels": labels, "places": places}


def ingest_genres(conn: sqlite3.Connection, rg_id: int, genres: list[dict[str, Any]], src: int | None = None) -> int:
    """The release group's most-voted genres (MusicBrainz community votes), strongest first."""
    conn.execute("DELETE FROM relationships WHERE source_id = ? AND type = 'has_genre'", (rg_id,))
    top = sorted((g for g in genres or [] if g.get("id") and g.get("name") and (g.get("count") or 0) > 0),
                 key=lambda g: -g["count"])[:MAX_GENRES]
    for g in top:
        _rel(conn, rg_id, "has_genre", _upsert(conn, "genre", g["name"], g["id"]), str(g["count"]), src)
    conn.execute("UPDATE entities SET extra = json_set(extra, '$.genres_checked', 1) WHERE id = ?", (rg_id,))
    return len(top)


def stored_release(conn: sqlite3.Connection, rg_id: int) -> tuple[dict[str, Any], int] | None:
    """The MusicBrainz release response research stored for an album, with its source id."""
    row = conn.execute("""
        SELECT s.id, s.content FROM sources s JOIN claims c ON c.source_id = s.id
        WHERE c.entity_id = ? AND s.kind = 'musicbrainz' AND s.url LIKE '%/release/%' AND s.content IS NOT NULL
        ORDER BY s.retrieved_at DESC LIMIT 1""", (rg_id,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["content"]), row["id"]
    except ValueError:
        return None


def backfill(conn: sqlite3.Connection) -> dict[str, int]:
    """Labels and places for albums researched before facets existed, from their stored responses."""
    done = {"albums": 0, "labels": 0, "places": 0}
    for (rg_id,) in conn.execute("SELECT id FROM entities WHERE kind = 'release_group' "
                                 "AND json_extract(extra, '$.facets') IS NULL").fetchall():
        found = stored_release(conn, rg_id)
        if found:
            out = ingest_labels_and_places(conn, rg_id, *found)
            done["labels"] += out["labels"]
            done["places"] += out["places"]
        conn.execute("UPDATE entities SET extra = json_set(extra, '$.facets', 1) WHERE id = ?", (rg_id,))
        done["albums"] += 1
    return done


def ingest_members(conn: sqlite3.Connection, artist_id: int, artist: dict[str, Any], src: int | None = None) -> int:
    """Band membership from a MusicBrainz artist lookup: a band's members (with their years and instruments),
    or the bands a solo artist has been in. Stored as person -member_of-> band."""
    from .research import add_rel, upsert_entity
    n = 0
    for rel in artist.get("relations") or []:
        if rel.get("type") != "member of band" or not (rel.get("artist") or {}).get("id"):
            continue
        other = rel["artist"]
        attrs = [a for a in rel.get("attributes") or [] if a not in ("original", "founder")]
        role = ", ".join(attrs) or None
        begin, end = rel.get("begin"), rel.get("end")
        if rel.get("direction") == "backward":   # looking at a band: `other` is a member
            member = upsert_entity(conn, "person", other["name"], other["id"])
            band = artist_id
        else:                                     # looking at a person: `other` is a band they were in
            member = artist_id
            band = upsert_entity(conn, "artist", other["name"], other["id"])
        add_rel(conn, member, "member_of", band, role, src, begin, end)
        n += 1
    conn.execute("UPDATE entities SET extra = json_set(extra, '$.members_checked', 1) WHERE id = ?", (artist_id,))
    return n


SINGERS = ("Q177220", "Q488205", "Q2643890")  # Wikidata: singer, singer-songwriter, vocalist


async def member_roles_from_wikidata(conn: sqlite3.Connection, wikidata: Any, limit: int = 600) -> int:
    """MusicBrainz often lists band members without saying what they play. Fill those gaps from Wikidata:
    'vocals' for singers (singer, singer-songwriter, vocalist), then up to three instruments."""
    from .headshots import MBID
    todo = conn.execute("""
        SELECT DISTINCT p.id, p.mbid FROM relationships r JOIN entities p ON p.id = r.source_id
        WHERE r.type = 'member_of' AND r.role IS NULL AND p.mbid IS NOT NULL
          AND json_extract(p.extra, '$.roles_checked') IS NULL LIMIT ?""", (limit,)).fetchall()
    filled = 0
    for i in range(0, len(todo), 80):
        chunk = [r for r in todo[i:i + 80] if MBID.match(r["mbid"])]
        if not chunk:
            continue
        values = " ".join(f'"{r["mbid"]}"' for r in chunk)
        rows = await wikidata.sparql(
            "SELECT ?mbid ?instLabel ?singer WHERE { VALUES ?mbid { " + values + " } ?item wdt:P434 ?mbid . "
            "OPTIONAL { ?item wdt:P1303 ?inst . ?inst rdfs:label ?instLabel FILTER(LANG(?instLabel) = 'en') } "
            "OPTIONAL { ?item wdt:P106 ?singer . VALUES ?singer { " + " ".join(f"wd:{q}" for q in SINGERS) + " } } }")
        found: dict[str, dict[str, Any]] = {}
        for row in rows:
            f = found.setdefault(row["mbid"], {"sings": False, "plays": []})
            f["sings"] = f["sings"] or bool(row.get("singer"))
            inst = row.get("instLabel")
            if inst and inst not in f["plays"] and inst != "voice":
                f["plays"].append(inst)
        for r in chunk:
            f = found.get(r["mbid"])
            if f and (f["sings"] or f["plays"]):
                role = ", ".join((["vocals"] if f["sings"] else []) + f["plays"][:3])
                # OR IGNORE: the same member may already have a link to that band with exactly this role
                # (another spell in the band). Then the unrolled duplicate is just dropped.
                conn.execute("UPDATE OR IGNORE relationships SET role = ? WHERE source_id = ? AND type = 'member_of' "
                             "AND role IS NULL", (role, r["id"]))
                conn.execute("""DELETE FROM relationships WHERE source_id = ? AND type = 'member_of' AND role IS NULL
                                AND EXISTS (SELECT 1 FROM relationships o WHERE o.source_id = relationships.source_id
                                            AND o.type = 'member_of' AND o.target_id = relationships.target_id
                                            AND o.role IS NOT NULL)""", (r["id"],))
                filled += 1
            conn.execute("UPDATE entities SET extra = json_set(extra, '$.roles_checked', 1) WHERE id = ?", (r["id"],))
    return filled


# --- Personnel lists from the album's Wikipedia article --------------------------------
PERSONNEL_HEAD = re.compile(r"personnel|musicians|credits|^band$|line-?up|performers|technical|production staff|additional", re.I)
STOP_HEAD = re.compile(r"references|notes|charts|certification|release history|track listing|reception|legacy|"
                       r"external links|see also|footnotes|sources|accolades|sales|bibliography|cover|artwork|tour", re.I)
LINE = re.compile(r"^\s*[*•·]?\s*(?P<name>[A-Z][^–—:\n]{1,60}?)\s+(?:[–—]|-{1,2}|:)\s+(?P<roles>.+?)\s*$")
TECH_WORDS = (("master", "mastering"), ("mix", "mixer"), ("engineer", "engineer"), ("record", "engineer"),
              ("produc", "producer"), ("design", "artwork"), ("photo", "artwork"), ("art direction", "artwork"),
              ("illustrat", "artwork"), ("package", "artwork"), ("creative", "artwork"), ("cover", "artwork"),
              ("liner notes", "liner notes"), ("arrang", "arranger"), ("conduct", "conductor"))


# Role words are matched inside the role text ("remix" is a mix, "photographs" photo), except where that
# misreads: "covert operations" isn't cover art, and a recorder (the flute) isn't a recording engineer.
ROLE_MATCH = {"cover": re.compile(r"\bcover\b"), "record": re.compile(r"record(?!er)")}


def _role_has(word: str, roles: str) -> bool:
    pattern = ROLE_MATCH.get(word)
    return bool(pattern.search(roles)) if pattern else word in roles


def personnel_sections(sections: list[dict[str, str]]) -> list[dict[str, str]]:
    """The Personnel part of an article: its own section and the sub-sections under it."""
    out, inside = [], False
    for s in sections:
        head = s.get("heading", "")
        if PERSONNEL_HEAD.search(head):
            inside = True
        elif inside and (STOP_HEAD.search(head) or head == "Lead"):
            inside = False
        if inside:
            out.append(s)
    return out


ROLE_WORD_RE = re.compile(r"\b(?:vocals?|guitars?|bass|drums?|percussion|keyboards?|piano|organ|synth\w*|sax\w*|trumpet|"
                          r"horns?|strings?|violin|cello|viola|harmonica|banjo|fiddle|mandolin|remix\w*|mix\w*|master\w*|"
                          r"engineer\w*|produc\w*|assistants?|arrange\w*|compil\w*|design|photo\w*|art|recorded|recording|"
                          r"programming|orchestra\w*|tracks?|technician|backing|lead|additional)\b", re.I)
NOT_PEOPLE = re.compile(r"\b(?:studios?|records|recording|ltd|limited|inc|llc|tracks?|bonus|disc|side|edition)\b", re.I)


def _names(text: str) -> list[str]:
    """'Wyn Davis and Steve Ornest' / 'James Guthrie, Joel Plante' -> each name. An aside in brackets goes first:
    'Michael Phalen (Walter Becker and Donald Fagen)' is one credit under a pseudonym, not three people."""
    text = re.sub(r"\s*\([^)]*\)?", "", text)
    parts = re.split(r"[,;]\s*|\s+(?:and|&)\s+", text)
    return [n.strip(" .") for n in parts if n.strip(" .")]


def _unquote(name: str) -> str:
    """'"Jack Clement"' -> 'Jack Clement', but '"Cowboy" Jack Clement' keeps its nickname's quotes."""
    if len(name) > 1 and name[0] == name[-1] == '"' and name.count('"') == 2:
        return name[1:-1]
    return name


def _looks_like_name(text: str) -> bool:
    words = text.split()
    balanced = text.count("(") == text.count(")") and text.count('"') % 2 == 0 and not re.search(r"[\[\]]", text)
    return (1 <= len(words) <= 4 and balanced and not any(c.isdigit() for c in text) and not NOT_PEOPLE.search(text)
            and not ROLE_WORD_RE.fullmatch(text.lower()) and text.lstrip("\"")[:1].isupper())


def _clean_roles(roles: str) -> str:
    roles = re.sub(r"\s*\([^)]*\d[^)]*\)?", "", roles)                  # (3, 4) (1–7 & 9–11) and unclosed ones
    roles = re.sub(r"\s*\((?:tracks?|on|except)[^)]*\)", "", roles, flags=re.I)
    roles = re.sub(r"\s+on\s+(?:tracks?\s+)?[\d,\s&and–-]+$", "", roles)
    return " ".join(roles.split()).strip(" .;,").lower()


def parse_personnel(sections: list[dict[str, str]]) -> list[tuple[str, str, str]]:
    """(name, kind, roles) from lines like 'Jay Farrar – vocals, guitar, harmonica'. Also handles lines written
    the other way round ('Drums – Beat Ash', 'Stereo remix – Wyn Davis and Steve Ornest') and several names
    on one line; skips studios, labels and anything else that isn't a person."""
    found: list[tuple[str, str, str]] = []
    for s in personnel_sections(sections):
        technical = bool(re.search(r"technical|production|artwork|design|packaging", s.get("heading", ""), re.I))
        for line in (s.get("text") or "").splitlines():
            m = LINE.match(line)
            if not m:
                continue
            left = re.sub(r"\s*\(.*?\)\s*$", "", m.group("name")).strip().rstrip(",")
            right = m.group("roles").strip()
            if ROLE_WORD_RE.search(left) and not ROLE_WORD_RE.search(re.sub(r"\(.*?\)", "", right)):
                names, roles = _names(right), left           # written role first
            else:
                names, roles = _names(left), right
            roles = _clean_roles(roles)
            if not roles:
                continue
            first = roles.split(",")[0]  # "producer, engineer" is a producer first
            kind = (next((k for w, k in TECH_WORDS if _role_has(w, first)), None)
                    or next((k for w, k in TECH_WORDS if _role_has(w, roles)), None))
            if kind is None:
                kind = "engineer" if technical and not re.search(r"vocal|guitar|bass|drum|keyboard|piano|sax|horn|percussion", roles) else "performer"
            for name in names:
                name = _unquote(name).title() if name.islower() else _unquote(name)
                if _looks_like_name(name):
                    found.append((name, kind, roles[:120]))
    return found


def reset_personnel(conn: sqlite3.Connection) -> int:
    """Remove every credit that came from Wikipedia Personnel lists (and people only they mentioned),
    so the lists can be read again with a better parser."""
    n = conn.execute("DELETE FROM relationships WHERE evidence_id IN (SELECT id FROM sources WHERE kind = 'wikipedia') "
                     "AND type != 'member_of'").rowcount
    conn.execute("DELETE FROM entities WHERE kind = 'person' AND mbid IS NULL AND id NOT IN (SELECT source_id FROM relationships) "
                 "AND id NOT IN (SELECT target_id FROM relationships)")
    conn.execute("UPDATE entities SET extra = json_remove(extra, '$.personnel') WHERE kind = 'release_group'")
    return n


def ingest_personnel(conn: sqlite3.Connection, rg_id: int, sections: list[dict[str, str]], src: int | None) -> int:
    """Credits from the album's Wikipedia Personnel list. People are matched to ones Mneme knows by name;
    the album is marked as having a lineup, so band members not on it aren't shown on this album."""
    from .research import add_rel
    rows = parse_personnel(sections)
    for name, kind, roles in rows:
        person = conn.execute("SELECT id FROM entities WHERE kind IN ('person', 'artist') AND name = ? COLLATE NOCASE "
                              "ORDER BY mbid IS NULL, id LIMIT 1", (name,)).fetchone()
        pid = person[0] if person else conn.execute("INSERT INTO entities (kind, name) VALUES ('person', ?)", (name,)).lastrowid
        add_rel(conn, pid, kind, rg_id, roles, src)
    conn.execute("UPDATE entities SET extra = json_set(extra, '$.personnel', ?) WHERE id = ?", (len(rows), rg_id))
    return len(rows)


def repair_names(conn: sqlite3.Connection) -> dict[str, Any]:
    """People that only a Personnel list mentioned, under a name the parser now rejects ('Donald Fagen)',
    '"Cowboy" Jack Clement' cut to 'Cowboy" Jack Clement'): remove them and read those albums' lists again."""
    bad = [r for r in conn.execute("SELECT id, name FROM entities WHERE kind = 'person' AND mbid IS NULL").fetchall()
           if not _looks_like_name(r[1])]
    albums: set[int] = set()
    for pid, _name in bad:
        albums |= {t for (t,) in conn.execute(
            "SELECT r.target_id FROM relationships r JOIN entities e ON e.id = r.target_id "
            "WHERE r.source_id = ? AND e.kind = 'release_group'", (pid,))}
        conn.execute("DELETE FROM relationships WHERE source_id = ? OR target_id = ?", (pid, pid))
        conn.execute("DELETE FROM entities WHERE id = ?", (pid,))
    for rg in albums:
        conn.execute("UPDATE entities SET extra = json_remove(extra, '$.personnel') WHERE id = ?", (rg,))
    redone = backfill_personnel(conn) if albums else {"albums": 0, "credits": 0}
    return {"removed": [n for _, n in bad], "album_ids": sorted(albums), "credits": redone["credits"]}


def backfill_personnel(conn: sqlite3.Connection) -> dict[str, int]:
    """Personnel lists for albums researched before they were read, from the stored Wikipedia article."""
    done = {"albums": 0, "credits": 0}
    for (rg_id,) in conn.execute("SELECT id FROM entities WHERE kind = 'release_group' "
                                 "AND json_extract(extra, '$.personnel') IS NULL").fetchall():
        row = conn.execute("""SELECT s.id, s.content FROM claims c JOIN sources s ON s.id = c.source_id
            WHERE c.entity_id = ? AND s.kind = 'wikipedia' AND c.statement NOT LIKE '[% — %' LIMIT 1""", (rg_id,)).fetchone()
        sections = []
        if row and row["content"]:
            try:
                sections = json.loads(row["content"])
            except ValueError:
                sections = []
        done["credits"] += ingest_personnel(conn, rg_id, sections, row["id"] if row else None)
        done["albums"] += 1
    return done
