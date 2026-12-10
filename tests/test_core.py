from importlib import resources
import asyncio
import json
import time

import pytest
import websockets

from mneme import db, jobs
from mneme.clients.http import RateLimiter
from mneme.clients.music_assistant import MusicAssistantClient, MusicAssistantError
from mneme.clients.musicbrainz import credits_from_release
from mneme.clients.wikipedia import split_sections
from mneme.graph import Graph


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    db.migrate(c)
    yield c
    c.close()


def test_migrate_is_idempotent(conn):
    assert db.migrate(conn) == max(int(f.name.split("_")[0]) for f in resources.files("mneme.migrations").iterdir() if f.name.endswith(".sql"))
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"entities", "relationships", "claims", "dossiers", "jobs", "search_text"} <= tables


def test_vector_table_when_available(conn):
    if db.has_vec(conn):
        vec = json.dumps([0.0] * db.EMBED_DIM)
        conn.execute("INSERT INTO search_vec (embedding, entity_id, chunk) VALUES (?, 1, 'x')", (vec,))
        row = conn.execute(
            "SELECT entity_id FROM search_vec WHERE embedding MATCH ? AND k = 1", (vec,)
        ).fetchone()
        assert row[0] == 1


def _entity(conn, kind, name):
    return conn.execute("INSERT INTO entities (kind, name) VALUES (?, ?)", (kind, name)).lastrowid


def test_graph_path_and_neighbourhood(conn):
    gilmour = _entity(conn, "person", "David Gilmour")
    hq = _entity(conn, "release_group", "HQ")
    harper = _entity(conn, "person", "Roy Harper")
    lz3 = _entity(conn, "release_group", "Led Zeppelin III")
    wywh = _entity(conn, "release_group", "Wish You Were Here")
    rel = "INSERT INTO relationships (source_id, type, target_id, role) VALUES (?, ?, ?, ?)"
    conn.execute(rel, (gilmour, "performer", hq, "guitar"))
    conn.execute(rel, (harper, "artist_of", hq, None))
    conn.execute(rel, (lz3, "tribute_to", harper, None))
    conn.execute(rel, (harper, "performer", wywh, "lead vocals"))
    g = Graph.load(conn)
    path = g.shortest_path(gilmour, lz3)
    assert [s["to_name"] for s in path] == ["HQ", "Roy Harper", "Led Zeppelin III"]
    hood = g.neighbourhood(harper, depth=1)
    assert {n["name"] for n in hood["nodes"]} == {"Roy Harper", "HQ", "Led Zeppelin III", "Wish You Were Here"}
    assert g.shortest_path(gilmour, _entity(conn, "person", "Nobody")) is None


async def test_job_queue_retries_then_succeeds(conn):
    calls = []

    async def flaky(payload):
        calls.append(payload)
        if len(calls) == 1:
            raise RuntimeError("boom")

    w = jobs.Worker(conn)
    w.register("research", flaky)
    assert jobs.enqueue(conn, "research", {"mbid": "x"}, dedupe_key="r:x")
    assert jobs.enqueue(conn, "research", {"mbid": "x"}, dedupe_key="r:x") is None
    assert await w.run_once()
    conn.execute("UPDATE jobs SET run_after = datetime('now')")  # skip the backoff
    assert await w.run_once()
    assert jobs.counts(conn) == {"done": 1}
    assert len(calls) == 2


async def test_rate_limiter_spaces_calls():
    rl = RateLimiter(20.0)
    start = time.monotonic()
    for _ in range(4):
        await rl.wait()
    assert time.monotonic() - start >= 0.14


def test_credits_from_release():
    release = {
        "id": "r1", "title": "Wish You Were Here",
        "relations": [{"type": "engineer", "artist": {"id": "p1", "name": "Brian Humphries"}}],
        "media": [{"tracks": [{"recording": {"id": "rec3", "title": "Have a Cigar", "relations": [
            {"type": "vocal", "attributes": ["lead vocals"], "artist": {"id": "p2", "name": "Roy Harper"}},
        ]}}]}],
    }
    rows = credits_from_release(release)
    assert {(r["person_name"], r["type"], r["scope"]) for r in rows} == {
        ("Brian Humphries", "engineer", "release"), ("Roy Harper", "vocal", "recording")}
    assert rows[1]["role"] == "lead vocals"


def test_split_sections():
    text = "Lead text.\n\n== Background ==\nWhy.\n\n=== Recording ===\nHow."
    assert split_sections(text) == [
        {"heading": "Lead", "text": "Lead text."},
        {"heading": "Background", "text": "Why."},
        {"heading": "Recording", "text": "How."},
    ]


async def test_music_assistant_protocol():
    """Fake server: server_info first, auth, partial results joined, errors raised, events delivered."""
    async def handler(ws):
        await ws.send(json.dumps({"server_version": "2.10.13", "schema_version": 65}))
        async for raw in ws:
            msg = json.loads(raw)
            mid = msg["message_id"]
            if msg["command"] == "auth":
                assert msg["args"]["token"] == "secret"
                await ws.send(json.dumps({"message_id": mid, "result": {"authenticated": True}}))
                await ws.send(json.dumps({"event": "player_updated", "object_id": "living", "data": {}}))
            elif msg["command"] == "music/albums/library_items":
                await ws.send(json.dumps({"message_id": mid, "result": [1, 2], "partial": True}))
                await ws.send(json.dumps({"message_id": mid, "result": [3]}))
            else:
                await ws.send(json.dumps({"message_id": mid, "error_code": 5, "details": "nope"}))

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        events = []

        async def on_event(e):
            events.append(e["event"])

        client = MusicAssistantClient(f"ws://127.0.0.1:{port}", "secret", timeout=5)
        client.on_event(on_event)
        info = await client.connect()
        assert info["server_version"] == "2.10.13"
        assert await client.library_albums() == [1, 2, 3]
        with pytest.raises(MusicAssistantError):
            await client.send("players/bogus")
        await asyncio.sleep(0.05)
        assert events == ["player_updated"]
        await client.close()


async def test_llm_client_never_allows_fallbacks():
    import httpx

    from mneme.clients.llm import LLMClient

    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = LLMClient("http://llm/v1", "k", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await client.chat("qwen3", [{"role": "user", "content": "hi"}]) == "ok"
    assert await client.embed("nomic-embed-text", ["x"]) == [[0.1]]
    assert all(body["disable_fallbacks"] is True for body in seen)


def test_links_without_a_role_are_stored_once(conn):
    from mneme import research
    a = conn.execute("INSERT INTO entities (kind, name) VALUES ('artist', 'A')").lastrowid
    b = conn.execute("INSERT INTO entities (kind, name) VALUES ('release_group', 'B')").lastrowid
    for _ in range(3):
        research.add_rel(conn, a, "artist_of", b, None, None)
    assert conn.execute("SELECT COUNT(*) FROM relationships").fetchone()[0] == 1
