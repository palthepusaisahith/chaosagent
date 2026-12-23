#!/usr/bin/env bash
# F07: prove the S1.0 golden tests are valid on the pre-S1 production code (before S1.1 exists).
# Read-only for the repository: extracts the Stage 0 tree into a scratch directory, adds
# ONLY the S1.0 test artifacts, and runs them with imports forced to the pre-S1 sources.
# Usage (Git Bash, repository root): bash docs/engineering/stage1/tools/verify_s1_0_independence.sh <scratch-dir>
set -euo pipefail
repo="$(pwd)"
scratch="${1:?usage: $0 <new-empty-scratch-dir>}"
if [ -e "$scratch" ] && [ -n "$(ls -A "$scratch" 2>/dev/null)" ]; then
  echo "refusing: $scratch exists and is not empty" >&2
  exit 2
fi
mkdir -p "$scratch"
git -C "$repo" archive a0525e9b0d50f23c586d9526f8de18626a1a7fa9 | tar -x -C "$scratch"
test ! -e "$scratch/packages/provider-common" || { echo "unexpected: provider-common in pre-S1 tree" >&2; exit 1; }
mkdir -p "$scratch/tests/python/fixtures/golden"
cp "$repo/tests/python/_golden_cases.py" "$repo/tests/python/test_v0_golden_contracts.py" "$scratch/tests/python/"
for name in openai_responses_v0 v0_document_digests export_bundle_v0; do
  cp "$repo/tests/python/fixtures/golden/$name.golden.json" "$scratch/tests/python/fixtures/golden/"
done
pythonpath="$(cygpath -w "$scratch"/packages/*/src "$scratch"/apps/*/src "$scratch"/services/*/src | paste -sd ';')"
cd "$scratch"
PYTHONPATH="$pythonpath" PYTHONDONTWRITEBYTECODE=1 "$repo/.venv/Scripts/python.exe" -m pytest \
  tests/python/test_v0_golden_contracts.py -q -p no:cacheprovider --basetemp "$scratch/.pytest-tmp"
