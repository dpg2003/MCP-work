"""Unit tests for the signed-token scheme itself."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

import tokens
from conftest import MISSING_OR_SHORT_SECRETS, OLD_PUBLIC_DEFAULT_SECRET, PROJECT_ROOT, set_secret

SECRET = b"unit-test-secret-for-token-unit-tests"  # >= MIN_SECRET_BYTES


def test_round_trip():
    """A minted token verifies back to the same subject and role."""
    principal = tokens.verify(tokens.issue("a@b.c", "admin", secret=SECRET), secret=SECRET)
    assert principal.subject == "a@b.c"
    assert principal.role == "admin"
    assert principal.is_admin


def test_viewer_is_not_admin():
    """The privilege check is a property of the verified principal, not of the caller's request."""
    principal = tokens.verify(tokens.issue("a@b.c", "viewer", secret=SECRET), secret=SECRET)
    assert not principal.is_admin


def test_refuses_to_issue_an_unknown_role():
    """Issuance is fail-closed too: a typo in a role name cannot mint a token the verifier will later have to judge."""
    with pytest.raises(ValueError):
        tokens.issue("a@b.c", "superadmin", secret=SECRET)


def test_expiry_boundary_is_exclusive():
    """A token is valid up to but not at its exp, so the boundary cannot be argued either way."""
    token = tokens.issue("a@b.c", "admin", ttl_seconds=100, secret=SECRET, issued_at=1_000)
    assert tokens.verify(token, secret=SECRET, now=1_099).role == "admin"
    with pytest.raises(tokens.InvalidToken):
        tokens.verify(token, secret=SECRET, now=1_100)


@pytest.mark.parametrize(
    "token",
    ["", "abc", "a.b.c", "....", "!!!.???", "eyJ9.x", ".", "a."],
)
def test_structurally_broken_tokens_raise(token):
    """Eight malformed shapes that must all raise rather than partially parse."""
    with pytest.raises(tokens.InvalidToken):
        tokens.verify(token, secret=SECRET)


def test_wrong_secret_raises():
    """A correctly-shaped token signed with another key is rejected, which is the whole point of the signature."""
    token = tokens.issue("a@b.c", "admin", secret=SECRET)
    with pytest.raises(tokens.InvalidToken):
        tokens.verify(token, secret=b"a-different-secret-of-sufficient-length")


def test_header_parsing_requires_bearer_scheme():
    """A wrong scheme and an absent header are both rejected before any signature work happens."""
    with pytest.raises(tokens.InvalidToken):
        tokens.parse_authorization_header("Basic abc")
    with pytest.raises(tokens.InvalidToken):
        tokens.parse_authorization_header(None)


# --------------------------------------------------------------------------
# The signing secret: required, at least MIN_SECRET_BYTES, no default
# --------------------------------------------------------------------------
@MISSING_OR_SHORT_SECRETS
def test_missing_or_short_secret_is_refused(monkeypatch, secret_value):
    """Unset, empty and 31-byte secrets all raise, and the error never echoes the value."""
    set_secret(monkeypatch, secret_value)
    with pytest.raises(tokens.SecretNotConfigured) as excinfo:
        tokens.get_secret()
    message = str(excinfo.value)
    assert "GATEWAY_TOKEN_SECRET" in message
    assert str(tokens.MIN_SECRET_BYTES) in message
    if secret_value:
        assert secret_value not in message


@MISSING_OR_SHORT_SECRETS
def test_issue_and_verify_refuse_to_fall_back_to_a_default(monkeypatch, secret_value):
    """With no usable secret configured, neither signing nor verification picks a key of its own."""
    set_secret(monkeypatch, secret_value)
    with pytest.raises(tokens.SecretNotConfigured):
        tokens.issue("a@b.c", "admin")
    with pytest.raises(tokens.SecretNotConfigured):
        tokens.verify("abc.def")


def test_secret_of_exactly_32_bytes_is_accepted(monkeypatch):
    """The minimum is inclusive and counted in UTF-8 bytes, not characters."""
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET", "q" * 32)
    assert tokens.get_secret() == b"q" * 32
    principal = tokens.verify(tokens.issue("a@b.c", "admin"))
    assert principal.is_admin

    monkeypatch.setenv("GATEWAY_TOKEN_SECRET", "é" * 16)  # 16 characters, 32 bytes
    assert tokens.get_secret() == ("é" * 16).encode("utf-8")


def test_token_signed_with_the_old_public_default_is_rejected(monkeypatch):
    """The value the code used to fall back to is public, so a token signed with it must not verify.

    Checked both with a real secret configured (rejected as a forgery) and with
    none configured (no key at all, rather than the old default).
    """
    forged = tokens.issue("attacker", "admin", secret=OLD_PUBLIC_DEFAULT_SECRET)
    with pytest.raises(tokens.InvalidToken):
        tokens.parse_authorization_header(f"Bearer {forged}")

    monkeypatch.delenv("GATEWAY_TOKEN_SECRET")
    with pytest.raises(tokens.SecretNotConfigured):
        tokens.parse_authorization_header(f"Bearer {forged}")


