"""The relationship map: people and albums, with links folded up from tracks and songs to whole albums.

MusicBrainz credits most people on recordings ("guitar on Have a Cigar") or works ("composer of
Shine On"). For a map those become one person-album link carrying every role, so the picture
shows who worked on what, and a path reads "Roy Harper sang on Wish You Were Here, which ...".
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from . import headshots
from .explorer import CREDITS_SQL, initials

# What each link type is, for the filters
GROUP = {"artist_of": "artist", "member_of": "artist",
         "performer": "performer", "conductor": "performer", "remixer": "performer",
         "composer": "writer", "lyricist": "writer", "arranger": "writer",
         "producer": "production", "engineer": "production", "mixer": "production", "mastering": "production",
         "artwork": "art", "liner notes": "art",
         "recorded_at": "studio", "mastered_at": "studio", "mixed_at": "studio"}
GROUP_LABEL = {"artist": "Artist and band", "performer": "Performers", "writer": "Writers",
               "production": "Producers and engineers", "art": "Artwork and notes", "studio": "Studios"}
ROLE_WORD = {"artist_of": "artist", "member_of": "band member", "performer": "performed", "composer": "music", "lyricist": "words",
             "arranger": "arranged", "producer": "produced", "engineer": "engineered", "mixer": "mixed",
             "mastering": "mastered", "artwork": "artwork", "liner notes": "liner notes", "conductor": "conducted",
             "remixer": "remixed", "recorded_at": "recorded at", "mastered_at": "mastered at", "mixed_at": "mixed at"}

GROUP_REASON = {"artist": "same artist:", "performer": "both feature", "writer": "songs by",
                "production": "same production team:", "art": "artwork by", "studio": "both made at"}



@dataclass
class Link:
    roles: set[str] = field(default_factory=set)
    groups: set[str] = field(default_factory=set)
    tracks: set[str] = field(default_factory=set)
    whole: bool = False


@dataclass
class Atlas:
    """Every person-album and album-studio link, folded to album level."""
    nodes: dict[int, dict[str, Any]] = field(default_factory=dict)
    links: dict[tuple[int, int], Link] = field(default_factory=dict)  # (person or studio, album)
    by_node: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> "Atlas":
        a = cls()
        owned = {r[0] for r in conn.execute("SELECT DISTINCT entity_id FROM library_items")}
        types = tuple(GROUP)
        credit_rows = conn.execute(f"""
            SELECT c.who, c.type, c.role, c.album, c.track, p.kind, p.name, p.extra
            FROM ({CREDITS_SQL}) c JOIN entities p ON p.id = c.who AND p.kind IN ('person', 'artist')
            WHERE c.type IN ({",".join("?" * len(types))})""", types).fetchall()
        studio_rows = conn.execute("""
            SELECT r.source_id AS album, r.type, t.id AS who, t.name, t.extra FROM relationships r
            JOIN entities s ON s.id = r.source_id AND s.kind = 'release_group'
            JOIN entities t ON t.id = r.target_id AND t.kind = 'studio'""").fetchall()
        albums: set[int] = set()

        def add(who: int, kind: str, name: str, extra: str | None, album: int, typ: str, role: str | None,
                track: str | None) -> None:
            albums.add(album)
            a.nodes.setdefault(who, {"id": who, "kind": kind, "name": name, "initials": initials(name),
                                     "face": headshots.face_url(extra, who)})
            link = a.links.setdefault((who, album), Link())
            text = role or ROLE_WORD.get(typ, typ)
            if typ in ("composer", "lyricist"):
                text = ROLE_WORD[typ]
            link.roles.update(" ".join(part.split()).lower() for part in text.split(",") if part.strip())
            link.groups.add(GROUP.get(typ, "performer"))
            if track:
                link.tracks.add(track)
            else:
                link.whole = True
            a.by_node[who].add(album)
            a.by_node[album].add(who)

        for r in credit_rows:
            add(r["who"], r["kind"], r["name"], r["extra"], r["album"], r["type"], r["role"], r["track"])
        for r in studio_rows:
            add(r["who"], "studio", r["name"], r["extra"], r["album"], r["type"], None, None)
        for row in conn.execute(f"SELECT id, name, year, extra FROM entities WHERE id IN ({','.join('?' * len(albums))})",
                                tuple(albums)) if albums else []:
            a.nodes[row["id"]] = {"id": row["id"], "kind": "album", "name": row["name"], "year": row["year"],
                                  "art": f"/art/{row['id']}", "owned": row["id"] in owned}
        return a

    def link(self, x: int, y: int) -> Link | None:
        return self.links.get((x, y)) or self.links.get((y, x))

    def describe(self, who: int, album: int) -> str:
        """Short role text for a link, e.g. "guitar, vocals on 3 tracks"."""
        link = self.link(who, album)
        if link is None:
            return ""
        ordered = sorted(link.roles)
        if {"music", "words"} <= link.roles:  # a songwriter: "music and words", not two separate jobs
            ordered = ["music and words"] + [r for r in ordered if r not in ("music", "words")]
        roles = ", ".join(ordered[:4]) + ("…" if len(ordered) > 4 else "")
        if link.whole or not link.tracks:
            return roles
        if len(link.tracks) == 1:
            return f"{roles} on “{next(iter(link.tracks))}”"
        return f"{roles} on {len(link.tracks)} tracks"

    def weight(self, who: int, album: int) -> int:
        link = self.link(who, album)
        if link is None:
            return 0
        return (100 if "artist" in link.groups else 0) + (10 if link.whole else 0) + len(link.tracks) + len(link.roles)

    def around(self, centre: int, groups: set[str] | None = None, ring1: int = 28, ring2: int = 14) -> dict[str, Any]:
        """The centre, its direct links (ring 1) and the strongest next step out (ring 2)."""
        if centre not in self.nodes:
            raise KeyError(centre)

        def ok(x: int, y: int) -> bool:
            return not groups or bool(self.link(x, y).groups & groups)

        first = [n for n in self.by_node.get(centre, ()) if ok(centre, n)]
        first.sort(key=lambda n: (-self.weight(centre, n), self.nodes[n]["name"]))
        first = first[:ring1]
        score: dict[int, int] = defaultdict(int)
        for n in first:
            for m in self.by_node.get(n, ()):
                if m != centre and m not in first and ok(n, m):
                    score[m] += 1 + self.weight(n, m) // 10
        # people seen on several of these albums, or albums sharing several of these people
        second = sorted(score, key=lambda m: (-score[m], self.nodes[m]["name"]))
        second = [m for m in second if score[m] >= 2 or len(score) <= ring2][:ring2]
        keep = [centre, *first, *second]
        kept = set(keep)
        edges = []
        for x in keep:
            for y in self.by_node.get(x, ()):
                if y in kept and x < y and ok(x, y):
                    who, album = (x, y) if self.nodes[y]["kind"] == "album" else (y, x)
                    edges.append({"source": who, "target": album, "label": self.describe(who, album),
                                  "groups": sorted(self.link(who, album).groups)})
        ring = {centre: 0} | {n: 1 for n in first} | {n: 2 for n in second}
        return {"centre": centre, "nodes": [self.nodes[n] | {"ring": ring[n]} for n in keep], "edges": edges,
                "more": max(0, len([n for n in self.by_node.get(centre, ()) if ok(centre, n)]) - len(first))}

    def path(self, start: int, goal: int, max_steps: int = 8) -> list[dict[str, Any]] | None:
        """Shortest chain of person-album links between two nodes, each step described."""
        if start not in self.nodes or goal not in self.nodes:
            return None
        if start == goal:
            return []
        prev: dict[int, int] = {}
        depth = {start: 0}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            if depth[node] >= max_steps:
                continue
            for nxt in sorted(self.by_node.get(node, ())):
                if nxt in depth:
                    continue
                depth[nxt] = depth[node] + 1
                prev[nxt] = node
                if nxt == goal:
                    chain = [goal]
                    while chain[-1] != start:
                        chain.append(prev[chain[-1]])
                    chain.reverse()
                    steps = []
                    for x, y in zip(chain, chain[1:]):
                        who, album = (x, y) if self.nodes[y]["kind"] == "album" else (y, x)
                        steps.append({"from": self.nodes[x], "to": self.nodes[y], "label": self.describe(who, album)})
                    return steps
                queue.append(nxt)
        return None

    GROUP_ORDER = ("artist", "performer", "writer", "production", "art", "studio")

    def focus(self, centre: int, per_group_also: int = 12) -> dict[str, Any]:
        """The centre's direct connections, sorted into groups (one group each, its strongest role), each with
        the things its members most share beyond the centre ("also connected")."""
        if centre not in self.nodes:
            raise KeyError(centre)
        groups: dict[str, list[dict[str, Any]]] = {g: [] for g in self.GROUP_ORDER}
        for n in self.by_node.get(centre, ()):
            link = self.link(centre, n)
            g = next((g for g in self.GROUP_ORDER if g in link.groups), "performer")
            who, album = (n, centre) if self.nodes[centre]["kind"] == "album" else (centre, n)
            groups[g].append(self.nodes[n] | {"role": self.describe(who, album), "weight": self.weight(who, album)})
        out = []
        for g in self.GROUP_ORDER:
            items = sorted(groups[g], key=lambda x: (-x["weight"], x["name"]))
            if not items:
                continue
            ids = {x["id"] for x in items}
            score: dict[int, int] = defaultdict(int)
            for x in items:
                for m in self.by_node.get(x["id"], ()):
                    if m != centre and m not in ids:
                        score[m] += 1
            also = sorted(score, key=lambda m: (-score[m], self.nodes[m]["name"]))[:per_group_also]
            out.append({"key": g, "label": GROUP_LABEL[g], "items": items,
                        "also": [self.nodes[m] | {"n": score[m]} for m in also]})
        return {"centre": self.nodes[centre] | {"links": len(self.by_node.get(centre, ()))}, "groups": out}

    def universe(self, everyone: bool = False, genres: dict[int, str] | None = None,
                 plays: dict[int, int] | None = None) -> dict[str, Any]:
        """The whole graph for the 3D view: albums, and the people (and places) who connect two or more of them
        (or everyone). Each person gets the group they're most often in; each album its year, main genre, main
        artist and how often it's been played (so the tour can favour what's actually listened to)."""
        genres, plays = genres or {}, plays or {}
        keep = set()
        for nid, node in self.nodes.items():
            if node["kind"] == "album" or everyone or len(self.by_node.get(nid, ())) >= 2:
                keep.add(nid)
        nodes, links = [], []
        for nid in keep:
            n = self.nodes[nid]
            if n["kind"] == "album":
                artist = next((who for who in sorted(self.by_node.get(nid, ()))
                               if "artist" in self.link(who, nid).groups), None)
                nodes.append({"id": nid, "k": "album", "name": n["name"], "year": n.get("year"), "owned": n.get("owned"),
                              "genre": genres.get(nid), "deg": len(self.by_node.get(nid, ())),
                              "artist": artist, "plays": plays.get(nid, 0)})
            else:
                count: dict[str, int] = defaultdict(int)
                for album in self.by_node.get(nid, ()):
                    for g in self.link(nid, album).groups:
                        count[g] += 1
                group = max(count, key=lambda g: (count[g], -self.GROUP_ORDER.index(g))) if count else "performer"
                nodes.append({"id": nid, "k": n["kind"], "name": n["name"], "g": group, "face": n.get("face"),
                              "deg": len(self.by_node.get(nid, ()))})
        for (who, album), link in self.links.items():
            if who in keep and album in keep:
                g = next((g for g in self.GROUP_ORDER if g in link.groups), "performer")
                links.append({"s": who, "t": album, "g": g})
        return {"nodes": nodes, "links": links}

    def related_albums(self, album: int, limit: int = 8) -> list[dict[str, Any]]:
        """Other albums sharing people with this one, strongest first, with who links them and how."""
        shared: dict[int, list[tuple[int, str]]] = defaultdict(list)
        for who in self.by_node.get(album, ()):
            if self.nodes[who]["kind"] == "album":
                continue
            for other in self.by_node.get(who, ()):
                if other != album and self.nodes[other]["kind"] == "album":
                    groups = self.link(who, album).groups & self.link(who, other).groups
                    shared[other].append((who, next(iter(sorted(groups)), "performer")))
        def strength(item: tuple[int, list[tuple[int, str]]]) -> tuple:
            other, links = item
            return (-len(links), -sum(g in ("production", "studio") for _, g in links), self.nodes[other]["name"])
        out = []
        for other, links in sorted(shared.items(), key=strength)[:limit]:
            by_group: dict[str, list[str]] = defaultdict(list)
            for who, g in links:
                by_group[g].append(self.nodes[who]["name"])
            why = "; ".join(f"{GROUP_REASON[g]} {', '.join(sorted(names)[:3])}{'…' if len(names) > 3 else ''}"
                            for g, names in sorted(by_group.items(), key=lambda kv: -len(kv[1])))
            out.append(self.nodes[other] | {"why": why, "shared": len(links)})
        return out

    def collaborators(self, person: int, limit: int = 12) -> list[dict[str, Any]]:
        """People who appear on the most albums with this person."""
        mine = {a for a in self.by_node.get(person, ()) if self.nodes[a]["kind"] == "album"}
        count: dict[int, set[int]] = defaultdict(set)
        for album in mine:
            for who in self.by_node.get(album, ()):
                if who != person and self.nodes[who]["kind"] in ("person", "artist"):
                    count[who].add(album)
        best = sorted(count, key=lambda w: (-len(count[w]), self.nodes[w]["name"]))
        best = [w for w in best if len(count[w]) >= 2 or len(mine) == 1][:limit]
        return [self.nodes[w] | {"albums": sorted(self.nodes[a]["name"] for a in count[w])} for w in best]

    def find(self, q: str, limit: int = 8) -> list[dict[str, Any]]:
        """Names starting with, then containing, what was typed: for the path finder's boxes."""
        q = q.strip().lower()
        if len(q) < 2:
            return []
        hits = [n for n in self.nodes.values() if q in n["name"].lower()]
        hits.sort(key=lambda n: (not n["name"].lower().startswith(q), -len(self.by_node.get(n["id"], ())), n["name"]))
        return [{"id": n["id"], "name": n["name"], "kind": n["kind"]} for n in hits[:limit]]
