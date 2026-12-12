"""The -32603 catch-all, driven over the real pipe with a fault injected.

Nothing in the normal datastore raises anything but ``CustomerNotFoundError``,
so the defensive ``except Exception`` in ``on_call_tool`` cannot be reached by
ordinary traffic. These tests start the real server through a tiny bootstrap
that replaces one datastore method with one that raises, then talk to it
exactly like every other test: JSON-RPC frames over stdin/stdout.
"""

from __future__ import annotations

import json
import sys

import pytest

from conftest import PROJECT_ROOT, StdioClient

# Planted in the injected exception. Must never reach stdout.
SECRET = "db-password=hunter2 host=db-primary.internal"

BOOTSTRAP = f"""
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
import datastore

def boom(self, *args, **kwargs):
    raise RuntimeError({SECRET!r})

datastore.Datastore.{{method}} = boom
import server
server.main()
"""


@pytest.fixture(params=["get_customer", "record_refund"])
def faulty_client(request):
    """An initialized server whose ``Datastore.<method>`` raises an unexpected RuntimeError."""
    client = StdioClient([sys.executable, "-c", BOOTSTRAP.format(method=request.param)])
    try:
        assert "result" in client.initialize()
        client.method = request.param
        yield client
    finally:
        client.close()


def _call_failing_tool(client: StdioClient) -> dict:
    """Call whichever tool reaches the patched datastore method."""
    if client.method == "get_customer":
        return client.call_tool("get_customer_record", {"customer_id": "CUST-A1B2C"})
    return client.call_tool(
        "trigger_refund", {"customer_id": "CUST-A1B2C", "amount": 10.0, "reason": "duplicate charge"}
    )


def test_unexpected_exception_becomes_a_bare_internal_error(faulty_client):
    """The client gets -32603 with a fixed message and no data: nothing about the failure leaks."""
    response = _call_failing_tool(faulty_client)
    assert response["error"]["code"] == -32603
    assert response["error"]["message"] == "Internal server error"
    assert "data" not in response["error"] or not response["error"]["data"]


def test_the_injected_secret_never_reaches_stdout(faulty_client):
    """Neither the exception text nor a traceback appears anywhere on the wire."""
    _call_failing_tool(faulty_client)
    wire = "\n".join(faulty_client.stdout_lines)
    for leaked in ("hunter2", "db-primary.internal", "RuntimeError", "Traceback"):
        assert leaked not in wire
    # And stdout stayed pure JSON-RPC throughout.
    for line in faulty_client.stdout_lines:
        json.loads(line)


def test_the_full_traceback_is_logged_to_stderr(faulty_client):
    """Operators still get the detail, on the channel that is not the protocol."""
    _call_failing_tool(faulty_client)
    faulty_client.request("tools/list")  # a round trip, so the log line has been flushed
    log = "\n".join(faulty_client.stderr_lines)
    assert "unhandled error in tool" in log
    assert "RuntimeError" in log and "Traceback" in log


def test_the_server_keeps_serving_after_an_internal_error(faulty_client):
    """One failing call does not take the process down: the next requests are answered normally."""
    _call_failing_tool(faulty_client)
    listing = faulty_client.request("tools/list")
    assert {tool["name"] for tool in listing["result"]["tools"]} == {"get_customer_record", "trigger_refund"}
    invalid = faulty_client.call_tool("get_customer_record", {"customer_id": "bad"})
    assert invalid["error"]["code"] == -32602
    assert faulty_client.proc.poll() is None
