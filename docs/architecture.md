# Архитектура

## Контекст

«AI-диспетчер клиентских обращений» — сервис для ООО «АудитКонсалт», который
принимает обращения из групповых чатов клиентов (Telegram/MAX через Wazzup),
классифицирует их с помощью LLM и передаёт в Битрикс24 в виде задач нужному
исполнителю. Если классификация неоднозначна — обращение попадает в очередь
ручной проверки.

## Принципы

1. **Разделение ролей внешних систем.**
   - **Wazzup** — канал: только транспорт сообщений (входящие вебхуки и исходящие сообщения).
   - **Битрикс24** — учёт: задачи, комментарии, исполнители (на этапе 3).
   - **AI/LLM** — понимание: классификация текста в строгий JSON.
2. **Детерминированная маршрутизация (этап 3).** Решение «компания + категория →
   отдел → основной/резервный исполнитель» задаётся правилами (`routing_rules`) без
   участия LLM.
3. **Ручная проверка.** Низкая confidence, некорректный вывод ИИ, ненайденная компания,
   неактивный чат или ошибка интеграции ведут в очередь ручной проверки, а не в «тихую»
   потерю.
4. **Идемпотентность.** Каждое входящее событие фиксируется в `raw_events` с уникальным
   `idempotency_key`; повторная доставка не дублирует обращение. Outbox-сообщения,
   входящие сообщения и связи `case_messages` также идемпотентны.
5. **Надёжная очередь (outbox).** Обработка событий и вызовы LLM идут через
   `outbox_messages` с lease, backoff, recovery и переходом в `dead` с ручной проверкой.
6. **Моки вместо реальных интеграций.** Wazzup и Битрикс24 заменены локальными
   FastAPI-моками на SQLite; LLM имеет режим `stub` и OpenAI-compatible `real`.

## Компоненты (этап 2)

```mermaid
flowchart LR
    W[Mock Wazzup :8001] -->|HMAC вебхук| API[FastAPI api :8000]
    API --> DB[(PostgreSQL)]
    API --> R[(Redis)]
    R --> WK[Celery worker]
    R --> BT[Celery beat]
    BT --> R
    WK --> DB
    WK --> LLM[LLM: Stub / OpenAI-compatible]
    API --> UI[Веб-дашборд]
    BX[Mock Bitrix24 :8002] -.->|этап 3| WK
```

## Поток обработки события

```mermaid
sequenceDiagram
    participant MW as Mock Wazzup
    participant API as FastAPI
    participant DB as PostgreSQL
    participant BT as Celery beat
    participant WK as Celery worker
    participant LLM as LLM (stub/real)

    MW->>API: POST /api/v1/webhooks/wazzup (HMAC)
    API->>DB: raw_events(received) + outbox(raw_event.process) + audit
    API-->>MW: 202 accepted / 200 duplicate / 401 / 422
    loop каждые 2 сек
        BT->>DB: claim pending outbox (lease)
        BT->>WK: process_outbox_item(id)
    end
    WK->>DB: process_raw_event
    WK->>DB: inbound_messages + фильтрация + поиск чата/компании
    alt чат не найден / компания неактивна
        WK->>DB: raw_events(manual_review) + manual_review_items + audit
    else активный групповой чат, inbound
        WK->>DB: outbox(inbound_message.classify) + audit
    end
    WK->>DB: claim outbox(inbound_message.classify)
    WK->>DB: build_context + masking
    WK->>LLM: classification payload (JSON Schema)
    LLM-->>WK: strict JSON / ошибка
    WK->>DB: ai_runs (первый вызов, при необходимости repair)
    alt валидный результат
        WK->>DB: cases + case_messages + inbound_message.case_id + audit
        opt mode=manual / auto низкая confidence
            WK->>DB: manual_review_items + raw_event(manual_review)
        end
    else невалидный после repair
        WK->>DB: case(error_manual_review) + manual_review_item(invalid_ai_output)
    else transient/permanent ошибка LLM
        WK->>DB: rollback бизнес-изменений
        Note over WK,DB: transient → retry/backoff; permanent или max_attempts → dead + case + integration_error
    end
```

## Жизненный цикл outbox

