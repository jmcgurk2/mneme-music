"""Headshots for people: Wikidata image (P18) found by MusicBrainz artist ID (P434), file from
Wikimedia Commons, cached locally with its author and licence so every photo can be credited."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import unquote


from .clients.wikipedia import WikidataClient

log = logging.getLogger(__name__)
BATCH = 100
MBID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _extra(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT extra FROM entities WHERE id = ?", (entity_id,)).fetchone()
    return json.loads(row[0] or "{}") if row else {}


def _set_extra(conn: sqlite3.Connection, entity_id: int, **values: Any) -> None:
    extra = _extra(conn, entity_id) | values
    conn.execute("UPDATE entities SET extra = ?, updated_at = datetime('now') WHERE id = ?",
                 (json.dumps(extra), entity_id))


def query_for(mbids: list[str]) -> str:
    values = " ".join(f'"{m}"' for m in mbids if MBID.match(m))
    return ("SELECT ?mbid ?item ?image WHERE { VALUES ?mbid { " + values + " } "
            "?item wdt:P434 ?mbid . OPTIONAL { ?item wdt:P18 ?image } }")


async def link_people(conn: sqlite3.Connection, wikidata: WikidataClient, limit: int = 1000) -> int:
    """Find Wikidata items and image file names for people and artists not yet looked up."""
    todo = conn.execute(
        "SELECT id, mbid FROM entities WHERE kind IN ('person', 'artist') AND mbid IS NOT NULL "
        "AND json_extract(extra, '$.face_checked') IS NULL LIMIT ?", (limit,)).fetchall()
    found = 0
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        rows = await wikidata.sparql(query_for([r["mbid"] for r in chunk]))
        by_mbid: dict[str, dict[str, str]] = {}
        for row in rows:  # several images possible: keep the first
            by_mbid.setdefault(row["mbid"], row)
        for r in chunk:
            hit = by_mbid.get(r["mbid"])
            if hit:
                qid = hit["item"].rsplit("/", 1)[-1]
                conn.execute("UPDATE entities SET wikidata = COALESCE(wikidata, ?) WHERE id = ?", (qid, r["id"]))
            image = hit.get("image") if hit else None
            filename = unquote(image.rsplit("/", 1)[-1]) if image else None
            _set_extra(conn, r["id"], face_checked=True, face_file=filename)
            found += bool(filename)
    return found


async def fetch_face(conn: sqlite3.Connection, wikidata: WikidataClient, entity_id: int, folder: Path) -> Path | None:
    """Download and cache one person's photo, recording its credit. None when there is no photo."""
    extra = _extra(conn, entity_id)
    path = folder / f"{entity_id}.jpg"
    if extra.get("face_credit") and path.exists():
        return path
    filename = extra.get("face_file")
    if not filename:
        return None
    info = await wikidata.commons_file(filename)
    if not info or not info.get("thumb"):
        _set_extra(conn, entity_id, face_file=None)
        return None
    resp = await wikidata.client.get(info["thumb"], follow_redirects=True)
    if resp.status_code != 200 or not resp.headers.get("content-type", "").startswith("image/"):
        return None
    folder.mkdir(parents=True, exist_ok=True)
    path.write_bytes(resp.content)
    _set_extra(conn, entity_id, face_credit={k: info[k] for k in ("author", "licence", "licence_url", "page")})
    return path


async def fetch_missing(conn: sqlite3.Connection, wikidata: WikidataClient, folder: Path, limit: int = 500) -> int:
    """Download photos found by link_people that aren't cached yet."""
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM entities WHERE json_extract(extra, '$.face_file') IS NOT NULL "
        "AND json_extract(extra, '$.face_credit') IS NULL LIMIT ?", (limit,))]
    n = 0
    for entity_id in ids:
        try:
            n += await fetch_face(conn, wikidata, entity_id, folder) is not None
        except Exception as err:  # one bad file shouldn't stop the rest
            log.warning("photo for entity %s failed: %s", entity_id, err)
    return n


def face_url(extra_json: str | None, entity_id: int) -> str | None:
    """The cached photo's URL, or None so the page shows initials."""
    return f"/face/{entity_id}" if json.loads(extra_json or "{}").get("face_credit") else None


def credit(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any] | None:
    return _extra(conn, entity_id).get("face_credit")

