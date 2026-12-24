# Контракты API

## Внутренние health-эндпоинты

### `GET /health/live`

```json
200 {"status": "ok", "service": "api"}
```

### `GET /health/ready`

Проверяет `SELECT 1` в PostgreSQL и `PING` в Redis (короткий таймаут).

```json
200 {"status": "ok", "checks": {"database": "ok", "redis": "ok"}}
```

При сбое — `503`:

```json
503 {"status": "unavailable", "checks": {"database": "ok", "redis": "error"}}
```

## Единый конверт ошибок приложения

```json
{"error": {"code": "internal_error", "message": "Внутренняя ошибка сервера"}}
```

## Вебхук Wazzup

`POST /api/v1/webhooks/wazzup`

### Подпись

Заголовок `X-Webhook-Signature` = HMAC-SHA256 (hex) от **сырых байтов тела запроса**
ключом `WEBHOOK_SECRET`. Сравнение выполняется через `hmac.compare_digest`. Нет или
неверная подпись → `401`:

```json
{"error": {"code": "invalid_signature", "message": "Неверная или отсутствующая подпись"}}
```

### Тело события

```json
{
  "event_id": "evt_...",
  "channel": "telegram",
  "chat_id": "tg-demo-001",
  "chat_type": "group",
  "message_id": "msg_...",
  "author": {"id": "user_...", "name": "Иван Иванов"},
  "direction": "inbound",
  "type": "text",
  "text": "Здравствуйте, выставите счёт",
  "quote": null,
  "attachments": [],
  "timestamp": "2026-01-01T12:00:00Z"
}
```

| Поле | Описание |
| --- | --- |
| `event_id`, `chat_id`, `message_id` | обязательные непустые строки |
| `channel` | `telegram` \| `max` (обязателен) |
| `chat_type` | строка, default `group` |
| `author` | `{id: str\|null, name: str\|null}` или `null` |
| `direction` | `inbound` \| `outbound` \| `system`, default `inbound` |
| `type` | строка, default `text` |
| `text` | строка или `null` |
| `quote` | JSON-объект или `null` |
| `attachments` | массив JSON-объектов, default `[]` |
| `timestamp` | timezone-aware datetime (naive → 422) |

Лишние поля верхнего уровня игнорируются схемой, но сырой JSON сохраняется в
`raw_events.payload`.

### Идемпотентность

`idempotency_key = f"{channel}:{chat_id}:{message_id}"`.

### Ответы и транзакция

1. `400`/`422`: некорректный JSON или схема → конверт ошибки, в БД ничего не
   пишется.
2. Новое событие (`202`), атомарно: `raw_events(status=received)` +
   `outbox_messages(topic=raw_event.process, aggregate_type=raw_event,
   aggregate_id=raw_event.id, idempotency_key=raw_event:<id>:process,
   payload={raw_event_id: <id>}, status=pending, next_attempt_at=now)` +
   `audit_log(action=webhook_accepted)`; после commit best-effort
   `dispatch_outbox.delay()` (недоступность Redis не ломает ответ):

```json
202 {"status": "accepted", "raw_event_id": "...", "message_id": "..."}
```

3. Дубликат (тот же `channel`/`chat_id`/`message_id`, в т.ч. с новым `event_id`): при
   нарушении уникальности `raw_events.idempotency_key` — rollback, запись аудита
   `webhook_duplicate`, новый outbox не создаётся:

```json
200 {"status": "duplicate", "raw_event_id": "...", "message_id": "..."}
```

### Пример curl

```bash
BODY='{"event_id":"evt_1","channel":"telegram","chat_id":"tg-demo-001","message_id":"msg_1","text":"Выставите счёт","timestamp":"2026-01-01T12:00:00Z"}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "dev-webhook-secret" -hex | awk '{print $NF}')
curl -sS -X POST http://localhost:8000/api/v1/webhooks/wazzup \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Signature: $SIG" \
  -d "$BODY"
```

## Outbox

Топики и payload:

