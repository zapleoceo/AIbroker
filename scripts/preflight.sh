#!/usr/bin/env bash
# Быстрая проверка HEAD против origin/master: те же гейты, что в CI, затем связанные тесты.
# Запускает git-хук scripts/hooks/pre-push, вручную: bash scripts/preflight.sh
# Код: 1 — есть ошибка, 0 — ошибок нет, непроверенное перечислено. Итог даёт CI.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 2
timeout 30 git fetch -q origin master || echo "WARN: origin/master не обновлён, база может быть старой"
HEAD="$(git rev-parse HEAD)"
BASE="$(git merge-base origin/master HEAD)" || exit 2

# uv и окружение по uv.lock живут в кэше пользователя: первый раз около минуты, потом секунда.
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/aibroker-ci"
PY=python; "$PY" -c '' 2>/dev/null || PY=python3
if ! command -v uv >/dev/null; then
  [ -d "$CACHE/uv" ] || timeout 150 "$PY" -m pip install -q --disable-pip-version-check --target "$CACHE/uv" uv \
    || rm -rf "$CACHE/uv"
  PATH="$CACHE/uv/bin:$PATH"
fi
export UV_PROJECT_ENVIRONMENT="$CACHE/env-$(git rev-parse HEAD:uv.lock | cut -c1-12)"
READY=0
# Сначала из кэша, без сети. Не вышло — скачать, но не дольше предела.
TOOLS='uv sync -q --locked --extra dev --no-install-project &&
  grep -ohE "(ruff|vulture)@[0-9.]+" scripts/ci_gate_*.sh |
  while read -r tool; do uvx --python 3.12 "$tool" --version </dev/null || exit 1; done'
if UV_OFFLINE=1 bash -c "$TOOLS" >/dev/null 2>&1 || timeout 150 bash -c "$TOOLS" >/dev/null; then
  READY=1
  export UV_OFFLINE=1
  touch "$UV_PROJECT_ENVIRONMENT"
  find "$CACHE" -maxdepth 1 -name 'env-*' -mtime +30 -exec rm -rf {} +
  PATH="$UV_PROJECT_ENVIRONMENT/bin:$UV_PROJECT_ENVIRONMENT/Scripts:$PATH"
fi
export PYTHONPATH=src PYTHONIOENCODING=utf-8

# Гейты независимы, поэтому идут одновременно, а печатаются по порядку.
LOGS="$(mktemp -d)"; trap 'rm -rf "$LOGS"' EXIT
declare -a GATES=() PIDS=()
gate() { "${@:2}" > "$LOGS/${#GATES[@]}" 2>&1 & PIDS+=($!); GATES+=("$1"); }
gate "документация" bash scripts/docs_gate.sh "$BASE" "$HEAD"
if [ "$READY" -eq 1 ]; then
  gate "имена в документации" python scripts/docs_name_sync.py "$BASE" "$HEAD"
  gate "ruff" bash scripts/ci_gate_ruff.sh "$BASE" "$HEAD"
  gate "vulture" bash scripts/ci_gate_vulture.sh "$BASE" "$HEAD"
fi
FAILED=0
for i in "${!GATES[@]}"; do
  wait "${PIDS[$i]}"; code=$?
  case $code in
    0) echo "ok    ${GATES[$i]}" ;;
    124) echo "НЕ ПРОВЕРЕНО: ${GATES[$i]}, не хватило времени" ;;
    *) echo "ОШИБКА ${GATES[$i]}"; cat "$LOGS/$i"; FAILED=1 ;;
  esac
done
[ "$FAILED" -eq 0 ] || exit 1
[ "$READY" -eq 1 ] || { echo "НЕ ПРОВЕРЕНО: оформление и тесты: окружение uv не установилось"; exit 0; }

LIMIT="${PREFLIGHT_TEST_LIMIT:-50}"
# Одноразовые значения, как в CI. База — SQLite в памяти.
unset TEST_DATABASE_URL
export ADMIN_KEY=admin_test_key_for_ci_only INTERNAL_SECRET=internal_test_secret OWNER_TELEGRAM_ID=169510539
export SESSION_SECRET=test-session-secret-not-for-prod
TOKEN_SECRET="$(python -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
export TOKEN_SECRET
# Второй, жёсткий предел — на случай зависшего теста. В нём есть запас на сверку падений с BASE.
timeout -k 5 $((LIMIT + 60)) python scripts/affected_tests.py "$BASE" "$HEAD" --limit "$LIMIT"
case $? in
  0|3) exit 0 ;;
  1) exit 1 ;;
  *) echo "НЕ ПРОВЕРЕНО: тесты зависли или не запустились"; exit 0 ;;
esac
