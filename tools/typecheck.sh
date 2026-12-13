#!/usr/bin/env bash
# Type-check each service's modules with mypy (settings in mypy.ini).
#
# Each task is checked on its own, from its own directory: two of them have an
# app.py, and in one run mypy would treat those as the same module. Tests are
# not included; the services' own modules are.
#
# MYPY names the mypy executable (default: "mypy" on PATH), so mypy can live in
# its own virtualenv; the project's packages are resolved through the project
# virtualenv's interpreter (VENV, default .venv).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mypy_bin="${MYPY:-mypy}"
python_bin="${VENV:-$here/.venv}/bin/python"

status=0
for task in "$here"/fde-assessment/task*/; do
    echo "== $(basename "$task")"
    (cd "$task" && "$mypy_bin" --config-file "$here/mypy.ini" \
        --python-executable "$python_bin" --cache-dir "$here/.mypy_cache" ./*.py) || status=1
done
exit $status