- `claim_pending`: `pending` с `next_attempt_at <= now` → `processing`, `attempts += 1`,
  `next_attempt_at = now + OUTBOX_LEASE_SECONDS` (lease без миграции, через существующее
  поле).
- Успех: бизнес-изменения обработчика и `status=sent` фиксируются одной транзакцией.
- Ошибка: rollback; отдельной транзакцией:
  - `LLMPermanentError` или `attempts >= max_attempts` → `dead` + `manual_review_item
    (integration_error)`; для классификации при отсутствии case создаётся
    `case(error_manual_review)` и связи;
  - иначе `pending`, `next_attempt_at = now + min(base * 2^(attempts-1), max)`.
- `recover_stuck_outbox` (beat раз в `OUTBOX_RECOVERY_INTERVAL_SECONDS`) возвращает
  просроченные `processing` в `pending`.
- `dispatch_outbox` (beat каждые 2 сек) забирает пачку и ставит
  `process_outbox_item` в очередь.

## Обработка raw_event

1. Терминальные статусы (`processed`, `manual_review`, `failed`, `duplicate`) — выход.
2. Повторное сообщение `(channel, external_chat_id, external_message_id)` — выход.
3. Создаётся `inbound_messages` для любого валидного события.
4. Фильтрация: `direction != inbound` (`outbound_direction`/`system_direction`),
   `type == system` (`system_type`), `chat_type != group` (`unsupported_chat_type`) →
   `raw_event.processed` + аудит `message_filtered`.
5. Поиск чата `(channel, external_chat_id)` и компании: нет чата → `chat_not_found`;
   чат/компания неактивны → `company_inactive` → `raw_event.manual_review` + один
   `manual_review_items`.
6. Активный чат → outbox `inbound_message.classify` + `raw_event.processed` + аудит.

## Классификация

- Контекст: компания, справочник категорий/подкатегорий с `required_data` из активных
  правил, последние 10 сообщений чата, до 10 обращений компании, текущее сообщение.
- Маскирование счетов/карт/телефонов/паспортов/СНИЛС перед LLM и в
  `ai_runs.request_payload_masked`.
- Вызов LLM → валидация (Pydantic + бизнес-правила) → одна repair-попытка → создание
  `case`, `case_messages`, `ai_runs`, `manual_review_items` по режиму
  (`test`/`manual`/`auto`) и порогам confidence.
- Внешние действия (Битрикс24, исходящие сообщения) не выполняются.

## Точки расширения этапа 3

- **Маршрутизация**: после валидной классификации и `case.status=classified` —
  детерминированный выбор правила `routing_rules` (компания + категория/подкатегория) →
  отдел → основной/резервный исполнитель; при отсутствии — `manual_review_items
  (no_assignee)`.
- **CRM-интеграция**: отдельный outbox-топик (например `case.transfer_to_bitrix`) и
  клиент `Mock Bitrix24` (`tasks.task.add`, `task.commentitem.add`,
  `tasks.task.update`) с `UF_AI_CASE_ID`, обновлением `cases.bitrix_task_id`,
  `status=transferred_to_crm`.
- **Группировка 30–60 сек**: `grouping_key` в `cases` и отложенный топик/окно
  `GROUPING_WINDOW_SECONDS` для объединения добавлений/уточнений в существующее
  обращение (`related_case_id`, `case_messages`).
- **Исходящие сообщения и уточнения**: `outbound_messages` + outbox-топик отправки в
  Wazzup (`POST /mock/wazzup/messages`), шаблоны `message_templates`.
- **Ручная проверка и SLA**: CRUD-интерфейс, SLA-планировщик, эскалации, аналитика.

## План замены моков на реальные системы

| Сейчас (этап 2) | Позже |
| --- | --- |
| `mocks/wazzup` (FastAPI + SQLite) | реальный вебхук Wazzup; мок остаётся эмулятором для dev |
| `mocks/bitrix24` (FastAPI + SQLite) | реальный REST-клиент Битрикс24 (webhook-токен) |
| `LLM_MODE=stub` | `LLM_MODE=real` через OpenAI-compatible провайдер с JSON Schema |

Замена ведётся за интерфейсами (клиент Wazzup, клиент Битрикс24, `ClassifierLLM`),
чтобы бизнес-логика не зависела от транспорта.
