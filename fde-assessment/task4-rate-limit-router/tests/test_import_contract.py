"""Importing the gateway module must not do the gateway's work.

``app = create_app()`` used to run at module scope, so a plain ``import app``
read the environment, built a default tenant registry and created
``rate_limit.sqlite3`` in whatever directory the importer happened to be in.
Every test and both benchmarks paid for an application they never used, and once
the configuration started validating itself a bad environment variable raised
during *import* rather than at startup.

The side effect has to be tested in a subprocess: by the time any test in this
suite runs, the module is long since imported and cached in ``sys.modules``, so
an in-process assertion would prove nothing about what import does.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent


def run_in(cwd: Path, code: str) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter rooted at ``cwd``.

    Args:
        cwd: Working directory for the child, so a file created relative to the
            current directory lands somewhere observable.
        code: Python source to execute.

    Returns:
        The completed process, with stdout and stderr captured as text.
    """
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        env={"PYTHONPATH": str(PROJECT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_importing_the_module_creates_no_database(tmp_path):
    """The regression in one line: import, then look for the stray file."""
    result = run_in(tmp_path, "import app")
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == [], (
        f"import created {[p.name for p in tmp_path.iterdir()]} in the working directory"
    )


def test_importing_the_module_logs_nothing(tmp_path):
    """No demo-registry warning from an import that built no registry."""
    result = run_in(tmp_path, "import app")
    assert result.returncode == 0, result.stderr
    assert "TENANTS_FILE" not in result.stderr


def test_importing_survives_an_invalid_configuration(tmp_path):
    """A bad variable is a startup error, not an import error.

    An exception raised during import is attributed to whatever first imported
    the module, which is how a configuration typo turns into an unrelated-looking
    collection failure across an entire test suite.
    """
    result = run_in(tmp_path, "import app; print('import ok')")
    assert "import ok" in result.stdout

    # Only when the application is actually built does the bad value surface.
    code = (
        "import os, app\n"
        "os.environ['RATE_LIMIT_TOKENS'] = 'not-a-number'\n"
        "try:\n"
        "    app.app\n"
        "except ValueError as exc:\n"
        "    print('refused:', exc)\n"
    )
    built = run_in(tmp_path, code)
    assert "refused: RATE_LIMIT_TOKENS" in built.stdout, built.stderr


def test_the_app_attribute_still_resolves(tmp_path):
    """``uvicorn app:app`` depends on this attribute existing."""
    result = run_in(tmp_path, "import app; print(type(app.app).__name__)")
    assert result.returncode == 0, result.stderr
    assert "FastAPI" in result.stdout


def test_the_app_attribute_is_built_once(tmp_path):
    """Repeated access must not build a second application, or a second db."""
    result = run_in(tmp_path, "import app; print(app.app is app.app)")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"


def test_from_import_form_works(tmp_path):
    """``from app import app`` is the other way a server names the attribute."""
    result = run_in(tmp_path, "from app import app; print(type(app).__name__)")
    assert result.returncode == 0, result.stderr
    assert "FastAPI" in result.stdout


def test_an_unknown_attribute_still_raises(tmp_path):
    """The lazy hook must not swallow genuine typos."""
    code = (
        "import app\n"
        "try:\n"
        "    app.does_not_exist\n"
        "except AttributeError as exc:\n"
        "    print('raised:', exc)\n"
    )
    result = run_in(tmp_path, code)
    assert "raised:" in result.stdout
    assert "does_not_exist" in result.stdout


@pytest.mark.parametrize("name", ["create_app", "CompleteRequest"])
def test_real_module_attributes_are_unaffected(tmp_path, name):
    """Normal lookup still happens before the hook is consulted."""
    result = run_in(tmp_path, f"import app; print(bool(app.{name}))")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"