| `topic` | `payload` | Idempotency key | Обработчик |
| --- | --- | --- | --- |
| `raw_event.process` | `{"raw_event_id": "<uuid>"}` | `raw_event:<id>:process` | `app.services.ingestion.process_raw_event` |
| `chat.group.flush` | `{"chat_id": "<uuid>", "company_id": "<uuid>", "group_started_at": "<iso>"}` | `chat:<chat_id>:group:<first_message_id>` | `app.services.grouping.flush_chat_group` |
| `inbound_message.classify` | `{"inbound_message_id": "<uuid>"}` | `inbound_message:<id>:classify` | `app.services.classifier.service.classify_inbound_message` (совместимость/тесты) |
| `case.dispatch` | `{"case_id": "<uuid>", "force_action": null\|"create_task"\|"append_to_case"\|"clarify_client"\|"no_action"\|"escalate_human", "manual_review_id": null\|"<uuid>", "assignee_override": null\|"<uuid>"}` | `case:<id>:dispatch`, `case:<id>:dispatch:mr:<mr_id>`, `case:<id>:dispatch:clarify:<msg_id>` | `app.services.dispatch.dispatch_case` |
| `outbound.send` | `{"outbound_message_id": "<uuid>"}` | `outbound-send:<outbound_id>` | `app.services.outbound.send_outbound_message` |

`chat.group.flush` создаётся/сдвигается при каждом входящем сообщении активного чата.
Если в чате есть `awaiting_clarification`-кейс и сообщение похоже на короткий ответ
(цитата на исходящее уточнение или ровно один awaiting-кейс + длина <= 200/цифры/«да»/
«готово»/«отправьте»), flush ставится на `now`. Иначе `next_attempt_at` =
`min(now + window, group_started_at + 2*window)`, где `window` берётся из
`company.settings.grouping_window_seconds` → `system_settings.grouping_window_seconds`
→ `GROUPING_WINDOW_SECONDS` (default 45; 0 — без задержки).

Статусы `OutboxStatus`: `pending`, `processing`, `sent`, `failed`, `dead`.
Статусы `inbound_messages.processing_status`: `pending`, `buffered`, `classified`,
`manual_review`, `filtered` (индекс `(external_chat_id, processing_status)`).

Механика (`app/services/outbox.py`):

- `claim_pending`: `pending` с `next_attempt_at <= now`, `FOR UPDATE SKIP LOCKED`,
  перевод в `processing`, `attempts += 1`, lease через
  `next_attempt_at = now + OUTBOX_LEASE_SECONDS`.
- Успех обработчика и `status=sent, processed_at=now` — в одной транзакции.
- Ошибка: rollback бизнес-изменений; отдельной транзакцией:
  - `LLMPermanentError`, `BitrixPermanentError`, `WazzupPermanentError` или
    `attempts >= max_attempts` → `dead`, `last_error`, аудит `outbox_dead`;
    - `raw_event.process` — `raw_event.status=failed`, `error_message`, один
      `manual_review_item(reason=integration_error, raw_event_id)`;
    - `inbound_message.classify` — `case(error_manual_review)`, связи сообщений, один
      `manual_review_item(integration_error)`;
    - `case.dispatch` — `case.status=error_manual_review` и один
      `manual_review_item(reason=integration_error, case_id)` (без дублей по case_id);
    - `outbound.send` — `outbound_messages.status=failed`, `error`, аудит
      `outbound_failed`, при наличии `case_id` — один `manual_review_item
      (integration_error, case_id)`;
    - `chat.group.flush` — pending-сообщения чата привязываются к одному
      `case(error_manual_review)` (`case_messages`, `inbound_message.case_id`,
      `processing_status=manual_review`) + `manual_review_item(integration_error)`;
  - `OutboundTemplateError` (шаблон не найден/неактивен) дополнительно пишет аудит
    `outbound_template_missing` при каждой неудачной попытке (retry → dead);
  - иначе → `pending`, `last_error`, `next_attempt_at = now +
    min(OUTBOX_BASE_BACKOFF_SECONDS * 2^(attempts-1), OUTBOX_MAX_BACKOFF_SECONDS)`,
    аудит `outbox_retry_scheduled`; для `outbound.send` в `outbound_messages.error`
    сохраняется текст ошибки.
- `recover_stuck`: `processing` с истёкшим `next_attempt_at` → `pending` с
  `next_attempt_at=now`.
- Celery beat: `dispatch-outbox` каждые 2 сек, `recover-stuck-outbox` каждые
  `OUTBOX_RECOVERY_INTERVAL_SECONDS`; задачи `app.worker.tasks.dispatch_outbox`,
  `app.worker.tasks.process_outbox_item`, `app.worker.tasks.recover_stuck_outbox`, `ping`.

## Action engine (`case.dispatch`)

`dispatch_case(db, case_id, force_action=None, assignee_override=None, manual_review_id=None)`
идемпотентен:

