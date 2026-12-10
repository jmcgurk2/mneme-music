"""MusicBrainz web service client (JSON), limited to 1 request per second.

Credits come from release-group -> release -> recordings with artist and work
relationships ("inc=artist-rels+recording-level-rels+work-rels+...").
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from .http import RateLimiter

RELEASE_INC = "+".join([
    "artist-credits", "labels", "recordings", "release-groups",
    "artist-rels", "recording-rels", "recording-level-rels", "work-rels", "work-level-rels", "place-rels",
    "url-rels",
])


class MusicBrainzClient:
    def __init__(self, base_url: str, user_agent: str, rate_per_sec: float = 1.0,
                 client: httpx.AsyncClient | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.limiter = RateLimiter(rate_per_sec)
        self.client = client or httpx.AsyncClient(
            headers={"User-Agent": user_agent, "Accept": "application/json"}, timeout=30.0,
            follow_redirects=True,  # merged MusicBrainz records redirect to the surviving one
        )

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        params["fmt"] = "json"
        for attempt in range(5):
            await self.limiter.wait()
            resp = await self.client.get(f"{self.base_url}/{path}", params=params)
            if resp.status_code != 503:
                resp.raise_for_status()
                return resp.json()
            await asyncio.sleep(2 * (attempt + 1))  # MusicBrainz asks clients to back off on 503
        raise httpx.HTTPStatusError("MusicBrainz rate limit", request=resp.request, response=resp)

    async def release(self, mbid: str) -> dict[str, Any]:
        return await self._get(f"release/{mbid}", inc=RELEASE_INC)

    async def release_group(self, mbid: str) -> dict[str, Any]:
        return await self._get(f"release-group/{mbid}", inc="artist-credits+releases+url-rels+genres")

    async def release_group_genres(self, mbid: str) -> list[dict[str, Any]]:
        return (await self._get(f"release-group/{mbid}", inc="genres")).get("genres") or []

    async def release_brief(self, mbid: str) -> dict[str, Any]:
        """Enough to check identity: title, release group type, artist, track counts."""
        return await self._get(f"release/{mbid}", inc="release-groups+artist-credits+media")

    async def release_group_releases(self, mbid: str) -> dict[str, Any]:
        """Releases in a release group (official, bootleg, promo), with their track counts."""
        data = await self._get("release", **{"release-group": mbid, "inc": "media", "limit": 100})
        return {"releases": data.get("releases") or []}

    async def search_release_groups(self, title: str, artist: str | None, limit: int = 5,
                                    types: tuple[str, ...] = ("album",), phrase: bool = True) -> list[dict[str, Any]]:
        def q(v: str) -> str:
            return '"' + v.replace('"', " ") + '"'

        def words(v: str) -> str:  # every word, any order: 'Vol 2' still finds 'Volume 2' by its other words
            ws = [w for w in re.findall(r"[\w']+", v) if w.lower() not in ("vol", "volume", "the", "and", "a", "of")]
            return "(" + " AND ".join(ws) + ")" if ws else q(v)
        kinds = " OR ".join(f"primarytype:{t}" for t in types)
        query = f"releasegroup:{q(title) if phrase else words(title)} AND ({kinds})"
        if artist and not artist.lower().startswith("various"):
            query += f" AND artist:{q(artist)}"
        data = await self._get("release-group", query=query, limit=limit)
        return data.get("release-groups") or []

    async def artist(self, mbid: str) -> dict[str, Any]:
        return await self._get(f"artist/{mbid}", inc="artist-rels+url-rels+aliases")

    async def aclose(self) -> None:
        await self.client.aclose()


def credits_from_release(release: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten a release lookup into credit rows: who did what, on the release or a recording."""
    rows: list[dict[str, Any]] = []

    def add(rel: dict[str, Any], scope: str, scope_mbid: str, scope_title: str) -> None:
        artist = rel.get("artist")
        if not artist:
            return
        attrs = rel.get("attributes") or []
        rows.append({
            "person_mbid": artist["id"],
            "person_name": artist.get("name"),
            "type": rel.get("type"),
            "role": ", ".join(attrs) if attrs else None,
            "scope": scope,
            "scope_mbid": scope_mbid,
            "scope_title": scope_title,
            "begin": rel.get("begin"),
            "end": rel.get("end"),
        })

    for rel in release.get("relations") or []:
        add(rel, "release", release["id"], release.get("title"))
    for medium in release.get("media") or []:
        for track in medium.get("tracks") or []:
            rec = track.get("recording") or {}
            for rel in rec.get("relations") or []:
                add(rel, "recording", rec.get("id"), rec.get("title"))
    return rows
