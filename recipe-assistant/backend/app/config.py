from __future__ import annotations

import json
from pathlib import Path
from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # picnic_email has validation_alias=AliasChoices("PICNIC_MAIL", "PICNIC_EMAIL")
        # for env var support. Without populate_by_name=True, the alias becomes
        # EXCLUSIVE: explicit kwargs passed by from_ha_options() are silently
        # ignored, and the field falls back to "" — breaking the HA addon path
        # where credentials come from /data/options.json, not env vars.
        populate_by_name=True,
    )

    database_url: str = "postgresql+asyncpg://recipe:recipe@localhost:5432/recipe"
    # The assistant's SQL tool reads through this read-only role (created by
    # run.sh, SELECT on the v_* views only). Used only when database_url is
    # Postgres; with SQLite the tool reads database_url itself.
    assistant_database_url: str = "postgresql+asyncpg://assistant_ro:assistant_ro@localhost:5432/recipe"
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    picnic_email: str = Field(default="", validation_alias=AliasChoices("PICNIC_MAIL", "PICNIC_EMAIL"))
    picnic_password: str = ""
    picnic_country_code: str = "DE"
    # Where the cached Picnic auth token lives. Default is the HA addon's
    # persistent /data dir; local dev overrides it via PICNIC_TOKEN_PATH in .env
    # (e.g. ./.picnic_token.json) since there is no writable /data on the host.
    picnic_token_path: str = "/data/picnic_token.json"
    scanner_token: str = ""
    # Link to the ass3 agent server (app/services/ass3_link.py). Both empty
    # -> off. Env: ASS3_URL / ASS3_TOKEN.
    ass3_url: str = ""
    ass3_token: str = ""
    # The groomer (app/services/groomer/runner.py) tidies the data in the
    # background. Env: GROOMER_ENABLED; add-on option groomer_enabled.
    groomer_enabled: bool = True
    environment: str = "development"

    @classmethod
    def from_ha_options(cls, options_path: Path | None = None) -> Settings:
        """Load settings from Home Assistant /data/options.json if it exists.

        The path is parameterized so tests can point it at a temporary file;
        production callers pass nothing and get the real HA addon location.
        """
        if options_path is None:
            options_path = Path("/data/options.json")
        if options_path.exists():
            options = json.loads(options_path.read_text())
            return cls(
                database_url="postgresql+asyncpg://recipe:recipe@localhost:5432/recipe",
                assistant_database_url="postgresql+asyncpg://assistant_ro:assistant_ro@localhost:5432/recipe",
                anthropic_api_key=options.get("anthropic_api_key", ""),
                openai_api_key=options.get("openai_api_key", ""),
                picnic_email=options.get("picnic_email", "") or options.get("picnic_mail", ""),
                picnic_password=options.get("picnic_password", ""),
                picnic_country_code=options.get("picnic_country_code", "DE"),
                scanner_token=options.get("scanner_token", ""),
                ass3_url=options.get("ass3_url") or "",
                ass3_token=options.get("ass3_token") or "",
                groomer_enabled=options.get("groomer_enabled") is not False,  # missing: on
                environment="production",
            )
        return cls()


@lru_cache
def get_settings() -> Settings:
    ha_options = Path("/data/options.json")
    if ha_options.exists():
        return Settings.from_ha_options()
    return Settings()
