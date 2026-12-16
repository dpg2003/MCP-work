"""Resource limits and operational hardening for the gateway.

These cover the ways an unauthenticated caller could previously consume an
unbounded amount of a worker's memory or CPU with a single request.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

import gateway
import tokens
from conftest import DOWNSTREAM_URL, MISSING_OR_SHORT_SECRETS, bearer, call, listing, set_secret

PAYLOAD_TOO_LARGE = -32600


@pytest.fixture
async def small_limit_client(downstream_app):
    """A gateway with deliberately tiny limits, so the caps are cheap to hit."""
    downstream_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=downstream_app), base_url="http://downstream.internal"
    )
    app = gateway.create_app(
        downstream_url=DOWNSTREAM_URL,
        client=downstream_client,
        max_body_bytes=2_000,
        max_batch_size=5,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
    ) as gateway_client:
        async with downstream_client:
            yield gateway_client


# --------------------------------------------------------------------------
# Body size
# --------------------------------------------------------------------------
async def test_oversized_body_is_rejected_with_413(small_limit_client, admin_token, call_log):
    """A body over the cap is refused with the limit named, and never buffered onward."""
    payload = call("get_weather", {"city": "x" * 5_000})
    response = await small_limit_client.post("/mcp", json=payload, headers=bearer(admin_token))
    assert response.status_code == 413
    assert response.json()["error"]["code"] == PAYLOAD_TOO_LARGE
    assert response.json()["error"]["data"]["max_bytes"] == 2_000
    assert call_log.count == 0, "an oversized body must never reach downstream"


async def test_body_just_under_the_cap_is_accepted(small_limit_client, admin_token):
    """The cap does not fire early, so legitimate large requests still work."""
    payload = call("get_weather", {"city": "x" * 1_500})
    response = await small_limit_client.post("/mcp", json=payload, headers=bearer(admin_token))
    assert response.status_code == 200


async def test_lying_content_length_is_still_capped(small_limit_client, admin_token, call_log):
    """A chunked body with no length header must be capped by the streamed read."""
    big = json.dumps(call("get_weather", {"city": "x" * 10_000})).encode()

    async def chunks():
        """Emit the body in pieces, so no content-length is sent."""
        for index in range(0, len(big), 512):
            yield big[index : index + 512]

    response = await small_limit_client.post(
        "/mcp",
        content=chunks(),
        headers={**bearer(admin_token), "content-type": "application/json"},
    )
    assert response.status_code == 413
    assert call_log.count == 0


async def test_non_numeric_content_length_is_rejected(small_limit_client, admin_token):
    """An unparseable length header is refused rather than treated as absent."""
    response = await small_limit_client.post(
        "/mcp",
        content=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
        headers={**bearer(admin_token), "content-type": "application/json",
                 "content-length": "not-a-number"},
    )
    assert response.status_code in (400, 413)


async def test_oversized_body_is_rejected_before_authentication(small_limit_client, call_log):
    """The cheap check runs first: no token needed to be told the body is too big."""
    payload = call("admin_reset_key", {"tenant": "x" * 5_000})
    response = await small_limit_client.post("/mcp", json=payload)
    assert response.status_code == 413
    assert call_log.count == 0


# --------------------------------------------------------------------------
# Batch size
# --------------------------------------------------------------------------
async def test_oversized_batch_is_rejected(small_limit_client, admin_token, call_log):
    """A batch over the cap is refused with both the limit and the received size reported."""
    batch = [listing(request_id=i) for i in range(20)]
    response = await small_limit_client.post("/mcp", json=batch, headers=bearer(admin_token))
    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == PAYLOAD_TOO_LARGE
    assert error["data"] == {"max_batch_size": 5, "received": 20}
    assert call_log.count == 0, "an oversized batch must never reach downstream"


async def test_batch_at_the_cap_is_accepted(small_limit_client, admin_token):
    """Exactly at the cap is allowed, so the boundary is unambiguous."""
    batch = [listing(request_id=i) for i in range(5)]
    response = await small_limit_client.post("/mcp", json=batch, headers=bearer(admin_token))
    assert response.status_code == 200
    assert len(response.json()) == 5


async def test_batch_one_over_the_cap_is_rejected(small_limit_client, admin_token):
    """One past the cap is refused, fixing the boundary from the other side."""
    batch = [listing(request_id=i) for i in range(6)]
    response = await small_limit_client.post("/mcp", json=batch, headers=bearer(admin_token))
    assert response.status_code == 413


async def test_oversized_batch_is_rejected_before_any_authorization_work(
    small_limit_client, viewer_token, call_log
):
    """The batch cap must short-circuit, not authorize 10,000 messages first."""
    batch = [call("admin_reset_key", request_id=i) for i in range(50)]
    response = await small_limit_client.post("/mcp", json=batch, headers=bearer(viewer_token))
    assert response.status_code == 413
    assert call_log.count == 0


# --------------------------------------------------------------------------
# Defaults and pooling
# --------------------------------------------------------------------------
def test_default_limits_are_set_and_sane():
    """The shipped defaults are the documented ones, so the caps are not accidentally disabled."""
    assert gateway.MAX_BODY_BYTES == 1024 * 1024
    assert gateway.MAX_BATCH_SIZE == 100


async def test_downstream_pool_is_bounded():
    """An unbounded pool exhausts file descriptors under a burst.

    The lifespan is driven directly because ``httpx.ASGITransport`` does not run
    it, and the client this asserts on is built there.
    """
    app = gateway.create_app(downstream_url=DOWNSTREAM_URL)
    async with app.router.lifespan_context(app):
        pool = app.state.client._transport._pool
        assert pool._max_connections == gateway.MAX_DOWNSTREAM_CONNECTIONS
        assert pool._max_keepalive_connections == gateway.MAX_KEEPALIVE_CONNECTIONS
    assert 0 < gateway.MAX_DOWNSTREAM_CONNECTIONS <= 1000
    assert gateway.MAX_KEEPALIVE_CONNECTIONS <= gateway.MAX_DOWNSTREAM_CONNECTIONS


async def test_normal_traffic_is_unaffected_by_the_limits(client, admin_token, call_log):
    """A regression guard: the caps must not perturb ordinary requests."""
    response = await client.post("/mcp", json=call("get_weather", {"city": "Oslo"}),
                                 headers=bearer(admin_token))
    assert response.status_code == 200
    assert call_log.tool_calls == ["get_weather"]


# --------------------------------------------------------------------------
# Startup refuses to proceed without a signing secret
# --------------------------------------------------------------------------
async def _run_lifespan(app, sent: list[dict]) -> None:
    """Drive the ASGI lifespan protocol as uvicorn does, recording every message the app sends.

    ``sent`` is filled in place so the caller can still inspect it when startup
    raises (Starlette reports ``lifespan.startup.failed`` and then re-raises).
    """
    inbox = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

    async def receive() -> dict:
        """Hand the app the next lifespan event."""
        return inbox.pop(0)

    async def send(message: dict) -> None:
        """Record what the app reports back to the server."""
        sent.append(message)

    await app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send)


@MISSING_OR_SHORT_SECRETS
async def test_gateway_refuses_to_start_without_a_valid_secret(monkeypatch, secret_value):
    """Startup fails, which makes uvicorn exit, so the gateway never serves on a missing or short key."""
    set_secret(monkeypatch, secret_value)
    app = gateway.create_app(downstream_url=DOWNSTREAM_URL)
    sent: list[dict] = []
    with pytest.raises(tokens.SecretNotConfigured):
        await _run_lifespan(app, sent)
    assert [message["type"] for message in sent] == ["lifespan.startup.failed"]
    assert "GATEWAY_TOKEN_SECRET" in sent[0]["message"]
    if secret_value:
        assert secret_value not in sent[0]["message"]


async def test_gateway_starts_with_a_valid_secret():
    """The positive control: the same lifespan drive with the pinned 32+ byte secret starts and stops cleanly."""
    app = gateway.create_app(downstream_url=DOWNSTREAM_URL)
    sent: list[dict] = []
    await _run_lifespan(app, sent)
    assert [message["type"] for message in sent] == [
        "lifespan.startup.complete", "lifespan.shutdown.complete",
    ]


@pytest.mark.parametrize(
    "body",
    [
        b"[" * 200_000,
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":NaN}}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":-Infinity}}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":"\\ud800"}}',
    ],
    ids=["deep-nesting", "nan", "negative-infinity", "lone-surrogate"],
)
async def test_unforwardable_json_is_a_parse_error_not_a_500(client, body):
    """Bodies json.loads mishandles or httpx cannot re-encode get -32700 / 400, with no auth needed."""
    response = await client.post(
        "/mcp", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400
    assert response.json()["error"] == {"code": -32700, "message": "Parse error"}


def test_parse_request_body_accepts_ordinary_unicode():
    """The round-trip check must not reject real non-ASCII text, only unencodable strings."""
    assert gateway.parse_request_body('{"q": "Grüße 東京 🚀"}'.encode()) == {"q": "Grüße 東京 🚀"}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
async def test_interactive_api_docs_are_not_served(client, path):
    """FastAPI's schema and docs pages are switched off: unauthenticated, and no client needs them."""
    response = await client.get(path)
    assert response.status_code == 404


