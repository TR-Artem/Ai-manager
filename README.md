# Ai-manager

**AI-диспетчер клиентских обращений** — учебная реализация ТЗ для ООО «АудитКонсалт»
(производственная практика, 4 курс).

Система принимает сообщения из групповых чатов Telegram/MAX (через Wazzup), определяет
компанию по ID чата, классифицирует сообщения через LLM в строгий JSON, маршрутизирует
обращения детерминированными правилами и создаёт задачи в Битрикс24 либо отправляет
обращение в очередь ручной проверки.

> **Статус этапа 2:** реализованы полноценные моки Wazzup и Битрикс24 (SQLite, fault
> injection), вебхук Wazzup с HMAC и идемпотентностью, надёжная очередь outbox +
> Celery beat/worker (lease, backoff, recovery, dead → ручная проверка), обработка
> события (фильтрация, идентификация компании), LLM-классификатор (OpenAI-compatible +
> stub, строгий JSON, repair, `ai_runs`), создание `case`/`manual_review_items` по
> режимам, тестовая выборка и скрипт оценки. Маршрутизация, задачи в Битрикс24,
> группировка, исходящие сообщения, CRUD-админка, SLA и аналитика — этап 3–4.

---

## Стек

| Слой | Технология |
| --- | --- |
| Язык | Python 3.12 |
| Web | FastAPI, Uvicorn |
| UI | Jinja2 + HTMX + Tailwind (CDN) |
| ORM / миграции | SQLAlchemy 2.x (sync), Alembic, psycopg v3 |
| СУБД | PostgreSQL 16 |
| Очереди | Redis 7 + Celery (worker + beat) |
| Валидация | Pydantic v2 + pydantic-settings |
| HTTP-клиент | httpx |
| Качество | pytest, ruff |

## Схема контейнеров

```text
                        ┌─────────────────────────────┐
                        │  api (FastAPI, :8000)       │
                        │  health, web, /api/v1       │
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
```

После старта доступны URL:

| URL | Назначение |
| --- | --- |
| http://localhost:8000 | Веб-дашборд |
| http://localhost:8000/docs | OpenAPI (Swagger UI) |
| http://localhost:8000/health/live | Liveness |
| http://localhost:8000/health/ready | Readiness (DB + Redis) |
| http://localhost:8001/health | Mock Wazzup |
| http://localhost:8002/health | Mock Bitrix24 |

Сервисы: `db`, `redis`, `api`, `worker`, `beat`, `mock-wazzup`, `mock-bitrix24`.
Остановка: `docker compose down` (volume’ы `pgdata`, `mock_wazzup_data`,
`mock_bitrix24_data` сохраняются, повторный `up` работает).

## Переменные окружения

Полный список — в `.env.example`. Ключевые:

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://ai_manager:ai_manager@db:5432/ai_manager` | основная БД |
| `TEST_DATABASE_URL` | `...@db:5432/ai_manager_test` | БД для тестов |
| `REDIS_URL` | `redis://redis:6379/0` | Redis (Celery broker/backend) |
| `WEBHOOK_SECRET` | `dev-webhook-secret` | HMAC-секрет вебхука Wazzup |
| `API_WEBHOOK_URL` | `http://api:8000/api/v1/webhooks/wazzup` | куда mock-wazzup шлёт вебхук |
| `BITRIX_WEBHOOK_TOKEN` | `dev-bitrix-token` | токен мока Битрикс24 |
| `MOCK_WAZZUP_DB` | `/data/wazzup.sqlite3` | SQLite мока Wazzup |
| `MOCK_BITRIX24_DB` | `/data/bitrix24.sqlite3` | SQLite мока Битрикс24 |
| `WEBHOOK_TIMEOUT_SECONDS` | `10` | таймаут доставки вебхука |
| `OUTBOX_LEASE_SECONDS` | `300` | lease outbox-элемента в обработке |
| `OUTBOX_BASE_BACKOFF_SECONDS` | `5` | базовый backoff retry |
| `OUTBOX_MAX_BACKOFF_SECONDS` | `300` | максимальный backoff |
| `OUTBOX_DISPATCH_BATCH_SIZE` | `50` | размер пачки dispatch |
| `OUTBOX_RECOVERY_INTERVAL_SECONDS` | `60` | период recovery в beat |
| `LLM_MODE` | `stub` | режим LLM (`stub`/`real`) |
| `LLM_PROVIDER` | `openai` | провайдер для `ai_runs` |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | базовый URL OpenAI-compatible |
| `LLM_MODEL` | пусто | модель (для `real`) |
| `LLM_API_KEY` | пусто | ключ (для `real`, не коммитить) |
| `LLM_TIMEOUT_SECONDS` | `30` | таймаут LLM |
| `LLM_TEMPERATURE` | `0` | temperature |
| `LLM_MAX_OUTPUT_TOKENS` | `1024` | max_tokens |
| `CONFIDENCE_AUTO_THRESHOLD` | `0.90` | порог автопрохождения (fallback) |
| `CONFIDENCE_MANUAL_THRESHOLD` | `0.70` | порог ручной проверки (fallback) |
| `SEED_ON_START` | `true` | включать seed |
| `LOG_FORMAT` | `human` | формат логов (`human`/`json`) |

