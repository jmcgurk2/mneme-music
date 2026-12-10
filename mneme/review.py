"""Reviewing stories: approve one, or flag it with a note. A flagged story is held back and rewritten
with the note given to the model (overnight, or now if asked)."""

from __future__ import annotations

import sqlite3
from typing import Any

from . import jobs

TABS = {"todo": "d.status = 'draft'", "approved": "d.status = 'approved'", "held": "d.status = 'rejected'",
        "flagged": "EXISTS (SELECT 1 FROM story_reviews r WHERE r.entity_id = d.entity_id AND r.verdict = 'flag' "
                   "AND r.id = (SELECT MAX(id) FROM story_reviews x WHERE x.entity_id = d.entity_id))"}


def listing(conn: sqlite3.Connection, tab: str = "todo", page: int = 1, per_page: int = 8) -> dict[str, Any]:
    where = TABS.get(tab, TABS["todo"])
    base = f"FROM dossiers d JOIN entities e ON e.id = d.entity_id WHERE d.length = 'full' AND {where}"
    total = conn.execute(f"SELECT COUNT(*) {base}").fetchone()[0]
    rows = conn.execute(f"""SELECT e.id, e.name, e.year, d.status, d.problems, d.created_at,
        (SELECT a.name FROM relationships r JOIN entities a ON a.id = r.source_id WHERE r.target_id = e.id AND r.type = 'artist_of' LIMIT 1) AS artist,
        (SELECT note FROM story_reviews s WHERE s.entity_id = e.id ORDER BY s.id DESC LIMIT 1) AS last_note,
        (SELECT verdict FROM story_reviews s WHERE s.entity_id = e.id ORDER BY s.id DESC LIMIT 1) AS last_verdict
        {base} ORDER BY d.created_at DESC LIMIT ? OFFSET ?""", (per_page, (max(page, 1) - 1) * per_page)).fetchall()
    counts = {k: conn.execute(f"SELECT COUNT(*) FROM dossiers d WHERE d.length = 'full' AND {w}").fetchone()[0]
              for k, w in TABS.items()}
    return {"albums": [dict(r) for r in rows], "total": total, "page": max(page, 1),
            "pages": max(1, -(-total // per_page)), "counts": counts}


def verdict(conn: sqlite3.Connection, entity_id: int, user_id: int | None, what: str, note: str = "",
            rewrite_now: bool = False) -> dict[str, Any]:
    if what not in ("approve", "flag"):
        raise ValueError(what)
    if not conn.execute("SELECT 1 FROM dossiers WHERE entity_id = ?", (entity_id,)).fetchone():
        raise LookupError(entity_id)
    note = " ".join((note or "").split())[:800]
    if what == "flag" and len(note) < 4:
        raise ValueError("say what's wrong, so the rewrite can fix it")
    conn.execute("INSERT INTO story_reviews (entity_id, user_id, verdict, note) VALUES (?, ?, ?, ?)",
                 (entity_id, user_id, what, note or None))
    if what == "approve":
        conn.execute("UPDATE dossiers SET status = 'approved' WHERE entity_id = ?", (entity_id,))
        return {"status": "approved"}
    conn.execute("UPDATE dossiers SET status = 'rejected' WHERE entity_id = ?", (entity_id,))
    n = conn.execute("SELECT COUNT(*) FROM story_reviews WHERE entity_id = ?", (entity_id,)).fetchone()[0]
    jobs.enqueue(conn, "write_dossier", {"entity_id": entity_id, "feedback": note}, dedupe_key=f"rewrite:{entity_id}:{n}",
                 priority=jobs.URGENT if rewrite_now else 50)
    return {"status": "rewriting" if rewrite_now else "rewrite tonight"}
