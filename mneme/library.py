"""The whole Music Assistant library in Mneme: one record per album, research order, the notes window.

Music Assistant often holds an album several times (MP3 and FLAC folders, Plex, Spotify, a remaster).
Mneme keeps one album record and lists those copies as its versions.

Research runs in two speeds:
  - identify + credits (MusicBrainz, Wikipedia, Wikidata): cheap, runs any time, one request a second;
  - notes (the local AI model): heavy, held to an overnight window.
Playing an album that isn't done yet runs both straight away. Otherwise most-played go first.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
from datetime import datetime, time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from . import jobs

log = logging.getLogger(__name__)

DEFAULTS = {"notes_window": "01:00-07:00", "notes_paused": "0", "research_paused": "0", "ignore_sources": "", "cast_networks": ""}
REQUESTED = jobs.URGENT  # playing it, "research this next", "write the story now"
SOURCE = {"filesystem_smb": "Files", "filesystem_local": "Files", "filesystem_nfs": "Files", "plex": "Plex",
          "spotify": "Spotify", "apple_music": "Apple Music", "jellyfin": "Jellyfin", "tidal": "Tidal",
          "qobuz": "Qobuz", "deezer": "Deezer", "ytmusic": "YouTube Music"}
URI = re.compile(r"^[\w\-]+://album/.+$")
SHARES: dict[str, str] = {}  # file provider instance -> "MusicHD share", read from Music Assistant's provider names


# --- one album, many copies ------------------------------------------------
DISC = re.compile(r"\b(cd|disc|disk|vol(ume)?|part|pt)\.?\s*\d+\b", re.I)
EDITION = re.compile(r"\b(\d{4}\s+)?(remaster(ed)?|deluxe|expanded|anniversary|special|collector'?s|legacy|"
                     r"bonus tracks?|edition|version|reissue|mono|stereo|hd|hi-?res|24[- ]?bit|flac|mp3|"
                     r"explicit|clean)\b", re.I)


def _ascii(s: str | None) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def album_key(name: str | None) -> str:
    """Title without edition and remaster tags; disc parts ("CD 1") stay separate albums."""
    s = _ascii(name)
    disc = "".join(re.sub(r"[^a-z0-9]", "", m.group(0)) for m in DISC.finditer(s))
    s = re.sub(r"\(([^)]*)\)|\[([^\]]*)\]", " ", s)
    s = re.sub(r"\s[-:–]\s.*(remaster|edition|version|deluxe).*$", " ", s)
    s = EDITION.sub(" ", s)
    s = re.sub(r"^the\s+", "", s.strip())
    s = re.sub(r"[^a-z0-9]+", "", s) or re.sub(r"[^a-z0-9]+", "", _ascii(name))
    return s + (f"#{disc}" if disc else "")


def artist_key(artist: str | None) -> str:
    """Folded artist; "Simon, Paul" and "Paul Simon" match; any "Various Artists" is one artist."""
    a = _ascii(artist).strip()
    if not a or a.startswith("various"):
        return "various"
    if a.count(",") == 1 and "&" not in a and " and " not in a and len(a.split(",")[1].split()) <= 2:
        last, given = a.split(",")
        a = f"{given.strip()} {last.strip()}"
    a = re.sub(r"^the\s+", "", a)
    return re.sub(r"[^a-z0-9]+", "", a)


def self_titled(name: str | None, artist: str | None) -> bool:
    """An album named after its artist (Weezer's Blue, Green and Red albums are all "Weezer")."""
    return bool(name) and album_key(name).split("#")[0] == artist_key(artist)


def group_key(name: str | None, artist: str | None, year: int | None = None) -> str:
    """Self-titled albums also key by year, so an artist's several albums of the same name stay apart."""
    key = f"{artist_key(artist)}|{album_key(name)}"
    return f"{key}@{year}" if year and self_titled(name, artist) else key


def _best_copy_order() -> str:
    # files first (they're yours and play everywhere), then the most-played copy
    return ("CASE WHEN sources LIKE '%Files%' OR sources LIKE '% share%' THEN 0 ELSE 1 END, "
            "play_rank IS NULL, play_rank, id")


def regroup(conn: sqlite3.Connection) -> dict[str, int]:
    """Point every copy at its album record, refresh album details, drop albums with no copies left,
    and link albums to what research found. Safe to run any time."""
    # copies already filed keep their album (research may have merged two titles into one)
    for copy in conn.execute("SELECT id, name, artist, year FROM library_albums WHERE album_id IS NULL "
                             "OR album_id NOT IN (SELECT id FROM albums)").fetchall():
        key = group_key(copy["name"], copy["artist"], copy["year"])
        row = conn.execute("SELECT id FROM albums WHERE group_key = ? UNION ALL "
                           "SELECT album_id FROM album_aliases WHERE group_key = ? LIMIT 1", (key, key)).fetchone()
        album_id = row[0] if row else conn.execute(
            "INSERT INTO albums (group_key, name, artist) VALUES (?, ?, ?)", (key, copy["name"], copy["artist"])).lastrowid
        conn.execute("UPDATE library_albums SET album_id = ? WHERE id = ?", (album_id, copy["id"]))
    conn.execute("DELETE FROM albums WHERE id NOT IN (SELECT album_id FROM library_albums WHERE album_id IS NOT NULL)")
    _refresh_details(conn)
    rekey(conn)  # after the refresh, so a copy whose tags were fixed is keyed by its new artist
    merged = mark_researched(conn)
    if merged:
        _refresh_details(conn)
    return {"albums": conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0], "merged": merged}


