#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

scratch=$(mktemp -d "$PWD/.p04-check.XXXXXX")
trap 'rm -r -- "$scratch"' EXIT
export TMPDIR="$scratch" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/src"
python=${P04_PYTHON:-python3}

"$python" -m pytest -q -p no:cacheprovider --basetemp "$scratch/pytest" \
    tests/test_last_touch.py tests/test_activity.py
"$python" oracle/last_touch.py "$scratch"
ruff check --no-cache src/github_repo_auditor/last_touch.py scripts/last_touch.py \
    tests/test_last_touch.py tests/test_activity.py oracle/last_touch.py
ruff format --check --no-cache src/github_repo_auditor/last_touch.py scripts/last_touch.py \
    tests/test_last_touch.py tests/test_activity.py oracle/last_touch.py
"$python" -m mypy --cache-dir "$scratch/mypy" src/github_repo_auditor/last_touch.py
