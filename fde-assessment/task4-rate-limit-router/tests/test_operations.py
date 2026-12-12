"""Operational surface: liveness, readiness, pooling, and graceful shutdown."""

from __future__ import annotations

import asyncio

import httpx
import pytest

import app as app_module
from admission import AdmissionController
from conftest import FakeClock
from providers import StubProvider
from rate_limiter import RateLimiter
from router import ModelRouter

API_KEYS = {"key-acme": "tenant-acme"}


@pytest.fixture
def gateway_app(db_path, clock):
    """A gateway on a temporary database with stub providers."""
    limiter = RateLimiter(db_path=db_path, clock=clock)
    application = app_module.create_app(
        limiter=limiter,
        router=ModelRouter(StubProvider("primary"), StubProvider("secondary"), timeout_ms=1000),
        api_keys=dict(API_KEYS),
    )
    application.state.test_limiter = limiter
    try:
        yield application
    finally:
        limiter.close()


@pytest.fixture
async def ops_client(gateway_app):
    """An httpx client wired to the gateway."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway_app), base_url="http://gateway.test"
    ) as client:
        yield client


# --------------------------------------------------------------------------
# Liveness vs readiness
# --------------------------------------------------------------------------
async def test_liveness_is_cheap_and_dependency_free(ops_client):
    """Liveness must not fail for a dependency, or a blip triggers restarts."""
    assert (await ops_client.get("/healthz")).json() == {"status": "ok"}


async def test_readiness_reports_the_database_check(ops_client):
    """Readiness names the dependency it checked, so an operator can tell what passed."""
    response = await ops_client.get("/readyz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    # Readiness now covers provider health too, so it reports both checks and
    # the per-provider breaker state behind them.
    assert body["checks"] == {"rate_limit_db": "ok", "providers": "ok"}
    assert {p["provider"] for p in body["providers"]} == {"primary", "secondary"}
    assert all(p["state"] == "closed" for p in body["providers"])


async def test_readiness_fails_when_the_database_is_unusable(ops_client, gateway_app):
    """A broken dependency must take the instance out of rotation, not 500."""
    gateway_app.state.test_limiter.close()          # simulate a lost database
    response = await ops_client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["checks"]["rate_limit_db"] == "error"
    assert "Traceback" not in response.text
    assert "sqlite" not in response.text.lower(), "readiness must not leak internals"


async def test_liveness_still_passes_when_readiness_fails(ops_client, gateway_app):
    """The two probes are deliberately independent."""
    gateway_app.state.test_limiter.close()
    assert (await ops_client.get("/healthz")).status_code == 200
    assert (await ops_client.get("/readyz")).status_code == 503


# --------------------------------------------------------------------------
# Connection pooling
# --------------------------------------------------------------------------
async def test_provider_pool_is_bounded():
    """An unbounded pool exhausts file descriptors under a burst."""
    application = app_module.create_app(api_keys=dict(API_KEYS))
    try:
        async with application.router.lifespan_context(application):
            pool = application.state.client._transport._pool
            assert pool._max_connections == 100
            assert pool._max_keepalive_connections == 20
    finally:
        application.state.limiter.close()


# --------------------------------------------------------------------------
# Graceful shutdown
# --------------------------------------------------------------------------
async def test_shutdown_drains_the_admission_workers(db_path, clock):
    """Lifespan exit must stop the group-commit workers, not orphan them."""
    limiter = RateLimiter(db_path=db_path, clock=clock)
    application = app_module.create_app(
        limiter=limiter,
        router=ModelRouter(StubProvider("primary"), StubProvider("secondary")),
        api_keys=dict(API_KEYS),
    )
    try:
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application), base_url="http://g.test"
            ) as client:
                response = await client.post(
                    "/v1/complete", json={"prompt": "hi", "max_tokens": 8},
                    headers={"X-API-Key": "key-acme"},
                )
                assert response.status_code == 200
        # After lifespan exit the controller refuses new work rather than hanging.
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(
                application.state.admission.try_consume("tenant-acme", 1), timeout=5
            )
    finally:
        limiter.close()


async def test_shutdown_is_safe_with_no_traffic(db_path, clock):
    """Lifespan exit on an idle app is a no-op rather than an error on an unstarted worker."""
    limiter = RateLimiter(db_path=db_path, clock=clock)
    application = app_module.create_app(limiter=limiter, api_keys=dict(API_KEYS))
    try:
        async with application.router.lifespan_context(application):
            pass
    finally:
        limiter.close()


async def test_shutdown_does_not_lose_an_in_flight_admission(db_path, clock):
    """Work already accepted must complete before the worker stops."""
    limiter = RateLimiter(db_path=db_path, clock=clock)
    controller = AdmissionController(limiter)
    try:
        decisions = await asyncio.gather(*[controller.try_consume("t", 100) for _ in range(20)])
        assert all(d.allowed for d in decisions)
        await controller.aclose()
        assert limiter.usage("t") == 2_000
    finally:
        limiter.close()


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
async def test_interactive_api_docs_are_not_served(ops_client, path):
    """FastAPI's schema and docs pages are switched off: unauthenticated, and no client needs them."""
    response = await ops_client.get(path)
    assert response.status_code == 404


