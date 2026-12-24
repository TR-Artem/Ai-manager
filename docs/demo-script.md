# Демо-сценарий защиты (5–7 шагов)

Подготовка: `docker compose up -d --build` (api сам выполнит `alembic upgrade head` и
`seed`), чистая БД/моки, `default_automation_mode='auto'`, окно группировки 5 сек
или 0. Учётные записи: `admin/admin`, `tracker/tracker`, `manager/manager`
(учебные).

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='\"auto\"' where key='default_automation_mode';"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='5' where key='grouping_window_seconds';"
curl -sS -X POST http://localhost:8001/mock/wazzup/reset
curl -sS -X POST http://localhost:8002/mock/bitrix24/reset
```

## Шаг 1. Вход и обзор

1. Открыть http://localhost:8000/login, войти `admin/admin`.
2. Показать дашборд `/`: ручная очередь, обращения/сообщения за сегодня, outbox,
   ссылки на `/tracker/review`, `/cases`, `/analytics`, `/admin/*`.
3. Упомянуть роли (`admin`/`tracker`/`manager`), CSRF и security headers.

## Шаг 2. Событие → задача в Битрикс24

```bash
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Выставите счёт на оплату: сумма 250000, контрагент ООО Ромашка, договор 12"}'
```

Подождать 4–8 сек. Показать:

- в `cases`: `transferred_to_crm`, `bitrix_task_id`, `assignee_employee_id`,
  `department_id`, `sla_due_at` (рассчитан по рабочим часам Europe/Moscow 09:00–18:00);
- в `notifications`: `assignee_notified`;
- в Mock Bitrix24 (`http://localhost:8002/mock/bitrix24/tasks`): задача с
  `DEADLINE`, `RESPONSIBLE_ID=101`, `UF_AI_CASE_ID`;
- в Mock Wazzup (`http://localhost:8001/mock/wazzup/messages`): шаблонное
  подтверждение клиенту.

## Шаг 3. Уточнение → ответ клиента

```bash
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Выставите счёт на оплату"}'
# подождать: case awaiting_clarification + вопрос клиенту (шаблон clarification_generic)
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Сумма 250000, контрагент ООО Ромашка, договор 12"}'
```

Показать: новый кейс не создаётся, сообщения привязаны к тому же `case`, после
ответа `missing_data` пуст → задача создаётся, клиенту уходит подтверждение.
Можно показать группировку двух сообщений одного запроса (окно 5 сек → один кейс).

## Шаг 4. Ручная проверка и claim / контроль качества

- Открыть `/tracker/review` (под `tracker/tracker` или `admin`): показать фильтры,
  сортировку `claim_high_risk` первыми, детальную страницу, форму `confirm/correct`
  с выбором категории/действия/исполнителя.
- Отправить претензию:

```bash
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Почему не выполнена задача? Это уже претензия"}'
```

Показать: `manual_review_items(claim_high_risk)` + `notifications(quality_control)`,
задача не создаётся. При необходимости подтвердить элемент в UI и показать, что
`force_action` исполняется.

## Шаг 5. SLA, напоминания и эскалация

Для активной задачи (например, новой заявки на счёт) сдвинуть времена в прошлое и
запустить SLA-прогон (или подождать beat):

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update cases set transferred_at = now() - interval '120 minutes', sla_due_at = now() - interval '60 minutes' where bitrix_task_id = <task_id>;"
docker compose exec -T api python -c \
  "from app.db.session import SessionLocal; from app.services.sla import run_sla_and_sync; \
db=SessionLocal(); print(run_sla_and_sync(db)); db.close()"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select kind, count(*) from notifications where case_id = '<case_id>' group by kind;"
```

Показать `sla_violated` исполнителю и `manager_escalation` руководителю (103),
повторный запуск не создаёт дублей. Также можно показать синхронизацию статусов
`tasks.task.update` (`STATUS=3` → `in_progress`, `STATUS=5` + `UF_RESULT_ACTION=prepared`
→ `done`, `UF_RESULT_SENT_TO_CLIENT=true` → `closed`).

## Шаг 6. Аналитика и выгрузка

1. Открыть `/analytics` под `admin` (доступно также `tracker`/`manager`).
2. Применить фильтры (период, компания, канал, отдел, категория, сотрудник),
   показать карточки метрик и таблицы нагрузки/ошибок.
3. Скачать CSV и XLSX по ссылкам (файлы `analytics_YYYYMMDD_HHMMSS.csv/.xlsx`),
   открыть XLSX (листы «Сводка», «Нагрузка», «Ошибки»).

## Шаг 7. Kill switch и восстановление

1. `/admin/settings` → выключить «Автоматизация включена глобально» → сохранить.
   На дашборде появится баннер «Автоматизация выключена (kill switch)».
2. Отправить новое событие — задача не создаётся, кейс уходит в
   `manual_review_items(other, reason=automation_disabled)`.
3. Включить автоматизацию обратно. При необходимости показать `export_dictionaries`,
   `backup_db.sh` и `pilot_simulation`/`load_test` как эксплуатационные команды.

После демо вернуть настройки (`test`, окно 45, `automation_enabled=true`) и
остановить контур `docker compose down`.
