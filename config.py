"""Environment-based configuration for DevPilot.

All secrets come from environment variables (optionally via a local ``.env``
file next to this module). Nothing here talks to GitHub.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, ValidationError

ENV_FILE = Path(__file__).resolve().parent / ".env"

# Environment variable name -> Settings field name.
_ENV_FIELDS: dict[str, str] = {
    "GITHUB_TOKEN": "github_token",
    "GITHUB_API_URL": "github_api_url",
    "GITHUB_REQUEST_TIMEOUT": "request_timeout",
}


class ConfigError(Exception):
    """Raised when the environment holds an invalid DevPilot configuration."""


class Settings(BaseModel):
    """Validated, immutable runtime settings."""

    model_config = ConfigDict(frozen=True)

    github_token: SecretStr | None = None
    github_api_url: HttpUrl = HttpUrl("https://api.github.com")
    request_timeout: float = Field(default=30.0, gt=0)


def load_settings(env: Mapping[str, str]) -> Settings:
    """Build settings from a mapping of environment variables.

    Blank values are treated as unset so that an empty ``GITHUB_TOKEN=`` line
    in ``.env`` falls back to the default.
    """
    values = {
        field: env[name].strip()
        for name, field in _ENV_FIELDS.items()
        if env.get(name, "").strip()
    }
    try:
        return Settings(**values)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
            for err in exc.errors()
        )
        raise ConfigError(f"Invalid DevPilot configuration: {problems}") from exc


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return process-wide settings, loading ``.env`` on first use."""
    load_dotenv(ENV_FILE)
    return load_settings(os.environ)
