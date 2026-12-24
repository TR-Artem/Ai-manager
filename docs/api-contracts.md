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

| `topic` | `payload` | Обработчик |
| --- | --- | --- |
| `raw_event.process` | `{"raw_event_id": "<uuid>"}` | `app.services.ingestion.process_raw_event` |
| `inbound_message.classify` | `{"inbound_message_id": "<uuid>"}` | `app.services.classifier.service.classify_inbound_message` |

Статусы `OutboxStatus`: `pending`, `processing`, `sent`, `failed`, `dead`.

Механика (`app/services/outbox.py`):

- `claim_pending`: `pending` с `next_attempt_at <= now`, `FOR UPDATE SKIP LOCKED`,
  перевод в `processing`, `attempts += 1`, lease через
  `next_attempt_at = now + OUTBOX_LEASE_SECONDS`.
- Успех обработчика и `status=sent, processed_at=now` — в одной транзакции.
- Ошибка: rollback бизнес-изменений; отдельной транзакцией:
  - `LLMPermanentError` или `attempts >= max_attempts` → `dead`, `last_error`, аудит
    `outbox_dead`; для `raw_event.process` — `raw_event.status=failed`,
    `error_message`, один `manual_review_item(reason=integration_error)`; для
    `inbound_message.classify` — `case(error_manual_review, first_message_at,
    summary)`, связь `case_messages`/`inbound_message.case_id`, один
    `manual_review_item(reason=integration_error, case_id, raw_event_id)`;
  - иначе → `pending`, `last_error`, `next_attempt_at = now +
    min(OUTBOX_BASE_BACKOFF_SECONDS * 2^(attempts-1), OUTBOX_MAX_BACKOFF_SECONDS)`,
    аудит `outbox_retry_scheduled`.
- `recover_stuck`: `processing` с истёкшим `next_attempt_at` → `pending` с
  `next_attempt_at=now`.
- Celery beat: `dispatch-outbox` каждые 2 сек, `recover-stuck-outbox` каждые
  `OUTBOX_RECOVERY_INTERVAL_SECONDS`; задачи `app.worker.tasks.dispatch_outbox`,
  `app.worker.tasks.process_outbox_item`, `app.worker.tasks.recover_stuck_outbox`, `ping`.

## Мок Wazzup (`http://localhost:8001`)

Все даты — ISO UTC.

| Метод | Описание |
| --- | --- |
| `GET /health` | `{"status":"ok","service":"mock-wazzup"}` |
| `POST /mock/wazzup/events` | создать событие и доставить вебхук в API |
| `POST /mock/wazzup/events/{event_id}/redeliver` | повторная доставка сохранённого события (404, если нет) |
| `GET /mock/wazzup/events?channel=&chat_id=&limit=` | список событий с попытками доставки |
| `GET /mock/wazzup/events/{event_id}` | событие + `deliveries` (404) |
| `POST /mock/wazzup/messages` | исходящее сообщение (`503 injected_failure` при сбое) |
| `GET /mock/wazzup/messages?channel=&chat_id=&limit=` | список исходящих |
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

### Примеры curl

```bash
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
