# aibroker-openai-gpt-live-1-2-20261227: проверка и блокеры

Дата: 2026-12-27. Проект: aibroker. Исполнитель: broker-codex.
Статус: заблокировано до реализации. Версия исходников: 0.1.1
(pyproject.toml и src/aibroker/__init__.py). Версия выпуска не проверена.
Изменений поведения, конфигурации и каталога нет. Git не использовался.

## Проверенные факты

- CLAUDE.md требует обновления документации Haiku-субагентом до выпуска;
  при недоступности Haiku требует сообщить конкретный блокер. Доступного
  исполнителя Haiku в текущем окружении нет.
- src/aibroker/routes/live.py и services/live_service.py описывают Gemini live.
  В provider_specs/openai.py нет GPT-Live; defaults используют gpt-5/gpt-5-mini.
  Фактический probe использует gpt-4o-mini через chat/completions, а не gpt-5.
- health_probes.py трактует неожиданный ответ, включая 404 модели, как unknown.
  Успешный список моделей сам по себе не доказывает наличие оплаченного бюджета.
- Официальная страница https://developers.openai.com/api/docs/models/gpt-live-1.2
  подтверждает отдельный Live endpoint v1/live/sessions и ставки
  audio active $0.05/min, video $0.07/min, standby $0.02/min;
  backend model/tool usage отдельно.
- https://developers.openai.com/api/reference/resources/live/methods/create/
  описывает WebRTC offer/answer и video H.264 в initial offer.
  Полная проверка WS schemas, ошибок и close не выполнена.

## Технические доказательства

1. Room task_get с events=40 для этой карточки вернул:
   `MCP tool call requires approval, but approval policy is never`.
   История, дубли и уже полученные ответы владельца недоступны.
2. Попытка передачи блокеров через room_post адресату broker-pm в этой же
   карточке вернула тот же отказ. Доставка PM не состоялась.
3. Команда `python -m pytest tests/test_live.py tests/test_health_probes.py -q`
   завершилась с exit=1: `/usr/local/bin/python: No module named pytest`.
   Тесты не запустились; положительного результата нет. uv/pytest в PATH нет.
4. Реальных вызовов OpenAI, чтения секретов, изменений лимитов и выпуска не было.
   Сохранённый credential, организация, кредиты и доступность модели не проверены.
5. Независимый ОТК, CI и фактический результат выпуска не проверены.

## Запрос PM/координатору — не выполненные действия

Проект aibroker; роль broker-codex; операция: история карточки и запись отчёта
PM/ОТК, затем штатный masked credential/model probe; среда: managed executor,
prod только штатным masked probe; срок: до продолжения этой карточки.
Просьба координатору передать запрос владельцу ресурса. Секреты не нужны.

Варианты снятия зависимостей:

- Предоставить разрешённый Room и masked probe канал либо передать историю,
  ответы владельца и masked результат исполнителю через карточку.
- Предоставить Haiku для обязательного обновления документации либо получить
  решение владельца об альтернативе. Самостоятельно обходить правило нельзя.
- Предоставить подготовленное тестовое окружение с зависимостями проекта.

После снятия блокеров: сверить историю и дубли, проверить полные official
WS/WebRTC contracts, реализовать явный отдельный transport, проверить scopes,
reservation и duration billing, выполнить mock/regression проверки и независимый
ОТК. Живой smoke возможен только после подтверждения ключа связанной организации
и выделенного бюджета. Затем проверить фактический выпуск.