- `create_task`: детерминированная маршрутизация (`routing_rules` по приоритету
  компания+категория+подкатегория → компания+категория → глобальное+подкатегория →
  глобальное+категория); исключения `rule_not_found`/`no_available_assignee` →
  `manual_review_items(no_assignee)`, `missing_sla`/`missing_priority` →
  `manual_review_items(other)`. Поиск существующей задачи по `UF_AI_CASE_ID` до
  создания (идемпотентность при ретраях), поля `TITLE`, `DESCRIPTION`,
  `RESPONSIBLE_ID`, `CREATED_BY=BITRIX_SERVICE_USER_ID`, `DEADLINE`, `PRIORITY`,
  `TAGS`, `UF_AI_*`, `UF_CRM_TASK=["CO:<bitrix_crm_company_id>"]` (если задан).
  Успех: `case.status=transferred_to_crm`, `bitrix_task_id`, `transferred_at`,
  `sla_due_at`, аудит `task_created`, outbound-подтверждение
  (`confirmation_task_registered` / `confirmation_consultation_registered`,
  `idempotency_key=outbound:<case_id>:confirmation`).
- `clarify_client`: при пустом `missing_data` → `manual_review_items(other,
  reason=missing_data_empty)`. Иначе шаблон `clarification_generic`,
  `{{ missing_data }}` = подписи `amount→сумма`, `counterparty→контрагент`,
  `basis→основание` (неизвестные коды как есть), `case.status=awaiting_clarification`,
  outbound `outbound:<case_id>:clarification` (повторный dispatch того же
  уточнения не создаёт дубль; ручное уточнение после предыдущего использует
  `outbound:<case_id>:clarification:mr:<manual_review_id>`), аудит
  `clarification_sent`.
- `append_to_case`: требуется `related_case_id` существующего кейса той же компании
  (`unclear_link`), у родителя должен быть `bitrix_task_id` (иначе `unclear_link`,
  `reason=related_has_no_task`). Для `clarification`: `tasks.task.get`, маппинг
  статуса Bitrix `2→новая, 3→в работе, 4→ожидает проверки, 5→выполнена,
  6→отложена, иной→статус <code>`, шаблон `clarification_status_reply`
  (`outbound:<case_id>:status_reply`), аудит `status_reply_sent`,
  `closed/result_action=status_reported`. Для `addition`/`task`: комментарий к
  задаче с маркером `[ai-case:<case_id>]`, проверка существующих комментариев
  (`task.commentitem.getlist`), `closed/result_action=comment_added`, аудит
  `case_comment_added`. Если родитель в `awaiting_clarification` — fallback-обновление
  родителя (сообщения переносятся к нему, при пустом `missing_data` создаётся
  `case.dispatch(force_action=create_task)`, иначе повторное уточнение).
- `escalate_human`: `claim` (или явный `force_action=escalate_human`) →
  `manual_review_items(claim_high_risk, assigned_to=руководитель отдела правила или
  сотрудник role=manager, fallback bitrix_user_id=103)`; иначе `other` с
  `reason=escalated_by_classifier`.
- `no_action`: `case.status=closed`, `closed_at`, `result_action=no_action`, аудит
  `case_closed_informational`.
- При выключенной автоматизации (`system_settings.automation_enabled`,
  `companies/chats/categories.automation_enabled`) и `force_action is None` —
  `manual_review_items(other, reason=automation_disabled, scope=global|company|chat|category)`,
  `case.status=error_manual_review`, без задач и сообщений клиенту.
- Дубли manual review исключаются по `(case_id, reason)` / `(raw_event_id, reason)`.

## Исходящие сообщения (`outbound_messages`)

- Только шаблонные тексты из активных `message_templates` (свободный текст AI
  клиенту не генерируется).
- `get_or_create_outbound`: уникальный `idempotency_key`; при существующем ключе
  возвращается существующая запись без изменения текста/статуса; при создании
  `status=pending` + outbox `outbound.send` с ключом `outbound-send:<outbound_id>`.
- `send_outbound_message`: `status=sent` → выход без HTTP-вызова; вызов
  `POST {MOCK_WAZZUP_URL}/mock/wazzup/messages` с `idempotency_key`;
  200/201 → `status=sent`, `external_message_id`, `sent_at`, аудит `outbound_sent`;
  сеть/таймаут/429/5xx → `WazzupTransientError` (retry outbox); 4xx →
  `WazzupPermanentError` (сразу dead).