# --------------------------------------------------------------------------
# Numeric settings from the environment
# --------------------------------------------------------------------------
@pytest.mark.parametrize("raw", ["0", "-1", "abc", "1.5", "1e6"])
def test_an_unusable_limit_names_the_variable(monkeypatch, raw):
    """Zero, negatives and non-integers are refused with the variable's name."""
    monkeypatch.setenv("GATEWAY_MAX_BODY_BYTES", raw)
    with pytest.raises(ValueError, match="GATEWAY_MAX_BODY_BYTES"):
        gateway.env_int("GATEWAY_MAX_BODY_BYTES", 1024)


@pytest.mark.parametrize("raw", ["", "  "])
def test_an_empty_limit_counts_as_unset(monkeypatch, raw):
    """``VAR=`` means not configured."""
    monkeypatch.setenv("GATEWAY_MAX_BATCH_SIZE", raw)
    assert gateway.env_int("GATEWAY_MAX_BATCH_SIZE", 100) == 100


def test_a_valid_limit_is_parsed(monkeypatch):
    """Good values parse, surrounding whitespace allowed; keep-alive may be zero."""
    monkeypatch.setenv("GATEWAY_MAX_BATCH_SIZE", " 7 ")
    monkeypatch.setenv("GATEWAY_MAX_KEEPALIVE", "0")
    assert gateway.env_int("GATEWAY_MAX_BATCH_SIZE", 100) == 7
    assert gateway.env_int("GATEWAY_MAX_KEEPALIVE", 20, minimum=0) == 0