async def test_a_request_larger_than_the_whole_budget_is_a_400_not_a_429(ops_client, gateway_app):
    """No amount of waiting admits it, so the client gets a non-retryable invalid_request."""
    response = await ops_client.post(
        "/v1/complete", json={"prompt": "x" * 100_000, "max_tokens": 32_000},
        headers={"X-API-Key": "key-acme"},
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request"
    assert error["details"]["reason"] == "request_exceeds_token_limit"
    assert error["details"]["limit_tokens"] == 50_000
    assert error["details"]["requested_tokens"] > 50_000
    assert "retry_after_seconds" not in error["details"]
    assert gateway_app.state.test_limiter.usage("tenant-acme") == 0


async def test_a_window_429_carries_a_retry_after_header(ops_client, gateway_app):
    """Generic HTTP clients read Retry-After, so the body's retry_after_seconds is also sent as the header."""
    gateway_app.state.test_limiter.try_consume("tenant-acme", 49_990)
    response = await ops_client.post(
        "/v1/complete", json={"prompt": "hello", "max_tokens": 100}, headers={"X-API-Key": "key-acme"}
    )
    assert response.status_code == 429
    details = response.json()["error"]["details"]
    assert details["limit"] == "tokens"
    assert details["retry_after_seconds"] == pytest.approx(60.0)
    assert response.headers["Retry-After"] == "60"
    assert response.headers["X-Request-Id"] == response.json()["error"]["request_id"]


async def test_a_concurrency_429_carries_a_retry_after_header(ops_client, gateway_app):
    """The concurrency shed reports its short back-off in the header too."""
    concurrency = gateway_app.state.concurrency
    quota = gateway_app.state.registry.resolve("key-acme").quota
    slots = [concurrency.try_acquire("tenant-acme", quota.max_concurrent) for _ in range(quota.max_concurrent)]
    try:
        response = await ops_client.post(
            "/v1/complete", json={"prompt": "hello", "max_tokens": 10}, headers={"X-API-Key": "key-acme"}
        )
    finally:
        for slot in slots:
            concurrency.release(slot)
    assert response.status_code == 429
    assert response.json()["error"]["details"]["limit"] == "concurrency"
    assert response.headers["Retry-After"] == "1"


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "status"),
    [
        ("post", "/v1/complete", {"json": {"prompt": "x"}}, 401),
        ("get", "/v1/quota", {}, 401),
        ("post", "/v1/complete", {"json": {"prompt": ""}, "headers": {"X-API-Key": "key-acme"}}, 400),
        ("post", "/v1/complete", {"json": {"prompt": "x" * 100_000, "max_tokens": 32_000},
                                  "headers": {"X-API-Key": "key-acme"}}, 400),
    ],
    ids=["unauthenticated", "quota-unauthenticated", "validation", "too-large"],
)
async def test_every_error_response_carries_its_request_id_header(ops_client, method, path, kwargs, status):
    """Errors carry X-Request-Id like successes do, equal to the id in the body; only 429s get Retry-After."""
    response = await getattr(ops_client, method)(path, **kwargs)
    assert response.status_code == status
    assert response.headers["X-Request-Id"] == response.json()["error"]["request_id"]
    assert "Retry-After" not in response.headers


def test_retry_after_header_rounds_up_and_never_says_zero():
    """Delay-seconds is an integer: round up so no client returns early, and never "0" (retry now)."""
    from errors import RATE_LIMIT_EXCEEDED, GatewayError

    def header(seconds):
        """The Retry-After a 429 with ``seconds`` of back-off would carry."""
        return GatewayError(RATE_LIMIT_EXCEEDED, details={"retry_after_seconds": seconds}).response_headers()

    assert header(12.001)["Retry-After"] == "13"
    assert header(0.0)["Retry-After"] == "1"
    assert header(60)["Retry-After"] == "60"
    assert "Retry-After" not in header(None)


def _python(code: str, cwd, env_extra: dict[str, str] | None = None):
    """Run ``code`` in a fresh interpreter with ``cwd`` as working directory and this project importable."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    project = str(Path(__file__).resolve().parent.parent)
    env = {k: v for k, v in os.environ.items() if k not in ("RATE_LIMIT_DB", "TENANTS_FILE")}
    env["PYTHONPATH"] = project + os.pathsep + env.get("PYTHONPATH", "")
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-c", code], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=60)


def test_importing_the_module_has_no_side_effects(tmp_path):
    """A bare import creates no database file and logs nothing; only create_app() does work."""
    result = _python("import app; assert callable(app.create_app)", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []
    assert result.stderr == ""


def test_the_module_level_app_is_still_available_on_demand(tmp_path):
    """``from app import app`` (what uvicorn's app:app does) builds the app once, on first access."""
    result = _python(
        "import app\n"
        "from app import app as first\n"
        "assert app.app is first\n"
        "assert first.title.startswith('LLM gateway')\n",
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "rate_limit.sqlite3").exists()


def test_unknown_module_attributes_still_raise_attribute_error():
    """The lazy hook only answers for ``app``; anything else is a normal AttributeError."""
    with pytest.raises(AttributeError):
        app_module.not_a_real_attribute  # noqa: B018
