"""People and sign-in, modelled on hestly.ai's household-api.

- No passwords. An owner creates a one-time invite link (a new person) or a device
  link (another phone or tablet for an existing person). Opening it signs that
  browser in with a session cookie.
- Guests need no link: "Continue as guest" gives a short session on the shared
  Guest profile, which can browse and play but keeps no history or preferences.
- Only SHA-256 hashes of tokens are stored. Every sign-in and invite is audited.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from dataclasses import dataclass
from typing import Any

GUEST_ID = 1
SESSION_DAYS = 180
GUEST_SESSION_HOURS = 12
INVITE_DAYS = 7
COOKIE = "maestro_session"


@dataclass(frozen=True)
class User:
    id: int
    display_name: str
    role: str

    @property
    def is_guest(self) -> bool:
        return self.role == "guest"

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"


class AuthError(Exception):
    pass


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def audit(conn: sqlite3.Connection, action: str, user_id: int | None = None, **detail: Any) -> None:
    conn.execute("INSERT INTO audit (user_id, action, detail) VALUES (?, ?, ?)",
                 (user_id, action, json.dumps(detail) if detail else None))


def make_invite(conn: sqlite3.Connection, display_name: str, role: str = "member",
                created_by: int | None = None, for_user: int | None = None) -> str:
    """Return a one-time token. With for_user it is a device link for that person."""
    if role not in ("owner", "member"):
        raise AuthError("invites are for owners or members")
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO invites (token_hash, role, display_name, for_user, created_by, expires_at) "
        "VALUES (?, ?, ?, ?, ?, datetime('now', ?))",
        (_h(token), role, display_name, for_user, created_by, f"+{INVITE_DAYS} days"),
    )
    audit(conn, "device_link.create" if for_user else "invite.create", created_by,
          name=display_name, role=role)
    return token


def _new_session(conn: sqlite3.Connection, user_id: int, user_agent: str | None, lifetime: str) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at, user_agent) VALUES (?, ?, datetime('now', ?), ?)",
        (_h(token), user_id, lifetime, (user_agent or "")[:200]),
    )
    return token


def redeem(conn: sqlite3.Connection, token: str, user_agent: str | None = None) -> tuple[str, User]:
    """Use an invite or device link once. Returns (session token, user)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        inv = conn.execute(
            "SELECT * FROM invites WHERE token_hash = ? AND used_at IS NULL AND revoked_at IS NULL "
            "AND expires_at > datetime('now')", (_h(token),)
        ).fetchone()
        if inv is None:
            raise AuthError("This link has expired or was already used.")
        if inv["for_user"]:
            user_id = inv["for_user"]
            if not conn.execute("SELECT 1 FROM users WHERE id = ? AND disabled_at IS NULL", (user_id,)).fetchone():
                raise AuthError("This device link is no longer valid.")
        else:
            user_id = conn.execute("INSERT INTO users (display_name, role) VALUES (?, ?)",
                                   (inv["display_name"], inv["role"])).lastrowid
        conn.execute("UPDATE invites SET used_at = datetime('now') WHERE token_hash = ?", (inv["token_hash"],))
        session = _new_session(conn, user_id, user_agent, f"+{SESSION_DAYS} days")
        audit(conn, "signin.link", user_id, device_link=bool(inv["for_user"]))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return session, get_user(conn, user_id)


def guest_session(conn: sqlite3.Connection, user_agent: str | None = None) -> str:
    token = _new_session(conn, GUEST_ID, user_agent, f"+{GUEST_SESSION_HOURS} hours")
    audit(conn, "signin.guest", GUEST_ID)
    return token


def get_user(conn: sqlite3.Connection, user_id: int) -> User | None:
    r = conn.execute("SELECT id, display_name, role FROM users WHERE id = ? AND disabled_at IS NULL",
                     (user_id,)).fetchone()
    return User(r["id"], r["display_name"], r["role"]) if r else None


def user_for_session(conn: sqlite3.Connection, token: str | None) -> User | None:
    if not token:
        return None
    r = conn.execute(
        "SELECT u.id, u.display_name, u.role FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ? AND s.revoked_at IS NULL AND s.expires_at > datetime('now') "
        "AND u.disabled_at IS NULL", (_h(token),)
    ).fetchone()
    if r is None:
        return None
    conn.execute("UPDATE sessions SET last_seen = datetime('now') WHERE token_hash = ?", (_h(token),))
    return User(r["id"], r["display_name"], r["role"])


def sign_out(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("UPDATE sessions SET revoked_at = datetime('now') WHERE token_hash = ?", (_h(token),))


def record_play(conn: sqlite3.Connection, user: User | None, ma_uri: str, player: str | None,
                entity_id: int | None = None, album_id: int | None = None) -> None:
    """Who started something from Mneme. Guests' plays are not kept; plays started outside Mneme
    have no user. The tracks themselves are logged as they play (taste.log_track)."""
    if user is not None and user.is_guest:
        return
    conn.execute("INSERT INTO play_history (user_id, entity_id, ma_uri, player, album_id) VALUES (?, ?, ?, ?, ?)",
                 (user.id if user else None, entity_id, ma_uri, player, album_id))


def set_preference(conn: sqlite3.Connection, user: User, entity_id: int, kind: str) -> None:
    if user.is_guest:
        raise AuthError("Guests can't save likes or a never-play list.")
    conn.execute("INSERT OR IGNORE INTO preferences (user_id, entity_id, kind) VALUES (?, ?, ?)",
                 (user.id, entity_id, kind))


def bootstrap_owner(conn: sqlite3.Connection, name: str) -> str | None:
    """First run: an owner invite, only if no owner exists yet."""
    if conn.execute("SELECT 1 FROM users WHERE role = 'owner' AND disabled_at IS NULL").fetchone():
        return None
    return make_invite(conn, name, role="owner")