- Шаблоны: `clarification_generic`, `confirmation_task_registered`,
  `confirmation_consultation_registered`, `clarification_status_reply`. Отсутствие
  активного шаблона — `OutboundTemplateError` (retry → dead, аудит
  `outbound_template_missing`).

## SLA, уведомления и синхронизация статусов

- `app/services/notifications.py::create_notification(db, *, case_id, employee_id, kind,
  payload=None)` — идемпотентно по `(case_id, kind)`; повтор возвращает существующую
  запись (аудит `notification_duplicate`), новое — `notification_created`.
  `NotificationKind`: `assignee_notified`, `reminder_not_started`, `sla_approaching`,
  `sla_violated`, `manager_escalation`, `result_validation_failed`,
  `result_awaits_sending`, `quality_control`, `repeat_question`, `other`.
- `create_task` в `dispatch_case` дополнительно: `sla_due_at =
  add_working_minutes(now, rule.sla_minutes, working_hours)`, `DEADLINE` = этот ISO,
  `cases.assignee_employee_id`/`department_id`, `notifications(assignee_notified)` +
  аудит `assignee_notified`; при переиспользовании существующей задачи — аудит
  `task_duplicate_prevented`; для комментария-дубля — `comment_duplicate_prevented`;
  для исходящего дубля — `outbound_duplicate_prevented`.
- `escalate_human` (`claim`) дополнительно создаёт `notifications(quality_control,
  payload={"reason":"claim", ...})` + аудит `quality_control_created`;
  `append_to_case` для `clarification` (ответ о статусе) — `notifications
  (repeat_question)` + аудит `repeat_question_created`.
- `run_sla_and_sync(db, now=None)` и beat-задача
  `app.worker.tasks.run_sla_and_sync` (каждые `SLA_CHECK_INTERVAL_SECONDS`):
  - `tasks.task.get` для кейсов с `bitrix_task_id` в `transferred_to_crm`/`in_progress`/
    `done`; ошибка Bitrix по кейсу → аудит `sla_sync_error` (поле `transient`),
    прогон продолжается;
  - Bitrix `status=3` → `case.status=in_progress` (аудит `task_status_synced`);
  - Bitrix `status=5`: `UF_RESULT_ACTION` ∈ `{prepared, sent, signed, provided}`.
    Если поле отсутствует/недопустимо → кейс остаётся `in_progress`,
    `notifications(result_validation_failed)` + аудит `result_validation_failed`.
    Если валидно → `case.status=done`, `completed_at=now`, `result_action=<код>`,
    аудит `task_completed`; `UF_RESULT_SENT_TO_CLIENT` истинно (`true`/`"true"`/`"Y"`/
    `"1"`/`1`/`"yes"`) → `result_sent_to_client_at` (если null), аудит
    `result_sent_to_client_recorded`, `case.status=closed`, `closed_at=now`; иначе
    кейс остаётся `done` + `notifications(result_awaits_sending)`;
  - напоминания по времени: `reminder_not_started` при `now >= transferred_at +
    sla_not_started_reminder_minutes` (статус `transferred_to_crm` или Bitrix `2`),
    аудит `assignee_reminder_sent`; `sla_approaching` при `now >= transferred_at +
    (sla_due_at - transferred_at) * pct/100` и `now <= sla_due_at` (активные
    `transferred_to_crm`/`in_progress`), аудит `sla_approaching_notified`;
    `sla_violated` при `now > sla_due_at` + `manager_escalation` руководителю отдела
    (`department.head_employee_id`) или fallback сотруднику `role=manager` (103),
    аудиты `sla_violated`/`manager_escalated`. Повторный запуск не создаёт дублей
    уведомлений и не повторяет аудит переходов.
  - Возвращает счётчики: `cases_checked`, `status_synced`, `completed`, `closed`,
    `result_validation_failed`, `result_sent_to_client`, `reminder_not_started`,
    `sla_approaching`, `sla_violated`, `manager_escalation`, `notifications_created`,
    `errors`.

## Аналитика и выгрузки

### `GET /analytics`

Доступно ролям `admin`, `manager`, `tracker`. Query-параметры фильтров:
`date_from`, `date_to` (ISO date, UTC, включительно; по умолчанию последние 30 дней),
`company_id`, `channel` (`telegram`|`max`), `department_id`, `category_id`,
`employee_id`. Возвращает HTML-страницу с карточками метрик, таблицами нагрузки/
ошибок и ссылками на выгрузку с текущими фильтрами. Аноним → `302 /login`.

