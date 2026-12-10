"""Show Mneme on a TV: Chromecast and Google TV devices (including TVs with Chromecast built in and the
Nvidia Shield) open a web page through the DashCast receiver.

- Finding TVs: mDNS doesn't cross VLANs, so Mneme looks for port 8009 (the Cast port) on the networks
  named in Setup, then asks each device its name on port 8008. TVs can also be added by address.
- The TV has no sign-in, so the page it opens carries a display key. The key only shows what's playing;
  it can't play, change or read anything else. Resetting it cuts off every TV link made with the old one.
- Apple TVs can't show web pages: Mneme streams the page to them as video instead (see airplay.py).
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import secrets
import sqlite3
import time

import httpx

from . import library

CAST_PORT = 8009
MAX_HOSTS = 1024  # four /24 networks
DASHCAST_APP = "84912283"
VIEWS = ("cycle", "story", "notes", "lyrics", "map", "universe")  # what the TV shows; cycle turns through story to map


def tvs(conn: sqlite3.Connection) -> list[dict[str, str]]:
    try:
        return json.loads(library.get_setting(conn, "tvs") or "[]")
    except ValueError:
        return []


def save_tvs(conn: sqlite3.Connection, items: list[dict[str, str]]) -> None:
    by_ip = {t["ip"]: t for t in items}
    library.set_setting(conn, "tvs", json.dumps(sorted(by_ip.values(), key=lambda t: t["name"].lower())))


def known(conn: sqlite3.Connection, ip: str) -> dict[str, str] | None:
    return next((t for t in tvs(conn) if t["ip"] == ip), None)


def views(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    """What each TV was last asked to show: {ip: {"player": ..., "show": "story" | "lyrics"}}."""
    try:
        return json.loads(library.get_setting(conn, "tv_views") or "{}")
    except ValueError:
        return {}


def view(conn: sqlite3.Connection, ip: str) -> dict[str, str]:
    return views(conn).get(ip) or {}


def set_view(conn: sqlite3.Connection, ip: str, player: str | None = None, show: str | None = None) -> None:
    allv = views(conn)
    entry = allv.get(ip) or {}
    if player:
        entry["player"] = player
    if show:
        entry["show"] = show
    allv[ip] = entry
    library.set_setting(conn, "tv_views", json.dumps(allv))


def note(conn: sqlite3.Connection, ip: str, **facts: str) -> None:
    """Keep what a TV told us (its browser, its last problem) where a restart won't lose it."""
    allv = views(conn)
    entry = allv.get(ip) or {}
    if all(entry.get(k) == v for k, v in facts.items()):
        return
    entry.update(facts)
    allv[ip] = entry
    library.set_setting(conn, "tv_views", json.dumps(allv))


def problem(conn: sqlite3.Connection, ip: str, text: str) -> None:
    """The TV's last few reported problems, newest last."""
    allv = views(conn)
    entry = allv.get(ip) or {}
    entry["problems"] = (entry.get("problems") or [])[-4:] + [text]
    allv[ip] = entry
    library.set_setting(conn, "tv_views", json.dumps(allv))


def no_universe(conn: sqlite3.Connection, ip: str) -> None:
    """This TV's browser couldn't draw the 3D Universe: show the usual views there, and say so in Mneme."""
    allv = views(conn)
    entry = allv.get(ip) or {}
    entry["no_universe"] = True
    if entry.get("show") == "universe":
        entry["show"] = "cycle"
    allv[ip] = entry
    library.set_setting(conn, "tv_views", json.dumps(allv))


def display_key(conn: sqlite3.Connection, reset: bool = False) -> str:
    key = library.get_setting(conn, "tv_key")
    if reset or not key:
        key = secrets.token_urlsafe(18)
        library.set_setting(conn, "tv_key", key)
    return key


def key_ok(conn: sqlite3.Connection, key: str | None) -> bool:
    saved = library.get_setting(conn, "tv_key")
    return bool(saved and key and hmac.compare_digest(saved.encode(), key.encode()))


