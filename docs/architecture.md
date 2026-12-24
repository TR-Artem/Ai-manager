# Архитектура

## Контекст

«AI-диспетчер клиентских обращений» — сервис для ООО «АудитКонсалт», который
принимает обращения из групповых чатов клиентов (Telegram/MAX через Wazzup),
классифицирует их с помощью LLM, детерминированно маршрутизирует по правилам и
передаёт в Битрикс24 в виде задач нужному исполнителю. Подтверждения и уточнения
клиенту отправляются только по шаблонам через Wazzup. Неоднозначные, неполные,
высокорисковые и проблемные обращения попадают в очередь ручной проверки трекера.

## Принципы

1. **Разделение ролей внешних систем.**
   - **Wazzup** — канал: входящие вебхуки и исходящие сообщения (мок).
   - **Битрикс24** — учёт: задачи, комментарии, исполнители, статусы (мок).
   - **AI/LLM** — понимание: классификация текста в строгий JSON, без выдуманных
     фактов, SLA, сотрудников и категорий.
2. **Детерминированная маршрутизация.** Решение «компания + категория/подкатегория →
   отдел → основной/заместитель/резервный исполнитель, SLA, приоритет» задаётся
   активными `routing_rules` (с fallback на правила компании и глобальные) без
   участия LLM.
3. **Ручная проверка.** Низкая confidence, некорректный вывод ИИ, отсутствие
   правила/исполнителя/SLA/приоритета, неясная связь, претензия, ошибка интеграции
   или выключенная автоматизация ведут в `manual_review_items`, а не в «тихую»
   потерю.
4. **Идемпотентность.** Внешние события (`raw_events`), outbox-сообщения,
   входящие/исходящие сообщения, связи `case_messages`, задачи Битрикс24
   (поиск по `UF_AI_CASE_ID`), комментарии (маркер `[ai-case:<id>]`) и manual
   review защищены уникальными ключами и проверками.
5. **Надёжная очередь (outbox).** Все внешние вызовы (LLM, Битрикс24, Wazzup,
   группировка) идут через `outbox_messages` с lease, backoff, recovery и
   переходом в `dead` с ручной проверкой.
6. **Моки вместо реальных интеграций.** Wazzup и Битрикс24 заменены локальными
   FastAPI-моками на SQLite; LLM имеет режимы `stub` и OpenAI-compatible `real`.
7. **Шаблонные исходящие.** AI не генерирует свободный текст клиенту: только
   активные шаблоны `message_templates`, без обещаний SLA; подтверждение — только
   после успешной регистрации задачи.

## Компоненты (этап 3)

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
    WK --> BX[Mock Bitrix24 :8002]
    WK -->|исходящие| W
    API --> UI[Web UI: дашборд, трекер, админка]
    UI --> DB
```

Сервисы: `db`, `redis`, `api`, `worker`, `beat`, `mock-wazzup`, `mock-bitrix24`.

## Полный поток обработки

```mermaid
sequenceDiagram
    participant MW as Mock Wazzup
    participant API as FastAPI
    participant DB as PostgreSQL
    participant BT as Celery beat
    participant WK as Celery worker
    participant LLM as LLM (stub/real)
    participant BX as Mock Bitrix24

    MW->>API: POST /api/v1/webhooks/wazzup (HMAC)
    API->>DB: raw_events + outbox(raw_event.process) + audit
    API-->>MW: 202 accepted / 200 duplicate / 401 / 422
    loop каждые 2 сек
        BT->>DB: claim pending outbox (lease)
        BT->>WK: process_outbox_item(id)
    end
    WK->>DB: process_raw_event
    WK->>DB: inbound_messages(processing_status) + фильтры + чат/компания
    alt filtered / неизвестный чат / неактивная компания
        WK->>DB: processing_status=filtered|manual_review (+ manual_review_item)
    else активный групповой inbound
        WK->>DB: processing_status=pending + schedule chat.group.flush (окно 30–60 сек / 0 / short reply)
    end
    WK->>DB: claim outbox(chat.group.flush)
    WK->>DB: pending-сообщения -> buffered; classify_bundle
    WK->>LLM: context (awaiting_case, recent, categories) + masking
    LLM-->>WK: 12 полей / {"requests":[{12 полей + source_message_ids}]}
    WK->>DB: ai_runs + case(ы) + case_messages + inbound_messages.case_id
    alt ответ на awaiting_clarification
        WK->>DB: обновить родителя; missing_data пуст -> case.dispatch(create_task)
        WK->>DB: missing_data не пуст -> повторное уточнение (outbound)
    else invalid после repair
        WK->>DB: case(error_manual_review) + manual_review(invalid_ai_output)
    else auto + confidence >= threshold + automation on
        WK->>DB: case(classified) + outbox(case.dispatch)
    else manual / auto низкая confidence / automation off
        WK->>DB: case(error_manual_review) + manual_review(low_confidence/other)
    end
    WK->>DB: claim outbox(case.dispatch)
    WK->>DB: resolve_route (routing_rules) -> employee/sla/priority
    WK->>BX: tasks.task.list(UF_AI_CASE_ID) / tasks.task.add / get / comments
    BX-->>WK: task_id / status / comments
    WK->>DB: case(transferred_to_crm) + outbound(confirmation/clarification) + outbox(outbound.send)
    WK->>DB: claim outbox(outbound.send)
    WK->>MW: POST /mock/wazzup/messages (idempotency_key)
    MW-->>WK: message_id (accepted/duplicate)
    WK->>DB: outbound(sent) + audit outbound_sent