### `GET /analytics/export`

Query: `format=csv|xlsx` + те же фильтры. `GET`, CSRF не требуется.
Ответ `200`:

- `Content-Disposition: attachment; filename="analytics_YYYYMMDD_HHMMSS.csv"` или
  `.xlsx`;
- CSV: `text/csv; charset=utf-8`, UTF-8 BOM, разделитель `;`, колонки
  `Код;Показатель;Значение;Примечание`, секции «Нагрузка», «Ошибки», «Фильтры»;
- XLSX: `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`, листы
  «Сводка», «Нагрузка», «Ошибки».

Неверный/отсутствующий `format` → `400 {"error":{"code":"invalid_format",...}}`.
Неавторизованный → `302 /login`.

Метрики (`compute_metrics`): `inbound_messages {total, by_channel}`,
`recognized_cases` (все `cases`, кроме `message_class=informational` и
`recommended_action=no_action`), `auto_processed {count, share, total}`
(статусы `transferred_to_crm/in_progress/done/closed` без каких-либо
`manual_review_items` по кейсу), `transferred_to_tracker {count, share, total}`
(есть хотя бы один `manual_review_items`), `classification_accuracy_proxy`
(`1 - corrected/resolved` по решённым manual review, `null` если решённых 0),
`routing_accuracy_proxy` (аналогично по изменениям маршрута/категории/исполнителя
в `resolution`), `duplicates_prevented` (аудит `webhook_duplicate` +
`task_duplicate_prevented` + `comment_duplicate_prevented` +
`outbound_duplicate_prevented`), `duplicates_created {value, available,
duplicate_groups, note}` (задачи Bitrix24 с одинаковым `UF_AI_CASE_ID`, лишние
сверх одной; при недоступности Bitrix `value=null, available=false`),
`time_to_task {count, avg_seconds, median_seconds, p90_seconds}`,
`integration_errors {outbox_dead, top_reasons, open_integration_reviews}`,
`workload {by_company, by_department, by_employee}`.

## Веб-интерфейс и авторизация

Сессия — Starlette `SessionMiddleware` (cookie `ai_manager_session`, `httponly`,
`SameSite=Lax`, `https_only=SESSION_COOKIE_SECURE`), секрет — `JWT_SECRET`.
Пароли — PBKDF2-HMAC-SHA256 (260000 итераций, соль 16 байт), формат
`pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>`.

### Публичные маршруты

`/login` (GET/POST), `/health/*`, `/api/v1/webhooks/wazzup`, `/docs`,
`/openapi.json`, `/static/*`. Остальные веб-маршруты требуют сессию; анонимный
HTML-запрос получает `302 Location: /login`, недостаток роли — `403` (HTML
`forbidden.html`).

### Security headers

Все ответы (HTML, API, статика) содержат `X-Content-Type-Options: nosniff`,
`X-Frame-Options: DENY`, `Referrer-Policy: same-origin`,
`Permissions-Policy: geolocation=(), microphone=(), camera=()`.

### Формы, CSRF и ошибки

- Все POST-формы содержат скрытое поле `_csrf`; токен хранится в сессии
  (`session["csrf_token"]`), несовпадение/отсутствие → `403`.
- Ошибки валидации форм → `400` с той же страницей формы, списком ошибок и
  сохранёнными введёнными значениями.
- Успешные действия → `302` + flash-сообщение в сессии (показывается один раз).
- Неавторизованные/ошибочные API-маршруты (`/api/v1/*`, health) возвращают JSON
  конверт ошибки `{"error": {"code": "...", "message": "..."}}`.

### Маршруты по ролям

| Роль | Доступ |
| --- | --- |
| `admin` | всё (`/`, `/tracker/*`, `/cases`, `/analytics*`, `/admin/*`) |
| `tracker` | `/`, `/tracker/*`, `/cases`, `/analytics*` |
| `manager` | `/`, `/tracker/*`, `/cases`, `/analytics*` |