Compose читает значения из `.env` с фолбэком `${VAR:-default}`, поэтому работает и без
файла `.env`.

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

## Проверка этапа 2 (E2E)

После `docker compose up -d --build`:

```bash
curl -fsS http://localhost:8000/health/ready
curl -fsS http://localhost:8001/health
curl -fsS http://localhost:8002/health
docker compose exec -T api pytest -q
docker compose exec -T api ruff check .
docker compose exec -T api ruff format --check .
docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub
```

Сценарий на живом контуре (beat/worker обрабатывают за 4–8 секунд):

```bash
# 1. Известный чат, счёт → case(classified) и ai_runs
curl -sS -X POST http://localhost:8001/mock/wazzup/events \
  -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Здравствуйте, выставите счёт на оплату","author":{"id":"client-1","name":"Иван"}}'

# 2. Повторная доставка (event_id из ответа) → duplicate, без нового case/ai_run
curl -sS -X POST http://localhost:8001/mock/wazzup/events/<event_id>/redeliver

# 3. Неизвестный чат → manual_review_items(chat_not_found)
curl -sS -X POST http://localhost:8001/mock/wazzup/events \
  -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-unknown","text":"Тест неизвестного чата"}'

# 4. Исходящее сотрудника и MAX-чат
curl -sS -X POST http://localhost:8001/mock/wazzup/events \
  -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","direction":"outbound","text":"Ответ сотрудника"}'
curl -sS -X POST http://localhost:8001/mock/wazzup/events \
  -H 'Content-Type: application/json' \
  -d '{"channel":"max","chat_id":"max-demo-001","text":"Спасибо, получили"}'

# Проверка БД
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select channel, external_chat_id, status, attempts, error_message from raw_events order by received_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select direction, external_chat_id, text, case_id from inbound_messages order by created_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select status, message_class, category_id, confidence, recommended_action from cases order by created_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select reason, status, case_id, raw_event_id from manual_review_items order by created_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select provider, model, is_valid, confidence, latency_ms from ai_runs order by created_at;"
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "select topic, status, attempts, last_error from outbox_messages order by created_at;"

# 5. Режим auto + низкая уверенность → low_confidence
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='\"auto\"' where key='default_automation_mode';"
curl -sS -X POST http://localhost:8001/mock/wazzup/events \
  -H 'Content-Type: application/json' \
  -d '{"channel":"telegram","chat_id":"tg-demo-001","text":"Сделайте как в прошлый раз"}'
# Вернуть режим test после проверки:
docker compose exec -T db psql -U ai_manager -d ai_manager -c \
  "update system_settings set value='\"test\"' where key='default_automation_mode';"

# 6. Мок Битрикс24
curl -sS -X POST 'http://localhost:8002/rest/tasks.task.add?auth=dev-bitrix-token' \
  -H 'Content-Type: application/json' \
  -d '{"TITLE":"Тестовая задача","RESPONSIBLE_ID":101,"CREATED_BY":900,"DESCRIPTION":"Проверка мока","UF_AI_CASE_ID":"case-1"}'
curl -sS -X POST 'http://localhost:8002/rest/tasks.task.list?auth=dev-bitrix-token' \
  -H 'Content-Type: application/json' -d '{}'
curl -sS -X POST 'http://localhost:8002/rest/task.commentitem.add?auth=dev-bitrix-token' \
  -H 'Content-Type: application/json' -d '{"TASKID":1000,"FIELDS":{"POST_MESSAGE":"Комментарий","AUTHOR_ID":900}}'
curl -sS -X POST 'http://localhost:8002/rest/tasks.task.add' -H 'Content-Type: application/json' -d '{}' -i  # 401

# 7. Fault injection мока Битрикс24
curl -sS -X POST 'http://localhost:8002/mock/bitrix24/faults' -H 'Content-Type: application/json' \
  -d '{"fail_next":1,"method":"tasks.task.add","status_code":503}'
# первый tasks.task.add → 503, второй → 200
```

Проверка логов: `docker compose logs --tail=100 api worker beat mock-wazzup mock-bitrix24`
(без необработанных traceback).

## Оценка классификатора

```bash
docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub
```

Скрипт берёт демо-компанию `romashka`, вызывает классификатор на
`tests/fixtures/classification_samples.jsonl` (48 примеров) через БД-справочники без
создания кейсов/сообщений, печатает JSON-отчёт: accuracy по `message_class`, `category`,
`subcategory`, `recommended_action`, матрицы ошибок, калибровочные корзины `<0.70`,
`0.70–0.90`, `>=0.90`. Для `stub` требуется accuracy ≥ 0.90 по классу и категории.

