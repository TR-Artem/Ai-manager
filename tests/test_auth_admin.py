"""Тесты авторизации, ролей, CSRF и CRUD-админки через HTML-формы."""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import verify_password
from app.models import (
    AppUser,
    Category,
    Chat,
    Company,
    Department,
    Employee,
    MessageTemplate,
    RoutingRule,
    Subcategory,
    SystemSetting,
)


def _post(api_client, url: str, data: dict, *, token: str | None = None):
    payload = dict(data)
    if token is not None:
        payload["_csrf"] = token
    return api_client.post(url, data=payload, follow_redirects=False)


def test_login_logout_wrong_password_and_csrf(api_client, seeded_db: Session, get_csrf) -> None:
    login_page = api_client.get("/login")
    assert login_page.status_code == 200
    assert "Войти" in login_page.text
    token = get_csrf("/login")[0]

    # Без CSRF вход запрещён.
    no_csrf = api_client.post(
        "/login",
        data={"username": "admin", "password": "admin"},
        follow_redirects=False,
    )
    assert no_csrf.status_code == 403

    # Неверный пароль — 401 с формой и сообщением.
    wrong = _post(api_client, "/login", {"username": "admin", "password": "wrong"}, token=token)
    assert wrong.status_code == 401
    assert "Неверный логин или пароль" in wrong.text
    assert 'value="admin"' in wrong.text

    # Неизвестный пользователь — 401.
    unknown = _post(api_client, "/login", {"username": "nobody", "password": "x"}, token=token)
    assert unknown.status_code == 401

    # Неактивный пользователь не может войти.
    tracker_user = seeded_db.scalar(select(AppUser).where(AppUser.username == "tracker"))
    assert tracker_user is not None
    tracker_user.is_active = False
    seeded_db.commit()
    inactive = _post(
        api_client, "/login", {"username": "tracker", "password": "tracker"}, token=token
    )
    assert inactive.status_code == 401
    tracker_user.is_active = True
    seeded_db.commit()

    # Успешный вход.
    ok = _post(api_client, "/login", {"username": "admin", "password": "admin"}, token=token)
    assert ok.status_code == 302
    assert ok.headers["location"] == "/"
    assert api_client.get("/").status_code == 200

    # Logout требует CSRF, затем очищает сессию.
    bad_logout = api_client.post("/logout", follow_redirects=False)
    assert bad_logout.status_code == 403
    logout = _post(api_client, "/logout", {}, token=token)
    assert logout.status_code == 302
    assert logout.headers["location"] == "/login"
    after = api_client.get("/", follow_redirects=False)
    assert after.status_code == 302
    assert after.headers["location"] == "/login"
    # GET /logout также очищает сессию.
    assert api_client.get("/logout", follow_redirects=False).status_code == 302


def test_roles_and_anonymous_redirects(api_client, seeded_db: Session, login) -> None:
    for url in ("/", "/tracker/review", "/cases", "/admin/companies", "/admin/settings"):
        response = api_client.get(url, follow_redirects=False)
        assert response.status_code == 302, url
        assert response.headers["location"] == "/login"

    login("tracker", "tracker")
    assert api_client.get("/").status_code == 200
    assert api_client.get("/tracker/review").status_code == 200
    assert api_client.get("/cases").status_code == 200
    assert api_client.get("/admin/companies").status_code == 403
    assert api_client.get("/admin/settings").status_code == 403
    assert api_client.get("/admin/routing-rules").status_code == 403

    login("manager", "manager")
    assert api_client.get("/").status_code == 200
    assert api_client.get("/tracker/review").status_code == 200
    assert api_client.get("/cases").status_code == 200
    assert api_client.get("/admin/companies").status_code == 403
    assert api_client.get("/admin/users").status_code == 403

    login("admin", "admin")
    for url in (
        "/",
        "/tracker/review",
        "/cases",
        "/admin/companies",
        "/admin/chats",
        "/admin/departments",
        "/admin/employees",
        "/admin/categories",
        "/admin/routing-rules",
        "/admin/templates",
        "/admin/settings",
        "/admin/users",
    ):
        assert api_client.get(url).status_code == 200, url


