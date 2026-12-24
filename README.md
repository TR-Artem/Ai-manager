# Ai-manager

**AI-диспетчер клиентских обращений** — учебная реализация ТЗ для ООО «АудитКонсалт»
(производственная практика, 4 курс).

Система принимает сообщения из групповых чатов Telegram/MAX (через Mock Wazzup),
группирует их в окне 30–60 сек, классифицирует через LLM в строгий JSON (одно
сообщение или пакет), детерминированно маршрутизирует по правилам «компания +
категория/подкатегория → отдел → основной/заместитель/резервный», создаёт задачи и
комментарии в Mock Битрикс24, отправляет клиенту только шаблонные подтверждения/
уточнения/статусы, передаёт спорные обращения в очередь ручной проверки, контролирует
SLA по рабочим часам, синхронизирует статусы задач и результат, ведёт аналитику и
выгрузки CSV/XLSX.

> **Статус: этап 4 (финальный) завершён.** Реализованы все 4 укрупнённых этапа:
> фундамент и моки; приём событий, группировка, AI-классификатор с маскированием;
> маршрутизация, Mock Bitrix24, outbound, ручная проверка и админка; SLA с рабочими
> часами, напоминания/эскалации, контроль качества и результата, аналитика/экспорт,
> security headers, kill switch, экспорт справочников, backup/restore, retention и
> эксплуатационная документация, нагрузочный прогон и имитация пилота. **Вне рамок
> учебного контура:** реальные интеграции Wazzup/Битрикс24, платежи/бухгалтерские
> операции, реальные персональные данные; Wazzup и Битрикс24 заменены моками, LLM по
> умолчанию `stub`.

## Стек

| Слой | Технология |
| --- | --- |
| Язык | Python 3.12 |
| Web | FastAPI, Uvicorn, Starlette `SessionMiddleware` |
| UI | Jinja2 + Tailwind CDN + HTMX CDN |
| ORM / миграции | SQLAlchemy 2.x (sync), Alembic (0001→0003), psycopg v3 |
| СУБД | PostgreSQL 16 |
| Очереди | Redis 7 + Celery (worker + beat) |
| Валидация | Pydantic v2 + pydantic-settings |
| HTTP-клиент | httpx |
| Отчёты | openpyxl (XLSX), csv (UTF-8 BOM, `;`) |
| Пароли / CSRF | PBKDF2-HMAC-SHA256, `itsdangerous` (сессия), CSRF-токен в сессии |
| Качество | pytest (214 тестов), ruff |

## Сервисы и схема

```text
                        ┌─────────────────────────────┐
                        │  api (FastAPI, :8000)       │
                        │  health, web UI, /api/v1    │
                        └──────────┬──────────────────┘
                                   │
              ┌────────────────────┼────────────────────┐
              ▼                    ▼                    ▼
      ┌──────────────┐    ┌──────────────┐    ┌──────────────────┐
      │ db (PG16)    │    │ redis (7)    │    │ worker (Celery)  │
      │ :5433→5432   │    │ :6380→6379   │    ├──────────────────┤
      └──────────────┘    └──────────────┘    │ beat (Celery)    │
      ┌──────────────────┐    ┌──────────────────────┐
      │ mock-wazzup      │    │ mock-bitrix24        │
      │ (:8001)          │    │ (:8002)              │
      └──────────────────┘    └──────────────────────┘
```

Сервисы Compose: `db`, `redis`, `api`, `worker`, `beat`, `mock-wazzup`,
`mock-bitrix24`. Beat-задачи: `dispatch_outbox` (2 сек), `recover_stuck_outbox`
(`OUTBOX_RECOVERY_INTERVAL_SECONDS`), `run_sla_and_sync` (`SLA_CHECK_INTERVAL_SECONDS`,
по умолчанию 60 сек). При старте `api` выполняет `alembic upgrade head` и
идемпотентный `python -m app.db.seed` (существующие значения настроек не перетираются).

## Быстрый старт

```bash
cp -n .env.example .env   # безопасные dev-значения (без реальных ключей)
docker compose up -d --build
docker compose exec -T api alembic upgrade head
```

URL:

| URL | Назначение |
| --- | --- |
| http://localhost:8000 | Веб-интерфейс (логин → дашборд) |
| http://localhost:8000/login | Вход |
| http://localhost:8000/analytics | Аналитика и выгрузки CSV/XLSX |
| http://localhost:8000/docs | OpenAPI (Swagger UI) |
| http://localhost:8000/health/live | Liveness |
| http://localhost:8000/health/ready | Readiness (DB + Redis) |
| http://localhost:8001/health | Mock Wazzup |
| http://localhost:8002/health | Mock Bitrix24 |

Остановка: `docker compose down` (volume’ы сохраняются). Полный сброс:
`docker compose down -v`.

