"""Проверка health-эндпоинтов и веб-дашборда."""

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


def test_dashboard(client) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "AI-диспетчер" in response.text
