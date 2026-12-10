from importlib import resources
from fastapi.testclient import TestClient

from mneme.config import Settings
from mneme.main import create_app


def test_health_without_music_assistant(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, ma_token="", workers_enabled=False))
    with TestClient(app) as client:
        body = client.get("/health").json()
        assert body["status"] == "ok"
        assert body["schema"] == max(int(f.name.split("_")[0]) for f in resources.files("mneme.migrations").iterdir() if f.name.endswith(".sql"))
        assert body["music_assistant"] == "not configured"
        assert client.get("/metrics").status_code == 200
        assert client.get("/api/graph/999").status_code == 404
