"""Playing things from Mneme, and what happens after: the album carries on from the chosen track,
then the speaker follows its plan: Mneme radio (more connected tracks, added as the queue runs low),
Music Assistant's own autoplay ("Don't stop the music"), or stop."""

from __future__ import annotations

import json
import logging
import random
import re
import sqlite3
from datetime import date
from typing import Any

from . import explorer, library

log = logging.getLogger(__name__)

MODES = {"maestro_radio": "Mneme radio: more music connected to what was playing",
         "ma_autoplay": "Music Assistant's “Don't stop the music”",
         "stop": "Stop at the end"}
DEFAULT_MODE = "maestro_radio"
TOP_UP = 6          # tracks Mneme adds each time the queue runs low
LOW_WATER = 1       # add more when this many tracks (or fewer) are left after the current one
COPY_ORDER = ("SELECT ma_uri, path, preferred FROM library_items WHERE entity_id = ? "
              "ORDER BY preferred DESC, CASE WHEN path LIKE '%filesystem%' THEN 0 ELSE 1 END, rowid")


def after_album_mode(conn: sqlite3.Connection) -> str:
    mode = library.get_setting(conn, "after_album") or DEFAULT_MODE
    return mode if mode in MODES else DEFAULT_MODE


async def resolve(conn: sqlite3.Connection, ma: Any, graph: Any, recs: list[int]) -> list[str]:
    """Music Assistant track URIs for recordings, each from its album's default copy."""
    uris, album_tracks = [], {}
    for rec in recs:
        t = graph.tracks.get(rec)
        if t is None:
            continue
        copy = conn.execute(COPY_ORDER, (t.album,)).fetchone()
        if copy is None:
            continue
        uri = copy["ma_uri"]
        if uri not in album_tracks:
            m = re.match(r"^([\w\-]+)://album/(.+)$", uri)
            album_tracks[uri] = (await ma.send("music/albums/album_tracks", item_id=m.group(2),
                                               provider_instance_id_or_domain=m.group(1)) or []) if m else []
        hit = next((x for x in album_tracks[uri] if (x.get("disc_number") or 1) == t.disc and x.get("track_number") == t.n), None) \
            or next((x for x in album_tracks[uri] if explorer.fold(x.get("name", "")) == explorer.fold(t.title)), None)
        if hit and hit.get("uri"):
            uris.append(hit["uri"])
    return uris


async def set_plan(conn: sqlite3.Connection, ma: Any, queue_id: str, user_id: int | None, known: list[str],
                   seed: int | None = None, mode: str | None = None) -> str:
    """Remember what Mneme just queued on a speaker and what should follow it."""
    mode = mode if mode in MODES else after_album_mode(conn)
    conn.execute("""INSERT INTO queue_plans (queue_id, mode, user_id, seed, known, extended_at) VALUES (?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(queue_id) DO UPDATE SET mode = excluded.mode, user_id = excluded.user_id, seed = excluded.seed,
                      known = excluded.known, extended_at = NULL, updated_at = datetime('now')""",
                 (queue_id, mode, user_id, seed, json.dumps(known[-400:])))
    try:  # Music Assistant's own autoplay only when that's the plan, so the two never both add music
        await ma.send("player_queues/autoplay", queue_id=queue_id, autoplay_enabled=mode == "ma_autoplay")
    except Exception as err:
        log.warning("couldn't set autoplay on %s: %s", queue_id, err)
    try:  # a speaker left on repeat-one plays the same song forever: what Mneme starts plays through
        await ma.send("player_queues/repeat", queue_id=queue_id, repeat_mode="off")
    except Exception as err:
        log.warning("couldn't turn repeat off on %s: %s", queue_id, err)
    return mode


def _plan(conn: sqlite3.Connection, queue_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM queue_plans WHERE queue_id = ? AND updated_at > datetime('now', '-12 hours')",
                        (queue_id,)).fetchone()


