"""Settings, read from environment variables (prefix MNEME_)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MNEME_", env_file=".env", extra="ignore")

    data_dir: Path = Path("/data")
    music_dir: Path = Path("/music")  # read-only library mount, optional

    # Music Assistant (the player). Tokens come from .env, never from git.
    ma_url: str = "ws://localhost:8095/ws"
    ma_token: str = ""

    # LiteLLM (models and embeddings)
    llm_url: str = "http://localhost:4000/v1"
    llm_key: str = ""
    llm_writer_model: str = "qwen3"
    llm_extract_model: str = "qwen2.5"
    llm_embed_model: str = "nomic-embed-text"

    # Public sources. MusicBrainz asks clients to identify themselves.
    user_agent: str = "Mneme/0.1 (personal non-commercial music library)"
    musicbrainz_url: str = "https://musicbrainz.org/ws/2"
    musicbrainz_rate_per_sec: float = 1.0

    # Session cookies: "auto" marks them HTTPS-only when the request came over HTTPS
    # (directly or via a proxy's X-Forwarded-Proto); "always" or "never" to force.
    cookie_secure: str = "auto"

    # Background work
    workers_enabled: bool = True
    max_concurrent_llm_jobs: int = 1
    timezone: str = "America/Denver"  # for the overnight notes window

    @property
    def db_path(self) -> Path:
        new, old = self.data_dir / "mneme.sqlite", self.data_dir / "maestro.sqlite"
        if old.exists() and not new.exists():  # the database from before the Mneme rename
            for suffix in ("", "-wal", "-shm"):
                if Path(f"{old}{suffix}").exists():
                    Path(f"{old}{suffix}").rename(f"{new}{suffix}")
        return new


@lru_cache
def get_settings() -> Settings:
    return Settings()
