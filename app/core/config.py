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

    # LLM
    LLM_PROVIDER: str = "openai"
    LLM_MODEL: str = ""
    LLM_API_KEY: str = ""
    LLM_MODE: str = "stub"  # stub | real

    # Пороги классификации
    CONFIDENCE_AUTO_THRESHOLD: float = 0.90
    CONFIDENCE_MANUAL_THRESHOLD: float = 0.70
    GROUPING_WINDOW_SECONDS: int = 45

    # Стартовая инициализация
    SEED_ON_START: bool = True

    # Логирование
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "human"  # human | json


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
