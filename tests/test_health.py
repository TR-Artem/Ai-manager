"""Проверка health-эндпоинтов и доступа к веб-дашборду."""

from __future__ import annotations


def test_health_live(client) -> None:
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "api"}


def test_health_ready(client) -> None:
    response = client.get("/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"] == {"database": "ok", "redis": "ok"}


def test_dashboard_requires_login(client) -> None:
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login"


def test_dashboard_after_login(api_client, seeded_db, login) -> None:
    login("admin", "admin")
    response = api_client.get("/")
    assert response.status_code == 200
    assert "AI-диспетчер" in response.text
    assert "Открытая ручная проверка" in response.text
