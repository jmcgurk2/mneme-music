import pytest
from fastapi.testclient import TestClient

from mneme import auth, db
from mneme.config import Settings
from mneme.main import create_app


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "a.sqlite")
    db.migrate(c)
    yield c
    c.close()


def test_invite_is_one_time_and_device_link_reuses_person(conn):
    token = auth.bootstrap_owner(conn, "Alex")
    session, alex = auth.redeem(conn, token)
    assert alex.is_owner and auth.user_for_session(conn, session) == alex
    with pytest.raises(auth.AuthError):
        auth.redeem(conn, token)
    assert auth.bootstrap_owner(conn, "Someone else") is None

    link = auth.make_invite(conn, "Alex", role="owner", created_by=alex.id, for_user=alex.id)
    _, same = auth.redeem(conn, link)
    assert same.id == alex.id
    assert conn.execute("SELECT COUNT(*) FROM users WHERE role = 'owner'").fetchone()[0] == 1


def test_guest_keeps_no_history_or_preferences(conn):
    token = auth.guest_session(conn)
    guest = auth.user_for_session(conn, token)
    assert guest.is_guest
    auth.record_play(conn, guest, "library://track/1", "living")
    assert conn.execute("SELECT COUNT(*) FROM play_history").fetchone()[0] == 0
    with pytest.raises(auth.AuthError):
        auth.set_preference(conn, guest, 1, "like")


def test_each_person_has_own_history(conn):
    _, alex = auth.redeem(conn, auth.bootstrap_owner(conn, "Alex"))
    _, other = auth.redeem(conn, auth.make_invite(conn, "Family member", created_by=alex.id))
    auth.record_play(conn, alex, "library://track/1", "office")
    auth.record_play(conn, other, "library://track/2", "kitchen")
    auth.record_play(conn, None, "library://track/3", "living")  # started in the MA app
    rows = conn.execute("SELECT user_id, ma_uri FROM play_history ORDER BY id").fetchall()
    assert [(r[0], r[1]) for r in rows] == [(alex.id, "library://track/1"), (other.id, "library://track/2"),
                                           (None, "library://track/3")]


def test_signout_ends_session(conn):
    session, _ = auth.redeem(conn, auth.bootstrap_owner(conn, "Alex"))
    auth.sign_out(conn, session)
    assert auth.user_for_session(conn, session) is None


def test_api_flow(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        assert client.get("/api/me").status_code == 401
        conn = app.state.maestro.conn
        token = auth.bootstrap_owner(conn, "Alex")
        assert client.post("/api/auth/redeem", json={"token": token}).json()["role"] == "owner"
        assert client.get("/api/me").json()["name"] == "Alex"
        path = client.post("/api/people/invite", json={"name": "Family member"}).json()["path"]
        assert path.startswith("/join/")
        assert [p["role"] for p in client.get("/api/people").json()] == ["guest", "owner"]

    with TestClient(app) as guest:
        assert guest.post("/api/auth/guest").json()["role"] == "guest"
        assert guest.get("/api/people").status_code == 403
        assert guest.post("/api/people/2/device-link").status_code == 403


def test_join_page_and_index(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        token = auth.bootstrap_owner(app.state.maestro.conn, "Alex")
        page = client.get(f"/join/{token}").text
        assert '"' + token + '"' in page and "/api/auth/redeem" in page
        first = client.get("/")
        assert first.status_code == 401 and "Who's listening?" in first.text
        client.post("/api/auth/redeem", json={"token": token})
        assert "Albums with stories" in client.get("/").text and "Alex" in client.get("/").text
        assert "<script>" not in client.get("/join/%3Cscript%3E").text.split("const token")[1][:40]


def test_cookie_secure_follows_the_request(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app) as client:
        plain = client.post("/api/auth/guest")
        assert "secure" not in plain.headers["set-cookie"].lower()
        proxied = client.post("/api/auth/guest", headers={"X-Forwarded-Proto": "https"})
        assert "secure" in proxied.headers["set-cookie"].lower()


def test_account_menu_device_link_and_invite(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, workers_enabled=False))
    with TestClient(app, base_url="http://192.168.1.10") as client:
        conn = app.state.maestro.conn
        client.post("/api/auth/redeem", json={"token": auth.bootstrap_owner(conn, "Alex")})
        me = client.get("/api/me").json()["id"]
        page = client.get("/").text
        assert 'id="acct-menu"' in page and "Add a device" in page and "Invite someone" in page and "/static/account.js" in page
        res = client.post(f"/api/people/{me}/device-link").json()
        assert res["url"].startswith("http://192.168.1.10/join/") and res["qr"].startswith("<svg") and res["expires_days"] == "7"
        # the link signs a second device in as the same person
        phone = TestClient(app, base_url="http://192.168.1.10")  # no `with`: shares the running app
        assert phone.post("/api/auth/redeem", json={"token": res["path"].split("/")[-1]}).json()["id"] == me
        assert client.post("/api/people/999/device-link").status_code == 404
        assert client.post("/api/people/invite", json={"name": "   "}).status_code == 400
        sam = client.post("/api/people/invite", json={"name": "Sam"}).json()
        assert sam["url"].startswith("http://192.168.1.10/join/") and "<svg" in sam["qr"]

    with TestClient(app) as guest:
        guest.post("/api/auth/guest")
        page = guest.get("/").text
        assert "Leave guest mode" in page and "Add a device" not in page and 'id="linkdlg"' not in page
        assert 'id="vol-list"' in page and 'id="rooms-list"' not in page  # guests: volume yes, regrouping no
