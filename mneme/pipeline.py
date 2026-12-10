"""Background job handlers: find album -> research -> write notes."""

from __future__ import annotations

import json
import re
import logging
import sqlite3
from typing import Any

from . import artists, auth, backup, facets, thumbs, headshots, historian, ingest, jobs, library, research, songs, stories
from .clients.llm import LLMClient
from .clients.music_assistant import MusicAssistantError
from .clients.musicbrainz import MusicBrainzClient
from .clients.wikipedia import WikidataClient, WikipediaClient
from .testset import TEST_SET

log = logging.getLogger(__name__)


class Pipeline:
    def __init__(self, state: Any) -> None:
        self.state = state
        self.conn: sqlite3.Connection = state.conn
        self.refresh_clients()

    def refresh_clients(self) -> None:
        """(Re)build the public-source clients, e.g. after the MusicBrainz contact changes on the Setup page."""
        s = self.state.settings
        self.mb = MusicBrainzClient(s.musicbrainz_url, s.user_agent, s.musicbrainz_rate_per_sec)
        self.wikidata = WikidataClient(s.user_agent)
        self.wikipedia = WikipediaClient(s.user_agent)

    def register(self, worker: jobs.Worker) -> None:
        worker.register("find_album", self.find_album)
        worker.register("research_album", self.research_album)
        worker.register("write_dossier", self.write_dossier)
        worker.register("faces", self.faces)
        worker.register("sync_library", self.sync_library)
        worker.register("facets", self.facets)
        worker.register("backup", self.backup)
        worker.register("thumbs", self.thumbs)
        worker.register("more_story", self.more_story)
        worker.register("research_artist", self.research_artist)
        worker.register("song_notes", self.song_notes)

    async def find_album(self, p: dict[str, Any]) -> None:
        ma = self.state.ma
        if ma is None:
            raise RuntimeError("Music Assistant not connected yet")
        album_id = p.get("album_id")
        if album_id:
            row = self.conn.execute("SELECT status FROM albums WHERE id = ?", (album_id,)).fetchone()
            if row is None or row["status"] == "researched":
                return  # merged into another album, or researched as part of one
        copies = await ingest.find_album(ma, p["artist"], p["album"], p.get("year"))
        # every copy filed under this album is a version of it, whatever search turned up
        have = {c.get("uri") for c in copies}
        for c in library.copies(self.conn, album_id) if album_id else []:
            if c["ma_uri"] not in have:
                try:
                    item = await ma.send("music/albums/get", item_id=c["ma_uri"].rsplit("/", 1)[1],
                                         provider_instance_id_or_domain=c["ma_uri"].split("://")[0])
                except MusicAssistantError:  # a copy Music Assistant no longer has: skip it
                    continue
                if item:
                    copies.append(item)
                    have.add(c["ma_uri"])
        if not copies:
            auth.audit(self.conn, "testset.not_in_library", None, artist=p["artist"], album=p["album"])
            log.warning("not in library: %s / %s", p["artist"], p["album"])
            library.mark_not_found(self.conn, album_id, "Music Assistant no longer has this album.")
            return
        counts = []
        for c in copies:
            try:
                tracks = await ma.send("music/albums/album_tracks", item_id=str(c["item_id"]),
                                       provider_instance_id_or_domain="library")
            except MusicAssistantError:
                tracks = []
            counts.append(ingest.unique_tracks(tracks or []))  # once per track, not once per source
        want_tracks = max(counts) if counts else None
        title = copies[0].get("name") or p["album"]
        disc = ingest.disc_of(title) or ingest.disc_of(p["album"])
        chosen, method, notes = None, None, []
        for mbid in dict.fromkeys(m for m in (ingest.release_mbid(c) for c in copies) if m):
            brief = await self.mb.release_brief(mbid)
            ok, reason = ingest.identity_ok(brief, title, want_tracks, p["artist"], disc)
            if ok and not ingest.same_year(_rg_year(brief), p.get("year"), p["artist"], p["album"]):
                ok, reason = False, f"another year's album of that name ({_rg_year(brief)})"
            notes.append(f"{mbid}: {reason}")
            if ok:
                chosen, method = mbid, "tags"
                break
        if not chosen:
            chosen, method = await self._search(p, title, want_tracks, disc, notes)
        if not chosen:
            auth.audit(self.conn, "testset.not_identified", None, artist=p["artist"], album=p["album"], notes=notes)
            log.warning("could not identify %s / %s: %s", p["artist"], p["album"], notes)
            library.mark_not_found(self.conn, album_id, "Couldn't find a matching release on MusicBrainz"
                                   + (f" ({notes[-1]})" if notes else "") + ".")
            return
        ignore = library.ignored_sources(self.conn)
        if ignore:  # copies only from left-out sources (e.g. Plex) aren't recorded as versions
            copies = [c for c in copies if library.describe_sources(c, ignore)] or copies
        jobs.enqueue(self.conn, "research_album",
                     {"release_mbid": chosen, "label": p["album"], "category": p.get("category"),
                      "album_id": album_id, "priority": p.get("priority", 0),
                      "identity": {"method": method, "notes": notes, "library_tracks": want_tracks},
                      "copies": [{"uri": c.get("uri") or f"library://album/{c['item_id']}",
                                  "providers": ",".join(sorted({m.get("provider_domain", "")
                                                                for m in c.get("provider_mappings") or []}))}
                                 for c in copies]},
                     # one step ahead of identification, so each album is finished before the next is started
                     dedupe_key=f"research:{chosen}", priority=min(p.get("priority", 0) + 1, jobs.URGENT))

    async def _search(self, p: dict[str, Any], title: str, want_tracks: int | None, disc: int | None,
                      notes: list[str]) -> tuple[str | None, str | None]:
        """Search MusicBrainz in widening circles: the cleaned title with the artist; without the artist (tags
        often say "Various Artists" for one artist's album); "Artist: Title" titles split; singles and EPs too
        when the album is short."""
        clean = ingest.search_title(title)
        artist = p["artist"] or ""
        bare = " ".join(re.sub(r"\(.*?\)|\[.*?\]", " ", clean).split())  # without '(Original Motion Picture Soundtrack)'
        attempts = [(clean, artist, True)]
        if bare and bare != clean:
            attempts.append((bare, artist, True))
        if ":" in clean and artist.lower().startswith("various"):
            who, _, what = clean.partition(":")
            attempts.append((what.strip(), who.strip(), True))
        attempts += [(clean, None, True), (bare or clean, artist, False), (bare or clean, None, False)]
        types = ("album", "single", "ep") if want_tracks and want_tracks <= 7 else ("album",)
        tried = set()
        for t, a, phrase in attempts:
            if (t, a, phrase) in tried or not t:
                continue
            tried.add((t, a, phrase))
            found = await self.mb.search_release_groups(t, a, limit=15, types=types, phrase=phrase)
            for rg in ingest.rank_release_groups(found, t, a or artist):
                if not ingest.same_year(_year(rg.get("first-release-date")), p.get("year"), artist, p["album"]):
                    continue  # Weezer (2008) is not Weezer (1994)
                if a is None and not artist.lower().startswith("various"):
                    credit = " ".join(x.get("name", "") for x in rg.get("artist-credit") or [])
                    if credit and ingest.norm(artist) not in ingest.norm(credit) and ingest.norm(credit) not in ingest.norm(artist):
                        continue  # without the artist in the query, insist the credit still matches
                full = await self.mb.release_group_releases(rg["id"])
                chosen = ingest.pick_release(full, want_tracks, disc)
                if chosen:
                    brief = await self.mb.release_brief(chosen)
                    if ingest.count_fits(brief, want_tracks, disc):
                        notes.append(f"searched MusicBrainz for {t!r}{' by ' + a if a else ''}: release group {rg['id']} "
                                     f"({rg.get('primary-type')}{', disc ' + str(disc) if disc else ''})")
                        return chosen, "search"
        return None, None

    async def research_album(self, p: dict[str, Any]) -> None:
        result = await research.research_album(self.conn, p["release_mbid"], self.mb, self.wikidata, self.wikipedia)
        rg_id = result["entity_id"]
        try:  # the band's history, members' biographies and songs' articles; the story is fine without them
            result["more"] = await stories.research_context(self.conn, rg_id, self.mb, self.wikidata, self.wikipedia)
        except Exception as err:  # noqa: BLE001
            log.warning("more of the story for %s failed: %s", rg_id, err)
        for c in p.get("copies") or []:
            self.conn.execute("INSERT OR REPLACE INTO library_items (entity_id, ma_uri, media_type, path) "
                              "VALUES (?, ?, 'album', ?)", (rg_id, c["uri"], c.get("providers")))
        if p.get("category"):
            self.conn.execute("UPDATE entities SET extra = json_set(extra, '$.test_category', ?) WHERE id = ?",
                              (p["category"], rg_id))
        if p.get("identity"):
            self.conn.execute("UPDATE entities SET extra = json_set(extra, '$.identity', json(?)) WHERE id = ?",
                              (json.dumps(p["identity"]), rg_id))
        self.state.graph_dirty = True
        log.info("researched %s: %s", p.get("label"), result)
        # keyed on the release too, so re-research with a different release rewrites the notes
        library.mark_researched(self.conn)
        # notes inherit the album's place in line and wait for the overnight window,
        # unless the album was asked for now (it's playing, or someone pressed a button)
        urgent = p.get("priority", 0) >= jobs.URGENT or self.conn.execute(
            "SELECT 1 FROM albums WHERE entity_id = ? AND played_at > datetime('now', '-1 day')", (rg_id,)).fetchone()
        jobs.enqueue(self.conn, "write_dossier", {"entity_id": rg_id},
                     dedupe_key=f"dossier:{rg_id}:{p['release_mbid']}",
                     priority=jobs.URGENT if urgent else min(p.get("priority", 0), jobs.URGENT - 1))
        jobs.enqueue(self.conn, "faces", {}, dedupe_key=f"faces:{rg_id}:{p['release_mbid']}", priority=1)
        jobs.enqueue(self.conn, "thumbs", {}, dedupe_key=f"thumbs:{rg_id}:{p['release_mbid']}", priority=1)

    async def more_story(self, p: dict[str, Any]) -> None:
        """Read more about an album already researched, then rewrite its story with it (unless it's approved)."""
        rg_id = p["entity_id"]
        counts = await stories.research_context(self.conn, rg_id, self.mb, self.wikidata, self.wikipedia)
        log.info("more of the story for %s: %s", rg_id, counts)
        approved = self.conn.execute("SELECT 1 FROM dossiers WHERE entity_id = ? AND length = 'full' AND status = 'approved'",
                                     (rg_id,)).fetchone()
        if approved or not (counts["band"] + counts["members"] + counts["songs"]):
            return  # nothing new to say, or you've already approved this one
        prio = p.get("priority", 0)
        jobs.enqueue(self.conn, "write_dossier", {"entity_id": rg_id}, dedupe_key=f"dossier:{rg_id}:more",
                     priority=jobs.URGENT if prio >= jobs.URGENT else min(prio, jobs.URGENT - 1))

    async def song_notes(self, p: dict[str, Any]) -> None:
        """Look up the songs on an album researched before song pages had their articles."""
        counts = await songs.research_album_songs(self.conn, p["entity_id"], self.wikipedia)
        log.info("songs on %s looked up: %s", p["entity_id"], counts)

    async def research_artist(self, p: dict[str, Any]) -> None:
        """Read about an artist (bio, history, members), then queue their story for the overnight window."""
        artist_id = p["entity_id"]
        counts = await artists.research(self.conn, artist_id, self.mb, self.wikidata, self.wikipedia)
        log.info("artist %s researched: %s", artist_id, counts)
        approved = self.conn.execute("SELECT 1 FROM dossiers WHERE entity_id = ? AND length = 'full' AND status = 'approved'",
                                     (artist_id,)).fetchone()
        if approved or not (counts["article"] or counts["members"]):
            return
        jobs.enqueue(self.conn, "write_dossier", {"entity_id": artist_id}, dedupe_key=f"dossier:{artist_id}:artist",
                     priority=artists.STORY_PRIORITY)

    async def faces(self, p: dict[str, Any]) -> None:
        """Photos for the people Mneme now knows: find them on Wikidata, then cache them from Commons."""
        found = await headshots.link_people(self.conn, self.wikidata)
        cached = await headshots.fetch_missing(self.conn, self.wikidata, self.state.settings.data_dir / "faces")
        log.info("faces: %s new photos found, %s cached", found, cached)

    async def thumbs(self, p: dict[str, Any]) -> None:
        log.info("cover thumbnails fetched: %s", await thumbs.prefetch(self.conn, self.state.settings))

    async def backup(self, p: dict[str, Any]) -> None:
        """Tonight's database copy, then book tomorrow's."""
        s = self.state.settings
        try:
            path = backup.run(self.conn, s.data_dir)
            library.set_setting(self.conn, "last_backup", path.name)
            log.info("backup written: %s", path.name)
        finally:
            if not p.get("manual"):
                schedule_backup(self.conn, s.timezone)

    async def facets(self, p: dict[str, Any]) -> None:
        """Labels and places from stored responses, then genres for albums researched before they existed."""
        log.info("facets backfill: %s", facets.backfill(self.conn))
        log.info("personnel backfill: %s", facets.backfill_personnel(self.conn))
        todo = self.conn.execute("SELECT id, mbid FROM entities WHERE kind = 'release_group' AND mbid IS NOT NULL "
                                 "AND json_extract(extra, '$.genres_checked') IS NULL").fetchall()
        for row in todo:
            facets.ingest_genres(self.conn, row["id"], await self.mb.release_group_genres(row["mbid"]))
        self.state.graph_dirty = True
        log.info("genres added for %s albums", len(todo))
        # band members for album artists researched before members were recorded
        artists = self.conn.execute("""
            SELECT DISTINCT a.id, a.mbid FROM relationships r JOIN entities a ON a.id = r.source_id
            WHERE r.type = 'artist_of' AND a.mbid IS NOT NULL AND json_extract(a.extra, '$.members_checked') IS NULL
              AND a.mbid != '89ad4ac3-39f7-470e-963a-56509c546377'""").fetchall()
        n = 0
        for row in artists:
            n += facets.ingest_members(self.conn, row["id"], await self.mb.artist(row["mbid"]))
        roles = await facets.member_roles_from_wikidata(self.conn, self.wikidata)
        self.state.graph_dirty = True
        log.info("band members: %s links for %s artists; %s members' roles filled from Wikidata", n, len(artists), roles)

    async def sync_library(self, p: dict[str, Any]) -> None:
        """Copy Music Assistant's album list, queue research for new albums, and come back in six hours."""
        ma = self.state.ma
        if ma is None:
            raise RuntimeError("Music Assistant not connected yet")
        try:
            result = await library.sync(self.conn, ma)
            log.info("library sync: %s", result)
        finally:
            schedule_sync(self.conn, delay_s=6 * 3600)

    async def write_dossier(self, p: dict[str, Any]) -> None:
        draft = await historian.write_dossier(self.conn, self.state.llm(), p["entity_id"],
                                              self.state.settings.llm_writer_model, feedback=p.get("feedback"))
        log.info("dossier for entity %s: %s %s", p["entity_id"], "ok" if draft.ok else "rejected", draft.problems)