## Роли и dev-учётные записи

Seed создаёт `app_users` с **учебными** паролями (не для продакшена):

| Логин | Пароль (env) | Роль | Сотрудник |
| --- | --- | --- | --- |
| `admin` | `admin` (`SEED_ADMIN_PASSWORD`) | `admin` | Администратор (bitrix 900) |
| `tracker` | `tracker` (`SEED_TRACKER_PASSWORD`) | `tracker` | Трекер (bitrix 901) |
| `manager` | `manager` (`SEED_MANAGER_PASSWORD`) | `manager` | Главный бухгалтер (bitrix 103) |

- **admin** — всё: дашборд, трекер, обращения, аналитика, админка `/admin/*`.
- **tracker** — дашборд, `/tracker/*`, `/cases`, `/analytics*`.
- **manager** — дашборд, `/tracker/*`, `/cases`, `/analytics*`.

Неавторизованный HTML-запрос → `302 /login`; недостаточно прав → `403`. Все POST-формы
защищены CSRF (`_csrf`), пароли хранятся как PBKDF2-хэши, повторный seed пароли не
сбрасывает. Все ответы содержат security headers (`X-Content-Type-Options: nosniff`,
`X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, `Permissions-Policy`).

## Страницы веб-интерфейса

- `GET /` — дашборд: открытые manual review, обращения/сообщения за сегодня, outbox
  pending/dead, последние ошибки и элементы ручной проверки; баннер kill switch.
- `GET /tracker/review` — очередь ручной проверки (`status`, `company_id`, `reason`);
  `claim_high_risk` первыми.
- `GET /tracker/review/{id}` — сообщение, контекст, предложение AI/ошибка, форма
  `confirm`/`correct` (класс, категория, подкатегория, действие, override исполнителя).
- `GET /cases` — таблица обращений (фильтры `status`, `company_id`).
- `GET /analytics` — метрики, фильтры (период, компания, канал, отдел, категория,
  сотрудник), таблицы нагрузки/ошибок, ссылки на выгрузку с текущими фильтрами.
- `GET /analytics/export?format=csv|xlsx&...` — файл
  `analytics_YYYYMMDD_HHMMSS.csv|xlsx` (CSV: UTF-8 BOM, `;`; XLSX: листы «Сводка»,
  «Нагрузка», «Ошибки»); неверный формат → `400`.
- `/admin/*` (только `admin`): компании, чаты, отделы, сотрудники, категории/
  подкатегории, правила маршрутизации, шаблоны, настройки (включая
  `automation_enabled`, `default_automation_mode`, пороги, окно группировки, рабочую
  версию классификатора), пользователи.

Подробнее — `docs/ui-guide.md`.

## Переменные окружения

Полный список — в `.env.example` и `docker-compose.yml`. Ключевые:

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `DATABASE_URL` / `TEST_DATABASE_URL` | `...@db:5432/ai_manager` / `ai_manager_test` | основная и тестовая БД |
| `REDIS_URL` | `redis://redis:6379/0` | Celery broker/backend |
| `WEBHOOK_SECRET` / `JWT_SECRET` | dev-заглушки | HMAC вебхука / подпись сессии |
| `SESSION_COOKIE_NAME` / `SESSION_COOKIE_SECURE` | `ai_manager_session` / `false` | cookie сессии |
| `MOCK_WAZZUP_URL` / `MOCK_BITRIX24_URL` | `http://mock-*` | адреса моков |
| `API_WEBHOOK_URL` | `http://api:8000/api/v1/webhooks/wazzup` | куда мок шлёт вебхук |
| `BITRIX_WEBHOOK_TOKEN` / `BITRIX_SERVICE_USER_ID` | `dev-bitrix-token` / `900` | доступ и автор в Mock Bitrix24 |
| `OUTBOX_LEASE_SECONDS` / `OUTBOX_BASE_BACKOFF_SECONDS` / `OUTBOX_MAX_BACKOFF_SECONDS` | `300` / `5` / `300` | lease и backoff outbox |
| `OUTBOX_DISPATCH_BATCH_SIZE` / `OUTBOX_RECOVERY_INTERVAL_SECONDS` | `50` / `60` | пачка и recovery outbox |
| `SLA_CHECK_INTERVAL_SECONDS` | `60` | период beat-задачи SLA-синхронизации |
| `TASK_NOT_STARTED_REMINDER_MINUTES` | `30` | fallback напоминания о неначатой задаче |
| `SLA_APPROACHING_PERCENT` | `80` | fallback порога приближения SLA, % |
| `LLM_MODE` | `stub` | `stub` (без сети) или `real` (OpenAI-compatible) |
| `LLM_PROVIDER` / `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | — | настройки LLM |
| `CONFIDENCE_AUTO_THRESHOLD` / `CONFIDENCE_MANUAL_THRESHOLD` | `0.90` / `0.70` | fallback порогов |
| `GROUPING_WINDOW_SECONDS` | `45` | fallback окна группировки |
| `SEED_ADMIN_PASSWORD` / `SEED_TRACKER_PASSWORD` / `SEED_MANAGER_PASSWORD` | `admin`/`tracker`/`manager` | учебные dev-пароли |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `human` | логирование (`human`/`json`) |

Рабочие часы SLA и настройки напоминаний хранятся в `system_settings`:
`working_hours` (по умолчанию `{"timezone":"Europe/Moscow","workdays":[1,2,3,4,5],
"start":"09:00","end":"18:00","holidays":[]}`),
`sla_not_started_reminder_minutes=30`, `sla_approaching_percent=80`. При битом
значении `working_hours` используется fallback с предупреждением в лог.

## Команды

```bash
make up / make down            # поднять / остановить контур
make test                      # pytest внутри api-контейнера
make lint / make format        # ruff check / ruff format
make seed / make upgrade       # seed / alembic upgrade head
make downgrade                 # alembic downgrade base
make backup                    # ./scripts/backup_db.sh -> backups/
make restore FILE=backups/<file>.sql
make export-dicts              # JSON+CSV справочников в exports/
make evaluate                  # evaluate_classifier --mode stub
make load-test                 # load_test 450 событий / 300 чатов / 8 потоков
make pilot                     # pilot_simulation (тестовая БД, fake Bitrix/Wazzup)
```

Напрямую:

```bash
docker compose exec -T api pytest -q
docker compose exec -T api ruff check .
docker compose exec -T api ruff format --check .
docker compose exec -T api alembic upgrade head
docker compose exec -T api python -m app.db.seed
docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub
docker compose exec -T api python -m app.scripts.export_dictionaries --out exports
docker compose exec -T api python -m app.scripts.load_test --messages 450 --chats 300 --concurrency 8
docker compose exec -T api python -m app.scripts.pilot_simulation
./scripts/backup_db.sh
./scripts/restore_db.sh backups/ai_manager_YYYYMMDD_HHMMSS.sql --yes
```

## Оценка классификатора

```bash
docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub
```

Скрипт берёт демо-компанию `romashka`, вызывает классификатор на
`tests/fixtures/classification_samples.jsonl` (48 примеров) через БД-справочники без
создания кейсов/сообщений, печатает JSON-отчёт (accuracy по 4 полям, матрицы ошибок,
калибровочные корзины `<0.70`, `0.70–0.90`, `>=0.90`). Для `stub` требуется accuracy
≥ 0.90 по классу и категории (факт: 1.0 по всем 4 полям). Для `real`:

```bash
LLM_MODE=real LLM_API_KEY=... LLM_MODEL=... \
  docker compose exec -T -e LLM_MODE=real -e LLM_API_KEY -e LLM_MODEL api \
  python -m app.scripts.evaluate_classifier --mode real
```

## Demo / auto-режим и kill switch

По умолчанию seed ставит `default_automation_mode="test"` (только классификация и
аудит, без задач/сообщений) и `automation_enabled=true`. Для демо/E2E:

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='\"auto\"' where key='default_automation_mode';"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='5' where key='grouping_window_seconds';"
```

Kill switch: `system_settings.automation_enabled=false` (или checkbox в
`/admin/settings`) — новые обращения не создают задачи/сообщения, уходят в
`error_manual_review` + `manual_review_items(other, reason=automation_disabled)`,
ручное подтверждение трекера (`force_action`) продолжает работать, в UI показывается
баннер. Пошагово — `docs/emergency-manual.md`.

После проверок вернуть:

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

## Проверка и результаты

- `pytest -q`: **214 тестов**, 5 последовательных прогонов — exit 0 (блокер
  маскирования исправлен: `mask_context` маскирует только свободный текст, ID не
  портятся; регрессионные тесты в `tests/test_masking.py`).
- `ruff check .` / `ruff format --check .` — чисто.
- E2E: создание задачи (`assignee_employee_id`, `department_id`, `sla_due_at` по
  рабочим часам, `assignee_notified`), sync статусов `3→in_progress`, `5` без
  `UF_RESULT_ACTION` → `result_validation_failed`, `prepared` → `done`, sent=true →
  `closed`; SLA-эмуляция (`reminder_not_started`, `sla_approaching`, `sla_violated` +
  `manager_escalation`) без дублей; claim → `quality_control`; kill switch; аналитика
  + CSV/XLSX; backup/restore.
- Нагрузка (450 событий / 300 чатов / concurrency 8): 450 accepted, 450/450
  `raw_events` терминальны, dead outbox 0, ~60.9 событий/с — `docs/load-test-report.md`.
- Пилот (26 сценариев / 27 кейсов, in-process): classification 1.0, routing 1.0,
  авто-обработка типовых 88.2% (15/17), всей выборки 60% (15/25), дублей 0 —
  `docs/pilot-report.md`.
- Полная матрица критериев — `docs/test-report.md`.

## Документация

- `docs/architecture.md` — архитектура, поток обработки, SLA/уведомления, аналитика,
  kill switch, безопасность.
- `docs/data-model.md` — модель данных (включая `notifications` и поля `cases` 0003).
- `docs/api-contracts.md` — контракты API, вебхука, action engine, аналитики/экспорта,
  моков, ролей и security headers.
- `docs/classifier-contract.md` — JSON-контракт, контекст, маскирование, промпты,
  валидация, stub/real, `evaluate_classifier`.
- `docs/assumptions.md` — допущения и решения этапов 1–4, открытые вопросы.
- `docs/ui-guide.md` — руководство по веб-интерфейсу (включая аналитику и баннер).
- `docs/security.md` — поток данных в LLM, роли/секреты, kill switch, retention,
  backup/restore, инциденты, ограничения.
- `docs/monitoring.md` — health, логи, audit-события, метрика `integration_errors`,
  действия при сбоях.
- `docs/external-services.md` — внешние сервисы, лицензии, регулярные расходы,
  переход на реальные Wazzup/Битрикс24.
- `docs/emergency-manual.md` — аварийный переход на ручную обработку и возврат.
- `docs/test-report.md`, `docs/pilot-report.md`, `docs/load-test-report.md` — отчёты.
- `docs/demo-script.md` — 7 шагов демонстрации на защите.
- `docs/development-plan.md` — план и статус закрытия всех 4 этапов.

## Структура проекта

```text
.
├── app/
│   ├── main.py              # create_app(), SessionMiddleware, security headers, ошибки
│   ├── core/                # config, logging, middleware, security, labels
│   ├── db/                  # base, session, seed (идемпотентный)
│   ├── models/              # SQLAlchemy-модели + enum (включая Notification, AppUser)
│   ├── schemas/             # Pydantic-схемы (webhook, classifier/bundle)
│   ├── api/                 # health, /api/v1/webhooks/wazzup
│   ├── services/
│   │   ├── outbox.py        # claim/process/backoff/dead/recovery
│   │   ├── ingestion.py     # raw_event → inbound_messages/фильтры/группировка
│   │   ├── grouping.py      # окно, short-reply bypass, flush_chat_group
│   │   ├── routing.py       # правила, исполнители, SLA, приоритет, automation flags
│   │   ├── dispatch.py      # action engine (Битрикс24, шаблоны, manual review)
│   │   ├── bitrix_client.py / wazzup_client.py  # sync-клиенты моков
│   │   ├── outbound.py      # шаблоны, outbound_messages, отправка
│   │   ├── manual_review.py / audit.py
│   │   ├── notifications.py # идемпотентные уведомления сотрудникам
│   │   ├── sla.py           # рабочие часы, напоминания, sync статусов/результата
│   │   ├── analytics.py     # метрики, фильтры, CSV/XLSX
│   │   └── classifier/      # prompts, masking (mask_context), context, llm, validator, service
│   ├── scripts/             # evaluate_classifier, export_dictionaries, load_test, pilot_simulation
│   ├── worker/              # Celery app + beat schedule + задачи (включая run_sla_and_sync)
│   ├── web/                 # auth, tracker, analytics, admin, utils
│   ├── templates/           # base, login, dashboard, analytics, tracker/*, admin/*
│   └── static/css/
├── mocks/wazzup, mocks/bitrix24  # FastAPI + SQLite моки
├── alembic/                 # 0001_initial_schema, 0002_dispatch_ui, 0003_sla_analytics
├── scripts/                 # backup_db.sh, restore_db.sh
├── tests/                   # 214 pytest-тестов
├── docs/                    # документация и отчёты
├── Dockerfile, docker-compose.yml, pyproject.toml, Makefile, .env.example
```

## Ограничения

- Wazzup и Битрикс24 — только локальные моки; реальные интеграции, платежи и
  бухгалтерские операции не реализованы.
- LLM по умолчанию `StubLLM`; реальные ключи не коммитятся, `.env` в `.gitignore`.
- Dev-пароли/секреты из `.env.example` — учебные, для продакшена обязательны смена,
  HTTPS, `SESSION_COOKIE_SECURE=true` и секретное хранилище.
- Retention-политика описана регламентом (`docs/security.md`), автоматического purge
  нет; вложения хранятся только метаданными.
- Нагрузочный прогон и пилот выполнены на синтетике/моках и не заменяют проверку на
  реальной выборке заказчика с `LLM_MODE=real`.
