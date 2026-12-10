"""The Setup page's options and keys. Saved values override the environment (.env) and take effect
straight away: Music Assistant reconnects, the AI client and the research clients are rebuilt.
Keys are stored in Mneme's database and never shown again, only whether one is saved."""

from __future__ import annotations

import re
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo, available_timezones

from . import library

FIELDS: dict[str, dict[str, Any]] = {
    "ma_url": {"label": "Music Assistant address", "help": "Its WebSocket address, e.g. ws://192.168.1.10:8095/ws",
               "group": "connections"},
    "ma_token": {"label": "Music Assistant token", "secret": True, "group": "connections",
                 "help": "A long-lived token made in Music Assistant (Settings, then your profile)."},
    "llm_url": {"label": "AI gateway address", "help": "An OpenAI-compatible endpoint, e.g. LiteLLM or Ollama: http://host:4000/v1",
                "group": "connections"},
    "llm_key": {"label": "AI gateway key", "secret": True, "group": "connections"},
    "llm_writer_model": {"label": "Model that writes the stories", "group": "models"},
    "llm_extract_model": {"label": "Model that answers questions", "group": "models"},
    "llm_embed_model": {"label": "Embedding model", "group": "models"},
    "contact": {"label": "Your contact for MusicBrainz", "group": "research",
                "help": "MusicBrainz asks every app to say who runs it: a website or email address."},
    "timezone": {"label": "Time zone", "group": "general", "help": "For the overnight stories window, e.g. America/Denver"},
}
SECRET = {k for k, f in FIELDS.items() if f.get("secret")}
URL = re.compile(r"^(https?|wss?)://[\w.\-\[\]:]+(/[\w.\-/~%]*)?$")


def _key(name: str) -> str:
    return f"cfg.{name}"


def stored(conn: sqlite3.Connection) -> dict[str, str]:
    return {r[0][4:]: r[1] for r in conn.execute("SELECT key, value FROM settings WHERE key LIKE 'cfg.%'")}


def user_agent(contact: str) -> str:
    return f"Mneme/0.1 ( {contact} )" if contact else "Mneme/0.1 (personal non-commercial music library)"


def apply(conn: sqlite3.Connection, settings: Any) -> None:
    """Copy saved values over the environment's."""
    for name, value in stored(conn).items():
        if name == "contact":
            settings.user_agent = user_agent(value)
        elif name in FIELDS and hasattr(settings, name):
            setattr(settings, name, value)


def view(conn: sqlite3.Connection, settings: Any) -> dict[str, Any]:
    """Current values for the page. Secrets only say whether one is set."""
    saved = stored(conn)
    out = {}
    for name, f in FIELDS.items():
        if f.get("secret"):
            out[name] = {**f, "set": bool(saved.get(name) or getattr(settings, name, "")),
                         "from": "Setup" if name in saved else ".env"}
        else:
            value = saved.get(name) if name in saved else (
                re.sub(r"^(?:Maestro|Mneme)/[\d.]+ \( ?|\)$", "", settings.user_agent).strip() if name == "contact" else getattr(settings, name, ""))
            out[name] = {**f, "value": value, "from": "Setup" if name in saved else ".env"}
    return out


def validate(name: str, value: str) -> str:
    value = (value or "").strip()
    if name not in FIELDS:
        raise ValueError(f"unknown setting {name}")
    if name in ("ma_url", "llm_url") and not URL.match(value):
        raise ValueError(f"{FIELDS[name]['label']}: not a valid address")
    if name == "ma_url" and not value.startswith(("ws://", "wss://")):
        raise ValueError("Music Assistant's address starts with ws:// (or wss://) and ends in /ws")
    if name == "timezone":
        try:
            ZoneInfo(value)
        except Exception:
            raise ValueError("unknown time zone; use a name like Europe/London") from None
    if name.startswith("llm_") and name.endswith("_model") and not re.fullmatch(r"[\w.\-:/]{1,80}", value):
        raise ValueError(f"{FIELDS[name]['label']}: not a model name")
    if name == "contact" and value and not re.fullmatch(r"[\w.+\-@:/ ]{3,120}", value):
        raise ValueError("contact: a website or email address")
    if name in SECRET and (not value or len(value) > 4096 or re.search(r"\s", value)):
        raise ValueError(f"{FIELDS[name]['label']}: paste the whole key, with no spaces")
    return value


def save(conn: sqlite3.Connection, changes: dict[str, str]) -> list[str]:
    """Validate everything first, then store. Returns the names changed."""
    clean = {name: validate(name, value) for name, value in changes.items()}
    for name, value in clean.items():
        library.set_setting(conn, _key(name), value)
    return sorted(clean)


def zones() -> list[str]:
    return sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/", "right/")))
