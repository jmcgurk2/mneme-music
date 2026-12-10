"""Show Mneme on an Apple TV over AirPlay.

Apple TVs can't open a web page, so Mneme opens the TV page itself in a hidden browser (Chromium on a
virtual screen), ffmpeg turns that screen into a live video stream (HLS, with a silent sound track), and the
Apple TV is asked to play the stream's address. Video only: the music stays on the speakers.

- Finding Apple TVs: Apple devices refuse to describe themselves to strangers, and mDNS doesn't cross VLANs,
  so Mneme takes them from Music Assistant, which already sees them. They can also be added by address.
- Pairing: an Apple TV only takes a stream from a device it has paired with. That's once per Apple TV: the TV
  shows a 4-digit PIN, typed into Mneme's Setup page. The key it hands back is kept in Mneme's database.
- Each stream costs a browser and an encoder on the Mneme server, so only a few run at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import library

log = logging.getLogger(__name__)

WIDTH, HEIGHT, FPS = 1920, 1080, 15
MAX_STREAMS = 2
PAIR_WINDOW_S = 300
STREAM_ROOT = Path(os.environ.get("MNEME_AIRPLAY_DIR", "/tmp/mneme-airplay"))
# What a current Apple TV advertises over AirPlay. Apple TVs won't say themselves (see above), and pyatv
# needs it to pick the right AirPlay version.
APPLE_TV_FEATURES = "0x4A7FDFD5,0xBC157FDE"
SEGMENT = re.compile(r"index(\d+)?\.(m3u8|ts)")


# ---- which TVs are Apple TVs --------------------------------------------------------------------------
def is_apple_tv(model: str | None) -> bool:
    return bool(model) and "apple tv" in model.lower()


def from_music_assistant(players: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Apple TVs that Music Assistant knows about, as TV entries."""
    out = []
    for p in players:
        info = p.get("device_info") or {}
        ip = info.get("ip_address") or (info.get("identifiers") or {}).get("ip_address")
        if not (ip and is_apple_tv(info.get("model"))):
            continue
        out.append({"ip": ip, "name": (p.get("display_name") or p.get("name") or ip)[:60],
                    "model": (info.get("model") or "")[:60], "kind": "airplay",
                    "device_id": (info.get("mac_address") or "").upper()})
    return out


def is_airplay(tv: dict[str, str] | None) -> bool:
    return bool(tv) and tv.get("kind") == "airplay"


def slug(ip: str) -> str:
    return ip.replace(".", "-")


# ---- pairing keys -----------------------------------------------------------------------------------------
def _keys(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return json.loads(library.get_setting(conn, "airplay_keys") or "{}")
    except ValueError:
        return {}


def key_for(conn: sqlite3.Connection, ip: str) -> str | None:
    return _keys(conn).get(ip)


def paired(conn: sqlite3.Connection, ip: str) -> bool:
    return ip in _keys(conn)


def save_key(conn: sqlite3.Connection, ip: str, credentials: str | None) -> None:
    keys = _keys(conn)
    if credentials:
        keys[ip] = credentials
    else:
        keys.pop(ip, None)
    library.set_setting(conn, "airplay_keys", json.dumps(keys))


def _config(tv: dict[str, str], credentials: str | None = None):
    from pyatv.conf import AppleTV, ManualService
    from pyatv.const import Protocol
    device_id = tv.get("device_id") or tv["ip"]
    conf = AppleTV(tv["ip"], tv.get("name") or tv["ip"])
    props = {"deviceid": device_id, "features": APPLE_TV_FEATURES, "model": "AppleTV", "acl": "0", "flags": "0x244"}
    conf.add_service(ManualService(device_id, Protocol.AirPlay, 7000, props, credentials=credentials))
    return conf


class Pairings:
    """Pairing takes two steps (the TV shows a PIN, then it's typed in), so the open handler waits here."""

    def __init__(self) -> None:
        self.open: dict[str, tuple[Any, float]] = {}

    async def begin(self, tv: dict[str, str]) -> None:
        import pyatv
        from pyatv.const import Protocol
        await self.cancel(tv["ip"])
        handler = await pyatv.pair(_config(tv), Protocol.AirPlay, asyncio.get_running_loop(), name="Mneme")
        try:
            await handler.begin()
        except Exception:
            await handler.close()
            raise
        self.open[tv["ip"]] = (handler, time.monotonic())

    async def finish(self, ip: str, pin: str) -> str:
        entry = self.open.pop(ip, None)
        if entry is None or time.monotonic() - entry[1] > PAIR_WINDOW_S:
            if entry:
                await entry[0].close()
            raise LookupError("that pairing has run out: start it again")
        handler = entry[0]
        try:
            handler.pin(int(pin))
            await handler.finish()
            if not handler.has_paired:
                raise PermissionError("the Apple TV didn't accept that PIN")
            return handler.service.credentials
        finally:
            await handler.close()

    async def cancel(self, ip: str) -> None:
        entry = self.open.pop(ip, None)
        if entry:
            with contextlib.suppress(Exception):
                await entry[0].close()


# ---- the stream -------------------------------------------------------------------------------------------
def chromium_args(display: int, url: str, profile: Path) -> list[str]:
    return ["chromium", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", "--noerrdialogs", "--disable-infobars", "--disable-translate",
            "--disable-features=Translate,MediaRouter", "--password-store=basic", "--hide-scrollbars",
            "--force-device-scale-factor=1", "--kiosk", "--window-position=0,0", f"--window-size={WIDTH},{HEIGHT}",
            f"--user-data-dir={profile}", url]


def ffmpeg_args(display: int, out: Path) -> list[str]:
    return ["ffmpeg", "-loglevel", "error", "-f", "x11grab", "-draw_mouse", "0", "-framerate", str(FPS),
            "-video_size", f"{WIDTH}x{HEIGHT}", "-i", f":{display}",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", str(FPS * 2),
            "-b:v", "3000k", "-maxrate", "3500k", "-bufsize", "7000k", "-c:a", "aac", "-b:a", "64k",
            "-f", "hls", "-hls_time", "2", "-hls_list_size", "6",
            "-hls_flags", "delete_segments+independent_segments", str(out / "index.m3u8")]


class Stream:
    """One Apple TV's picture: a virtual screen, a browser showing the TV page on it, and an encoder."""

    def __init__(self, ip: str, display: int) -> None:
        self.ip, self.display = ip, display
        self.dir = STREAM_ROOT / slug(ip)
        self.procs: list[asyncio.subprocess.Process] = []
        self.player: asyncio.Task | None = None
        self.atv: Any = None

    async def _spawn(self, args: list[str], env: dict[str, str] | None = None) -> None:
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL, env=env,
                                                    start_new_session=True)
        self.procs.append(proc)

    async def start(self, page_url: str) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)
        (self.dir / "profile").mkdir(parents=True)
        env = {**os.environ, "DISPLAY": f":{self.display}"}
        await self._spawn(["Xvfb", f":{self.display}", "-screen", "0", f"{WIDTH}x{HEIGHT}x24", "-nolisten", "tcp"])
        await asyncio.sleep(1)
        await self._spawn(chromium_args(self.display, page_url, self.dir / "profile"), env)
        await asyncio.sleep(5)  # let the page draw before the first frame
        await self._spawn(ffmpeg_args(self.display, self.dir))
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:  # the Apple TV wants a few segments ready
            if len(list(self.dir.glob("index*.ts"))) >= 3 and (self.dir / "index.m3u8").exists():
                return
            if any(p.returncode is not None for p in self.procs):
                break
            await asyncio.sleep(0.5)
        raise RuntimeError("the picture didn't start (browser or encoder failed)")

    async def stop(self) -> None:
        if self.player and not self.player.done():
            self.player.cancel()
        if self.atv is not None:  # closing the AirPlay connection ends playback on the TV
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(_close(self.atv)), 5)
            self.atv = None
        for proc in reversed(self.procs):
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
        for proc in self.procs:
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
        self.procs = []
        shutil.rmtree(self.dir, ignore_errors=True)