def test_csrf_required_for_admin_forms(api_client, seeded_db: Session, login) -> None:
    token = login("admin", "admin")
    data = {
        "name": "ООО Без CSRF",
        "slug": "no-csrf",
        "is_active": "1",
        "automation_enabled": "1",
        "settings": "{}",
    }
    assert _post(api_client, "/admin/companies", data).status_code == 403
    assert _post(api_client, "/admin/companies", data, token="wrong-token").status_code == 403
    assert seeded_db.scalar(select(Company).where(Company.slug == "no-csrf")) is None
    created = _post(api_client, "/admin/companies", data, token=token)
    assert created.status_code == 302
    assert seeded_db.scalar(select(Company).where(Company.slug == "no-csrf")) is not None

    # Формы трекера тоже проверяют CSRF.
    review_post = api_client.post(
        "/tracker/review/00000000-0000-0000-0000-000000000000/resolve",
        data={"decision": "confirm"},
        follow_redirects=False,
    )
    assert review_post.status_code == 403


def test_admin_company_chat_category_rule_template_settings_crud(
    api_client, seeded_db: Session, login
) -> None:
    token = login("admin", "admin")
    dept = seeded_db.scalar(select(Department).where(Department.name == "Реализация"))
    emp101 = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 101))
    emp102 = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 102))
    assert dept is not None and emp101 is not None and emp102 is not None

    # ===== Компании =====
    company_data = {
        "name": "ООО Тест",
        "slug": "test-co",
        "is_active": "1",
        "automation_enabled": "1",
        "settings": json.dumps(
            {"bitrix_crm_company_id": "2", "grouping_window_seconds": 30},
            ensure_ascii=False,
        ),
    }
    response = _post(api_client, "/admin/companies", company_data, token=token)
    assert response.status_code == 302
    company = seeded_db.scalar(select(Company).where(Company.slug == "test-co"))
    assert company is not None
    assert company.name == "ООО Тест"
    assert company.automation_enabled is True
    assert company.settings == {"bitrix_crm_company_id": "2", "grouping_window_seconds": 30}

    # Ошибка валидации JSON сохраняет введённые значения и показывает ошибку.
    bad_company = _post(
        api_client,
        f"/admin/companies/{company.id}",
        {**company_data, "name": "ООО Тест Введённое", "settings": "{bad json"},
        token=token,
    )
    assert bad_company.status_code == 400
    assert "ООО Тест Введённое" in bad_company.text
    assert "Некорректный JSON" in bad_company.text
    seeded_db.refresh(company)
    assert company.name == "ООО Тест"

    updated = _post(
        api_client,
        f"/admin/companies/{company.id}",
        {
            "name": "ООО Тест Обновлено",
            "slug": "test-co",
            "automation_enabled": "1",
            "settings": '{"x": 1}',
        },
        token=token,
    )
    assert updated.status_code == 302
    seeded_db.refresh(company)
    assert company.name == "ООО Тест Обновлено"
    assert company.is_active is False
    assert company.automation_enabled is True
    assert company.settings == {"x": 1}

    # ===== Чаты =====
    chat_data = {
        "company_id": str(company.id),
        "channel": "telegram",
        "external_chat_id": "tg-test-new",
        "title": "Тестовый чат",
        "is_active": "1",
        "automation_enabled": "1",
    }
    response = _post(api_client, "/admin/chats", chat_data, token=token)
    assert response.status_code == 302
    chat = seeded_db.scalar(select(Chat).where(Chat.external_chat_id == "tg-test-new"))
    assert chat is not None
    assert chat.company_id == company.id
    assert chat.automation_enabled is True

    # Дубликат чата отклоняется.
    duplicate = _post(api_client, "/admin/chats", chat_data, token=token)
    assert duplicate.status_code == 400
    assert "уже существует" in duplicate.text

    response = _post(
        api_client,
        f"/admin/chats/{chat.id}",
        {
            "company_id": str(company.id),
            "channel": "telegram",
            "external_chat_id": "tg-test-new",
            "title": "Новый заголовок",
            "is_active": "1",
        },
        token=token,
    )
    assert response.status_code == 302
    seeded_db.refresh(chat)
    assert chat.title == "Новый заголовок"
    assert chat.automation_enabled is False

    # Компания с чатом при удалении деактивируется, а не удаляется.
    delete_company = _post(api_client, f"/admin/companies/{company.id}/delete", {}, token=token)
    assert delete_company.status_code == 302
    seeded_db.refresh(company)
    assert company.is_active is False

    # ===== Категории и подкатегории =====
    category_data = {
        "code": "test_cat",
        "name": "Тестовая категория",
        "department_id": str(dept.id),
        "is_active": "1",
        "automation_enabled": "1",
        "sort_order": "5",
    }
    response = _post(api_client, "/admin/categories", category_data, token=token)
    assert response.status_code == 302
    category = seeded_db.scalar(select(Category).where(Category.code == "test_cat"))
    assert category is not None
    assert category.automation_enabled is True
    assert category.sort_order == 5

    bad_category = _post(
        api_client,
        "/admin/categories",
        {**category_data, "code": "bad_sort", "sort_order": "x"},
        token=token,
    )
    assert bad_category.status_code == 400
    assert 'value="bad_sort"' in bad_category.text

    response = _post(
        api_client,
        f"/admin/categories/{category.id}/subcategories",
        {"code": "sub1", "name": "Подкатегория 1", "is_active": "1"},
        token=token,
    )
    assert response.status_code == 302
    subcategory = seeded_db.scalar(
        select(Subcategory).where(
            Subcategory.category_id == category.id, Subcategory.code == "sub1"
        )
    )
    assert subcategory is not None
    assert subcategory.name == "Подкатегория 1"

    response = _post(
        api_client,
        f"/admin/subcategories/{subcategory.id}",
        {"code": "sub1", "name": "Подкатегория обновлена", "is_active": "1"},
        token=token,
    )
    assert response.status_code == 302
    seeded_db.refresh(subcategory)
    assert subcategory.name == "Подкатегория обновлена"

    # Страница категории показывает подкатегории.
    edit_page = api_client.get(f"/admin/categories/{category.id}/edit")
    assert edit_page.status_code == 200
    assert "Подкатегория обновлена" in edit_page.text

    # ===== Правила маршрутизации =====
    rule_data = {
        "company_id": "",
        "category_id": str(category.id),
        "subcategory_id": str(subcategory.id),
        "department_id": str(dept.id),
        "primary_employee_id": str(emp101.id),
        "backup_employee_id": str(emp102.id),
        "sla_minutes": "30",
        "priority": "high",
        "required_data": "amount, counterparty\nbasis",
        "is_active": "1",
    }
    response = _post(api_client, "/admin/routing-rules", rule_data, token=token)
    assert response.status_code == 302
    rule = seeded_db.scalar(select(RoutingRule).where(RoutingRule.category_id == category.id))
    assert rule is not None
    assert rule.company_id is None
    assert rule.sla_minutes == 30
    assert rule.priority.value == "high"
    assert rule.required_data == ["amount", "counterparty", "basis"]
    assert rule.primary_employee_id == emp101.id

    duplicate_rule = _post(api_client, "/admin/routing-rules", rule_data, token=token)
    assert duplicate_rule.status_code == 400
    assert "уже существует" in duplicate_rule.text

    edo = seeded_db.scalar(select(Category).where(Category.code == "edo"))
    assert edo is not None
    invalid_sla = _post(
        api_client,
        "/admin/routing-rules",
        {
            **rule_data,
            "category_id": str(edo.id),
            "subcategory_id": "",
            "sla_minutes": "0",
        },
        token=token,
    )
    assert invalid_sla.status_code == 400
    assert "SLA" in invalid_sla.text

    response = _post(
        api_client,
        f"/admin/routing-rules/{rule.id}",
        {
            **rule_data,
            "company_id": str(company.id),
            "sla_minutes": "45",
            "priority": "low",
            "required_data": "amount",
        },
        token=token,
    )
    assert response.status_code == 302
    seeded_db.refresh(rule)
    assert rule.company_id == company.id
    assert rule.sla_minutes == 45
    assert rule.priority.value == "low"
    assert rule.required_data == ["amount"]

    # ===== Шаблоны =====
    template_data = {
        "code": "test_tpl",
        "name": "Тестовый шаблон",
        "channel": "telegram",
        "body": "Привет, {{ name }}!",
        "is_active": "1",
    }
    response = _post(api_client, "/admin/templates", template_data, token=token)
    assert response.status_code == 302
    template = seeded_db.scalar(select(MessageTemplate).where(MessageTemplate.code == "test_tpl"))
    assert template is not None
    assert template.channel.value == "telegram"
    assert template.is_active is True

    response = _post(
        api_client,
        f"/admin/templates/{template.id}",
        {
            "code": "test_tpl",
            "name": "Обновлённый шаблон",
            "channel": "",
            "body": "Новый текст",
        },
        token=token,
    )
    assert response.status_code == 302
    seeded_db.refresh(template)
    assert template.name == "Обновлённый шаблон"
    assert template.channel is None
    assert template.body == "Новый текст"
    assert template.is_active is False

    # ===== Настройки =====
    settings_page = api_client.get("/admin/settings")
    assert settings_page.status_code == 200
    assert "Порог auto" in settings_page.text

    auto_less_manual = _post(
        api_client,
        "/admin/settings",
        {
            "confidence_auto_threshold": "0.5",
            "confidence_manual_threshold": "0.7",
            "default_automation_mode": "auto",
            "grouping_window_seconds": "10",
            "automation_enabled": "1",
            "classifier_version": "v2",
        },
        token=token,
    )
    assert auto_less_manual.status_code == 400
    assert "не меньше" in auto_less_manual.text
    assert seeded_db.get(SystemSetting, "default_automation_mode").value == "test"

    for bad_values in (
        {"confidence_auto_threshold": "1.5"},
        {"confidence_manual_threshold": "-0.1"},
        {"default_automation_mode": "invalid"},
        {"grouping_window_seconds": "-1"},
    ):
        base = {
            "confidence_auto_threshold": "0.85",
            "confidence_manual_threshold": "0.6",
            "default_automation_mode": "auto",
            "grouping_window_seconds": "5",
            "automation_enabled": "1",
            "classifier_version": "v2",
        }
        base.update(bad_values)
        assert _post(api_client, "/admin/settings", base, token=token).status_code == 400

    response = _post(
        api_client,
        "/admin/settings",
        {
            "confidence_auto_threshold": "0.85",
            "confidence_manual_threshold": "0.60",
            "default_automation_mode": "auto",
            "grouping_window_seconds": "5",
            "automation_enabled": "1",
            "classifier_version": "v2",
        },
        token=token,
    )
    assert response.status_code == 302
    assert seeded_db.get(SystemSetting, "confidence_auto_threshold").value == 0.85
    assert seeded_db.get(SystemSetting, "confidence_manual_threshold").value == 0.6
    assert seeded_db.get(SystemSetting, "default_automation_mode").value == "auto"
    assert seeded_db.get(SystemSetting, "grouping_window_seconds").value == 5
    assert seeded_db.get(SystemSetting, "automation_enabled").value is True
    assert seeded_db.get(SystemSetting, "classifier_version").value == "v2"

    response = _post(
        api_client,
        "/admin/settings",
        {
            "confidence_auto_threshold": "0.85",
            "confidence_manual_threshold": "0.60",
            "default_automation_mode": "manual",
            "grouping_window_seconds": "0",
            "classifier_version": "v2",
        },
        token=token,
    )
    assert response.status_code == 302
    assert seeded_db.get(SystemSetting, "automation_enabled").value is False
    assert seeded_db.get(SystemSetting, "default_automation_mode").value == "manual"
    assert seeded_db.get(SystemSetting, "grouping_window_seconds").value == 0


