#!/usr/bin/env bash
# One command for lint + typecheck + tests + smoke. Exits non-zero on the first failure.
set -euo pipefail
cd "$(dirname "$0")"
PY="${PYTHON:-python}"

echo "== lint";      "$PY" -m ruff check .
echo "== typecheck"; "$PY" -m mypy
echo "== tests";     "$PY" -W error -m unittest discover -s tests
echo "== smoke";     "$PY" -m colab_runner --version >/dev/null
echo "verify: ok"
