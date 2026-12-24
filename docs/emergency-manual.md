# Аварийный переход на ручную обработку

Инструкция на случай сбоя LLM, Битрикс24, Wazzup, массовых ошибок автоматизации
или требования приостановить авто-действия. Все действия — в учебном контуре
(Docker Compose).

## 1. Выключить автоматизацию (kill switch)

Через UI (рекомендуется): `/admin/settings` → снять «Автоматизация включена
глобально» → «Сохранить». Или через БД:

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='false' where key='automation_enabled';"
```

Проверка:

- на дашборде `/` и в `/admin/settings` отображается баннер «Автоматизация
  выключена (kill switch)»;
- новое сообщение создаёт кейс в `error_manual_review` и
  `manual_review_items(reason=other, proposed_payload->>'reason'='automation_disabled')`
  без задачи в Битрикс24 и без автоматического ответа клиенту;
- ручное подтверждение трекером (`force_action`) всё равно исполняется.

Если нужно остановить и фоновую обработку (полная пауза):

```bash
docker compose stop worker beat
```

Вебхуки при этом продолжают приниматься API и складываться в `raw_events` +
`outbox_messages` (очередь не теряется); после запуска `worker`/`beat` обработка
продолжится. Не останавливайте `api`, если нужно принимать новые сообщения.

## 2. Где смотреть очередь и сырые события

```bash
# Сырые события, ожидающие обработки/ошибки
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select status, count(*) from raw_events group by status;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select id, channel, external_chat_id, external_message_id, status, received_at
   from raw_events where status in ('received','queued','processing','failed')
   order by received_at limit 50;"

# Входящие сообщения, не попавшие в кейсы
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select id, channel, external_chat_id, external_message_id, processing_status, left(text,120) as text
   from inbound_messages where case_id is null order by created_at limit 50;"

# Outbox: pending/processing/dead
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select topic, status, count(*) from outbox_messages group by topic, status;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select id, topic, attempts, last_error, created_at from outbox_messages
   where status = 'dead' order by created_at desc limit 20;"

# Очередь ручной проверки
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select reason, status, count(*) from manual_review_items group by reason, status;"
```

Также доступны UI: `/tracker/review` (очередь, фильтры `status`/`company_id`/
`reason`), `/cases` (обращения), `/analytics` (ошибки интеграций, объёмы).

## 3. Ручная регистрация обращения трекером

1. Войти как `admin`, `tracker` или `manager` (`/login`; dev-пароли — учебные).
2. Открыть `/tracker/review` → найти элемент (или `/tracker/review?status=open`).
   Для сообщений, не попавших в БД-кейс (`chat_not_found`/`company_inactive`),
   элемент всё равно появится в очереди.
3. Открыть элемент → проверить исходное сообщение и контекст → выбрать решение:
   - `confirm` — подтвердить предложенные поля; или `correct` — исправить класс,
     категорию, подкатегорию, действие (`create_task`, `append_to_case`,
     `clarify_client`, `no_action`), при необходимости переопределить исполнителя;
   - при необходимости добавить комментарий трекера.
4. Сохранить: элемент станет `resolved`, кейс — `classified`, создастся
   `case.dispatch` с `force_action`, задача/ответ выполнятся даже при выключенной
   автоматизации.
5. Если сообщение вообще не поступило в систему (сбой канала), зарегистрируйте
   обращение в Битрикс24 вручную (ответственный/срок — по регламенту) и
   зафиксируйте факт в комментарии; после восстановления канала можно создать
   кейс/сообщение через UI/API или повторить доставку события в моке
   (`POST http://localhost:8001/mock/wazzup/events/<event_id>/redeliver`).
6. Для сообщений с ошибкой интеграции (`integration_error`): посмотреть
   `proposed_payload.error`, устранить причину (шаблон, сеть, токен), при
   необходимости создать кейс вручную через форму решения и отправить шаблонное
   уведомление клиенту.

## 4. Как включить автоматизацию обратно

1. Убедиться, что причина сбоя устранена: `/health/ready`, health моков/внешних
   систем, `outbox_messages.dead` не растёт.
2. Проверить настройки: `/admin/settings` — `default_automation_mode` (для
   демо/пилота — `test` или `auto`), пороги confidence, `grouping_window_seconds`
   (по умолчанию 45), флаги компаний/чатов/категорий.
3. Включить `automation_enabled` (checkbox в `/admin/settings` или `update
   system_settings set value='true' where key='automation_enabled';`).
4. Запустить `worker`/`beat`, если останавливали: `docker compose start worker beat`.
5. Проверка после включения:
   - отправить тестовое событие в мок Wazzup (или дождаться реального) и убедиться,
     что в режиме `auto` создаётся задача и уведомление `assignee_notified`;
   - проверить, что баннер kill switch исчез;
   - просмотреть `audit_log` за последние минуты, `outbox_messages` (нет dead),
     `/analytics` (ошибки интеграций);
   - разобрать накопленную очередь `/tracker/review`.

## 5. Возврат настроек после проверок

После E2E/нагрузочных проверок верните демо-настройки:

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='\"test\"' where key='default_automation_mode';"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='45' where key='grouping_window_seconds';"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='true' where key='automation_enabled';"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update employees set is_available=true where bitrix_user_id in (101,102);"
```