def _refresh_details(conn: sqlite3.Connection) -> None:
    """Name, artist, cover and year from the best copy; rank from the most-played copy."""
    conn.execute(f"""
        UPDATE albums SET
          name = (SELECT name FROM library_albums c WHERE c.album_id = albums.id ORDER BY {_best_copy_order()} LIMIT 1),
          artist = (SELECT artist FROM library_albums c WHERE c.album_id = albums.id ORDER BY {_best_copy_order()} LIMIT 1),
          year = (SELECT MIN(year) FROM library_albums c WHERE c.album_id = albums.id),
          image = COALESCE((SELECT image FROM library_albums c WHERE c.album_id = albums.id AND image IS NOT NULL
                            ORDER BY {_best_copy_order()} LIMIT 1), image),
          play_rank = (SELECT MIN(play_rank) FROM library_albums c WHERE c.album_id = albums.id)""")


def rekey(conn: sqlite3.Connection) -> int:
    """Albums not researched yet, filed under a key from older matching rules ('Eagles, The' once keyed as
    'various'): file them under today's key, joining the album already there. Returns how many were joined."""
    joined = 0
    for a in conn.execute("SELECT id, group_key, name, artist, year FROM albums WHERE entity_id IS NULL").fetchall():
        key = group_key(a["name"], a["artist"], a["year"])
        if key == a["group_key"]:
            continue
        row = conn.execute("SELECT id FROM albums WHERE group_key = ? AND id != ? UNION ALL "
                           "SELECT album_id FROM album_aliases WHERE group_key = ? AND album_id != ? LIMIT 1",
                           (key, a["id"], key, a["id"])).fetchone()
        if row is None:
            conn.execute("UPDATE albums SET group_key = ? WHERE id = ?", (key, a["id"]))
            continue
        conn.execute("UPDATE library_albums SET album_id = ? WHERE album_id = ?", (row[0], a["id"]))
        for table in ("library_tracks", "play_history", "album_aliases"):
            conn.execute(f"UPDATE {table} SET album_id = ? WHERE album_id = ?", (row[0], a["id"]))
        conn.execute("DELETE FROM jobs WHERE dedupe_key = ? AND status = 'queued'", (f"find:album:{a['id']}",))
        conn.execute("DELETE FROM albums WHERE id = ?", (a["id"],))
        joined += 1
    return joined


def split_mixed(conn: sqlite3.Connection) -> int:
    """An album whose copies research found to be different albums (Lyle Lovett's 1986 debut filed with his
    1989 'Large Band' by their similar titles): each copy goes to the album research says it is. Returns how
    many copies moved."""
    moved = 0
    for album_id, entity_id in conn.execute("""
        SELECT a.id, a.entity_id FROM albums a JOIN library_albums c ON c.album_id = a.id
        JOIN library_items li ON li.ma_uri = c.ma_uri GROUP BY a.id HAVING COUNT(DISTINCT li.entity_id) > 1""").fetchall():
        for copy in conn.execute("""
            SELECT c.id, c.name, c.artist, c.year, li.entity_id FROM library_albums c JOIN library_items li ON li.ma_uri = c.ma_uri
            WHERE c.album_id = ? AND li.entity_id != ?""", (album_id, entity_id)).fetchall():
            key = group_key(copy["name"], copy["artist"], copy["year"])
            row = conn.execute("SELECT id FROM albums WHERE entity_id = ? AND id != ?", (copy["entity_id"], album_id)).fetchone()
            if row:
                target = row[0]
            else:
                taken = conn.execute("SELECT 1 FROM albums WHERE group_key = ?", (key,)).fetchone()
                target = conn.execute(
                    "INSERT INTO albums (group_key, name, artist, entity_id, status) VALUES (?, ?, ?, ?, 'researched')",
                    (f"{key}~{copy['entity_id']}" if taken else key, copy["name"], copy["artist"], copy["entity_id"])).lastrowid
            conn.execute("UPDATE library_albums SET album_id = ? WHERE id = ?", (target, copy["id"]))
            # new copies by that title go where this one went
            conn.execute("UPDATE album_aliases SET album_id = ? WHERE group_key = ? AND album_id = ?", (target, key, album_id))
            moved += 1
    return moved


