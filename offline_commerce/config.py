from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT = Path(__file__).parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(ROOT / "production.env", ROOT / ".env"), extra="ignore"
    )

    # Where this service is reachable. Claude connects to {public_url}/mcp.
    public_url: str = "http://127.0.0.1:8000"
    supabase_url: str
    # Safe to expose: row level security decides what it can read.
    supabase_publishable_key: str


settings = Settings()
