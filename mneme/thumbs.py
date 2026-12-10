"""Small (250 px) album covers from the Cover Art Archive, kept on disk. The Universe shows hundreds at
once, so a background job fetches them ahead of time; the page then only reads local files."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException
from fastapi.responses import FileResponse

CACHE = {"Cache-Control": "public, max-age=2592000"}


def paths(data_dir: Path, entity_id: int) -> tuple[Path, Path]:
    folder = data_dir / "art"
    return folder / f"{entity_id}-250.jpg", folder / f"{entity_id}-250.none"


async def fetch(client: httpx.AsyncClient, data_dir: Path, entity_id: int, mbid: str) -> bool:
    path, miss = paths(data_dir, entity_id)
    if path.exists() or miss.exists():
        return path.exists()
    try:
        resp = await client.get(f"https://coverartarchive.org/release-group/{mbid}/front-250")
    except httpx.HTTPError:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if resp.status_code == 200 and resp.content:
        path.write_bytes(resp.content)
        return True
    if resp.status_code == 404:
        miss.touch()
    return False


async def serve(conn: sqlite3.Connection, settings: Any, entity_id: int) -> FileResponse:
    row = conn.execute("SELECT mbid FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if row is None or not row["mbid"]:
        raise HTTPException(404)
    path, _ = paths(settings.data_dir, entity_id)
    if not path.exists():
        async with httpx.AsyncClient(headers={"User-Agent": settings.user_agent}, timeout=20, follow_redirects=True) as client:
            await fetch(client, settings.data_dir, entity_id, row["mbid"])
    if path.exists():
        return FileResponse(path, media_type="image/jpeg", headers=CACHE)
    raise HTTPException(404, "no cover")


async def prefetch(conn: sqlite3.Connection, settings: Any, limit: int = 2000) -> int:
    """Fetch covers for albums that don't have one cached, a few at a time."""
    todo = [(r[0], r[1]) for r in conn.execute("SELECT id, mbid FROM entities WHERE kind = 'release_group' AND mbid IS NOT NULL")
            if not any(p.exists() for p in paths(settings.data_dir, r[0]))][:limit]
    got = 0
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(headers={"User-Agent": settings.user_agent}, timeout=20, follow_redirects=True) as client:
        async def one(eid: int, mbid: str) -> None:
            nonlocal got
            async with sem:
                got += await fetch(client, settings.data_dir, eid, mbid)
        await asyncio.gather(*(one(e, m) for e, m in todo))
    return got