@pytest.mark.parametrize("raw", ["0", "0.0", "-1", "abc", "nan", "inf", "-inf"])
def test_an_unusable_timeout_names_the_variable(monkeypatch, raw):
    """Zero, negatives, non-numbers and non-finite values are refused with the variable's name."""
    monkeypatch.setenv("GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS", raw)
    with pytest.raises(ValueError, match="GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS"):
        gateway.env_seconds("GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS", 5.0)


@pytest.mark.parametrize(("raw", "expected"), [(" 2.5 ", 2.5), ("30", 30.0), ("0.05", 0.05), ("", 5.0)])
def test_a_valid_timeout_is_parsed(monkeypatch, raw, expected):
    """Fractions and whole numbers parse, whitespace allowed; empty means the default."""
    monkeypatch.setenv("GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS", raw)
    assert gateway.env_seconds("GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS", 5.0) == expected


def test_the_configured_timeout_reaches_the_downstream_client():
    """The variable sets the app's deadline, and the client it builds at startup uses it."""
    code = (
        "import asyncio, gateway\n"
        "app = gateway.create_app()\n"
        "async def main():\n"
        "    async with app.router.lifespan_context(app):\n"
        "        print(app.state.timeout_seconds, app.state.client.timeout.read)\n"
        "asyncio.run(main())\n"
    )
    env = {**os.environ, "GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS": "1.5",
           "GATEWAY_TOKEN_SECRET": "s" * 32}
    env.pop("GATEWAY_TOKEN_SECRET_PREVIOUS", None)
    env.pop("GATEWAY_REVOCATION_FILE", None)
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(Path(gateway.__file__).parent),
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["1.5", "1.5"]


