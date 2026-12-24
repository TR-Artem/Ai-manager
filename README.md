# Ai-manager

**AI-диспетчер клиентских обращений** — учебная реализация ТЗ для ООО «АудитКонсалт»
(производственная практика, 4 курс).

Система принимает сообщения из групповых чатов Telegram/MAX (через Wazzup),
группирует их в окне 30–60 сек, классифицирует через LLM в строгий JSON (одно
сообщение или пакет), детерминированно маршрутизирует по правилам
«компания + категория/подкатегория → отдел → основной/заместитель/резервный»,
создаёт задачи и комментарии в Битрикс24, отправляет клиенту только шаблонные
подтверждения/уточнения/статусы через Wazzup, а спорные и неполные обращения
передаёт в очередь ручной проверки трекера.

> **Статус этапа 3 (объединённые этапы 4+5+6):** реализованы детерминированная
> маршрутизация, клиент Mock Bitrix24 и action engine (`create_task`,
> `append_to_case`, `clarify_client`, `escalate_human`, `no_action`), исходящие
> сообщения через шаблоны и Mock Wazzup (outbox, идемпотентность), группировка
> сообщений и пакетная классификация, ответы на уточнения, авторизация с ролями и
> CSRF, очередь ручной проверки трекера, CRUD-админка справочников/правил/
> шаблонов/настроек/пользователей, миграция `0002`, seed и тесты. **Не входит в
> этап 3 (этап 4):** SLA-планировщик/напоминания/эскалации по срокам, аналитика и
> отчёты, расширенный kill switch, финальный пилот/нагрузка, реальные интеграции.

---

## Стек

| Слой | Технология |
| --- | --- |
| Язык | Python 3.12 |
| Web | FastAPI, Uvicorn, Starlette `SessionMiddleware` |
| UI | Jinja2 + Tailwind CDN + HTMX CDN |
| ORM / миграции | SQLAlchemy 2.x (sync), Alembic, psycopg v3 |
| СУБД | PostgreSQL 16 |
| Очереди | Redis 7 + Celery (worker + beat) |
| Валидация | Pydantic v2 + pydantic-settings |
| HTTP-клиент | httpx |
| Пароли / CSRF | PBKDF2-HMAC-SHA256, `itsdangerous` (сессия), CSRF-токен в сессии |
| Качество | pytest, ruff |

## Схема контейнеров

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

## Быстрый старт

```bash
cp -n .env.example .env   # безопасные dev-значения (без реальных ключей)
docker compose up -d --build
# api при старте выполняет alembic upgrade head + python -m app.db.seed
```

URL:

| URL | Назначение |
| --- | --- |
| http://localhost:8000 | Веб-интерфейс (логин → дашборд) |
| http://localhost:8000/login | Вход |
| http://localhost:8000/docs | OpenAPI (Swagger UI) |
| http://localhost:8000/health/live | Liveness |
| http://localhost:8000/health/ready | Readiness (DB + Redis) |
| http://localhost:8001/health | Mock Wazzup |
| http://localhost:8002/health | Mock Bitrix24 |

Остановка: `docker compose down` (volume’ы `pgdata`, `mock_wazzup_data`,
`mock_bitrix24_data` сохраняются).

## Dev-учётные записи и роли

Seed создаёт пользователей `app_users` с **учебными** паролями (не для продакшена):

| Логин | Пароль (env) | Роль | Сотрудник |
| --- | --- | --- | --- |
| `admin` | `admin` (`SEED_ADMIN_PASSWORD`) | `admin` | Администратор (bitrix 900) |
| `tracker` | `tracker` (`SEED_TRACKER_PASSWORD`) | `tracker` | Трекер (bitrix 901) |
| `manager` | `manager` (`SEED_MANAGER_PASSWORD`) | `manager` | Главный бухгалтер (bitrix 103) |

Роли:

- **admin** — всё: дашборд, трекер, обращения, админка `/admin/*`;
- **tracker** — дашборд, `/tracker/*` (очередь ручной проверки), `/cases`;
- **manager** — дашборд, `/tracker/*`, `/cases`.

Неавторизованный HTML-запрос → `302 /login`; недостаточно прав → `403`. Все POST-формы
защищены CSRF (`_csrf`), пароли хранятся только как PBKDF2-хэши. Повторный seed
существующим пользователям пароли не сбрасывает — сменить пароль можно в
`/admin/users`.