def networks(text: str) -> list[ipaddress.IPv4Network]:
    """'192.168.1.0/24, 192.168.20.0/24' → networks, refusing anything bigger than MAX_HOSTS in all."""
    out = []
    for part in (text or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError:
            raise ValueError(f"{part} isn't a network, e.g. 192.168.1.0/24") from None
        if net.version != 4:
            raise ValueError("only IPv4 networks can be searched")
        out.append(net)
    if sum(n.num_addresses for n in out) > MAX_HOSTS:
        raise ValueError("that's too many addresses to search: use up to four /24 networks")
    return out


def address(text: str) -> str:
    try:
        ip = ipaddress.ip_address((text or "").strip())
    except ValueError:
        raise ValueError("not an IP address") from None
    if ip.version != 4 or ip.is_loopback or ip.is_multicast or ip.is_unspecified:
        raise ValueError("not a TV's address")
    return str(ip)


async def _open(ip: str, timeout: float) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, CAST_PORT), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


async def describe(ip: str, client: httpx.AsyncClient) -> dict[str, str] | None:
    """A Cast device's name, from its setup page (falls back to the address). None for speakers:
    audio-only Cast devices and speaker groups report multizone support, screens don't."""
    out = {"ip": ip, "name": ip, "model": ""}
    try:
        resp = await client.get(f"http://{ip}:8008/setup/eureka_info", params={"params": "name,device_info"})
        info = resp.json()
        if ((info.get("device_info") or {}).get("capabilities") or {}).get("multizone_supported"):
            return None
        out["name"] = (info.get("name") or ip)[:60]
        out["model"] = ((info.get("device_info") or {}).get("model_name") or "")[:60]
    except (httpx.HTTPError, ValueError):
        pass
    return out


async def scan(nets: list[ipaddress.IPv4Network], timeout: float = 0.7) -> list[dict[str, str]]:
    hosts = [str(h) for n in nets for h in (n.hosts() if n.num_addresses > 2 else [n.network_address])]
    gate = asyncio.Semaphore(128)

    async def probe(ip: str) -> str | None:
        async with gate:
            return ip if await _open(ip, timeout) else None

    found = [ip for ip in await asyncio.gather(*(probe(h) for h in hosts)) if ip]
    async with httpx.AsyncClient(timeout=4) as client:
        return [d for d in await asyncio.gather(*(describe(ip, client) for ip in found)) if d]


def _connect(ip: str):
    import pychromecast
    cc = pychromecast.get_chromecast_from_host((ip, CAST_PORT, None, None, None), tries=2, timeout=8)
    cc.wait(timeout=10)
    return cc


def _show(ip: str, url: str) -> str:
    from pychromecast.controllers.dashcast import DashCastController
    cc = _connect(ip)
    try:
        dash = DashCastController()
        cc.register_handler(dash)
        # force: some TVs (Google TV) otherwise open the page in a frame that refuses plain-HTTP pages
        if cc.app_id == DASHCAST_APP:  # already showing a page: a running receiver ignores a new one, so restart it
            cc.quit_app()
            deadline = time.monotonic() + 8
            while cc.app_id == DASHCAST_APP and time.monotonic() < deadline:
                time.sleep(0.3)
            time.sleep(1.5)
        dash.load_url(url, force=True)
        # the page goes out only once the receiver is up (it never replies), so wait for that, then a moment more
        deadline = time.monotonic() + 25
        while cc.app_id != DASHCAST_APP and time.monotonic() < deadline:
            time.sleep(0.3)
        if cc.app_id != DASHCAST_APP:
            raise TimeoutError("the TV didn't open the web page receiver")
        time.sleep(3)
        return cc.cast_info.friendly_name or ip
    finally:
        cc.disconnect(timeout=5)


def _stop(ip: str) -> bool:
    cc = _connect(ip)
    try:
        if cc.app_id == DASHCAST_APP:
            cc.quit_app()
            return True
        return False
    finally:
        cc.disconnect(timeout=5)


async def show(ip: str, url: str) -> str:
    return await asyncio.wait_for(asyncio.to_thread(_show, ip, url), 40)


async def stop(ip: str) -> bool:
    return await asyncio.wait_for(asyncio.to_thread(_stop, ip), 30)


def tv_url(base: str, key: str, player_id: str, show_what: str = "cycle") -> str:
    from urllib.parse import urlencode
    return f"{base.rstrip('/')}/tv?" + urlencode({"key": key, "player": player_id, "show": show_what})


def describe_error(err: Exception) -> str:
    name = type(err).__name__
    if name in ("ChromecastConnectionError", "TimeoutError", "RequestTimeout") or isinstance(err, asyncio.TimeoutError):
        return "The TV didn't answer. Check it's on (not in deep standby) and reachable from Mneme."
    return f"Couldn't cast: {name}: {str(err)[:140]}"

