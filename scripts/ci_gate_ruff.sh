#!/usr/bin/env bash
# Ruff on the changed files: the quality job of deploy.yml and scripts/preflight.sh. usage: ci_gate_ruff.sh BASE HEAD
set -euo pipefail
BASE="${1:?BASE}"; HEAD="${2:?HEAD}"
CHANGED="$(git diff --name-only --diff-filter=AM "$BASE" "$HEAD" \
            | grep -E '^(src|tests)/.*\.py$' || true)"
if [ -z "$CHANGED" ]; then
  echo "No changed .py files — skip ruff"
  exit 0
fi
echo "Linting:"; echo "$CHANGED"
# B008 ignored: function-call-in-default-argument is THE idiomatic
# FastAPI pattern (Form()/Depends()/Query() in param defaults) and
# ruff's own docs recommend ignoring it for FastAPI projects.
# Keep in sync with [tool.ruff.lint] in pyproject.toml — that block is
# the local mirror of THIS list, which is what actually gates deploy.
echo "$CHANGED" | xargs uvx --python 3.12 ruff@0.7.4 check \
  --select E,F,W,I,B,UP,SIM,C4,RET --ignore E501,E402,B008 --statistics