def test_admin_departments_and_employees_crud(api_client, seeded_db: Session, login) -> None:
    token = login("admin", "admin")
    emp101 = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 101))
    emp103 = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 103))
    assert emp101 is not None and emp103 is not None

    response = _post(
        api_client,
        "/admin/departments",
        {"name": "Тестовый отдел", "head_employee_id": ""},
        token=token,
    )
    assert response.status_code == 302
    department = seeded_db.scalar(select(Department).where(Department.name == "Тестовый отдел"))
    assert department is not None

    response = _post(
        api_client,
        f"/admin/departments/{department.id}",
        {"name": "Тестовый отдел 2", "head_employee_id": str(emp103.id)},
        token=token,
    )
    assert response.status_code == 302
    seeded_db.refresh(department)
    assert department.name == "Тестовый отдел 2"
    assert department.head_employee_id == emp103.id

    employee_data = {
        "bitrix_user_id": "777",
        "full_name": "Новый Сотрудник",
        "email": "new@example.com",
        "role": "specialist",
        "department_id": str(department.id),
        "is_active": "1",
        "is_available": "1",
        "substitute_employee_id": str(emp101.id),
        "timezone": "Europe/Moscow",
    }
    response = _post(api_client, "/admin/employees", employee_data, token=token)
    assert response.status_code == 302
    employee = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 777))
    assert employee is not None
    assert employee.full_name == "Новый Сотрудник"
    assert employee.department_id == department.id
    assert employee.substitute_employee_id == emp101.id

    duplicate_bitrix = _post(
        api_client, "/admin/employees", {**employee_data, "bitrix_user_id": "101"}, token=token
    )
    assert duplicate_bitrix.status_code == 400
    assert "уже существует" in duplicate_bitrix.text

    response = _post(
        api_client,
        f"/admin/employees/{employee.id}",
        {
            "bitrix_user_id": "777",
            "full_name": "Новый Сотрудник Обновлён",
            "email": "",
            "role": "specialist",
            "department_id": str(department.id),
            "is_active": "1",
            "substitute_employee_id": "",
            "timezone": "Asia/Yekaterinburg",
        },
        token=token,
    )
    assert response.status_code == 302
    seeded_db.refresh(employee)
    assert employee.full_name == "Новый Сотрудник Обновлён"
    assert employee.is_available is False
    assert employee.substitute_employee_id is None
    assert employee.timezone == "Asia/Yekaterinburg"

    # Неиспользуемый сотрудник удаляется; затем удаляется пустой отдел.
    deleted = _post(api_client, f"/admin/employees/{employee.id}/delete", {}, token=token)
    assert deleted.status_code == 302
    assert seeded_db.get(Employee, employee.id) is None
    deleted_dept = _post(api_client, f"/admin/departments/{department.id}/delete", {}, token=token)
    assert deleted_dept.status_code == 302
    assert seeded_db.get(Department, department.id) is None


