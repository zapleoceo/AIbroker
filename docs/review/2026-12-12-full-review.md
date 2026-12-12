# Ревью брокера, 2026-12-12 (структура, мусор, расхождения, тесты)

Ревью сделано на `4d9cec5`. Обновлено после этапа 2 того же дня: что удалено и исправлено — в
разделе 0, остальные разделы описывают то, что осталось.

**Что здесь есть и чего нет.** Репозиторий публичный, поэтому дефекты по деньгам, надёжности и
безопасности и любые данные прода сюда не включены. Они переданы владельцу отдельным приватным
отчётом. Здесь — карта модулей, мусор, дубли, расхождения кода с документацией, покрытие тестами
и список рефакторингов без изменения поведения.

**Как проверялось.** Чтение кода (ревьюерами по зонам), vulture, pylint duplicate-code, поиск по
репозиторию, `pytest --cov` на SQLite под Windows. Рантайм и Postgres локально не воспроизводились.

## 0. Что сделано после ревью

| Что | PR |
|---|---|
| Удалены публичная авторегистрация и страница Ask2many (таблицы убраны после бэкапа, миграция 034) | #198, #199 |
| Ретенция журналов 90 дней (`infra/aibroker-retention.sh`), отчёт по клиентам после выката | #196, #197, #202 |
| Гейты деплоя запускаются на каждом PR; алерт при падении любого из них; токен для запроса базы | #192, #203, #204 |
| docs name-sync: только настоящие висячие ссылки на удалённое | #194 |
| Плавающее зависание тестов long-poll | #195 |
| Логи HTTP-клиентов без URL; неясный ответ пробы не оживляет ключ | #191, #193 |
| Codex-запуск видит только свой рабочий каталог; отказ от картинок с огромным числом пикселей | #200, #201 |
| Бюджетный резерв не зависает при сбое; лимит запросов проверяется до создания agent-run | #205, #207 |
| `Idempotency-Key` действует и для видео Gemini | #206 |

PR #80 закрыт: idle-таймауты подписочных задач он не затрагивал.

## 1. Карта модулей и потоков

### Процессы

| Контейнер | Что делает |
|---|---|
| `api` | FastAPI, 2 воркера uvicorn; внутри каждого — диспетчер очереди jobs |
| `monitor` | цикл проверок: пробы ключей, платные хвосты цепочек, локальные сервисы, бэкап, очередь, логины подписок |
| `agent-worker` | подписка Claude, аккаунт `owner` |
| `agent-worker-claude2` | подписка Claude, аккаунт `claude-2` |
| `agent-worker-codex` | подписка Codex |
| `vision-local` | llama.cpp с локальной vision-моделью |
| `postgres`, `pgbouncer`, `redis` | БД, пул соединений, кеш селектора и пробуждение long-poll |

### Модули

| Пакет | Роль |
|---|---|
| `routes/` | HTTP/WS: `proxy` (основной `/v1`), `images`, `jobs_control`, `agent`, `live`, `admin`, `dashboard*`, `video_mcp`, `health`, `landing` |
| `services/` | сценарии: обход провайдеров (`llm_service`), одна попытка ключа (`attempt`), очередь (`deep_jobs`, `job_queue`, `job_wait`), медиа, live, подписки |
| `routing/` | цепочки capability, выбор ключа (LRU + `SKIP LOCKED`), cooldown, circuit breaker, affinity, тиры, бюджетный резерв |
| `providers/` | реестр провайдеров (`provider_specs/`), транспорты (litellm и прямой HTTP), цены, классификация ошибок |
| `agent/` | выполнение подписочных run’ов: очередь воркера, executor, billing guard, адаптеры CLI, клиентские инструменты, вход в подписки |
| `db/` | ORM и движок; схема — `infra/sql/` |
| `telemetry/`, `web/` | алерты и аудит; шаблоны и статика дашборда |

### Потоки

- **Синхронный вызов** (embed, decisions, transcribe, speech): route → ключ проекта и scope →
  лимит запросов → `llm_service`/`*_service` → цепочка из `routing/chains` → выбор ключа →
  `services/attempt` (резерв → расшифровка → вызов → проверка ответа → учёт).
- **Jobs**: submit кладёт строку `pending` в `deep_jobs` и делает NOTIFY; диспетчер в `api`
  забирает её (`SKIP LOCKED`), выполняет тем же обходом; клиент опрашивает или ждёт. Платное видео
  защищено отдельной отметкой отправки (`media_dispatch`).
- **Transcribe**: синхронный маршрут и асинхронный с ключом идемпотентности; провайдеры
  gemini → groq → openai.
- **Live**: WebSocket `/v1/live` → `live_service` → `gemini_live`; только платные ключи gemini.
- **Подписки**: `/v1/jobs` с пином `codex-sub`/`claude-sub`, режим «сначала подписка» или
  `/v1/agent/runs` → строка `agent:*` → отдельный воркер → billing guard → CLI.
- **Ключи и тиры**: `api_keys` (провайдер, тир free/paid, scopes `llm:*`, дневной и месячный
  лимит), cooldown по ключу и по паре ключ-модель, опция `key_tier` в запросе.