def mark_researched(conn: sqlite3.Connection) -> int:
    """Albums with a researched copy take that album's entity. Two album records that research shows are
    the same release (different titles for one album) become one. Returns how many were merged."""
    conn.execute("""
        UPDATE albums SET status = 'researched', note = NULL, entity_id = (
          SELECT li.entity_id FROM library_albums c JOIN library_items li ON li.ma_uri = c.ma_uri
          WHERE c.album_id = albums.id LIMIT 1)
        WHERE EXISTS (SELECT 1 FROM library_albums c JOIN library_items li ON li.ma_uri = c.ma_uri
                      WHERE c.album_id = albums.id)""")
    merged = split_mixed(conn)
    for entity_id, keep in conn.execute("SELECT entity_id, MIN(id) FROM albums WHERE entity_id IS NOT NULL "
                                        "GROUP BY entity_id HAVING COUNT(*) > 1").fetchall():
        for other, key in conn.execute("SELECT id, group_key FROM albums WHERE entity_id = ? AND id != ?",
                                       (entity_id, keep)).fetchall():
            conn.execute("UPDATE library_albums SET album_id = ? WHERE album_id = ?", (keep, other))
            conn.execute("UPDATE album_aliases SET album_id = ? WHERE album_id = ?", (keep, other))
            conn.execute("DELETE FROM jobs WHERE dedupe_key = ? AND status = 'queued'", (f"find:album:{other}",))
            conn.execute("DELETE FROM albums WHERE id = ?", (other,))
            # new copies with the merged title land on the surviving album
            conn.execute("INSERT OR REPLACE INTO album_aliases (group_key, album_id) VALUES (?, ?)", (key, keep))
            merged += 1
    return merged


def copies(conn: sqlite3.Connection, album_id: int) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM library_albums WHERE album_id = ? ORDER BY {_best_copy_order()}",
                        (album_id,)).fetchall()


def album_for_uri(conn: sqlite3.Connection, uri: str) -> sqlite3.Row | None:
    return conn.execute("SELECT a.* FROM albums a JOIN library_albums c ON c.album_id = a.id WHERE c.ma_uri = ?",
                        (uri,)).fetchone()


# --- settings ------------------------------------------------------------
def get_setting(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else DEFAULTS.get(key, "")


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                 "value = excluded.value, updated_at = datetime('now')", (key, value))


def parse_window(text: str) -> tuple[dtime, dtime]:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(3)) > 23 or int(m.group(2)) > 59 or int(m.group(4)) > 59:
        raise ValueError("use HH:MM-HH:MM, e.g. 01:00-07:00")
    return dtime(int(m.group(1)), int(m.group(2))), dtime(int(m.group(3)), int(m.group(4)))


def in_window(now: dtime, start: dtime, end: dtime) -> bool:
    """True inside start-end, including windows that cross midnight (23:00-06:00)."""
    return start <= now < end if start <= end else (now >= start or now < end)


def held_kinds(conn: sqlite3.Connection, tz: str, now: datetime | None = None) -> frozenset[str]:
    """Job kinds to hold back right now. Notes wait for their window; anything can be paused."""
    held = set()
    if get_setting(conn, "research_paused") == "1":
        held |= {"find_album", "research_album", "faces", "more_story", "research_artist", "song_notes"}
    if get_setting(conn, "notes_paused") == "1":
        held.add("write_dossier")
    else:
        try:
            start, end = parse_window(get_setting(conn, "notes_window"))
        except ValueError:
            start, end = parse_window(DEFAULTS["notes_window"])
        local = (now or datetime.now(ZoneInfo(tz))).astimezone(ZoneInfo(tz)).time()
        if not in_window(local, start, end):
            held.add("write_dossier")
    return frozenset(held)


def local_time(iso: str, tz: str) -> str:
    """'2026-11-28T22:01:59+00:00' -> '28 Nov, 3:01 pm' in the household's time zone."""
    try:
        t = datetime.fromisoformat(iso).astimezone(ZoneInfo(tz))
    except (ValueError, TypeError):
        return iso or ""
    return f"{t.day} {t:%b}, {t.hour % 12 or 12}:{t:%M} {'am' if t.hour < 12 else 'pm'}"


# --- sync ----------------------------------------------------------------
async def _all(ma: Any, what: str = "albums", **kw: Any) -> list[dict[str, Any]]:
    out, offset = [], 0
    while True:
        page = await ma.send(f"music/{what}/library_items", limit=500, offset=offset, **kw) or []
        out += page
        if len(page) < 500:
            return out
        offset += 500


def ignored_sources(conn: sqlite3.Connection) -> set[str]:
    """Sources to leave out of Mneme, e.g. {"Plex"} (Setup: "Leave out Plex copies")."""
    return {x.strip() for x in get_setting(conn, "ignore_sources").split(",") if x.strip()}


async def load_shares(ma: Any) -> None:
    """Name each file share as Music Assistant does ("Filesystem (remote share) [MusicHD]" -> "MusicHD share")."""
    try:
        providers = await ma.send("providers") or []
    except Exception as err:
        log.warning("couldn't read Music Assistant providers: %s", err)
        return
    for p in providers if isinstance(providers, list) else []:
        m = re.search(r"\[([^\]]+)\]\s*$", p.get("name") or "")
        if (p.get("domain") or "").startswith("filesystem") and m and p.get("instance_id"):
            SHARES[p["instance_id"]] = m.group(1)[:1].upper() + m.group(1)[1:] + " share"


