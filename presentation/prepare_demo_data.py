"""Подготовка демо-состояния контура для скриншотов и презентации.

Всё делается через реальные интерфейсы приложения (моки, API, БД-справочники,
штатный SLA-прогон). Код приложения и seed не меняются.

Запуск из корня репозитория (контур должен быть поднят):

    python3 presentation/prepare_demo_data.py            # заполнить демо-данные
    python3 presentation/prepare_demo_data.py --reset    # сначала docker compose down -v && up -d --build

Этапы:
  1. Настройки: режим auto, окно группировки 3 сек, автоматизация включена.
  2. Дополнительные компании/чаты (ООО «Вектор», ИП «Громов») и правила
     маршрутизации по категориям: без них `/admin/routing-rules` пуст.
  3. Сообщения через Mock Wazzup (Telegram и MAX), включая уточнение и ответ.
  4. Статусы задач в Mock Bitrix24 (tasks.task.update): 3, 5+prepared, sent=true.
  5. Сдвиг времён SLA в прошлое и штатный прогон run_sla_and_sync.
  6. Возврат настроек в рабочее состояние (окно 45 сек) и сбор реальных выводов
     в presentation/evidence/ для слайдов.

Скрипт идемпотентен только в том смысле, что `--reset` даёт чистое состояние;
повторный запуск без сброса добавит ещё сообщения.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = ROOT / "presentation" / "evidence"
WAZZUP = "http://localhost:8001"
BITRIX = "http://localhost:8002"
BITRIX_TOKEN = "dev-bitrix-token"
API_HEALTH = "http://localhost:8000/health/ready"

WINDOW_DEMO = 3
WINDOW_RESTORE = 45

COMPANIES_SETUP = r'''
from sqlalchemy import select
from app.db.session import SessionLocal
from app.models import Chat, Company, RoutingRule, Category, Department, Employee, SystemSetting, Subcategory
from app.models.enums import Channel, Urgency

db = SessionLocal()

def put_setting(key, value):
    item = db.get(SystemSetting, key)
    item.value = value

put_setting("default_automation_mode", "auto")
put_setting("grouping_window_seconds", __WINDOW__)
put_setting("automation_enabled", True)

def company(slug, name, crm_id):
    c = db.scalar(select(Company).where(Company.slug == slug))
    if c is None:
        c = Company(name=name, slug=slug, is_active=True, automation_enabled=True, settings={})
        db.add(c)
        db.flush()
    c.name = name
    c.settings = {"bitrix_crm_company_id": crm_id}
    return c

def chat(comp, channel, external_id, title):
    ch = db.scalar(select(Chat).where(Chat.channel == Channel(channel), Chat.external_chat_id == external_id))
    if ch is None:
        ch = Chat(company_id=comp.id, channel=Channel(channel), external_chat_id=external_id, is_active=True, automation_enabled=True)
        db.add(ch)
    ch.company_id = comp.id
    ch.title = title
    ch.is_active = True

romashka = db.scalar(select(Company).where(Company.slug == "romashka"))
chat(romashka, "telegram", "tg-demo-001", "Ромашка · расчёты")
chat(romashka, "max", "max-demo-001", "Ромашка · документы")

vektor = company("vektor", "ООО Вектор", "2")
chat(vektor, "telegram", "tg-vektor-001", "Вектор · расчёты")
chat(vektor, "max", "max-vektor-001", "Вектор · налоги")
gromov = company("gromov", "ИП Громов", "3")
chat(gromov, "telegram", "tg-gromov-001", "Громов · бухгалтерия")

emp = {e.bitrix_user_id: e for e in db.scalars(select(Employee)).all()}
cats = {c.code: c for c in db.scalars(select(Category)).all()}

RULES = [
    # (категория, подкатегория или None, основной, заместитель, SLA мин., приоритет)
    ("realizaciya", None, 101, 102, 120, Urgency.normal),
    ("realizaciya", "schet", 101, 102, 120, Urgency.normal),
    ("akty_sverki", None, 103, 102, 120, Urgency.normal),
    ("kaznacheystvo", None, 103, 101, 60, Urgency.high),
    ("edo", None, 101, 102, 120, Urgency.normal),
    ("nalogi", None, 103, 102, 240, Urgency.high),
    ("konsultacii", None, 103, 101, 480, Urgency.normal),
    ("prochee", None, 102, 101, 240, Urgency.normal),
]
for code, sub_code, primary, backup, sla, prio in RULES:
    cat = cats[code]
    sub_id = None
    if sub_code is not None:
        sub_id = db.scalar(
            select(Subcategory.id).where(Subcategory.category_id == cat.id, Subcategory.code == sub_code)
        )
    exists = db.scalar(
        select(RoutingRule).where(
            RoutingRule.company_id.is_(None),
            RoutingRule.category_id == cat.id,
            RoutingRule.subcategory_id.is_(None) if sub_id is None else RoutingRule.subcategory_id == sub_id,
        )
    )
    if exists is not None:
        continue
    db.add(RoutingRule(
        company_id=None,
        category_id=cat.id,
        subcategory_id=sub_id,
        department_id=cat.department_id,
        primary_employee_id=emp[primary].id,
        backup_employee_id=emp[backup].id,
        sla_minutes=sla,
        priority=prio,
        required_data=["amount", "counterparty", "basis"] if sub_code == "schet" else [],
        is_active=True,
    ))
db.commit()
print("setup ok: companies", db.query(Company).count(), "chats", db.query(Chat).count(), "rules", db.query(RoutingRule).count())
db.close()
'''.replace("__WINDOW__", str(WINDOW_DEMO))

# (channel, chat_id, author_name, text, pause_after_sec)
SCENARIO = [
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Выставите счёт на оплату: сумма 250000, контрагент ООО Ромашка, договор 12", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Подготовьте акт сверки с контрагентом за первое полугодие", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Здравствуйте, когда будет УПД по последней отгрузке?", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Спасибо, документы получили, всё принято", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Почему до сих пор не выполнена задача по договору 12? Это уже претензия", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Сделайте как в прошлый раз, пожалуйста", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Выставите счёт на оплату", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Сумма 80000, контрагент ИП Иванов, договор 45, основание — оказание услуг", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Подготовьте платёж на 15000 рублей", 1),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "контрагент ООО Ромашка, срок до пятницы", 8),
    ("telegram", "tg-demo-001", "Ольга Смирнова", "Консультация по налогам: нужно ли восстанавливать НДС с аванса?", 8),
    ("max", "max-demo-001", "Игорь Лебедев", "Нужна выписка по расчётному счёту за март", 8),
    ("max", "max-demo-001", "Игорь Лебедев", "Подскажите, как подписать документ в ЭДО?", 8),
    ("max", "max-demo-001", "Игорь Лебедев", "Спасибо за помощь!", 8),
    ("telegram", "tg-vektor-001", "Марина Орлова", "Просим выставить счёт на 50000 руб. для ООО Вектор на основании договора №7", 8),
    ("telegram", "tg-vektor-001", "Марина Орлова", "Отправьте акт сверки по почте", 8),
    ("max", "max-vektor-001", "Денис Коваль", "Подготовьте налоговый платёж по НДФЛ на 12000 рублей", 8),
    ("telegram", "tg-gromov-001", "Павел Громов", "Счёт на оплату для ИП Громов", 8),
]

TASK_UPDATES = [
    # (company slug, summary fragment, bitrix fields, label)
    ("romashka", "сверк", {"STATUS": 5, "UF_RESULT_ACTION": "prepared"}, "done"),
    ("romashka", "выписк", {"STATUS": 5, "UF_RESULT_ACTION": "prepared", "UF_RESULT_SENT_TO_CLIENT": True}, "closed"),
    ("romashka", "счёт", {"STATUS": 3}, "in_progress"),
    ("vektor", "сверк", {"STATUS": 5}, "result_validation_failed"),
]


def run(cmd: list[str], check: bool = True, input_text: str | None = None) -> str:
    result = subprocess.run(
        cmd, cwd=ROOT, text=True, capture_output=True, input=input_text, check=False
    )
    if check and result.returncode != 0:
        sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit(f"Команда завершилась с ошибкой: {' '.join(cmd)}")
    return result.stdout


def compose(*args: str, check: bool = True) -> str:
    return run(["docker", "compose", *args], check=check)


def psql(sql: str) -> str:
    return run(
        [
            "docker", "compose", "exec", "-T", "db",
            "psql", "-U", "ai_manager", "-d", "ai_manager", "-At", "-F", "|", "-c", sql,
        ]
    ).strip()


def api_python(code: str) -> str:
    return run(["docker", "compose", "exec", "-T", "api", "python", "-c", code]).strip()


def http_json(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return {"http_error": exc.code, "body": exc.read().decode("utf-8", "replace")}


def wait_ready(timeout: int = 180) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(API_HEALTH, timeout=5) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    raise SystemExit("API не готов за отведённое время")


def wait_outbox_idle(timeout: int = 120) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        left = psql(
            "select count(*) from outbox_messages where status in ('pending','processing') "
            "and next_attempt_at <= now() + interval '5 seconds'"
        )
        if left == "0":
            return
        time.sleep(2)
    print("warning: outbox не опустел за отведённое время", file=sys.stderr)


def reset_stack() -> None:
    compose("down", "-v")
    compose("up", "-d", "--build")
    wait_ready()


def send_event(channel: str, chat_id: str, author: str, text: str) -> dict:
    payload = {
        "channel": channel,
        "chat_id": chat_id,
        "chat_type": "group",
        "author": {"id": f"user-{sum(map(ord, author))}", "name": author},
        "direction": "inbound",
        "type": "text",
        "text": text,
    }
    return http_json("POST", f"{WAZZUP}/mock/wazzup/events", payload)


def send_scenario() -> None:
    first_event_id = None
    for channel, chat_id, author, text, pause in SCENARIO:
        response = send_event(channel, chat_id, author, text)
        first_event_id = first_event_id or response.get("event", {}).get("event_id")
        status = response.get("delivery", {}).get("status_code")
        print(f"event {channel}/{chat_id}: delivery={status} text={text[:48]!r}")
        time.sleep(pause)
    wait_outbox_idle()

    redelivery = http_json("POST", f"{WAZZUP}/mock/wazzup/events/{first_event_id}/redeliver")
    unknown = send_event("telegram", "tg-unknown-777", "Неизвестный чат", "Выставите счёт на оплату: сумма 40000")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "webhook_responses.json").write_text(
        json.dumps({"redelivery_same_event": redelivery, "unknown_chat_event": unknown}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("повторная доставка:", redelivery.get("delivery", {}).get("status_code"),
          redelivery.get("delivery", {}).get("response", {}).get("status"))
    print("неизвестный чат:", unknown.get("delivery", {}).get("status_code"))
    wait_outbox_idle()


def apply_task_statuses() -> None:
    tasks = http_json("GET", f"{BITRIX}/mock/bitrix24/tasks")["tasks"]
    rows = psql(
        "select co.slug, c.summary, c.bitrix_task_id from cases c "
        "join companies co on co.id = c.company_id where c.bitrix_task_id is not null order by c.created_at"
    ).splitlines()
    cases = [row.split("|") for row in rows]
    by_id = {int(task["id"]): task for task in tasks}
    claimed: set[int] = set()
    for slug, fragment, fields, label in TASK_UPDATES:
        match = next(
            (
                (int(bid), summary)
                for cslug, summary, bid in cases
                if cslug == slug and fragment in summary.lower() and int(bid) in by_id
                and int(bid) not in claimed
            ),
            None,
        )
        if match is None:
            print(f"warning: не найдена задача для статуса {label}", file=sys.stderr)
            continue
        task_id, summary = match
        claimed.add(task_id)
        body = {"id": task_id, **fields}
        http_json("POST", f"{BITRIX}/rest/tasks.task.update?auth={BITRIX_TOKEN}", body)
        print(f"bitrix task {task_id} → {label} ({summary})")


def shift_sla() -> None:
    rows = psql(
        "select c.bitrix_task_id from cases c join companies co on co.id=c.company_id "
        "where co.slug='romashka' and c.status='transferred_to_crm' and c.bitrix_task_id is not null "
        "order by c.created_at"
    ).splitlines()
    if rows:
        first = rows[0]
        psql(
            "update cases set transferred_at = now() - interval '100 minutes', "
            f"sla_due_at = now() + interval '20 minutes' where bitrix_task_id = {first}"
        )
        print(f"SLA: задача {first} → sla_approaching + reminder_not_started")
    violated = psql(
        "select c.bitrix_task_id from cases c join companies co on co.id=c.company_id "
        "where co.slug='vektor' and c.status='transferred_to_crm' and c.bitrix_task_id is not null "
        "order by c.created_at limit 1"
    )
    if violated:
        psql(
            "update cases set transferred_at = now() - interval '200 minutes', "
            f"sla_due_at = now() - interval '30 minutes' where bitrix_task_id = {violated}"
        )
        print(f"SLA: задача {violated} → sla_violated + manager_escalation")
    out = api_python(
        "from app.db.session import SessionLocal; from app.services.sla import run_sla_and_sync; "
        "db=SessionLocal(); print(run_sla_and_sync(db)); db.close()"
    )
    print("run_sla_and_sync:", out.splitlines()[-1] if out else out)


def restore_settings() -> None:
    api_python(
        "from app.db.session import SessionLocal; from app.models import SystemSetting; "
        "db=SessionLocal(); "
        "db.get(SystemSetting,'default_automation_mode').value='test'; "
        f"db.get(SystemSetting,'grouping_window_seconds').value={WINDOW_RESTORE}; "
        "db.get(SystemSetting,'automation_enabled').value=True; db.commit(); db.close()"
    )


def collect_evidence() -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "bitrix_tasks.json").write_text(
        json.dumps(http_json("GET", f"{BITRIX}/mock/bitrix24/tasks"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (EVIDENCE / "wazzup_messages.json").write_text(
        json.dumps(http_json("GET", f"{WAZZUP}/mock/wazzup/messages?limit=100"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (EVIDENCE / "wazzup_events.json").write_text(
        json.dumps(http_json("GET", f"{WAZZUP}/mock/wazzup/events?limit=100"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    run_out = run(
        ["docker", "compose", "exec", "-T", "api", "python", "-m", "app.scripts.evaluate_classifier", "--mode", "stub"],
        check=False,
    )
    (EVIDENCE / "evaluate_classifier_stub.txt").write_text(run_out, encoding="utf-8")
    run_out = run(
        ["docker", "compose", "exec", "-T", "db", "psql", "-U", "ai_manager", "-d", "ai_manager", "-c",
         "select n.kind, co.slug as company, c.status, n.created_at from notifications n "
         "join cases c on c.id=n.case_id join companies co on co.id=c.company_id order by n.created_at"],
        check=False,
    )
    (EVIDENCE / "notifications.txt").write_text(run_out, encoding="utf-8")
    ai_json = psql("select parsed_output::text from ai_runs where is_valid order by created_at limit 1")
    (EVIDENCE / "classifier_output.json").write_text(
        json.dumps(json.loads(ai_json), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    raw = run(
        ["docker", "compose", "exec", "-T", "db", "psql", "-U", "ai_manager", "-d", "ai_manager", "-c",
         "select channel, status, count(*) from raw_events group by 1,2 order by 1,2"],
        check=False,
    )
    (EVIDENCE / "raw_events_summary.txt").write_text(raw, encoding="utf-8")
    print("evidence saved to", EVIDENCE)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset", action="store_true", help="docker compose down -v && up -d --build перед подготовкой")
    parser.add_argument("--skip-events", action="store_true", help="не отправлять сообщения (только настройки/evidence)")
    args = parser.parse_args()

    if args.reset:
        reset_stack()
    wait_ready()

    api_python(COMPANIES_SETUP)
    if args.skip_events:
        collect_evidence()
        return

    http_json("POST", f"{WAZZUP}/mock/wazzup/reset")
    http_json("POST", f"{BITRIX}/mock/bitrix24/reset")

    send_scenario()
    apply_task_statuses()
    shift_sla()
    wait_outbox_idle()
    restore_settings()
    collect_evidence()
    print("готово: окно группировки 45 сек, автоматизация включена, режим test (как в seed)")


if __name__ == "__main__":
    main()
