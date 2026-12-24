"""Имитация пилота: 26 синтетических клиентских сценариев in-process на тестовой БД.

Запуск внутри api-контейнера: ``python -m app.scripts.pilot_simulation``.

Использует тестовую БД (TEST_DATABASE_URL), fake Bitrix24 и fake Wazzup, поэтому
результат воспроизводим и не зависит от живого контура/моков.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker

import app.models  # noqa: F401
import app.services.analytics as analytics_module
import app.services.dispatch as dispatch_module
from app.core.config import settings
from app.db.base import Base
from app.db.seed import seed
from app.models import (
    Case,
    Category,
    Chat,
    Company,
    Department,
    Employee,
    ManualReviewItem,
    Notification,
    OutboxMessage,
    RawEvent,
    RoutingRule,
    Subcategory,
    SystemSetting,
)
from app.models.enums import (
    CaseStatus,
    Channel,
    EventStatus,
    ManualReviewReason,
    OutboxStatus,
    Urgency,
)
from app.services.analytics import AnalyticsFilters, compute_metrics
from app.services.bitrix_client import BitrixPermanentError, BitrixTransientError
from app.services.ingestion import process_raw_event
from app.services.outbox import claim_pending, process_outbox_item


class FakeBitrix:
    """In-memory замена BitrixClient для пилотного прогона."""

    def __init__(self) -> None:
        self.tasks: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.next_task_id = 1000
        self.next_comment_id = 1
        self.fail_next_add_tasks = 0
        self.failed_add_calls = 0

    def add_task(self, fields: dict[str, Any]) -> dict[str, Any]:
        if self.fail_next_add_tasks > 0:
            self.fail_next_add_tasks -= 1
            self.failed_add_calls += 1
            raise BitrixTransientError("Injected Bitrix24 503", status_code=503)
        task_id = self.next_task_id
        self.next_task_id += 1
        task = {
            "id": task_id,
            "title": fields.get("TITLE"),
            "description": fields.get("DESCRIPTION"),
            "responsibleId": int(fields.get("RESPONSIBLE_ID")),
            "createdBy": int(fields.get("CREATED_BY")),
            "deadline": fields.get("DEADLINE"),
            "priority": int(fields.get("PRIORITY", 1)),
            "status": 2,
            "tags": list(fields.get("TAGS") or []),
            "ufCrmTask": list(fields.get("UF_CRM_TASK") or []),
            "ufFields": {
                key: value
                for key, value in fields.items()
                if key.startswith("UF_") and key != "UF_CRM_TASK"
            },
            "createdAt": datetime.now(UTC).isoformat(),
            "updatedAt": datetime.now(UTC).isoformat(),
        }
        self.tasks[task_id] = task
        return task

    def update_task(self, task_id: int | str, fields: dict[str, Any]) -> dict[str, Any]:
        task = self.get_task(task_id)
        for key, value in fields.items():
            if key.startswith("UF_"):
                task["ufFields"][key] = value
        return task

    def get_task(self, task_id: int | str) -> dict[str, Any]:
        task = self.tasks.get(int(task_id))
        if task is None:
            raise BitrixPermanentError("TASK_NOT_FOUND", code="TASK_NOT_FOUND", status_code=404)
        return task

    def list_tasks(
        self,
        filters: dict[str, Any] | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        result = []
        for task in self.tasks.values():
            matches = True
            for key, value in (filters or {}).items():
                if key.startswith("UF_"):
                    matches = matches and str(task["ufFields"].get(key)) == str(value)
            if matches:
                result.append(task)
        return result[offset : offset + limit]

    def add_comment(self, task_id: int | str, author_id: int, message: str) -> int:
        task_id_int = int(task_id)
        self.get_task(task_id_int)
        comment_id = self.next_comment_id
        self.next_comment_id += 1
        self.comments.setdefault(task_id_int, []).append(
            {
                "id": comment_id,
                "taskId": task_id_int,
                "authorId": author_id,
                "postMessage": message,
            }
        )
        return comment_id

    def get_comments(self, task_id: int | str) -> list[dict[str, Any]]:
        self.get_task(task_id)
        return list(self.comments.get(int(task_id), []))


class FakeWazzup:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.counter = 0

    def send_message(
        self,
        channel: Any,
        chat_id: str,
        text: str,
        message_type: str = "text",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if any(item["idempotency_key"] == idempotency_key for item in self.messages):
            return {"message_id": f"wz_{self.counter}", "status": "duplicate"}
        self.counter += 1
        message_id = f"wz_{self.counter}"
        self.messages.append(
            {
                "message_id": message_id,
                "channel": getattr(channel, "value", str(channel)),
                "chat_id": chat_id,
                "text": text,
                "message_type": message_type,
                "idempotency_key": idempotency_key,
            }
        )
        return {"message_id": message_id, "status": "accepted"}


@dataclass
class ExpectedCase:
    message_class: str
    category: str
    subcategory: str
    recommended_action: str
    routing: str
    assignee_bitrix_id: int | None = None


@dataclass
class Scenario:
    id: str
    name: str
    steps: list[list[str]]
    expected_cases: list[ExpectedCase]
    typical: bool = False
    no_assignee: bool = False
    primary_unavailable: bool = False
    bitrix_fail_once: bool = False
    notes: str = ""


SCENARIOS: list[Scenario] = [
    Scenario(
        "S01",
        "Счёт с полными данными",
        [["Выставите счёт на оплату, сумма 50000, контрагент ООО Ромашка, договор 12"]],
        [ExpectedCase("task", "realizaciya", "schet", "create_task", "task", 101)],
        typical=True,
    ),
    Scenario(
        "S02",
        "Счёт без суммы и контрагента (уточнение)",
        [["Выставите счёт на оплату"]],
        [ExpectedCase("task", "realizaciya", "schet", "clarify_client", "awaiting_clarification")],
        typical=True,
    ),
    Scenario(
        "S03",
        "Счёт: запрос и данные двумя сообщениями (группировка)",
        [
            [
                "Выставите счёт на оплату",
                "Сумма 30000, контрагент ООО Ромашка, договор 7",
            ]
        ],
        [ExpectedCase("task", "realizaciya", "schet", "create_task", "task", 101)],
        typical=True,
    ),
    Scenario(
        "S04",
        "Два независимых запроса в одном пакете",
        [
            [
                "Выставите счёт на оплату, сумма 10000, контрагент ООО Ромашка, договор 1",
                "Также нужна банковская выписка за март",
            ]
        ],
        [
            ExpectedCase("task", "realizaciya", "schet", "create_task", "task", 101),
            ExpectedCase("task", "kaznacheystvo", "vypiska", "create_task", "task", 101),
        ],
        typical=True,
    ),
    Scenario(
        "S05",
        "УПД: вопрос о статусе",
        [["Когда будет УПД по последней отгрузке?"]],
        [
            ExpectedCase(
                "clarification",
                "realizaciya",
                "upd",
                "append_to_case",
                "low_confidence",
            )
        ],
        notes="Уверенность stub 0.78 ниже auto-порога 0.90 → ручная проверка.",
    ),
    Scenario(
        "S06",
        "Акт сверки",
        [["Акт сверки, пожалуйста, за первое полугодие"]],
        [ExpectedCase("task", "akty_sverki", "podgotovka", "create_task", "task", 103)],
        typical=True,
    ),
    Scenario(
        "S07",
        "Отправка акта сверки",
        [["Отправьте акт сверки по почте"]],
        [ExpectedCase("task", "akty_sverki", "otpravka", "create_task", "task", 103)],
        typical=True,
    ),
    Scenario(
        "S08",
        "Платёж",
        [["Подготовьте платёж на 15000 рублей"]],
        [ExpectedCase("task", "kaznacheystvo", "platezh", "create_task", "task", 101)],
        typical=True,
    ),
    Scenario(
        "S09",
        "ЭДО: отправка документов",
        [["Отправьте документы по ЭДО"]],
        [ExpectedCase("task", "edo", "otpravka", "create_task", "task", 101)],
        typical=True,
    ),
    Scenario(
        "S10",
        "ЭДО: подписание документа",
        [["Пожалуйста, подпишите документ в ЭДО"]],
        [ExpectedCase("task", "edo", "podpisanie", "create_task", "task", 101)],
        typical=True,
    ),
    Scenario(
        "S11",
        "Консультация по налогам",
        [["Какой налог платить при УСН?"]],
        [
            ExpectedCase(
                "consultation",
                "konsultacii",
                "nalogovye",
                "create_task",
                "low_confidence",
            )
        ],
        typical=True,
        notes="Уверенность stub 0.82 ниже auto-порога 0.90 → ручная проверка.",
    ),
    Scenario(
        "S12",
        "Налоговое требование",
        [["Пришло налоговое требование из ИФНС"]],
        [ExpectedCase("task", "nalogi", "trebovanie", "create_task", "task", 101)],
        typical=True,
    ),
    Scenario(
        "S13",
        "Банковская выписка",
        [["Нужна банковская выписка за март"]],
        [ExpectedCase("task", "kaznacheystvo", "vypiska", "create_task", "task", 101)],
        typical=True,
    ),
    Scenario(
        "S14",
        "Закрывающий акт",
        [["Нужен закрывающий акт"]],
        [ExpectedCase("task", "realizaciya", "akt", "create_task", "task", 101)],
        typical=True,
    ),
    Scenario(
        "S15",
        "Информационное сообщение",
        [["Спасибо, всё получили"]],
        [
            ExpectedCase(
                "informational",
                "prochee",
                "nestandartnye_obrashcheniya",
                "no_action",
                "closed_no_action",
            )
        ],
    ),
    Scenario(
        "S16",
        "Приветствие",
        [["Здравствуйте!"]],
        [
            ExpectedCase(
                "informational",
                "prochee",
                "nestandartnye_obrashcheniya",
                "no_action",
                "closed_no_action",
            )
        ],
    ),
    Scenario(
        "S17",
        "Претензия по срокам",
        [["Претензия: почему не выполнена работа?"]],
        [
            ExpectedCase(
                "claim",
                "prochee",
                "nestandartnye_obrashcheniya",
                "escalate_human",
                "claim_high_risk",
            )
        ],
    ),
    Scenario(
        "S18",
        "Жалоба на оплату",
        [["Почему не выполнена оплата? Это жалоба"]],
        [
            ExpectedCase(
                "claim",
                "prochee",
                "nestandartnye_obrashcheniya",
                "escalate_human",
                "claim_high_risk",
            )
        ],
    ),
    Scenario(
        "S19",
        "Неоднозначная просьба",
        [["Сделайте как в прошлый раз"]],
        [
            ExpectedCase(
                "ambiguous",
                "prochee",
                "nestandartnye_obrashcheniya",
                "escalate_human",
                "low_confidence",
            )
        ],
    ),
    Scenario(
        "S20",
        "Уточнение по обращению",
        [["Уточняю: оплата будет завтра"]],
        [
            ExpectedCase(
                "clarification",
                "prochee",
                "nestandartnye_obrashcheniya",
                "append_to_case",
                "low_confidence",
            )
        ],
    ),
    Scenario(
        "S21",
        "Дополнение к обращению",
        [["Дополнительно сообщаю: договор подписан"]],
        [
            ExpectedCase(
                "addition",
                "prochee",
                "nestandartnye_obrashcheniya",
                "append_to_case",
                "low_confidence",
            )
        ],
    ),
    Scenario(
        "S22",
        "Ответ на уточнение (полные данные)",
        [
            ["Выставите счёт на оплату"],
            ["Сумма 50000, контрагент ООО Ромашка, договор 5"],
        ],
        [ExpectedCase("task", "realizaciya", "schet", "create_task", "task", 101)],
        typical=True,
        notes=(
            "Первый шаг создаёт awaiting_clarification, "
            "второй закрывает уточнение и создаёт задачу."
        ),
    ),
    Scenario(
        "S23",
        "Частичный ответ на уточнение",
        [["Выставите счёт на оплату"], ["Сумма 50000"]],
        [ExpectedCase("task", "realizaciya", "schet", "append_to_case", "awaiting_clarification")],
        notes=(
            "Данных всё ещё не хватает: кейс остаётся awaiting_clarification, "
            "отправляется повторный вопрос."
        ),
    ),
    Scenario(
        "S24",
        "Нет доступного исполнителя",
        [["Выставите счёт на оплату, сумма 5000, контрагент ООО Ромашка, договор 3"]],
        [ExpectedCase("task", "realizaciya", "schet", "create_task", "no_assignee")],
        no_assignee=True,
    ),
    Scenario(
        "S25",
        "Сбой Bitrix24 и ретрай outbox",
        [["Выставите счёт на оплату, сумма 7000, контрагент ООО Ромашка, договор 4"]],
        [ExpectedCase("task", "realizaciya", "schet", "create_task", "task", 101)],
        typical=True,
        bitrix_fail_once=True,
        notes="Первый tasks.task.add → 503, outbox retry → одна задача без дубля.",
    ),
    Scenario(
        "S26",
        "Резервный исполнитель",
        [["Выставите счёт на оплату, сумма 9000, контрагент ООО Ромашка, договор 6"]],
        [ExpectedCase("task", "realizaciya", "schet", "create_task", "task", 102)],
        typical=True,
        primary_unavailable=True,
    ),
]


def _setup_pilot_rules(db: Session) -> None:
    """Настроить правила маршрутизации пилота для существующих категорий seed."""
    company = db.scalar(select(Company).where(Company.slug == "romashka"))
    assert company is not None
    emp_101 = db.scalar(select(Employee).where(Employee.bitrix_user_id == 101))
    emp_102 = db.scalar(select(Employee).where(Employee.bitrix_user_id == 102))
    emp_103 = db.scalar(select(Employee).where(Employee.bitrix_user_id == 103))
    assert emp_101 and emp_102 and emp_103
    departments = {
        department.name: department for department in db.scalars(select(Department)).all()
    }
    categories = {category.code: category for category in db.scalars(select(Category)).all()}
    category_codes = [
        "realizaciya",
        "akty_sverki",
        "kaznacheystvo",
        "edo",
        "konsultacii",
        "nalogi",
        "prochee",
    ]
    for code in category_codes:
        category = categories.get(code)
        if category is None:
            continue
        existing = db.scalar(
            select(RoutingRule).where(
                RoutingRule.company_id == company.id,
                RoutingRule.category_id == category.id,
                RoutingRule.subcategory_id.is_(None),
            )
        )
        if existing is not None:
            continue
        department = departments.get(
            {
                "realizaciya": "Реализация",
                "akty_sverki": "Бухгалтерия",
                "kaznacheystvo": "Казначейство",
                "edo": "ЭДО",
                "konsultacii": "Консультации",
                "nalogi": "Налоги",
                "prochee": "Прочее",
            }[code]
        )
        if department is None:
            continue
        if code == "akty_sverki":
            primary, backup = emp_103, emp_101
        else:
            primary, backup = emp_101, emp_102
        db.add(
            RoutingRule(
                company_id=company.id,
                category_id=category.id,
                subcategory_id=None,
                department_id=department.id,
                primary_employee_id=primary.id,
                backup_employee_id=backup.id,
                sla_minutes=120,
                priority=Urgency.normal,
                required_data=[],
                is_active=True,
            )
        )
    db.commit()


def _drain_outbox(db: Session, max_rounds: int = 12) -> None:
    for _ in range(max_rounds):
        now = datetime.now(UTC)
        db.execute(
            update(OutboxMessage)
            .where(
                OutboxMessage.status == OutboxStatus.pending,
                OutboxMessage.attempts > 0,
                OutboxMessage.next_attempt_at > now,
            )
            .values(next_attempt_at=now - timedelta(seconds=1))
        )
        db.commit()
        ids = claim_pending(db, 200)
        if not ids:
            return
        for outbox_id in ids:
            process_outbox_item(db, outbox_id)


def _send_step(
    db: Session,
    *,
    chat: Chat,
    scenario: Scenario,
    step_index: int,
    texts: list[str],
) -> None:
    for message_index, text in enumerate(texts):
        message_id = f"pilot-{scenario.id}-{step_index}-{message_index}-{uuid.uuid4().hex[:6]}"
        payload = {
            "event_id": f"evt-{message_id}",
            "channel": chat.channel.value,
            "chat_id": chat.external_chat_id,
            "chat_type": "group",
            "message_id": message_id,
            "author": {"id": "pilot-client", "name": "Пилотный клиент"},
            "direction": "inbound",
            "type": "text",
            "text": text,
            "quote": None,
            "attachments": [],
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        raw_event = RawEvent(
            idempotency_key=f"{chat.channel.value}:{chat.external_chat_id}:{message_id}",
            channel=chat.channel,
            external_event_id=payload["event_id"],
            external_chat_id=chat.external_chat_id,
            external_message_id=message_id,
            payload=payload,
            status=EventStatus.received,
        )
        db.add(raw_event)
        db.commit()
        process_raw_event(db, raw_event.id)
        db.commit()


def _actual_routing(db: Session, case: Case, fake_bitrix: FakeBitrix) -> tuple[str, int | None]:
    reviews = list(
        db.scalars(select(ManualReviewItem).where(ManualReviewItem.case_id == case.id)).all()
    )
    reasons = {item.reason for item in reviews}
    if ManualReviewReason.no_assignee in reasons:
        return "no_assignee", None
    if ManualReviewReason.claim_high_risk in reasons:
        return "claim_high_risk", None
    if ManualReviewReason.low_confidence in reasons:
        return "low_confidence", None
    if ManualReviewReason.integration_error in reasons:
        return "integration_error", None
    if ManualReviewReason.unclear_link in reasons:
        return "unclear_link", None
    if case.status == CaseStatus.awaiting_clarification:
        return "awaiting_clarification", None
    if case.status == CaseStatus.closed and case.result_action == "no_action":
        return "closed_no_action", None
    if case.bitrix_task_id is not None:
        task = fake_bitrix.tasks.get(int(case.bitrix_task_id))
        bitrix_user_id = None
        if case.assignee_employee_id is not None:
            employee = db.get(Employee, case.assignee_employee_id)
            bitrix_user_id = employee.bitrix_user_id if employee is not None else None
        if task is None:
            return "task_missing", bitrix_user_id
        return "task", int(task["responsibleId"])
    return case.status.value, None


def _case_class_fields(db: Session, case: Case) -> dict[str, str | None]:
    category = db.get(Category, case.category_id) if case.category_id else None
    subcategory = db.get(Subcategory, case.subcategory_id) if case.subcategory_id else None
    return {
        "message_class": case.message_class.value if case.message_class else None,
        "category": category.code if category else None,
        "subcategory": subcategory.code if subcategory else None,
        "recommended_action": case.recommended_action.value if case.recommended_action else None,
    }


def _match_cases(
    db: Session,
    expected: list[ExpectedCase],
    actual: list[Case],
) -> list[tuple[ExpectedCase, Case | None]]:
    remaining = list(actual)
    matches: list[tuple[ExpectedCase, Case | None]] = []
    for item in expected:
        best_index: int | None = None
        best_score = -1
        for index, case in enumerate(remaining):
            fields = _case_class_fields(db, case)
            category = fields["category"]
            subcategory = fields["subcategory"]
            score = 0
            if category == item.category and subcategory == item.subcategory:
                score = 2
            elif category == item.category:
                score = 1
            if score > best_score:
                best_score = score
                best_index = index
        if best_index is None:
            matches.append((item, None))
        else:
            matches.append((item, remaining.pop(best_index)))
    return matches


def run_pilot() -> dict[str, Any]:
    engine = create_engine(settings.TEST_DATABASE_URL, pool_pre_ping=True)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
    )

    fake_bitrix = FakeBitrix()
    fake_wazzup = FakeWazzup()
    original_dispatch_client = dispatch_module.get_bitrix_client
    original_analytics_client = analytics_module.get_bitrix_client
    from app.services import wazzup_client as wazzup_client_module

    original_send = wazzup_client_module.send_message
    dispatch_module.get_bitrix_client = lambda: fake_bitrix
    analytics_module.get_bitrix_client = lambda: fake_bitrix
    wazzup_client_module.send_message = fake_wazzup.send_message

    started_at = datetime.now(UTC)
    per_scenario: list[dict[str, Any]] = []
    field_correct = {
        "message_class": 0,
        "category": 0,
        "subcategory": 0,
        "recommended_action": 0,
    }
    expected_total = 0
    routing_correct = 0
    typical_auto = 0
    typical_total = 0
    discrepancies: list[dict[str, Any]] = []

    try:
        with session_factory() as db:
            seed(db)
            _setup_pilot_rules(db)
            for key, value in (
                ("default_automation_mode", "auto"),
                ("grouping_window_seconds", 0),
                ("automation_enabled", True),
            ):
                setting = db.get(SystemSetting, key)
                if setting is not None:
                    setting.value = value
            company = db.scalar(select(Company).where(Company.slug == "romashka"))
            assert company is not None
            emp_101 = db.scalar(select(Employee).where(Employee.bitrix_user_id == 101))
            emp_102 = db.scalar(select(Employee).where(Employee.bitrix_user_id == 102))
            assert emp_101 is not None and emp_102 is not None
            db.commit()

            for index, scenario in enumerate(SCENARIOS):
                channel = Channel.telegram if index % 2 == 0 else Channel.max
                chat = Chat(
                    company_id=company.id,
                    channel=channel,
                    external_chat_id=f"pilot-{scenario.id.lower()}-{uuid.uuid4().hex[:6]}",
                    title=f"{scenario.id} {scenario.name}",
                    is_active=True,
                    automation_enabled=True,
                )
                db.add(chat)
                db.commit()

                fake_bitrix.failed_add_calls = 0
                if scenario.bitrix_fail_once:
                    fake_bitrix.fail_next_add_tasks = 1
                saved_availability: list[tuple[Employee, bool]] = []
                if scenario.no_assignee or scenario.primary_unavailable:
                    for employee in (emp_101, emp_102):
                        saved_availability.append((employee, employee.is_available))
                        employee.is_available = False
                    if scenario.primary_unavailable:
                        emp_102.is_available = True
                    db.commit()
                outbound_before = len(fake_wazzup.messages)
                try:
                    for step_index, texts in enumerate(scenario.steps):
                        _send_step(
                            db,
                            chat=chat,
                            scenario=scenario,
                            step_index=step_index,
                            texts=texts,
                        )
                        _drain_outbox(db)
                finally:
                    for employee, available in saved_availability:
                        employee.is_available = available
                    db.commit()

                db.expire_all()
                actual_cases = list(
                    db.scalars(
                        select(Case).where(Case.chat_id == chat.id).order_by(Case.created_at)
                    ).all()
                )
                matched = _match_cases(db, scenario.expected_cases, actual_cases)
                scenario_ok = len(actual_cases) == len(scenario.expected_cases)
                scenario_fields: list[dict[str, Any]] = []
                for expected, case in matched:
                    expected_total += 1
                    if case is None:
                        scenario_ok = False
                        discrepancies.append(
                            {
                                "scenario": scenario.id,
                                "issue": "case_missing",
                                "expected": expected.__dict__,
                            }
                        )
                        continue
                    predicted = _case_class_fields(db, case)
                    expected_values = {
                        "message_class": expected.message_class,
                        "category": expected.category,
                        "subcategory": expected.subcategory,
                        "recommended_action": expected.recommended_action,
                    }
                    for field_name in field_correct:
                        if predicted[field_name] == expected_values[field_name]:
                            field_correct[field_name] += 1
                    routing, assignee_bitrix_id = _actual_routing(db, case, fake_bitrix)
                    routing_ok = routing == expected.routing and (
                        expected.assignee_bitrix_id is None
                        or assignee_bitrix_id == expected.assignee_bitrix_id
                    )
                    if routing_ok:
                        routing_correct += 1
                    else:
                        scenario_ok = False
                    if scenario.typical:
                        typical_total += 1
                        if routing_ok and case.status in (
                            CaseStatus.transferred_to_crm,
                            CaseStatus.in_progress,
                            CaseStatus.done,
                            CaseStatus.closed,
                        ):
                            typical_auto += 1
                    scenario_fields.append(
                        {
                            "case_id": str(case.id),
                            "expected": expected_values,
                            "actual": predicted,
                            "expected_routing": expected.routing,
                            "actual_routing": routing,
                            "expected_assignee_bitrix_id": expected.assignee_bitrix_id,
                            "actual_assignee_bitrix_id": assignee_bitrix_id,
                            "routing_ok": routing_ok,
                            "classification_ok": predicted == expected_values,
                            "status": case.status.value,
                            "result_action": case.result_action,
                        }
                    )
                    if predicted != expected_values or not routing_ok:
                        discrepancies.append(
                            {
                                "scenario": scenario.id,
                                "case_id": str(case.id),
                                "expected": {**expected_values, "routing": expected.routing},
                                "actual": {**predicted, "routing": routing},
                                "actual_status": case.status.value,
                            }
                        )
                if len(actual_cases) != len(scenario.expected_cases):
                    discrepancies.append(
                        {
                            "scenario": scenario.id,
                            "issue": "case_count_mismatch",
                            "expected_count": len(scenario.expected_cases),
                            "actual_count": len(actual_cases),
                        }
                    )
                reviews = list(
                    db.scalars(
                        select(ManualReviewItem)
                        .join(Case, ManualReviewItem.case_id == Case.id)
                        .where(Case.chat_id == chat.id)
                    ).all()
                )
                notifications = list(
                    db.scalars(
                        select(Notification)
                        .join(Case, Notification.case_id == Case.id)
                        .where(Case.chat_id == chat.id)
                    ).all()
                )
                per_scenario.append(
                    {
                        "id": scenario.id,
                        "name": scenario.name,
                        "typical": scenario.typical,
                        "ok": scenario_ok,
                        "cases": scenario_fields,
                        "manual_review_reasons": sorted({item.reason.value for item in reviews}),
                        "notifications": sorted({item.kind for item in notifications}),
                        "outbound_messages": len(fake_wazzup.messages) - outbound_before,
                        "bitrix_failed_add_calls": fake_bitrix.failed_add_calls,
                    }
                )

            # Метрики аналитики по итогам пилота (in-process, тот же DB-сеанс).
            metrics = compute_metrics(db, AnalyticsFilters())
            total_expected = expected_total
            classification_accuracy = {
                field_name: round(correct / total_expected, 4) if total_expected else None
                for field_name, correct in field_correct.items()
            }
            classification_accuracy["all_four"] = (
                round(
                    sum(
                        1
                        for item in per_scenario
                        for case_info in item["cases"]
                        if case_info["classification_ok"]
                    )
                    / total_expected,
                    4,
                )
                if total_expected
                else None
            )
            routing_accuracy = (
                round(routing_correct / total_expected, 4) if total_expected else None
            )
            duplicates_created = metrics["duplicates_created"]["value"]
            # Проверка дублей задач внутри fake Bitrix.
            by_case: dict[str, list[int]] = {}
            for task in fake_bitrix.tasks.values():
                case_id = str(task["ufFields"].get("UF_AI_CASE_ID"))
                by_case.setdefault(case_id, []).append(int(task["id"]))
            duplicate_task_groups = {
                case_id: ids for case_id, ids in by_case.items() if len(ids) > 1
            }
            task_duplicates = sum(len(ids) - 1 for ids in duplicate_task_groups.values())
            retried_scenario = next(item for item in per_scenario if item["id"] == "S25")

            report = {
                "generated_at": datetime.now(UTC).isoformat(),
                "duration_seconds": round((datetime.now(UTC) - started_at).total_seconds(), 3),
                "methodology": {
                    "mode": "in-process на тестовой БД, fake Bitrix24, fake Wazzup, StubLLM",
                    "scenarios_total": len(SCENARIOS),
                    "expected_cases_total": total_expected,
                    "auto_mode_threshold": 0.90,
                    "working_hours_sla": "Europe/Moscow 09:00-18:00, будни",
                    "pilot_rules": (
                        "К seed-правилу realizaciya/schet добавлены правила уровня категории "
                        "для существующих категорий seed (realizaciya, akty_sverki, "
                        "kaznacheystvo, edo, konsultacii, nalogi, prochee) на существующих "
                        "сотрудников/отделы"
                    ),
                },
                "metrics": {
                    "classification_accuracy": classification_accuracy,
                    "routing_accuracy": routing_accuracy,
                    "auto_processed": metrics["auto_processed"],
                    "transferred_to_tracker": metrics["transferred_to_tracker"],
                    "recognized_cases": metrics["recognized_cases"],
                    "inbound_messages": metrics["inbound_messages"],
                    "time_to_task": metrics["time_to_task"],
                    "duplicates_prevented": metrics["duplicates_prevented"],
                    "duplicates_created": duplicates_created,
                    "task_duplicates_in_fake_bitrix": task_duplicates,
                    "integration_errors": metrics["integration_errors"],
                    "typical_scenarios_total": typical_total,
                    "typical_auto_processed": typical_auto,
                    "typical_auto_processed_share": (
                        round(typical_auto / typical_total, 4) if typical_total else None
                    ),
                    "bitrix_retry_failed_add_calls": retried_scenario["bitrix_failed_add_calls"],
                },
                "bitrix_failed_add_calls_total": sum(
                    item["bitrix_failed_add_calls"] for item in per_scenario
                ),
                "outbound_messages_total": len(fake_wazzup.messages),
                "discrepancies": discrepancies,
                "scenarios": per_scenario,
            }
            return report
    finally:
        dispatch_module.get_bitrix_client = original_dispatch_client
        analytics_module.get_bitrix_client = original_analytics_client
        wazzup_client_module.send_message = original_send
        # Очистка тестовой БД, чтобы не влиять на последующие запуски pytest/скриптов.
        with contextlib.suppress(Exception):
            Base.metadata.drop_all(engine)
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Имитация пилота на 26 сценариях")
    parser.add_argument("--json-out", type=str, default=None, help="Файл для сохранения отчёта")
    args = parser.parse_args(argv)
    report = run_pilot()
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if args.json_out:
        from pathlib import Path

        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if not report["discrepancies"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