@pytest.mark.parametrize("name", [
    "GATEWAY_MAX_BODY_BYTES", "GATEWAY_MAX_BATCH_SIZE",
    "GATEWAY_MAX_CONNECTIONS", "GATEWAY_MAX_KEEPALIVE", "GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS",
])
def test_the_gateway_will_not_load_with_a_bad_limit(name):
    """The limits are read at import, so ``uvicorn gateway:app`` fails at startup."""
    env = {**os.environ, name: "-1"}
    result = subprocess.run(
        [sys.executable, "-c", "import gateway"], cwd=str(Path(gateway.__file__).parent),
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode != 0
    assert name in result.stderr


# --------------------------------------------------------------------------
# DOWNSTREAM_URL
# --------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "localhost:9001/mcp", "127.0.0.1:9001/mcp", "/mcp", "ftp://tools.internal/mcp",
    "http:///mcp", "file:///etc/passwd", "ftp://svc:hunter2@tools.internal/mcp",
])
def test_an_unusable_downstream_url_is_refused_without_echoing_it(url):
    """No scheme, a non-http scheme or no host is refused by name; the value itself is never repeated."""
    with pytest.raises(ValueError, match="DOWNSTREAM_URL") as caught:
        gateway.create_app(downstream_url=url)
    assert "hunter2" not in str(caught.value)
    assert "tools.internal" not in str(caught.value)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9001/mcp", "https://tools.internal/mcp", "http://[::1]:9001/mcp",
])
def test_a_usable_downstream_url_is_kept(url):
    """http and https URLs with a host, IPv6 included, pass through unchanged."""
    assert gateway.create_app(downstream_url=url).state.downstream_url == url


@pytest.mark.parametrize(("raw", "expected"), [
    ("", gateway.DEFAULT_DOWNSTREAM_URL), ("  ", gateway.DEFAULT_DOWNSTREAM_URL),
    (" https://tools.internal/mcp ", "https://tools.internal/mcp"),
])
def test_the_downstream_url_comes_from_the_environment(monkeypatch, raw, expected):
    """An empty variable means the default; a set one is used, trimmed."""
    monkeypatch.setenv("DOWNSTREAM_URL", raw)
    assert gateway.create_app().state.downstream_url == expected


def test_the_gateway_will_not_load_with_a_bad_downstream_url():
    """``uvicorn gateway:app`` resolves the attribute, so a bad URL stops it at startup.

    The app is built on first access to ``gateway.app`` rather than at import,
    so that a plain ``import gateway`` has no side effects. The fail-fast
    property is unchanged -- ``uvicorn gateway:app`` reads that attribute, which
    is what this reproduces -- but it is checked where the build happens.
    """
    env = {**os.environ, "DOWNSTREAM_URL": "localhost:9001/mcp"}
    result = subprocess.run(
        [sys.executable, "-c", "import gateway; gateway.app"],
        cwd=str(Path(gateway.__file__).parent),
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode != 0
    assert "DOWNSTREAM_URL" in result.stderr


# --------------------------------------------------------------------------
# GATEWAY_REQUIRE_AUTH_FOR_LIST
# --------------------------------------------------------------------------
@pytest.fixture
async def strict_list_client(downstream_app):
    """A gateway that requires a token for tools/list too."""
    downstream_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=downstream_app), base_url="http://downstream.internal"
    )
    app = gateway.create_app(
        downstream_url=DOWNSTREAM_URL, client=downstream_client, require_auth_for_list=True
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
    ) as gateway_client:
        async with downstream_client:
            yield gateway_client


