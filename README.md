# Ai-manager

**AI-диспетчер клиентских обращений** — учебная реализация ТЗ для ООО «АудитКонсалт»
(производственная практика, 4 курс).

Система принимает сообщения из групповых чатов Telegram/MAX (через Wazzup), определяет
компанию по ID чата, классифицирует сообщения через LLM в строгий JSON, маршрутизирует
обращения детерминированными правилами и создаёт задачи в Битрикс24 либо отправляет
обращение в очередь ручной проверки.

> **Статус этапа 1:** создан фундамент проекта — структура репозитория, Docker-контур,
> конфигурация, схема БД с миграцией и seed, скелет FastAPI + веб-интерфейса + Celery,
> минимальные мок-сервисы, документация и тесты. Бизнес-логика приёма сообщений,
> маршрутизации, вызовов LLM и SLA — на этапе 2.

---

## Стек

| Слой | Технология |
| --- | --- |
| Язык | Python 3.12 |
| Web | FastAPI, Uvicorn |
| UI | Jinja2 + HTMX + Tailwind (CDN) |
| ORM / миграции | SQLAlchemy 2.x (sync), Alembic, psycopg v3 |
| СУБД | PostgreSQL 16 |
| Очереди | Redis 7 + Celery |
| Валидация | Pydantic v2 + pydantic-settings |
| Качество | pytest, ruff |

## Схема контейнеров

```text
                        ┌─────────────────────────────┐
                        │  api (FastAPI, :8000)       │
                        │  health, веб, /api/v1       │
                        └──────────┬──────────────────┘
                                   │
              ┌────────────────────┼────────────────────┐
              ▼                    ▼                    ▼
      ┌──────────────┐    ┌──────────────┐    ┌──────────────────┐
      │ db (PG16)    │    │ redis (7)    │    │ worker (Celery)  │
      │ :5433→5432   │    │ :6380→6379   │    └──────────────────┘
      └──────────────┘    └──────────────┘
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

Остановка: `docker compose down` (volume `pgdata` сохраняется, повторный `up` работает).

## Переменные окружения

Полный список — в `.env.example`. Ключевые:

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://ai_manager:ai_manager@db:5432/ai_manager` | основная БД |
| `TEST_DATABASE_URL` | `...@db:5432/ai_manager_test` | БД для тестов |
| `REDIS_URL` | `redis://redis:6379/0` | Redis (Celery broker/backend) |
| `LLM_MODE` | `stub` | режим LLM (`stub`/`real`) |
| `CONFIDENCE_AUTO_THRESHOLD` | `0.90` | порог автопрохождения |
| `CONFIDENCE_MANUAL_THRESHOLD` | `0.70` | порог ручной проверки |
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
docker compose exec -T api python -m app.db.seed
docker compose exec -T api alembic downgrade base && docker compose exec -T api alembic upgrade head
```

## Структура проекта

```text
.
├── app/
│   ├── main.py              # factory create_app(), обработчики ошибок
│   ├── core/                # config, logging, middleware
│   ├── db/                  # base (declarative), session, seed
│   ├── models/              # SQLAlchemy-модели + enum
│   ├── schemas/             # Pydantic-схемы (единый конверт ошибок)
│   ├── api/                 # API-роутеры (health, заготовка /api/v1)
│   ├── web/                 # веб-роутер (дашборд)
│   ├── worker/              # Celery app + задачи
│   ├── templates/           # Jinja2 (base.html, dashboard.html)
│   └── static/css/          # стили
├── mocks/
│   ├── wazzup/              # каркас Mock Wazzup
│   └── bitrix24/            # каркас Mock Bitrix24
├── alembic/                 # миграции (0001_initial_schema)
├── docker/postgres/init/    # init-скрипт (создание ai_manager_test)
├── tests/                   # pytest
├── docs/                    # документация
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── Makefile
```

## Логирование

Формат логов задаётся `LOG_FORMAT`:

- `human` (по умолчанию) — `%Y-%m-%d %H:%M:%S LEVEL [logger] message`;
- `json` — структурные JSON-записи.

Каждому запросу присваивается `X-Request-ID` (пробрасывается из заголовка или
генерируется), он возвращается в ответе и попадает в лог.

## Что реализовано на этапе 1

- Git-репозиторий, структура проекта, Docker-контур (db, redis, api, worker, моки).
- Конфигурация (pydantic-settings), логирование, middleware `X-Request-ID`.
- Полная схема БД (18 таблиц + enum-типы), Alembic-миграция `0001_initial_schema`
  с корректным `downgrade base`.
- Идемпотентный seed: отделы, категории/подкатегории по ТЗ, демо-сотрудники,
  компания «ООО Ромашка», чаты, правило маршрутизации, шаблоны сообщений, настройки.
- Скелет FastAPI: `/health/live`, `/health/ready`, `/docs`, веб-дашборд, заготовка
  `/api/v1`.
- Celery-воркер с задачей-заглушкой `ping`.
- Каркасы моков Wazzup и Bitrix24 (только `/health`).
- Документация и тесты (health, seed-идемпотентность, ограничения БД).

## Что будет на этапе 2

- Приём вебхуков Wazzup (мок) и обработка входящих сообщений (идемпотентность).
- Контракт классификатора и точка расширения LLM (заглушка `stub`).
- Детерминированная маршрутизация «компания + категория → отдел → исполнитель».
- Мок Битрикс24: создание/обновление задач, комментарии, пользователи.
- Очередь ручной проверки и исходящие сообщения (мок Wazzup).
