"""MCP security gateway: an authenticating JSON-RPC reverse proxy.

Policy
------
``tools/list``  Forwarded transparently to the downstream server, with or
                without a token. Discovery is not privileged: the tool list is
                static public metadata, and refusing it would break every
                client's bootstrap without protecting anything. (Documented
                decision; set ``GATEWAY_REQUIRE_AUTH_FOR_LIST=true`` to
                require a token for it too.)

``tools/call``  Requires a valid bearer token. If ``params.name`` starts with
                ``admin_`` the principal's role must be exactly ``admin``.
                Unauthorized calls are answered by the gateway itself; the
                downstream server is never contacted.

Anything else   Requires a valid token, then forwarded.

Error codes
-----------
==============================================  =========================  ======
Condition                                        JSON-RPC code              HTTP
==============================================  =========================  ======
Body is not valid JSON                           -32700 Parse error         400
Body is not a JSON-RPC request/batch             -32600 Invalid Request     400
``tools/call`` with missing/invalid ``name``     -32602 Invalid params      200
Missing / malformed / expired / forged token     -32002 Unauthorized        401
Valid token, insufficient role                   -32001 Unauthorized Tool   200
                                                        Call
Downstream unreachable, slow or unparseable      -32003 Upstream error      502
==============================================  =========================  ======

Authentication (*who are you*) is an HTTP-layer failure, so it gets 401 and a
``WWW-Authenticate`` header. Authorization (*you are known but may not do
this*) is an application-layer failure, so it gets a normal 200 carrying a
JSON-RPC error — which is what an MCP client is equipped to parse.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import unicodedata
import uuid
from urllib.parse import urlsplit
from contextvars import ContextVar
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from revocation import RevocationList
from tokens import (
    ADMIN_ROLE,
    InvalidToken,
    Principal,
    parse_authorization_header,
    verification_secrets,
)

logger = logging.getLogger("fde.gateway")

# Tool-name prefix marking a privileged tool. The check runs on a canonical
# form of the name (see ``_canonical_tool_name``) and is still a prefix test,
# not a substring test:
#   * "admin_reset_key"            -> privileged
#   * "Admin_Reset", "ADMIN_X"     -> privileged (case folded)
#   * " admin_reset_key"           -> privileged (whitespace removed)
#   * "\uff41dmin_x" (full-width a) -> privileged (NFKC)
#   * "ad\u200bmin_x" (zero-width)  -> privileged (format characters removed)
#   * "notadmin_reset"             -> NOT privileged (does not start with it)
#
# Erring towards "privileged" is the fail-closed direction: the worst case is
# a viewer refused a tool whose name merely looks like an admin tool. Matching
# the raw name exactly would only be safe if the downstream server also
# matched names exactly; a downstream that folds case or trims whitespace
# would turn "Admin_reset_key" into a working privilege escalation. A
# privileged tool that does not carry the prefix at all ("reset_key") is still
# out of the gateway's reach -- naming is the downstream's contract.
ADMIN_TOOL_PREFIX = "admin_"

# Correlation ids. A caller may supply X-Request-Id to join an existing trace;
# otherwise one is minted. It is echoed on every response, forwarded to the
# downstream server, and stamped on every log line for the request, so one id
# ties a client's error to the gateway log and to the downstream's. A supplied
# id is kept only if it is short and cannot forge a log line or a header.
REQUEST_ID_HEADER = "X-Request-Id"
_REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._:\-]{1,128}")
_CURRENT_REQUEST_ID: ContextVar[str] = ContextVar("request_id", default="-")


def new_request_id() -> str:
    """Mint a correlation id for one request."""
    return f"req_{uuid.uuid4().hex[:16]}"


def resolve_request_id(supplied: str | None) -> str:
    """The caller's id if it is 1-128 chars of ``[A-Za-z0-9._:-]``, else a fresh one."""
    if supplied is not None and _REQUEST_ID_PATTERN.fullmatch(supplied):
        return supplied
    return new_request_id()


def current_request_id() -> str:
    """The id of the request being handled, or ``"-"`` outside one."""
    return _CURRENT_REQUEST_ID.get()