def test_admin_users_create_edit_password(api_client, seeded_db: Session, login, get_csrf) -> None:
    token = login("admin", "admin")
    users_page = api_client.get("/admin/users")
    assert users_page.status_code == 200
    assert "pbkdf2_sha256$" not in users_page.text
    employee = seeded_db.scalar(select(Employee).where(Employee.bitrix_user_id == 901))
    assert employee is not None

    response = _post(
        api_client,
        "/admin/users",
        {
            "username": "newuser",
            "password": "pass123",
            "role": "tracker",
            "employee_id": str(employee.id),
            "is_active": "1",
        },
        token=token,
    )
    assert response.status_code == 302
    new_user = seeded_db.scalar(select(AppUser).where(AppUser.username == "newuser"))
    assert new_user is not None
    assert new_user.role == "tracker"
    assert new_user.employee_id == employee.id
    assert new_user.password_hash != "pass123"
    assert verify_password("pass123", new_user.password_hash)

    duplicate = _post(
        api_client,
        "/admin/users",
        {
            "username": "newuser",
            "password": "pass12345",
            "role": "tracker",
            "employee_id": "",
            "is_active": "1",
        },
        token=token,
    )
    assert duplicate.status_code == 400
    assert "уже существует" in duplicate.text
    assert "pass12345" not in duplicate.text

    edit_page = api_client.get(f"/admin/users/{new_user.id}/edit")
    assert edit_page.status_code == 200
    assert "pbkdf2_sha256$" not in edit_page.text

    response = _post(
        api_client,
        f"/admin/users/{new_user.id}",
        {
            "username": "newuser",
            "password": "newpass456",
            "role": "manager",
            "employee_id": "",
            "is_active": "1",
        },
        token=token,
    )
    assert response.status_code == 302
    seeded_db.refresh(new_user)
    assert new_user.role == "manager"
    assert new_user.employee_id is None
    assert verify_password("newpass456", new_user.password_hash)
    assert not verify_password("pass123", new_user.password_hash)

    # Деактивация пользователя запрещает вход.
    response = _post(
        api_client,
        f"/admin/users/{new_user.id}",
        {"username": "newuser", "password": "", "role": "manager", "employee_id": ""},
        token=token,
    )
    assert response.status_code == 302
    seeded_db.refresh(new_user)
    assert new_user.is_active is False
    csrf, _page = get_csrf("/")
    failed = api_client.post(
        "/login",
        data={"username": "newuser", "password": "newpass456", "_csrf": csrf},
        follow_redirects=False,
    )
    assert failed.status_code == 401