def owned(mappings: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The sources an album really comes from. Music Assistant also links albums it matched on Spotify or
    Apple Music (in_library false): those are lookups, not copies you have."""
    mappings = mappings or []
    return [m for m in mappings if m.get("in_library", True) is not False] or mappings


def source_label(m: dict[str, Any]) -> str:
    dom = m.get("provider_domain") or "?"
    if dom.startswith("filesystem"):
        return SHARES.get(m.get("provider_instance") or "", "Files")
    return SOURCE.get(dom, dom)


LOSSY = {"MP3", "AAC", "OGG", "VORBIS", "OPUS", "M4A", "MP4", "WMA"}

def quality(f: dict[str, Any] | None) -> dict[str, Any] | None:
    """A small tag like Music Assistant's: "FLAC 16/44.1", "FLAC 24/96" (hi-res), "MP3 320"."""
    if not f:
        return None
    kind = (f.get("content_type") or "").upper()
    kind = "" if kind in ("?", "UNKNOWN") else kind
    codec = (f.get("codec_type") or "").upper()
    if kind in ("M4A", "MP4", "") and codec not in ("", "?", "UNKNOWN"):
        kind = codec  # an .m4a file can hold AAC (lossy) or ALAC (lossless): name what's inside
    depth, rate, bits = f.get("bit_depth"), f.get("sample_rate"), f.get("bit_rate")
    if kind in LOSSY:
        # Music Assistant sometimes estimates odd rates (from file size with artwork): show only real ones
        detail = f"{int(bits)}" if bits and 32 <= bits <= 320 else ""
    else:
        detail = f"{depth or 16}/{(rate or 44100) / 1000:g}" if (depth or rate) else ""
    text = " ".join(x for x in (kind, detail) if x)
    hires = kind not in LOSSY and ((depth or 16) > 16 or (rate or 44100) > 48000)
    return {"text": text, "hires": hires} if text else None


def describe_sources(album: dict[str, Any], ignore: set[str] = frozenset()) -> str:
    names = sorted({source_label(m) for m in owned(album.get("provider_mappings"))} - set(ignore))
    return " + ".join(names)


def prune_ignored(conn: sqlite3.Connection) -> dict[str, int]:
    """Drop copies that only come from ignored sources, and their links to researched albums. Copies that also
    come from elsewhere ("Plex + Spotify") stay, labelled by their other sources."""
    ignore = ignored_sources(conn)
    if not ignore:
        return {"copies": 0, "links": 0}
    copies = links = 0
    for row in conn.execute("SELECT id, ma_uri, sources FROM library_albums").fetchall():
        parts = {x.strip() for x in (row["sources"] or "").split("+") if x.strip()}
        if parts and parts <= ignore:
            links += conn.execute("DELETE FROM library_items WHERE ma_uri = ?", (row["ma_uri"],)).rowcount
            conn.execute("DELETE FROM library_albums WHERE id = ?", (row["id"],))
            copies += 1
        elif parts & ignore:
            conn.execute("UPDATE library_albums SET sources = ? WHERE id = ?", (" + ".join(sorted(parts - ignore)), row["id"]))
    domains = {d for d, label in SOURCE.items() if label in ignore}
    for row in conn.execute("SELECT rowid, path FROM library_items").fetchall():
        parts = {x.strip() for x in (row["path"] or "").split(",") if x.strip()}
        if parts and parts <= domains:
            conn.execute("DELETE FROM library_items WHERE rowid = ?", (row["rowid"],))
            links += 1
    regroup(conn)  # albums with no copies left go
    return {"copies": copies, "links": links}


def _artist_ok(copy_artist: str | None, credited: list[str]) -> bool:
    ck = artist_key(copy_artist)
    if ck == "various" or not credited or not ck:
        return True
    parts = {ck} | {artist_key(x) for x in (copy_artist or "").split(", ")}
    keys = {artist_key(n) for n in credited}
    return any(p and k and (p == k or len(min(p, k, key=len)) > 3 and (p in k or k in p)) for p in parts for k in keys)


SEQUEL = re.compile(r"^(?:i{1,3}|iv|vi{0,3}|ix|x|\d+|vol(?:ume)?\d+|part\d+|pt\d+|live)$")  # "Led Zeppelin" + "ii"


def repair_versions(conn: sqlite3.Connection, apply: bool = True) -> list[dict[str, Any]]:
    """Undo copies wrongly attached to researched albums by older matching: links to copies Music Assistant no
    longer has, copies by another artist ("Greatest Hits" by six artists under one album), longer titles
    taken for the album ("Led Zeppelin II" under "Led Zeppelin"), and another year's self-titled album
    (Weezer's 2008 Red Album under the 1994 Blue one). A detached copy is filed again by its own
    title and artist and researched on its own; an album left with no copies goes."""
    out: list[dict[str, Any]] = []
    for r in conn.execute("""SELECT li.rowid, li.entity_id, li.ma_uri FROM library_items li
                             WHERE li.media_type = 'album' AND li.ma_uri LIKE 'library://album/%'
                               AND li.ma_uri NOT IN (SELECT ma_uri FROM library_albums)""").fetchall():
        out.append({"why": "gone", "entity": r["entity_id"], "uri": r["ma_uri"]})
        if apply:
            conn.execute("DELETE FROM library_items WHERE rowid = ?", (r["rowid"],))
    emptied: set[int] = set()
    for a in conn.execute("SELECT a.id, a.entity_id, e.name, e.year FROM albums a JOIN entities e ON e.id = a.entity_id").fetchall():
        credited = [x[0] for x in conn.execute(
            "SELECT e.name FROM relationships r JOIN entities e ON e.id = r.source_id WHERE r.target_id = ? "
            "AND r.type = 'artist_of' AND e.kind IN ('artist', 'person')", (a["entity_id"],))]
        want = album_key(a["name"]).split("#")[0]
        rows = conn.execute("SELECT id, ma_uri, name, artist, year FROM library_albums WHERE album_id = ?", (a["id"],)).fetchall()
        bad = []
        for c in rows:
            k = album_key(c["name"]).split("#")[0]
            why = None
            if not _artist_ok(c["artist"], credited):
                why = "artist"
            elif k != want and k.startswith(want) and SEQUEL.match(k[len(want):]):
                why = "title"
            elif a["year"] and c["year"] and abs(c["year"] - a["year"]) > 1 and self_titled(c["name"], c["artist"]):
                why = "year"  # another self-titled album by the same artist
            if why:
                bad.append(c)
                out.append({"why": why, "entity": a["entity_id"], "album": a["name"], "copy": c["name"],
                            "artist": c["artist"], "credited": credited, "uri": c["ma_uri"]})
        rest = [c for c in rows if c not in bad]
        if bad and any(x["why"] == "artist" for x in out[-len(bad):]) and rest and \
                all(artist_key(c["artist"]) == "various" for c in rest):
            for c in rest:  # only compilation copies left on an album research gave to someone else
                bad.append(c)
                out.append({"why": "artist", "entity": a["entity_id"], "album": a["name"], "copy": c["name"],
                            "artist": c["artist"], "credited": credited, "uri": c["ma_uri"]})
        if bad and apply:
            for c in bad:
                conn.execute("DELETE FROM library_items WHERE ma_uri = ? AND entity_id = ?", (c["ma_uri"], a["entity_id"]))
                conn.execute("UPDATE library_albums SET album_id = NULL WHERE id = ?", (c["id"],))
                # an alias from an old merge would file it straight back here
                for key in {group_key(c["name"], c["artist"]), group_key(c["name"], c["artist"], c["year"])}:
                    conn.execute("DELETE FROM album_aliases WHERE group_key = ? AND album_id = ?", (key, a["id"]))
            if len(bad) == len(rows):
                emptied.add(a["id"])
    for album_id in emptied:  # research matched none of its copies: the album goes, its copies start again
        conn.execute("UPDATE play_history SET album_id = NULL WHERE album_id = ?", (album_id,))
        conn.execute("UPDATE library_tracks SET album_id = NULL WHERE album_id = ?", (album_id,))
        conn.execute("DELETE FROM album_aliases WHERE album_id = ?", (album_id,))
        conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))
    return out


