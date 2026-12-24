# Мониторинг и эксплуатация

## Health-эндпоинты

| URL | Что проверяет | Норма |
| --- | --- | --- |
| `GET http://localhost:8000/health/live` | процесс API жив | `200 {"status":"ok","service":"api"}` |
| `GET http://localhost:8000/health/ready` | PostgreSQL (`SELECT 1`) и Redis (`PING`) | `200 {"status":"ok","checks":{"database":"ok","redis":"ok"}}`, при сбое `503` |
| `GET http://localhost:8001/health` | Mock Wazzup | `200 {"status":"ok","service":"mock-wazzup"}` |
| `GET http://localhost:8002/health` | Mock Bitrix24 | `200 {"status":"ok","service":"mock-bitrix24"}` |

Docker healthcheck'и настроены в `docker-compose.yml` (`api`, `mock-wazzup`,
`mock-bitrix24`, `db`, `redis`). Быстрая проверка:

```bash
docker compose ps
curl -sS http://localhost:8000/health/ready
curl -sS http://localhost:8001/health
curl -sS http://localhost:8002/health
```

## Логи

```bash
docker compose logs --tail=100 api worker beat mock-wazzup mock-bitrix24
docker compose logs -f worker
```

- `api` — HTTP-запросы (метод, путь, статус, время, `X-Request-ID`), ошибки
  вебхука/валидации, запуск миграций/seed.
- `worker` — обработка outbox (`app.outbox`), классификация (`app.classifier`),
  action engine (`app.dispatch`), SLA-прогон (`app.sla`).
- `beat` — расписание: `dispatch-outbox` каждые 2 сек, `recover-stuck-outbox` каждые
  `OUTBOX_RECOVERY_INTERVAL_SECONDS`, `run_sla_and_sync` каждые
  `SLA_CHECK_INTERVAL_SECONDS` (по умолчанию 60 сек).
- `mock-wazzup`/`mock-bitrix24` — запросы к мокам и fault injection.

Трейсбеков быть не должно; транзиентные ошибки внешних систем логируются как
warning и уходят в retry/`dead` по правилам outbox.

## Ключевые audit-события

| Событие | Смысл |
| --- | --- |
| `webhook_accepted` / `webhook_duplicate` | приём вебхука / дубль (идемпотентность) |
| `classification_shadow`, `case_classified`, `classification_invalid` | классификация и её режимы |
| `manual_review_created`, `manual_review_resolved` | очередь трекера |
| `task_created`, `task_status_synced`, `task_completed`, `task_closed` | жизненный цикл задачи Bitrix24 |
| `assignee_notified`, `notification_created`, `notification_duplicate` | внутренние уведомления |
| `assignee_reminder_sent`, `sla_approaching_notified`, `sla_violated`, `manager_escalated` | SLA-контроль |
| `result_validation_failed`, `result_awaits_sending`, `result_sent_to_client_recorded` | контроль результата |
| `quality_control_created`, `repeat_question_created` | качество/повторные вопросы |
| `task_duplicate_prevented`, `comment_duplicate_prevented`, `outbound_duplicate_prevented` | предотвращённые дубли |
| `sla_sync_error` | ошибка получения задачи Bitrix24 в SLA-прогоне |
| `outbox_dead`, `outbox_retry_scheduled`, `outbound_failed` | проблемы интеграций |
| `login_success`, `admin_*` | доступ и изменения админки |

Примеры запросов:

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select action, count(*) from audit_log where created_at > now() - interval '1 hour' group by action order by 2 desc;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select topic, status, attempts, last_error from outbox_messages where status in ('dead','failed') order by created_at desc limit 20;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select kind, count(*) from notifications where created_at > now() - interval '1 day' group by kind;"
```

## Аналитика как инструмент мониторинга

Страница `/analytics` (роли `admin`, `manager`, `tracker`) и выгрузки CSV/XLSX
(`/analytics/export?format=csv|xlsx`) показывают:

- `integration_errors.outbox_dead` — число dead-элементов outbox и top-5 причин
  (`topic` + `last_error`);
- `integration_errors.open_integration_reviews` — открытые `manual_review_items` с
  `reason=integration_error`;
- `duplicates_prevented` / `duplicates_created` — предотвращённые дубли и
  фактические дубли задач Bitrix24 (по `UF_AI_CASE_ID`, норма 0);
- `auto_processed`, `transferred_to_tracker`, `time_to_task`, нагрузку.

## Что проверять при сбоях

| Симптом | Куда смотреть | Действия |
| --- | --- | --- |
| Вебхук Wazzup отвечает `401` | подпись `X-Webhook-Signature`, `WEBHOOK_SECRET` у api и mock-wazzup | проверить совпадение секрета, повторить redeliver |
| `raw_events` копятся в `received` | воркер/Redis, `outbox_messages(topic=raw_event.process)` | проверить `docker compose ps`, логи worker, `recover_stuck_outbox` |
| Outbox `dead` | `last_error`, `manual_review_items(integration_error)` | исправить причину (сеть/токен/шаблон), повторить/передать трекеру |
| Задачи не создаются | `/admin/settings` → `automation_enabled`, баннер kill switch, флаги company/chat/category | включить автоматизацию или подтвердить вручную в `/tracker/review` |
| SLA-напоминания не приходят | beat-задача `sla-and-sync`, настройки `working_hours`, `sla_not_started_reminder_minutes`, `sla_approaching_percent`, `cases.sla_due_at` | проверить beat/worker логи, запустить `run_sla_and_sync` вручную, проверить `notifications` |
| Bitrix24 недоступен | `sla_sync_error` в audit, логи worker, `/mock/bitrix24/health` | временные ошибки ретраятся; при долгом сбое — ручной режим |
| LLM недоступна/ошибки | `ai_runs`, `case(error_manual_review)` + `integration_error` | проверить `LLM_MODE`, ключ, лимиты; при сбое — ручная проверка |
| Redis недоступен | `/health/ready` → `redis: error` | перезапустить redis/worker/beat; вебхуки продолжат принимать события (outbox в БД) |
| Много `manual_review` | `/tracker/review`, `/analytics` (`transferred_to_tracker`) | разобрать очередь, скорректировать правила/пороги/шаблоны |

Ручной запуск SLA-прогона:

```bash
docker compose exec -T api python -c \
  "from app.db.session import SessionLocal; from app.services.sla import run_sla_and_sync; \
db=SessionLocal(); print(run_sla_and_sync(db)); db.close()"
```

## Нагрузочный прогон и пилот

```bash
docker compose exec -T api python -m app.scripts.load_test --messages 450 --chats 300 --concurrency 8
docker compose exec -T api python -m app.scripts.pilot_simulation
```

Результаты — в `docs/load-test-report.md` и `docs/pilot-report.md`. Скрипт
`load_test` сам восстанавливает настройки режима/окна группировки после прогона;
после ручных проверок верните `default_automation_mode='test'`,
`grouping_window_seconds=45`, `automation_enabled=true`.
