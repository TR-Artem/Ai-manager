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

## Компоненты (этап 4)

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
    API --> UI[Web UI: дашборд, трекер, админка, аналитика]
    UI --> DB
    BT -->|каждые SLA_CHECK_INTERVAL_SECONDS| SLA[SLA-планировщик + sync Bitrix24]
    SLA --> DB
    SLA --> BX
    SLA --> NOTIF[notifications]
    NOTIF --> DB
```

Сервисы: `db`, `redis`, `api`, `worker`, `beat`, `mock-wazzup`, `mock-bitrix24`.
Фоновые beat-задачи: `dispatch_outbox` (2 сек), `recover_stuck_outbox`
(`OUTBOX_RECOVERY_INTERVAL_SECONDS`), `run_sla_and_sync`
(`SLA_CHECK_INTERVAL_SECONDS`, по умолчанию 60 сек).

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
- Маскирование (`mask_context`) только свободного текста контекста (текст сообщений,
  текстовые поля цитат, summary/reason) до LLM и в `ai_runs.request_payload_masked`;
  идентификаторы (`company.id`, `message_id`, `related_case_id`, `quote.message_id`),
  коды категорий, enum'ы, `required_data`/`missing_data` и таймстемпы не изменяются.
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
- `sla_due_at = add_working_minutes(now, rule.sla_minutes, working_hours)` — рабочие
  часы/календарь из `system_settings.working_hours` (timezone, workdays, start/end,
  holidays); в `case` сохраняются `assignee_employee_id` и `department_id`, создаётся
  `notifications(kind=assignee_notified)` и аудит `assignee_notified`.
- Приоритет Bitrix: `low→0`, `normal→1`, `high/critical→2`.
- Ветки `case.dispatch`: `create_task` (создание/переиспользование задачи по
  `UF_AI_CASE_ID`, подтверждение клиенту), `clarify_client` (шаблонный вопрос),
  `append_to_case` (комментарий с маркером или шаблонный ответ о статусе из Bitrix +
  `notifications(kind=repeat_question)`), `escalate_human` (`claim_high_risk`
  руководителю/manager + `notifications(kind=quality_control)`), `no_action`
  (закрытие информационного обращения). При предотвращении дублей пишутся аудиты
  `task_duplicate_prevented`, `comment_duplicate_prevented`,
  `outbound_duplicate_prevented` (вместе с `webhook_duplicate` используются в
  аналитике).

## SLA, контроль исполнения и уведомления

- `app/services/notifications.py`: `create_notification` идемпотентно создаёт запись
  по `(case_id, kind)` (повтор → существующая, аудит `notification_duplicate`; новое
  → аудит `notification_created`).
- `app/services/sla.py`:
  - `add_working_minutes(start, minutes, schedule)` — рабочие минуты с учётом
    `timezone` (zoneinfo), `workdays` (1=пн..7=вс), `start`/`end`, `holidays`
    (YYYY-MM-DD), переноса остатка на следующий рабочий интервал и старта вне окна;
  - `get_working_hours(db)` — из `system_settings.working_hours` с fallback на
    дефолт (Europe/Moscow, 09:00–18:00, будни) и логированием битого значения;
  - `run_sla_and_sync(db, now=None)` — для кейсов с `bitrix_task_id` в статусах
    `transferred_to_crm`/`in_progress`/`done`: `tasks.task.get`, синхронизация
    `3→in_progress`, обработка `5` (проверка `UF_RESULT_ACTION` ∈
    `prepared|sent|signed|provided`, иначе `result_validation_failed` и кейс остаётся
    `in_progress`; валидный результат → `done`, `completed_at`, `result_action`;
    `UF_RESULT_SENT_TO_CLIENT` истинно → `result_sent_to_client_at` и `closed`,
    иначе `done` + `result_awaits_sending`), напоминания по времени
    (`reminder_not_started`, `sla_approaching`, `sla_violated` + `manager_escalation`).
    Ошибки Bitrix по одному кейсу логируются/аудируются (`sla_sync_error`) и не
    прерывают остальные; повторный запуск не создаёт дублей уведомлений.
- Beat-задача `app.worker.tasks.run_sla_and_sync` каждые
  `SLA_CHECK_INTERVAL_SECONDS`; настройки `sla_not_started_reminder_minutes`,
  `sla_approaching_percent` читаются из `system_settings` с fallback на env
  (`TASK_NOT_STARTED_REMINDER_MINUTES`, `SLA_APPROACHING_PERCENT`).

## Аналитика и отчёты

- `app/services/analytics.py`: фильтры (`date_from`/`date_to` по UTC, `company_id`,
  `channel`, `department_id`, `category_id`, `employee_id`; по умолчанию последние
  30 дней), метрики ТЗ р. 19 (`inbound_messages`, `recognized_cases`,
  `auto_processed`, `transferred_to_tracker`, `classification_accuracy_proxy`,
  `routing_accuracy_proxy`, `duplicates_prevented`, `duplicates_created`,
  `time_to_task`, `integration_errors`, `workload`), выгрузки `export_csv`
  (UTF-8 BOM, `;`) и `export_xlsx` (openpyxl, листы «Сводка», «Нагрузка», «Ошибки»).
- Веб: `GET /analytics` (роли `admin`/`manager`/`tracker`) с формой фильтров и
  ссылками выгрузки; `GET /analytics/export?format=csv|xlsx&...` отдаёт файл
  `analytics_YYYYMMDD_HHMMSS.<ext>`; неверный формат → `400`, аноним → `302 /login`.

## Безопасность и эксплуатация

- `SecurityHeadersMiddleware`: `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`,
  `Permissions-Policy: geolocation=(), microphone=(), camera=()` для всех ответов.
- Kill switch `system_settings.automation_enabled=false`: в классификаторе и
  `dispatch_case` при `force_action is None` действия не выполняются (кейс
  `error_manual_review` + `manual_review_items(other, reason=automation_disabled)`),
  ручной `force_action` трекера работает; в UI показывается баннер.
- `app/scripts/export_dictionaries.py` — выгрузка справочников JSON/CSV без секретов
  и `app_users`; `scripts/backup_db.sh` / `scripts/restore_db.sh` — дамп/восстановление
  PostgreSQL через `docker compose exec -T db`; retention, поток данных в LLM и
  инциденты — `docs/security.md`, мониторинг — `docs/monitoring.md`, аварийный
  режим — `docs/emergency-manual.md`.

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

## Статус этапа 4 и ограничения

Все 4 укрупнённых этапа закрыты: приём событий и моки, AI-классификатор с
маскированием, маршрутизация/Битрикс24/outbound/группировка, ручная проверка и UI,
SLA с рабочими часами и эскалациями, аналитика и выгрузки, безопасность/эксплуатация,
нагрузочный прогон и пилот. **Вне рамок учебного контура:** реальные интеграции с
Wazzup/Битрикс24, платежи/бухгалтерские операции, реальные персональные данные,
автоматический retention-purge, TLS/инфраструктурная защита. Wazzup и Битрикс24
заменены моками; LLM по умолчанию `stub`.

## План замены моков на реальные системы

| Сейчас (этап 4) | Позже |
| --- | --- |
| `mocks/wazzup` (FastAPI + SQLite) | реальный вебхук Wazzup; мок остаётся эмулятором для dev |
| `mocks/bitrix24` (FastAPI + SQLite) | реальный REST-клиент Битрикс24 (webhook-токен) |
| `LLM_MODE=stub` | `LLM_MODE=real` через OpenAI-compatible провайдер с JSON Schema |

Замена ведётся за интерфейсами (`BitrixClient`, `wazzup_client.send_message`,
`ClassifierLLM`), чтобы бизнес-логика не зависела от транспорта.