## Разделы веб-интерфейса

- `GET /` — дашборд: открытые manual review, обращения/сообщения за сегодня,
  outbox pending/dead, последние ошибки outbox и свежие элементы ручной проверки.
- `GET /tracker/review` — очередь ручной проверки с фильтрами (`status`, `company_id`,
  `reason`); `claim_high_risk` показываются первыми.
- `GET /tracker/review/{id}` — исходное сообщение, контекст переписки, предложение
  классификатора/ошибка, форма решения (`confirm`/`correct`, класс, категория,
  подкатегория, действие, опциональное переопределение исполнителя, комментарий).
- `GET /cases` — таблица обращений (фильтры по статусу и компании).
- `/admin/*` (только `admin`):
  - `/admin/companies` — компании (`name`, `slug`, активность, `automation_enabled`,
    `settings` JSON, например `{"bitrix_crm_company_id":"1","grouping_window_seconds":45}`);
  - `/admin/chats` — чаты компании (`channel`, `external_chat_id`, активность,
    `automation_enabled`);
  - `/admin/departments`, `/admin/employees` — отделы (руководитель для эскалаций) и
    сотрудники (доступность, заместитель, Bitrix ID);
  - `/admin/categories` (+ подкатегории на странице категории) — категории,
    `automation_enabled`, подкатегории;
  - `/admin/routing-rules` — правила маршрутизации (компания или глобальное,
    категория/подкатегория, отдел, основной/резервный, SLA, приоритет, required_data);
  - `/admin/templates` — шаблоны сообщений (`clarification_generic`,
    `confirmation_task_registered`, `confirmation_consultation_registered`,
    `clarification_status_reply`);
  - `/admin/settings` — пороги confidence, режим (`test`/`manual`/`auto`), окно
    группировки, глобальный `automation_enabled`, версия классификатора;
  - `/admin/users` — пользователи, роли, привязка к сотруднику, активация, смена пароля.

Подробнее — `docs/ui-guide.md`.

## Переменные окружения

Полный список — в `.env.example`. Ключевые:

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://ai_manager:ai_manager@db:5432/ai_manager` | основная БД |
| `TEST_DATABASE_URL` | `...@db:5432/ai_manager_test` | БД для тестов |
| `REDIS_URL` | `redis://redis:6379/0` | Redis (Celery broker/backend) |
| `WEBHOOK_SECRET` | `dev-webhook-secret` | HMAC-секрет вебхука Wazzup |
| `JWT_SECRET` | `dev-jwt-secret` | секрет подписи сессионной cookie |
| `SESSION_COOKIE_NAME` | `ai_manager_session` | имя cookie сессии |
| `SESSION_COOKIE_SECURE` | `false` | `https_only` для cookie (prod — `true`) |
| `API_WEBHOOK_URL` | `http://api:8000/api/v1/webhooks/wazzup` | куда mock-wazzup шлёт вебхук |
| `BITRIX_WEBHOOK_TOKEN` | `dev-bitrix-token` | токен мока Битрикс24 |
| `BITRIX_SERVICE_USER_ID` | `900` | `CREATED_BY`/автор комментариев AI-диспетчера |
| `BITRIX_TIMEOUT_SECONDS` | `10` | таймаут клиента Битрикс24 |
| `WAZZUP_TIMEOUT_SECONDS` | `10` | таймаут клиента Wazzup |
| `MOCK_WAZZUP_URL` / `MOCK_BITRIX24_URL` | `http://mock-*` | адреса моков |
| `MOCK_WAZZUP_DB` / `MOCK_BITRIX24_DB` | `/data/*.sqlite3` | SQLite-файлы моков |
| `WEBHOOK_TIMEOUT_SECONDS` | `10` | таймаут доставки вебхука |
| `OUTBOX_LEASE_SECONDS` | `300` | lease outbox-элемента в обработке |
| `OUTBOX_BASE_BACKOFF_SECONDS` | `5` | базовый backoff retry |
| `OUTBOX_MAX_BACKOFF_SECONDS` | `300` | максимальный backoff |
| `OUTBOX_DISPATCH_BATCH_SIZE` | `50` | размер пачки dispatch |
| `OUTBOX_RECOVERY_INTERVAL_SECONDS` | `60` | период recovery в beat |
| `LLM_MODE` | `stub` | режим LLM (`stub`/`real`) |
| `LLM_PROVIDER` / `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | — | OpenAI-compatible настройки |
| `LLM_TIMEOUT_SECONDS` / `LLM_TEMPERATURE` / `LLM_MAX_OUTPUT_TOKENS` | `30`/`0`/`1024` | параметры LLM |
| `CONFIDENCE_AUTO_THRESHOLD` | `0.90` | fallback порога auto |
| `CONFIDENCE_MANUAL_THRESHOLD` | `0.70` | fallback порога manual |
| `GROUPING_WINDOW_SECONDS` | `45` | fallback окна группировки |
| `SEED_ON_START` | `true` | включать seed |
| `SEED_ADMIN_PASSWORD` / `SEED_TRACKER_PASSWORD` / `SEED_MANAGER_PASSWORD` | `admin`/`tracker`/`manager` | учебные dev-пароли seed |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO`/`human` | логирование (`human`/`json`) |

