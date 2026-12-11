"""Request-id correlation: one id from the client, through the gateway log, to the downstream."""

from __future__ import annotations

import logging
import re

import pytest

from conftest import bearer, call, listing

GENERATED = re.compile(r"req_[0-9a-f]{16}")


async def post(client, payload, headers=None):
    """POST a JSON-RPC payload to the gateway."""
    return await client.post("/mcp", json=payload, headers=headers or {})


async def test_every_response_carries_a_generated_request_id(client):
    """No caller id: a well-formed one is minted and returned."""
    response = await post(client, listing())
    assert response.status_code == 200
    assert GENERATED.fullmatch(response.headers["X-Request-Id"])


async def test_request_ids_are_unique(client):
    """Ids identify one request each."""
    ids = {(await post(client, listing())).headers["X-Request-Id"] for _ in range(20)}
    assert len(ids) == 20


async def test_a_caller_request_id_reaches_the_downstream_unchanged(client, viewer_token, call_log):
    """The same id is echoed to the caller and forwarded downstream, so both logs can be joined."""
    response = await post(client, call("get_weather", {"city": "Paris"}),
                          {**bearer(viewer_token), "X-Request-Id": "trace-abc.123"})
    assert response.status_code == 200
    assert response.headers["X-Request-Id"] == "trace-abc.123"
    assert call_log.request_ids == ["trace-abc.123"]


async def test_a_generated_id_is_also_the_one_forwarded(client, viewer_token, call_log):
    """Without a caller id, the minted id is what the downstream sees."""
    response = await post(client, call("get_weather", {"city": "Paris"}), bearer(viewer_token))
    assert call_log.request_ids == [response.headers["X-Request-Id"]]


@pytest.mark.parametrize("supplied", ["x" * 129, "has space", "semi;colon", "café"],
                         ids=["too-long", "space", "semicolon", "non-ascii"])
async def test_an_unsafe_caller_id_is_replaced(client, supplied):
    """Ids that could forge a log line or header are swapped for a generated one, not rejected."""
    response = await client.post(
        "/mcp", json=listing(),
        headers=[(b"X-Request-Id", supplied.encode("latin-1")), (b"content-type", b"application/json")],
    )
    assert response.status_code == 200
    assert GENERATED.fullmatch(response.headers["X-Request-Id"])


@pytest.mark.parametrize(
    ("content", "headers", "status"),
    [
        (b"{not json", {}, 400),
        (b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_weather"}}', {}, 401),
    ],
    ids=["parse-error", "unauthenticated"],
)
async def test_early_rejections_carry_the_request_id_too(client, content, headers, status):
    """Responses produced before any forwarding still get the header."""
    response = await client.post(
        "/mcp", content=content,
        headers={"content-type": "application/json", "X-Request-Id": "trace-early", **headers},
    )
    assert response.status_code == status
    assert response.headers["X-Request-Id"] == "trace-early"


async def test_the_denial_log_line_carries_the_request_id(client, viewer_token, call_log, caplog):
    """An operator can go from a client's quoted id straight to the blocked-call log line."""
    with caplog.at_level(logging.WARNING, logger="fde.gateway"):
        await post(client, call("admin_reset_key"), {**bearer(viewer_token), "X-Request-Id": "trace-denied"})
    [record] = [r for r in caplog.records if "blocked privileged tool call" in r.getMessage()]
    assert "request_id=trace-denied" in record.getMessage()
    assert call_log.count == 0


async def test_upstream_failure_log_line_carries_the_request_id(broken_upstream_client_factory, viewer_token,
                                                                caplog):
    """The sanitized 502's internal detail is logged against the same id the client received."""
    import httpx

    client = broken_upstream_client_factory(exc=httpx.ConnectError("refused"))
    async with client:
        with caplog.at_level(logging.ERROR, logger="fde.gateway"):
            response = await post(client, call("get_weather"), {**bearer(viewer_token), "X-Request-Id": "trace-502"})
    assert response.status_code == 502
    assert response.headers["X-Request-Id"] == "trace-502"
    assert any("request_id=trace-502 downstream failure" in r.getMessage() for r in caplog.records)
