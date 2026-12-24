# Контракты API

## Внутренние health-эндпоинты (реализованы на этапе 1)

### `GET /health/live`

```json
200 {"status": "ok", "service": "api"}
```

### `GET /health/ready`

Проверяет `SELECT 1` в PostgreSQL и `PING` в Redis (короткий таймаут).

```json
200 {"status": "ok", "checks": {"database": "ok", "redis": "ok"}}
```

При сбое — `503` с указанием упавшей проверки:

```json
503 {"status": "unavailable", "checks": {"database": "ok", "redis": "error"}}
```

## Единый конверт ошибок

```json
{"error": {"code": "internal_error", "message": "Внутренняя ошибка сервера"}}
```

## Черновик контракта входящего вебхука Wazzup (этап 2)

`POST /api/v1/webhooks/wazzup` — событие нового сообщения:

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
| `event_id` | внешний идентификатор события (для идемпотентности) |
| `channel` | `telegram` \| `max` |
| `chat_id` | внешний ID чата (→ `chats.external_chat_id`) |
| `chat_type` | тип чата (`group` и т.п.) |
| `message_id` | внешний ID сообщения |
| `author` | объект автора (`id`, `name`) |
| `direction` | `inbound` \| `outbound` \| `system` |
| `type` | тип сообщения (`text`, …) |
| `text` | текст сообщения |
| `quote` | цитируемое сообщение (или `null`) |
| `attachments` | массив вложений |
| `timestamp` | время сообщения (UTC) |

## Планируемые методы мок-Битрикс24 (этап 2)

REST-подобный API (JSON), повторяющий подмножество Bitrix24 REST:

| Метод | Назначение |
| --- | --- |
| `tasks.task.add` | создать задачу |
| `tasks.task.update` | обновить задачу |
| `tasks.task.get` | получить задачу |
| `tasks.task.list` | список задач |
| `task.commentitem.add` | добавить комментарий к задаче |
| `task.commentitem.getlist` | список комментариев задачи |
| `user.get` | получить пользователя |
| `crm.company.list` | список компаний CRM |
