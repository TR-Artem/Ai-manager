.PHONY: help up down build logs ps test lint format seed migrate upgrade downgrade shell backup restore export-dicts evaluate load-test pilot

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
	@echo "  make backup    - резервная копия БД в backups/"
	@echo "  make restore FILE=backups/<file>.sql - восстановление БД"
	@echo "  make export-dicts - выгрузка справочников в exports/"
	@echo "  make evaluate  - оценка классификатора (stub)"
	@echo "  make load-test - нагрузочный прогон через Mock Wazzup"
	@echo "  make pilot     - имитация пилота (in-process, тестовая БД)"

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

backup:
	./scripts/backup_db.sh

restore:
	@if [ -z "$(FILE)" ]; then echo "Укажите FILE=backups/<file>.sql"; exit 1; fi
	./scripts/restore_db.sh "$(FILE)" --yes

export-dicts:
	docker compose exec -T api python -m app.scripts.export_dictionaries --out exports

evaluate:
	docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub

load-test:
	docker compose exec -T api python -m app.scripts.load_test --messages 450 --chats 300 --concurrency 8

pilot:
	docker compose exec -T api python -m app.scripts.pilot_simulation