def image_id(album: dict[str, Any]) -> str | None:
    for img in (album.get("metadata") or {}).get("images") or []:
        if img.get("type") == "thumb" and img.get("proxy_id"):
            return img["proxy_id"]
    return None


async def sync(conn: sqlite3.Connection, ma: Any) -> dict[str, int]:
    """Copy the album list from Music Assistant, group copies into albums, queue research for new ones."""
    await load_shares(ma)
    albums = await _all(ma)
    ranked = await _all(ma, order_by="play_count_desc")
    rank = {a["uri"]: i + 1 for i, a in enumerate(ranked)}
    ignore = ignored_sources(conn)
    seen = set()
    for a in albums:
        uri = a.get("uri") or f"library://album/{a['item_id']}"
        if ignore and not describe_sources(a, ignore):
            continue  # only from sources left out (e.g. Plex)
        seen.add(uri)
        artist = ", ".join(x.get("name", "") for x in a.get("artists") or []) or None
        conn.execute("""
            INSERT INTO library_albums (ma_uri, name, artist, year, image, sources, play_rank, album_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ma_uri) DO UPDATE SET name = excluded.name, artist = excluded.artist, year = excluded.year,
              image = excluded.image, sources = excluded.sources, play_rank = excluded.play_rank,
              album_type = excluded.album_type, seen_at = datetime('now')""",
                     (uri, a.get("name") or "?", artist, a.get("year"), image_id(a), describe_sources(a, ignore), rank.get(uri),
                      (a.get("album_type") or "").lower() or None))
    gone = [r[0] for r in conn.execute("SELECT ma_uri FROM library_albums").fetchall() if r[0] not in seen]
    for uri in gone:  # removed from Music Assistant
        conn.execute("DELETE FROM library_albums WHERE ma_uri = ?", (uri,))
    prune_ignored(conn)
    repaired = repair_versions(conn)
    if repaired:
        log.info("detached %d wrongly attached copies", len(repaired))
    tracks = await _all(ma, "tracks")
    count_tracks(conn, tracks)
    grouped = regroup(conn)
    mark_singles(conn)
    singles = list_singles(conn, tracks)
    queued = queue_new(conn)
    set_setting(conn, "last_sync", datetime.now().astimezone().isoformat(timespec="seconds"))
    return {"copies": len(albums), "albums": grouped["albums"], "removed": len(gone), "queued": queued, "singles": singles}


# --- singles -------------------------------------------------------------
SINGLE_TYPES = {"single", "ep"}
WHOLE_SECONDS = 20 * 60  # one or two files this long are a whole concert or album, not a single


