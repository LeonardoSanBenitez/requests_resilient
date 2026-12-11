#!/usr/bin/env bash
# Runs every check CI runs, in the same order, and stops at the first failure.
# Run from the repository root, after: python -m pip install -e ".[dev]"
set -euo pipefail

mypy src/
mypy --strict src/
ruff check src/ tests/
ruff format --check src/ tests/
python -m pytest tests/
