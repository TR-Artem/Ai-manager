FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# curl используется healthcheck'ами docker-compose.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Сначала копируем исходники, затем ставим зависимости из pyproject.toml.
COPY pyproject.toml README.md ./
COPY app ./app
COPY mocks ./mocks
COPY alembic.ini ./
COPY alembic ./alembic
COPY tests ./tests
COPY docs ./docs

RUN pip install --no-cache-dir ".[dev]" && rm -rf build

# Запуск от непривилегированного пользователя. /data — точка монтирования
# volume'ов моков, каталог должен быть доступен пользователю app.
RUN addgroup --system app && adduser --system --ingroup app app
RUN mkdir -p /data && chown -R app:app /app /data
USER app

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
