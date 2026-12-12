"""Numeric settings read from the environment fail fast on values that cannot work."""

from __future__ import annotations

import pytest

from app import create_app, env_number


@pytest.mark.parametrize("raw", ["0", "-5", "abc", "1.5", "nan", "inf", "1e3x"])
def test_an_unusable_integer_setting_names_the_variable(monkeypatch, raw):
    """Zero, negatives, junk, fractions and non-finite values are all refused."""
    monkeypatch.setenv("PROVIDER_TIMEOUT_MS", raw)
    with pytest.raises(ValueError, match="PROVIDER_TIMEOUT_MS"):
        env_number("PROVIDER_TIMEOUT_MS", 3000)


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "-inf", "sixty"])
def test_an_unusable_window_is_refused(monkeypatch, raw):
    """A float setting rejects zero, negatives and non-finite values too."""
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", raw)
    with pytest.raises(ValueError, match="RATE_LIMIT_WINDOW_SECONDS"):
        env_number("RATE_LIMIT_WINDOW_SECONDS", 60.0, cast=float, minimum=0.001)


@pytest.mark.parametrize("raw", ["", "   "])
def test_an_empty_setting_counts_as_unset(monkeypatch, raw):
    """``VAR=`` in a shell means "not configured", not "parse the empty string"."""
    monkeypatch.setenv("PROVIDER_TIMEOUT_MS", raw)
    assert env_number("PROVIDER_TIMEOUT_MS", 3000) == 3000


def test_valid_settings_are_parsed_with_their_type(monkeypatch):
    """Good values come back as the requested type, surrounding spaces allowed."""
    monkeypatch.setenv("PROVIDER_TIMEOUT_MS", " 2500 ")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "0.5")
    assert env_number("PROVIDER_TIMEOUT_MS", 3000) == 2500
    window = env_number("RATE_LIMIT_WINDOW_SECONDS", 60.0, cast=float, minimum=0.001)
    assert window == 0.5 and isinstance(window, float)


def test_keepalive_may_be_zero(monkeypatch):
    """Zero keep-alive connections is a valid httpx setting (no pooling)."""
    monkeypatch.setenv("PROVIDER_MAX_KEEPALIVE", "0")
    assert env_number("PROVIDER_MAX_KEEPALIVE", 20, minimum=0) == 0


@pytest.mark.parametrize("name", [
    "RATE_LIMIT_TOKENS", "RATE_LIMIT_WINDOW_SECONDS", "PROVIDER_MAX_CONNECTIONS",
    "PROVIDER_MAX_KEEPALIVE", "PROVIDER_TIMEOUT_MS",
])
def test_create_app_refuses_to_start_with_a_bad_setting(monkeypatch, name):
    """Each setting is validated where the app reads it, so startup fails, not requests."""
    monkeypatch.setenv(name, "-1")
    with pytest.raises(ValueError, match=name):
        create_app()


def test_create_app_starts_with_valid_settings(monkeypatch):
    """The validated path still builds a working app."""
    monkeypatch.setenv("PROVIDER_TIMEOUT_MS", "2500")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "30")
    app = create_app()
    assert app.state.limiter.window_seconds == 30.0
    app.state.limiter.close()
