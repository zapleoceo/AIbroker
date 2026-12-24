# AIbroker — rules for coding agents

Project conventions live in `docs/conventions.md`; this file adds agent-process rules.

## Documentation is always current (owner rule, 2026-10-10)

- Every change to behaviour, API, configuration or deployment gets its documentation updated
  by a **Haiku subagent** before the PR and before deploy: the subagent updates the matching
  files under `docs/` (and `README.md` / docstrings where they describe the change).
- Code and its documentation ship together in the same delivery. The docs gate in CI
  (`.github/workflows/docs-check.yml`, docs name-sync in `deploy.yml`) stays enabled; no
  blanket exemptions and no gate bypasses are added.
- If a Haiku subagent is unavailable, report the concrete blocker. Never skip the
  documentation update.

## Before every push

- Changed behaviour: update the tests and the docs in the same commit.
- The pre-push hook checks docs, lint and the related tests (`docs/conventions.md`, "Pre-push hook"). If it stops the
  push, fix the error. Not enabled yet: `git config core.hooksPath scripts/hooks`.
- CI remains the authority. If it fails, read every failed job and fix them all in one push.
