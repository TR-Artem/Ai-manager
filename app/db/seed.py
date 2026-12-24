"""Идемпотентный seed справочников и демо-данных.

Запуск: `python -m app.db.seed`. Повторный запуск не создаёт дублей: записи
ищутся по естественным ключам, при наличии — обновляются, при отсутствии —
создаются. Список естественных ключей зафиксирован в `docs/assumptions.md`.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.db.session import SessionLocal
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
from app.models.enums import Channel, Urgency

logger = logging.getLogger("app.seed")

DEPARTMENTS = [
    "Реализация",
    "Бухгалтерия",
    "Налоги",
    "Казначейство",
    "ЭДО",
    "Маркетплейсы",
    "Кадры",
    "Консультации",
    "Прочее",
]

# (code, name, department_name, [(sub_code, sub_name), ...])
CATEGORIES = [
    (
        "realizaciya",
        "Реализация",
        "Реализация",
        [
            ("schet", "Счет"),
            ("upd", "УПД"),
            ("akt", "Акт"),
            ("korrektirovochny_dokument", "Корректировочный документ"),
        ],
    ),
    (
        "akty_sverki",
        "Акты сверки",
        "Бухгалтерия",
        [
            ("podgotovka", "Подготовка"),
            ("zapros", "Запрос"),
            ("otpravka", "Отправка"),
            ("korrektirovka", "Корректировка"),
        ],
    ),
    (
        "kaznacheystvo",
        "Казначейство",
        "Казначейство",
        [
            ("platezh", "Платеж"),
            ("nalogovyy_platezh", "Налоговый платеж"),
            ("vypiska", "Выписка"),
            ("proverka_oplaty", "Проверка оплаты"),
        ],
    ),
    (
        "edo",
        "ЭДО",
        "ЭДО",
        [
            ("otpravka", "Отправка"),
            ("poluchenie", "Получение"),
            ("podpisanie", "Подписание"),
            ("oshibka_dokumentooborota", "Ошибка документооборота"),
        ],
    ),
    (
        "buhgalteriya",
        "Бухгалтерия",
        "Бухгалтерия",
        [
            ("pervichnye_dokumenty", "Первичные документы"),
            ("provodki", "Проводки"),
            ("zakrytie_perioda", "Закрытие периода"),
        ],
    ),
    (
        "nalogi",
        "Налоги",
        "Налоги",
        [
            ("raschet", "Расчет"),
            ("deklaraciya", "Декларация"),
            ("trebovanie", "Требование"),
            ("konsultaciya", "Консультация"),
        ],
    ),
    (
        "zarplata",
        "Зарплата",
        "Кадры",
        [
            ("nachislenie", "Начисление"),
            ("raschet", "Расчет"),
            ("spravki", "Справки"),
            ("kadrovye_dokumenty", "Кадровые документы"),
        ],
    ),
    (
        "marketpleysy",
        "Маркетплейсы",
        "Маркетплейсы",
        [
            ("wb", "WB"),
            ("ozon", "Ozon"),
            ("yandeks_market", "Яндекс Маркет"),
            ("otchety_i_sverki", "Отчеты и сверки"),
        ],
    ),
    (
        "konsultacii",
        "Консультации",
        "Консультации",
        [
            ("buhgalterskie", "Бухгалтерские"),
            ("nalogovye", "Налоговые"),
            ("kadrovye", "Кадровые"),
            ("operacionnye", "Операционные"),
        ],
    ),
    (
        "prochee",
        "Прочее",
        "Прочее",
        [
            ("nestandartnye_obrashcheniya", "Нестандартные обращения"),
            ("voprosy_rukovodstvu", "Вопросы руководству"),
        ],
    ),
]

# (full_name, role, bitrix_user_id, department_name, email)
EMPLOYEES = [
    ("Администратор", "admin", 900, None, None),
    ("Трекер", "tracker", 901, None, None),
    ("Специалист по реализации", "specialist", 101, "Реализация", None),
    ("Резервный специалист по реализации", "specialist", 102, "Реализация", None),
    ("Главный бухгалтер", "manager", 103, "Бухгалтерия", None),
]

DEMO_COMPANY_SLUG = "romashka"
DEMO_COMPANY_NAME = "ООО Ромашка"

DEMO_CHATS = [
    (Channel.telegram, "tg-demo-001"),
    (Channel.max, "max-demo-001"),
]

TEMPLATES = [
    (
        "clarification_generic",
        "Запрос уточнения",
        (
            "Здравствуйте! Чтобы корректно обработать обращение, уточните, "
            "пожалуйста: {{ missing_data }}."
        ),
    ),
    (
        "confirmation_task_registered",
        "Подтверждение регистрации задачи",
        "Здравствуйте! Ваше обращение зарегистрировано и передано в работу.",
    ),
    (
        "confirmation_consultation_registered",
        "Подтверждение регистрации консультации",
        "Здравствуйте! Ваше обращение принято и передано профильному специалисту.",
    ),
    (
        "clarification_status_reply",
        "Ответ о статусе обращения",
        "Здравствуйте! Статус обращения: {{ status_label }}.",
    ),
]

# (username, role, bitrix_user_id, env-password-attr)
SEED_USERS = [
    ("admin", "admin", 900, "SEED_ADMIN_PASSWORD"),
    ("tracker", "tracker", 901, "SEED_TRACKER_PASSWORD"),
    ("manager", "manager", 103, "SEED_MANAGER_PASSWORD"),
]

DEFAULT_WORKING_HOURS = {
    "timezone": "Europe/Moscow",
    "workdays": [1, 2, 3, 4, 5],
    "start": "09:00",
    "end": "18:00",
    "holidays": [],
}

SETTINGS = [
    ("confidence_auto_threshold", 0.90, "Порог confidence для автоматической обработки"),
    ("confidence_manual_threshold", 0.70, "Порог confidence для ручной проверки"),
    ("default_automation_mode", "test", "Режим автоматизации по умолчанию"),
    ("grouping_window_seconds", 45, "Окно группировки сообщений, сек"),
    ("automation_enabled", True, "Включена ли автоматизация"),
    ("classifier_version", "v1", "Версия классификатора"),
    (
        "working_hours",
        DEFAULT_WORKING_HOURS,
        "Рабочие часы и календарь для расчёта SLA",
    ),
    (
        "sla_not_started_reminder_minutes",
        30,
        "Через сколько минут после передачи задачи напомнить о неначатых работах",
    ),
    (
        "sla_approaching_percent",
        80,
        "Порог приближения SLA в процентах от срока",
    ),
]


def _seed_departments(db: Session) -> None:
    for name in DEPARTMENTS:
        dep = db.scalar(select(Department).where(Department.name == name))
        if dep is None:
            db.add(Department(name=name))


def _seed_employees(db: Session) -> None:
    deps = {d.name: d for d in db.scalars(select(Department)).all()}
    for full_name, role, bitrix_user_id, dep_name, email in EMPLOYEES:
        emp = db.scalar(select(Employee).where(Employee.bitrix_user_id == bitrix_user_id))
        dep = deps.get(dep_name) if dep_name else None
        if emp is None:
            db.add(
                Employee(
                    full_name=full_name,
                    role=role,
                    bitrix_user_id=bitrix_user_id,
                    department_id=dep.id if dep else None,
                    email=email,
                )
            )
        else:
            emp.full_name = full_name
            emp.role = role
            emp.department_id = dep.id if dep else None
            emp.is_active = True
            emp.is_available = True


def _seed_categories(db: Session) -> None:
    deps = {d.name: d for d in db.scalars(select(Department)).all()}
    for sort_order, (code, name, dep_name, subs) in enumerate(CATEGORIES):
        cat = db.scalar(select(Category).where(Category.code == code))
        if cat is None:
            cat = Category(
                code=code,
                name=name,
                department_id=deps[dep_name].id,
                sort_order=sort_order,
            )
            db.add(cat)
        else:
            cat.name = name
            cat.department_id = deps[dep_name].id
            cat.sort_order = sort_order
            cat.is_active = True
        db.flush()
        for sub_code, sub_name in subs:
            sub = db.scalar(
                select(Subcategory).where(
                    Subcategory.category_id == cat.id,
                    Subcategory.code == sub_code,
                )
            )
            if sub is None:
                db.add(Subcategory(category_id=cat.id, code=sub_code, name=sub_name))
            else:
                sub.name = sub_name
                sub.is_active = True


def _seed_company_and_chats(db: Session) -> None:
    company = db.scalar(select(Company).where(Company.slug == DEMO_COMPANY_SLUG))
    if company is None:
        company = Company(
            name=DEMO_COMPANY_NAME,
            slug=DEMO_COMPANY_SLUG,
            is_active=True,
            settings={},
        )
        db.add(company)
        db.flush()
    else:
        company.name = DEMO_COMPANY_NAME
        company.is_active = True
    company_settings = dict(company.settings or {})
    if not company_settings.get("bitrix_crm_company_id"):
        company_settings["bitrix_crm_company_id"] = "1"
    company.settings = company_settings

    for channel, external_chat_id in DEMO_CHATS:
        chat = db.scalar(
            select(Chat).where(
                Chat.channel == channel,
                Chat.external_chat_id == external_chat_id,
            )
        )
        if chat is None:
            db.add(
                Chat(
                    company_id=company.id,
                    channel=channel,
                    external_chat_id=external_chat_id,
                    is_active=True,
                )
            )
        else:
            chat.company_id = company.id
            chat.is_active = True


def _seed_routing_rule(db: Session) -> None:
    company = db.scalar(select(Company).where(Company.slug == DEMO_COMPANY_SLUG))
    category = db.scalar(select(Category).where(Category.code == "realizaciya"))
    subcategory = db.scalar(
        select(Subcategory)
        .join(Category, Subcategory.category_id == Category.id)
        .where(Category.code == "realizaciya", Subcategory.code == "schet")
    )
    department = db.scalar(select(Department).where(Department.name == "Реализация"))
    primary = db.scalar(select(Employee).where(Employee.bitrix_user_id == 101))
    backup = db.scalar(select(Employee).where(Employee.bitrix_user_id == 102))

    rule = db.scalar(
        select(RoutingRule).where(
            RoutingRule.company_id == company.id,
            RoutingRule.category_id == category.id,
            RoutingRule.subcategory_id == subcategory.id,
        )
    )
    data = {
        "company_id": company.id,
        "category_id": category.id,
        "subcategory_id": subcategory.id,
        "department_id": department.id,
        "primary_employee_id": primary.id,
        "backup_employee_id": backup.id,
        "sla_minutes": 120,
        "priority": Urgency.normal,
        "required_data": ["amount", "counterparty", "basis"],
        "is_active": True,
    }
    if rule is None:
        db.add(RoutingRule(**data))
    else:
        for field, value in data.items():
            setattr(rule, field, value)


def _seed_templates(db: Session) -> None:
    for code, name, body in TEMPLATES:
        tpl = db.scalar(select(MessageTemplate).where(MessageTemplate.code == code))
        if tpl is None:
            db.add(MessageTemplate(code=code, name=name, body=body))
        else:
            tpl.name = name
            tpl.body = body
            tpl.is_active = True


def _seed_app_users(db: Session) -> None:
    for username, role, bitrix_user_id, password_attr in SEED_USERS:
        user = db.scalar(select(AppUser).where(AppUser.username == username))
        employee = db.scalar(select(Employee).where(Employee.bitrix_user_id == bitrix_user_id))
        password = getattr(settings, password_attr)
        if user is None:
            db.add(
                AppUser(
                    username=username,
                    password_hash=hash_password(password),
                    role=role,
                    employee_id=employee.id if employee else None,
                    is_active=True,
                )
            )
        else:
            # Пароль существующего пользователя не сбрасываем.
            user.role = role
            user.employee_id = employee.id if employee else user.employee_id
            user.is_active = True


def _seed_settings(db: Session) -> None:
    for key, value, description in SETTINGS:
        item = db.get(SystemSetting, key)
        if item is None:
            db.add(SystemSetting(key=key, value=value, description=description))
        else:
            # Существующие значения настроек не перетираем (админ мог их изменить),
            # обновляем только описание.
            item.description = description


def seed(db: Session) -> None:
    """Заполнить справочники и демо-данные (идемпотентно)."""
    _seed_departments(db)
    db.flush()
    _seed_employees(db)
    db.flush()
    _seed_categories(db)
    db.flush()
    _seed_company_and_chats(db)
    db.flush()
    _seed_routing_rule(db)
    _seed_templates(db)
    _seed_settings(db)
    db.flush()
    _seed_app_users(db)
    db.commit()


def main() -> None:
    if not settings.SEED_ON_START:
        logger.info("Seed отключён (SEED_ON_START=false), пропускаю.")
        return
    logger.info("Запуск seed...")
    with SessionLocal() as db:
        seed(db)
    logger.info("Seed завершён.")


if __name__ == "__main__":
    from app.core.logging import configure_logging

    configure_logging()
    main()