async def on_queue(conn: sqlite3.Connection, ma: Any, graph: Any, queue: dict[str, Any]) -> int:
    """Called on every queue update. Tops up Mneme radio when it runs low; returns tracks added."""
    queue_id = queue.get("queue_id")
    plan = _plan(conn, queue_id) if queue_id else None
    if plan is None or plan["mode"] != "maestro_radio":
        return 0
    current = queue.get("current_item") or {}
    item = current.get("media_item") or {}
    known = json.loads(plan["known"] or "[]")
    album_uri = (item.get("album") or {}).get("uri")
    if item.get("uri") not in known and album_uri not in known:
        conn.execute("DELETE FROM queue_plans WHERE queue_id = ?", (queue_id,))  # someone else took over this speaker
        return 0
    index, total = queue.get("current_index"), queue.get("items") or 0
    if index is None or total - index - 1 > LOW_WATER or plan["extended_at"] == index:
        return 0
    conn.execute("UPDATE queue_plans SET extended_at = ? WHERE queue_id = ?", (index, queue_id))
    seed = plan["seed"]
    la = library.album_for_uri(conn, album_uri) if album_uri else None
    entity = (la["entity_id"] if la else None) or explorer.match_album(conn, album_uri, (item.get("album") or {}).get("name"),
                                                                       [a.get("name") for a in item.get("artists") or []])
    if entity:
        t = explorer.track_credits(conn, entity, item.get("disc_number"), item.get("track_number"), item.get("name"))
        if t and t["recording_id"] in graph.tracks:
            seed = t["recording_id"]
    if seed is None or seed not in graph.tracks:
        seed = next(iter(graph.tracks), None)
        if seed is None:
            return 0
    from . import taste
    recent = {r[0] for r in conn.execute("SELECT recording_id FROM play_history WHERE recording_id IS NOT NULL "
                                         "AND played_at > datetime('now', '-1 day')")}
    never = set()
    if plan["user_id"]:
        never = {r[0] for r in conn.execute("SELECT entity_id FROM preferences WHERE user_id = ? AND kind = 'never_play'",
                                            (plan["user_id"],))}
    steps = graph.walk(seed, length=TOP_UP + 1, seed=random.randrange(1 << 30), never=never | recent - {seed})
    recs = [s["id"] for s in steps[1:]]
    uris = await resolve(conn, ma, graph, recs)
    if not uris:
        return 0
    await ma.send("player_queues/play_media", queue_id=queue_id, media=uris, option="add")
    conn.execute("UPDATE queue_plans SET known = ?, seed = ?, updated_at = datetime('now') WHERE queue_id = ?",
                 (json.dumps((known + uris)[-400:]), recs[-1], queue_id))
    log.info("Mneme radio on %s: added %s tracks after %s", queue_id, len(uris), item.get("name"))
    return len(uris)


# --- radio and mixes -------------------------------------------------------------
def radio_seed(conn: sqlite3.Connection, graph: Any, kind: str, entity_id: int) -> int | None:
    """A starting track for radio from a track, an album or a person."""
    if kind == "recording":
        return entity_id if entity_id in graph.tracks else None
    if kind == "album":
        return graph.start_track(entity_id)
    if kind == "person":
        mine = graph.by_person.get(entity_id) or set()
        return max(mine, key=lambda r: sum(len(graph.by_person[p]) > 1 for p in graph.tracks[r].credits), default=None)
    return None


def mixes(conn: sqlite3.Connection, graph: Any, atlas: Any, user: Any, today: date | None = None) -> list[dict[str, Any]]:
    """A few mixes for today: from your recommendations, around the people you've been listening to,
    from your favourite decade, and albums to rediscover. Same mixes all day; new ones tomorrow."""
    from . import recommend, taste
    day = (today or date.today()).toordinal()
    rnd = random.Random(day * 7919 + (user.id if user and not user.is_guest else 0))
    never = taste.never_play(conn, user)
    out = []

    def tracks_of(albums: list[int], n: int = 14) -> list[int]:
        picks = []
        for a in albums:
            on = [t.id for t in graph.tracks.values() if t.album == a and t.id not in never]
            if on:
                picks.append(rnd.choice(on))
        rnd.shuffle(picks)
        return picks[:n]

    recs = recommend.for_you(conn, atlas, user, limit=16)
    if recs:
        out.append({"key": "foryou", "title": "Your mix", "about": "One track from each album Mneme recommends for you.",
                    "tracks": tracks_of([r["id"] for r in recs])})
    played = taste.played_albums(conn, user, days=90)
    people: dict[int, float] = {}
    for album, weight in played.items():
        for t in (x for x in graph.tracks.values() if x.album == album):
            for p, (typ, role) in t.credits.items():
                # musicians, writers and producers make a mix's character; assistants and engineers don't
                if typ in ("performer", "composer", "producer") and "assist" not in (role or "") and len(graph.by_person[p]) > 3:
                    people[p] = people.get(p, 0) + weight
    for p in sorted(people, key=lambda p: -people[p])[:2]:
        start = radio_seed(conn, graph, "person", p)
        if start:
            walk = graph.walk(start, length=14, seed=rnd.randrange(1 << 30), never=never)
            out.append({"key": f"person-{p}", "title": f"{graph.people[p]} and friends",
                        "about": f"Starting with {graph.people[p]} and following the people they've worked with.",
                        "tracks": [s["id"] for s in walk], "person": p})
    decades: dict[int, float] = {}
    for album, weight in played.items():
        year = graph.albums.get(album, {}).get("year")
        if year:
            decades[year // 10 * 10] = decades.get(year // 10 * 10, 0) + weight
    if decades:
        d = max(decades, key=decades.get)
        pool = [a for a, info in graph.albums.items() if info["year"] and d <= info["year"] < d + 10]
        rnd.shuffle(pool)
        out.append({"key": f"decade-{d}", "title": f"The {d}s", "about": f"Your most-played decade, from across the library.",
                    "tracks": tracks_of(pool[:20])})
    old = [a for a in taste.likes(conn, user) if a in graph.albums and a not in played]
    if len(old) >= 3:
        out.append({"key": "rediscover", "title": "Rediscover", "about": "Albums you like that haven't played lately.",
                    "tracks": tracks_of(old)})
    return [m for m in out if len(m["tracks"]) >= 4]
