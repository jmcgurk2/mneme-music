"""Journeys: an ordered run of tracks from your library, each linked to the one before by a real
connection (the same sideman, another recording of the song, the same writer or studio), with a short
note saying why. Built from the credits, not written by the AI model, so it's instant and can't invent.
"""

from __future__ import annotations

import json
import random
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

PERSON_KINDS = ("performer", "composer", "lyricist", "producer", "engineer", "mixer", "arranger", "conductor", "remixer")
VERB = {"producer": "produced", "engineer": "engineered", "mixer": "mixed", "arranger": "arranged", "conductor": "conducted",
        "composer": "wrote", "lyricist": "wrote the words to", "remixer": "remixed"}


@dataclass
class Track:
    id: int
    title: str
    album: int
    disc: int
    n: int
    credits: dict[int, tuple[str, str]] = field(default_factory=dict)  # person -> (type, role)
    work: int | None = None


@dataclass
class JourneyGraph:
    tracks: dict[int, Track] = field(default_factory=dict)
    albums: dict[int, dict[str, Any]] = field(default_factory=dict)
    people: dict[int, str] = field(default_factory=dict)
    by_person: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    by_work: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    by_studio: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    studios: dict[int, str] = field(default_factory=dict)
    works: dict[int, str] = field(default_factory=dict)

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> "JourneyGraph":
        g = cls()
        owned = [r[0] for r in conn.execute("SELECT DISTINCT entity_id FROM library_items")]
        if not owned:
            return g
        marks = ",".join("?" * len(owned))
        for r in conn.execute(f"""
            SELECT e.id, e.name, e.year, e.extra,
              (SELECT GROUP_CONCAT(a.name, ', ') FROM relationships x JOIN entities a ON a.id = x.source_id
                 WHERE x.target_id = e.id AND x.type = 'artist_of') AS artist,
              (SELECT GROUP_CONCAT(x.source_id) FROM relationships x WHERE x.target_id = e.id AND x.type = 'artist_of') AS artist_ids
            FROM entities e WHERE e.id IN ({marks})""", owned):
            extra = json.loads(r["extra"] or "{}")
            g.albums[r["id"]] = {"id": r["id"], "name": r["name"], "year": r["year"], "artist": r["artist"] or "Various artists",
                                 "artist_ids": {int(x) for x in (r["artist_ids"] or "").split(",") if x},
                                 "compilation": "Compilation" in (extra.get("secondary_types") or [])}
        # one home per recording: a studio album rather than a compilation, earliest first
        homes: dict[int, tuple] = {}
        for r in conn.execute(f"SELECT r.source_id, r.target_id, r.role, t.name FROM relationships r JOIN entities t "
                              f"ON t.id = r.source_id WHERE r.type = 'track_on' AND r.target_id IN ({marks})", owned):
            a = g.albums[r["target_id"]]
            rank = (a["compilation"], a["year"] or 9999)
            if r["source_id"] not in homes or rank < homes[r["source_id"]][0]:
                disc, _, num = (r["role"] or "1-0").partition("-")
                homes[r["source_id"]] = (rank, Track(r["source_id"], r["name"], r["target_id"], int(disc or 1), int(num or 0)))
        g.tracks = {k: v[1] for k, v in homes.items()}
        recs = list(g.tracks)
        album_credits: dict[int, list[tuple]] = defaultdict(list)
        types = ",".join(f"'{t}'" for t in PERSON_KINDS)
        for r in conn.execute(f"""
            SELECT r.source_id AS who, p.name, r.type, r.role, r.target_id, t.kind FROM relationships r
            JOIN entities p ON p.id = r.source_id AND p.kind IN ('person', 'artist')
            JOIN entities t ON t.id = r.target_id
            WHERE r.type IN ({types}) AND t.kind IN ('recording', 'release_group', 'work')"""):
            g.people[r["who"]] = r["name"]
            if r["kind"] == "recording" and r["target_id"] in g.tracks:
                g.tracks[r["target_id"]].credits.setdefault(r["who"], (r["type"], r["role"] or r["type"]))
            elif r["kind"] == "release_group" and r["target_id"] in g.albums:
                album_credits[r["target_id"]].append((r["who"], r["type"], r["role"] or r["type"]))
            elif r["kind"] == "work":
                album_credits[-r["target_id"]].append((r["who"], r["type"], r["role"] or r["type"]))  # writers, by work
        from .explorer import CREDITS_SQL
        for r in conn.execute(f"SELECT c.who, c.role, c.album, p.name FROM ({CREDITS_SQL}) c JOIN entities p ON p.id = c.who "
                              f"WHERE c.type = 'member_of' AND c.album IN ({marks})", owned):
            g.people[r["who"]] = r["name"]
            album_credits[r["album"]].append((r["who"], "performer", r["role"] or "band member"))
            g.albums[r["album"]]["artist_ids"].add(r["who"])  # a member is one of the band's main artists
        for r in conn.execute("SELECT x.source_id, x.target_id, w.name FROM relationships x JOIN entities w ON w.id = x.target_id "
                              "WHERE x.type = 'performance_of'"):
            if r[0] in g.tracks:
                g.tracks[r[0]].work = r[1]
                g.works[r[1]] = r[2]
                g.by_work[r[1]].add(r[0])
        for t in g.tracks.values():
            for who, typ, role in album_credits.get(t.album, []):
                t.credits.setdefault(who, (typ, role))
            if t.work:
                for who, typ, role in album_credits.get(-t.work, []):
                    t.credits.setdefault(who, (typ, role))
            for who in t.credits:
                g.by_person[who].add(t.id)
        for r in conn.execute(f"SELECT r.source_id, s.id, s.name FROM relationships r JOIN entities s ON s.id = r.target_id "
                              f"WHERE s.kind = 'studio' AND r.source_id IN ({marks})", owned):
            base = r[2].split(": ")[0]
            g.studios[r[1]] = base
            g.by_studio[r[1]].add(r[0])
        return g

    # --- choosing the way ------------------------------------------------
    def start_track(self, album_id: int) -> int | None:
        """The album's most richly credited track: a good door into the graph."""
        on = [t for t in self.tracks.values() if t.album == album_id]
        if not on:
            return None
        return max(on, key=lambda t: (sum(len(self.by_person[p]) > 1 for p in t.credits), -t.disc, -t.n)).id

    def _is_main(self, person: int, album: int) -> bool:
        return person in self.albums[album]["artist_ids"]

    def candidates(self, cur: Track) -> list[tuple[float, int, dict[str, Any]]]:
        out: list[tuple[float, int, dict[str, Any]]] = []
        if cur.work:  # other recordings of the same song
            for other in self.by_work[cur.work]:
                if other != cur.id:
                    out.append((5.0, other, {"kind": "song", "work": cur.work}))
        for who, (typ, role) in cur.credits.items():
            mine = self._is_main(who, cur.album)
            for other in self.by_person[who]:
                if other == cur.id:
                    continue
                t2 = self.tracks[other]
                theirs = self._is_main(who, t2.album)
                if mine and theirs and self.albums[cur.album]["artist"] != self.albums[t2.album]["artist"]:
                    w = 3.5  # the same person in another band or on their own: a real thread
                elif mine and theirs:
                    w = 1.0  # more by the same band: allowed, but the least interesting link
                elif mine or theirs:
                    w = 3.0
                else:
                    w = 4.0  # the same session player, producer or writer turning up somewhere else
                if typ in ("composer", "lyricist"):
                    w = max(w, 3.0)
                out.append((w, other, {"kind": "person", "who": who, "role_a": role, "type_a": typ,
                                       "role_b": t2.credits[who][1], "type_b": t2.credits[who][0]}))
        for studio, albums in self.by_studio.items():
            if cur.album in albums:
                for a in albums - {cur.album}:
                    first = self.start_track(a)
                    if first:
                        out.append((0.8, first, {"kind": "studio", "studio": studio}))
        return out

    def walk(self, start: int, length: int = 10, seed: int = 0, never: set[int] = frozenset(),
             liked: set[int] = frozenset()) -> list[dict[str, Any]]:
        if start not in self.tracks:
            return []
        rnd = random.Random(seed)
        path = [start]
        notes: list[dict[str, Any] | None] = [None]
        albums_used = {self.tracks[start].album}
        artists_used: dict[str, int] = defaultdict(int)
        artists_used[self.albums[self.tracks[start].album]["artist"]] += 1
        works_used: dict[int, int] = defaultdict(int)
        if self.tracks[start].work:
            works_used[self.tracks[start].work] += 1
        while len(path) < length:
            cur = self.tracks[path[-1]]
            best: tuple[float, int, dict[str, Any]] | None = None
            last_kind = notes[-1]["kind"] if notes[-1] else None
            for w, other, why in self.candidates(cur):
                t2 = self.tracks[other]
                artist = self.albums[t2.album]["artist"]
                if other in path or t2.album in albums_used or other in never or t2.album in never or artists_used[artist] >= 2:
                    continue
                if t2.work and (works_used[t2.work] >= 2 or (why["kind"] == "song" and last_kind == "song")):
                    continue  # at most two versions of a song, never back to back
                score = w + rnd.random() * 1.5
                if artist != self.albums[cur.album]["artist"]:
                    score += 1.0  # keep it moving between artists
                if t2.album in liked or other in liked:
                    score += 1.5
                if best is None or score > best[0]:
                    best = (score, other, why)
            if best is None:
                break
            _, nxt, why = best
            path.append(nxt)
            notes.append(why)
            albums_used.add(self.tracks[nxt].album)
            if self.tracks[nxt].work:
                works_used[self.tracks[nxt].work] += 1
            artists_used[self.albums[self.tracks[nxt].album]["artist"]] += 1
        return [self.step(t, prev, why) for t, prev, why in zip(path, [None, *path[:-1]], notes)]

    # --- saying why ------------------------------------------------------
    def step(self, rec: int, prev: int | None, why: dict[str, Any] | None) -> dict[str, Any]:
        t = self.tracks[rec]
        a = self.albums[t.album]
        return {"id": rec, "title": t.title, "disc": t.disc, "n": t.n, "artist": a["artist"],
                "album": {"id": a["id"], "name": a["name"], "year": a["year"]},
                "note": self.note(prev, rec, why) if why and prev else None, "kind": why["kind"] if why else "start"}

    def note(self, prev: int, rec: int, why: dict[str, Any]) -> str:
        p, t = self.tracks[prev], self.tracks[rec]
        a = self.albums[t.album]
        if why["kind"] == "song":
            return f"Another recording of “{self.works.get(why['work'], t.title)}”, this time by {a['artist']}."
        if why["kind"] == "studio":
            return f"{a['name']} was also made at {self.studios[why['studio']]}."
        who = self.people.get(why["who"], "Someone")
        if self._is_main(why["who"], p.album) and self._is_main(why["who"], t.album):
            before = self.albums[p.album]["artist"]
            if before != a["artist"]:
                return (f"{who}, of {before}, again: this time with {a['artist']}, on {a['name']}"
                        + (f" ({a['year']})." if a["year"] else ".")) if who not in (before, a["artist"]) else \
                       f"{who} again, now as {a['artist']}: “{t.title}” from {a['name']}."
            return f"More from {who}: “{t.title}” from {a['name']}" + (f" ({a['year']})." if a["year"] else ".")
        before, now = did(why["type_a"], why["role_a"]), does(why["type_b"], why["role_b"])
        if before == did(why["type_b"], why["role_b"]):  # same job on both: say it once
            return f"{who} {before} “{p.title}”, and this one too."
        return f"{who} {before} “{p.title}”, and {now} this one."


def _role(typ: str, role: str | None) -> str | None:
    """The first two roles, or None when the role just repeats the type ('performer')."""
    parts = [r.strip() for r in (role or "").split(",") if r.strip() and r.strip() not in (typ, "performed", "performer")]
    return ", ".join(parts[:2]) + (" and more" if len(parts) > 2 else "") if parts else None


def did(typ: str, role: str | None) -> str:
    """Past tense, before a track title: 'played tenor saxophone on', 'sang lead vocals on', 'produced'."""
    r = _role(typ, role)
    if typ == "performer":
        if r and "vocal" in r:
            return f"sang {r} on"
        return f"played {r} on" if r else "played on"
    return {"producer": "produced", "engineer": "engineered", "mixer": "mixed", "arranger": "arranged",
            "conductor": "conducted", "composer": "wrote", "lyricist": "wrote the words to", "remixer": "remixed"}.get(typ, f"worked on")


def does(typ: str, role: str | None) -> str:
    """Present tense, before 'this one': 'plays tenor saxophone on', 'produced', 'wrote'."""
    r = _role(typ, role)
    if typ == "performer":
        if r and "vocal" in r:
            return f"sings {r} on"
        return f"plays {r} on" if r else "plays on"
    return did(typ, role)

