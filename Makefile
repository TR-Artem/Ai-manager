.PHONY: help up down build logs ps test lint format seed migrate upgrade downgrade shell

help:
	@echo "Доступные команды:"
	@echo "  make up        - поднять контур (docker compose up -d --build)"
	@echo "  make down      - остановить контур"
	@echo "  make logs      - логи сервисов"
	@echo "  make ps        - статус контейнеров"
	@echo "  make test      - прогнать тесты внутри api-контейнера"
	@echo "  make lint      - ruff check внутри api-контейнера"
	@echo "  make format    - ruff format внутри api-контейнера"
	@echo "  make seed      - идемпотентный seed внутри api-контейнера"
	@echo "  make upgrade   - alembic upgrade head"
	@echo "  make downgrade - alembic downgrade base"
	@echo "  make shell     - bash внутри api-контейнера"

up:
	cp -n .env.example .env || true
	docker compose up -d --build

down:
	docker compose down

build:
	docker compose build

logs:
	docker compose logs --tail=100 api worker mock-wazzup mock-bitrix24

ps:
	docker compose ps

test:
	docker compose exec -T api pytest -q

lint:
	docker compose exec -T api ruff check .

format:
	docker compose exec -T api ruff format .

seed:
	docker compose exec -T api python -m app.db.seed

upgrade:
	docker compose exec -T api alembic upgrade head

downgrade:
	docker compose exec -T api alembic downgrade base

shell:
	docker compose exec api bash
