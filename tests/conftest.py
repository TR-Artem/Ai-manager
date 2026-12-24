"""Фикстуры pytest: тестовая БД (изолированная схема) и HTTP-клиенты."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.api.routes.webhooks as webhooks_module
import app.models  # noqa: F401  (регистрирует все модели в Base.metadata)
from app.core.config import settings
from app.db.base import Base
from app.db.seed import seed
from app.db.session import get_db
from app.main import app


@pytest.fixture(scope="session")
def test_engine():
    engine = create_engine(settings.TEST_DATABASE_URL, pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture()
def db_session(test_engine) -> Session:
    """Сессия на изолированной тестовой схеме (drop_all/create_all на каждый тест)."""
    # drop_all перед create_all гарантирует чистую схему, даже если предыдущий
    # прогон/скрипт оставил таблицы и данные в тестовой БД.
    Base.metadata.drop_all(test_engine)
    Base.metadata.create_all(test_engine)
    session_factory = sessionmaker(
        bind=test_engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(test_engine)


@pytest.fixture()
def seeded_db(db_session: Session) -> Session:
    """Тестовая сессия с идемпотентным seed демо-данных."""
    seed(db_session)
    return db_session


@pytest.fixture()
def client():
    with TestClient(app) as test_client:
        yield test_client


_CSRF_RE = re.compile(r'name="_csrf"\s+value="([^"]+)"')


def extract_csrf(html: str) -> str | None:
    match = _CSRF_RE.search(html)
    return match.group(1) if match else None


@pytest.fixture()
def get_csrf(api_client: TestClient):
    def _get(path: str = "/login") -> tuple[str, object]:
        response = api_client.get(path)
        token = extract_csrf(response.text)
        assert token, response.text[:1000]
        return token, response

    return _get


@pytest.fixture()
def login(api_client: TestClient, get_csrf):
    """Залогинить пользователя через форму и вернуть CSRF-токен сессии."""

    def _login(username: str = "admin", password: str = "admin") -> str:
        token, _ = get_csrf("/login")
        response = api_client.post(
            "/login",
            data={"username": username, "password": password, "_csrf": token},
            follow_redirects=False,
        )
        assert response.status_code in (302, 303), response.text[:1000]
        return token

    return _login


class _DummyDispatch:
    """Заглушка Celery-задачи dispatch_outbox для тестов без Redis."""

    def __init__(self) -> None:
        self.calls = 0

    def delay(self, *args, **kwargs) -> None:
        self.calls += 1


@pytest.fixture()
def api_client(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """HTTP-клиент приложения с подменой get_db на тестовую сессию."""

    def _override_get_db() -> Iterator[Session]:
        yield db_session

    dummy_dispatch = _DummyDispatch()
    monkeypatch.setattr(webhooks_module, "dispatch_outbox", dummy_dispatch)
    app.dependency_overrides[get_db] = _override_get_db
    try:
        with TestClient(app) as test_client:
            test_client.dummy_dispatch = dummy_dispatch  # type: ignore[attr-defined]
            yield test_client
    finally:
        app.dependency_overrides.pop(get_db, None)
