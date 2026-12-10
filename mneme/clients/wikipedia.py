"""Wikipedia (Wikimedia REST and Action API) and Wikidata clients."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from .http import RateLimiter


async def polite_get(client: httpx.AsyncClient, limiter: RateLimiter, url: str, **kw: Any) -> httpx.Response:
    """GET with Wikimedia etiquette: one at a time, back off on 429/503 and honour Retry-After."""
    for attempt in range(6):
        await limiter.wait()
        resp = await client.get(url, **kw)
        if resp.status_code not in (429, 503):
            resp.raise_for_status()
            return resp
        retry = resp.headers.get("retry-after", "")
        await asyncio.sleep(float(retry) if retry.isdigit() else 5 * (attempt + 1))
    resp.raise_for_status()
    return resp


class WikipediaClient:
    def __init__(self, user_agent: str, lang: str = "en", client: httpx.AsyncClient | None = None) -> None:
        self.lang = lang
        self.limiter = RateLimiter(1.0)
        self.client = client or httpx.AsyncClient(headers={"User-Agent": user_agent}, timeout=30.0)

    async def sections(self, title: str) -> list[dict[str, str]]:
        """Plain-text sections of an article: [{"heading", "text"}], lead first."""
        resp = await polite_get(
            self.client, self.limiter, f"https://{self.lang}.wikipedia.org/w/api.php",
            params={"action": "query", "prop": "extracts", "explaintext": 1, "exsectionformat": "wiki",
                    "titles": title, "redirects": 1, "format": "json", "formatversion": 2},
        )
        pages = resp.json().get("query", {}).get("pages", [])
        if not pages or pages[0].get("missing"):
            return []
        return split_sections(pages[0].get("extract", ""))

    async def search(self, query: str, limit: int = 5) -> list[str]:
        """Article titles for a full-text search, best first."""
        resp = await polite_get(
            self.client, self.limiter, f"https://{self.lang}.wikipedia.org/w/api.php",
            params={"action": "query", "list": "search", "srsearch": query, "srlimit": limit, "srprop": "",
                    "format": "json", "formatversion": 2},
        )
        return [r["title"] for r in resp.json().get("query", {}).get("search", []) if r.get("title")]

    async def aclose(self) -> None:
        await self.client.aclose()


def split_sections(text: str) -> list[dict[str, str]]:
    """Split explaintext output on '== Heading ==' lines (any level)."""
    parts = re.split(r"^(={2,6})\s*(.+?)\s*\1\s*$", text, flags=re.M)
    out = [{"heading": "Lead", "text": parts[0].strip()}] if parts[0].strip() else []
    for i in range(1, len(parts) - 2, 3):
        body = parts[i + 2].strip()
        if body:
            out.append({"heading": parts[i + 1], "text": body})
    return out


class WikidataClient:
    def __init__(self, user_agent: str, client: httpx.AsyncClient | None = None) -> None:
        self.limiter = RateLimiter(1.0)
        self.client = client or httpx.AsyncClient(headers={"User-Agent": user_agent}, timeout=30.0)

    async def entity(self, qid: str) -> dict[str, Any]:
        resp = await polite_get(self.client, self.limiter,
                                f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json")
        entities = resp.json()["entities"]
        # A merged item redirects, and the answer is keyed by the item it was merged into.
        return entities.get(qid) or next(iter(entities.values()))

    async def sparql(self, query: str) -> list[dict[str, Any]]:
        """Run a query on the Wikidata Query Service; rows as {variable: value}."""
        resp = await polite_get(self.client, self.limiter, "https://query.wikidata.org/sparql",
                                params={"query": query, "format": "json"},
                                headers={"Accept": "application/sparql-results+json"})
        return [{k: v.get("value") for k, v in row.items()} for row in resp.json()["results"]["bindings"]]

    async def commons_file(self, filename: str, width: int = 240) -> dict[str, Any] | None:
        """A Commons image's thumbnail URL with its author and licence, for the credit line."""
        resp = await polite_get(self.client, self.limiter, "https://commons.wikimedia.org/w/api.php",
                                params={"action": "query", "titles": f"File:{filename}", "prop": "imageinfo",
                                        "iiprop": "url|extmetadata", "iiurlwidth": width, "format": "json",
                                        "formatversion": 2})
        pages = resp.json().get("query", {}).get("pages", [])
        info = (pages[0].get("imageinfo") or [None])[0] if pages else None
        if not info:
            return None
        meta = info.get("extmetadata") or {}
        text = lambda k: re.sub(r"<[^>]+>", "", (meta.get(k) or {}).get("value") or "").strip()  # noqa: E731
        return {"thumb": info.get("thumburl") or info.get("url"), "page": info.get("descriptionurl"),
                "author": text("Artist")[:120] or "unknown", "licence": text("LicenseShortName")[:60] or "see source",
                "licence_url": text("LicenseUrl") or None}

    async def aclose(self) -> None:
        await self.client.aclose()


def claim_targets(entity: dict[str, Any], prop: str) -> list[str]:
    """Q-ids an entity points to for a property, e.g. P737 (influenced by)."""
    out = []
    for claim in entity.get("claims", {}).get(prop, []):
        value = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(value, dict) and "id" in value:
            out.append(value["id"])
    return out
