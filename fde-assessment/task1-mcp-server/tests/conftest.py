"""Test harness: drives the MCP server as a real subprocess over stdio.

Nothing here imports the server module in-process. The whole point of the
exercise is the wire behaviour, so every assertion is made against bytes that
actually crossed a pipe.
"""

from __future__ import annotations

import collections
import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = PROJECT_ROOT / "server.py"
PROTOCOL_VERSION = "2025-06-18"
DEFAULT_TIMEOUT = 10.0


class StdioClient:
    """Minimal raw JSON-RPC client speaking newline-delimited frames over stdio.

    Raw on purpose: it will happily send frames the official client SDK would
    refuse to construct (missing ``jsonrpc``, non-JSON garbage, ``NaN``), which
    is exactly what the malformed-input tests need.
    """

    def __init__(self, command: list[str] | None = None) -> None:
        """Start the server subprocess.

        Args:
            command: Override the process to launch. Defaults to
                ``python server.py``; the fault-injection tests pass a small
                bootstrap that patches the datastore and then runs the same
                ``server.main()``.
        """
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(
            command or [sys.executable, str(SERVER_PATH)],
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )
        # Every line stdout ever produced, in order, kept verbatim for the
        # stdout-purity assertions.
        self.stdout_lines: list[str] = []
        self.stderr_lines: list[str] = []
        self._responses: dict[Any, dict[str, Any]] = {}
        self._unmatched: queue.Queue[dict[str, Any]] = queue.Queue()
        self._lock = threading.Condition()
        self._eof = False
        self._next_id = 1000

        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    # -- plumbing -----------------------------------------------------------
    def _read_stdout(self) -> None:
        """Drain stdout on a thread, recording every line verbatim.

        Lines are kept even when they fail to parse, precisely so the
        stdout-purity test can fail on them. Responses are indexed by id
        because the server answers pipelined requests concurrently and may
        reply out of order.
        """
        for raw_line in self.proc.stdout:  # type: ignore[union-attr]
            line = raw_line.rstrip("\n")
            with self._lock:
                self.stdout_lines.append(line)
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    # Kept in stdout_lines so the purity test can fail on it.
                    self._lock.notify_all()
                    continue
                if isinstance(message, dict) and "id" in message and message["id"] is not None:
                    self._responses[message["id"]] = message
                else:
                    self._unmatched.put(message)
                self._lock.notify_all()
        with self._lock:
            self._eof = True
            self._lock.notify_all()

    def _read_stderr(self) -> None:
        """Drain stderr on a thread so the pipe cannot fill and block the server."""
        for line in self.proc.stderr:  # type: ignore[union-attr]
            self.stderr_lines.append(line.rstrip("\n"))

    def send_raw(self, payload: str) -> None:
        """Write one raw line to stdin, bypassing any JSON encoding.

        This is what lets the tests send frames a real client could not
        construct: unbalanced braces, bare strings, ``NaN``.
        """
        assert self.proc.stdin is not None
        self.proc.stdin.write(payload + "\n")
        self.proc.stdin.flush()

    def send(self, message: dict[str, Any]) -> None:
        """Encode ``message`` as JSON and send it as one frame."""
        self.send_raw(json.dumps(message))

    def next_id(self) -> int:
        """Allocate a fresh JSON-RPC request id."""
        self._next_id += 1
        return self._next_id

    def wait_for(self, request_id: Any, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
        """Block until the response with ``request_id`` arrives.

        Raises:
            TimeoutError: No response arrived in time, or the server closed
                stdout first. Either is a failure, never a silent pass.
        """
        with self._lock:
            if not self._lock.wait_for(
                lambda: request_id in self._responses or self._eof, timeout=timeout
            ):
                raise TimeoutError(f"no response for id={request_id!r}")
            if request_id in self._responses:
                return self._responses[request_id]
        raise TimeoutError(f"server closed stdout before answering id={request_id!r}")

    def wait_for_null_id(self, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
        """Await the next response carrying no (or a null) id."""
        return self._unmatched.get(timeout=timeout)

    # -- protocol convenience ----------------------------------------------
    def initialize(self) -> dict[str, Any]:
        """Perform the MCP handshake and return the initialize response."""
        request_id = self.next_id()
        self.send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-stdio-client", "version": "1.0.0"},
                },
            }
        )
        response = self.wait_for(request_id)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return response

    def request(self, method: str, params: Any = None, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
        """Send a request and return its response."""
        request_id = self.next_id()
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        return self.wait_for(request_id, timeout=timeout)

    def call_tool(self, name: str, arguments: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Send a ``tools/call`` request and return its response."""
        params: dict[str, Any] = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.request("tools/call", params, **kwargs)

    def close(self) -> None:
        """Close stdin and reap the subprocess, killing it if it will not exit."""
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            # A dead pipe or a server that will not exit: kill it.
            self.proc.kill()
            self.proc.wait(timeout=5)


# Starting a server costs ~0.6 s of CPU, nearly all of it importing the MCP SDK
# and pydantic, and every test gets a fresh process of its own. Rather than share
# one, the pool starts the next few servers while the current test runs, so on
# a multi-core machine those imports overlap. A spare has been sent nothing and
# has had its stdout and stderr recorded from the start, exactly like a server
# started on demand; no test changes the environment the server inherits.
# MCP_TEST_SERVER_POOL=0 starts each server on demand.
POOL_SIZE = int(os.environ.get("MCP_TEST_SERVER_POOL", min(4, os.cpu_count() or 1)))


class ServerPool:
    """Pre-started, untouched server subprocesses, handed out one per test."""

    def __init__(self, size: int) -> None:
        """Keep ``size`` spares warming; zero means start every server on demand."""
        self.size = size
        self._spares: collections.deque[StdioClient] = collections.deque()

    def take(self) -> StdioClient:
        """The oldest spare (or a new server if none), then start its replacement."""
        client = self._spares.popleft() if self._spares else StdioClient()
        while len(self._spares) < self.size:
            self._spares.append(StdioClient())
        return client

    def close(self) -> None:
        """Shut down every spare that no test used."""
        while self._spares:
            self._spares.popleft().close()


@pytest.fixture(scope="session")
def server_pool():
    """One pool for the whole run, emptied at the end."""
    pool = ServerPool(POOL_SIZE)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def raw_client(server_pool: ServerPool):
    """A started-but-not-initialized server subprocess, used by this test alone."""
    client = server_pool.take()
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def client(raw_client: StdioClient) -> StdioClient:
    """An initialized server subprocess, ready for tools/* traffic."""
    response = raw_client.initialize()
    assert "result" in response, response
    return raw_client
