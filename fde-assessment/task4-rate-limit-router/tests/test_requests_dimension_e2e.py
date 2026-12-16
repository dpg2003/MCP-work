"""The gateway sheds on the request-count budget, not only the token budget.

``requests_per_minute`` exists because a tenant sending many tiny prompts
exhausts a provider's connections long before it exhausts a token budget. It was
covered in the limiter's own unit tests and in the tenant registry's, but
nothing drove it through the HTTP path -- so the dimension the gateway reports
in ``/v1/quota`` and names in its refusals had never been shown to refuse
anything end to end.

That is the same coverage shape that let ``RATE_LIMIT_TOKENS`` sit dead: a
dimension verified only where it is injected, never where it is configured.
"""

from __future__ import annotations

import httpx
import pytest

from app import create_app
from errors import RATE_LIMIT_EXCEEDED
from providers import StubProvider
from rate_limiter import RateLimiter
from router import ModelRouter
from tenants import TenantRegistry

# A request budget small enough to exhaust, against a token budget large enough
# that tokens cannot be what runs out first. The point is to isolate the
# dimension: if the token budget were tight, a refusal would prove nothing about
# request counting.
MAX_REQUESTS = 3
ROOMY_TOKENS = 10_000_000

CONFIG = {
    "tiers": {"tiny-requests": {"tokens_per_minute": ROOMY_TOKENS,
                                "requests_per_minute": MAX_REQUESTS,
                                "max_concurrent": 8}},
    "tenants": [
        {"tenant_id": "tenant-acme", "tier": "tiny-requests", "api_keys": ["key-acme"]},
        {"tenant_id": "tenant-globex", "tier": "tiny-requests", "api_keys": ["key-globex"]},
    ],
}


@pytest.fixture
def gateway(db_path, clock):
    """A gateway whose tenants may make only a few requests per window."""
    limiter = RateLimiter(db_path=db_path, clock=clock)
    app = create_app(
        limiter=limiter,
        router=ModelRouter(
            StubProvider("primary", text="ok", tokens_used=1),
            StubProvider("secondary", text="ok", tokens_used=1),
            timeout_ms=1_000,
        ),
        registry=TenantRegistry.from_dict(CONFIG),
    )
    app.state.test_limiter = limiter
    try:
        yield app
    finally:
        limiter.close()


@pytest.fixture
async def client(gateway):
    """An httpx client wired to the gateway app."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway), base_url="http://gateway.test"
    ) as instance:
        yield instance


async def complete(client, key="key-acme"):
    """POST one small completion request."""
    return await client.post(
        "/v1/complete",
        json={"prompt": "hi", "max_tokens": 1},
        headers={"X-API-Key": key},
    )


async def test_requests_up_to_the_budget_are_admitted(client):
    """Exactly the budget is allowed, as with every other dimension."""
    for _ in range(MAX_REQUESTS):
        assert (await complete(client)).status_code == 200


async def test_one_request_past_the_budget_is_shed(client):
    """The refusal arrives even though the token budget is nowhere near spent."""
    for _ in range(MAX_REQUESTS):
        await complete(client)

    response = await complete(client)
    assert response.status_code == 429
    error = response.json()["error"]
    assert error["type"] == RATE_LIMIT_EXCEEDED
    details = error["details"]
    assert details["limit"] == "requests", "shed on the wrong dimension"
    assert details["limit_requests"] == MAX_REQUESTS
    assert details["used_requests"] == MAX_REQUESTS


async def test_the_refusal_shows_tokens_were_not_the_constraint(client):
    """Naming the wrong dimension sends an operator after the wrong limit."""
    for _ in range(MAX_REQUESTS):
        await complete(client)

    details = (await complete(client)).json()["error"]["details"]
    assert details["limit_tokens"] == ROOMY_TOKENS
    assert details["used_tokens"] < details["limit_tokens"] / 1000


async def test_a_shed_request_never_reaches_a_provider(client, gateway):
    """Request-count shedding happens before routing, like the other dimensions."""
    for _ in range(MAX_REQUESTS):
        await complete(client)
    primary = gateway.state.router.primary
    before = primary.call_count

    await complete(client)
    assert primary.call_count == before, "a shed request still called the provider"


async def test_tenants_have_separate_request_budgets(client):
    """One tenant exhausting its request count must not shed another."""
    for _ in range(MAX_REQUESTS):
        await complete(client, key="key-acme")
    assert (await complete(client, key="key-acme")).status_code == 429

    assert (await complete(client, key="key-globex")).status_code == 200


async def test_the_window_rolling_restores_the_request_budget(client, gateway, clock):
    """A request budget is a sliding window, not a permanent cap."""
    for _ in range(MAX_REQUESTS):
        await complete(client)
    assert (await complete(client)).status_code == 429

    clock.advance(gateway.state.admission.window_seconds + 1)
    assert (await complete(client)).status_code == 200


async def test_quota_reports_the_request_budget(client):
    """``/v1/quota`` has to report the dimension it can refuse on."""
    body = (await client.get("/v1/quota", headers={"X-API-Key": "key-acme"})).json()
    assert body["limits"]["requests_per_minute"] == MAX_REQUESTS
