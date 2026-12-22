"""Application settings that are independent of database engine setup."""

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    """Application settings for independent reference and persistence modes."""

    ARBITRAGE_REFERENCE_SOURCE: str | None = None
    PERSISTENT_UPLOADS_ENABLED: bool = False

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # The shared project .env also contains DATABASE_URL, which belongs to
        # app.db.session.Settings. Ignore unrelated dotenv keys only in this
        # application settings model; keep field validation enabled.
        extra="ignore",
    )

    @field_validator("ARBITRAGE_REFERENCE_SOURCE")
    @classmethod
    def validate_arbitrage_reference_source(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("ARBITRAGE_REFERENCE_SOURCE must be nonempty when set")
        return normalized


settings = AppSettings()
