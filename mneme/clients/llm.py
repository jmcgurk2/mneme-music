"""LiteLLM (OpenAI-compatible) client for writing, answers and embeddings.

Every request sets disable_fallbacks: LiteLLM's default_fallbacks would otherwise send a
failed local request to Claude, and Mneme's prompts are meant to stay in the house.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx


class LLMClient:
    def __init__(self, base_url: str, api_key: str, max_concurrent: int = 1,
                 client: httpx.AsyncClient | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {}, timeout=600.0
        )
        self._sem = asyncio.Semaphore(max_concurrent)

    async def chat(self, model: str, messages: list[dict[str, str]], **extra: Any) -> str:
        async with self._sem:
            resp = await self.client.post(
                f"{self.base_url}/chat/completions", json={"model": model, "messages": messages, "disable_fallbacks": True, **extra}
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]

    async def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        resp = await self.client.post(f"{self.base_url}/embeddings", json={"model": model, "input": texts, "disable_fallbacks": True})
        resp.raise_for_status()
        data = sorted(resp.json()["data"], key=lambda d: d["index"])
        return [d["embedding"] for d in data]

    async def aclose(self) -> None:
        await self.client.aclose()
