"""LLM Gateway with a streaming PII-redaction guardrail.

``POST /v1/generate`` proxies a prompt to the configured provider and streams
the response back with emails, SSNs, and card numbers replaced by
``[REDACTED]`` -- correctly even when a pattern straddles chunk boundaries.

Response framing is ``text/plain`` chunked transfer. The redaction layer is
independent of framing; SSE would only change how the same emitted strings are
wrapped.

Mid-stream failures
-------------------
Once the first byte is sent the status code is committed, so an upstream
failure cannot become a 502. The gateway instead flushes whatever is safely
redacted, appends one sanitized sentinel line, and closes the connection:

    \\n[gateway-error] upstream_stream_failed\\n

That is a clean close, not a hang, and it carries no provider detail.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from providers import ProviderRefused, UpstreamStreamError, provider_from_env
from redactor import DEFAULT_MAX_HOLD, StreamRedactor

logger = logging.getLogger("fde.pii_gateway")

ERROR_SENTINEL = "\n[gateway-error] upstream_stream_failed\n"

# Header a caller may set to join this request to their own trace; generated
# when absent. Echoed on the response and stamped on every log line, so a user
# quoting an id from a truncated stream leads an operator straight to the cause.
REQUEST_ID_HEADER = "X-Request-Id"


# A caller-supplied id is echoed in a response header and written into every
# log line for the request, so it is accepted only if it is short and made of
# characters that cannot break either: no CR/LF (forged log lines), no spaces,
# nothing outside ASCII. Anything else is replaced, not rejected -- a bad trace
# header is no reason to fail the user's request.
MAX_REQUEST_ID_LENGTH = 128
_REQUEST_ID_PATTERN = re.compile(rf"[A-Za-z0-9._:\-]{{1,{MAX_REQUEST_ID_LENGTH}}}")


def new_request_id() -> str:
    """Mint a correlation id for one request."""
    return f"req_{uuid.uuid4().hex[:16]}"


def resolve_request_id(supplied: str | None) -> str:
    """The caller's ``X-Request-Id`` if it is safe to log and echo, else a fresh one.

    Safe means 1..``MAX_REQUEST_ID_LENGTH`` characters drawn from ASCII
    letters, digits and ``. _ : -`` -- enough for UUIDs, W3C trace ids and
    most vendors' request ids.
    """
    if supplied is not None and _REQUEST_ID_PATTERN.fullmatch(supplied):
        return supplied
    return new_request_id()


# Optional shared-secret auth for /v1/generate, in the same X-API-Key header
# the Task 4 gateway uses. Unset means open, which suits local development and
# the test suite, and is logged loudly at startup: an open gateway lets anyone
# who can reach it spend the upstream provider's budget.
API_KEY_ENV_VAR = "PII_GATEWAY_API_KEY"
API_KEY_HEADER = "X-API-Key"


class _Unauthorized(Exception):
    """Raised by the auth dependency; rendered as a 401 by a handler in ``create_app``."""


class GenerateRequest(BaseModel):
    """Request body for ``POST /v1/generate``.

    The upper bound on ``prompt`` is a rejection, not a truncation: an
    oversized prompt gets a 422 rather than being silently clipped.
    """

    prompt: str = Field(min_length=1, max_length=100_000)


async def redacted_stream(
    source: AsyncIterator[str],
    max_hold: int = DEFAULT_MAX_HOLD,
    request_id: str | None = None,
) -> AsyncIterator[bytes]:
    """Redact ``source`` and encode for the wire.

    Encoding happens here, after redaction, on complete ``str`` values. That
    ordering is what makes multi-byte text safe: the redactor never sees half a
    UTF-8 sequence, and a chunk boundary can never fall inside a character.
    """
    redactor = StreamRedactor(max_hold=max_hold)
    failed = False
    try:
        try:
            async for chunk in source:
                emitted = redactor.feed(chunk)
                if emitted:
                    yield emitted.encode("utf-8")
        except UpstreamStreamError as exc:
            failed = True
            logger.error("request_id=%s upstream stream failed: %s", request_id, exc)
        except Exception as exc:  # noqa: BLE001 - anything at all, sanitized below
            failed = True
            logger.exception(
                "request_id=%s unexpected upstream failure: %s", request_id, type(exc).__name__
            )
        # The held-back tail is redacted and flushed even on upstream failure;
        # dropping it would silently truncate every stream that errors. On
        # failure the redactor also masks a half-received card number or email
        # rather than flushing the fragment verbatim. The flush is
        # deliberately *not* in a ``finally``: when the client disconnects the
        # generator is closed with GeneratorExit, there is nobody left to send
        # to, and yielding there raises "async generator ignored GeneratorExit".
        tail = redactor.close(truncated=failed)
        if tail:
            yield tail.encode("utf-8")
        if failed:
            yield ERROR_SENTINEL.encode("utf-8")
    finally:
        # Release the provider's connection now, on every exit path, rather
        # than whenever the abandoned generator happens to be collected.
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            await aclose()


async def _resume(head: list[str], rest: AsyncIterator[str]) -> AsyncIterator[str]:
    """Re-attach the already-received first chunk(s) to the rest of the stream.

    Closes ``rest`` on the way out, so a client disconnect still releases the
    provider's connection promptly rather than whenever it is collected.
    """
    try:
        for chunk in head:
            yield chunk
        async for chunk in rest:
            yield chunk
    finally:
        aclose = getattr(rest, "aclose", None)
        if aclose is not None:
            await aclose()


def create_app(provider=None, max_hold: int = DEFAULT_MAX_HOLD,
               api_key: str | None = None) -> FastAPI:
    """Build the gateway application.

    Args:
        provider: Upstream provider. Injectable so tests can script exact
            chunk boundaries; defaults to the one named by ``LLM_PROVIDER``.
        max_hold: Passed through to the redactor as the split-width guarantee.
        api_key: Required ``X-API-Key`` value for ``/v1/generate``. Defaults
            to ``PII_GATEWAY_API_KEY``; when neither is set the endpoint is
            open and a warning is logged.
    """
    # No /docs, /redoc or /openapi.json: they are unauthenticated and serve
    # nothing a gateway client needs.
    app = FastAPI(
        title="LLM gateway with PII redaction",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.provider = provider or provider_from_env()
    app.state.max_hold = max_hold
    configured_key = api_key if api_key is not None else os.environ.get(API_KEY_ENV_VAR, "")
    app.state.api_key = configured_key.encode("utf-8") if configured_key else None
    if app.state.api_key is None:
        logger.warning(
            "%s is not set: /v1/generate accepts unauthenticated requests", API_KEY_ENV_VAR
        )

    async def require_api_key(http_request: Request) -> None:
        """Resolve the request id, then enforce the API key if one is configured.

        A dependency rather than a check inside the handler so it runs before
        body validation: an unauthenticated caller gets a 401, not a 422 that
        describes the request schema.
        """
        http_request.state.request_id = resolve_request_id(
            http_request.headers.get(REQUEST_ID_HEADER)
        )
        expected = app.state.api_key
        if expected is None:
            return
        supplied = http_request.headers.get(API_KEY_HEADER, "").encode("utf-8")
        # Bytes, so a non-ASCII header value is a mismatch rather than the
        # TypeError hmac.compare_digest raises for non-ASCII str.
        if not hmac.compare_digest(supplied, expected):
            raise _Unauthorized()

    @app.exception_handler(_Unauthorized)
    async def unauthorized(http_request: Request, exc: _Unauthorized) -> JSONResponse:
        """Render a missing or wrong API key as a 401 carrying the request id."""
        request_id = http_request.state.request_id
        logger.warning("request_id=%s rejected: missing or invalid API key", request_id)
        return JSONResponse(
            {
                "error": {
                    "type": "unauthorized",
                    "message": "Missing or invalid API key",
                    "request_id": request_id,
                }
            },
            status_code=401,
            headers={REQUEST_ID_HEADER: request_id, "WWW-Authenticate": API_KEY_HEADER},
        )

    @app.get("/healthz")
    async def healthz():
        """Liveness probe, naming the active provider."""
        return {"status": "ok", "provider": type(app.state.provider).__name__}

    @app.post("/v1/generate", dependencies=[Depends(require_api_key)])
    async def generate(request: GenerateRequest, http_request: Request):
        """Proxy a prompt upstream and stream the redacted response back.

        The first chunk is awaited before the response starts, so a provider
        that fails *before* producing anything gets a real 502. Once streaming
        has begun the status is committed, so mid-stream failures are handled
        inside :func:`redacted_stream` instead.
        """
        request_id = http_request.state.request_id
        # Wait for the first chunk before committing a status. Provider
        # streams are async generators, so a missing API key or a refused
        # connection only surfaces on the first iteration; without this the
        # 502 below never fired and the client got a 200 holding nothing but
        # the error sentinel.
        head: list[str] = []
        try:
            source = app.state.provider.stream(request.prompt)
            try:
                head.append(await anext(source))
            except StopAsyncIteration:
                pass  # an empty response is still a successful one
        except ProviderRefused:
            # Declined before any text: a decision about this prompt, not an
            # outage, so not a 502 (which would page whoever watches upstream
            # health) and not worth a retry.
            logger.warning("request_id=%s provider declined the request", request_id)
            return JSONResponse(
                {
                    "error": {
                        "type": "request_refused",
                        "message": "The model declined this request",
                        "request_id": request_id,
                    }
                },
                status_code=422,
                headers={REQUEST_ID_HEADER: request_id},
            )
        except Exception as exc:  # noqa: BLE001 - logged here, sanitized below
            # Failed before any bytes were sent, so a real status code is still
            # available. Only the exception type is logged for unexpected
            # failures, matching the mid-stream path.
            if isinstance(exc, UpstreamStreamError):
                logger.error("request_id=%s provider unavailable: %s", request_id, exc)
            else:
                logger.exception(
                    "request_id=%s provider failed before streaming: %s",
                    request_id,
                    type(exc).__name__,
                )
            return JSONResponse(
                {
                    "error": {
                        "type": "upstream_unavailable",
                        "message": "Upstream provider error",
                        "request_id": request_id,
                    }
                },
                status_code=502,
                headers={REQUEST_ID_HEADER: request_id},
            )
        return StreamingResponse(
            redacted_stream(
                _resume(head, source), max_hold=app.state.max_hold, request_id=request_id
            ),
            media_type="text/plain; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                REQUEST_ID_HEADER: request_id,
            },
        )

    return app


def __getattr__(name: str):
    """Build the default application the first time ``app`` is read.

    ``uvicorn app:app`` needs a module attribute, but building the
    application at import time made a plain ``import app`` do real work:
    it read the environment, built a default tenant registry and selected an upstream provider. Anything that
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


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run(create_app(), host="127.0.0.1", port=int(os.environ.get("PORT", "8000")))
