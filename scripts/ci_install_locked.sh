#!/usr/bin/env bash
# Install colab-runner and its dev tools using hash-pinned requirements.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

python -m pip install --require-hashes --no-deps -r requirements/dev.txt
python -m pip install --no-deps --no-build-isolation -e .
python -m pip check
