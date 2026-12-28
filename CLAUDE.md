# AIbroker — rules for coding agents

Project conventions live in `docs/conventions.md`; this file adds agent-process rules.

## Documentation is always current (owner rule, 2026-10-10)

Документация всегда актуальна. Изменил поведение, API, настройки или выкладку: в том же коммите
обнови нужные файлы в docs/. Делай это сам; если есть дешёвый помощник, можно поручить ему.
Не изменил ничего из этого: документацию не трогай. Проверку документации в CI не обходи.
В серверном запуске правки CLAUDE.md, AGENTS.md и .github/workflows приходят патчем
`office-proposed/run-<N>.patch`: проверяющий читает и применяет его до слияния (`docs/agent-runs.md`).

## Before every push

- Changed behaviour: update the tests and the docs in the same commit.
- The pre-push hook checks docs, lint and the related tests (`docs/conventions.md`, "Pre-push hook"). If it stops the
  push, fix the error. Not enabled yet: `git config core.hooksPath scripts/hooks`.
- CI remains the authority. If it fails, read every failed job and fix them all in one push.
