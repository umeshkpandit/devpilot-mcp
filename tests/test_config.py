"""Tests for environment-based configuration."""

from __future__ import annotations

import pytest

from config import ConfigError, load_settings


def test_defaults_when_environment_is_empty() -> None:
    settings = load_settings({})

    assert settings.github_token is None
    assert str(settings.github_api_url) == "https://api.github.com/"
    assert settings.request_timeout == 30.0


def test_blank_token_is_treated_as_unset() -> None:
    assert load_settings({"GITHUB_TOKEN": "  "}).github_token is None


def test_token_is_read_and_not_exposed_in_repr() -> None:
    settings = load_settings({"GITHUB_TOKEN": "ghp_secret"})

    assert settings.github_token is not None
    assert settings.github_token.get_secret_value() == "ghp_secret"
    assert "ghp_secret" not in repr(settings)


@pytest.mark.parametrize(
    "env",
    [{"GITHUB_REQUEST_TIMEOUT": "0"}, {"GITHUB_API_URL": "not-a-url"}],
)
def test_invalid_values_raise_config_error(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        load_settings(env)
