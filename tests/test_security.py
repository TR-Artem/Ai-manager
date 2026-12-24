"""Тесты эксплуатационной безопасности: заголовки, kill switch, экспорт справочников."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.seed import seed
from app.models import SystemSetting
from app.scripts.export_dictionaries import collect_dictionaries, export_dictionaries


def test_security_headers_present_on_html_api_and_static(client) -> None:
    for path in ("/health/live", "/login", "/static/css/app.css"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "same-origin"
        assert "geolocation=()" in response.headers["permissions-policy"]


def test_kill_switch_banner_on_dashboard_and_settings(
    api_client, seeded_db: Session, login
) -> None:
    login("admin", "admin")
    response = api_client.get("/")
    assert response.status_code == 200
    assert "Автоматизация выключена (kill switch)" not in response.text

    setting = seeded_db.get(SystemSetting, "automation_enabled")
    assert setting is not None
    setting.value = False
    seeded_db.commit()

    dashboard = api_client.get("/")
    assert dashboard.status_code == 200
    assert "Автоматизация выключена (kill switch)" in dashboard.text

    settings_page = api_client.get("/admin/settings")
    assert settings_page.status_code == 200
    assert "Автоматизация выключена (kill switch)" in settings_page.text


def test_seed_adds_sla_settings_and_does_not_overwrite_existing(
    seeded_db: Session,
) -> None:
    working_hours = seeded_db.get(SystemSetting, "working_hours")
    reminder = seeded_db.get(SystemSetting, "sla_not_started_reminder_minutes")
    approaching = seeded_db.get(SystemSetting, "sla_approaching_percent")
    assert working_hours is not None
    assert working_hours.value == {
        "timezone": "Europe/Moscow",
        "workdays": [1, 2, 3, 4, 5],
        "start": "09:00",
        "end": "18:00",
        "holidays": [],
    }
    assert reminder is not None and reminder.value == 30
    assert approaching is not None and approaching.value == 80

    mode = seeded_db.get(SystemSetting, "default_automation_mode")
    assert mode is not None and mode.value == "test"
    mode.value = "auto"
    seeded_db.commit()

    seed(seeded_db)
    seeded_db.refresh(mode)
    assert mode.value == "auto"


def test_export_dictionaries_writes_json_and_csv_without_secrets(
    seeded_db: Session, tmp_path: Path
) -> None:
    seeded_db.add(SystemSetting(key="llm_api_secret", value="super-secret", description="тест"))
    seeded_db.commit()

    data = collect_dictionaries(seeded_db)
    assert set(data) == {
        "companies",
        "chats",
        "departments",
        "employees",
        "categories",
        "subcategories",
        "routing_rules",
        "message_templates",
        "system_settings",
    }
    assert any(item["slug"] == "romashka" for item in data["companies"])
    assert len(data["categories"]) == 10
    assert len(data["subcategories"]) > 0
    assert any(rule["sla_minutes"] == 120 for rule in data["routing_rules"])
    setting_keys = {item["key"] for item in data["system_settings"]}
    assert {
        "working_hours",
        "sla_not_started_reminder_minutes",
        "sla_approaching_percent",
    } <= setting_keys
    assert "llm_api_secret" not in setting_keys

    files = export_dictionaries(seeded_db, tmp_path)
    names = {path.name for path in files}
    assert "companies.json" in names and "companies.csv" in names
    assert "routing_rules.json" in names and "message_templates.csv" in names
    assert "system_settings.json" in names

    companies = json.loads((tmp_path / "companies.json").read_text(encoding="utf-8"))
    assert companies[0]["slug"] == "romashka"
    with (tmp_path / "companies.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter=";"))
    assert rows[0]["slug"] == "romashka"
    settings_json = (tmp_path / "system_settings.json").read_text(encoding="utf-8")
    assert "llm_api_secret" not in settings_json
    assert "working_hours" in settings_json

    # Только JSON или только CSV.
    json_only_dir = tmp_path / "json_only"
    json_files = export_dictionaries(seeded_db, json_only_dir, formats=("json",))
    assert json_files and all(path.suffix == ".json" for path in json_files)

    # Справочник читается из БД и без лишних изменений.
    assert seeded_db.scalar(select(SystemSetting).where(SystemSetting.key == "working_hours"))