async def test_strict_mode_refuses_an_anonymous_tool_listing(strict_list_client, call_log):
    """With the switch on, discovery without a token is a 401 and never forwarded."""
    before = call_log.count
    response = await strict_list_client.post("/mcp", json=listing())
    assert response.status_code == 401
    assert response.json()["error"]["code"] == -32002
    assert call_log.count == before


async def test_strict_mode_still_lists_tools_for_a_valid_token(strict_list_client, viewer_token):
    """Any valid role may list tools; strict mode only demands a token."""
    response = await strict_list_client.post("/mcp", json=listing(), headers=bearer(viewer_token))
    assert response.status_code == 200
    assert response.json()["result"]["tools"]


@pytest.mark.parametrize("raw,expected", [
    ("true", True), ("TRUE", True), ("1", True), ("yes", True), ("on", True),
    ("false", False), ("0", False), ("No", False), ("off", False), ("", False),
])
def test_env_flag_accepts_the_usual_spellings(monkeypatch, raw, expected):
    """The common boolean spellings parse; an empty value means the default."""
    monkeypatch.setenv("GATEWAY_REQUIRE_AUTH_FOR_LIST", raw)
    assert gateway.env_flag("GATEWAY_REQUIRE_AUTH_FOR_LIST", False) is expected


@pytest.mark.parametrize("raw", ["ture", "enabled", "2", "y e s"])
def test_env_flag_refuses_anything_else(monkeypatch, raw):
    """A typo must not silently read as false on a security switch."""
    monkeypatch.setenv("GATEWAY_REQUIRE_AUTH_FOR_LIST", raw)
    with pytest.raises(ValueError, match="GATEWAY_REQUIRE_AUTH_FOR_LIST"):
        gateway.env_flag("GATEWAY_REQUIRE_AUTH_FOR_LIST", False)


@pytest.mark.parametrize("raw,expected_rc", [("true", 0), ("ture", 1)])
def test_the_switch_is_read_from_the_environment_at_load(raw, expected_rc):
    """The module-level default follows the variable, and a bad value stops the load."""
    env = {**os.environ, "GATEWAY_REQUIRE_AUTH_FOR_LIST": raw}
    result = subprocess.run(
        [sys.executable, "-c", "import gateway; assert gateway.REQUIRE_AUTH_FOR_LIST is True"],
        cwd=str(Path(gateway.__file__).parent), env=env, capture_output=True, text=True,
        timeout=60, check=False,
    )
    assert result.returncode == expected_rc, result.stderr
    if expected_rc:
        assert "GATEWAY_REQUIRE_AUTH_FOR_LIST" in result.stderr


# --------------------------------------------------------------------------
# Key rotation through the gateway
# --------------------------------------------------------------------------
async def test_the_gateway_accepts_a_previous_secret_token_during_rotation(
    monkeypatch, client, call_log
):
    """A rollover does not log every client out: old tokens work until expiry."""
    old_secret = "previous-gateway-secret-at-least-32-bytes"
    old_token = tokens.issue("reader@example.com", "viewer", secret=old_secret.encode())
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", old_secret)
    response = await client.post("/mcp", json=call("get_weather"), headers=bearer(old_token))
    assert response.status_code == 200
    assert call_log.tool_calls[-1] == "get_weather"


async def test_the_gateway_refuses_to_start_with_a_short_previous_secret(monkeypatch, downstream_app):
    """Startup checks the previous secret too, so a bad rollover config fails loudly."""
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", "too-short")
    app = gateway.create_app(downstream_url=DOWNSTREAM_URL)
    with pytest.raises(tokens.SecretNotConfigured, match="GATEWAY_TOKEN_SECRET_PREVIOUS"):
        async with app.router.lifespan_context(app):
            pass