| Маршрут | Метод | Назначение |
| --- | --- | --- |
| `/login` | GET/POST | форма входа / проверка `app_users` (active) |
| `/logout` | GET/POST | очистка сессии (POST с CSRF) |
| `/` | GET | дашборд: открытые manual review, кейсы/сообщения за сегодня, outbox, ошибки |
| `/tracker/review` | GET | очередь manual review (`status=open/resolved/cancelled/all`, `company_id`, `reason`); сортировка: `claim_high_risk` первыми, затем по дате |
| `/tracker/review/{id}` | GET | детальная страница + форма решения |
| `/tracker/review/{id}/resolve` | POST | `decision=confirm/correct`, `message_class`, `category_id`, `subcategory_id`, `recommended_action` (`create_task`, `append_to_case`, `clarify_client`, `no_action`), опц. `primary_employee_id`, `comment`; повторно resolved-элемент не обрабатывается |
| `/cases` | GET | таблица обращений (`status`, `company_id`) |
| `/analytics` | GET | аналитика: фильтры + метрики + ссылки CSV/XLSX |
| `/analytics/export` | GET | выгрузка `format=csv\|xlsx` с текущими фильтрами |
| `/admin/companies`, `/admin/companies/new`, `/admin/companies/{id}/edit`, `/admin/companies/{id}`, `/admin/companies/{id}/delete` | GET/POST | CRUD компаний (`settings` JSON) |
| `/admin/chats`, `/admin/departments`, `/admin/employees`, `/admin/categories`, `/admin/routing-rules`, `/admin/templates` + `new`/`{id}/edit`/`{id}`/`{id}/delete` | GET/POST | CRUD справочников и правил |
| `/admin/categories/{id}/subcategories/new`, `/admin/categories/{id}/subcategories`, `/admin/subcategories/{id}/edit`, `/admin/subcategories/{id}`, `/admin/subcategories/{id}/delete` | GET/POST | подкатегории |
| `/admin/settings` | GET/POST | `confidence_auto_threshold`, `confidence_manual_threshold` (0..1, auto >= manual), `default_automation_mode` (`test`/`manual`/`auto`), `grouping_window_seconds` (>=0), `automation_enabled`, `classifier_version` |
| `/admin/users` + `new`/`{id}/edit`/`{id}` | GET/POST | пользователи: логин, роль (`admin`/`tracker`/`manager`), сотрудник, активность, смена пароля (хэши не выводятся) |

Удаление записей: если на запись есть ссылки (чаты/правила/кейсы/сотрудники и т.п.),
запись с флагом `is_active` деактивируется; отделы и подкатегории без `is_active`
не удаляются при наличии ссылок. Для `routing_rules` валидируются положительный
`sla_minutes`, допустимый `priority`, существование категории и принадлежность
подкатегории категории, уникальность комбинации `(company_id, category_id,
subcategory_id)`.

### Решение трекера (`resolve`)

- `confirm`: берутся текущие поля кейса (если кейс без классификации — например,
  `invalid_ai_output` — обязательны поля формы); `correct`: поля формы обновляют
  кейс, `required_data` пересчитывается из правила, `missing_data` фильтруется по
  `required_data`.
- `manual_review_item`: `status=resolved`, `resolved_by`, `resolved_at`,
  `resolution={"decision", "changes", "comment", "primary_employee_override",
  "final_action", "case_id"}`.
- `case.status=classified`; создаётся `case.dispatch` с
  `payload={"case_id", "force_action": <final_action>, "manual_review_id",
  "assignee_override"}` и `idempotency_key=case:<case_id>:dispatch:mr:<mr_id>`;
  аудит `manual_review_resolved`; редирект на `/tracker/review?resolved=1`.
- `assignee_override` учитывается в `resolve_assignee`: если сотрудник активен,
  доступен и имеет `bitrix_user_id`, назначается он; иначе обычный выбор
  (основной → заместитель → резервный).

## Мок Wazzup (`http://localhost:8001`)

Все даты — ISO UTC.

| Метод | Описание |
| --- | --- |
| `GET /health` | `{"status":"ok","service":"mock-wazzup"}` |
| `POST /mock/wazzup/events` | создать событие и доставить вебхук в API |
| `POST /mock/wazzup/events/{event_id}/redeliver` | повторная доставка сохранённого события (404, если нет) |
| `GET /mock/wazzup/events?channel=&chat_id=&limit=` | список событий с попытками доставки |
| `GET /mock/wazzup/events/{event_id}` | событие + `deliveries` (404) |
| `POST /mock/wazzup/messages` | исходящее сообщение (`503 injected_failure` при сбое); опциональный `idempotency_key` |
| `GET /mock/wazzup/messages?channel=&chat_id=&limit=` | список исходящих (включает `idempotency_key`) |
| `POST /mock/wazzup/faults` | `{"fail_next_outbound": N, "status_code": 503}`; `N=0` сбрасывает |
| `GET /mock/wazzup/faults` | текущее состояние сбоев |
| `POST /mock/wazzup/reset` | очистить события, доставки, сообщения, сбои |

