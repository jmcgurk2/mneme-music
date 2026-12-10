# Mneme

**The story of every album you own.** A self-hosted music explorer that sits beside the player you already use: a sourced story for each album, the people on the record and how they connect, song and artist pages, a relationship map, a 3D universe of your library, mixes that explain themselves, and views made for a TV.

More at [labs.verboten.ai/mneme](https://labs.verboten.ai/mneme/).

## What it does

- **Album stories with sources.** Each album gets a short history written by a local language model from MusicBrainz, Wikipedia and Wikidata. Every claim carries a numbered citation, and a fact check holds back drafts whose numbers or track credits aren't in the evidence they cite.
- **Credits.** Performers, writers, producers, engineers, studios and artwork, per album and per track.
- **People, songs, labels, studios and eras**, each with its own page.
- **The map.** The people around any album or person, coloured by role, with a path finder between any two.
- **The Universe.** Your whole library as a 3D network you can fly through, or leave touring on its own.
- **Recommendations and mixes** that say why: the same rhythm section, the same producer, the same studio.
- **Now playing and TVs.** Follows what's playing and can show the story, lyrics, map or the Universe on a Chromecast or Apple TV.

## Requirements

- Docker.
- [Music Assistant](https://www.music-assistant.io) 2.x, for your library, now playing and playback. (Players are reached through small adapters; Music Assistant is the one built so far. A Subsonic/OpenSubsonic adapter, for Navidrome and others, is next.)
- An OpenAI-compatible model endpoint, such as [Ollama](https://ollama.com) or [LiteLLM](https://www.litellm.ai) in front of local models. Writing uses a mid-size model (qwen3 works well); extraction a smaller one; plus an embedding model. Nothing needs a cloud account.

## Run

```
cp .env.example .env                    # set MNEME_MA_URL, MNEME_MA_TOKEN, MNEME_LLM_URL, MNEME_LLM_KEY
mkdir -p data && chown 1000:1000 data   # the container runs as uid 1000
docker compose up -d --build
curl http://localhost:8770/health
docker exec mneme python -m mneme.main bootstrap "Your name"   # prints your one-time owner link
```

Then open the link, and Mneme starts reading your library. Research is polite (MusicBrainz at one request a second) and cached, so a large library takes a while the first time.

Plain HTTP by default, like Jellyfin or Navidrome. For HTTPS, see [`docs/https.md`](docs/https.md): your own reverse proxy, or the optional built-in local certificate authority.

## How it's built

One container holds the app, its background workers and a single SQLite file, which stores the facts, the relationship graph, full-text search (FTS5) and vectors (sqlite-vec). The only calls out are to your player, your model endpoint, and MusicBrainz, Wikipedia and Wikidata.

- `mneme/db.py`: SQLite connection, WAL and migrations (`mneme/migrations/*.sql`)
- `mneme/jobs.py`: persistent job queue and its worker
- `mneme/graph.py`: in-memory relationship graph: neighbourhoods for the map, shortest paths
- `mneme/historian.py`, `mneme/stories.py`: evidence gathering, story writing and the fact check
- `mneme/clients/`: Music Assistant (WebSocket), MusicBrainz, Wikipedia and Wikidata, the model endpoint
- `mneme/main.py`, `mneme/web.py`: the FastAPI app and its pages

## Develop

```
uv run --group dev pytest
uv run python -m mneme.main
```

## Credits

- Facts from [MusicBrainz](https://musicbrainz.org) (CC0), [Wikipedia](https://www.wikipedia.org) (CC BY-SA) and [Wikidata](https://www.wikidata.org) (CC0); photos from [Wikimedia Commons](https://commons.wikimedia.org), credited where shown; lyrics from [LRCLIB](https://lrclib.net). Mneme fetches these when it runs; none of their data is in this repository.
- The Universe is drawn with [three.js](https://threejs.org) and [3d-force-graph](https://github.com/vasturiano/3d-force-graph) (both MIT; see `mneme/static/vendor/LICENSES.txt`).
- Mneme is named for one of the three original Muses, the Muse of memory.

## Licence

MIT, © 2026 Verboten Labs. See [LICENSE](LICENSE).
