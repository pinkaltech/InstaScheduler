import os
from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv

load_dotenv()


def _clean_env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip().strip('"').strip("'")


def is_local_url(url: str) -> bool:
    """Return True when a URL points to localhost or loopback."""
    if not url:
        return True
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in {"", "localhost", "127.0.0.1", "0.0.0.0", "::1"}


class Settings:
    BASE_DIR: Path = Path(__file__).resolve().parent.parent
    DATA_DIR: Path = Path(_clean_env("DATA_DIR") or str(BASE_DIR / "data")).expanduser()
    PUBLIC_BASE_URL: str = (
        _clean_env("PUBLIC_BASE_URL")
        or _clean_env("RENDER_EXTERNAL_URL")
        or _clean_env("INSTAGRAM_REDIRECT_URI")
        or "http://127.0.0.1:8000"
    ).rstrip("/")

    DATABASE_URL: str = _clean_env("DATABASE_URL") or _clean_env("SUPABASE_DB_URL")
    SUPABASE_URL: str = _clean_env("SUPABASE_URL").rstrip("/")
    SUPABASE_ANON_KEY: str = _clean_env("SUPABASE_ANON_KEY")
    SUPABASE_SERVICE_ROLE_KEY: str = _clean_env("SUPABASE_SERVICE_ROLE_KEY")
    SUPABASE_STORAGE_BUCKET: str = _clean_env("SUPABASE_STORAGE_BUCKET", "reels") or "reels"

    IG_USER_ID: str = _clean_env("IG_USER_ID")
    IG_ACCESS_TOKEN: str = _clean_env("IG_ACCESS_TOKEN") or _clean_env("INSTAGRAM_ACCESS_TOKEN")
    IG_API_VERSION: str = _clean_env("IG_API_VERSION", "v26.0") or "v26.0"

    TAVILY_API_KEY: str = _clean_env("TAVILY_API_KEY")
    LLM_API_KEY: str = _clean_env("LLM_API_KEY")
    LLM_BASE_URL: str = _clean_env("LLM_BASE_URL", "https://api.groq.com/openai/v1")
    LLM_MODEL: str = _clean_env("LLM_MODEL", "llama-3.1-8b-instant")

    WHISPER_MODEL: str = _clean_env("WHISPER_MODEL", "base")
    WHISPER_LANGUAGE: str | None = _clean_env("WHISPER_LANGUAGE") or None

    POLLINATIONS_ENABLED: bool = _clean_env("POLLINATIONS_ENABLED", "false").lower() == "true"

    UPLOAD_DIR: Path = DATA_DIR / "uploads"
    PROCESSED_DIR: Path = DATA_DIR / "processed"
    THUMBNAIL_DIR: Path = DATA_DIR / "thumbnails"

    def __init__(self):
        self.ensure_dirs()

    def ensure_dirs(self):
        for d in (self.UPLOAD_DIR, self.PROCESSED_DIR, self.THUMBNAIL_DIR):
            d.mkdir(parents=True, exist_ok=True)


settings = Settings()