async def _close(atv: Any) -> None:
    pending = atv.close()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


class Streams:
    def __init__(self) -> None:
        self.live: dict[str, Stream] = {}
        self.lock = asyncio.Lock()

    def _display(self) -> int:
        used = {s.display for s in self.live.values()}
        return next(n for n in range(99, 99 + MAX_STREAMS + 1) if n not in used)

    async def show(self, tv: dict[str, str], credentials: str, page_url: str, stream_url: str) -> None:
        import pyatv
        ip = tv["ip"]
        async with self.lock:
            await self._stop(ip)
            if len(self.live) >= MAX_STREAMS:
                raise OverflowError(f"Mneme is already showing on {MAX_STREAMS} Apple TVs: stop one first")
            stream = Stream(ip, self._display())
            self.live[ip] = stream
        try:
            await stream.start(page_url)
            stream.atv = await pyatv.connect(_config(tv, credentials), asyncio.get_running_loop())
            stream.player = asyncio.create_task(stream.atv.stream.play_url(stream_url))
            # play_url keeps running while the TV plays; an early end means the TV refused it
            done, _ = await asyncio.wait({stream.player}, timeout=10)
            if done:
                stream.player.result()  # raises the TV's refusal
                raise RuntimeError("the Apple TV stopped the picture straight away")
            stream.player.add_done_callback(lambda _t: asyncio.create_task(self._ended(ip, stream)))
        except BaseException:
            async with self.lock:
                if self.live.get(ip) is stream:
                    del self.live[ip]
            await stream.stop()
            raise

    async def _ended(self, ip: str, stream: Stream) -> None:
        """Playback ended on the TV (the remote's Back button, or the TV went to sleep): tidy up."""
        async with self.lock:
            if self.live.get(ip) is not stream:
                return
            del self.live[ip]
        log.info("AirPlay picture on %s ended", ip)
        await stream.stop()

    async def _stop(self, ip: str) -> bool:
        stream = self.live.pop(ip, None)
        if stream is None:
            return False
        await stream.stop()
        return True

    async def stop(self, ip: str) -> bool:
        async with self.lock:
            return await self._stop(ip)

    async def stop_all(self) -> None:
        async with self.lock:
            for ip in list(self.live):
                await self._stop(ip)

    def showing(self, ip: str) -> bool:
        return ip in self.live

    def file(self, ip_slug: str, name: str) -> Path | None:
        """A stream file the Apple TV asks for, or None."""
        if not SEGMENT.fullmatch(name) or not any(slug(ip) == ip_slug for ip in self.live):
            return None
        path = STREAM_ROOT / ip_slug / name
        return path if path.is_file() else None


def describe_error(err: BaseException) -> str:
    name = type(err).__name__
    text = str(err)[:160]
    if name == "AuthenticationError" or "not authenticated" in text.lower():
        return "The Apple TV doesn't know Mneme any more: pair it again on the Setup page."
    if isinstance(err, (OverflowError, RuntimeError, LookupError, PermissionError)):
        return text[:1].upper() + text[1:] + "."
    if isinstance(err, (OSError, asyncio.TimeoutError)) or name in ("ConnectionFailedError", "NoServiceError"):
        return "The Apple TV didn't answer. Check it's awake and reachable from Mneme."
    return f"Couldn't show on the Apple TV: {name}: {text}"