Для реального провайдера:

```bash
LLM_MODE=real LLM_API_KEY=... LLM_MODEL=... \
  docker compose exec -T -e LLM_MODE=real -e LLM_API_KEY -e LLM_MODEL api \
  python -m app.scripts.evaluate_classifier --mode real
```

## Структура проекта

```text
.
├── app/
│   ├── main.py              # factory create_app(), обработчики ошибок
│   ├── core/                # config, logging, middleware
│   ├── db/                  # base, session, seed
│   ├── models/              # SQLAlchemy-модели + enum
│   ├── schemas/             # Pydantic-схемы (webhook, classifier, ошибки)
│   ├── api/                 # health, /api/v1/webhooks/wazzup
│   ├── services/
│   │   ├── outbox.py        # claim/process/backoff/dead/recovery
│   │   ├── ingestion.py     # raw_event → inbound_messages/фильтры/чат
│   │   ├── audit.py         # запись audit_log
│   │   └── classifier/      # prompts, masking, context, llm, validator, service
│   ├── scripts/             # evaluate_classifier.py
│   ├── worker/              # Celery app + beat schedule + задачи
│   ├── web/                 # веб-роутер (дашборд)
│   ├── templates/           # Jinja2
│   └── static/css/
├── mocks/
│   ├── wazzup/              # Mock Wazzup (FastAPI + SQLite)
│   └── bitrix24/            # Mock Bitrix24 (FastAPI + SQLite)
├── alembic/                 # миграции (0001_initial_schema)
├── docker/postgres/init/    # init-скрипт (создание ai_manager_test)
├── tests/                   # pytest + fixtures/classification_samples.jsonl
├── docs/                    # архитектура, контракты, допущения, модель данных
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── Makefile
```

## Что реализовано на этапе 2

- **Конфигурация и compose**: новые env (`API_WEBHOOK_URL`, `BITRIX_WEBHOOK_TOKEN`,
  `MOCK_*_DB`, параметры outbox/LLM), сервис `beat`, volume’ы моков, healthcheck’и.
- **Вебхук Wazzup** `POST /api/v1/webhooks/wazzup`: HMAC-SHA256 от сырых байтов,
  валидация `WazzupEvent`, идемпотентность `channel:chat_id:message_id`, атомарное
  создание `raw_events` + `outbox_messages` + `audit_log`, `202`/`200 duplicate`/`401`/`422`.
- **Outbox и Celery**: `claim_pending` (`FOR UPDATE SKIP LOCKED`, lease через
  `next_attempt_at`), атомарные `sent`/rollback, экспоненциальный backoff, `dead` с
  `manual_review_items(integration_error)`, `recover_stuck`, beat-расписание
  (`dispatch-outbox` каждые 2 сек, `recover-stuck-outbox`).
- **Обработка события**: создание `inbound_messages` для любого валидного события,
  фильтрация `outbound`/`system`/`system type`/не-групповых чатов, поиск чата и компании,
  `chat_not_found`/`company_inactive` → ручная проверка, постановка
  `inbound_message.classify` в outbox.
- **LLM-классификатор**: строгий JSON из 12 полей (`company_id`, `related_case_id`,
  `reason`), Pydantic + бизнес-валидация, OpenAI-compatible адаптер с JSON Schema,
  детерминированный `StubLLM` (15+ сценариев), repair-попытка, `ai_runs`, маскирование
  персональных/платёжных данных, промпт `classifier_v1` с контекстом чата/компании/правил.
- **Создание обращения**: `case` + `case_messages` + `inbound_message.case_id`, режимы
  `test`/`manual`/`auto` с порогами confidence из `system_settings`, ручная проверка
  `low_confidence`/`other`/`invalid_ai_output`/`integration_error`.
- **Моки**: Wazzup (генерация событий, доставка с HMAC, redeliver, история, исходящие
  сообщения, fault injection, reset) и Битрикс24 (авторизация, задачи CRUD/list с
  фильтрами, комментарии, `user.get`, `crm.company.list`, fault injection, reset).
- **Тесты и документация**: 100+ тестов (вебхук, outbox, ingestion, валидация, пайплайн
  классификатора, моки, маскирование, оценка stub), обновлённые README и docs,
  выборка из 48 примеров и скрипт оценки.

## Что дальше (этап 3)

- Детерминированная маршрутизация «компания + категория → отдел → исполнитель» по
  `routing_rules`.
- Интеграция с Битрикс24 через outbox: `tasks.task.add` / `task.commentitem.add` /
  `tasks.task.update`, привязка `bitrix_task_id`.
- Группировка сообщений в окне 30–60 сек (`grouping_key`, `related_case_id`).
- Уточнения у клиента и исходящие сообщения через Wazzup (`outbound_messages`).
- CRUD-админка ручной проверки, SLA, аналитика, авторизация (этап 4).