def is_single_copy(album_type: str | None, tracks: int | None, seconds: int | None) -> bool:
    """A single or EP, or only a track or two of an album (a song taken from a compilation, say)."""
    if (album_type or "").lower() in SINGLE_TYPES:
        return True
    if not tracks:  # not counted yet, or nothing of it in the library (saved from a streaming service)
        return False
    return tracks <= 2 and (seconds or 0) < WHOLE_SECONDS


def _fold(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _ascii(text).lower()).strip()



def count_tracks(conn: sqlite3.Connection, tracks: list[dict[str, Any]]) -> None:
    """How many tracks of each copy are in the library, and how long they run."""
    counts: dict[str, list[int]] = {}
    for t in tracks:
        uri = (t.get("album") or {}).get("uri")
        if uri:
            c = counts.setdefault(uri, [0, 0])
            c[0] += 1
            c[1] += int(t.get("duration") or 0)
    conn.execute("UPDATE library_albums SET tracks = 0, seconds = 0")
    for uri, (n, secs) in counts.items():
        conn.execute("UPDATE library_albums SET tracks = ?, seconds = ? WHERE ma_uri = ?", (n, secs, uri))


def list_singles(conn: sqlite3.Connection, tracks: list[dict[str, Any]]) -> int:
    """The tracks listed under Singles: from albums that are singles (every copy a single, an EP or a track or two),
    and tracks with no album. Returns how many."""
    copies = {r["ma_uri"]: r for r in conn.execute(
        "SELECT c.ma_uri, c.name, c.year, c.image, c.album_id, a.single FROM library_albums c "
        "LEFT JOIN albums a ON a.id = c.album_id")}
    conn.execute("DELETE FROM library_tracks")
    seen: set[tuple[str, str]] = set()
    n = 0
    for t in tracks:
        album = t.get("album") or {}
        copy = copies.get(album.get("uri") or "")
        if album.get("uri") and (copy is None or not copy["single"]):
            continue  # part of an album (or of a copy left out, e.g. Plex)
        artist = ", ".join(a.get("name", "") for a in t.get("artists") or []) or None
        key = (_fold(artist), _fold(t.get("name")))
        if key in seen:  # the same song in two copies (MP3 and FLAC): list it once
            continue
        seen.add(key)
        uri = t.get("uri") or f"library://track/{t.get('item_id')}"
        conn.execute("INSERT OR REPLACE INTO library_tracks (ma_uri, name, artist, album, album_uri, album_id, year, "
                     "seconds, image) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (uri, t.get("name") or "?", artist, (copy["name"] if copy else album.get("name")) or None,
                      album.get("uri"), copy["album_id"] if copy else None, copy["year"] if copy else None,
                      int(t.get("duration") or 0) or None, (copy["image"] if copy else None) or image_id(t)))
        n += 1
    return n


def mark_singles(conn: sqlite3.Connection) -> None:
    """An album is listed under Singles when every copy of it is one."""
    conn.execute("UPDATE albums SET single = 0")
    ids: dict[int, bool] = {}
    for row in conn.execute("SELECT album_id, album_type, tracks, seconds FROM library_albums WHERE album_id IS NOT NULL"):
        one = is_single_copy(row["album_type"], row["tracks"], row["seconds"])
        ids[row["album_id"]] = ids.get(row["album_id"], True) and one
    for album_id, single in ids.items():
        if single:
            conn.execute("UPDATE albums SET single = 1 WHERE id = ?", (album_id,))


def queue_new(conn: sqlite3.Connection) -> int:
    """Queue identification for albums not yet started, most-played first."""
    n = 0
    for row in conn.execute("SELECT * FROM albums WHERE status = 'new' ORDER BY play_rank IS NULL, play_rank, id").fetchall():
        n += queue_identify(conn, row)
    return n


def queue_identify(conn: sqlite3.Connection, album: sqlite3.Row, priority: int = 0) -> bool:
    best = copies(conn, album["id"])
    if not best:
        return False
    new = jobs.enqueue(conn, "find_album", {"artist": album["artist"] or "", "album": album["name"],
                                            "album_id": album["id"], "year": album["year"], "library_uri": best[0]["ma_uri"],
                                            "priority": priority},
                       dedupe_key=f"find:album:{album['id']}", priority=priority)
    conn.execute("UPDATE albums SET status = 'queued' WHERE id = ? AND status = 'new'", (album["id"],))
    return new is not None


def mark_not_found(conn: sqlite3.Connection, album_id: int | None, note: str) -> None:
    if album_id:
        conn.execute("UPDATE albums SET status = 'not_found', note = ? WHERE id = ? AND status != 'researched'",
                     (note[:400], album_id))