## Команды

```bash
make up          # поднять контур
make down        # остановить
make test        # pytest внутри api-контейнера
make lint        # ruff check .
make format      # ruff format .
make seed        # python -m app.db.seed (идемпотентно)
make upgrade     # alembic upgrade head
make downgrade   # alembic downgrade base
```

Или напрямую:

```bash
docker compose exec -T api pytest -q
docker compose exec -T api ruff check .
docker compose exec -T api ruff format --check .
docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub
```

## Оценка классификатора

```bash
docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub
```

Скрипт берёт демо-компанию `romashka`, вызывает классификатор на
`tests/fixtures/classification_samples.jsonl` (48 примеров) через БД-справочники без
создания кейсов/сообщений, печатает JSON-отчёт (accuracy по 4 полям, матрицы ошибок,
калибровочные корзины `<0.70`, `0.70–0.90`, `>=0.90`). Для `stub` требуется accuracy
≥ 0.90 по классу и категории. Для `real`:

```bash
LLM_MODE=real LLM_API_KEY=... LLM_MODEL=... \
  docker compose exec -T -e LLM_MODE=real -e LLM_API_KEY -e LLM_MODEL api \
  python -m app.scripts.evaluate_classifier --mode real
```

## Как включить auto-режим для демо

По умолчанию seed ставит `default_automation_mode="test"` (только классификация и
аудит, без задач/сообщений). Для E2E:

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='\"auto\"' where key='default_automation_mode';"
```

Удобно уменьшить окно группировки (по умолчанию 45 сек; допустимо 0 или 5–60):

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='5' where key='grouping_window_seconds';"
# или через /admin/settings, или company.settings.grouping_window_seconds
```

После проверки вернуть:

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='\"test\"' where key='default_automation_mode';"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='45' where key='grouping_window_seconds';"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update employees set is_available=true where bitrix_user_id in (101,102);"
```

## E2E-сценарии этапа 3 (живой контур)

После `docker compose up -d --build`, `alembic upgrade head` и включения auto
(см. выше; окно группировки 5 сек):

```bash
# 0) Чистые моки
curl -sS -X POST http://localhost:8001/mock/wazzup/reset
curl -sS -X POST http://localhost:8002/mock/bitrix24/reset

# 1) Счёт с полными данными → задача в мок-Битрикс + подтверждение клиенту
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Выставите счёт на оплату: сумма 250000, контрагент ООО Ромашка, договор 12","author":{"id":"client-1","name":"Иван"}}'
# подождать 4–10 сек; проверить:
#  cases(status=transferred_to_crm, bitrix_task_id), bitrix mock tasks (RESPONSIBLE_ID=101,
#  UF_AI_CASE_ID), mock-wazzup messages (подтверждение), outbox sent

# 2) Уточнение → awaiting_clarification + вопрос клиенту; ответ → та же задача
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Выставите счёт на оплату"}'
# подождать awaiting_clarification и сообщение-вопрос, затем:
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Сумма 250000, контрагент ООО Ромашка, договор 12"}'
# подождать: тот же case (новый не создан), missing_data пуст, transferred_to_crm

# 3) Группировка: два сообщения одного запроса → один case с двумя case_messages и одна задача
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Нужен счёт на оплату"}'
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Сумма 10000, контрагент ООО Ромашка, договор 7"}'

