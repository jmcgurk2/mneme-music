"""A small persistent job queue in SQLite, worked by one background loop."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

Handler = Callable[[dict[str, Any]], Awaitable[None]]
MAX_ATTEMPTS = 5


def enqueue(conn: sqlite3.Connection, kind: str, payload: dict[str, Any] | None = None,
            dedupe_key: str | None = None, delay_s: int = 0, priority: int = 0) -> int | None:
    """Queue a job. With a dedupe_key, an existing job with that key is kept instead
    (but a queued one is raised to the higher priority)."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO jobs (kind, payload, dedupe_key, run_after, priority) "
        "VALUES (?, ?, ?, datetime('now', ?), ?)",
        (kind, json.dumps(payload or {}), dedupe_key, f"+{delay_s} seconds", priority),
    )
    if cur.rowcount:
        return cur.lastrowid
    if dedupe_key and priority:
        bump(conn, dedupe_key, priority)
    return None


def bump(conn: sqlite3.Connection, dedupe_key: str, priority: int) -> bool:
    """Raise a queued job's priority (never lowers it). True if a queued job was found."""
    return conn.execute("UPDATE jobs SET priority = MAX(priority, ?), run_after = MIN(run_after, datetime('now')) "
                        "WHERE dedupe_key = ? AND status = 'queued'", (priority, dedupe_key)).rowcount > 0


URGENT = 100  # runs even when its kind is held back (e.g. "write the notes now")


def claim_next(conn: sqlite3.Connection, held: frozenset[str] = frozenset()) -> sqlite3.Row | None:
    """Take the highest-priority ready job and mark it running. Kinds in `held` wait unless urgent."""
    marks = ",".join("?" * len(held))
    hold = f"AND (kind NOT IN ({marks}) OR priority >= {URGENT})" if held else ""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            f"SELECT * FROM jobs WHERE status = 'queued' AND run_after <= datetime('now') {hold} "
            "ORDER BY priority DESC, id LIMIT 1", tuple(held)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE jobs SET status = 'running', attempts = attempts + 1, "
                "updated_at = datetime('now') WHERE id = ?",
                (row["id"],),
            )
        conn.execute("COMMIT")
        return row
    except Exception:
        conn.execute("ROLLBACK")
        raise


def finish(conn: sqlite3.Connection, job_id: int) -> None:
    conn.execute("UPDATE jobs SET status = 'done', updated_at = datetime('now') WHERE id = ?", (job_id,))


def fail(conn: sqlite3.Connection, job: sqlite3.Row, error: str) -> None:
    """Retry with backoff, or give up after MAX_ATTEMPTS."""
    attempts = job["attempts"] + 1
    if attempts >= MAX_ATTEMPTS:
        conn.execute(
            "UPDATE jobs SET status = 'failed', last_error = ?, updated_at = datetime('now') WHERE id = ?",
            (error[:2000], job["id"]),
        )
        return
    backoff = 30 * 2 ** (attempts - 1)
    conn.execute(
        "UPDATE jobs SET status = 'queued', last_error = ?, run_after = datetime('now', ?), "
        "updated_at = datetime('now') WHERE id = ?",
        (error[:2000], f"+{backoff} seconds", job["id"]),
    )


def busy(conn: sqlite3.Connection, job: sqlite3.Row, error: str, wait_s: int = 60) -> None:
    """The model server said it's busy (429: the key's parallel-request limit): try again shortly, without
    counting it as a failed attempt, so a long queue doesn't use up every job's retries."""
    conn.execute(
        "UPDATE jobs SET status = 'queued', attempts = MAX(attempts - 1, 0), last_error = ?, "
        "run_after = datetime('now', ?), updated_at = datetime('now') WHERE id = ?",
        (error[:2000], f"+{wait_s} seconds", job["id"]),
    )


def is_busy(err: BaseException) -> bool:
    return getattr(getattr(err, "response", None), "status_code", None) == 429


def recover_running(conn: sqlite3.Connection) -> int:
    """Jobs left 'running' by a crash go back to the queue at startup."""
    return conn.execute("UPDATE jobs SET status = 'queued' WHERE status = 'running'").rowcount


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}


class Worker:
    """Runs one job at a time. Handlers are registered per job kind."""

    def __init__(self, conn: sqlite3.Connection, idle_sleep: float = 2.0,
                 held: Callable[[], frozenset[str]] = frozenset) -> None:
        self.conn = conn
        self.held = held  # job kinds to hold back right now (notes outside the overnight window)
        self.handlers: dict[str, Handler] = {}
        self.idle_sleep = idle_sleep
        self.busy_sleep = 15.0
        self._stop = asyncio.Event()

    def register(self, kind: str, handler: Handler) -> None:
        self.handlers[kind] = handler

    async def run_once(self) -> bool:
        job = claim_next(self.conn, self.held())
        if job is None:
            return False
        handler = self.handlers.get(job["kind"])
        if handler is None:
            fail(self.conn, job, f"no handler for {job['kind']}")
            return True
        try:
            await handler(json.loads(job["payload"]))
            finish(self.conn, job["id"])
        except Exception as err:
            if is_busy(err):
                log.info("job %s (%s): model server busy, trying again in a minute", job["id"], job["kind"])
                busy(self.conn, job, repr(err))
                await asyncio.sleep(self.busy_sleep)  # let the busy request finish before claiming the next job
                return True
            log.exception("job %s (%s) failed", job["id"], job["kind"])
            fail(self.conn, job, repr(err))
        return True

    async def run(self) -> None:
        recover_running(self.conn)
        while not self._stop.is_set():
            worked = await self.run_once()
            if not worked:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.idle_sleep)
                except TimeoutError:
                    pass

    def stop(self) -> None:
        self._stop.set()
