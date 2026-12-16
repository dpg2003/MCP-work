"""Unexpected failures become -32603 without describing themselves on the wire.

``on_call_tool``'s catch-all carried ``# pragma: no cover - defensive``. It is
the branch that stands between an unhandled exception and the client, so what it
does matters more than most covered code: the requirement is that a bug inside a
tool is reported as an internal error and that nothing about it -- exception
type, message, traceback, file path -- reaches the caller.

That is a security property, not a formatting preference. A datastore that
raises ``KeyError: '/srv/app/customers/CUST-12345.json'`` would otherwise hand a
caller a filesystem path, and an "uncovered defensive branch" is precisely where
nobody notices.

``last_context`` on the stdio guard was the other uncovered passthrough; the
dispatcher reads it to carry ``contextvars`` across the task boundary, so a
wrapper that drops it breaks context propagation silently.
"""

from __future__ import annotations

import pytest
from mcp.shared.exceptions import MCPError
from mcp import types

import server
from server import INTERNAL_ERROR, on_call_tool
from stdio_guard import MalformedFrameReporter

# Text that must never appear in anything the client receives.
SECRET_DETAIL = "/srv/secret/path/customers.json"


def call(name: str, arguments: dict) -> types.CallToolRequestParams:
    """Build request params for one tools/call."""
    return types.CallToolRequestParams(name=name, arguments=arguments)


VALID_GET = {"customer_id": "CUST-12345"}
VALID_REFUND = {"customer_id": "CUST-12345", "amount": 10.0,
                "reason": "duplicate charge on the account"}


@pytest.fixture
def exploding_datastore(monkeypatch):
    """Make both datastore operations raise an unexpected error."""
    def boom(*args, **kwargs):
        """Raise an error whose message carries a detail that must not leak."""
        raise RuntimeError(f"unexpected failure reading {SECRET_DETAIL}")

    monkeypatch.setattr(server.DATASTORE, "get_customer", boom)
    monkeypatch.setattr(server.DATASTORE, "record_refund", boom)


# --------------------------------------------------------------------------
# The catch-all maps to -32603
# --------------------------------------------------------------------------


async def test_an_unexpected_error_becomes_internal_error(exploding_datastore):
    """A bug inside a tool is reported as -32603, not as a crash."""
    with pytest.raises(MCPError) as caught:
        await on_call_tool(None, call("get_customer_record", VALID_GET))
    assert caught.value.error.code == INTERNAL_ERROR


async def test_the_refund_tool_is_covered_by_the_same_guard(exploding_datastore):
    """Both dispatch arms funnel into the one catch-all."""
    with pytest.raises(MCPError) as caught:
        await on_call_tool(None, call("trigger_refund", VALID_REFUND))
    assert caught.value.error.code == INTERNAL_ERROR


# --------------------------------------------------------------------------
# Nothing about the failure reaches the caller
# --------------------------------------------------------------------------


async def test_the_internal_detail_never_reaches_the_client(exploding_datastore):
    """The whole point of the branch: no path, type or message leaks."""
    with pytest.raises(MCPError) as caught:
        await on_call_tool(None, call("get_customer_record", VALID_GET))

    error = caught.value.error
    rendered = f"{error.message} {error.data!r}"
    assert SECRET_DETAIL not in rendered
    assert "RuntimeError" not in rendered
    assert "Traceback" not in rendered


async def test_the_public_message_is_fixed_prose(exploding_datastore):
    """A generic message cannot accidentally carry the exception's text."""
    with pytest.raises(MCPError) as caught:
        await on_call_tool(None, call("get_customer_record", VALID_GET))
    assert caught.value.error.message == "Internal server error"


async def test_the_failure_is_logged_in_full(exploding_datastore, caplog):
    """Sanitising the wire must not also hide the bug from the operator."""
    with caplog.at_level("ERROR"):
        with pytest.raises(MCPError):
            await on_call_tool(None, call("get_customer_record", VALID_GET))

    assert SECRET_DETAIL in caplog.text, "the detail was dropped instead of logged"
    assert "get_customer_record" in caplog.text


# --------------------------------------------------------------------------
# The guard does not swallow the errors that have their own codes
# --------------------------------------------------------------------------


async def test_a_missing_customer_is_still_its_own_code():
    """-32000 must not be reclassified as an internal error."""
    with pytest.raises(MCPError) as caught:
        await on_call_tool(None, call("get_customer_record", {"customer_id": "CUST-ZZZZZ"}))
    assert caught.value.error.code != INTERNAL_ERROR


async def test_validation_still_fails_before_dispatch(exploding_datastore):
    """Validation runs first, so a rejected call never reaches the raising code."""
    with pytest.raises(MCPError) as caught:
        await on_call_tool(None, call("get_customer_record", {"customer_id": "nope"}))
    assert caught.value.error.code != INTERNAL_ERROR


# --------------------------------------------------------------------------
# stdio guard passthrough
# --------------------------------------------------------------------------


class _Inner:
    """A stand-in read stream carrying a sender context."""

    def __init__(self, context):
        """Store the context the dispatcher would read back."""
        self.last_context = context


def test_last_context_is_forwarded_from_the_wrapped_stream():
    """The dispatcher restores contextvars from this; hiding it breaks that."""
    sentinel = object()
    reporter = MalformedFrameReporter(_Inner(sentinel), write_stream=None)
    assert reporter.last_context is sentinel


def test_last_context_is_none_when_the_stream_has_none():
    """A stream without the attribute must not raise through the wrapper."""
    class Bare:
        """A stream that exposes no sender context."""

    reporter = MalformedFrameReporter(Bare(), write_stream=None)
    assert reporter.last_context is None
