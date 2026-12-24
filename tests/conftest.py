"""Фикстуры pytest: тестовая БД (изолированная схема) и HTTP-клиент."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.models  # noqa: F401  (регистрирует все модели в Base.metadata)
from app.core.config import settings
from app.db.base import Base
from app.main import app


@pytest.fixture(scope="session")
def test_engine():
    engine = create_engine(settings.TEST_DATABASE_URL, pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture()
def db_session(test_engine) -> Session:
    """Сессия на изолированной тестовой схеме (create_all/drop_all на каждый тест)."""
    Base.metadata.create_all(test_engine)
    session_factory = sessionmaker(bind=test_engine, autoflush=False, autocommit=False)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(test_engine)


@pytest.fixture()
def client():
    with TestClient(app) as test_client:
        yield test_client
