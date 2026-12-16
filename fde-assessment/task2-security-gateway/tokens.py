"""Compact HMAC-signed bearer tokens.

Format (JWT-shaped, deliberately not JWT):

    base64url(json_payload) "." base64url(hmac_sha256(secret, base64url_payload))

Why not real OAuth / JWT?

* The gateway is the only issuer *and* the only verifier, so there is no
  third party that needs to validate a signature with a public key. A
  symmetric HMAC is the right primitive for that topology and needs no key
  distribution, no JWKS endpoint, and no dependency beyond ``hmac``.
* Real JWT brings ``alg`` negotiation with it, and ``alg: none`` /
  algorithm-confusion is the single most common JWT vulnerability. This format
  has exactly one algorithm and no header field to lie in, so that class of
  attack does not exist here.
* Swapping in RS256 JWTs later means replacing ``verify()`` only; everything
  downstream of it consumes a ``Principal``.

Verification is fail-closed at every step: bad base64, bad JSON, a payload that
is not an object, a missing/invalid ``exp`` or ``iat``, a lifetime longer than
``MAX_TTL_SECONDS``, a signature mismatch, or an unrecognised role all raise
``InvalidToken``.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import time
from dataclasses import dataclass
from hashlib import sha256

# Roles are matched case-sensitively and exactly. Anything not in this set --
# "superadmin", "Admin", null, absent -- is rejected rather than mapped to a
# default, so a typo in an issuer can never silently mint a privileged token.
ADMIN_ROLE = "admin"
VIEWER_ROLE = "viewer"
KNOWN_ROLES = frozenset({ADMIN_ROLE, VIEWER_ROLE})

DEFAULT_TTL_SECONDS = 3600

# A leaked token is only as bad as its remaining lifetime. The only ways to cut
# that short are blunt (revoking the whole subject in revocation.py, or rotating
# the secret), so verify() refuses any token whose
# signed lifetime (exp - iat) exceeds a day, even one with a valid signature,
# and issue() refuses to mint one. A small allowance covers issuer/verifier
# clock skew for tokens that claim to be issued slightly in the future.
MAX_TTL_SECONDS = 24 * 3600
CLOCK_SKEW_SECONDS = 60

# A real token is ~200 characters. Anything far longer is not one of ours, and
# refusing it before hashing keeps a hostile header from costing an HMAC over
# kilobytes of input.
MAX_TOKEN_LENGTH = 4096

# There is deliberately no default secret: a fallback value committed to the
# repo is public, so anyone could forge an admin token against a gateway that
# silently used it. 32 bytes matches the HMAC-SHA256 output size.
SECRET_ENV_VAR = "GATEWAY_TOKEN_SECRET"

# Key rotation: during a rollover, tokens signed with the outgoing secret stay
# valid until they expire, while every new token is signed with the new one.
# Verification-only; nothing is ever signed with it.
PREVIOUS_SECRET_ENV_VAR = "GATEWAY_TOKEN_SECRET_PREVIOUS"
MIN_SECRET_BYTES = 32


class InvalidToken(Exception):
    """Raised for any token that cannot be trusted, for any reason."""


class SecretNotConfigured(RuntimeError):
    """``GATEWAY_TOKEN_SECRET`` is unset, empty, or shorter than ``MIN_SECRET_BYTES``."""


@dataclass(frozen=True)
class Principal:
    """A verified caller.

    Frozen so an authorization decision cannot be undermined by mutating the
    identity it was based on. Only ever produced by :func:`verify`, so holding
    one is proof the token's signature, expiry and role all checked out.
    """

    subject: str
    role: str
    expires_at: int

    @property
    def is_admin(self) -> bool:
        """Whether this principal holds the privileged role.

        An exact match against ``"admin"``. There is no hierarchy and no
        superset role: anything else is not an admin.
        """
        return self.role == ADMIN_ROLE


def get_secret() -> bytes:
    """Signing secret, from ``GATEWAY_TOKEN_SECRET``. There is no default.

    Raises:
        SecretNotConfigured: The variable is unset, empty, or shorter than
            ``MIN_SECRET_BYTES`` once UTF-8 encoded. The message never
            includes the value.
    """
    secret = os.environ.get(SECRET_ENV_VAR, "").encode("utf-8")
    if len(secret) < MIN_SECRET_BYTES:
        raise SecretNotConfigured(
            f"{SECRET_ENV_VAR} must be set to a secret of at least {MIN_SECRET_BYTES} bytes "
            "(UTF-8); refusing to sign or verify tokens without one. Generate one with: "
            "python -c 'import secrets; print(secrets.token_urlsafe(32))'"
        )
    return secret


def get_previous_secret() -> bytes | None:
    """The outgoing secret from ``GATEWAY_TOKEN_SECRET_PREVIOUS``, or ``None``.

    Held to the same minimum as the current secret: a short one would let a
    forger brute-force the "old" key and have their tokens accepted.

    Raises:
        SecretNotConfigured: The variable is set but shorter than
            ``MIN_SECRET_BYTES``. The message never includes the value.
    """
    raw = os.environ.get(PREVIOUS_SECRET_ENV_VAR, "")
    if not raw:
        return None
    previous = raw.encode("utf-8")
    if len(previous) < MIN_SECRET_BYTES:
        raise SecretNotConfigured(
            f"{PREVIOUS_SECRET_ENV_VAR} is set but shorter than {MIN_SECRET_BYTES} bytes "
            "(UTF-8); unset it or give it the full previous secret"
        )
    return previous


def verification_secrets() -> list[bytes]:
    """Every key a token may be signed with: current first, then the previous one."""
    keys = [get_secret()]
    previous = get_previous_secret()
    if previous is not None and previous != keys[0]:
        keys.append(previous)
    return keys


def _resolve_secret(secret: bytes | None) -> bytes:
    """The key to sign or verify with: ``secret`` if given, else the environment's.

    ``None`` -- and only ``None`` -- means "read GATEWAY_TOKEN_SECRET". An
    explicit key gets the same minimum length as the environment's, so no
    caller can sign with a short or empty key by passing it directly; the old
    ``secret or get_secret()`` also quietly turned ``b""`` into "use the env".

    Raises:
        SecretNotConfigured: The key is shorter than ``MIN_SECRET_BYTES``.
    """
    if secret is None:
        return get_secret()
    if len(secret) < MIN_SECRET_BYTES:
        raise SecretNotConfigured(
            f"an explicit signing secret must be at least {MIN_SECRET_BYTES} bytes"
        )
    return secret


def _b64encode(raw: bytes) -> str:
    """URL-safe base64 without ``=`` padding, so tokens stay header-safe."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    """Inverse of :func:`_b64encode`, restoring the stripped padding."""
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _sign(payload_segment: str, secret: bytes) -> str:
    """HMAC-SHA256 over the encoded payload segment.

    Signing the *encoded* segment rather than the raw JSON avoids any
    dependence on re-serialising the claims identically at verification time.
    """
    digest = hmac.new(secret, payload_segment.encode("ascii"), sha256).digest()
    return _b64encode(digest)


def issue(subject: str, role: str, ttl_seconds: int = DEFAULT_TTL_SECONDS,
          secret: bytes | None = None, issued_at: int | None = None) -> str:
    """Mint a token. Used by the test suite and the ``mint-token`` CLI."""
    if role not in KNOWN_ROLES:
        raise ValueError(f"refusing to issue a token for unknown role {role!r}")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) \
            or not 0 < ttl_seconds <= MAX_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be an int in 1..{MAX_TTL_SECONDS}, got {ttl_seconds!r}")
    now = int(time.time()) if issued_at is None else issued_at
    payload = {"sub": subject, "role": role, "iat": now, "exp": now + ttl_seconds}
    segment = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{segment}.{_sign(segment, _resolve_secret(secret))}"


def verify(token: str, secret: bytes | None = None, now: float | None = None) -> Principal:
    """Verify a token and return its ``Principal``, or raise ``InvalidToken``."""
    if not isinstance(token, str) or not token:
        raise InvalidToken("empty token")
    if len(token) > MAX_TOKEN_LENGTH:
        raise InvalidToken("token too long")
    # Tokens are base64url and '.', so ASCII only. Checked up front because
    # hmac.compare_digest raises TypeError on non-ASCII str, and Starlette
    # decodes header bytes as latin-1, so any high byte arrives as one.
    if not token.isascii():
        raise InvalidToken("token contains non-ASCII characters")

    parts = token.split(".")
    if len(parts) != 2:
        raise InvalidToken("malformed token structure")
    payload_segment, signature = parts

    # An explicit secret is the only key; otherwise the environment's current
    # secret and, during a rotation, the previous one.
    keys = [_resolve_secret(secret)] if secret is not None else verification_secrets()
    # Constant-time: a byte-by-byte compare leaks the signature one byte at a time.
    # Every key is compared, so which one matched is not visible in the timing.
    matched = False
    for key in keys:
        if hmac.compare_digest(_sign(payload_segment, key), signature):
            matched = True
    if not matched:
        raise InvalidToken("signature mismatch")

    try:
        claims = json.loads(_b64decode(payload_segment))
    except Exception as exc:  # base64 or JSON failure
        raise InvalidToken("undecodable payload") from exc
    if not isinstance(claims, dict):
        raise InvalidToken("payload is not an object")

    expires_at = claims.get("exp")
    if not isinstance(expires_at, int) or isinstance(expires_at, bool):
        raise InvalidToken("missing or non-integer exp claim")
    current = time.time() if now is None else now
    if current >= expires_at:
        raise InvalidToken("token expired")

    issued_at = claims.get("iat")
    if not isinstance(issued_at, int) or isinstance(issued_at, bool):
        raise InvalidToken("missing or non-integer iat claim")
    if issued_at > current + CLOCK_SKEW_SECONDS:
        raise InvalidToken("token issued in the future")
    if expires_at - issued_at > MAX_TTL_SECONDS:
        raise InvalidToken("token lifetime exceeds maximum")

    role = claims.get("role")
    if role not in KNOWN_ROLES:
        # Fail closed: an unknown, null or absent role is not "probably a viewer".
        raise InvalidToken(f"unrecognised role claim: {role!r}")

    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise InvalidToken("missing sub claim")

    return Principal(subject=subject, role=role, expires_at=expires_at)


def parse_authorization_header(header: str | None) -> Principal:
    """Extract and verify a principal from an ``Authorization`` header value."""
    if header is None:
        raise InvalidToken("missing Authorization header")
    parts = header.split(" ", 1)
    if len(parts) != 2:
        raise InvalidToken("malformed Authorization header")
    scheme, credentials = parts
    # RFC 7235 says the auth scheme is case-insensitive; the token is not.
    if scheme.lower() != "bearer":
        raise InvalidToken("unsupported authorization scheme")
    credentials = credentials.strip()
    if not credentials:
        raise InvalidToken("empty bearer credentials")
    return verify(credentials)


# Minting CLI. Not merely a convenience: the README's quickstart opens with
# TOKEN=$(python tokens.py viewer), so this is part of the documented path and
# is covered by tests/test_token_cli.py.
if __name__ == "__main__":
    import sys

    role = sys.argv[1] if len(sys.argv) > 1 else VIEWER_ROLE
    subject = sys.argv[2] if len(sys.argv) > 2 else f"{role}@example.com"
    try:
        token = issue(subject, role)
    except SecretNotConfigured as exc:
        sys.exit(f"tokens.py: {exc}")  # message to stderr, exit status 1, no token
    print(token)
