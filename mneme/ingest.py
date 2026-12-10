"""Find library albums in Music Assistant and link them to Mneme's entities."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any

from .clients.music_assistant import MusicAssistantClient, MusicAssistantError


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)  # drop "(Remastered)", "[RM 1999]"
    s = re.sub(r"^the\s+", "", s.strip())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _artist_names(item: dict[str, Any]) -> list[str]:
    return [a.get("name", "") for a in item.get("artists") or []]


def _matches(item: dict[str, Any], artist: str, album: str) -> bool:
    """A library album that is this album: the same title (editions and remaster tags aside, never a longer
    title like "Led Zeppelin II" for "Led Zeppelin") by the same artist (a compilation only matches a compilation)."""
    from .library import album_key, artist_key
    if norm(item.get("name", "")) != norm(album) and album_key(item.get("name")) != album_key(album):
        return False
    names = [n for n in _artist_names(item) if n]
    want = artist_key(artist)
    if want in ("various", ""):
        return not names or any(artist_key(n) == "various" for n in names)
    keys = {artist_key(n) for n in names}
    flipped = artist_key(" ".join(reversed(artist.split(", ")))) if ", " in artist else want
    return any(k and (k in (want, flipped) or len(k) > 3 and (want in k or k in want)) for k in keys)


def release_mbid(album: dict[str, Any]) -> str | None:
    for key, value in album.get("external_ids") or []:
        if key == "musicbrainz_albumid":
            return value
    return None


def same_year(item_year: int | None, year: int | None, artist: str, album: str) -> bool:
    """For a self-titled album, copies from another year are another album of the same name."""
    from .library import self_titled
    return not (year and item_year and abs(item_year - year) > 1 and self_titled(album, artist))


async def find_album(ma: MusicAssistantClient, artist: str, album: str, year: int | None = None) -> list[dict[str, Any]]:
    """All library copies of an album (e.g. the MP3 and FLAC ones), full records."""
    query = re.sub(r"[^\w\s']", " ", album).strip()
    hits = await ma.send("music/albums/library_items", search=query, limit=25)
    found = []
    for h in hits or []:
        if _matches(h, artist, album) and same_year(h.get("year"), year, artist, album):
            try:
                full = await ma.send("music/albums/get", item_id=str(h["item_id"]),
                                     provider_instance_id_or_domain="library")
            except MusicAssistantError:  # listed by search but gone from the library
                continue
            if full:
                found.append(full)
    return found


def track_total(release: dict[str, Any]) -> int:
    return sum(m.get("track-count") or len(m.get("tracks") or []) for m in release.get("media") or [])


DISC_RE = re.compile(r"[,\s]*[(\[]?\s*\b(?:cd|disc|disk)\s*0*(\d+)\s*[)\]]?", re.I)
EDITION_RE = re.compile(r"\s*[-:–]\s*(?:\d{4}\s+)?(?:remaster(?:ed)?|deluxe|special|expanded|anniversary|legacy|"
                        r"collector'?s)(?:\s+(?:edition|version))?\s*$|\s*\b(?:special|deluxe|expanded)\s+edition\b", re.I)


def disc_of(title: str) -> int | None:
    """'BBC Sessions (CD 2)' -> 2: this library album is one disc of a set."""
    m = DISC_RE.search(title or "")
    return int(m.group(1)) if m else None


def search_title(title: str) -> str:
    """The title to search MusicBrainz with: no disc markers, catalogue numbers, single/edit tags or edition words."""
    t = DISC_RE.sub(" ", title or "")
    t = re.sub(r"\[[^\]]*\]", " ", t)                                     # [SHM-CD WPCR-13138]
    t = re.sub(r"\((?:[^)]*\b(?:edit|version|remaster(?:ed)?|bonus|mono|stereo)\b[^)]*)\)", " ", t, flags=re.I)
    t = EDITION_RE.sub(" ", t)
    t = re.sub(r"\s+(?:cds|ep)\s*$", " ", t, flags=re.I)                  # 'Learning To Fly CDS'
    t = re.sub(r"\s+(?:(?:radio|single|album)\s+)?(?:edit|version)(?:\s+version)?\s*$", " ", t, flags=re.I)  # '… Edit Version'
    return " ".join(t.replace(" ,", ",").split()).strip(" ,-:") or (title or "")


def unique_tracks(tracks: list[dict[str, Any]]) -> int:
    """Tracks on an album counted once, though Music Assistant lists one per source (Files + Spotify)."""
    return len({((t.get("disc_number") or 1), t.get("track_number"), norm(t.get("name", ""))) for t in tracks or []})


def _title_key(title: str) -> str:
    """Comparable form: 'Vol.'/'Volume', '&'/'and' alike; a title that is all brackets ('[Led Zeppelin IV]') keeps its words."""
    t = search_title(title).replace("&", " and ")
    k = norm(t) or norm((title or "").replace("&", " and ").strip("[]() "))
    k = re.sub(r"\bvol(ume)?\b\.?", "volume", k)
    return re.sub(r"\s+", " ", k).strip()


def titles_match(mb_title: str, lib_title: str, artist: str = "") -> bool:
    a, b = _title_key(mb_title), _title_key(lib_title)
    if not a or not b:
        return False
    if a == b or a.startswith(b) or b.startswith(a):
        return True
    # 'IV' in the library is 'Led Zeppelin IV' on MusicBrainz: the rest is the artist's name
    art = norm(artist)
    for long, short in ((a, b), (b, a)):
        if long.endswith(" " + short) and art and norm(long[: -len(short)]).strip() in (art, art.replace("the ", "")):
            return True
    return False


def medium_counts(release: dict[str, Any]) -> list[int]:
    return [m.get("track-count") or len(m.get("tracks") or []) for m in release.get("media") or []]


def count_fits(release: dict[str, Any], want: int | None, disc: int | None = None) -> bool:
    """Does the library's track count fit the release: the whole of it, or one disc when the library has a disc?"""
    n = track_total(release)
    if not want or not n:
        return True
    if n * 0.6 <= want <= n * 1.8 + 2:
        return True
    media = medium_counts(release)
    if disc and len(media) >= disc and abs(media[disc - 1] - want) <= max(2, media[disc - 1] // 5):
        return True
    return any(abs(m - want) <= max(1, m // 6) for m in media) if len(media) > 1 else False


def identity_ok(release: dict[str, Any], want_title: str, want_tracks: int | None, artist: str = "",
                disc: int | None = None) -> tuple[bool, str]:
    """Does a MusicBrainz release plausibly match the library album? Returns (ok, reason)."""
    rg = release.get("release-group") or {}
    if not titles_match(release.get("title", ""), want_title, artist):
        return False, f"title differs ({release.get('title')!r})"
    n = track_total(release)
    if rg.get("primary-type") in ("Single", "EP") and want_tracks and want_tracks > n + 1:
        return False, f"MusicBrainz says {rg.get('primary-type').lower()} ({n} tracks), library has {want_tracks}"
    if not count_fits(release, want_tracks, disc):
        return False, f"{n} tracks on MusicBrainz, {want_tracks} in library"
    return True, "tags checked"


def pick_release(rg: dict[str, Any], want_tracks: int | None, disc: int | None = None) -> str | None:
    """From a release group, the release closest in track count, earliest first. Official releases first;
    bootlegs and promos only when there's nothing official (many live recordings are only that)."""
    all_rels = rg.get("releases") or []
    rels = [r for r in all_rels if (r.get("status") or "Official") == "Official"] or \
           [r for r in all_rels if r.get("status") in ("Bootleg", "Promotion", None)]
    if not rels:
        return None

    def gap(r):
        n = track_total(r)
        if not want_tracks or not n:
            return 0
        media = medium_counts(r)
        best = abs(n - want_tracks)
        if disc and len(media) >= disc:
            best = min(best, abs(media[disc - 1] - want_tracks))
        return best

    def key(r):
        n = track_total(r)
        # releases with no track list in MusicBrainz go last: they carry no credits
        return (n == 0, gap(r), r.get("date") or "9999")
    return sorted(rels, key=key)[0]["id"]


def rank_release_groups(groups: list[dict[str, Any]], title: str, artist: str = "") -> list[dict[str, Any]]:
    """Search hits worth trying: good score, same title; exact titles first, then the original (earliest)."""
    want = _title_key(title)
    keep = [g for g in groups if int(g.get("score", 0)) >= 70 and titles_match(g.get("title", ""), title, artist)]
    return sorted(keep, key=lambda g: (_title_key(g.get("title", "")) != want, g.get("first-release-date") or "9999"))
