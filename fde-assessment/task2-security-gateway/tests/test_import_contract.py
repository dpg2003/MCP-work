"""Importing gateway must not build the service.

``app = create_app()`` used to run at module scope, so a plain
``import gateway`` constructed a whole application, including its bounded upstream connection pool. Everything that
imported this module for :func:`create_app` -- every test in this suite --
paid for an instance it never used.

``uvicorn gateway:app`` still needs the attribute, so it is produced lazily
on first access (PEP 562) and cached. These checks run in a subprocess: by the
time any test here executes, the module is already in ``sys.modules``, so an
in-process assertion would say nothing about what import does.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent


def run(code: str, cwd: Path) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter rooted at ``cwd``.

    Args:
        code: Python source to execute.
        cwd: Working directory for the child process.

    Returns:
        The completed process with stdout and stderr captured as text.
    """
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        env={"PYTHONPATH": str(PROJECT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_importing_leaves_no_files_behind(tmp_path):
    """An import that builds nothing writes nothing."""
    result = run("import gateway", tmp_path)
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == [], [p.name for p in tmp_path.iterdir()]


def test_the_attribute_still_resolves(tmp_path):
    """``uvicorn gateway:app`` depends on this."""
    result = run("import gateway; print(type(gateway.app).__name__)", tmp_path)
    assert result.returncode == 0, result.stderr
    assert "FastAPI" in result.stdout


def test_the_attribute_is_built_once(tmp_path):
    """Repeated access returns the same instance rather than rebuilding."""
    result = run("import gateway; print(gateway.app is gateway.app)", tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"


def test_from_import_form_works(tmp_path):
    """``from gateway import app`` is the other way to name it."""
    result = run("from gateway import app; print(type(app).__name__)", tmp_path)
    assert result.returncode == 0, result.stderr
    assert "FastAPI" in result.stdout


def test_an_unknown_attribute_still_raises(tmp_path):
    """The lazy hook must not swallow a genuine typo."""
    code = (
        "import gateway\n"
        "try:\n"
        "    gateway.does_not_exist\n"
        "except AttributeError as exc:\n"
        "    print('raised:', exc)\n"
    )
    result = run(code, tmp_path)
    assert "raised:" in result.stdout
    assert "does_not_exist" in result.stdout


def test_create_app_is_still_a_plain_attribute(tmp_path):
    """Normal lookup happens before the hook is consulted."""
    result = run("import gateway; print(bool(gateway.create_app))", tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"