### Создание события

Вход — как `WazzupEvent`, но `event_id`, `message_id`, `timestamp` можно не передавать
(генерируются: `evt_<uuidhex>`, `msg_<uuidhex>`, now UTC). Дефолты: `direction=inbound`,
`type=text`, `chat_type=group`, `attachments=[]`. `channel` только `telegram`/`max`,
`chat_id` непустой; ошибка → `422`.

Мок сохраняет событие, отправляет `POST API_WEBHOOK_URL` точными байтами
`json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()` с заголовком
`X-Webhook-Signature` (HMAC-SHA256 hex ключом `WEBHOOK_SECRET`) и таймаутом
`WEBHOOK_TIMEOUT_SECONDS`, сохраняет попытку доставки. Ответ всегда `201`, даже если API
недоступен:

```json
{
  "event": { "...": "..." },
  "delivery": {
    "ok": true,
    "status_code": 202,
    "response": {"status": "accepted", "raw_event_id": "...", "message_id": "..."},
    "error": null
  }
}
```

При недоступном API: `ok=false`, `status_code=null`, `response=null`, `error=<текст>`.
Redeliver отправляет те же байты и подпись, добавляет новую попытку и возвращает
`200 {"event_id": "...", "delivery": {...}}`.

### Идемпотентность исходящих сообщений

`POST /mock/wazzup/messages` принимает `{"channel","chat_id","text","message_type",
"idempotency_key"}`. Ключ `idempotency_key` сохраняется уникально (partial unique
index в SQLite):

- новый ключ → `201 {"message_id": "wz_...", "status": "accepted"}`;
- повтор с тем же ключом → `200 {"message_id": <существующий>, "status": "duplicate"}`
  без создания второго сообщения; повтор не расходует очередь `fail_next_outbound`;
- без ключа поведение прежнее (каждый вызов создаёт новое сообщение).

### Примеры curl

```bash
# Идемпотентное исходящее сообщение
curl -sS -X POST http://localhost:8001/mock/wazzup/messages \
  -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Ответ","idempotency_key":"outbound:1:confirmation"}'

# Событие из известного чата
curl -sS -X POST http://localhost:8001/mock/wazzup/events \
  -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Здравствуйте, выставите счёт на оплату","author":{"id":"client-1","name":"Иван"}}'

# Повторная доставка
curl -sS -X POST http://localhost:8001/mock/wazzup/events/<event_id>/redeliver

# Исходящее сообщение и сбой
curl -sS -X POST http://localhost:8001/mock/wazzup/faults \
  -H 'Content-Type: application/json' -d '{"fail_next_outbound":1,"status_code":503}'
curl -sS -X POST http://localhost:8001/mock/wazzup/messages \
  -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Ответ"}'
```

## Мок Битрикс24 (`http://localhost:8002`)

### Авторизация и формат

Токен: env `BITRIX_WEBHOOK_TOKEN` (default `dev-bitrix-token`); передаётся query
`auth` или заголовком `X-Bitrix-Token`. Неверно/нет →
`401 {"error":"INVALID_TOKEN","error_description":"..."}`.

`POST /rest/{method}` (JSON-тело) и `GET /rest/{method}` (query-поля).
Успех: HTTP 200

```json
{"result": "...", "time": {"start": 1.0, "finish": 1.01, "duration": 0.01, "processing": 0.01}}
```

Ошибки: `{"error":"CODE","error_description":"..."}`. Неизвестный метод → `404
METHOD_NOT_FOUND`.

### Seed и `reset`

Seed (идемпотентно, `reset` не удаляет): пользователи `900` Администратор, `901` Трекер,
`101` Специалист по реализации, `102` Резервный специалист по реализации, `103` Главный
бухгалтер (`id`, `name`, `email` nullable, `active=true`); CRM-компании
`[{"ID":"1","TITLE":"ООО Ромашка"},{"ID":"2","TITLE":"ООО Лютик"}]`.

### Методы