# 4) Два независимых запроса → два кейса/две отдельные обработки
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Выставите счёт на оплату, сумма 5000, контрагент ООО Ромашка, договор 1"}'
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"max","chat_id":"max-demo-001","text":"Также нужен акт сверки за квартал"}'
# В seed-справочнике правило есть только для realizaciya/schet, поэтому второй кейс
# (акт сверки) уходит в manual_review(no_assignee) без задачи — это штатное поведение
# «нет правила → не назначать случайного исполнителя». Для акта сверки можно создать
# правило в /admin/routing-rules и повторить сценарий.

# 5) Претензия → claim_high_risk в manual review, без задачи и без сообщения
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Почему не выполнена задача? Это уже претензия"}'

# 6) Нет доступного исполнителя → no_assignee
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update employees set is_available=false where bitrix_user_id in (101,102);"
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Выставите счёт, сумма 1000, контрагент ООО Ромашка, договор 2"}'
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update employees set is_available=true where bitrix_user_id in (101,102);"

# 7) Сбой Bitrix при создании → retry → одна задача
curl -sS -X POST http://localhost:8002/mock/bitrix24/faults -H 'Content-Type: application/json' \
  -d '{"fail_next":1,"method":"tasks.task.add","status_code":503}'
curl -sS -X POST http://localhost:8001/mock/wazzup/events -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Выставите счёт, сумма 7000, контрагент ООО Ромашка, договор 3"}'
# подождать >10 сек: outbox attempts=2, sent, одна задача

# 8) UI: логин, очередь, админка (curl с cookie)
curl -sS -c /tmp/cj -b /tmp/cj http://localhost:8000/login -o /tmp/login.html
CSRF=$(grep -o 'name="_csrf" value="[^"]*"' /tmp/login.html | head -1 | sed 's/.*value="//;s/"//')
curl -sS -c /tmp/cj -b /tmp/cj -X POST http://localhost:8000/login \
  -d "username=admin&password=admin&_csrf=$CSRF" -o /dev/null -w '%{http_code}\n'