def enqueue_more_stories(conn: sqlite3.Connection) -> int:
    """Albums researched before stories.py existed: read more about each, albums you've played first."""
    rows = conn.execute("""
        SELECT a.entity_id, MAX(a.played_at IS NOT NULL) AS played FROM albums a JOIN entities e ON e.id = a.entity_id
        WHERE a.status = 'researched' AND json_extract(e.extra, '$.context') IS NULL GROUP BY a.entity_id""").fetchall()
    n = 0
    for r in rows:
        prio = 3 if r["played"] else 2
        if jobs.enqueue(conn, "more_story", {"entity_id": r["entity_id"], "priority": prio},
                        dedupe_key=f"more:{r['entity_id']}", priority=prio):
            n += 1
    return n


def schedule_backup(conn: sqlite3.Connection, tz: str) -> None:
    """One nightly backup booked at a time."""
    conn.execute("DELETE FROM jobs WHERE kind = 'backup' AND status = 'queued' AND json_extract(payload, '$.manual') IS NULL")
    jobs.enqueue(conn, "backup", {}, delay_s=backup.seconds_until_next(tz), priority=95)


def schedule_sync(conn: sqlite3.Connection, delay_s: int = 0, priority: int = 90) -> None:
    """One pending library sync at a time; a manual one replaces the scheduled one."""
    conn.execute("DELETE FROM jobs WHERE kind = 'sync_library' AND status = 'queued'")
    jobs.enqueue(conn, "sync_library", {}, delay_s=delay_s, priority=priority)


