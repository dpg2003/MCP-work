"""Tests for the configuration checker's Dependabot rule.

``check_configs`` keeps configs that no suite exercises from rotting. Its
Dependabot rule is what stops a new or renamed service from silently dropping
out of dependency-update pull requests, so it is tested against the real file
and against hand-written broken ones.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from check_configs import DEPENDABOT, REPO, check, dependabot_problems  # noqa: E402

SERVICES = ["task1-a", "task2-b"]


def make_repo(tmp_path: Path, services: list[str] = SERVICES) -> Path:
    """A fake repo whose services each have a requirements.txt."""
    for name in services:
        service = tmp_path / "fde-assessment" / name
        service.mkdir(parents=True)
        (service / "requirements.txt").write_text("httpx==0.28.1\n", encoding="utf-8")
    return tmp_path


def config(*directories: str) -> str:
    """A minimal dependabot.yml listing ``directories`` for pip."""
    items = "\n".join(f"      - {directory}" for directory in directories)
    return (
        "version: 2\nupdates:\n  - package-ecosystem: pip\n    directories:\n"
        f"{items}\n    schedule:\n      interval: weekly\n"
    )


def test_the_repository_configs_are_consistent():
    """The committed configs, Dependabot's included, pass the whole check."""
    assert check() == []


def test_the_committed_dependabot_file_lists_every_service():
    """Each service with a requirements.txt is in the real file's pip directories."""
    assert dependabot_problems((REPO / DEPENDABOT).read_text(encoding="utf-8")) == []


def test_a_complete_list_passes(tmp_path):
    """Exactly the services, with or without a trailing slash, is clean."""
    repo = make_repo(tmp_path)
    assert dependabot_problems(config("/fde-assessment/task1-a", "/fde-assessment/task2-b/"), repo) == []


def test_a_service_left_out_is_reported(tmp_path):
    """A service whose requirements would never get update PRs is named."""
    repo = make_repo(tmp_path)
    problems = dependabot_problems(config("/fde-assessment/task1-a"), repo)
    assert problems == [f"{DEPENDABOT}: pip directories do not list fde-assessment/task2-b"]


def test_a_listed_directory_without_requirements_is_reported(tmp_path):
    """A renamed or deleted service leaves a dead entry, which is named."""
    repo = make_repo(tmp_path)
    text = config("/fde-assessment/task1-a", "/fde-assessment/task2-b", "/fde-assessment/task3-gone")
    assert dependabot_problems(text, repo) == [f"{DEPENDABOT}: fde-assessment/task3-gone has no requirements.txt"]


def test_quoted_items_and_comments_inside_the_list_are_understood(tmp_path):
    """Quoted entries are read and a comment does not end the list early."""
    repo = make_repo(tmp_path)
    text = config('"/fde-assessment/task1-a"', "'/fde-assessment/task2-b'").replace(
        "      - '", "      # the second service\n      - '")
    assert dependabot_problems(text, repo) == []


def test_entries_after_the_list_ends_are_not_counted(tmp_path):
    """A later key closes the list, so an unrelated dash item is not taken as a directory."""
    repo = make_repo(tmp_path)
    text = config("/fde-assessment/task1-a") + "    labels:\n      - /fde-assessment/task2-b\n"
    assert dependabot_problems(text, repo) == [f"{DEPENDABOT}: pip directories do not list fde-assessment/task2-b"]
