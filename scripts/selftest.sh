#!/usr/bin/env bash
# Run the full Python test suite for the wafer inspection app.
# Usage: scripts/selftest.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python3}"
echo "== Python: $($PYTHON --version 2>&1) =="
"$PYTHON" -m unittest discover -s tests -p 'test_*.py' -v
echo
echo "All Python tests passed."