# --- priorities ----------------------------------------------------------
def prioritise(conn: sqlite3.Connection, album_id: int, priority: int = REQUESTED) -> str:
    """Move an album's research to the front. Returns its status afterwards."""
    album = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        return "unknown"
    if album["status"] == "researched":
        return "researched"
    if album["status"] == "not_found":
        if priority < REQUESTED:
            return "not_found"
        conn.execute("UPDATE albums SET status = 'new', note = NULL WHERE id = ?", (album_id,))
        conn.execute("DELETE FROM jobs WHERE dedupe_key = ? AND status IN ('done', 'failed')", (f"find:album:{album_id}",))
        album = conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if jobs.bump(conn, f"find:album:{album_id}", priority):
        # the identify job hands its priority on to research and the story, so record it there too
        conn.execute("UPDATE jobs SET payload = json_set(payload, '$.priority', MAX(IFNULL(json_extract(payload, '$.priority'), 0), ?)) "
                     "WHERE dedupe_key = ? AND status = 'queued'", (priority, f"find:album:{album_id}"))
    else:
        queue_identify(conn, album, priority)
    # research already queued for this album, and its notes, follow
    conn.execute("UPDATE jobs SET priority = MAX(priority, ?) WHERE status = 'queued' AND kind = 'research_album' "
                 "AND json_extract(payload, '$.album_id') = ?", (priority, album_id))
    return "queued"


def retry_not_found(conn: sqlite3.Connection, priority: int = 70) -> int:
    """Queue every album that couldn't be identified for another go (after the matching improves)."""
    n = 0
    for album in conn.execute("SELECT * FROM albums WHERE status = 'not_found'").fetchall():
        conn.execute("UPDATE albums SET status = 'new', note = NULL WHERE id = ?", (album["id"],))
        conn.execute("DELETE FROM jobs WHERE dedupe_key = ? AND status IN ('done', 'failed')", (f"find:album:{album['id']}",))
        n += queue_identify(conn, conn.execute("SELECT * FROM albums WHERE id = ?", (album["id"],)).fetchone(), priority)
    return n


def note_played(conn: sqlite3.Connection, album_uri: str | None) -> str | None:
    """Something from this album is playing: research it now, and write its story now."""
    if not album_uri or not URI.match(album_uri):
        return None
    album = album_for_uri(conn, album_uri)
    if album is None:
        return None
    conn.execute("UPDATE albums SET played_at = datetime('now') WHERE id = ?", (album["id"],))
    if album["status"] == "researched":
        if album["entity_id"]:  # reading more about it goes first, then its rewrite goes now too
            conn.execute("UPDATE jobs SET priority = MAX(priority, ?), run_after = MIN(run_after, datetime('now')), "
                         "payload = json_set(payload, '$.priority', ?) WHERE dedupe_key = ? AND status = 'queued'",
                         (REQUESTED, REQUESTED, f"more:{album['entity_id']}"))
        if album["entity_id"] and write_notes_now(conn, album["entity_id"]):
            return "notes"
        return None
    if album["status"] == "not_found":
        return None
    prioritise(conn, album["id"], REQUESTED)
    return "research"


def write_notes_now(conn: sqlite3.Connection, entity_id: int) -> bool:
    """Lift an album's queued notes past the overnight window."""
    return conn.execute("UPDATE jobs SET priority = MAX(priority, ?), run_after = MIN(run_after, datetime('now')) "
                        "WHERE kind = 'write_dossier' AND status = 'queued' "
                        "AND json_extract(payload, '$.entity_id') = ?", (REQUESTED, entity_id)).rowcount > 0


def notes_state(conn: sqlite3.Connection, entity_id: int) -> str | None:
    """'writing' while the notes job runs, 'next' if it's urgent, 'tonight' if it waits for the window."""
    row = conn.execute("SELECT status, priority FROM jobs WHERE kind = 'write_dossier' AND status IN ('queued', 'running') "
                       "AND json_extract(payload, '$.entity_id') = ? ORDER BY id DESC LIMIT 1", (entity_id,)).fetchone()
    if row is None:
        return None
    return "writing" if row["status"] == "running" else "next" if row["priority"] >= REQUESTED else "tonight"


# --- browsing ------------------------------------------------------------
FILTERS = {"all": "1", "stories": "d.status IN ('draft', 'approved')", "researching": "a.status IN ('new', 'queued')",
           "researched": "a.status = 'researched'", "not_found": "a.status = 'not_found'"}


# Sorted like a record shop (and Plex): by artist, ignoring a leading "The"; no artist files as "Various artists".
ARTIST_SORT = ("CASE WHEN a.artist IS NULL OR a.artist = '' THEN 'Various artists' "
               "WHEN a.artist LIKE 'The %' THEN substr(a.artist, 5) ELSE a.artist END")


def sort_letter(artist: str | None) -> str:
    """The A-Z section an artist files under; digits and symbols go under #."""
    name = (artist or "").strip()
    if not name:
        name = "Various artists"
    elif name.lower().startswith("the ") and len(name) > 4:
        name = name[4:]
    first = unicodedata.normalize("NFKD", name[:1]).encode("ascii", "ignore").decode().upper()
    return first if first.isalpha() else "#"


