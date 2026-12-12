#!/usr/bin/env python3
"""Run every case in the assessment test-case document and render the results.

Executes all 54 cases against the real implementations -- the MCP server as a
real subprocess over a real pipe, the HTTP services on real sockets, the timeout
cases with real wall-clock latency -- and writes a filled-in markdown matrix.

Usage, from the repository root after ``./setup.sh``::

    .venv/bin/python tools/assessment/run_matrix.py [output.md]

It needs the project dependencies (httpx, uvicorn, ...), so run it with the
virtualenv's interpreter; a bare ``python`` without them fails on import. For
results that do not depend on the caller's shell, pin the Task 3 provider to
the mock and hide any API key::

    env -u ANTHROPIC_API_KEY LLM_PROVIDER=mock .venv/bin/python tools/assessment/run_matrix.py

Default output: ASSESSMENT_RESULTS.md at the repository root. Exits 1 if any
case fails, or if a task's recorded case numbers are not exactly the ones the
document lists (one each of N.1 .. N.k: none missing, duplicated or extra).
"""

from __future__ import annotations

import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import REPO, Runner  # noqa: E402

import task1  # noqa: E402
import task2  # noqa: E402
import task3  # noqa: E402
import task4  # noqa: E402

TASKS = [
    ("Task 1: Custom MCP Server (Strict Validation & Transport Handling)", task1, 16),
    ("Task 2: MCP Security Gateway Proxy (Tool Filtering & Auth)", task2, 12),
    ("Task 3: LLM Gateway Streaming Guardrail (PII Redaction)", task3, 12),
    ("Task 4: Rate-Limiting & Model Fallback Router", task4, 14),
]


def sort_key(number: str) -> tuple[int, int, str]:
    """Order cases numerically, so 4.10 follows 4.9 rather than 4.1.

    A malformed number ("4.x") sorts last instead of crashing the run, so it
    can still be reported as unexpected.
    """
    major, _, minor = number.partition(".")
    try:
        return int(major), int(minor), ""
    except ValueError:
        return 10**9, 0, number


def expected_numbers(task: int, count: int) -> list[str]:
    """The case numbers the document lists for ``task``: ``"N.1"`` .. ``"N.count"``."""
    return [f"{task}.{index}" for index in range(1, count + 1)]


def case_problem(recorded: list[str], expected: list[str]) -> str:
    """Describe how the recorded case numbers differ from the document's.

    Returns ``""`` only for an exact match: every expected number recorded
    exactly once and nothing else. Otherwise e.g. ``"missing 4.3; duplicated
    4.2"``. Comparing numbers rather than counts matters: a copy-pasted
    ``record("4.2", ...)`` that should have been ``"4.3"`` keeps the count
    right while silently dropping a case.
    """
    counts = Counter(recorded)
    wanted = set(expected)
    missing = [number for number in expected if number not in counts]
    duplicated = sorted((n for n, c in counts.items() if c > 1 and n in wanted), key=sort_key)
    unexpected = sorted((n for n in counts if n not in wanted), key=sort_key)
    parts = []
    if missing:
        parts.append("missing " + ", ".join(missing))
    if duplicated:
        parts.append("duplicated " + ", ".join(duplicated))
    if unexpected:
        parts.append("unexpected " + ", ".join(unexpected))
    return "; ".join(parts)


def main(argv: list[str]) -> int:
    """Run every task and write the filled-in matrix."""
    destination = Path(argv[1]) if len(argv) > 1 else REPO / "ASSESSMENT_RESULTS.md"
    started = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())

    sections: list[tuple[str, list, str]] = []
    for task, (title, module, expected) in enumerate(TASKS, start=1):
        runner = Runner()
        print(f"running {title} ...", file=sys.stderr)
        try:
            module.run(runner)
        finally:
            runner.stop()
        cases = sorted(runner.cases, key=lambda c: sort_key(c.number))
        problem = case_problem([c.number for c in cases], expected_numbers(task, expected))
        if problem:
            print(f"  ERROR: recorded cases do not match the document ({problem})",
                  file=sys.stderr)
        sections.append((title, cases, problem))

    mismatched = [
        f"{title.split(':')[0]}: {problem}" for title, _, problem in sections if problem
    ]

    lines = [
        "# FDE Assessment — Measured Test Results",
        "",
        "Every case from the assessment test-case document, executed against the",
        "implementation and filled in automatically.",
        "",
        f"- **Generated:** {started}",
        "- **Regenerate:** `.venv/bin/python tools/assessment/run_matrix.py`",
        "- **Scope:** all four tasks, 54 cases — the complete assessment. "
        "(An earlier draft of the source document referenced a fifth task; it was "
        "confirmed not to exist.)",
        "",
        "Nothing here is asserted by hand. The MCP server is driven as a real",
        "subprocess over a real pipe; the HTTP services run on real sockets; the",
        "timeout cases use real wall-clock latency against the documented 3000 ms",
        "threshold. Rows marked `n/a` are informational rather than pass/fail.",
        "",
    ]
    if mismatched:
        lines += [
            "> **INCOMPLETE RUN -- recorded cases do not match the document, this run did not pass:** "
            + "; ".join(mismatched) + ".",
            "",
        ]

    totals = [0, 0]
    for title, cases, _ in sections:
        passed = sum(1 for c in cases if c.passed)
        failed = sum(1 for c in cases if c.passed is False)
        totals[0] += passed
        totals[1] += failed
        lines += [
            "---",
            "",
            f"## {title}",
            "",
            "| # | Test Case | Measured Result | Pass/Fail |",
            "|---|---|---|---|",
        ]
        for case in cases:
            measured = case.measured.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {case.number} | {case.name} | {measured} | {case.verdict} |")
        lines.append("")

    lines += [
        "---",
        "",
        "## Summary Scorecard",
        "",
        "| Task | Total Cases | Passed | Failed |",
        "|---|---|---|---|",
    ]
    for title, cases, problem in sections:
        label = title.split(":")[0]
        count = f"{len(cases)} ({problem})" if problem else str(len(cases))
        lines.append(
            f"| {label} | {count} | {sum(1 for c in cases if c.passed)} "
            f"| {sum(1 for c in cases if c.passed is False)} |"
        )
    gaps = [f"{len(mismatched)} task(s) incomplete"] if mismatched else []
    count = f"**{sum(len(c) for _, c, _ in sections)}**"
    if gaps:
        count += f" ({', '.join(gaps)})"
    lines.append(f"| **Total** | {count} | **{totals[0]}** | **{totals[1]}** |")
    lines.append("")

    destination.write_text("\n".join(lines), encoding="utf-8")
    summary = ", ".join([f"{totals[0]} passed", f"{totals[1]} failed", *gaps])
    print(f"\nwrote {destination}  ({summary})", file=sys.stderr)
    return 1 if totals[1] or mismatched else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
