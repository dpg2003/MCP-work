"""Tests for the assessment matrix runner's own bookkeeping.

The runner is what turns 54 measured cases into "54/54 passed". If its
completeness check or its verdict handling is wrong, a broken run reads as a
clean one, so those two pieces are tested directly here.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "assessment"))

import run_matrix  # noqa: E402
from _harness import Runner  # noqa: E402
from run_matrix import case_problem, expected_numbers, sort_key  # noqa: E402


def test_expected_numbers_are_one_based_and_contiguous():
    """Task 4 with 14 cases is 4.1 .. 4.14."""
    assert expected_numbers(4, 14) == [f"4.{i}" for i in range(1, 15)]


def test_an_exact_set_has_no_problem_in_any_order():
    """Order does not matter; one each of every expected number does."""
    expected = expected_numbers(2, 12)
    assert case_problem(list(reversed(expected)), expected) == ""


def test_a_duplicate_hiding_a_missing_case_is_caught():
    """The case a count check misses: the right number of rows, one of them a copy."""
    recorded = ["4.1", "4.2", "4.2", "4.4"]
    assert case_problem(recorded, expected_numbers(4, 4)) == "missing 4.3; duplicated 4.2"


def test_extra_and_malformed_numbers_are_unexpected():
    """A number outside the document, or one that does not parse, is reported rather than crashing."""
    recorded = [*expected_numbers(1, 3), "1.4", "1.x"]
    assert case_problem(recorded, expected_numbers(1, 3)) == "unexpected 1.4, 1.x"


def test_sort_key_orders_numerically_and_tolerates_garbage():
    """4.10 follows 4.9, and a malformed number sorts last."""
    assert sorted(["4.10", "4.9", "4.x", "4.1"], key=sort_key) == ["4.1", "4.9", "4.10", "4.x"]


@pytest.mark.parametrize(
    ("given", "stored"),
    [(True, True), (False, False), (None, None), (0, False), ("", False), ([], False), (1, True), ("ok", True)],
)
def test_record_coerces_verdicts_to_bool(given, stored):
    """A falsy non-bool verdict becomes a FAIL instead of being counted as neither."""
    runner = Runner()
    runner.record("1.1", "case", "measured", given)
    assert runner.cases[0].passed is stored


def _fake_task(numbers, passed=True):
    """A task module whose run() records ``numbers`` with the given verdict."""
    def run(runner):
        """Record the scripted cases."""
        for number in numbers:
            runner.record(number, f"case {number}", "measured", passed)
    return types.SimpleNamespace(run=run)


def test_main_fails_and_says_why_when_a_duplicate_hides_a_missing_case(tmp_path, monkeypatch):
    """End to end: same row count as the document, but the run exits 1 and the output names the gap."""
    monkeypatch.setattr(run_matrix, "TASKS", [("Task 1: Fake", _fake_task(["1.1", "1.1", "1.3"]), 3)])
    destination = tmp_path / "out.md"
    assert run_matrix.main(["run_matrix.py", str(destination)]) == 1
    text = destination.read_text()
    assert "INCOMPLETE RUN" in text
    assert "missing 1.2; duplicated 1.1" in text


def test_main_fails_on_a_falsy_non_bool_verdict(tmp_path, monkeypatch):
    """A verdict of 0 is a failure in the scorecard and the exit code."""
    monkeypatch.setattr(run_matrix, "TASKS", [("Task 1: Fake", _fake_task(["1.1"], passed=0), 1)])
    destination = tmp_path / "out.md"
    assert run_matrix.main(["run_matrix.py", str(destination)]) == 1
    assert "**FAIL**" in destination.read_text()


def test_main_passes_a_complete_clean_run(tmp_path, monkeypatch):
    """The control: exact numbers, all passing, exit 0 and no incomplete banner."""
    monkeypatch.setattr(run_matrix, "TASKS", [("Task 1: Fake", _fake_task(["1.2", "1.1"]), 2)])
    destination = tmp_path / "out.md"
    assert run_matrix.main(["run_matrix.py", str(destination)]) == 0
    assert "INCOMPLETE RUN" not in destination.read_text()


def test_spawned_processes_use_the_interpreter_running_the_matrix(tmp_path):
    """Services are started with the running interpreter, not a hard-coded ./.venv path.

    A hard-coded ``.venv/bin/python`` crashed the run when the matrix was
    launched from another virtualenv (``VENV=...``) without a ./.venv, and
    tested a different interpreter when both existed. Checked through an
    interpreter reached by a different path (a symlink in tmp_path), because
    under ./.venv itself the old constant and sys.executable are equal.
    """
    import subprocess

    other_python = tmp_path / "python"
    other_python.symlink_to(sys.executable)
    harness_dir = Path(__file__).resolve().parent.parent / "assessment"
    result = subprocess.run(
        [str(other_python), "-c",
         f"import sys; sys.path.insert(0, {str(harness_dir)!r}); import _harness; "
         "print(_harness.PYTHON == sys.executable, _harness.PYTHON)"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[0] == "True", result.stdout