| Метод | Параметры | Ответ |
| --- | --- | --- |
| `tasks.task.add` | `TITLE`, `RESPONSIBLE_ID`, `CREATED_BY`, `DESCRIPTION` обязательны и непустые; пользователи существуют (иначе `400 USER_NOT_FOUND`); опционально `DEADLINE`, `PRIORITY` 0\|1\|2 (default 1), `STATUS` 2..6 (default 2), `TAGS` (список/строка), `UF_CRM_TASK` (список), любые прочие/`UF_*` в `ufFields` | `{"result":{"task":..."}}`, id с 1000 |
| `tasks.task.update` | `id` + uppercase-поля (в т.ч. `RESPONSIBLE_ID` с проверкой пользователя); нет задачи → `404 TASK_NOT_FOUND` | `{"result":{"task":...}}` |
| `tasks.task.get` | `id`; нет → `404 TASK_NOT_FOUND` | `{"result":{"task":...}}` |
| `tasks.task.list` | фильтры `RESPONSIBLE_ID`, `CREATED_BY`, `STATUS`, `TAG`/`TAGS`, `UF_CRM_TASK`, любой `UF_*` (точное совпадение, напр. `UF_AI_CASE_ID`); `limit` default 50 max 100, `offset` default 0, `order` упрощённо | `{"result":{"tasks":[...]}}` |
| `task.commentitem.add` | `TASKID`, `FIELDS.POST_MESSAGE` (непустой), `FIELDS.AUTHOR_ID` (существует, иначе `400 USER_NOT_FOUND`); нет задачи → `404 TASK_NOT_FOUND` | `{"result": <comment_id>}` (с 1) |
| `task.commentitem.getlist` | `TASKID`; нет → 404 | `{"result":[{"id","taskId","authorId","postMessage","createdAt"}]}` по возрастанию id |
| `user.get` | с `ID` → пользователь (нет → `404 USER_NOT_FOUND`); без `ID` → список | `{"result": ...}` |
| `crm.company.list` | — | `{"result":[{"ID":"1","TITLE":"ООО Ромашка"}, ...]}` |

`task_object`: `id`, `title`, `description`, `responsibleId` (int), `createdBy` (int),
`deadline` (str\|null), `priority`, `status`, `tags` (list[str]), `ufCrmTask` (list),
`ufFields` (dict всех доп. полей), `createdAt`, `updatedAt`.

### Служебные эндпоинты и fault injection

- `GET /health` → `{"status":"ok","service":"mock-bitrix24"}`.
- `GET /mock/bitrix24/state` (users, companies, tasks, comments, faults),
  `GET /mock/bitrix24/tasks`, `GET /mock/bitrix24/comments`.
- `POST /mock/bitrix24/faults`:
  `{"fail_next": N, "method": "tasks.task.add"|null, "status_code": 503}`
  (`method=null` — любой следующий REST-вызов; проверяется после токена и существования
  метода; операция не выполняется; ответ `status_code` с
  `{"error":"INJECTED_FAILURE","error_description":"Injected fault for <method>","time":{...}}`).
- `GET /mock/bitrix24/faults` → `{"faults":[...]}`.
- `POST /mock/bitrix24/reset` — очистить задачи, комментарии, очередь сбоев; seed
  пользователей и компании сохраняются, нумерация задач/комментариев сбрасывается.

### Примеры curl

```bash
# Создать задачу
curl -sS -X POST 'http://localhost:8002/rest/tasks.task.add?auth=dev-bitrix-token' \
  -H 'Content-Type: application/json' \
  -d '{"TITLE":"Тестовая задача","RESPONSIBLE_ID":101,"CREATED_BY":900,"DESCRIPTION":"Проверка мока","UF_AI_CASE_ID":"case-1"}'

# Список задач
curl -sS -X POST 'http://localhost:8002/rest/tasks.task.list?auth=dev-bitrix-token' \
  -H 'Content-Type: application/json' -d '{}'

# Комментарий
curl -sS -X POST 'http://localhost:8002/rest/task.commentitem.add?auth=dev-bitrix-token' \
  -H 'Content-Type: application/json' \
  -d '{"TASKID":1000,"FIELDS":{"POST_MESSAGE":"Комментарий","AUTHOR_ID":900}}'

# Без токена → 401
curl -sS -X POST 'http://localhost:8002/rest/tasks.task.add' \
  -H 'Content-Type: application/json' -d '{}' -i

# Fault injection: первый tasks.task.add → 503, второй → 200
curl -sS -X POST 'http://localhost:8002/mock/bitrix24/faults' \
  -H 'Content-Type: application/json' \
  -d '{"fail_next":1,"method":"tasks.task.add","status_code":503}'
```
