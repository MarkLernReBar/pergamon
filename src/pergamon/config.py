from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _bundled_oai_sites() -> dict[str, str]:
    path = resources.files("pergamon.data").joinpath("oai_sites.json")
    values = json.loads(path.read_bytes())
    return {str(key): str(value) for key, value in values.items()}

# Uncached World Bank indicator reads took up to 67 seconds in publisher checks.
WORLDBANK_TIMEOUT_SECONDS = 70.0


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PERGAMON_",
        # A user file works wherever a client starts the server. A project file wins.
        env_file=(Path.home() / ".config/pergamon/.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Literal["development", "production"] = "development"
    log_level: str = "INFO"
    user_agent: str = "Pergamon/0.6"
    filings_dir: Path | None = None
    lakehouse_dir: Path | None = None
    session_dir: Path | None = None
    contact_email: str | None = None

    request_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    max_response_bytes: int = Field(default=25_000_000, ge=64_000, le=50_000_000)
    max_concurrency_per_host: int = Field(default=4, ge=1, le=32)
    min_host_interval_seconds: float = Field(default=0.11, ge=0, le=10)

    default_cache_ttl_seconds: int = Field(default=300, ge=0, le=86_400)
    max_cache_ttl_seconds: int = Field(default=86_400, ge=0, le=604_800)
    redis_url: str | None = None

    openfda_api_key: str | None = None
    core_api_key: str | None = None
    github_token: str | None = None
    companies_house_api_key: str | None = None
    nps_api_key: str | None = None
    socrata_app_token: str | None = None
    sam_api_key: str | None = None
    dol_api_key: str | None = None
    # Chat clients drop a call that runs too long. After this many seconds a slow search keeps
    # going in the background and the agent is told to ask again. None waits for the answer.
    slow_search_wait_seconds: float | None = Field(default=None, gt=0, le=600)

    wikipedia_language: str = Field(default="en", pattern=r"^[a-z-]{2,12}$")
    wordpress_sites: dict[str, str] = Field(
        default_factory=lambda: {
            "a4m": "https://blog.a4m.com",
            "absolute-rentals": "https://absoluterentals.com",
        }
    )
    socrata_sites: dict[str, str] = Field(
        default_factory=lambda: {
            "chicago": "https://data.cityofchicago.org",
            "new-york": "https://data.cityofnewyork.us",
            "usac": "https://datahub.usac.org",
        }
    )
    ckan_sites: dict[str, str] = Field(
        default_factory=lambda: {"sanjose": "https://data.sanjoseca.gov"}
    )
    feed_sites: dict[str, str] = Field(
        default_factory=lambda: {
            "mit-news": "https://news.mit.edu/rss/feed",
            "nhpr": "https://www.nhpr.org/rss.xml",
            "bank-of-canada": "https://www.bankofcanada.ca/content_type/press-releases/feed/",
        }
    )
    oai_sites: dict[str, str] = Field(default_factory=_bundled_oai_sites)

    enable_docs: bool = True
    enable_ask: bool = False

    def timeout_for(self, provider: str) -> float:
        if "request_timeout_seconds" not in self.model_fields_set:
            if provider == "worldbank":
                return WORLDBANK_TIMEOUT_SECONDS
            if provider in {"portal-datasets-up-edu-pe", "listed-homes"}:
                # The two-row Peru and HUD samples took 86s and 109s with retries.
                return 110.0
            if provider in {"europepmc", "swiss-transport"}:
                return 35.0
        return self.request_timeout_seconds

    @property
    def user_agent_header(self) -> str:
        return self.user_agent

    @property
    def contact_headers(self) -> dict[str, str]:
        if self.contact_email:
            return {"From": self.contact_email}
        return {}