- **Учёт стоимости**: резерв под общей блокировкой (`routing/budget_*`) → `usage_log`; лимиты по
  ключу, проекту и общий дневной; отдельно — лимит числа запросов проекта.

### Цепочки (`routing/chains.py`)

| capability | порядок провайдеров |
|---|---|
| chat:fast | cerebras, groq, gemini, sambanova, zai, cloudflare |
| chat:smart | gemini, deepseek, sambanova, anthropic |
| chat:sales | anthropic, gemini, deepseek, sambanova |
| chat:code | cerebras, groq, openrouter, gemini, sambanova, cloudflare, anthropic, deepseek, openai |
| chat:edit | gemini, deepseek, anthropic |
| chat:deep | nvidia |
| prefilter / translate | groq, gemini, openrouter, sambanova, cloudflare / gemini, groq |
| structured | groq, gemini, anthropic, openai |
| vision | local, gemini, sambanova, openrouter, deepseek, openai |
| transcription / embedding | gemini, groq, openai / voyage, cohere |
| decision / speech / live | openrouter / gemini / gemini |
| video / image | gemini, heygen / gemini |

## 2. Мусор и мёртвый код

Символы, предлагаемые к удалению, намеренно названы по месту, а не по имени: deploy-гейт
docs name-sync не пропускает удаление публичного имени, которое всё ещё упоминается в `docs/`.

**Подтверждено, ссылок нет нигде:**

- `grep.exe.stackdump` в корне репозитория (попал вместе с коммитом `52206d2`).
- Неиспользуемые константы: `agent/login_status.py:23`, `providers/gemini_video.py:43`,
  `providers/model_scores.py:20`.
- ORM-классы без единого обращения: `db/models.py:149` и `db/models.py:206`. Таблицы остаются:
  на первую ссылается внешний ключ, вторую читает сырой SQL в `providers/observations.py`.
  Колонка связи с первой таблицей всегда пишется пустой.

**Используется только тестами** (кандидаты удалить вместе с тестом): две auth-зависимости в
`auth.py:34` и `auth.py:106`; старый расчёт дневной общей траты в `routing/cost_guard.py:38`.

**Обязательная, но не читаемая настройка:** `INTERNAL_SECRET` (`config.py:54`) требуется при
старте, код её не использует; `deploy-ops.md` называет её зарезервированной. Удаление меняет
требования к окружению — нужно решение владельца.

**Спящий код:** ветка Vivix выключена (`services/vivix_runtime.py` не отдаёт реализацию) — около
1000 строк в `src` и 1150 в тестах. Оставить или вынести — решение владельца; таблицы не трогать.

**Не мусор, хотя выглядит так:** флаги `AGENT_SUBSCRIPTION_*_TOOLS_*` читаются динамически
(`providers/subscriptions.py`); 53 из 69 моделей реестра не входят в ротацию, но доступны пином;
mistral не входит ни в одну цепочку, но доступен пином.

## 3. Дубли и размер

- `services/image_service.py:100-117` ≈ `services/speech_service.py:65-82` — один и тот же цикл
  выбора ключа и попытки.
- Одинаковый хвост dataclass результата: `image_service`, `llm_service`, `video_service`.
- Окружение Codex CLI собирается в двух местах (`agent/codex_cli.py`, `agent/login_probe.py`).
- Машина состояний клиентских инструментов повторена для Claude и Codex
  (`agent/claude_tool_turn.py`, `agent/codex_app_server.py`), и копии уже расходятся.
- Крупные файлы: `routes/proxy.py` 1699, `services/llm_service.py` 977, `routes/landing.py` 870,
  `services/job_queue.py` 879 строк. Функций длиннее 80 строк — 17, самые длинные:
  `codex_app_server` (247), `llm_service` (225), `claude_tool_turn` (224), `job_queue` (174).
- TODO/FIXME/HACK в `src` нет. `print` — только в CLI-скриптах.

## 4. Расхождения документации с кодом

| Где в docs | Что не так |
|---|---|
| `api.md` (видео), `routing.md` | цепочка video названа только gemini; в коде `gemini, heygen` |
| `api.md:160`, `architecture.md:509-513` | несуществующие пути и имена ассетов дашборда |
| `api.md` (опрос jobs) | имя модели ответа `JobResponse`; в коде `DeepJobResponse` |
| `api.md` | не описаны admin-маршруты `/admin/media/jobs/…`, `/mcp/video`, маршруты подписок и часть `/dashboard` |
| `architecture.md`, `roadmap.md`, `README.md` | ссылки на удалённые `routes/dashboard_render.py` и `providers/litellm_adapter.py` |
| `routing.md`, `providers.md`, `design/core-refactor.md` | старые имена констант ротации и cooldown подаются как действующие |
| `budget-reservations.md`, `architecture.md`, `media-receipts-plan.md` | названы тесты, которых в `tests/` нет |
| `providers.md` | нет строк heygen и vivix |
| `deploy-ops.md:22-24` | список игнорируемых правил ruff без `B008` |

Не проверено: соответствие прозы поведению сверх перечисленного.

## 5. Процесс поставки