UNAUTHENTICATED_METHODS = frozenset({"tools/list"})


def env_int(name: str, default: int, *, minimum: int = 1) -> int:
    """Read an integer setting from the environment, refusing values that cannot work.

    A bare ``int(os.environ.get(...))`` accepted ``0`` and negatives:
    ``GATEWAY_MAX_BODY_BYTES=0`` turned every request into a 413 and
    ``GATEWAY_MAX_BATCH_SIZE=0`` every batch, with nothing in the log to say
    why. A non-integer crashed the import with a ``ValueError`` that did not
    name the variable. An empty value counts as unset.

    Raises:
        ValueError: The value is not an integer, or is below ``minimum``.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}, got {raw!r}")
    return value


def env_seconds(name: str, default: float) -> float:
    """Read a duration in seconds from the environment, refusing values that cannot work.

    Zero fails every downstream call before it starts, a negative value means
    nothing, and NaN or infinity would mean no deadline at all, which is how a
    hung downstream ties up a gateway worker. An empty value counts as unset.

    Raises:
        ValueError: The value is not a finite number above zero.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number of seconds, got {raw!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number of seconds above 0, got {raw!r}")
    return value


_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})


def env_flag(name: str, default: bool) -> bool:
    """Read a boolean setting from the environment.

    Accepts 1/true/yes/on and 0/false/no/off in any case. Anything else is
    refused rather than read as false: for a security switch, a typo such as
    ``ture`` silently meaning "off" is the dangerous direction. An empty value
    counts as unset.

    Raises:
        ValueError: The value is not one of the accepted words.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE_WORDS:
        return True
    if raw in _FALSE_WORDS:
        return False
    raise ValueError(f"{name} must be one of true/false, yes/no, on/off or 1/0, got {raw!r}")


# Whether tools/list needs a token too. Off by default (see the module docstring).
REQUIRE_AUTH_FOR_LIST = env_flag("GATEWAY_REQUIRE_AUTH_FOR_LIST", False)

# Resource limits. Without these the gateway will happily buffer an arbitrarily
# large body into memory and authorize an arbitrarily long batch -- one
# unauthenticated request is then enough to exhaust a worker.
MAX_BODY_BYTES = env_int("GATEWAY_MAX_BODY_BYTES", 1024 * 1024)
MAX_BATCH_SIZE = env_int("GATEWAY_MAX_BATCH_SIZE", 100)

# Bound the downstream connection pool so a burst cannot exhaust file
# descriptors, and so backpressure surfaces as queuing rather than collapse.
MAX_DOWNSTREAM_CONNECTIONS = env_int("GATEWAY_MAX_CONNECTIONS", 100)
MAX_KEEPALIVE_CONNECTIONS = env_int("GATEWAY_MAX_KEEPALIVE", 20, minimum=0)

PAYLOAD_TOO_LARGE = -32600
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
INVALID_PARAMS = -32602
UNAUTHORIZED_TOOL_CALL = -32001
UNAUTHENTICATED = -32002
UPSTREAM_ERROR = -32003

DEFAULT_DOWNSTREAM_URL = "http://127.0.0.1:9001/mcp"
DEFAULT_TIMEOUT_SECONDS = 5.0
# Deadline for each downstream call; past it the client gets a prompt 502.
DOWNSTREAM_TIMEOUT_SECONDS = env_seconds("GATEWAY_DOWNSTREAM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)


# --------------------------------------------------------------------------
# JSON-RPC helpers
# --------------------------------------------------------------------------
def error_response(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    """Build a JSON-RPC error object, omitting ``data`` when there is none."""
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _extract_id(message: Any) -> Any:
    """Recover a JSON-RPC id from a possibly-malformed message."""
    if isinstance(message, dict):
        value = message.get("id")
        if isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool)):
            return value
    return None


def _reject_constant(name: str) -> Any:
    """``parse_constant`` hook: NaN, Infinity and -Infinity are not JSON."""
    raise ValueError(f"{name} is not valid JSON")


def parse_request_body(raw: bytes) -> Any:
    """Decode a request body, raising ``ValueError`` for anything not forwardable.

    Three inputs that ``json.loads`` alone lets through, or fails on with
    something other than ``ValueError``, would otherwise surface as a plain 500:

    * deep nesting (``[[[[...``), which raises ``RecursionError``;
    * ``NaN`` / ``Infinity``, which Python accepts but httpx refuses to encode
      when forwarding (``allow_nan=False``);
    * lone surrogates (``"\\ud800"``), which decode to a ``str`` that cannot be
      encoded as UTF-8 on the way downstream.

    The round trip below encodes the payload exactly as httpx will, so anything
    that cannot be forwarded fails here, as a parse error.
    """
    try:
        payload = json.loads(raw, parse_constant=_reject_constant)
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except RecursionError as exc:
        raise ValueError("JSON nested too deeply") from exc
    except UnicodeError as exc:
        raise ValueError("JSON string is not valid Unicode") from exc
    return payload


CHALLENGE = 'Bearer realm="mcp-gateway"'


def _presents_bearer_token(header: str | None) -> bool:
    """Whether ``header`` carries a non-empty bearer credential.

    RFC 6750 section 3.1 separates the two 401 cases. A request with no
    credentials (or a scheme this server does not use) gets a bare challenge,
    so the client knows to authenticate. A bearer token that fails
    verification gets ``error="invalid_token"``, so the client knows to
    refresh or re-mint it instead of retrying the same one.
    """
    if not header:
        return False
    scheme, _, credentials = header.partition(" ")
    return scheme.lower() == "bearer" and bool(credentials.strip())


def www_authenticate(header: str | None) -> str:
    """The ``WWW-Authenticate`` value for a 401 caused by ``header``."""
    if _presents_bearer_token(header):
        return f'{CHALLENGE}, error="invalid_token"'
    return CHALLENGE


def _is_notification(message: dict[str, Any]) -> bool:
    """Whether ``message`` is a JSON-RPC notification: a request with no ``id``.

    JSON-RPC 2.0 forbids answering notifications, and MCP's Streamable HTTP
    transport acknowledges a POST of only notifications with HTTP 202 and an
    empty body. ``"id": null`` is still a request, so presence is what counts.
    """
    return "id" not in message


def _looks_like_request(message: Any) -> bool:
    """Whether ``message`` is structurally a JSON-RPC 2.0 request.

    Checked before authorization so a malformed envelope is rejected as an
    invalid request rather than being probed for a ``method`` it may not have.
    """
    return (
        isinstance(message, dict)
        and message.get("jsonrpc") == "2.0"
        and isinstance(message.get("method"), str)
    )


def _canonical_tool_name(tool_name: str) -> str:
    """``tool_name`` as a lenient downstream might read it, for the privilege check only.

    NFKC folds compatibility forms (full-width letters, ligatures) to ASCII;
    format characters (Unicode category Cf: zero-width spaces and joiners,
    bidi controls, BOM) and whitespace are removed; then the result is
    case-folded. The forwarded request still carries the name unchanged.
    """
    normalized = unicodedata.normalize("NFKC", tool_name)
    visible = "".join(
        ch for ch in normalized if not ch.isspace() and unicodedata.category(ch) != "Cf"
    )
    return visible.casefold()


def _is_privileged(tool_name: str) -> bool:
    """Whether the canonical form of ``tool_name`` starts with ``admin_``.

    A prefix test, never a substring test, so "notadmin_reset" is not
    privileged. Case, whitespace, invisible-character and full-width variants
    of the prefix are all privileged; see ``ADMIN_TOOL_PREFIX``.
    """
    return _canonical_tool_name(tool_name).startswith(ADMIN_TOOL_PREFIX)


# --------------------------------------------------------------------------
# Authorization
# --------------------------------------------------------------------------
class BodyTooLarge(Exception):
    """The request body exceeded :data:`MAX_BODY_BYTES`."""


async def read_capped_body(request: Request, limit: int = MAX_BODY_BYTES) -> bytes:
    """Read the body, refusing to buffer more than ``limit`` bytes.

    Two checks, because either alone is insufficient. The ``Content-Length``
    header is rejected up front so an oversized request costs nothing, but a
    chunked request has no such header and a malicious one can understate it --
    so the streamed read is capped independently and stops the moment the cap is
    passed, rather than after the whole body has been buffered.

    Raises:
        BodyTooLarge: The body is, or claims to be, larger than ``limit``.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise BodyTooLarge(declared)
        except ValueError:
            raise BodyTooLarge("invalid content-length") from None

    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise BodyTooLarge(str(size))
        chunks.append(chunk)
    return b"".join(chunks)


class Denied(Exception):
    """A per-message authorization decision to deny."""

    def __init__(self, code: int, message: str, http_status: int, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.data = data


def authorize(message: dict[str, Any], principal: Principal | None,
              auth_failure: str | None, require_auth_for_list: bool | None = None) -> None:
    """Raise ``Denied`` if ``message`` must not reach the downstream server.

    ``principal`` is ``None`` when no usable token was presented; in that case
    ``auth_failure`` explains why, for the log and for the client.
    ``require_auth_for_list`` defaults to ``REQUIRE_AUTH_FOR_LIST``.
    """
    method = message.get("method")

    if require_auth_for_list is None:
        require_auth_for_list = REQUIRE_AUTH_FOR_LIST
    needs_auth = require_auth_for_list or method not in UNAUTHENTICATED_METHODS
    if needs_auth and principal is None:
        raise Denied(
            UNAUTHENTICATED,
            "Unauthorized",
            401,
            {"reason": auth_failure or "no credentials presented"},
        )

    if method != "tools/call":
        return

    params = message.get("params")
    if not isinstance(params, dict):
        raise Denied(INVALID_PARAMS, "Invalid params: params must be an object", 200)

    name = params.get("name")
    # Guard the exact "undefined.startsWith" crash: an absent or non-string
    # name is an invalid request, never a permitted one.
    if not isinstance(name, str) or not name:
        raise Denied(
            INVALID_PARAMS,
            "Invalid params: 'name' must be a non-empty string",
            200,
            {"received": None if name is None else type(name).__name__},
        )

    if _is_privileged(name) and (principal is None or principal.role != ADMIN_ROLE):
        # %r, not %s: the tool name is attacker-controlled, and a raw "\n"
        # in it would let a caller forge extra lines in the security log.
        logger.warning(
            "request_id=%s blocked privileged tool call name=%r subject=%r role=%r",
            current_request_id(),
            name,
            getattr(principal, "subject", None),
            getattr(principal, "role", None),
        )
        raise Denied(
            UNAUTHORIZED_TOOL_CALL,
            "Unauthorized Tool Call",
            200,
            {"tool": name, "required_role": ADMIN_ROLE},
        )


def validate_downstream_url(url: str) -> str:
    """Return ``url`` if it is an absolute http(s) URL with a host.

    Without this a value such as ``localhost:9001/mcp`` (no scheme) loaded
    fine and then turned every forwarded request into a 502, with nothing at
    startup to say why. The error names the setting but never echoes the
    value, which may carry credentials.

    Raises:
        ValueError: The URL is not http or https, or has no host.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(
            "DOWNSTREAM_URL must be an absolute http:// or https:// URL with a host "
            f"(got scheme {parts.scheme!r}, host {'present' if parts.hostname else 'missing'})"
        )
    return url


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------
def create_app(
    downstream_url: str | None = None,
    client: httpx.AsyncClient | None = None,
    timeout_seconds: float = DOWNSTREAM_TIMEOUT_SECONDS,
    max_body_bytes: int = MAX_BODY_BYTES,
    max_batch_size: int = MAX_BATCH_SIZE,
    require_auth_for_list: bool | None = None,
    revocation_file: str | None = None,
) -> FastAPI:
    """Build the gateway.

    ``client`` is injectable so the tests can wire the gateway straight to the
    downstream ASGI app without binding a port. ``require_auth_for_list``
    defaults to ``GATEWAY_REQUIRE_AUTH_FOR_LIST``, and ``revocation_file`` to
    ``GATEWAY_REVOCATION_FILE`` (see ``revocation.py``).
    """
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Refuse to start without a signing secret, then own an httpx client
        for the app's lifetime, unless one was injected.

        The secret is checked here rather than in ``create_app`` because the
        module-level ``app`` is built at import time; checking at startup makes
        uvicorn exit instead of serving, without breaking a plain import.

        Raises:
            SecretNotConfigured: ``GATEWAY_TOKEN_SECRET`` is missing or too short,
                or ``GATEWAY_TOKEN_SECRET_PREVIOUS`` is set but too short.
            OSError: A revocation file is configured but cannot be read.
        """
        verification_secrets()
        # Loaded here, not in create_app, for the same reason as the secret: a
        # missing file stops uvicorn without breaking a plain import.
        app.state.revocations = (
            RevocationList(revocation_file) if revocation_file else RevocationList.from_env()
        )
        if app.state.client is None:
            app.state.client = httpx.AsyncClient(
                timeout=app.state.timeout_seconds,
                limits=httpx.Limits(
                    max_connections=MAX_DOWNSTREAM_CONNECTIONS,
                    max_keepalive_connections=MAX_KEEPALIVE_CONNECTIONS,
                ),
            )
        try:
            yield
        finally:
            # Only close a client we own; an injected one belongs to the caller.
            if app.state.injected_client is None and app.state.client is not None:
                await app.state.client.aclose()

    # No /docs, /redoc or /openapi.json: an unauthenticated schema endpoint
    # would advertise the gateway's surface to anyone, and no client needs it.
    app = FastAPI(
        title="MCP security gateway",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # An empty DOWNSTREAM_URL counts as unset, like the other settings.
    app.state.downstream_url = validate_downstream_url(
        downstream_url or os.environ.get("DOWNSTREAM_URL", "").strip() or DEFAULT_DOWNSTREAM_URL
    )
    app.state.timeout_seconds = timeout_seconds
    app.state.injected_client = client
    app.state.client = client
    app.state.max_body_bytes = max_body_bytes
    app.state.max_batch_size = max_batch_size
    app.state.revocations = None
    app.state.require_auth_for_list = (
        REQUIRE_AUTH_FOR_LIST if require_auth_for_list is None else require_auth_for_list
    )

    @app.middleware("http")
    async def correlate(request: Request, call_next):
        """Bind a request id for the duration of the request and echo it on the response.

        Every response gets it, including 401s, 413s and parse errors that
        return before any handler logic runs.
        """
        request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
        token = _CURRENT_REQUEST_ID.set(request_id)
        try:
            response = await call_next(request)
        finally:
            _CURRENT_REQUEST_ID.reset(token)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response

    @app.get("/healthz")
    async def healthz():
        """Liveness probe. Does not touch the downstream server."""
        return {"status": "ok"}

    @app.post("/mcp")
    async def mcp(request: Request):
        """Authenticate, authorize each message, forward what is permitted.

        Handles single requests and batches through one code path: a batch is
        just a list of messages, each authorized independently, with the
        locally-rejected results merged back into the downstream responses.
        """
        try:
            raw = await read_capped_body(request, app.state.max_body_bytes)
        except BodyTooLarge as exc:
            logger.warning("request_id=%s rejected oversized body: %s", current_request_id(), exc)
            return JSONResponse(
                error_response(
                    None, PAYLOAD_TOO_LARGE, "Invalid Request: payload too large",
                    {"max_bytes": app.state.max_body_bytes},
                ),
                status_code=413,
            )
        try:
            payload = parse_request_body(raw)
        except ValueError:
            return JSONResponse(error_response(None, PARSE_ERROR, "Parse error"), status_code=400)

        # Authenticate once per HTTP request; the token is a property of the
        # connection, not of an individual message in a batch.
        principal: Principal | None = None
        auth_failure: str | None = None
        auth_header = request.headers.get("authorization")
        try:
            principal = parse_authorization_header(auth_header)
        except InvalidToken as exc:
            auth_failure = str(exc)
        revocations: RevocationList | None = app.state.revocations
        if principal is not None and revocations is not None \
                and revocations.is_revoked(principal.subject):
            logger.warning(
                "request_id=%s refused revoked subject=%r", current_request_id(), principal.subject
            )
            principal, auth_failure = None, "token revoked"

        is_batch = isinstance(payload, list)
        messages = payload if is_batch else [payload]

        if is_batch and not messages:
            return JSONResponse(
                error_response(None, INVALID_REQUEST, "Invalid Request: empty batch"),
                status_code=400,
            )

        if is_batch and len(messages) > app.state.max_batch_size:
            # Authorization is per message, so an unbounded batch is unbounded
            # work for one request. Refuse rather than degrade.
            logger.warning(
                "request_id=%s rejected oversized batch of %d", current_request_id(), len(messages)
            )
            return JSONResponse(
                error_response(
                    None, PAYLOAD_TOO_LARGE, "Invalid Request: batch too large",
                    {"max_batch_size": app.state.max_batch_size, "received": len(messages)},
                ),
                status_code=413,
            )

        forward: list[dict[str, Any]] = []
        local_responses: list[dict[str, Any]] = []
        http_status = 200

        for message in messages:
            if not _looks_like_request(message):
                local_responses.append(
                    error_response(_extract_id(message), INVALID_REQUEST, "Invalid Request")
                )
                if not is_batch:
                    http_status = 400
                continue
            try:
                # Each sub-call in a batch is authorized independently.
                authorize(message, principal, auth_failure, app.state.require_auth_for_list)
            except Denied as denied:
                local_responses.append(
                    error_response(message.get("id"), denied.code, denied.message, denied.data)
                )
                if not is_batch:
                    http_status = denied.http_status
                continue
            forward.append(message)

        headers = {}
        if http_status == 401:
            headers["WWW-Authenticate"] = www_authenticate(auth_header)

        if not forward:
            body: Any = local_responses if is_batch else (local_responses[0] if local_responses else [])
            return JSONResponse(body, status_code=http_status, headers=headers)

        try:
            upstream = await _forward(app, forward if is_batch else forward[0])
            if upstream is _NO_CONTENT and not all(_is_notification(m) for m in forward):
                # A request with an id must be answered; silence is a broken server.
                raise _UpstreamFailure(
                    "invalid_response", "downstream sent no body for a request that needs one"
                )
        except _UpstreamFailure as failure:
            # One sanitized error. The upstream's own body never reaches the client.
            logger.error(
                "request_id=%s downstream failure: %s", current_request_id(), failure.internal_detail
            )
            errors = [
                error_response(message.get("id"), UPSTREAM_ERROR, "Upstream server error",
                               {"reason": failure.public_reason})
                for message in forward
            ]
            body = local_responses + errors if is_batch else errors[0]
            return JSONResponse(body, status_code=502)

        if upstream is _NO_CONTENT:
            # Only notifications were forwarded and none of them gets an answer.
            # Locally rejected messages in the same batch still do.
            if is_batch and local_responses:
                return JSONResponse(local_responses, status_code=200)
            return Response(status_code=202)

        if is_batch:
            upstream_list = upstream if isinstance(upstream, list) else [upstream]
            return JSONResponse(local_responses + upstream_list, status_code=200)
        return JSONResponse(upstream, status_code=200)

    return app


class _UpstreamFailure(Exception):
    """A downstream call that failed, split into what may and may not be shared.

    ``public_reason`` is a fixed enum value safe to return to the client;
    ``internal_detail`` carries the status code, exception text or response
    body and goes only to the gateway's log. Keeping them as separate fields
    is what makes it hard to leak the second by accident.
    """

    def __init__(self, public_reason: str, internal_detail: str) -> None:
        super().__init__(public_reason)
        self.public_reason = public_reason
        self.internal_detail = internal_detail


# Returned by ``_forward`` when the downstream acknowledged without a body.
_NO_CONTENT = object()


async def _forward(app: FastAPI, payload: Any) -> Any:
    """POST ``payload`` downstream and return its decoded JSON-RPC body.

    Returns ``_NO_CONTENT`` for a 202/204 or an empty (or ``null``) body, which
    is how an MCP server acknowledges notifications. The caller decides
    whether that is acceptable for what it forwarded.
    """
    client: httpx.AsyncClient = app.state.client
    try:
        response = await client.post(
            app.state.downstream_url,
            json=payload,
            timeout=app.state.timeout_seconds,
            headers={REQUEST_ID_HEADER: current_request_id()},
        )
    except httpx.TimeoutException as exc:
        raise _UpstreamFailure("timeout", f"{type(exc).__name__}: {exc}") from exc
    except httpx.HTTPError as exc:
        raise _UpstreamFailure("unreachable", f"{type(exc).__name__}: {exc}") from exc

    if response.status_code >= 400:
        # Deliberately does not include response.text: upstream error bodies
        # routinely carry stack traces and internal hostnames.
        raise _UpstreamFailure(
            "bad_status", f"downstream returned {response.status_code}: {response.text[:500]!r}"
        )
    if response.status_code in (202, 204) or not response.content.strip():
        return _NO_CONTENT
    try:
        body = response.json()
    except ValueError as exc:
        raise _UpstreamFailure("invalid_response", f"undecodable body: {response.text[:200]!r}") from exc
    if body is None:
        return _NO_CONTENT
    return sanitize_upstream_body(body)


# Canonical messages for the JSON-RPC 2.0 pre-defined error codes. A
# downstream that answers HTTP 200 with an ``error`` object still gets its
# ``message`` replaced by one of these, because MCP servers routinely put the
# exception text -- or a whole traceback -- into ``message`` and ``data``.
_CANONICAL_ERROR_MESSAGES = {
    -32700: "Parse error",
    -32600: "Invalid Request",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32603: "Internal error",
}


def _canonical_message(code: Any) -> str:
    """The fixed client-facing message for a JSON-RPC error ``code``."""
    if code in _CANONICAL_ERROR_MESSAGES:
        return _CANONICAL_ERROR_MESSAGES[code]
    if isinstance(code, int) and -32099 <= code <= -32000:
        return "Server error"
    return "Upstream error"


def _sanitize_message(message: Any) -> Any:
    """Return ``message`` with any ``error`` object reduced to code + canonical text.

    ``code`` and ``id`` are kept so clients can still branch on the error;
    ``message`` is replaced and ``data`` dropped. The original goes to the log.
    A ``result`` is application data and passes through untouched.
    """
    if not isinstance(message, dict) or not isinstance(message.get("error"), dict):
        return message
    error = message["error"]
    code = error.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        code = -32603
    logger.warning(
        "request_id=%s sanitized downstream error id=%r original=%r",
        current_request_id(), message.get("id"), error,
    )
    return {**message, "error": {"code": code, "message": _canonical_message(code)}}


def sanitize_upstream_body(body: Any) -> Any:
    """Sanitize every JSON-RPC error object in a single or batch response."""
    if isinstance(body, list):
        return [_sanitize_message(item) for item in body]
    return _sanitize_message(body)


def __getattr__(name: str):
    """Build the default application the first time ``app`` is read.

    ``uvicorn gateway:app`` needs a module attribute, but building the
    application at import time made a plain ``import gateway`` do real work:
    it read the environment, built a default tenant registry. Anything that
    imported this module for :func:`create_app` -- every test, the benchmarks --
    paid for an application it never used, and once the configuration started
    validating itself a bad environment variable raised during *import* rather
    than at startup, which is a much harder error to place.

    PEP 562 lets the attribute exist without the import performing the work. The
    instance is cached in module globals on first access, so this runs once and
    every later lookup is an ordinary attribute read.

    Args:
        name: Attribute being looked up.

    Returns:
        The default application, for ``app``.

    Raises:
        AttributeError: Any other attribute name.
    """
    if name == "app":
        instance = create_app()
        globals()["app"] = instance
        return instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
