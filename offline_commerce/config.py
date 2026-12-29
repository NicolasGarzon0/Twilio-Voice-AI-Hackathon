from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).parent.parent
US_NUMBER = r"^\+1[2-9]\d{9}$"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(ROOT / "production.env", ROOT / ".env"), extra="ignore", env_ignore_empty=True
    )

    # Where this service is reachable. Claude connects to {public_url}/mcp.
    public_url: str = "http://127.0.0.1:8000"
    supabase_url: str
    # Safe to expose: row level security decides what it can read.
    supabase_publishable_key: str

    # Contacting businesses stays off until all five of these are set.
    supabase_secret_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: SecretStr | None = None
    twilio_phone_number: str | None = Field(None, pattern=US_NUMBER)

    # While this is off the service is a demo: no real listing is ever called. The phone of the
    # person who asks rings instead, and they play the business.
    contact_real_businesses: bool = False

    # Shown on the privacy page.

    @property
    def can_contact(self) -> bool:
        return all(
            (
                self.supabase_secret_key,
                self.anthropic_api_key,
                self.twilio_account_sid,
                self.twilio_auth_token,
                self.twilio_phone_number,
            )
        )

    @property
    def is_demo(self) -> bool:
        return self.can_contact and not self.contact_real_businesses


settings = Settings()
