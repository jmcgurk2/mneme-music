"""Listening history and preferences: what played, who it's credited to, likes and the never-play list."""

from __future__ import annotations

import sqlite3
from typing import Any

from . import auth, explorer, library

KINDS = ("like", "never_play")
ATTRIBUTE_HOURS = 4  # tracks that follow an album someone started in Mneme count as theirs for this long


def log_track(conn: sqlite3.Connection, player: str, queue_item: str | None, item: dict[str, Any]) -> bool:
    """Record a track Music Assistant started playing. Credited to the Mneme user who started that
    album on that speaker recently; otherwise a household play (no person). Logged once per play."""
    if not item.get("uri"):
        return False
    album = item.get("album") or {}
    artists = [a.get("name") for a in item.get("artists") or [] if a.get("name")]
    la = library.album_for_uri(conn, album.get("uri") or "") if album.get("uri") else None
    entity_id = (la["entity_id"] if la else None) or explorer.match_album(conn, album.get("uri"), album.get("name"), artists)
    recording = None
    if entity_id:
        t = explorer.track_credits(conn, entity_id, item.get("disc_number"), item.get("track_number"), item.get("name"))
        recording = t["recording_id"] if t else None
    who = conn.execute(f"""
        SELECT user_id FROM play_history WHERE player = ? AND user_id IS NOT NULL AND queue_item IS NULL
          AND played_at > datetime('now', '-{ATTRIBUTE_HOURS} hours')
          AND (entity_id = ? OR album_id = ?) ORDER BY id DESC LIMIT 1""",
                       (player, entity_id or -1, la["id"] if la else -1)).fetchone()
    cur = conn.execute(
        "INSERT OR IGNORE INTO play_history (user_id, entity_id, ma_uri, player, title, artist, album_id, recording_id, queue_item) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (who[0] if who else None, entity_id, item["uri"], player, item.get("name"), ", ".join(artists) or None,
         la["id"] if la else None, recording, queue_item or item["uri"]))
    return cur.rowcount > 0


def set_pref(conn: sqlite3.Connection, user: auth.User, entity_id: int, kind: str, on: bool) -> None:
    if kind not in KINDS:
        raise ValueError(kind)
    if on:
        auth.set_preference(conn, user, entity_id, kind)
        # liking something takes it off the never-play list, and the other way round
        other = "never_play" if kind == "like" else "like"
        conn.execute("DELETE FROM preferences WHERE user_id = ? AND entity_id = ? AND kind = ?", (user.id, entity_id, other))
    else:
        conn.execute("DELETE FROM preferences WHERE user_id = ? AND entity_id = ? AND kind = ?", (user.id, entity_id, kind))


def prefs_for(conn: sqlite3.Connection, user: auth.User | None, entity_ids: list[int]) -> dict[int, set[str]]:
    if user is None or user.is_guest or not entity_ids:
        return {}
    out: dict[int, set[str]] = {}
    for r in conn.execute(f"SELECT entity_id, kind FROM preferences WHERE user_id = ? AND entity_id IN "
                          f"({','.join('?' * len(entity_ids))})", (user.id, *entity_ids)):
        out.setdefault(r[0], set()).add(r[1])
    return out


def never_play(conn: sqlite3.Connection, user: auth.User | None) -> set[int]:
    if user is None or user.is_guest:
        return set()
    return {r[0] for r in conn.execute("SELECT entity_id FROM preferences WHERE user_id = ? AND kind = 'never_play'", (user.id,))}


def likes(conn: sqlite3.Connection, user: auth.User | None) -> set[int]:
    if user is None or user.is_guest:
        return set()
    return {r[0] for r in conn.execute("SELECT entity_id FROM preferences WHERE user_id = ? AND kind = 'like'", (user.id,))}


def history(conn: sqlite3.Connection, user: auth.User | None, limit: int = 60, household: bool = False) -> list[dict[str, Any]]:
    """Recent tracks: this person's plus household plays (started outside Mneme), or the whole household's,
    which includes other people's."""
    where = "1" if household or user is None or user.is_guest else "(h.user_id = ? OR h.user_id IS NULL)"
    args = [] if where == "1" else [user.id]
    return [dict(r) for r in conn.execute(f"""
        SELECT h.played_at, h.title, h.artist, h.entity_id, h.album_id, h.ma_uri, h.user_id,
          COALESCE(e.name, a.name) AS album, a.image
        FROM play_history h LEFT JOIN entities e ON e.id = h.entity_id LEFT JOIN albums a ON a.id = h.album_id
        WHERE {where} AND h.title IS NOT NULL ORDER BY h.id DESC LIMIT ?""", (*args, limit))]


def played_albums(conn: sqlite3.Connection, user: auth.User | None, days: int = 60) -> dict[int, float]:
    """Researched albums this person (or, for guests, the household) played lately: album entity -> weight,
    recent plays counting more."""
    who = "" if user is None or user.is_guest else "AND (h.user_id = ? OR h.user_id IS NULL)"
    args = [] if not who else [user.id]
    out: dict[int, float] = {}
    for r in conn.execute(f"""
        SELECT h.entity_id, julianday('now') - julianday(h.played_at) AS age, h.user_id IS NOT NULL AS mine
        FROM play_history h WHERE h.entity_id IS NOT NULL AND h.played_at > datetime('now', ?) {who}""",
                          (f"-{days} days", *args)):
        out[r[0]] = out.get(r[0], 0) + (2.0 if r[2] else 1.0) / (1 + r[1] / 7)
    return out