- Гейты `quality` (ruff strict, vulture, diff-cover, name-sync) идут на каждом PR; vulture
  проверяет изменённый файл целиком.
- Каждый push в `master` запускает деплой, включая docs-only. Деплой берёт свежий `master`, а не
  коммит своего прогона: второй мёрж во время гейтов первого уедет вместе с ним.
- Часть эксплуатации всё ещё живёт на хосте вне репозитория (чистка `deep_jobs` за 7 дней,
  ретенция сессий Codex) — стоит внести в `infra/`.
- Открытый PR: #179 (только docs).

## 6. Покрытие тестами

Прогон на `4d9cec5`: 3354 passed, 35 failed, 140 skipped (Postgres-only), покрытие **93%** (16070 строк).

| Модуль | Покрытие | Замечание |
|---|---|---|
| `scripts/bootstrap.py` | 0% | ручной CLI |
| `agent/rpc.py` | 23% | на Windows занижено |
| `agent/codex_app_server.py` | 24% | занижено: его тесты на Windows падают; смотреть по Linux |
| `providers/auto_discover.py` | 40% | |
| `agent/run_worker.py` | 47% | точка входа воркера |
| `routes/admin.py` | 69% | |
| `routing/cost_guard.py` | 77% | |
| `routing/selector.py` | 86% | часть путей только под Postgres |
| большинство остальных | 89–100% | |

**Падающие на Windows (35, стабильно, в двух прогонах подряд; CI на Linux зелёный):**

- 32 — `test_agent_codex_app_server.py`: проверка «инертного домашнего каталога Codex» отказывает
  на Windows.
- 1 — `test_account_choices.py`: читает `docker-compose.yml` без `encoding="utf-8"`.
- 1 — `test_agent_client_tools.py`, 1 — `test_model_served_evidence.py`.

Плавающее зависание в тестах long-poll найдено позже и исправлено (#195).

**Чего не хватает перед рефакторингом `agent/`** (характеризующие тесты): остановка и перезапуск
воркера с run’ом в работе; ожидание квоты посреди run’а; ошибки протокола app-server; дедуп
одинаковых задач при нескольких аккаунтах; снятие конфигурации «сначала подписка» при
ожидающих задачах; таймаут sandbox self-test.

**Не проверено вживую:** tool-calling в `/v1/live` ни на одной модели Gemini (только фейки).

## 7. Рефакторинги (без изменения поведения)

Приоритет 1 — дешёвые и безопасные. Каждый пункт — отдельный PR.

| P | Что | Риск | Как проверяем |
|---|---|---|---|
| 1 | Убрать `grep.exe.stackdump`, добавить `*.stackdump` в `.gitignore` | нет | CI |
| 1 | Убрать три неиспользуемые константы и две ORM-модели (таблицы остаются) | низкий | полный набор SQLite+Postgres, vulture |
| 1 | Убрать функции, живущие только ради тестов, вместе с тестами | низкий | набор тестов, grep |
| 1 | `encoding="utf-8"` в тесте, читающем compose | нет | тест на Windows и Linux |
| 1 | Исправить расхождения из раздела 4 (docs-only) | нет | docs gate, ссылки по репозиторию |
| 2 | Общий цикл выбора ключа для image/speech | средний | тесты обоих сервисов без изменения ожиданий |
| 2 | Общий сборщик записи usage в `attempt.py` | средний | тесты attempt и бюджетов на Postgres |
| 2 | Общие колонки `get_job`/`get_jobs`; одна сборка окружения Codex | низкий | существующие тесты |
| 2 | Разрезать `routes/proxy.py` на speech, transcription, video, jobs, схемы | средний | снимок OpenAPI до и после совпадает; полный набор |
| 3 | HTML/JS из `health` — в шаблоны | низкий | снимки страниц |
| 3 | Разрезать обход chat в `llm_service` и выполнение задачи в `job_queue` | средний | сначала тесты на порядок обхода и учёт |
| 3 | Общий запуск и остановка процесса CLI (run, probe, login) | средний | сначала характеризующие тесты |
| 3 | Общая машина клиентских инструментов Claude и Codex | высокий | только после тестов на оба протокола |

## 8. Правила изменений

- Рефакторинг отдельно от исправлений; один логический change — один PR.
- Новое публичное имя должно упоминаться в `docs/`, удалённое — исчезнуть из `docs/`
  (включая этот файл), иначе deploy упадёт после мёржа.
- Перед мёржем локально: ruff strict, vulture, diff-cover, name-sync; в проде — нет активных
  live-сессий и подписочных run’ов (деплой пересоздаёт контейнеры).
- После выката: `/healthz`, `/v1/health`, тестовая задача jobs, transcribe.
- Данные из БД не удалять, ключи, лимиты и цены не менять без отдельного согласования.

## 9. Что не смотрели подробно

`routes/landing.py`, `dashboard_queries/views/requests`, часть модулей `agent/`
(`events`, `attachments`, `images`, `workspace`, `settings_guard`, `tools`, `login_*`),
seccomp/AppArmor, часть миграций и `init.sql`, цены провайдеров, vendored JS.
