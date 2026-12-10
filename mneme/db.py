"""SQLite access: one file, WAL mode, numbered SQL migrations, sqlite-vec loaded."""

from __future__ import annotations

import logging
import sqlite3
from importlib import resources
from pathlib import Path

log = logging.getLogger(__name__)

EMBED_DIM = 768  # nomic-embed-text


def connect(path: Path | str) -> sqlite3.Connection:
    """Open the database with the settings every connection needs."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    _load_vec(conn)
    return conn


def _load_vec(conn: sqlite3.Connection) -> bool:
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return True
    except Exception as err:  # vector search is optional at runtime
        log.warning("sqlite-vec not loaded: %s", err)
        return False


def has_vec(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT vec_version()").fetchone()
        return True
    except sqlite3.OperationalError:
        return False


def migrate(conn: sqlite3.Connection) -> int:
    """Apply any migrations not yet applied. Returns the schema version."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    current = row[0] or 0
    files = sorted(
        (f for f in resources.files("mneme.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    for f in files:
        version = int(f.name.split("_", 1)[0])
        if version <= current:
            continue
        log.info("applying migration %s", f.name)
        conn.execute("BEGIN")
        try:
            for statement in _split(f.read_text()):
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        current = version
    if has_vec(conn):
        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS search_vec USING vec0("
            f"embedding float[{EMBED_DIM}], +entity_id INTEGER, +chunk TEXT)"
        )
    return current


def _split(script: str) -> list[str]:
    """Split a migration into statements (no triggers or semicolons in strings here)."""
    lines = [ln for ln in script.splitlines() if not ln.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]
