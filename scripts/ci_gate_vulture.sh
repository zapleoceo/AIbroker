#!/usr/bin/env bash
# Dead code in the changed files: the quality job of deploy.yml and scripts/preflight.sh. usage: ci_gate_vulture.sh BASE HEAD
set -euo pipefail
BASE="${1:?BASE}"; HEAD="${2:?HEAD}"
CHANGED="$(git diff --name-only --diff-filter=AM "$BASE" "$HEAD" \
            | grep -E '^src/.*\.py$' || true)"
if [ -z "$CHANGED" ]; then
  echo "No Python changes under src/ — skip."
  exit 0
fi
echo "Scanning:"; echo "$CHANGED"
echo "$CHANGED" | xargs uvx --python 3.12 vulture@2.13 --min-confidence 80 \
  --exclude '*/tests/*,*/__init__.py' || {
    echo "::warning::Vulture found suspected dead code — see above."
    exit 1
  }
