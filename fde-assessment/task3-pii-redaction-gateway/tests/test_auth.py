"""Optional API-key protection for ``/v1/generate``.

Unset (the default for development and the rest of this suite), the endpoint
is open. Set, every request must carry the key in ``X-API-Key``; the check
runs before body validation and before the provider is touched.
"""

from __future__ import annotations

import logging
import re

import httpx
import pytest

from app import API_KEY_ENV_VAR, API_KEY_HEADER, REQUEST_ID_HEADER, create_app
from providers import MockProvider

KEY = "pii-gateway-test-key-0123456789"


class CountingProvider(MockProvider):
    """A mock provider that records how many times it was asked to stream."""

    calls: int = 0

    def stream(self, prompt):
        """Count the call, then stream the scripted chunks."""
        type(self).calls += 1
        return super().stream(prompt)


def client_for(app) -> httpx.AsyncClient:
    """An httpx client wired to ``app`` in-process."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test")


@pytest.fixture
def provider():
    """A fresh counting provider that answers "hello"."""
    CountingProvider.calls = 0
    return CountingProvider(chunks=["hello"])


@pytest.mark.parametrize(
    "headers",
    [{}, {API_KEY_HEADER: "wrong"}, {API_KEY_HEADER: KEY[:-1]}, {API_KEY_HEADER: KEY + "x"},
     {"Authorization": f"Bearer {KEY}"}],
    ids=["missing", "wrong", "prefix", "suffix", "bearer-header-instead"],
)
async def test_missing_or_wrong_key_is_a_401_and_the_provider_is_never_called(provider, headers):
    """No key, a wrong key, or the key in a different header: 401, and no upstream spend."""
    async with client_for(create_app(provider=provider, api_key=KEY)) as client:
        response = await client.post("/v1/generate", json={"prompt": "x"}, headers=headers)
    assert response.status_code == 401
    body = response.json()
    assert body["error"]["type"] == "unauthorized"
    assert body["error"]["request_id"] == response.headers[REQUEST_ID_HEADER]
    assert response.headers["WWW-Authenticate"] == API_KEY_HEADER
    assert KEY not in response.text
    assert CountingProvider.calls == 0


async def test_correct_key_streams_normally(provider):
    """With the right key the request is served exactly as in open mode."""
    async with client_for(create_app(provider=provider, api_key=KEY)) as client:
        response = await client.post("/v1/generate", json={"prompt": "x"}, headers={API_KEY_HEADER: KEY})
    assert response.status_code == 200
    assert response.text == "hello"
    assert CountingProvider.calls == 1


async def test_auth_is_checked_before_body_validation(provider):
    """An unauthenticated caller gets a 401, not a 422 describing the request schema."""
    async with client_for(create_app(provider=provider, api_key=KEY)) as client:
        response = await client.post("/v1/generate", json={"not_prompt": 1})
    assert response.status_code == 401
    assert "prompt" not in response.text


async def test_non_ascii_key_header_is_a_401_not_a_500(provider):
    """hmac.compare_digest raises on non-ASCII str; the check compares bytes, so this is a plain mismatch."""
    async with client_for(create_app(provider=provider, api_key=KEY)) as client:
        response = await client.post(
            "/v1/generate", json={"prompt": "x"}, headers=[(API_KEY_HEADER.encode(), "clé".encode("latin-1"))]
        )
    assert response.status_code == 401


async def test_a_well_formed_caller_request_id_is_kept_on_a_401(provider):
    """The 401 still honours a caller's trace id, so a rejected call can be found in the logs."""
    async with client_for(create_app(provider=provider, api_key=KEY)) as client:
        response = await client.post("/v1/generate", json={"prompt": "x"}, headers={REQUEST_ID_HEADER: "trace-123"})
    assert response.headers[REQUEST_ID_HEADER] == "trace-123"
    assert response.json()["error"]["request_id"] == "trace-123"


async def test_healthz_stays_open_when_a_key_is_configured(provider):
    """Liveness probes carry no credentials."""
    async with client_for(create_app(provider=provider, api_key=KEY)) as client:
        assert (await client.get("/healthz")).status_code == 200


async def test_key_is_read_from_the_environment(provider, monkeypatch):
    """PII_GATEWAY_API_KEY configures the key when create_app is not given one."""
    monkeypatch.setenv(API_KEY_ENV_VAR, KEY)
    async with client_for(create_app(provider=provider)) as client:
        denied = await client.post("/v1/generate", json={"prompt": "x"})
        allowed = await client.post("/v1/generate", json={"prompt": "x"}, headers={API_KEY_HEADER: KEY})
    assert (denied.status_code, allowed.status_code) == (401, 200)


async def test_open_mode_logs_a_warning_and_serves_without_a_key(provider, monkeypatch, caplog):
    """With no key anywhere the endpoint is open, and startup says so."""
    monkeypatch.delenv(API_KEY_ENV_VAR, raising=False)
    with caplog.at_level(logging.WARNING, logger="fde.pii_gateway"):
        app = create_app(provider=provider)
    assert any(re.search(rf"{API_KEY_ENV_VAR} is not set", r.getMessage()) for r in caplog.records)
    async with client_for(app) as client:
        assert (await client.post("/v1/generate", json={"prompt": "x"})).status_code == 200
