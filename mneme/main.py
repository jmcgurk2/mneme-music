"""Mneme web app: API, explorer and background work in one process."""

from __future__ import annotations

import asyncio
import html
import json
import time
import logging
import re
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import Body, Cookie, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, Gauge, generate_latest

from . import __version__, auth, db, historian, jobs, library, pipeline, playback, setup, taste, web
from .clients.music_assistant import MusicAssistantClient
from .config import Settings, get_settings
from .graph import Graph

log = logging.getLogger("mneme")

MA_UP = Gauge("mneme_music_assistant_connected", "1 when connected to Music Assistant")
ENTITIES = Gauge("mneme_entities", "Entities in the knowledge base")
JOBS = Gauge("mneme_jobs", "Jobs by status", ["status"])


JOIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Join Mneme</title></head>
<body style="font-family:system-ui,sans-serif;background:#0B0D17;color:#EEE8DA;display:flex;min-height:100vh;
align-items:center;justify-content:center;margin:0">
<main style="max-width:360px;padding:24px;text-align:center">
<h1 style="margin:0 0 8px">Mneme</h1>
<p id="msg" style="color:#A9A6BB">This one-time link signs this device in.</p>
<button id="go" style="background:#6FD3C1;color:#0C1A1C;border:0;border-radius:999px;padding:14px 28px;
font-size:16px;font-weight:600;min-height:48px">Join</button>
</main>
<script>
const token = __TOKEN__;
document.getElementById("go").onclick = async () => {
  const r = await fetch("/api/auth/redeem", {method: "POST", headers: {"Content-Type": "application/json"},
                                             body: JSON.stringify({token})});
  const d = await r.json();
  const m = document.getElementById("msg");
  if (r.ok) { m.textContent = "Welcome, " + d.name + "."; setTimeout(() => location.href = "/", 800); }
  else { m.textContent = d.detail || "That link didn't work."; }
};
</script></body></html>"""


class State:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.conn = db.connect(settings.db_path)
        self.schema = db.migrate(self.conn)
        setup.apply(self.conn, settings)  # values saved on the Setup page override .env
        self.graph = Graph.load(self.conn)
        self.worker = jobs.Worker(self.conn, held=lambda: library.held_kinds(self.conn, settings.timezone))
        self.ma: MusicAssistantClient | None = None
        self.tasks: list[asyncio.Task] = []
        self.graph_dirty = False
        self.last_played: tuple | None = None
        self.last_logged: dict[str, str | None] = {}
        self._atlas: tuple | None = None
        self._llm: tuple | None = None
        self.pipeline = None
        self._jgraph: tuple | None = None
        from . import airplay
        self.airplay = airplay.Streams()       # Apple TVs being shown the TV page
        self.pairings = airplay.Pairings()    # Apple TV pairings waiting for their PIN

    def llm(self):
        """The AI gateway client for the current address and key (rebuilt when Setup changes them)."""
        from .clients.llm import LLMClient
        s = self.settings
        key = (s.llm_url, s.llm_key)
        if self._llm is None or self._llm[0] != key:
            self._llm = (key, LLMClient(s.llm_url, s.llm_key, s.max_concurrent_llm_jobs))
        return self._llm[1]

    def atlas(self):
        """The folded people-and-albums graph for maps and recommendations, rebuilt at most every two minutes."""
        from .mapview import Atlas
        if self._atlas is None or time.time() - self._atlas[0] > 120:
            self._atlas = (time.time(), Atlas.load(self.conn))
        return self._atlas[1]

    def jgraph(self):
        """The track graph for journeys and radio, rebuilt at most every five minutes."""
        from .journey import JourneyGraph
        if self._jgraph is None or time.time() - self._jgraph[0] > 300:
            self._jgraph = (time.time(), JourneyGraph.load(self.conn))
        return self._jgraph[1]

    def current_graph(self) -> Graph:
        if self.graph_dirty:
            self.graph = Graph.load(self.conn)
            self.graph_dirty = False
        return self.graph


async def _on_ma_event(state: State, msg: dict[str, Any]) -> None:
    """When an unresearched album starts playing anywhere in Music Assistant, move it up the queue."""
    if msg.get("event") != "queue_updated":
        return
    data = msg.get("data") or {}
    current = data.get("current_item") or {}
    item = current.get("media_item") or {}
    queue = msg.get("object_id") or data.get("queue_id")
    # history: each track once, when it starts playing
    if item and data.get("state") == "playing" and state.last_logged.get(queue) != current.get("queue_item_id"):
        state.last_logged[queue] = current.get("queue_item_id")
        try:
            taste.log_track(state.conn, queue, current.get("queue_item_id"), item)
        except Exception:
            log.exception("couldn't log the play of %s", item.get("uri"))
    # Mneme radio: add connected tracks when what Mneme queued is about to run out
    if state.ma is not None and data.get("queue_id"):
        try:
            await playback.on_queue(state.conn, state.ma, state.jgraph(), data)
        except Exception:
            log.exception("couldn't continue the queue on %s", queue)
    album_uri = (item.get("album") or {}).get("uri")
    key = (queue, album_uri)
    if not album_uri or state.last_played == key:
        return
    state.last_played = key
    try:
        what = library.note_played(state.conn, album_uri)
        if what:
            log.info("playing %s: %s started now", album_uri, what)
    except Exception:
        log.exception("couldn't prioritise %s", album_uri)


async def _keep_ma_connected(state: State) -> None:
    """Connect to Music Assistant and reconnect with backoff. Playback never depends on us."""
    delay = 5
    while True:
        if not state.settings.ma_token:  # not set up yet: wait for a token from the Setup page
            await asyncio.sleep(10)
            continue
        try:
            client = MusicAssistantClient(state.settings.ma_url, state.settings.ma_token)
            info = await client.connect()
            state.ma = client
            client.on_event(lambda msg: _on_ma_event(state, msg))
            MA_UP.set(1)
            log.info("connected to Music Assistant %s", info.get("server_version"))
            delay = 5
            while client.connected:
                await asyncio.sleep(5)
        except Exception as err:
            log.warning("Music Assistant unavailable: %s", err)
        MA_UP.set(0)
        state.ma = None
        await asyncio.sleep(delay)
        delay = min(delay * 2, 300)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state = State(settings)
        app.state.maestro = state
        if settings.workers_enabled:
            state.pipeline = pipeline.Pipeline(state)
            state.pipeline.register(state.worker)
            # file any copies not yet grouped into albums (first start after the albums migration)
            if state.conn.execute("SELECT 1 FROM library_albums WHERE album_id IS NULL LIMIT 1").fetchone():
                log.info("grouping copies into albums: %s", library.regroup(state.conn))
                library.queue_new(state.conn)
            if state.conn.execute("SELECT 1 FROM entities WHERE kind = 'release_group' "
                                  "AND json_extract(extra, '$.genres_checked') IS NULL LIMIT 1").fetchone() or \
               state.conn.execute("SELECT 1 FROM relationships r JOIN entities a ON a.id = r.source_id WHERE r.type = 'artist_of' "
                                  "AND a.mbid IS NOT NULL AND json_extract(a.extra, '$.members_checked') IS NULL LIMIT 1").fetchone() or \
               state.conn.execute("SELECT 1 FROM entities WHERE kind = 'release_group' AND json_extract(extra, '$.personnel') IS NULL LIMIT 1").fetchone() or \
               state.conn.execute("SELECT 1 FROM relationships r JOIN entities p ON p.id = r.source_id WHERE r.type = 'member_of' "
                                  "AND r.role IS NULL AND p.mbid IS NOT NULL AND json_extract(p.extra, '$.roles_checked') IS NULL LIMIT 1").fetchone():
                # one pending backfill at a time; a restart mid-way queues a fresh one for what's left
                if not state.conn.execute("SELECT 1 FROM jobs WHERE kind = 'facets' AND status IN ('queued', 'running')").fetchone():
                    jobs.enqueue(state.conn, "facets", {}, dedupe_key=f"facets:backfill:{int(time.time())}", priority=80)
            jobs.enqueue(state.conn, "thumbs", {}, dedupe_key=f"thumbs:boot:{int(time.time()) // 86400}", priority=40)
            log.info("more of the story queued for %s albums", pipeline.enqueue_more_stories(state.conn))
            from . import artists, songs
            log.info("artist research queued for %s artists", artists.enqueue_research(state.conn))
            log.info("song articles filed from earlier research: %s", songs.backfill_from_sources(state.conn))
            log.info("song lookups queued for %s albums", songs.enqueue_missing(state.conn))
            if not state.conn.execute("SELECT 1 FROM jobs WHERE kind = 'backup' AND status IN ('queued', 'running') "
                                      "AND json_extract(payload, '$.manual') IS NULL").fetchone():
                pipeline.schedule_backup(state.conn, settings.timezone)
            if not state.conn.execute("SELECT 1 FROM jobs WHERE kind = 'sync_library' AND status IN ('queued', 'running')").fetchone():
                pipeline.schedule_sync(state.conn, delay_s=30)  # give Music Assistant time to connect
            state.tasks.append(asyncio.create_task(state.worker.run()))
        if settings.workers_enabled or settings.ma_token:
            state.tasks.append(asyncio.create_task(_keep_ma_connected(state)))
        yield
        with suppress(Exception):
            await state.airplay.stop_all()
        state.worker.stop()
        for t in state.tasks:
            t.cancel()
            with suppress(asyncio.CancelledError):
                await t
        if state.ma:
            await state.ma.close()
        state.conn.close()

    app = FastAPI(title="Mneme", version=__version__, lifespan=lifespan)
    # compress pages, data and scripts: the 3D libraries go from about 3.6 MB to under 1 MB
    from fastapi.middleware.gzip import GZipMiddleware
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    def st() -> State:
        return app.state.maestro

    @app.get("/health")
    async def health() -> dict[str, Any]:
        s = st()
        return {
            "status": "ok",
            "version": __version__,
            "schema": s.schema,
            "vector_search": db.has_vec(s.conn),
            "music_assistant": "connected" if s.ma else ("not configured" if not s.settings.ma_token else "down"),
            "jobs": jobs.counts(s.conn),
        }

    @app.get("/metrics")
    async def metrics() -> PlainTextResponse:
        s = st()
        ENTITIES.set(s.conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0])
        for status, n in jobs.counts(s.conn).items():
            JOBS.labels(status).set(n)
        return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/api/graph/{entity_id}")
    async def neighbourhood(entity_id: int, depth: int = Query(2, ge=1, le=3)) -> dict[str, Any]:
        g = st().current_graph()
        if entity_id not in g.names:
            raise HTTPException(404, "unknown entity")
        return g.neighbourhood(entity_id, depth=depth)

    @app.get("/api/path")
    async def path(start: int, goal: int) -> dict[str, Any]:
        steps = st().current_graph().shortest_path(start, goal)
        if steps is None:
            raise HTTPException(404, "no connection found")
        return {"steps": steps}

    @app.get("/api/search")
    async def search(q: str = Query(min_length=2), limit: int = Query(20, le=100)) -> list[dict[str, Any]]:
        rows = st().conn.execute(
            "SELECT entity_id, kind, title, snippet(search_text, 1, '[', ']', '…', 12) AS snippet "
            "FROM search_text WHERE search_text MATCH ? ORDER BY rank LIMIT ?",
            (q, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # --- people and sign-in -------------------------------------------------
    def current_user(maestro_session: str | None = Cookie(default=None)) -> auth.User:
        user = auth.user_for_session(st().conn, maestro_session)
        if user is None:
            raise HTTPException(401, "sign in or continue as guest")
        return user

    def owner(user: auth.User = Depends(current_user)) -> auth.User:
        if not user.is_owner:
            raise HTTPException(403, "only an owner can do that")
        return user

    def is_https(request: Request) -> bool:
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return request.url.scheme == "https" or proto == "https"

    def set_cookie(request: Request, resp: Response, token: str, hours: int) -> None:
        mode = str(settings.cookie_secure).lower()
        secure = mode in ("always", "true") or (mode == "auto" and is_https(request))
        resp.set_cookie(auth.COOKIE, token, max_age=hours * 3600, httponly=True,
                        samesite="strict", secure=secure, path="/")

    @app.post("/api/auth/redeem")
    async def redeem(request: Request, response: Response, token: str = Body(embed=True)) -> dict[str, Any]:
        try:
            session, user = auth.redeem(st().conn, token, request.headers.get("user-agent"))
        except auth.AuthError as err:
            raise HTTPException(400, str(err)) from err
        set_cookie(request, response, session, auth.SESSION_DAYS * 24)
        return {"id": user.id, "name": user.display_name, "role": user.role}

    @app.post("/api/auth/guest")
    async def guest(request: Request, response: Response) -> dict[str, Any]:
        set_cookie(request, response, auth.guest_session(st().conn, request.headers.get("user-agent")),
                   auth.GUEST_SESSION_HOURS)
        return {"id": auth.GUEST_ID, "name": "Guest", "role": "guest"}

    @app.post("/api/auth/signout")
    async def signout(response: Response, maestro_session: str | None = Cookie(default=None)) -> dict[str, bool]:
        if maestro_session:
            auth.sign_out(st().conn, maestro_session)
        response.delete_cookie(auth.COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/me")
    async def me(user: auth.User = Depends(current_user)) -> dict[str, Any]:
        return {"id": user.id, "name": user.display_name, "role": user.role}

    @app.get("/api/people")
    async def people(user: auth.User = Depends(owner)) -> list[dict[str, Any]]:
        rows = st().conn.execute(
            "SELECT id, display_name, role, created_at, disabled_at FROM users ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def link(request: Request, token: str) -> dict[str, str]:
        """A one-time link as a path, a full address for this host, and a QR code to scan from a phone."""
        path = f"/join/{token}"
        url = str(request.base_url).rstrip("/") + path
        return {"path": path, "url": url, "qr": qr_svg(url), "expires_days": str(auth.INVITE_DAYS)}

    @app.post("/api/people/invite")
    async def invite(request: Request, user: auth.User = Depends(owner), name: str = Body(),
                     role: str = Body("member")) -> dict[str, str]:
        name = name.strip()[:60]
        if not name:
            raise HTTPException(400, "give the person a name")
        try:
            token = auth.make_invite(st().conn, name, role=role, created_by=user.id)
        except auth.AuthError as err:
            raise HTTPException(400, str(err)) from err
        return link(request, token)

    @app.post("/api/people/{person_id}/device-link")
    async def device_link(request: Request, person_id: int, user: auth.User = Depends(current_user)) -> dict[str, str]:
        if user.is_guest or (person_id != user.id and not user.is_owner):
            raise HTTPException(403, "you can only add devices for yourself")
        person = auth.get_user(st().conn, person_id)
        if person is None:
            raise HTTPException(404, "unknown person")
        token = auth.make_invite(st().conn, person.display_name, role="owner" if person.is_owner else "member",
                                 created_by=user.id, for_user=person_id)
        return link(request, token)

    @app.get("/api/albums")
    async def albums(user: auth.User = Depends(current_user)) -> list[dict[str, Any]]:
        return pipeline.report(st().conn)

    @app.get("/api/albums/{entity_id}")
    async def album(entity_id: int, user: auth.User = Depends(current_user)) -> dict[str, Any]:
        conn = st().conn
        ent = conn.execute("SELECT id, name, year, mbid, wikidata FROM entities WHERE id = ? AND kind = 'release_group'",
                           (entity_id,)).fetchone()
        if ent is None:
            raise HTTPException(404, "unknown album")
        notes = {r["length"]: dict(r) for r in conn.execute(
            "SELECT length, body, status, model, created_at FROM dossiers WHERE entity_id = ?", (entity_id,))}
        _, mapping = historian.build_evidence(conn, entity_id)
        evidence = []
        for n, cid in mapping.items():
            r = conn.execute("SELECT c.statement, s.url, s.title, s.licence FROM claims c JOIN sources s "
                             "ON s.id = c.source_id WHERE c.id = ?", (cid,)).fetchone()
            evidence.append({"n": n, **dict(r)})
        credits = [dict(r) for r in conn.execute(
            "SELECT p.name, r.type, r.role, t.name AS on_name FROM relationships r "
            "JOIN entities p ON p.id = r.source_id JOIN entities t ON t.id = r.target_id "
            "WHERE p.kind IN ('person', 'artist') AND (r.target_id = ? OR r.target_id IN "
            "(SELECT source_id FROM relationships WHERE target_id = ? AND type = 'track_on')) "
            "ORDER BY p.name", (entity_id, entity_id))]
        return {**dict(ent), "notes": notes, "evidence": evidence, "credits": credits}

    @app.get("/join/{token}", response_class=HTMLResponse)
    async def join(token: str) -> str:
        # The token stays in the page; it is only sent to /api/auth/redeem when the person taps Join.
        safe = json.dumps(token).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        return JOIN_PAGE.replace("__TOKEN__", safe)

    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    app.include_router(web.build_router(st))

    return app


def qr_svg(text: str) -> str:
    """An inline SVG QR code, dark modules on white so phone cameras read it in a dark UI."""
    import io

    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=5, border=3, dark="#0B0D17", light="#FFFFFF",
                                     xmldecl=False, svgns=True, nl=False)
    return buf.getvalue().decode()


def run() -> None:
    import sys

    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if len(sys.argv) >= 2 and sys.argv[1] == "faces":
        # python -m mneme.main faces: queue a photo lookup for everyone Mneme knows
        conn = db.connect(get_settings().db_path)
        db.migrate(conn)
        print("queued" if jobs.enqueue(conn, "faces", {}, dedupe_key=f"faces:manual:{int(time.time())}") else "already queued")
        return
    if len(sys.argv) >= 2 and sys.argv[1] in ("testset", "report"):
        # python -m mneme.main testset: queue the 25 phase 1 albums; report: progress as JSON
        conn = db.connect(get_settings().db_path)
        db.migrate(conn)
        if sys.argv[1] == "testset":
            print(f"queued {pipeline.enqueue_test_set(conn)} albums")
        else:
            print(json.dumps({"jobs": jobs.counts(conn), "albums": pipeline.report(conn)}, indent=1))
        return
    if len(sys.argv) >= 3 and sys.argv[1] == "bootstrap":
        # python -m mneme.main bootstrap "Name": prints a one-time owner link, first run only
        conn = db.connect(get_settings().db_path)
        db.migrate(conn)
        token = auth.bootstrap_owner(conn, sys.argv[2])
        print(f"/join/{token}" if token else "An owner already exists; invite people from the app.")
        return
    uvicorn.run(create_app(), host="0.0.0.0", port=8770)


if __name__ == "__main__":
    run()
