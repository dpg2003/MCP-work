"""``RATE_LIMIT_TOKENS`` has to reach the quota the gateway actually consults.

Why this file exists
--------------------
The variable was read into ``RateLimiter.limit_tokens`` and then lost to every
per-tenant quota, because ``_limits_for`` prefers a quota whenever one is passed
and the HTTP path always passes one. So a documented knob had no effect on any
real request, and the whole existing suite passed anyway -- every test that
cared about limits injected a quota or a limiter directly, so none of them ever
went through the configuration path an operator uses.

The lesson is the coverage shape, not the single bug: a test that supplies the
limit it then asserts on cannot tell you whether configuration works. The
end-to-end test at the bottom of this file is the one that fails against the old
code, because it sets the environment variable and nothing else.
"""

from __future__ import annotations

import json

import httpx
import pytest

from app import create_app
from providers import StubProvider
from rate_limiter import RateLimiter
from router import ModelRouter
from tenants import DEFAULT_TIERS, TenantRegistry

# Small enough to exhaust in two requests, and unmistakably not a tier figure.
TINY_BUDGET = 150


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Start every test from an unconfigured environment."""
    monkeypatch.delenv("RATE_LIMIT_TOKENS", raising=False)
    monkeypatch.delenv("TENANTS_FILE", raising=False)


# --------------------------------------------------------------------------
# demo(): the override itself
# --------------------------------------------------------------------------


def test_demo_keeps_tier_budgets_when_no_override_is_given():
    """The default registry still demonstrates two different tiers."""
    registry = TenantRegistry.demo()
    acme = registry.resolve("key-acme")
    globex = registry.resolve("key-globex")
    assert acme.quota.tokens_per_minute == DEFAULT_TIERS["pro"].tokens_per_minute
    assert globex.quota.tokens_per_minute == DEFAULT_TIERS["free"].tokens_per_minute


def test_demo_override_applies_to_every_tenant():
    """A global token figure cannot leave one tenant on its tier default."""
    registry = TenantRegistry.demo(tokens_per_minute=TINY_BUDGET)
    for key in ("key-acme", "key-globex"):
        assert registry.resolve(key).quota.tokens_per_minute == TINY_BUDGET


def test_demo_override_touches_only_the_token_dimension():
    """``RATE_LIMIT_TOKENS`` names tokens; requests and concurrency are untouched."""
    registry = TenantRegistry.demo(tokens_per_minute=TINY_BUDGET)
    acme = registry.resolve("key-acme").quota
    assert acme.requests_per_minute == DEFAULT_TIERS["pro"].requests_per_minute
    assert acme.max_concurrent == DEFAULT_TIERS["pro"].max_concurrent


def test_demo_tiers_are_still_reported_after_an_override():
    """Overriding a budget does not silently re-tier the tenant."""
    registry = TenantRegistry.demo(tokens_per_minute=TINY_BUDGET)
    assert registry.resolve("key-acme").tier == "pro"
    assert registry.resolve("key-globex").tier == "free"


# --------------------------------------------------------------------------
# from_env(): reading the variable
# --------------------------------------------------------------------------


def test_from_env_applies_the_variable_to_the_fallback_registry(monkeypatch):
    """The regression in one line: setting the variable changes the quota."""
    monkeypatch.setenv("RATE_LIMIT_TOKENS", str(TINY_BUDGET))
    quota = TenantRegistry.from_env().resolve("key-acme").quota
    assert quota.tokens_per_minute == TINY_BUDGET


def test_from_env_without_the_variable_keeps_tier_budgets():
    """An unset variable must not collapse the tiers to some default."""
    quota = TenantRegistry.from_env().resolve("key-acme").quota
    assert quota.tokens_per_minute == DEFAULT_TIERS["pro"].tokens_per_minute


@pytest.mark.parametrize("blank", ["", "   "])
def test_from_env_treats_a_blank_variable_as_unset(monkeypatch, blank):
    """An empty value in a shell export is absence, not a request for zero."""
    monkeypatch.setenv("RATE_LIMIT_TOKENS", blank)
    quota = TenantRegistry.from_env().resolve("key-acme").quota
    assert quota.tokens_per_minute == DEFAULT_TIERS["pro"].tokens_per_minute


@pytest.mark.parametrize("bad", ["abc", "12.5", "1e4", "--5"])
def test_an_unparseable_budget_fails_loudly(monkeypatch, bad):
    """Starting with a limit the operator did not ask for is worse than refusing."""
    monkeypatch.setenv("RATE_LIMIT_TOKENS", bad)
    with pytest.raises(ValueError, match="RATE_LIMIT_TOKENS"):
        TenantRegistry.from_env()


@pytest.mark.parametrize("bad", ["0", "-1", "-10000"])
def test_a_non_positive_budget_fails_loudly(monkeypatch, bad):
    """A budget of zero would admit nothing; that is a typo, not a policy."""
    monkeypatch.setenv("RATE_LIMIT_TOKENS", bad)
    with pytest.raises(ValueError, match="positive"):
        TenantRegistry.from_env()


# --------------------------------------------------------------------------
# A tenant file is the authority
# --------------------------------------------------------------------------


def test_a_tenant_file_wins_over_the_global_variable(monkeypatch, tmp_path):
    """Per-tenant configuration is not silently rewritten by a global figure."""
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({
        "tenants": [{"tenant_id": "t-1", "tier": "free", "api_keys": ["k-1"],
                     "overrides": {"tokens_per_minute": 4_242}}]
    }))
    monkeypatch.setenv("TENANTS_FILE", str(path))
    monkeypatch.setenv("RATE_LIMIT_TOKENS", str(TINY_BUDGET))

    quota = TenantRegistry.from_env().resolve("k-1").quota
    assert quota.tokens_per_minute == 4_242


def test_the_ignored_variable_is_announced(monkeypatch, tmp_path, caplog):
    """An operator who sets both must be told which one lost."""
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({
        "tenants": [{"tenant_id": "t-1", "tier": "free", "api_keys": ["k-1"]}]
    }))
    monkeypatch.setenv("TENANTS_FILE", str(path))
    monkeypatch.setenv("RATE_LIMIT_TOKENS", str(TINY_BUDGET))

    with caplog.at_level("WARNING"):
        TenantRegistry.from_env()
    assert "RATE_LIMIT_TOKENS" in caplog.text
    assert "ignored" in caplog.text


# --------------------------------------------------------------------------
# End to end: the test that fails against the old code
# --------------------------------------------------------------------------


async def test_the_configured_budget_is_what_the_gateway_enforces(monkeypatch, db_path, clock):
    """Set only the environment variable, then watch the gateway shed at it.

    Nothing here injects a quota or a limit, which is the point: this is the
    path an operator configures, and it is the path that was broken. Against
    the pre-fix code the tenant runs on the ``pro`` tier's 50,000 tokens, every
    request is admitted, and this test fails.
    """
    monkeypatch.setenv("RATE_LIMIT_TOKENS", str(TINY_BUDGET))

    limiter = RateLimiter(db_path=db_path, clock=clock)
    app = create_app(
        limiter=limiter,
        router=ModelRouter(
            StubProvider("primary", text="ok", tokens_used=60),
            StubProvider("secondary", text="ok", tokens_used=60),
            timeout_ms=1_000,
        ),
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
        ) as client:
            body = {"prompt": "hello", "max_tokens": 100}
            headers = {"X-API-Key": "key-acme"}

            first = await client.post("/v1/complete", json=body, headers=headers)
            assert first.status_code == 200
            assert first.json()["usage"]["limit_tokens"] == TINY_BUDGET

            # 60 tokens charged, 102 estimated for the next one: over 150.
            second = await client.post("/v1/complete", json=body, headers=headers)
            assert second.status_code == 429
            details = second.json()["error"]["details"]
            assert details["limit"] == "tokens"
            assert details["limit_tokens"] == TINY_BUDGET
    finally:
        limiter.close()


async def test_an_unconfigured_gateway_still_runs_on_its_tier(db_path, clock):
    """Without the variable the tenant keeps the tier budget, not a tiny one."""
    limiter = RateLimiter(db_path=db_path, clock=clock)
    app = create_app(
        limiter=limiter,
        router=ModelRouter(
            StubProvider("primary", text="ok", tokens_used=60),
            StubProvider("secondary", text="ok", tokens_used=60),
            timeout_ms=1_000,
        ),
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
        ) as client:
            response = await client.post(
                "/v1/complete",
                json={"prompt": "hello", "max_tokens": 100},
                headers={"X-API-Key": "key-acme"},
            )
            assert response.status_code == 200
            assert (response.json()["usage"]["limit_tokens"]
                    == DEFAULT_TIERS["pro"].tokens_per_minute)
    finally:
        limiter.close()