curl -sS -c /tmp/cj -b /tmp/cj http://localhost:8000/ | head -5
curl -sS -c /tmp/cj -b /tmp/cj http://localhost:8000/tracker/review | head -5
curl -sS -c /tmp/cj -b /tmp/cj http://localhost:8000/admin/companies | head -5
curl -sS -c /tmp/cj -b /tmp/cj http://localhost:8000/admin/routing-rules | head -5
curl -sS -c /tmp/cj -b /tmp/cj http://localhost:8000/admin/settings | head -5
```

Проверка БД:

```bash
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select status, message_class, bitrix_task_id, missing_data, recommended_action from cases order by created_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select external_message_id, processing_status, case_id, text from inbound_messages order by created_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select reason, status, case_id, assigned_to from manual_review_items order by created_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select topic, status, attempts, last_error from outbox_messages order by created_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select idempotency_key, status, external_message_id, text from outbound_messages order by created_at;"
curl -sS http://localhost:8002/mock/bitrix24/tasks
curl -sS http://localhost:8001/mock/wazzup/messages
```

Логи: `docker compose logs --tail=100 api worker beat mock-wazzup mock-bitrix24`
(без необработанных traceback).

## Структура проекта

```text
.
├── app/
│   ├── main.py              # create_app(), SessionMiddleware, обработчики ошибок
│   ├── core/                # config, logging, middleware, security, labels
│   ├── db/                  # base, session, seed
│   ├── models/              # SQLAlchemy-модели + enum (включая app_users)
│   ├── schemas/             # Pydantic-схемы (webhook, classifier/bundle, ошибки)
│   ├── api/                 # health, /api/v1/webhooks/wazzup
│   ├── services/
│   │   ├── outbox.py        # claim/process/backoff/dead/recovery
│   │   ├── ingestion.py     # raw_event → inbound_messages/фильтры/группировка
│   │   ├── grouping.py      # окно, short-reply bypass, flush_chat_group
│   │   ├── routing.py       # правила, исполнители, SLA, приоритет, automation flags
│   │   ├── dispatch.py      # action engine (Битрикс24, шаблоны, manual review)
│   │   ├── bitrix_client.py # sync-клиент Mock Bitrix24
│   │   ├── wazzup_client.py # sync-клиент Mock Wazzup (исходящие)
│   │   ├── outbound.py      # шаблоны, outbound_messages, отправка
│   │   ├── manual_review.py # идемпотентное создание manual review
│   │   ├── audit.py         # запись audit_log
│   │   └── classifier/      # prompts, masking, context, llm (Stub/OpenAI), validator, service
│   ├── scripts/             # evaluate_classifier.py
│   ├── worker/              # Celery app + beat schedule + задачи
│   ├── web/                 # auth, tracker, admin, utils (сессия/CSRF/шаблоны)
│   ├── templates/           # base, login, dashboard, tracker/*, admin/*
│   └── static/css/
├── mocks/
│   ├── wazzup/              # Mock Wazzup (FastAPI + SQLite, idempotency_key)
│   └── bitrix24/            # Mock Bitrix24 (FastAPI + SQLite, fault injection)
├── alembic/                 # 0001_initial_schema, 0002_dispatch_ui
├── docker/postgres/init/    # создание ai_manager_test
├── tests/                   # pytest (routing, dispatch, outbound, grouping, auth/admin, manual review, ...)
├── docs/                    # architecture, api-contracts, classifier-contract, assumptions, ui-guide, data-model
├── Dockerfile, docker-compose.yml, pyproject.toml, Makefile
```

## Что реализовано на этапе 3

- **Миграция 0002 и модели**: `app_users`, `automation_enabled` у компаний/чатов/
  категорий, `inbound_messages.processing_status` + индекс, seed пользователей
  (PBKDF2), шаблон `clarification_status_reply`, `bitrix_crm_company_id="1"` у
  демо-компании.
- **Маршрутизация**: приоритет правил (компания/глобальное × категория/подкатегория),
  выбор основного → заместителя → резервного (и override из трекера), `sla_due_at`,
  приоритет Bitrix, проверка `automation_enabled` на всех уровнях, исключения в
  ручную проверку (`no_assignee`, `other` с `missing_sla`/`missing_priority`/`automation_disabled`).
- **Action engine**: `case.dispatch` (`create_task`, `clarify_client`,
  `append_to_case`, `escalate_human`, `no_action`), идемпотентность (поиск задачи по
  `UF_AI_CASE_ID`, маркер комментария, ключи outbound), формирование полей задачи
  (`UF_AI_*`, `UF_CRM_TASK`, `TAGS`, `DEADLINE`, `PRIORITY`), подтверждения клиенту
  после регистрации, ответы о статусе по подтверждённому статусу Bitrix.
- **Mock Bitrix24 клиент**: `BitrixClient` с разделением transient/permanent ошибок;
  outbox dead-побочные эффекты для `case.dispatch`/`outbound.send`/`chat.group.flush`;
  Mock Wazzup поддерживает `idempotency_key` (повтор → `200 duplicate`).
- **Исходящие**: `outbound_messages` + `outbound.send`, только шаблоны, без дублей
  при ретраях, `outbound_sent`/`outbound_failed`/`outbound_template_missing` аудит.
- **Группировка и пакетная классификация**: окно 30–60 сек (настраиваемое, 0 —
  сразу, max-wait 2 окна), немедленная обработка ответа на уточнение, пакетный
  JSON `{"requests":[... + source_message_ids]}` с полной валидацией покрытия,
  `awaiting_case` в контексте, обновление родителя и повторные уточнения, stub для
  пакетов и awaiting-ответов, repair для пакета.
- **Авторизация и UI**: сессия, PBKDF2, CSRF во всех POST-формах, роли
  admin/tracker/manager, дашборд, очередь трекера (подтвердить/исправить класс,
  категорию, действие, переопределить исполнителя), список обращений, CRUD-админка.
- **Тесты и документация**: 170+ тестов (routing, action engine, outbound, grouping,
  bundle classification, auth/admin, manual review, обновлённые stage 2 тесты),
  обновлённые README и docs (architecture, api-contracts, classifier-contract,
  assumptions, ui-guide).

## Что дальше (этап 4)

- SLA-планировщик, напоминания и эскалации по срокам (рабочие часы/календарь).
- Аналитика, отчёты, экспорт XLSX/CSV.
- Расширенный kill switch и эксплуатационные фичи.
- Финальный пилот, нагрузочное тестирование, подключение реальных Wazzup/Битрикс24.
