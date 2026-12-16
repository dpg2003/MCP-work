"""The `mint-token` CLI, which the README's quickstart depends on.

``tokens.py``'s ``__main__`` block carried ``# pragma: no cover - developer
convenience``, but it is not only a convenience: the README tells a reader to
run ``TOKEN=$(python tokens.py viewer)`` as the first step of trying the
gateway. If it broke, the documented getting-started path would break with it,
and the suite would stay green.

Command substitution is also the reason these tests check *shape* and not just
content: anything the script prints on stdout besides the token ends up inside
``$TOKEN``, and a trailing diagnostic line would produce a token that is
silently malformed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tokens import ADMIN_ROLE, VIEWER_ROLE, verify

PROJECT = Path(__file__).resolve().parent.parent


def mint(*args: str) -> subprocess.CompletedProcess:
    """Run the CLI the way the README does.

    Args:
        *args: Positional arguments passed to the script.

    Returns:
        The completed process with stdout and stderr captured as text.
    """
    return subprocess.run(
        [sys.executable, "tokens.py", *args],
        cwd=PROJECT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_minting_with_no_arguments_gives_a_viewer_token():
    """The documented bare invocation has to produce something usable."""
    result = mint()
    assert result.returncode == 0, result.stderr
    principal = verify(result.stdout.strip())
    assert principal.role == VIEWER_ROLE


def test_the_role_argument_is_honoured():
    """`python tokens.py admin` must actually mint an admin token."""
    result = mint(ADMIN_ROLE)
    assert result.returncode == 0, result.stderr
    assert verify(result.stdout.strip()).role == ADMIN_ROLE


def test_the_subject_argument_is_honoured():
    """Both documented positional arguments reach the token."""
    result = mint(ADMIN_ROLE, "root@example.com")
    assert result.returncode == 0, result.stderr
    principal = verify(result.stdout.strip())
    assert principal.role == ADMIN_ROLE
    assert principal.subject == "root@example.com"


def test_the_default_subject_is_derived_from_the_role():
    """The no-subject form still produces a principal that identifies someone."""
    principal = verify(mint(VIEWER_ROLE).stdout.strip())
    assert principal.subject == f"{VIEWER_ROLE}@example.com"


def test_stdout_is_exactly_one_line():
    """`TOKEN=$(python tokens.py viewer)` captures everything on stdout.

    A second line -- a warning, a banner, a stray print -- would be folded into
    the variable and produce a token that fails verification for no visible
    reason.
    """
    result = mint(VIEWER_ROLE)
    assert result.stdout.count("\n") == 1, repr(result.stdout)
    assert result.stdout.strip() == result.stdout.strip().split()[0]


def test_the_token_survives_command_substitution():
    """Verify the exact value a shell would assign, not a re-stripped one."""
    captured = subprocess.run(
        [sys.executable, "tokens.py", VIEWER_ROLE],
        cwd=PROJECT, capture_output=True, text=True, timeout=60,
    ).stdout
    # This is what $(...) yields: trailing newlines stripped, nothing else.
    assert verify(captured.rstrip("\n")).role == VIEWER_ROLE


@pytest.mark.parametrize("role", [ADMIN_ROLE, VIEWER_ROLE])
def test_each_known_role_mints_cleanly(role):
    """Both shipped roles work, since the README shows both."""
    result = mint(role)
    assert result.returncode == 0, result.stderr
    assert verify(result.stdout.strip()).role == role


def test_an_unknown_role_does_not_mint_a_usable_token():
    """A typo must not produce a token that later fails closed somewhere else."""
    result = mint("superuser")
    if result.returncode == 0:
        with pytest.raises(Exception):
            verify(result.stdout.strip())
