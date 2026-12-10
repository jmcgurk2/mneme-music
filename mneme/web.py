"""Explorer pages (server-rendered) and the player API that drives Music Assistant."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Body, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import airplay, artists, ask, auth, backup, cast, thumbs, explorer, jobs, journey, library, mapview, pipeline, playback, recommend, review, setup, songs, taste

log = logging.getLogger(__name__)
LYRICS_RETRY = (1.5, 2.5, 4.0)  # seconds between asks while Music Assistant fetches a track's lyrics

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# Changes on every start, so browsers fetch new CSS and scripts after an update instead of using a cached copy.
TEMPLATES.env.globals["asset_v"] = format(int(time.time()), "x")
PLACEHOLDER_ART = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><rect width='100' height='100' "
                   "fill='#20243A'/><circle cx='50' cy='50' r='22' fill='none' stroke='#2F4A55' stroke-width='3'/>"
                   "<circle cx='50' cy='50' r='4' fill='#2F4A55'/></svg>")


def build_router(get_state) -> APIRouter:
    r = APIRouter()

    def conn():
        return get_state().conn

    def viewer(maestro_session: str | None = Cookie(default=None)) -> auth.User | None:
        return auth.user_for_session(conn(), maestro_session)

    def require(user: auth.User | None = Depends(viewer)) -> auth.User:
        if user is None:
            raise HTTPException(401, "sign in or continue as guest")
        return user

    def page(request: Request, name: str, user: auth.User | None, **ctx: Any) -> HTMLResponse:
        if user is None:
            return TEMPLATES.TemplateResponse(request, "signin.html", {"user": None}, status_code=401)
        return TEMPLATES.TemplateResponse(request, name, {"user": user, "map_ctx": None, **ctx})

    def atlas() -> mapview.Atlas:
        return get_state().atlas()


    def jgraph() -> journey.JourneyGraph:
        return get_state().jgraph()


    @r.get("/", response_class=HTMLResponse)
    async def home(request: Request, show: str = "all", q: str = "", page_no: int = Query(1, alias="page", ge=1),
                   decade: int | None = None, genre: int | None = None, label: int | None = None,
                   user: auth.User | None = Depends(viewer)):
        if show not in library.FILTERS:
            show = "all"
        c = conn()
        # the whole list on one page, with an A-Z gutter to jump through it (covers load as they scroll in)
        data = library.browse(c, show, q, page_no, per_page=5000, decade=decade, genre=genre, label=label)
        if not c.execute("SELECT 1 FROM albums LIMIT 1").fetchone():  # before the first library sync
            return page(request, "albums.html", user, albums=explorer.albums(c), nav="explore", lib=None)
        current = {"show": show, "q": q, "decade": decade, "genre": genre, "label": label}

        def link(**changes: Any) -> str:
            """This page's address with some filters changed (None removes one); back to page 1."""
            params = {k: v for k, v in {**current, **changes}.items() if v not in (None, "", "all")}
            return "/?" + urlencode(params) if params else "/"

        names = {"genre": c.execute("SELECT name FROM entities WHERE id = ?", (genre,)).fetchone() if genre else None,
                 "label": c.execute("SELECT name FROM entities WHERE id = ?", (label,)).fetchone() if label else None}
        first_page = page_no == 1 and show == "all" and not (q or decade or genre or label)
        foryou = recommend.for_you(c, atlas(), user) if first_page and user else []
        recent = taste.history(c, user, limit=12, household=user is not None and user.is_guest) if first_page and user else []
        return page(request, "albums.html", user, lib=data, show=show, q=q, nav="explore", link=link,
                    tabcounts=tab_counts(c),
                    foryou=foryou, recent=recent,
                    decade=decade, genre=genre, label=label, opts=library.facet_options(c),
                    genre_name=names["genre"][0] if names["genre"] else None,
                    label_name=names["label"][0] if names["label"] else None)

    def tab_counts(c) -> dict[str, int]:
        return {"albums": c.execute("SELECT COUNT(*) FROM albums WHERE single = 0").fetchone()[0],
                "artists": artists.directory(c)["total"],
                "singles": c.execute("SELECT COUNT(*) FROM library_tracks").fetchone()[0]}

    @r.get("/artists", response_class=HTMLResponse)
    async def artists_page(request: Request, q: str = "", user: auth.User | None = Depends(viewer)):
        c = conn()
        return page(request, "artists.html", user, data=artists.directory(c, q), q=q, nav="explore",
                    tabcounts=tab_counts(c))

    @r.get("/singles", response_class=HTMLResponse)
    async def singles_page(request: Request, q: str = "", user: auth.User | None = Depends(viewer)):
        c = conn()
        return page(request, "singles.html", user, data=library.singles(c, q, artists.name_index(c)), q=q,
                    nav="explore", tabcounts=tab_counts(c))

    @r.get("/artist/{entity_id}", response_class=HTMLResponse)
    async def artist_page(entity_id: int, request: Request, user: auth.User | None = Depends(viewer)):
        c = conn()
        lead = artists.lead_for(c, entity_id)
        if lead != entity_id:  # another record of the same artist: show the one page
            return RedirectResponse(f"/artist/{lead}", status_code=302)
        a = artists.page(c, entity_id)
        if a is None:
            raise HTTPException(404, "unknown artist")
        if a.get("kind") == "artist":
            artists.hurry(c, entity_id)
        return page(request, "artist.html", user, a=a, nav="explore", map_ctx=entity_id if entity_id in atlas().nodes else None)

    @r.get("/artist", response_class=HTMLResponse)
    async def artist_by_name(request: Request, name: str = "", user: auth.User | None = Depends(viewer)):
        """An artist known only by name (none of their albums researched yet), or a link from a name."""
        c = conn()
        found = artists.find_by_name(c, name)
        if found is not None:
            return RedirectResponse(f"/artist/{found}", status_code=302)
        a = artists.page(c, None, name.strip()[:200])
        if a is None or not (a["albums"] or a["singles"]):
            raise HTTPException(404, "no artist by that name in the library")
        return page(request, "artist.html", user, a=a, nav="explore")

    @r.get("/library/{album_id}", response_class=HTMLResponse)
    async def library_album(album_id: int, request: Request, user: auth.User | None = Depends(viewer)):
        """An album Mneme hasn't researched yet: playable, with its tracks and versions from Music Assistant."""
        c = conn()
        album = c.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
        if album is None:
            raise HTTPException(404, "not in the library")
        if album["entity_id"] and user is not None:
            return RedirectResponse(f"/album/{album['entity_id']}")
        versions = [dict(v) for v in library.copies(c, album_id)]
        tracks: list[dict[str, Any]] = []
        if user is not None and get_state().ma is not None and versions:
            if not library.SHARES:
                await library.load_shares(ma())
            for v in versions:  # where each copy comes from, with its quality, as the versions panel shows it
                d = await describe_version(v["ma_uri"])
                if d.get("name") is not None:
                    v |= {"have": d["have"], "streaming": d["streaming"]}
            m = re.match(r"^([\w\-]+)://album/(.+)$", versions[0]["ma_uri"])
            try:
                for t in await ma().send("music/albums/album_tracks", item_id=m.group(2),
                                         provider_instance_id_or_domain=m.group(1)) or []:
                    tracks.append({"uri": t.get("uri"), "title": t.get("name"), "n": t.get("track_number"),
                                   "disc": t.get("disc_number") or 1})
            except Exception:
                pass
        # an album from several sources (Files + Plex + Spotify) lists each track once per source
        unique: dict[tuple, dict[str, Any]] = {}
        for t in tracks:
            unique.setdefault((t["disc"], t["n"], explorer.fold(t["title"] or "")), t)
        tracks = sorted(unique.values(), key=lambda t: (t["disc"], t["n"] or 0))
        return page(request, "library_album.html", user, la=dict(album), tracks=tracks, versions=versions, nav="explore",
                    discs=len({t["disc"] for t in tracks}), position=library.position(c, album_id))

    @r.post("/api/library/{album_id}/research")
    async def research_now(album_id: int, user: auth.User = Depends(require)) -> dict[str, Any]:
        if user.is_guest:
            raise HTTPException(403, "guests can't change the research queue")
        if not conn().execute("SELECT 1 FROM albums WHERE id = ?", (album_id,)).fetchone():
            raise HTTPException(404)
        status = library.prioritise(conn(), album_id, library.REQUESTED)
        return {"status": status, "position": library.position(conn(), album_id)}

    @r.post("/api/album/{entity_id}/write-notes")
    async def notes_now(entity_id: int, user: auth.User = Depends(require)) -> dict[str, Any]:
        if user.is_guest:
            raise HTTPException(403, "guests can't change the research queue")
        if not library.write_notes_now(conn(), entity_id):
            raise HTTPException(404, "no notes waiting to be written for this album")
        return {"ok": True}

    @r.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, user: auth.User | None = Depends(viewer)):
        if user is not None and not user.is_owner:
            raise HTTPException(403, "only owners can change settings")
        c = conn()
        return page(request, "settings.html", user, nav="settings", status=library.queue_status(c),
                    fields=setup.view(c, get_state().settings), zones=setup.zones(), modes=playback.MODES,
                    after_album=playback.after_album_mode(c), ma_connected=get_state().ma is not None,
                    backups=backup.listing(get_state().settings.data_dir),
                    cfg={k: library.get_setting(c, k) for k in library.DEFAULTS}
                    | {"last_sync": library.local_time(library.get_setting(c, "last_sync"), get_state().settings.timezone)},
                    tz=get_state().settings.timezone,
                    held=sorted(library.held_kinds(c, get_state().settings.timezone)))

    @r.post("/api/settings")
    async def save_settings(user: auth.User = Depends(require), notes_window: str | None = Body(default=None),
                            notes_paused: bool | None = Body(default=None),
                            research_paused: bool | None = Body(default=None),
                            ignore_plex: bool | None = Body(default=None)) -> dict[str, Any]:
        if not user.is_owner:
            raise HTTPException(403, "only owners can change settings")
        c = conn()
        if notes_window is not None:
            try:
                start, end = library.parse_window(notes_window)
            except ValueError as err:
                raise HTTPException(400, str(err)) from err
            library.set_setting(c, "notes_window", f"{start:%H:%M}-{end:%H:%M}")
        if notes_paused is not None:
            library.set_setting(c, "notes_paused", "1" if notes_paused else "0")
        if research_paused is not None:
            library.set_setting(c, "research_paused", "1" if research_paused else "0")
        if ignore_plex is not None and ignore_plex != ("Plex" in library.ignored_sources(c)):
            library.set_setting(c, "ignore_sources", "Plex" if ignore_plex else "")
            if ignore_plex:
                log_pruned = library.prune_ignored(c)
                auth.audit(c, "library.ignore_plex", user.id, **log_pruned)
            pipeline.schedule_sync(c, priority=jobs.URGENT)  # turning it off brings the copies back
        auth.audit(c, "settings.change", user.id, notes_window=notes_window, notes_paused=notes_paused,
                   research_paused=research_paused)
        return {"ok": True, "held": sorted(library.held_kinds(c, get_state().settings.timezone))}

    @r.post("/api/setup")
    async def save_setup(user: auth.User = Depends(require), changes: dict[str, str] = Body(embed=True)) -> dict[str, Any]:
        """Save options and keys from the Setup page and put them to work without a restart."""
        if not user.is_owner:
            raise HTTPException(403, "only owners can change the setup")
        state, c = get_state(), conn()
        try:
            changed = setup.save(c, changes)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        setup.apply(c, state.settings)
        auth.audit(c, "setup.change", user.id, fields=changed)  # names only, never values
        if {"ma_url", "ma_token"} & set(changed) and state.ma is not None:
            await state.ma.close()  # the connection loop reconnects with the new address and token
        if {"contact"} & set(changed) and state.pipeline is not None:
            state.pipeline.refresh_clients()
        return {"ok": True, "changed": changed}

    @r.post("/api/setup/playback")
    async def save_playback(user: auth.User = Depends(require), after_album: str = Body(embed=True)) -> dict[str, Any]:
        if not user.is_owner:
            raise HTTPException(403, "only owners can change the setup")
        if after_album not in playback.MODES:
            raise HTTPException(400, "unknown choice")
        library.set_setting(conn(), "after_album", after_album)
        return {"ok": True}

    @r.post("/api/setup/test")
    async def test_connection(user: auth.User = Depends(require), what: str = Body(), url: str | None = Body(default=None),
                              key: str | None = Body(default=None)) -> dict[str, Any]:
        """Try Music Assistant or the AI gateway with the values in the form (or the saved ones)."""
        if not user.is_owner:
            raise HTTPException(403, "only owners can test connections")
        s = get_state().settings
        try:
            if what == "ma":
                from .clients.music_assistant import MusicAssistantClient
                client = MusicAssistantClient(setup.validate("ma_url", url) if url else s.ma_url, key or s.ma_token, timeout=10)
                try:
                    info = await client.connect()
                finally:
                    await client.close()
                return {"ok": True, "detail": f"Connected to Music Assistant {info.get('server_version', '')}".strip()}
            if what == "llm":
                base = (setup.validate("llm_url", url) if url else s.llm_url).rstrip("/")
                async with httpx.AsyncClient(timeout=15) as client:
                    resp = await client.get(f"{base}/models", headers={"Authorization": f"Bearer {key or s.llm_key}"})
                if resp.status_code in (401, 403):
                    return {"ok": False, "detail": "The gateway refused this key."}
                resp.raise_for_status()
                models = sorted(m.get("id") for m in resp.json().get("data", []) if m.get("id"))
                return {"ok": True, "detail": f"Connected. This key can use: {', '.join(models) or 'no models listed'}",
                        "models": models}
        except ValueError as err:
            return {"ok": False, "detail": str(err)}
        except Exception as err:
            return {"ok": False, "detail": f"Couldn't connect: {type(err).__name__}: {str(err)[:160]}"}
        raise HTTPException(400, "test ma or llm")

    @r.get("/review", response_class=HTMLResponse)
    async def review_page(request: Request, tab: str = "todo", page_no: int = Query(1, alias="page", ge=1),
                          user: auth.User | None = Depends(viewer)):
        """Read the stories, approve them or flag what's wrong."""
        if user is not None and not user.is_owner:
            raise HTTPException(403, "only owners review stories")
        c = conn()
        data = review.listing(c, tab, page_no)
        for a in data["albums"]:
            full = c.execute("SELECT body FROM dossiers WHERE entity_id = ? AND length = 'full'", (a["id"],)).fetchone()
            short = c.execute("SELECT body FROM dossiers WHERE entity_id = ? AND length = 'short'", (a["id"],)).fetchone()
            a["story"] = explorer.render_notes(full["body"]) if full and full["body"] else ""
            a["short"] = explorer.render_notes(short["body"]) if short and short["body"] else ""
            a["problems"] = json.loads(a["problems"] or "[]")
            a["sources"] = explorer.album(c, a["id"])["sources"]
        return page(request, "review.html", user, data=data, tab=tab if tab in review.TABS else "todo", nav="review")

    @r.post("/api/review/{entity_id}")
    async def review_verdict(entity_id: int, user: auth.User = Depends(require), verdict: str = Body(),
                             note: str = Body(""), now: bool = Body(False)) -> dict[str, Any]:
        if not user.is_owner:
            raise HTTPException(403, "only owners review stories")
        try:
            return review.verdict(conn(), entity_id, user.id, verdict, note, rewrite_now=now)
        except LookupError:
            raise HTTPException(404, "no story for that album") from None
        except ValueError as err:
            raise HTTPException(400, str(err)) from err

    @r.post("/api/backup")
    async def backup_now(user: auth.User = Depends(require)) -> dict[str, Any]:
        if not user.is_owner:
            raise HTTPException(403, "only owners can back up")
        jobs.enqueue(conn(), "backup", {"manual": True}, priority=jobs.URGENT)
        return {"ok": True}

    @r.post("/api/library/retry")
    async def retry_unidentified(user: auth.User = Depends(require)) -> dict[str, Any]:
        if not user.is_owner:
            raise HTTPException(403, "only owners can change the research queue")
        return {"queued": library.retry_not_found(conn())}

    @r.post("/api/library/sync")
    async def sync_now(user: auth.User = Depends(require)) -> dict[str, Any]:
        if not user.is_owner:
            raise HTTPException(403, "only owners can start a sync")
        pipeline.schedule_sync(conn(), priority=jobs.URGENT)
        return {"ok": True}

    @r.get("/album/{entity_id}", response_class=HTMLResponse)
    async def album_page(entity_id: int, request: Request, user: auth.User | None = Depends(viewer)):
        a = explorer.album(conn(), entity_id)
        if a is None:
            raise HTTPException(404, "unknown album")
        notes = a["notes"].get("full")
        parts = explorer.render_parts(notes["body"]) if notes and notes["status"] in ("draft", "approved") else None
        related = atlas().related_albums(entity_id) if entity_id in atlas().nodes else []
        prefs = sorted(taste.prefs_for(conn(), user, [entity_id]).get(entity_id, set()))
        return page(request, "album.html", user, a=a, nav="explore", related=related, prefs=prefs, map_ctx=entity_id,
                    can_journey=jgraph().start_track(entity_id) is not None,
                    story=parts[0] if parts else None, notes_html=parts[1] if parts else None,
                    story_status=notes["status"] if notes else None)

    @r.get("/person/{entity_id}", response_class=HTMLResponse)
    async def person_page(entity_id: int, request: Request, user: auth.User | None = Depends(viewer)):
        p = explorer.person(conn(), entity_id)
        if p is None:
            raise HTTPException(404, "unknown person")
        if p["kind"] == "artist":  # bands and solo artists have their own page
            return RedirectResponse(f"/artist/{entity_id}", status_code=302)
        collab = atlas().collaborators(entity_id) if entity_id in atlas().nodes else []
        return page(request, "person.html", user, p=p, collab=collab, songs=explorer.songs_written(conn(), entity_id),
                    map_ctx=entity_id if entity_id in atlas().nodes else None,
                    heyday=explorer.heyday(conn(), p),
                    nav="people")

    def facet_page(kind: str):
        async def handler(entity_id: int, request: Request, user: auth.User | None = Depends(viewer)):
            f = explorer.facet(conn(), entity_id)
            if f is None or f["kind"] != kind:
                raise HTTPException(404, f"unknown {kind}")
            return page(request, "facet.html", user, f=f, nav="explore",
                        map_ctx=entity_id if f["kind"] == "studio" and entity_id in atlas().nodes else None)
        return handler

    for _kind in ("label", "genre", "studio"):
        r.add_api_route(f"/{_kind}/{{entity_id}}", facet_page(_kind), methods=["GET"], response_class=HTMLResponse)

    @r.get("/era/{decade}", response_class=HTMLResponse)
    async def era_page(decade: int, request: Request, user: auth.User | None = Depends(viewer)):
        if decade % 10 or not 1900 <= decade <= 2090:
            raise HTTPException(404, "eras are decades, like /era/1970")
        return page(request, "era.html", user, e=explorer.era(conn(), decade), nav="explore")

    @r.get("/song/{work_id}", response_class=HTMLResponse)
    async def song_page(work_id: int, request: Request, user: auth.User | None = Depends(viewer)):
        c = conn()
        sg = explorer.song(c, work_id)
        if sg is None:
            raise HTTPException(404, "unknown song")
        if not songs.checked(c, work_id) and sg["versions"]:
            # not looked up yet: move its album's lookup up the line
            album = sg["versions"][0]["album"]["id"]
            jobs.enqueue(c, "song_notes", {"entity_id": album}, dedupe_key=f"songs:{album}", priority=50)
            sg["looking"] = True
        return page(request, "song.html", user, sg=sg, nav="explore")

    @r.get("/api/song/{work_id}/about")
    async def song_about(work_id: int, user: auth.User = Depends(require)) -> dict[str, Any]:
        return {"id": work_id, "about": songs.about(conn(), work_id)}

    @r.get("/art/{entity_id}/thumb")
    async def art_thumb(entity_id: int):
        return await thumbs.serve(conn(), get_state().settings, entity_id)

    @r.get("/universe", response_class=HTMLResponse)
    async def universe_page(request: Request, user: auth.User | None = Depends(viewer), key: str = "",
                            player: str = "", tv: str = ""):
        if key:  # on a TV: read-only, presenting, following one speaker
            if not cast.key_ok(conn(), key):
                return HTMLResponse("<body style='background:#0B0D17;color:#EEE8DA;font:3vw sans-serif;display:grid;"
                                    "place-items:center;height:100vh;margin:0'>Cast to this TV again from Mneme.</body>",
                                    status_code=403)
            return TEMPLATES.TemplateResponse(request, "universe.html", {
                "user": None, "map_ctx": None, "nav": "universe", "fullscreen": True,
                "tvmode": {"key": key, "player": player, "tv": tv}})
        return page(request, "universe.html", user, nav="universe", fullscreen=True)

    @r.get("/api/universe")
    async def universe_data(everyone: bool = False, key: str = "",
                            user: auth.User | None = Depends(viewer)) -> dict[str, Any]:
        if user is None:
            if not key:
                raise HTTPException(401, "sign in or continue as guest")
            tv_viewer(key)
        c = conn()
        genres = {r[0]: r[1] for r in c.execute("""
            SELECT r.source_id, g.name FROM relationships r JOIN entities g ON g.id = r.target_id
            WHERE r.type = 'has_genre' AND CAST(r.role AS INTEGER) = (SELECT MAX(CAST(x.role AS INTEGER))
              FROM relationships x WHERE x.source_id = r.source_id AND x.type = 'has_genre')""")}
        plays = {r[0]: r[1] for r in c.execute(
            "SELECT entity_id, COUNT(*) FROM play_history WHERE entity_id IS NOT NULL GROUP BY entity_id")}
        data = atlas().universe(everyone=everyone, genres=genres, plays=plays)
        data["version"] = f"{len(data['nodes'])}-{len(data['links'])}"
        return data

    @r.get("/art/{entity_id}")
    async def art(entity_id: int):
        """Cover art from the Cover Art Archive, fetched once and kept on disk."""
        c = conn()
        row = c.execute("SELECT mbid, art_path FROM entities WHERE id = ?", (entity_id,)).fetchone()
        if row is None:
            raise HTTPException(404)
        if row["art_path"] and row["art_path"] != "none" and Path(row["art_path"]).exists():
            return FileResponse(row["art_path"], media_type="image/jpeg",
                                headers={"Cache-Control": "public, max-age=604800"})
        if row["art_path"] != "none" and row["mbid"]:
            settings = get_state().settings
            try:
                async with httpx.AsyncClient(headers={"User-Agent": settings.user_agent}, timeout=20,
                                             follow_redirects=True) as client:
                    resp = await client.get(f"https://coverartarchive.org/release-group/{row['mbid']}/front-500")
                if resp.status_code == 200 and resp.content:
                    folder = settings.data_dir / "art"
                    folder.mkdir(parents=True, exist_ok=True)
                    path = folder / f"{entity_id}.jpg"
                    path.write_bytes(resp.content)
                    c.execute("UPDATE entities SET art_path = ? WHERE id = ?", (str(path), entity_id))
                    return FileResponse(path, media_type="image/jpeg",
                                        headers={"Cache-Control": "public, max-age=604800"})
                if resp.status_code == 404:
                    c.execute("UPDATE entities SET art_path = 'none' WHERE id = ?", (entity_id,))
            except httpx.HTTPError:
                pass
        return Response(PLACEHOLDER_ART, media_type="image/svg+xml")

    @r.get("/map", response_class=HTMLResponse)
    async def map_start(request: Request, user: auth.User | None = Depends(viewer)):
        first = next(iter(explorer.albums(conn())), None)
        if user is None or first is None:
            return page(request, "albums.html", user, albums=[], nav="map")
        return RedirectResponse(f"/map/{first['id']}")

    @r.get("/map/{entity_id}", response_class=HTMLResponse)
    async def map_page(entity_id: int, request: Request, user: auth.User | None = Depends(viewer)):
        node = atlas().nodes.get(entity_id)
        if node is None:
            raise HTTPException(404, "not on the map yet")
        return page(request, "map.html", user, node=node, groups=mapview.GROUP_LABEL, nav="map", map_ctx=entity_id)

    @r.get("/api/map/find")
    async def map_find(q: str = "", user: auth.User = Depends(require)) -> list[dict[str, Any]]:
        return atlas().find(q)

    @r.get("/api/map/path")
    async def map_path(start: int, goal: int, user: auth.User = Depends(require)) -> dict[str, Any]:
        steps = atlas().path(start, goal)
        if steps is None:
            raise HTTPException(404, "no connection found through the albums Mneme knows")
        return {"steps": steps}

    @r.get("/api/map/{entity_id}/focus")
    async def map_focus(entity_id: int, user: auth.User = Depends(require)) -> dict[str, Any]:
        try:
            return atlas().focus(entity_id)
        except KeyError:
            raise HTTPException(404, "not on the map yet") from None

    @r.get("/api/map/{entity_id}")
    async def map_data(entity_id: int, groups: str = "", user: auth.User = Depends(require)) -> dict[str, Any]:
        wanted = {g for g in groups.split(",") if g in mapview.GROUP_LABEL} or None
        try:
            return atlas().around(entity_id, wanted)
        except KeyError:
            raise HTTPException(404, "not on the map yet") from None

    @r.post("/api/album/{entity_id}/ask")
    async def ask_album(entity_id: int, user: auth.User = Depends(require),
                        question: str = Body(embed=True)) -> dict[str, Any]:
        question = " ".join(question.split())[:300]
        if len(question) < 3:
            raise HTTPException(400, "ask a question")
        if not conn().execute("SELECT 1 FROM entities WHERE id = ? AND kind = 'release_group'", (entity_id,)).fetchone():
            raise HTTPException(404, "unknown album")
        s = get_state().settings
        try:
            return await ask.answer(conn(), get_state().llm(), s.llm_extract_model, entity_id, question)
        except httpx.HTTPError as err:
            raise HTTPException(503, "the local AI model didn't answer; try again in a minute") from err

    @r.post("/api/pref")
    async def pref(user: auth.User = Depends(require), entity_id: int = Body(), kind: str = Body(),
                   on: bool = Body(True)) -> dict[str, Any]:
        if user.is_guest:
            raise HTTPException(403, "guests can't keep likes or a never-play list")
        if not conn().execute("SELECT 1 FROM entities WHERE id = ?", (entity_id,)).fetchone():
            raise HTTPException(404)
        try:
            taste.set_pref(conn(), user, entity_id, kind, on)
        except ValueError:
            raise HTTPException(400, "like or never_play") from None
        return {"prefs": sorted(taste.prefs_for(conn(), user, [entity_id]).get(entity_id, set()))}

    @r.get("/journey/album/{entity_id}")
    async def journey_from_album(entity_id: int, user: auth.User | None = Depends(viewer)):
        start = jgraph().start_track(entity_id)
        if start is None:
            raise HTTPException(404, "no tracks of this album are in the library")
        return RedirectResponse(f"/journey/{start}")

    @r.get("/journey/{rec_id}", response_class=HTMLResponse)
    async def journey_page(rec_id: int, request: Request, seed: int = 0, user: auth.User | None = Depends(viewer)):
        g = jgraph()
        if rec_id not in g.tracks:
            raise HTTPException(404, "that track isn't in the library")
        steps = g.walk(rec_id, seed=seed, never=taste.never_play(conn(), user), liked=taste.likes(conn(), user))
        return page(request, "journey.html", user, steps=steps, start=rec_id, seed=seed, nav="explore")

    async def play_tracks(user: auth.User, player_id: str, recs: list[int], mode: str | None = None) -> dict[str, Any]:
        """Queue recordings on a speaker (replacing what's there) and plan what follows."""
        g, c = jgraph(), conn()
        uris = await playback.resolve(c, ma(), g, recs[:40])
        if not uris:
            raise HTTPException(404, "couldn't find these tracks in Music Assistant")
        await ma().send("player_queues/play_media", queue_id=player_id, media=uris, option="replace")
        first = g.tracks.get(recs[0]) if recs else None
        auth.record_play(c, user, uris[0], player_id, first.album if first else None)
        then = await playback.set_plan(c, ma(), player_id, None if user.is_guest else user.id, uris,
                                       seed=recs[-1] if recs else None, mode=mode)
        return {"ok": True, "queued": len(uris), "of": len(recs), "then": then}

    @r.post("/api/journey/play")
    async def journey_play(user: auth.User = Depends(require), tracks: list[int] = Body(), player_id: str = Body()) -> dict:
        return await play_tracks(user, player_id, tracks)

    @r.post("/api/radio")
    async def radio(user: auth.User = Depends(require), player_id: str = Body(), kind: str = Body(),
                    entity_id: int = Body()) -> dict:
        """Radio from a track, album or person: a journey now, and more connected music as it runs low."""
        g = jgraph()
        start = playback.radio_seed(conn(), g, kind, entity_id)
        if start is None:
            raise HTTPException(404, "nothing playable connects to this yet")
        steps = g.walk(start, length=8, seed=int(time.time()), never=taste.never_play(conn(), user))
        return await play_tracks(user, player_id, [s["id"] for s in steps], mode="maestro_radio")

    @r.get("/mixes", response_class=HTMLResponse)
    async def mixes_page(request: Request, user: auth.User | None = Depends(viewer)):
        g = jgraph()
        mixes = playback.mixes(conn(), g, atlas(), user) if user else []
        for m in mixes:
            m["preview"] = [g.step(t, None, None) for t in m["tracks"][:6]]
        return page(request, "mixes.html", user, mixes=mixes, nav="mixes")

    @r.post("/api/mix/play")
    async def mix_play(user: auth.User = Depends(require), key: str = Body(), player_id: str = Body()) -> dict:
        m = next((m for m in playback.mixes(conn(), jgraph(), atlas(), user) if m["key"] == key), None)
        if m is None:
            raise HTTPException(404, "that mix isn't available today")
        return await play_tracks(user, player_id, m["tracks"])

    @r.get("/me", response_class=HTMLResponse)
    async def me_page(request: Request, user: auth.User | None = Depends(viewer)):
        c = conn()
        liked = never = []
        if user is not None and not user.is_guest:
            rows = lambda kind: [dict(r) for r in c.execute(  # noqa: E731
                "SELECT e.id, e.name, e.kind, p.created_at FROM preferences p JOIN entities e ON e.id = p.entity_id "
                "WHERE p.user_id = ? AND p.kind = ? ORDER BY p.created_at DESC", (user.id, kind))]
            liked, never = rows("like"), rows("never_play")
        return page(request, "me.html", user, liked=liked, never=never, nav="me",
                    history=taste.history(c, user, limit=80) if user else [])

    @r.get("/face/{entity_id}")
    async def face(entity_id: int):
        """A cached headshot. Pages only link here once the photo is on disk."""
        path = get_state().settings.data_dir / "faces" / f"{entity_id}.jpg"
        if not path.exists():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=604800"})

    # --- player: everything goes through Music Assistant -----------------
    def ma():
        client = get_state().ma
        if client is None:
            raise HTTPException(503, "Music Assistant is not connected")
        return client

    def ma_http() -> str:
        """Music Assistant's HTTP base, from its WebSocket URL (ws://host:8095/ws -> http://host:8095)."""
        url = get_state().settings.ma_url
        return url.replace("wss://", "https://").replace("ws://", "http://").removesuffix("/ws").rstrip("/")

    def art_url(media: dict[str, Any]) -> str | None:
        """Route Music Assistant's image proxy through Mneme, so the browser never needs MA's address."""
        url = media.get("image_url") or ""
        m = re.search(r"/imageproxy/([0-9a-f]{16,128})", url)
        return f"/ma-image/{m.group(1)}" if m else None

    def outside_source(p: dict[str, Any], player_ids: set[str]) -> str | None:
        """The name of a source Music Assistant isn't playing (a TV, line-in, someone's phone over
        AirPlay), or None when the speaker is on its Music Assistant queue."""
        src = p.get("active_source")
        if not src or src == p.get("player_id") or src in player_ids:
            return None
        names = {s.get("id"): s.get("name") for s in p.get("source_list") or [] if isinstance(s, dict)}
        name = names.get(src) or str(src)
        return name.upper() if len(name) <= 3 else name[:1].upper() + name[1:]

    async def all_queues() -> dict[str, dict[str, Any]]:
        try:
            return {q.get("queue_id"): q for q in await ma().send("player_queues/all") or [] if isinstance(q, dict)}
        except Exception:
            return {}

    def player_view(p: dict[str, Any], player_ids: set[str] | None = None,
                    queues: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        media = p.get("current_media") or {}
        state = p.get("playback_state") or p.get("state")
        elapsed = media.get("elapsed_time") if media.get("elapsed_time") else p.get("elapsed_time")
        updated = media.get("elapsed_time_last_updated") if media.get("elapsed_time") else p.get("elapsed_time_last_updated")
        source = outside_source(p, player_ids or set())
        q = (queues or {}).get(p.get("active_source") or "") or (queues or {}).get(p.get("player_id") or "")
        queue_duration = None
        if q and not source and q.get("state") in ("playing", "paused") and q.get("elapsed_time") is not None:
            # speakers in flow mode play one long stream, so their own position counts from when it started;
            # the queue knows where the current track is
            elapsed, updated = q["elapsed_time"], q.get("elapsed_time_last_updated")
            queue_duration = (q.get("current_item") or {}).get("duration")
        if state == "playing" and elapsed is not None and updated:
            elapsed = elapsed + max(0.0, time.time() - updated)
        features = p.get("supported_features") or []
        return {
            "id": p.get("player_id"), "name": p.get("display_name") or p.get("name"),
            "available": p.get("available", True), "state": state, "volume": p.get("volume_level"),
            "group_volume": p.get("group_volume"), "can_volume": "volume_set" in features,
            "members": [m for m in p.get("group_members") or [] if m != p.get("player_id")],
            "synced_to": p.get("synced_to"), "can_group_with": p.get("can_group_with") or [],
            "can_seek": "seek" in features, "can_group": "set_members" in features,
            "title": media.get("title"), "artist": media.get("artist"), "album": media.get("album"),
            "duration": media.get("duration") or queue_duration, "elapsed": round(elapsed, 1) if elapsed is not None else None,
            "art": art_url(media), "source": source,
        }

    @r.get("/api/players")
    async def players(user: auth.User = Depends(require)) -> list[dict[str, Any]]:
        everyone = await ma().players() or []
        ids, queues = {p.get("player_id") for p in everyone}, await all_queues()
        out = [player_view(p, ids, queues) for p in everyone
               if not (p.get("hidden") or p.get("hide_in_ui") or p.get("enabled") is False)]
        return sorted(out, key=lambda x: (not x["available"], x["name"] or ""))

    @r.get("/api/player/{player_id}/now")
    async def now_playing(player_id: str, user: auth.User = Depends(require)) -> dict[str, Any]:
        return await now_for(player_id)

    async def now_for(player_id: str) -> dict[str, Any]:
        """What's on a player, matched back to an album Mneme knows when it can be, with what Mneme
        knows about it: who plays on this track and the album's short note."""
        q = await ma().send("player_queues/get_active_queue", player_id=player_id) or {}
        current = q.get("current_item") or {}
        item = current.get("media_item") or {}
        album = item.get("album") or {}
        artists = [a.get("name") for a in item.get("artists") or [] if a.get("name")]
        entity_id = explorer.match_album(conn(), album.get("uri"), album.get("name"), artists)
        out: dict[str, Any] = {
            "title": item.get("name"), "artists": artists, "album": album.get("name"), "uri": item.get("uri"),
            "disc": item.get("disc_number"), "track": item.get("track_number"), "entity_id": entity_id,
            "year": album.get("year"), "duration": current.get("duration"),
            "art": art_url({"image_url": f"/imageproxy/{(current.get('image') or {}).get('proxy_id') or ''}"}),
            "next": ((q.get("next_item") or {}).get("name")), "credits": None, "note": None}
        warm_lyrics(((q.get("next_item") or {}).get("media_item") or {}).get("uri"))
        if entity_id:
            c = conn()
            out["credits"] = explorer.track_credits(c, entity_id, item.get("disc_number"), item.get("track_number"),
                                                    item.get("name"))
            full = c.execute("SELECT body FROM dossiers WHERE entity_id = ? AND length = 'full' AND status IN ('draft', 'approved')",
                             (entity_id,)).fetchone()
            out["story"], out["notes"] = explorer.render_parts(full["body"]) if full else (None, None)
            out["story_state"] = None if full else library.notes_state(c, entity_id)
            out["album_art"] = f"/art/{entity_id}"
        else:  # not researched yet: say where it stands (playing it starts the research)
            la = library.album_for_uri(conn(), album.get("uri") or "") if album.get("uri") else None
            out["library_id"] = la["id"] if la else None
            out["research_state"] = la["status"] if la else None
        return out

    @r.get("/api/lyrics")
    async def lyrics(uri: str, user: auth.User = Depends(require)) -> dict[str, Any]:
        return await lyrics_for(uri)

    async def lyrics_for(uri: str) -> dict[str, Any]:
        """Lyrics for a track from Music Assistant (LRCLIB): timed when available, else plain."""
        m = re.match(r"^([\w\-]+)://track/(.+)$", uri)
        if not m:
            raise HTTPException(400, "not a track")
        # Music Assistant looks lyrics up (LRCLIB) in the background the first time a track is asked for and
        # answers "none" meanwhile, so a song that has just started is asked again for a few seconds
        md: dict[str, Any] = {}
        for wait in (0.0, *LYRICS_RETRY):
            if wait:
                await asyncio.sleep(wait)
            t = await ma().send("music/tracks/get", item_id=m.group(2), provider_instance_id_or_domain=m.group(1)) or {}
            md = t.get("metadata") or {}
            if md.get("lrc_lyrics") or md.get("lyrics"):
                break
        return {"lrc": md.get("lrc_lyrics") or None, "plain": md.get("lyrics") or None}

    warmed: list[str] = []
    warming: set[asyncio.Task[None]] = set()  # held so a task isn't collected before it runs

    def warm_lyrics(uri: str | None) -> None:
        """Ask for the next track now, so Music Assistant has its lyrics by the time it plays."""
        m = re.match(r"^([\w\-]+)://track/(.+)$", uri or "")
        if not m or uri in warmed:
            return
        warmed.append(uri); del warmed[:-50]

        async def ask() -> None:
            try:
                await ma().send("music/tracks/get", item_id=m.group(2), provider_instance_id_or_domain=m.group(1))
            except Exception:
                log.debug("couldn't warm lyrics for %s", uri)
        task = asyncio.create_task(ask())
        warming.add(task); task.add_done_callback(warming.discard)

    @r.get("/now", response_class=HTMLResponse)
    async def now_page(request: Request, user: auth.User | None = Depends(viewer)):
        return page(request, "now.html", user, nav="now")

    async def find_track_uri(album_uri: str, disc: int, number: int, title: str) -> str | None:
        """The Music Assistant URI of one track on an album, by disc and number, then by title."""
        m = re.match(r"^([\w\-]+)://album/(.+)$", album_uri)
        if not m:
            return None
        tracks = await ma().send("music/albums/album_tracks", item_id=m.group(2),
                                 provider_instance_id_or_domain=m.group(1)) or []
        for t in tracks:
            if (t.get("disc_number") or 1) == disc and t.get("track_number") == number:
                return t.get("uri")
        wanted = explorer.fold(title)
        return next((t.get("uri") for t in tracks if explorer.fold(t.get("name", "")) == wanted), None)

    COPY_ORDER = ("SELECT ma_uri, path, preferred FROM library_items WHERE entity_id = ? "
                  "ORDER BY preferred DESC, CASE WHEN path LIKE '%filesystem%' THEN 0 ELSE 1 END, rowid")

    @r.post("/api/play")
    async def play(user: auth.User = Depends(require), player_id: str = Body(), entity_id: int | None = Body(default=None),
                   track_id: int | None = Body(default=None), ma_uri: str | None = Body(default=None),
                   library_id: int | None = Body(default=None), track_uri: str | None = Body(default=None)) -> dict:
        if library_id is not None:  # an album not yet researched: play its best copy from Music Assistant
            versions = library.copies(conn(), library_id)
            if not versions:
                raise HTTPException(404, "not in the library")
            chosen = next((v for v in versions if v["ma_uri"] == ma_uri), None) if ma_uri else versions[0]
            if chosen is None:
                raise HTTPException(404, "that version isn't one of this album's copies")
            la = {"ma_uri": chosen["ma_uri"]}
            args = {"queue_id": player_id, "media": la["ma_uri"], "option": "replace"}
            if track_uri:
                if not re.fullmatch(r"[\w\-]+://track/[^\s]+", track_uri):
                    raise HTTPException(400, "not a track")
                args["start_item"] = track_uri
            await ma().send("player_queues/play_media", **args)
            auth.record_play(conn(), user, track_uri or la["ma_uri"], player_id, None, album_id=library_id)
            known = [c["ma_uri"] for c in versions] + ([track_uri] if track_uri else [])
            mode = await playback.set_plan(conn(), ma(), player_id, None if user.is_guest else user.id, known)
            return {"ok": True, "then": mode}
        if entity_id is None and track_uri:  # a single song (from Singles or an artist's page)
            if not re.fullmatch(r"[\w\-]+://track/[^\s]+", track_uri):
                raise HTTPException(400, "not a track")
            await ma().send("player_queues/play_media", queue_id=player_id, media=track_uri, option="replace")
            single = conn().execute("SELECT album_id FROM library_tracks WHERE ma_uri = ?", (track_uri,)).fetchone()
            auth.record_play(conn(), user, track_uri, player_id, None, album_id=single["album_id"] if single else None)
            mode = await playback.set_plan(conn(), ma(), player_id, None if user.is_guest else user.id, [track_uri])
            return {"ok": True, "then": mode}
        if entity_id is None:
            raise HTTPException(400, "say what to play")
        copies = conn().execute(COPY_ORDER, (entity_id,)).fetchall()
        if not copies:
            raise HTTPException(404, "not in the library")
        row = next((c for c in copies if c["ma_uri"] == ma_uri), None) if ma_uri else copies[0]
        if row is None:
            raise HTTPException(404, "that version isn't one of this album's copies")
        args: dict[str, Any] = {"queue_id": player_id, "media": row["ma_uri"], "option": "replace"}
        if track_id is not None:
            t = explorer.track(conn(), entity_id, track_id)
            if t is None:
                raise HTTPException(404, "not a track on this album")
            uri = await find_track_uri(row["ma_uri"], t["disc"], t["n"], t["title"])
            if uri is None:
                raise HTTPException(404, "couldn't find that track in Music Assistant's copy of the album")
            args["start_item"] = uri
        await ma().send("player_queues/play_media", **args)
        auth.record_play(conn(), user, args.get("start_item", row["ma_uri"]), player_id, entity_id)
        known = [c["ma_uri"] for c in copies] + ([args["start_item"]] if "start_item" in args else [])
        await playback.set_plan(conn(), ma(), player_id, None if user.is_guest else user.id, known,
                                seed=track_id or jgraph().start_track(entity_id))
        return {"ok": True}

    def describe_format(f: dict[str, Any] | None) -> str:
        if not f:
            return ""
        kind = (f.get("content_type") or "").upper()
        kind = "" if kind in ("?", "UNKNOWN") else kind
        hires = (f.get("bit_depth") or 16) > 16 or (f.get("sample_rate") or 44100) > 48000
        detail = f"{f.get('bit_depth')}-bit/{(f.get('sample_rate') or 0) / 1000:g} kHz" if hires else ""
        return " ".join(x for x in (kind, detail) if x) or ("CD quality" if f.get("sample_rate") else "")

    async def describe_version(uri: str) -> dict[str, Any]:
        """One copy in Music Assistant: the sources you have it from (each with its quality), what it only
        matched on streaming services, its track count and year."""
        m = re.match(r"^([\w\-]+)://album/(.+)$", uri)
        if not m:
            return {"uri": uri, "name": None, "error": "not an album"}
        try:
            a = await ma().send("music/albums/get", item_id=m.group(2), provider_instance_id_or_domain=m.group(1)) or {}
            tracks = await ma().send("music/albums/album_tracks", item_id=m.group(2),
                                     provider_instance_id_or_domain=m.group(1)) or []
        except Exception as err:  # a copy Music Assistant no longer has
            return {"uri": uri, "name": None, "error": str(err)[:120]}
        ignore = library.ignored_sources(conn())
        fmt: dict[str, dict[str, Any]] = {}
        for t in tracks:
            for pm in t.get("provider_mappings") or []:
                if pm.get("audio_format"):
                    fmt.setdefault(pm.get("provider_instance") or pm.get("provider_domain") or "", pm["audio_format"])
        mappings = a.get("provider_mappings") or []
        mine = library.owned(mappings)
        have, streaming = [], []
        for pm in mappings:
            label = library.source_label(pm)
            if label in ignore:
                continue
            if pm in mine and not (pm.get("provider_domain") or "").startswith("filesystem"):
                label = f"{label} library"  # saved in your Spotify / Apple Music library: streamed, not a file
            entry = {"label": label, "quality": library.quality(fmt.get(pm.get("provider_instance") or pm.get("provider_domain") or ""))}
            target = have if pm in mine else streaming
            if all(e["label"] != label for e in target):
                target.append(entry)
        first = next((pm.get("audio_format") for t in tracks[:1] for pm in library.owned(t.get("provider_mappings"))
                      if pm.get("audio_format")), None)
        return {"uri": uri, "name": a.get("name"), "year": a.get("year"), "tracks": len(tracks),
                "have": have, "streaming": [e["label"] for e in streaming],
                "sources": sorted({e["label"] for e in have}), "format": describe_format(first)}

    @r.get("/api/album/{entity_id}/versions")
    async def versions(entity_id: int, user: auth.User = Depends(require)) -> list[dict[str, Any]]:
        """Each copy of the album in Music Assistant: where it comes from, its quality and track count."""
        if not library.SHARES:
            await library.load_shares(ma())
        return [await describe_version(c["ma_uri"]) | {"preferred": bool(c["preferred"])}
                for c in conn().execute(COPY_ORDER, (entity_id,)).fetchall() if library.URI.match(c["ma_uri"] or "")]

    @r.post("/api/album/{entity_id}/versions/prefer")
    async def prefer_version(entity_id: int, user: auth.User = Depends(require), uri: str = Body(embed=True)) -> dict:
        if user.is_guest:
            raise HTTPException(403, "guests can't change the default version")
        c = conn()
        if not c.execute("SELECT 1 FROM library_items WHERE entity_id = ? AND ma_uri = ?", (entity_id, uri)).fetchone():
            raise HTTPException(404, "that version isn't one of this album's copies")
        c.execute("UPDATE library_items SET preferred = (ma_uri = ?) WHERE entity_id = ?", (uri, entity_id))
        return {"ok": True}

    @r.post("/api/player/{player_id}/rooms")
    async def rooms(player_id: str, user: auth.User = Depends(require),
                    add: list[str] = Body(default=[]), remove: list[str] = Body(default=[])) -> dict:
        """Group speakers: the chosen player leads, the others follow it."""
        if user.is_guest:
            raise HTTPException(403, "guests can't regroup speakers")
        await ma().send("players/cmd/set_members", target_player=player_id,
                        player_ids_to_add=add or None, player_ids_to_remove=remove or None)
        return {"ok": True}

    @r.post("/api/player/{player_id}/{command}")
    async def player_cmd(player_id: str, command: str, user: auth.User = Depends(require),
                         level: int | None = Body(default=None, embed=True),
                         position: int | None = Body(default=None, embed=True)) -> dict:
        commands = {"play_pause": "players/cmd/play_pause", "next": "players/cmd/next",
                    "previous": "players/cmd/previous", "volume": "players/cmd/volume_set",
                    "group_volume": "players/cmd/group_volume",
                    "seek": "players/cmd/seek", "stop": "players/cmd/stop"}
        if command not in commands:
            raise HTTPException(404, "unknown command")
        args: dict[str, Any] = {"player_id": player_id}
        if command in ("volume", "group_volume"):
            args["volume_level"] = max(0, min(100, int(level or 0)))
        if command == "seek":
            args["position"] = max(0, int(position or 0))
        await ma().send(commands[command], **args)
        return {"ok": True}

    # ---- TVs: a big-screen now-playing page, cast to Chromecast and Google TV devices ----
    def tv_viewer(key: str | None) -> None:
        if not cast.key_ok(conn(), key):
            raise HTTPException(403, "this TV link has been reset: cast to the TV again from Mneme")

    def caster(user: auth.User) -> None:
        if user.is_guest:
            raise HTTPException(403, "guests can't cast to TVs")

    def owner_only(user: auth.User) -> None:
        if not user.is_owner:
            raise HTTPException(403, "only owners manage TVs")

    @r.get("/tv", response_class=HTMLResponse)
    async def tv_page(request: Request, key: str = "", player: str = "", show: str = "cycle", tv: str = ""):
        if not cast.key_ok(conn(), key):
            return HTMLResponse("<body style='background:#0B0D17;color:#EEE8DA;font:3vw sans-serif;display:grid;"
                                "place-items:center;height:100vh;margin:0'>Cast to this TV again from Mneme.</body>",
                                status_code=403)
        cast.note(conn(), which_tv(request, tv), browser=request.headers.get("user-agent", "")[:300])
        return TEMPLATES.TemplateResponse(request, "tv.html", {"key": key, "player": player, "tv": tv,
                                                               "show": show if show in cast.VIEWS else "cycle"})

    def which_tv(request: Request, tv: str) -> str:
        """The TV a page is for: its own address, or for an Apple TV (drawn by Mneme's own browser) the
        address it names. Only Mneme itself may name one."""
        host = request.client.host if request.client else ""
        return tv if tv and host in ("127.0.0.1", "::1") else host

    @r.get("/api/tv/now")
    async def tv_now(request: Request, key: str = "", player: str = "", show: str = "cycle",
                     tv: str = "") -> dict[str, Any]:
        tv_viewer(key)
        # what this TV was last asked to show (switching story and lyrics doesn't need a new cast)
        chosen = cast.view(conn(), which_tv(request, tv))
        player = chosen.get("player") or player
        show = chosen.get("show") or show
        everyone = await ma().players() or []
        found = next((p for p in everyone if p.get("player_id") == player), None)
        if found is None:
            return {"player": None, "now": None, "show": show}
        view = player_view(found, {p.get("player_id") for p in everyone}, await all_queues())
        return {"player": view, "now": await now_for(player) if view["title"] else None, "show": show}

    @r.get("/api/tv/map")
    async def tv_map(key: str = "", entity: int = 0) -> dict[str, Any]:
        """The album and its people, and the albums they connect it to: the TV's map view."""
        tv_viewer(key)
        a = explorer.album(conn(), entity)
        if a is None:
            raise HTTPException(404, "unknown album")
        # only the people credited on this album; the band's full web of connections is the Map page's job
        people = [{"name": p["name"], "face": p["face"], "initials": p["initials"],
                   "role": ", ".join(r["label"] for r in p["roles"][:2])} for p in a["credits"][:10]]
        related = atlas().related_albums(entity, limit=5) if entity in atlas().nodes else []
        return {"album": {"id": entity, "name": a["name"], "year": a.get("year")}, "people": people,
                "related": [{"id": r["id"], "name": r["name"], "year": r.get("year"), "why": r.get("why", "")}
                            for r in related]}

    @r.post("/api/tv/report")
    async def tv_report(request: Request, key: str = "", tv: str = "", msg: str = Body(embed=True),
                        failed: bool = Body(default=False, embed=True)) -> dict[str, Any]:
        """A TV says what went wrong drawing the Universe (with its browser version), so the log shows why."""
        tv_viewer(key)
        ip = which_tv(request, tv)
        msg = " ".join(msg.split())[:400]
        log.warning("TV %s (%s): %s", ip, request.headers.get("user-agent", "?")[:200], msg)
        cast.note(conn(), ip, browser=request.headers.get("user-agent", "")[:300])
        cast.problem(conn(), ip, f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} {msg}")
        if failed:
            cast.no_universe(conn(), ip)
        return {"ok": True}

    @r.get("/api/tv/lyrics")
    async def tv_lyrics(key: str = "", uri: str = "") -> dict[str, Any]:
        tv_viewer(key)
        return await lyrics_for(uri)

    @r.get("/api/tvs")
    async def tv_list(user: auth.User = Depends(require)) -> dict[str, Any]:
        caster(user)
        c = conn()
        views = cast.views(c)
        return {"tvs": [{**t, "show": (views.get(t["ip"]) or {}).get("show", "cycle"),
                         "universe": not (views.get(t["ip"]) or {}).get("no_universe"),
                         **({"paired": airplay.paired(c, t["ip"])} if airplay.is_airplay(t) else {})}
                        for t in cast.tvs(c)],
                "networks": library.get_setting(c, "cast_networks")}

    @r.post("/api/tvs/view")
    async def tv_view(user: auth.User = Depends(require), ip: str = Body(), show: str = Body()) -> dict[str, Any]:
        """Switch what a TV shows (cycle, story, notes, lyrics, map); it changes within a few seconds."""
        caster(user)
        c = conn()
        if cast.known(c, ip) is None:
            raise HTTPException(404, "unknown TV")
        if show not in cast.VIEWS:
            raise HTTPException(400, "unknown view")
        if show == "universe" and cast.view(c, ip).get("no_universe"):
            raise HTTPException(400, "this TV's browser can't draw the 3D Universe")
        cast.set_view(c, ip, show=show)
        return {"ok": True, "show": show}

    @r.post("/api/tvs/scan")
    async def tv_scan(user: auth.User = Depends(require), networks: str = Body(embed=True)) -> dict[str, Any]:
        """Look for TVs on these networks (mDNS doesn't cross VLANs, so Mneme knocks on each address)."""
        owner_only(user)
        c = conn()
        try:
            nets = cast.networks(networks)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        if not nets:
            raise HTTPException(400, "name at least one network, e.g. 192.168.1.0/24")
        library.set_setting(c, "cast_networks", ", ".join(str(n) for n in nets))
        found = await cast.scan(nets)
        found += await apple_tvs()
        cast.save_tvs(c, cast.tvs(c) + found)
        auth.audit(c, "tvs.scan", user.id, networks=[str(n) for n in nets], found=len(found))
        return {"found": found, "tvs": cast.tvs(c)}

    async def apple_tvs() -> list[dict[str, str]]:
        """Apple TVs Music Assistant knows about (they don't answer Mneme's own search)."""
        try:
            return airplay.from_music_assistant(await ma().players() or [])
        except Exception:
            return []

    @r.post("/api/tvs/add")
    async def tv_add(user: auth.User = Depends(require), ip: str = Body(embed=True)) -> dict[str, Any]:
        owner_only(user)
        try:
            ip = cast.address(ip)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        if not await cast.scan([cast.ipaddress.ip_network(ip)], timeout=3):
            apple = next((t for t in await apple_tvs() if t["ip"] == ip), None)
            if apple is None:
                raise HTTPException(404, "nothing at that address answers as a Chromecast, and Music Assistant "
                                         "doesn't know an Apple TV there: is the TV on?")
            c = conn()
            cast.save_tvs(c, cast.tvs(c) + [apple])
            return {"tv": apple, "tvs": cast.tvs(c)}
        async with httpx.AsyncClient(timeout=4) as client:
            tv = await cast.describe(ip, client)
        if tv is None:
            raise HTTPException(400, "that's a speaker, not a screen: play to it from the speaker menu instead")
        c = conn()
        cast.save_tvs(c, cast.tvs(c) + [tv])
        return {"tv": tv, "tvs": cast.tvs(c)}

    @r.post("/api/tvs/remove")
    async def tv_remove(user: auth.User = Depends(require), ip: str = Body(embed=True)) -> dict[str, Any]:
        owner_only(user)
        c = conn()
        cast.save_tvs(c, [t for t in cast.tvs(c) if t["ip"] != ip])
        airplay.save_key(c, ip, None)
        await get_state().airplay.stop(ip)
        return {"tvs": cast.tvs(c)}

    # ---- Apple TVs: pair once with a PIN the TV shows ----
    def apple_tv(ip: str) -> dict[str, str]:
        tv = cast.known(conn(), ip)
        if not airplay.is_airplay(tv):
            raise HTTPException(404, "unknown Apple TV")
        return tv

    @r.post("/api/tvs/pair")
    async def tv_pair(user: auth.User = Depends(require), ip: str = Body(embed=True)) -> dict[str, Any]:
        owner_only(user)
        tv = apple_tv(ip)
        try:
            await get_state().pairings.begin(tv)
        except Exception as err:
            return {"ok": False, "detail": airplay.describe_error(err)}
        return {"ok": True, "detail": f"{tv['name']} is showing a 4-digit PIN: type it here."}

    @r.post("/api/tvs/pair/finish")
    async def tv_pair_finish(user: auth.User = Depends(require), ip: str = Body(), pin: str = Body()) -> dict[str, Any]:
        owner_only(user)
        tv = apple_tv(ip)
        if not re.fullmatch(r"\d{4}", pin.strip()):
            return {"ok": False, "detail": "The PIN is the 4 digits on the TV."}
        try:
            credentials = await get_state().pairings.finish(ip, pin.strip())
        except Exception as err:
            return {"ok": False, "detail": airplay.describe_error(err)}
        c = conn()
        airplay.save_key(c, ip, credentials)
        auth.audit(c, "tvs.pair", user.id, tv=tv["name"])
        return {"ok": True, "detail": f"Paired with {tv['name']}."}

    @r.get("/airplay/{key}/{tv}/{name}")
    async def airplay_file(key: str, tv: str, name: str):
        """The live picture an Apple TV plays. The display key is in the path: the TV can't send anything else."""
        tv_viewer(key)
        path = get_state().airplay.file(tv, name)
        if path is None:
            raise HTTPException(404)
        kind = "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp2t"
        return FileResponse(path, media_type=kind, headers={"Cache-Control": "no-cache"})

    @r.post("/api/tvs/reset-key")
    async def tv_reset_key(user: auth.User = Depends(require)) -> dict[str, Any]:
        """Cut off every TV link made so far. TVs showing Mneme need casting again."""
        owner_only(user)
        cast.display_key(conn(), reset=True)
        auth.audit(conn(), "tvs.reset_key", user.id)
        return {"ok": True}

    @r.post("/api/cast")
    async def cast_to_tv(request: Request, user: auth.User = Depends(require), ip: str = Body(),
                         player_id: str = Body(), show: str = Body(default="cycle")) -> dict[str, Any]:
        caster(user)
        c = conn()
        tv = cast.known(c, ip)
        if tv is None:
            raise HTTPException(404, "unknown TV: find it on the Setup page first")
        show = show if show in cast.VIEWS else "cycle"
        if show == "universe" and cast.view(c, ip).get("no_universe"):
            show = "cycle"  # this TV's browser couldn't draw it last time
        key = cast.display_key(c)
        if airplay.is_airplay(tv):
            credentials = airplay.key_for(c, ip)
            if not credentials:
                return {"ok": False, "detail": f"Pair {tv['name']} on the Setup page first (once, with a PIN)."}
            page = cast.tv_url("http://127.0.0.1:8770", key, player_id, show) + "&" + urlencode({"tv": ip})
            stream = f"{str(request.base_url).rstrip('/')}/airplay/{key}/{airplay.slug(ip)}/index.m3u8"
            try:
                await get_state().airplay.show(tv, credentials, page, stream)
            except Exception as err:
                log.warning("AirPlay to %s failed: %r", ip, err)
                return {"ok": False, "detail": airplay.describe_error(err)}
        else:
            url = cast.tv_url(str(request.base_url), key, player_id, show)
            try:
                await cast.show(ip, url)
            except Exception as err:
                return {"ok": False, "detail": cast.describe_error(err)}
        cast.set_view(c, ip, player=player_id, show=show)
        auth.audit(c, "tvs.cast", user.id, tv=tv["name"], player=player_id)
        return {"ok": True, "detail": f"Showing on {tv['name']}"}

    @r.post("/api/cast/stop")
    async def cast_stop(user: auth.User = Depends(require), ip: str = Body(embed=True)) -> dict[str, Any]:
        caster(user)
        tv = cast.known(conn(), ip)
        if tv is None:
            raise HTTPException(404, "unknown TV")
        if airplay.is_airplay(tv):
            stopped = await get_state().airplay.stop(ip)
            return {"ok": True, "detail": "Stopped" if stopped else "The TV wasn't showing Mneme"}
        try:
            stopped = await cast.stop(ip)
        except Exception as err:
            return {"ok": False, "detail": cast.describe_error(err)}
        return {"ok": True, "detail": "Stopped" if stopped else "The TV wasn't showing Mneme"}

    @r.get("/ma-image/{proxy_id}")
    async def ma_image(proxy_id: str, size: int = 256):
        if not re.fullmatch(r"[0-9a-f]{16,128}", proxy_id):
            raise HTTPException(404)
        size = 512 if size > 256 else 256  # Music Assistant only serves certain sizes (600 is refused)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{ma_http()}/imageproxy/{proxy_id}", params={"size": size, "fmt": "jpg"})
        except httpx.HTTPError:
            return Response(PLACEHOLDER_ART, media_type="image/svg+xml")
        if resp.status_code != 200:
            return Response(PLACEHOLDER_ART, media_type="image/svg+xml")
        return Response(resp.content, media_type=resp.headers.get("content-type", "image/jpeg"),
                        headers={"Cache-Control": "public, max-age=86400"})

    @r.get("/search", response_class=HTMLResponse)
    async def search_page(request: Request, q: str = "", user: auth.User | None = Depends(viewer)):
        results = explorer.search(conn(), q) if len(q.strip()) >= 2 else None
        return page(request, "search.html", user, q=q, results=results, nav="search")

    @r.get("/icon-{size}.png")
    async def icon(size: int):
        from .icons import ICONS
        if size not in ICONS:
            raise HTTPException(404)
        import base64
        return Response(base64.b64decode(ICONS[size]), media_type="image/png",
                        headers={"Cache-Control": "public, max-age=604800"})

    @r.get("/manifest.webmanifest")
    async def manifest():
        """Lets phones and tablets add Mneme to the home screen as an app with its own icon."""
        return JSONResponse({
            "name": "Mneme", "short_name": "Mneme", "description": "Stories, credits and connections for your music",
            "start_url": "/", "scope": "/", "display": "standalone", "orientation": "any",
            "background_color": "#0B0D17", "theme_color": "#0B0D17",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]},
            media_type="application/manifest+json")

    @r.get("/signin", response_class=HTMLResponse)
    async def signin(request: Request, user: auth.User | None = Depends(viewer)):
        if user:
            return RedirectResponse("/")
        return TEMPLATES.TemplateResponse(request, "signin.html", {"user": None})

    return r
