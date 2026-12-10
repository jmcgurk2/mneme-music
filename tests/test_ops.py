from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from mneme import auth, backup, explorer, review
from mneme.config import Settings
from mneme.main import create_app
from test_explorer import seed


def test_backup_runs_and_rotates(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app):
        conn = app.state.maestro.conn
        seed(conn)
        first = backup.run(conn, tmp_path, datetime(2026, 11, 1, 3, 30))  # a Sunday
        assert first.exists() and first.stat().st_size > 0
        for day in range(2, 30):
            backup.run(conn, tmp_path, datetime(2026, 11, day, 3, 30))
        names = [b["when"] for b in backup.listing(tmp_path)]
        days = sorted({n[:8] for n in names})
        sundays = [d for d in days if datetime.strptime(d, "%Y%m%d").weekday() == 6]
        assert len(days) <= 11 and days[-7:] == [f"202611{d:02d}" for d in range(23, 30)] and len(sundays) >= 3
    tz = "America/Denver"
    at = datetime(2026, 11, 28, 1, 0, tzinfo=ZoneInfo(tz))
    assert backup.seconds_until_next(tz, at) == int(2.5 * 3600)


def test_review_approve_flag_and_rewrite(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        state = app.state.maestro
        conn = state.conn
        rg = seed(conn)
        client.post("/api/auth/redeem", json={"token": auth.bootstrap_owner(conn, "Alex")})
        page = client.get("/review").text
        assert "Review stories" in page and "Wish You Were Here" in page and 'data-verdict="approve"' in page
        assert client.post(f"/api/review/{rg}", json={"verdict": "flag", "note": "x"}).status_code == 400  # needs a note
        assert client.post(f"/api/review/{rg}", json={"verdict": "approve"}).json() == {"status": "approved"}
        assert "Wish You Were Here" in client.get("/?show=stories").text  # approved stories still count as stories
        assert "AI-written" in client.get(f"/album/{rg}").text
        r = client.post(f"/api/review/{rg}", json={"verdict": "flag", "note": "The sax player is Dick Parry, not Roy Harper", "now": True}).json()
        assert r == {"status": "rewriting"}
        job = conn.execute("SELECT payload, priority FROM jobs WHERE kind = 'write_dossier'").fetchone()
        assert "Dick Parry" in job["payload"] and job["priority"] == 100
        assert review.listing(conn, "flagged")["total"] == 1
        assert client.post("/api/review/999999", json={"verdict": "approve"}).status_code == 404
        assert client.post("/api/backup").json() == {"ok": True}
        assert "Back up now" in client.get("/settings").text
        harper = conn.execute("SELECT id FROM entities WHERE name = 'Roy Harper'").fetchone()[0]
        h = explorer.heyday(conn, explorer.person(conn, harper))
        assert h["first"] == 1975 and h["busiest"] == 1970
        assert "Heyday" in client.get(f"/person/{harper}").text
    with TestClient(app) as guest:
        guest.post("/api/auth/guest")
        assert guest.get("/review").status_code == 403
        assert guest.post(f"/api/review/{rg}", json={"verdict": "approve"}).status_code == 403