def _run_cli(secret_value: str | None, *args: str) -> subprocess.CompletedProcess:
    """Run ``python tokens.py *args`` with ``GATEWAY_TOKEN_SECRET`` set to ``secret_value`` (None: unset)."""
    env = {k: v for k, v in os.environ.items() if k != "GATEWAY_TOKEN_SECRET"}
    if secret_value is not None:
        env["GATEWAY_TOKEN_SECRET"] = secret_value
    return subprocess.run(
        [sys.executable, "tokens.py", *args], cwd=str(PROJECT_ROOT), env=env,
        capture_output=True, text=True, timeout=30, check=False,
    )


@MISSING_OR_SHORT_SECRETS
def test_cli_refuses_to_mint_without_a_valid_secret(secret_value):
    """The mint-token CLI exits with status 1, explains why on stderr, and prints no token."""
    result = _run_cli(secret_value, "admin")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "GATEWAY_TOKEN_SECRET" in result.stderr
    assert str(tokens.MIN_SECRET_BYTES) in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_mints_a_verifiable_token_with_a_valid_secret():
    """The positive control for the refusal test: same invocation, valid secret, a working token."""
    secret = "q" * 32
    result = _run_cli(secret, "admin")
    assert result.returncode == 0, result.stderr
    principal = tokens.verify(result.stdout.strip(), secret=secret.encode())
    assert principal.is_admin


@pytest.mark.parametrize(
    "token",
    ["abc.\xe4\xe4", "\xe4bc.def", "a\u200b.b", "abc.d\xa0ef"],
    ids=["latin1-signature", "latin1-payload", "zero-width", "nbsp"],
)
def test_non_ascii_token_is_invalid_not_a_crash(token):
    """Non-ASCII characters (as Starlette's latin-1 header decoding produces) raise InvalidToken, never TypeError."""
    with pytest.raises(tokens.InvalidToken, match="non-ASCII"):
        tokens.verify(token, secret=SECRET)


def test_oversized_token_is_refused_before_hashing():
    """A token past MAX_TOKEN_LENGTH is rejected outright."""
    with pytest.raises(tokens.InvalidToken, match="too long"):
        tokens.verify("a" * (tokens.MAX_TOKEN_LENGTH + 1) + ".b", secret=SECRET)


@pytest.mark.parametrize("short", [b"", b"k", b"q" * 31], ids=["empty", "one-byte", "31-bytes"])
def test_explicit_short_secret_is_refused_for_issue_and_verify(monkeypatch, short):
    """An explicit key below the minimum is refused, even with a valid env secret set; b"" no longer means "use the env"."""
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET", "x" * 40)
    with pytest.raises(tokens.SecretNotConfigured, match="explicit"):
        tokens.issue("a@b.c", "admin", secret=short)
    good = tokens.issue("a@b.c", "admin", secret=SECRET)
    with pytest.raises(tokens.SecretNotConfigured, match="explicit"):
        tokens.verify(good, secret=short)


def _signed(claims: dict) -> str:
    """A token carrying exactly ``claims``, correctly signed with ``SECRET``.

    Lets a test reach the claim checks that run after the signature check,
    including claims ``issue()`` itself would refuse to produce.
    """
    import json

    segment = tokens._b64encode(json.dumps(claims, separators=(",", ":")).encode())
    return f"{segment}.{tokens._sign(segment, SECRET)}"


def test_lifetime_at_the_maximum_is_accepted():
    """exp - iat == MAX_TTL_SECONDS is the longest lifetime that still verifies."""
    token = tokens.issue("a@b.c", "admin", ttl_seconds=tokens.MAX_TTL_SECONDS, secret=SECRET, issued_at=1_000)
    assert tokens.verify(token, secret=SECRET, now=1_001).is_admin


@pytest.mark.parametrize(
    ("claims", "reason"),
    [
        ({"sub": "a", "role": "admin", "iat": 1_000, "exp": 1_000 + 24 * 3600 + 1}, "token lifetime exceeds maximum"),
        ({"sub": "a", "role": "admin", "iat": 0, "exp": 9_999_999_999}, "token lifetime exceeds maximum"),
        ({"sub": "a", "role": "admin", "exp": 2_000}, "missing or non-integer iat claim"),
        ({"sub": "a", "role": "admin", "iat": "1000", "exp": 2_000}, "missing or non-integer iat claim"),
        ({"sub": "a", "role": "admin", "iat": True, "exp": 2_000}, "missing or non-integer iat claim"),
        ({"sub": "a", "role": "admin", "iat": 1_500, "exp": 2_000}, "token issued in the future"),
    ],
    ids=["one-second-over", "decades", "no-iat", "string-iat", "bool-iat", "future-iat"],
)
def test_correctly_signed_tokens_with_bad_lifetimes_are_rejected(claims, reason):
    """A valid signature does not rescue a token whose lifetime claims are out of bounds.

    Checked at now=1_001: every token here is unexpired, so the rejection is
    the lifetime check and not the expiry check.
    """
    with pytest.raises(tokens.InvalidToken, match=reason):
        tokens.verify(_signed(claims), secret=SECRET, now=1_001)


