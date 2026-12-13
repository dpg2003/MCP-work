"""Per-subject token revocation via GATEWAY_REVOCATION_FILE."""

from __future__ import annotations

import os

import httpx
import pytest

import gateway
import tokens
from conftest import DOWNSTREAM_URL, TEST_SECRET, bearer, call
from revocation import RevocationList, parse_subjects


def _bump(path, text):
    """Rewrite ``path`` and move its mtime forward, so the change is always visible."""
    path.write_text(text, encoding="utf-8")
    stat = os.stat(path)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


def test_parse_ignores_blanks_comments_and_whitespace():
    """One subject per line; '#' starts a comment, anywhere on the line."""
    text = "# header\n\n  reader@example.com  \ncontractor-7 # left in March\n#x@y\n"
    assert parse_subjects(text) == {"reader@example.com", "contractor-7"}


def test_the_list_reloads_when_the_file_changes(tmp_path):
    """Edits take effect without a restart, including reinstating a subject."""
    path = tmp_path / "revoked.txt"
    path.write_text("alice\n", encoding="utf-8")
    revocations = RevocationList(path)
    assert revocations.is_revoked("alice") and not revocations.is_revoked("bob")
    _bump(path, "bob\n")
    assert revocations.is_revoked("bob") and not revocations.is_revoked("alice")


def test_a_missing_file_at_load_is_an_error(tmp_path):
    """A typo in the path must not silently disable revocation."""
    with pytest.raises(OSError):
        RevocationList(tmp_path / "nope.txt")


def test_a_file_that_disappears_keeps_the_last_list(tmp_path, caplog):
    """Losing the file neither revokes everyone nor reinstates the revoked."""
    path = tmp_path / "revoked.txt"
    path.write_text("alice\n", encoding="utf-8")
    revocations = RevocationList(path)
    path.unlink()
    with caplog.at_level("WARNING", logger="fde.gateway.revocation"):
        assert revocations.is_revoked("alice")
        assert not revocations.is_revoked("bob")
    assert "keeping the last 1 revoked subject" in caplog.text


def test_from_env_is_none_when_unset(monkeypatch):
    """Revocation is opt-in."""
    monkeypatch.delenv("GATEWAY_REVOCATION_FILE", raising=False)
    assert RevocationList.from_env() is None


@pytest.fixture
def revoked_file(tmp_path):
    """A revocation file listing one subject."""
    path = tmp_path / "revoked.txt"
    path.write_text("leaver@example.com\n", encoding="utf-8")
    return path


@pytest.fixture
async def revoking_client(downstream_app, revoked_file):
    """A gateway with a revocation file, run through its lifespan."""
    downstream_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=downstream_app), base_url="http://downstream.internal"
    )
    app = gateway.create_app(
        downstream_url=DOWNSTREAM_URL, client=downstream_client, revocation_file=str(revoked_file)
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
        ) as gateway_client:
            async with downstream_client:
                yield gateway_client


async def test_a_revoked_subject_is_refused_despite_a_valid_token(revoking_client, call_log):
    """Signature and expiry are fine; the subject is revoked, so nothing is forwarded."""
    token = tokens.issue("leaver@example.com", "admin", secret=TEST_SECRET)
    before = call_log.count
    response = await revoking_client.post("/mcp", json=call("get_weather"), headers=bearer(token))
    assert response.status_code == 401
    assert response.json()["error"]["data"]["reason"] == "token revoked"
    assert 'error="invalid_token"' in response.headers["WWW-Authenticate"]
    assert call_log.count == before


async def test_other_subjects_are_unaffected(revoking_client):
    """Revocation is per subject, not a global logout."""
    token = tokens.issue("stayer@example.com", "viewer", secret=TEST_SECRET)
    response = await revoking_client.post("/mcp", json=call("get_weather"), headers=bearer(token))
    assert response.status_code == 200


async def test_revoking_takes_effect_without_a_restart(revoking_client, revoked_file):
    """Adding a line to the file blocks the next request from that subject."""
    token = tokens.issue("stayer@example.com", "viewer", secret=TEST_SECRET)
    headers = bearer(token)
    assert (await revoking_client.post("/mcp", json=call("get_weather"), headers=headers)).status_code == 200
    _bump(revoked_file, "leaver@example.com\nstayer@example.com\n")
    assert (await revoking_client.post("/mcp", json=call("get_weather"), headers=headers)).status_code == 401


async def test_a_revoked_subject_may_still_list_tools(revoking_client):
    """Discovery stays open by default, so a revoked token is treated like no token."""
    token = tokens.issue("leaver@example.com", "viewer", secret=TEST_SECRET)
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    response = await revoking_client.post("/mcp", json=listing, headers=bearer(token))
    assert response.status_code == 200


async def test_the_gateway_will_not_start_with_a_missing_revocation_file(tmp_path, downstream_app):
    """A configured but absent file stops startup."""
    app = gateway.create_app(downstream_url=DOWNSTREAM_URL,
                             revocation_file=str(tmp_path / "missing.txt"))
    with pytest.raises(OSError):
        async with app.router.lifespan_context(app):
            pass


async def test_the_environment_variable_configures_it(monkeypatch, revoked_file, downstream_app):
    """GATEWAY_REVOCATION_FILE is read at startup when no argument is given."""
    monkeypatch.setenv("GATEWAY_REVOCATION_FILE", str(revoked_file))
    app = gateway.create_app(downstream_url=DOWNSTREAM_URL)
    async with app.router.lifespan_context(app):
        assert app.state.revocations.is_revoked("leaver@example.com")
