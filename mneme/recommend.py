"""Recommendations with their reasons: albums in your library connected to what you've been playing
and what you like, through the people who made them. Nothing on your never-play list, nothing you
played in the last fortnight."""

from __future__ import annotations

import sqlite3
from typing import Any

from . import auth, taste
from .mapview import Atlas

RECENT_DAYS = 14
PER_SEED = 3


def for_you(conn: sqlite3.Connection, atlas: Atlas, user: auth.User | None, limit: int = 8) -> list[dict[str, Any]]:
    seeds = taste.played_albums(conn, user)
    for a in taste.likes(conn, user):
        if a in atlas.nodes and atlas.nodes[a]["kind"] == "album":
            seeds[a] = seeds.get(a, 0) + 3.0
    if not seeds:
        return []
    never = taste.never_play(conn, user)
    recent = {r[0] for r in conn.execute("SELECT DISTINCT entity_id FROM play_history WHERE entity_id IS NOT NULL "
                                         "AND played_at > datetime('now', ?)", (f"-{RECENT_DAYS} days",))}
    score: dict[int, float] = {}
    reason: dict[int, tuple[float, int, str]] = {}
    for seed, weight in sorted(seeds.items(), key=lambda kv: -kv[1])[:25]:
        if seed not in atlas.nodes:
            continue
        for rel in atlas.related_albums(seed, limit=40):
            c = rel["id"]
            if not rel.get("owned") or c in recent or c in never or c in seeds:
                continue
            gain = weight * (1 + rel["shared"])
            score[c] = score.get(c, 0) + gain
            if c not in reason or gain > reason[c][0]:
                reason[c] = (gain, seed, rel["why"])
    # no more than three suggestions from any one album you played, so one favourite doesn't fill the row
    best, per_seed = [], {}
    for c in sorted(score, key=lambda c: -score[c]):
        seed = reason[c][1]
        if per_seed.get(seed, 0) < PER_SEED:
            best.append(c)
            per_seed[seed] = per_seed.get(seed, 0) + 1
        if len(best) == limit:
            break
    return [atlas.nodes[c] | {"because": atlas.nodes[reason[c][1]]["name"], "because_id": reason[c][1],
                              "why": reason[c][2]} for c in best]