def browse(conn: sqlite3.Connection, show: str = "all", q: str = "", page: int = 1, per_page: int = 96,
           decade: int | None = None, genre: int | None = None, label: int | None = None) -> dict[str, Any]:
    """One page of the library: one card per album, whatever number of copies it has.
    Filters combine: a tab (all, with stories ...), text, decade, genre and label."""
    base = ("FROM albums a LEFT JOIN dossiers d ON d.entity_id = a.entity_id AND d.length = 'short' "
            "WHERE a.single = 0 AND {where}")  # singles are listed under Singles
    facet, fargs = "1", []
    if q.strip():
        facet += " AND (a.name LIKE ? OR a.artist LIKE ?)"
        fargs += [f"%{q.strip()}%"] * 2
    if decade is not None:
        facet += " AND a.year BETWEEN ? AND ?"
        fargs += [decade, decade + 9]
    for value, rel in ((genre, "has_genre"), (label, "released_by")):
        if value is not None:
            facet += f" AND EXISTS (SELECT 1 FROM relationships r WHERE r.source_id = a.entity_id AND r.type = '{rel}' AND r.target_id = ?)"
            fargs.append(value)
    where = f"({FILTERS.get(show, '1')}) AND {facet}"
    total = conn.execute("SELECT COUNT(*) " + base.format(where=where), fargs).fetchone()[0]
    rows = conn.execute(
        "SELECT a.*, d.status AS notes, (SELECT COUNT(*) FROM library_albums c WHERE c.album_id = a.id) AS copies "
        + base.format(where=where)
        + f" ORDER BY {ARTIST_SORT} COLLATE NOCASE, a.year, a.name COLLATE NOCASE LIMIT ? OFFSET ?",
        [*fargs, per_page, (max(page, 1) - 1) * per_page]).fetchall()
    albums = [dict(r) | {"letter": sort_letter(r["artist"])} for r in rows]
    # digits and symbols sort before A in SQL, so # stays first, as in the gutter
    counts = {k: conn.execute("SELECT COUNT(*) " + base.format(where=f"({w}) AND {facet}"), fargs).fetchone()[0]
              for k, w in FILTERS.items()}
    return {"albums": albums, "letters": sorted({a["letter"] for a in albums}), "total": total, "page": max(page, 1),
            "pages": max(1, -(-total // per_page)), "counts": counts}


UNKNOWN_ARTIST = {"[unknown]", "unknown", "unknown artist", ""}


def untagged(artist: str | None) -> bool:
    """Music Assistant's stand-in for a file with no artist tag."""
    return (artist or "").strip().lower() in UNKNOWN_ARTIST


def singles(conn: sqlite3.Connection, q: str = "", artist_ids: dict[str, int] | None = None) -> dict[str, Any]:
    """The Singles list: by artist like a record shop, then year and title. Files with no artist tag go last,
    on their own (often a whole album whose files were never tagged)."""
    args: list[Any] = []
    where = "1"
    if q.strip():
        where = "(t.name LIKE ? OR t.artist LIKE ? OR t.album LIKE ?)"
        args = [f"%{q.strip()}%"] * 3
    rows = conn.execute(f"""
        SELECT t.*, a.entity_id FROM library_tracks t LEFT JOIN albums a ON a.id = t.album_id
        WHERE {where} ORDER BY {ARTIST_SORT.replace('a.artist', 't.artist')} COLLATE NOCASE, t.year, t.name COLLATE NOCASE""",
                        args).fetchall()
    ids = artist_ids or {}
    tracks, loose = [], []
    for r in rows:
        if untagged(r["artist"]) and not r["album"]:
            loose.append(dict(r) | {"artist": None})
        else:
            tracks.append(dict(r) | {"letter": sort_letter(r["artist"]), "artist_id": ids.get(artist_key(r["artist"]))})
    return {"tracks": tracks, "untagged": loose, "letters": sorted({t["letter"] for t in tracks}),
            "total": len(tracks) + len(loose)}


def facet_options(conn: sqlite3.Connection) -> dict[str, Any]:
    """Decades and the most common genres, for the library's filter row."""
    decades = [dict(r) for r in conn.execute(
        "SELECT (year / 10) * 10 AS decade, COUNT(*) AS n FROM albums WHERE year IS NOT NULL GROUP BY 1 ORDER BY 1")]
    genres = [dict(r) for r in conn.execute("""
        SELECT g.id, g.name, COUNT(*) AS n FROM relationships r JOIN entities g ON g.id = r.target_id
        JOIN albums a ON a.entity_id = r.source_id WHERE r.type = 'has_genre'
        GROUP BY g.id ORDER BY n DESC, g.name LIMIT 40""")]
    return {"decades": decades, "genres": genres}


def queue_status(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT kind, status, COUNT(*) n FROM jobs GROUP BY kind, status").fetchall()
    by: dict[str, dict[str, int]] = {}
    for r in rows:
        by.setdefault(r["kind"], {})[r["status"]] = r["n"]
    lib = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) n FROM albums GROUP BY status")}
    lib["copies"] = conn.execute("SELECT COUNT(*) FROM library_albums").fetchone()[0]
    return {"jobs": by, "library": lib}


def position(conn: sqlite3.Connection, album_id: int) -> int | None:
    """Where an album's identification sits in the research queue (1 = next)."""
    job = conn.execute("SELECT id, priority FROM jobs WHERE dedupe_key = ? AND status = 'queued'",
                       (f"find:album:{album_id}",)).fetchone()
    if job is None:
        return None
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'queued' AND kind IN ('find_album', 'research_album') "
                        "AND (priority > ? OR (priority = ? AND id < ?))",
                        (job["priority"], job["priority"], job["id"])).fetchone()[0] + 1