```

## Жизненный цикл outbox

- `claim_pending`: `pending` с `next_attempt_at <= now` → `processing`, `attempts += 1`,
  lease `next_attempt_at = now + OUTBOX_LEASE_SECONDS`.
- Успех: бизнес-изменения обработчика и `status=sent` фиксируются одной транзакцией.
- Ошибка: rollback бизнес-изменений; отдельной транзакцией:
  - `LLMPermanentError`, `BitrixPermanentError`, `WazzupPermanentError` или
    `attempts >= max_attempts` → `dead` + побочные эффекты по топику
    (`integration_error` manual review, `outbound_messages.status=failed`, аудит
    `outbound_failed` и т.д.);
  - иначе `pending`, `next_attempt_at = now + min(base * 2^(attempts-1), max)`.
- `recover_stuck_outbox` (beat) возвращает просроченные `processing` в `pending`.
- `dispatch_outbox` (beat каждые 2 сек) забирает пачку и ставит в очередь worker.

## Обработка raw_event и группировка

1. Терминальные статусы raw_event и повтор `(channel, chat, message)` — выход.
2. Создаётся `inbound_messages` с `processing_status`:
   - `filtered` — outbound/system/не-групповой чат/`type=system`;
   - `manual_review` — чат не найден, чат/компания неактивны;
   - `pending` — активный групповой inbound; вызывается
     `schedule_chat_group_flush`.
3. Группировка (`app/services/grouping.py`):
   - окно: `company.settings.grouping_window_seconds` → `system_settings` → env
     (default 45); `0` — немедленная обработка;
   - pending `chat.group.flush` на чат один; каждое новое сообщение сдвигает
     `next_attempt_at = min(now + window, group_started_at + 2*window)` (max-wait
     2 окна);
   - ответ на уточнение (цитата исходящего уточнения или ровно один
     `awaiting_clarification`-кейс + короткий ответ) обрабатывается немедленно;
   - `flush_chat_group` берёт до 20 pending-сообщений, помечает `buffered`,
     вызывает `classify_bundle`; при исключении транзакция откатывается, сообщения
     снова `pending`, outbox делает retry/backoff.

## Классификация пакета

- Для одного сообщения LLM возвращает прежние 12 полей.
- Для пакета N>1 — `{"requests": [{...12 полей..., "source_message_ids": [...]}]}`;
  каждый `message_id` пакета входит ровно в один элемент; один элемент = одно
  обращение, несколько элементов = независимые обращения.
- Контекст: компания, справочник активных категорий/подкатегорий с `required_data`
  (по правилам, включая глобальные), последние 10 сообщений чата, до 10 обращений
  компании, `awaiting_case` (если есть кейс в `awaiting_clarification`: id, summary,
  category/subcategory, required_data/missing_data, исходные сообщения), список
  допустимых действий и статусов, текущие сообщения пакета.
- Маскирование счетов/карт/телефонов/паспортов/СНИЛС до LLM и в
  `ai_runs.request_payload_masked`.
- Вызов LLM → валидация (Pydantic + бизнес-правила + покрытие `source_message_ids`)
  → одна repair-попытка → создание кейсов/обновление awaiting-родителя.

## Режимы классификации

| Режим | Автоматизация включена | Автоматизация выключена |
| --- | --- | --- |
| `test` | `case.status=classified`, аудит `classification_shadow`, **dispatch не создаётся** | то же (внешних действий нет) |
| `manual` | `case.status=error_manual_review`, `manual_review_items(other)` | `error_manual_review` + `other` с `reason=automation_disabled, scope` |
| `auto` | `confidence >= auto_threshold` → `classified` + `case.dispatch`; иначе `error_manual_review` + `low_confidence` | `error_manual_review` + `other` с `reason=automation_disabled, scope` |

Автоматизация проверяется на всех уровнях: `system_settings.automation_enabled`,
`companies.automation_enabled`, `chats.automation_enabled`,
`categories.automation_enabled`. Ручное подтверждение (`force_action`) в action
engine игнорирует выключенную автоматизацию.

Ответ на уточнение (родитель в `awaiting_clarification`): сообщения привязываются к
родителю, обновляются `required_data/missing_data/summary/confidence/urgency/reason/
ai_output/recommended_action`; если `missing_data` пуст — `parent.status=classified`,
`recommended_action=create_task`, outbox `case.dispatch(force_action=create_task,
idempotency=case:<parent_id>:dispatch:clarify:<message_id>)`, аудит
`clarification_resolved`; иначе повторное уточнение с ключом
`outbound:<parent_id>:clarification:<message_id>` и аудит
`clarification_still_missing`.

## Action engine и маршрутизация

- `resolve_route` ищет активное правило в порядке: компания+категория+подкатегория →
  компания+категория → глобальное+категория+подкатегория → глобальное+категория
  (первое по `created_at, id`).
- Исполнитель: override (если активен/доступен/есть bitrix id) → основной →
  заместитель основного → резервный; иначе `no_assignee` (`no_available_assignee`).
- Нет правила → `no_assignee` (`rule_not_found`); нет SLA/приоритета →
  `other` (`missing_sla`/`missing_priority`). Случайные исполнители и выдуманные
  сроки не подставляются.
- `sla_due_at = now + sla_minutes` (wall-clock, без рабочих часов — этап 4).
- Приоритет Bitrix: `low→0`, `normal→1`, `high/critical→2`.
- Ветки `case.dispatch`: `create_task` (создание/переиспользование задачи по
  `UF_AI_CASE_ID`, подтверждение клиенту), `clarify_client` (шаблонный вопрос),
  `append_to_case` (комментарий с маркером или шаблонный ответ о статусе из Bitrix),
  `escalate_human` (`claim_high_risk` руководителю/manager), `no_action`
  (закрытие информационного обращения).

## Ручная проверка и роли

- Очередь `manual_review_items` доступна ролям `admin`, `tracker`, `manager`:
  список с фильтрами (`status`, `company_id`, `reason`), сортировка
  `claim_high_risk` первыми, затем по дате; детальная страница с исходным
  сообщением, контекстом переписки, предложением AI/ошибкой и формой решения.
- Решение `confirm`/`correct` обновляет кейс, закрывает элемент (`resolved`,
  `resolved_by`, `resolved_at`, `resolution`), ставит `case.status=classified` и
  создаёт `case.dispatch` с `force_action`, `manual_review_id` и опциональным
  `assignee_override`.
- Админка `/admin/*` доступна только роли `admin`: компании, чаты, отделы,
  сотрудники, категории/подкатегории, правила маршрутизации, шаблоны, настройки,
  пользователи. Все действия — через HTML-формы с CSRF и flash-сообщениями.
- Аутентификация: `app_users` (PBKDF2-хэши), сессия Starlette в подписанной cookie
  `ai_manager_session`, CSRF-токен в сессии, редирект анонимных HTML-запросов на
  `/login`, `403` при недостатке роли.

## Границы этапа 3 / этапа 4

На этапе 3 **не реализованы** (этап 4): SLA-планировщик/напоминания/эскалации по
срокам, аналитика/отчёты/экспорт, расширенный kill switch (есть только флаги
`automation_enabled`), финальный пилот и нагрузочное тестирование, реальные
интеграции Wazzup/Битрикс24. Рабочие часы для SLA и повторные эскалации — этап 4.

## План замены моков на реальные системы

| Сейчас (этап 3) | Позже |
| --- | --- |
| `mocks/wazzup` (FastAPI + SQLite) | реальный вебхук Wazzup; мок остаётся эмулятором для dev |
| `mocks/bitrix24` (FastAPI + SQLite) | реальный REST-клиент Битрикс24 (webhook-токен) |
| `LLM_MODE=stub` | `LLM_MODE=real` через OpenAI-compatible провайдер с JSON Schema |

Замена ведётся за интерфейсами (`BitrixClient`, `wazzup_client.send_message`,
`ClassifierLLM`), чтобы бизнес-логика не зависела от транспорта.
