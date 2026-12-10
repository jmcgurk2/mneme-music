"""The relationship graph, loaded from SQLite into memory for map views and paths."""

from __future__ import annotations

import sqlite3
from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Edge:
    other: int
    type: str
    role: str | None
    outgoing: bool


@dataclass
class Graph:
    names: dict[int, str] = field(default_factory=dict)
    kinds: dict[int, str] = field(default_factory=dict)
    adj: dict[int, list[Edge]] = field(default_factory=dict)

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> Graph:
        g = cls()
        for r in conn.execute("SELECT id, name, kind FROM entities"):
            g.names[r["id"]] = r["name"]
            g.kinds[r["id"]] = r["kind"]
            g.adj.setdefault(r["id"], [])
        for r in conn.execute("SELECT source_id, type, target_id, role FROM relationships"):
            g.adj.setdefault(r["source_id"], []).append(Edge(r["target_id"], r["type"], r["role"], True))
            g.adj.setdefault(r["target_id"], []).append(Edge(r["source_id"], r["type"], r["role"], False))
        return g

    def neighbourhood(self, centre: int, depth: int = 2, types: set[str] | None = None,
                      limit: int = 200) -> dict[str, list]:
        """Nodes and edges within `depth` steps, for the map view."""
        seen = {centre: 0}
        edges = []
        queue = deque([centre])
        while queue and len(seen) < limit:
            node = queue.popleft()
            if seen[node] >= depth:
                continue
            for e in self.adj.get(node, []):
                if types and e.type not in types:
                    continue
                a, b = (node, e.other) if e.outgoing else (e.other, node)
                edges.append({"source": a, "target": b, "type": e.type, "role": e.role})
                if e.other not in seen and len(seen) < limit:
                    seen[e.other] = seen[node] + 1
                    queue.append(e.other)
        nodes = [{"id": n, "name": self.names.get(n), "kind": self.kinds.get(n), "depth": d}
                 for n, d in seen.items()]
        kept = set(seen)
        unique = {(e["source"], e["target"], e["type"], e["role"]): e for e in edges
                  if e["source"] in kept and e["target"] in kept}
        return {"nodes": nodes, "edges": list(unique.values())}

    def shortest_path(self, start: int, goal: int, max_depth: int = 6) -> list[dict] | None:
        """Breadth-first search: the chain of links connecting two entities."""
        if start == goal:
            return []
        prev: dict[int, tuple[int, Edge]] = {}
        depth = {start: 0}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            if depth[node] >= max_depth:
                continue
            for e in self.adj.get(node, []):
                if e.other in depth:
                    continue
                depth[e.other] = depth[node] + 1
                prev[e.other] = (node, e)
                if e.other == goal:
                    return self._unwind(prev, start, goal)
                queue.append(e.other)
        return None

    def _unwind(self, prev: dict[int, tuple[int, Edge]], start: int, goal: int) -> list[dict]:
        steps = []
        node = goal
        while node != start:
            parent, e = prev[node]
            steps.append({"from": parent, "from_name": self.names.get(parent), "type": e.type,
                          "role": e.role, "outgoing": e.outgoing, "to": node, "to_name": self.names.get(node)})
            node = parent
        return list(reversed(steps))
