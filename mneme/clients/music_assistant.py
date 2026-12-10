"""Music Assistant WebSocket client.

Protocol (server 2.10.13): on connect the server sends its server_info. The client
sends {"command": "auth", "message_id", "args": {"token"}}, then commands of the same
shape. Results come back as {"message_id", "result", "partial"}; large lists arrive as
several partial messages that must be joined. Errors carry "error_code" and "details".
Events arrive as {"event", "object_id", "data"} with no message_id.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import websockets

log = logging.getLogger(__name__)

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


class MusicAssistantError(Exception):
    def __init__(self, code: int, details: str | None) -> None:
        super().__init__(f"Music Assistant error {code}: {details}")
        self.code = code
        self.details = details


class MusicAssistantClient:
    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self.url = url
        self.token = token
        self.timeout = timeout
        self.server_info: dict[str, Any] | None = None
        self._ws: Any = None
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future] = {}
        self._partials: dict[str, list[Any]] = {}
        self._handlers: list[EventHandler] = []
        self._reader: asyncio.Task | None = None

    def on_event(self, handler: EventHandler) -> None:
        self._handlers.append(handler)

    @property
    def connected(self) -> bool:
        return self._ws is not None and self._reader is not None and not self._reader.done()

    async def connect(self) -> dict[str, Any]:
        self._ws = await websockets.connect(self.url, max_size=64 * 2**20)
        self.server_info = json.loads(await self._ws.recv())
        self._reader = asyncio.create_task(self._read_loop())
        if self.token:
            await self.send("auth", token=self.token)
        return self.server_info

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
        if self._ws:
            await self._ws.close()
        self._ws = None

    async def send(self, command: str, **args: Any) -> Any:
        """Send a command and wait for its (joined) result."""
        if self._ws is None:
            raise RuntimeError("not connected")
        message_id = str(next(self._ids))
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[message_id] = fut
        await self._ws.send(json.dumps({"command": command, "message_id": message_id, "args": args}))
        try:
            return await asyncio.wait_for(fut, self.timeout)
        finally:
            self._pending.pop(message_id, None)
            self._partials.pop(message_id, None)

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                self._dispatch(json.loads(raw))
        except websockets.ConnectionClosed:
            log.warning("Music Assistant connection closed")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("Music Assistant connection closed"))

    def _dispatch(self, msg: dict[str, Any]) -> None:
        message_id = msg.get("message_id")
        if message_id is None:
            if "event" in msg:
                for handler in self._handlers:
                    asyncio.create_task(handler(msg))
            return
        fut = self._pending.get(str(message_id))
        if fut is None or fut.done():
            return
        if "error_code" in msg:
            fut.set_exception(MusicAssistantError(msg["error_code"], msg.get("details")))
            return
        result = msg.get("result")
        if msg.get("partial"):
            self._partials.setdefault(str(message_id), []).extend(result or [])
            return
        if str(message_id) in self._partials:
            result = self._partials[str(message_id)] + list(result or [])
        fut.set_result(result)

    # Convenience wrappers for the commands Mneme uses.
    async def library_albums(self, limit: int = 500, offset: int = 0) -> list[dict[str, Any]]:
        return await self.send("music/albums/library_items", limit=limit, offset=offset)

    async def players(self) -> list[dict[str, Any]]:
        return await self.send("players/all")

    async def play_media(self, queue_id: str, uri: str | list[str], option: str = "play") -> Any:
        return await self.send("player_queues/play_media", queue_id=queue_id, media=uri, option=option)

    async def play_pause(self, player_id: str) -> Any:
        return await self.send("players/cmd/play_pause", player_id=player_id)

    async def volume_set(self, player_id: str, volume_level: int) -> Any:
        return await self.send("players/cmd/volume_set", player_id=player_id, volume_level=volume_level)