def test_iat_within_the_clock_skew_allowance_is_accepted():
    """A token stamped up to CLOCK_SKEW_SECONDS ahead of the verifier's clock still verifies."""
    claims = {"sub": "a", "role": "viewer", "iat": 1_000 + tokens.CLOCK_SKEW_SECONDS, "exp": 2_000}
    assert tokens.verify(_signed(claims), secret=SECRET, now=1_000).role == "viewer"


@pytest.mark.parametrize("ttl", [0, -1, 24 * 3600 + 1, 10**9, 1.5, True, "60"])
def test_issue_refuses_lifetimes_outside_the_allowed_range(ttl):
    """issue() will not mint a token that verify() would refuse, or one with a nonsensical lifetime."""
    with pytest.raises(ValueError, match="ttl_seconds"):
        tokens.issue("a@b.c", "viewer", ttl_seconds=ttl, secret=SECRET)


# --------------------------------------------------------------------------
# Key rotation: GATEWAY_TOKEN_SECRET_PREVIOUS
# --------------------------------------------------------------------------
OUTGOING = "outgoing-secret-that-is-at-least-32-bytes"
INCOMING = "incoming-secret-that-is-at-least-32-bytes"


def test_a_token_signed_with_the_previous_secret_verifies_during_rotation(monkeypatch):
    """Tokens minted before the rollover keep working until they expire."""
    set_secret(monkeypatch, OUTGOING)
    old_token = tokens.issue("reader@example.com", "viewer")
    set_secret(monkeypatch, INCOMING)
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", OUTGOING)
    assert tokens.verify(old_token).subject == "reader@example.com"


def test_without_the_previous_secret_an_old_token_is_rejected(monkeypatch):
    """Rotation is opt-in: once the variable is removed, old tokens stop working."""
    set_secret(monkeypatch, OUTGOING)
    old_token = tokens.issue("reader@example.com", "viewer")
    set_secret(monkeypatch, INCOMING)
    with pytest.raises(tokens.InvalidToken, match="signature mismatch"):
        tokens.verify(old_token)


def test_new_tokens_are_always_signed_with_the_current_secret(monkeypatch):
    """The previous secret is verification-only; nothing new is signed with it."""
    set_secret(monkeypatch, INCOMING)
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", OUTGOING)
    fresh = tokens.issue("reader@example.com", "viewer")
    assert tokens.verify(fresh, secret=INCOMING.encode()).role == "viewer"
    with pytest.raises(tokens.InvalidToken, match="signature mismatch"):
        tokens.verify(fresh, secret=OUTGOING.encode())


def test_a_token_signed_with_neither_secret_is_still_rejected(monkeypatch):
    """Two accepted keys is not "any key"."""
    set_secret(monkeypatch, INCOMING)
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", OUTGOING)
    forged = tokens.issue("x@example.com", "admin", secret=OLD_PUBLIC_DEFAULT_SECRET.ljust(32, b"!"))
    with pytest.raises(tokens.InvalidToken, match="signature mismatch"):
        tokens.verify(forged)


def test_an_explicit_secret_ignores_the_previous_one(monkeypatch):
    """verify(secret=...) checks exactly that key, as before."""
    set_secret(monkeypatch, OUTGOING)
    old_token = tokens.issue("reader@example.com", "viewer")
    set_secret(monkeypatch, INCOMING)
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", OUTGOING)
    with pytest.raises(tokens.InvalidToken, match="signature mismatch"):
        tokens.verify(old_token, secret=INCOMING.encode())


@pytest.mark.parametrize("value", ["q" * 31, "é" * 15 + "q"])
def test_a_short_previous_secret_is_refused_without_echoing_it(monkeypatch, value):
    """A weak "old" key would let a forger brute-force it, so it gets the same minimum."""
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", value)
    with pytest.raises(tokens.SecretNotConfigured, match="GATEWAY_TOKEN_SECRET_PREVIOUS") as info:
        tokens.verification_secrets()
    assert value not in str(info.value)


def test_an_empty_previous_secret_counts_as_unset(monkeypatch):
    """``VAR=`` leaves only the current key."""
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", "")
    assert tokens.verification_secrets() == [tokens.get_secret()]


def test_a_previous_secret_equal_to_the_current_one_is_not_checked_twice(monkeypatch):
    """Setting both to the same value is harmless and costs one HMAC, not two."""
    monkeypatch.setenv("GATEWAY_TOKEN_SECRET_PREVIOUS", tokens.get_secret().decode())
    assert tokens.verification_secrets() == [tokens.get_secret()]