def enqueue_test_set(conn: sqlite3.Connection) -> int:
    n = 0
    for artist, album, category in TEST_SET:
        if jobs.enqueue(conn, "find_album", {"artist": artist, "album": album, "category": category},
                        dedupe_key=f"find:{artist}/{album}"):
            n += 1
    return n


def report(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("""
        SELECT e.id, e.name, e.year, json_extract(e.extra, '$.test_category') AS category,
          json_extract(e.extra, '$.identity.method') AS identity,
          (SELECT COUNT(*) FROM claims c WHERE c.entity_id = e.id) AS evidence,
          (SELECT COUNT(*) FROM claims c JOIN sources s ON s.id = c.source_id
             WHERE c.entity_id = e.id AND s.kind = 'wikipedia') AS wiki_chunks,
          (SELECT COUNT(*) FROM relationships r WHERE r.target_id = e.id OR r.target_id IN
             (SELECT source_id FROM relationships WHERE target_id = e.id AND type = 'track_on')) AS links,
          (SELECT status FROM dossiers d WHERE d.entity_id = e.id AND length = 'full') AS dossier,
          (SELECT LENGTH(body) - LENGTH(REPLACE(body, ' ', '')) FROM dossiers d
             WHERE d.entity_id = e.id AND length = 'full') AS words
        FROM entities e WHERE e.kind = 'release_group' ORDER BY e.id""").fetchall()
    return [dict(r) for r in rows]


def _year(date: str | None) -> int | None:
    return int(date[:4]) if date and date[:4].isdigit() else None


def _rg_year(release: dict[str, Any]) -> int | None:
    return _year((release.get("release-group") or {}).get("first-release-date") or release.get("date"))
