"""Конфигурация приложения на основе pydantic-settings.

Все значения читаются из переменных окружения (регистронезависимо) и из файла
`.env`, если он присутствует. Для продакшена реальные секреты (WEBHOOK_SECRET,
JWT_SECRET, LLM_API_KEY) обязаны задаваться через окружение, а не через `.env`.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Общие
    APP_ENV: str = "development"
    APP_NAME: str = "ai-manager"
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000

    # База данных / кэш
    DATABASE_URL: str = "postgresql+psycopg://ai_manager:ai_manager@db:5432/ai_manager"
    TEST_DATABASE_URL: str = "postgresql+psycopg://ai_manager:ai_manager@db:5432/ai_manager_test"
    REDIS_URL: str = "redis://redis:6379/0"

    # Секреты (заглушки, только для разработки)
    WEBHOOK_SECRET: str = "dev-webhook-secret"
    JWT_SECRET: str = "dev-jwt-secret"

    # Моки внешних систем
    MOCK_WAZZUP_URL: str = "http://mock-wazzup:8001"
    MOCK_BITRIX24_URL: str = "http://mock-bitrix24:8002"
    API_WEBHOOK_URL: str = "http://api:8000/api/v1/webhooks/wazzup"
    BITRIX_WEBHOOK_TOKEN: str = "dev-bitrix-token"
    BITRIX_SERVICE_USER_ID: int = 900
    BITRIX_TIMEOUT_SECONDS: int = 10
    WAZZUP_TIMEOUT_SECONDS: int = 10
    MOCK_WAZZUP_DB: str = "/data/wazzup.sqlite3"
    MOCK_BITRIX24_DB: str = "/data/bitrix24.sqlite3"
    WEBHOOK_TIMEOUT_SECONDS: int = 10

    # Outbox / фоновая обработка
    OUTBOX_LEASE_SECONDS: int = 300
    OUTBOX_BASE_BACKOFF_SECONDS: int = 5
    OUTBOX_MAX_BACKOFF_SECONDS: int = 300
    OUTBOX_DISPATCH_BATCH_SIZE: int = 50
    OUTBOX_RECOVERY_INTERVAL_SECONDS: int = 60

    # SLA / контроль исполнения
    SLA_CHECK_INTERVAL_SECONDS: int = 60
    TASK_NOT_STARTED_REMINDER_MINUTES: int = 30
    SLA_APPROACHING_PERCENT: int = 80

    # LLM
    LLM_PROVIDER: str = "openai"
    LLM_BASE_URL: str = "https://api.openai.com/v1"
    LLM_MODEL: str = ""
    LLM_API_KEY: str = ""
    LLM_MODE: str = "stub"  # stub | real
    LLM_TIMEOUT_SECONDS: int = 30
    LLM_TEMPERATURE: float = 0.0
    LLM_MAX_OUTPUT_TOKENS: int = 1024

    # Пороги классификации
    CONFIDENCE_AUTO_THRESHOLD: float = 0.90
    CONFIDENCE_MANUAL_THRESHOLD: float = 0.70
    GROUPING_WINDOW_SECONDS: int = 45

    # Веб-сессия (dev-значения; для prod задавать через окружение)
    SESSION_COOKIE_NAME: str = "ai_manager_session"
    SESSION_COOKIE_SECURE: bool = False

    # Стартовая инициализация (пароли — учебные dev-значения)
    SEED_ON_START: bool = True
    SEED_ADMIN_PASSWORD: str = "admin"
    SEED_TRACKER_PASSWORD: str = "tracker"
    SEED_MANAGER_PASSWORD: str = "manager"

    # Логирование
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "human"  # human | json


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
