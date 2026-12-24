"""Нагрузочный прогон: поток событий через Mock Wazzup → API → outbox → классификация.

Запуск внутри api-контейнера:
``python -m app.scripts.load_test --messages 450 --chats 300 --concurrency 8``.
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models import (
    Case,
    Chat,
    Company,
    InboundMessage,
    OutboxMessage,
    RawEvent,
    SystemSetting,
)
from app.models.enums import Channel, EventStatus, OutboxStatus

TERMINAL_RAW_STATUSES = {
    EventStatus.processed,
    EventStatus.manual_review,
    EventStatus.failed,
    EventStatus.duplicate,
}

TEXT_TEMPLATES = [
    "Выставите счёт на оплату, сумма 10000, контрагент ООО Ромашка, договор 7",
    "Нужен акт сверки за квартал",
    "Спасибо, всё получили",
    "Подскажите, нужно ли платить налог с аванса",
    "Уточняю: оплата будет завтра",
    "Пришло налоговое требование из ИФНС",
]


def _ensure_load_chats(db: Session, company: Company, chats_count: int) -> list[Chat]:
    chats: list[Chat] = []
    for index in range(chats_count):
        channel = Channel.telegram if index % 2 == 0 else Channel.max
        external_id = f"load-chat-{index + 1:04d}"
        chat = db.scalar(
            select(Chat).where(
                Chat.channel == channel,
                Chat.external_chat_id == external_id,
            )
        )
        if chat is None:
            chat = Chat(
                company_id=company.id,
                channel=channel,
                external_chat_id=external_id,
                title=f"Load chat {index + 1}",
                is_active=True,
                automation_enabled=True,
            )
            db.add(chat)
            db.flush()
        else:
            chat.company_id = company.id
            chat.is_active = True
        chats.append(chat)
    db.commit()
    return chats


def _send_event(
    client: httpx.Client,
    *,
    base_url: str,
    channel: str,
    chat_id: str,
    message_id: str,
    text: str,
    timestamp: str,
) -> dict[str, Any]:
    payload = {
        "event_id": f"evt-{message_id}",
        "channel": channel,
        "chat_id": chat_id,
        "chat_type": "group",
        "message_id": message_id,
        "author": {"id": f"load-author-{chat_id}", "name": "Нагрузочный клиент"},
        "direction": "inbound",
        "type": "text",
        "text": text,
        "timestamp": timestamp,
    }
    try:
        response = client.post(f"{base_url.rstrip('/')}/mock/wazzup/events", json=payload)
        data = response.json() if response.content else {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "message_id": message_id}
    delivery = data.get("delivery") if isinstance(data, dict) else {}
    status_code = delivery.get("status_code") if isinstance(delivery, dict) else None
    accepted = delivery.get("ok") is True and status_code in (200, 202)
    status_value = None
    if isinstance(delivery, dict) and isinstance(delivery.get("response"), dict):
        status_value = delivery["response"].get("status")
    return {
        "ok": accepted,
        "http_status": response.status_code,
        "webhook_status": status_code,
        "status": status_value,
        "error": None if accepted else (delivery or {}).get("error") or response.text[:200],
        "message_id": message_id,
    }


def _poll_until_done(
    db: Session,
    *,
    run_prefix: str,
    timeout_seconds: float,
    poll_interval: float = 1.0,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while True:
        db.expire_all()
        total_raw = int(
            db.scalar(
                select(func.count())
                .select_from(RawEvent)
                .where(RawEvent.external_event_id.like(f"%{run_prefix}%"))
            )
            or 0
        )
        terminal_raw = int(
            db.scalar(
                select(func.count())
                .select_from(RawEvent)
                .where(
                    RawEvent.external_event_id.like(f"%{run_prefix}%"),
                    RawEvent.status.in_(TERMINAL_RAW_STATUSES),
                )
            )
            or 0
        )
        pending_outbox = int(
            db.scalar(
                select(func.count())
                .select_from(OutboxMessage)
                .where(OutboxMessage.status.in_([OutboxStatus.pending, OutboxStatus.processing]))
            )
            or 0
        )
        if total_raw > 0 and terminal_raw == total_raw and pending_outbox == 0:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)


def run_load_test(
    *,
    messages: int,
    chats_count: int,
    concurrency: int,
    mode: str,
    grouping_window: float,
    timeout_seconds: float,
    base_url: str | None = None,
) -> dict[str, Any]:
    base_url = base_url or settings.MOCK_WAZZUP_URL
    run_id = uuid.uuid4().hex[:10]
    run_prefix = f"load-{run_id}-"
    now = datetime.now(UTC)
    started_at = now
    timestamp_iso = now.isoformat().replace("+00:00", "Z")

    effective_chats = max(1, min(chats_count, messages))
    with SessionLocal() as db:
        company = db.scalar(select(Company).where(Company.slug == "romashka"))
        if company is None:
            raise RuntimeError("Компания romashka не найдена; выполните python -m app.db.seed")
        chats = _ensure_load_chats(db, company, effective_chats)

        old_company_settings = dict(company.settings or {})
        company.settings = {**old_company_settings, "grouping_window_seconds": grouping_window}
        mode_setting = db.get(SystemSetting, "default_automation_mode")
        old_mode = mode_setting.value if mode_setting is not None else None
        if mode_setting is None:
            mode_setting = SystemSetting(
                key="default_automation_mode",
                value=mode,
                description="Режим автоматизации по умолчанию",
            )
            db.add(mode_setting)
        else:
            mode_setting.value = mode
        db.commit()

        events: list[dict[str, Any]] = []
        for index in range(messages):
            chat = chats[index % len(chats)]
            message_id = f"{run_prefix}{index + 1:05d}"
            events.append(
                {
                    "channel": chat.channel.value,
                    "chat_id": chat.external_chat_id,
                    "message_id": message_id,
                    "text": TEXT_TEMPLATES[index % len(TEXT_TEMPLATES)],
                    "timestamp": timestamp_iso,
                }
            )

        send_started = time.perf_counter()
        results: list[dict[str, Any]] = []
        try:
            with (
                httpx.Client(timeout=30.0) as client,
                ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool,
            ):
                futures = [
                    pool.submit(
                        _send_event,
                        client,
                        base_url=base_url,
                        channel=event["channel"],
                        chat_id=event["chat_id"],
                        message_id=event["message_id"],
                        text=event["text"],
                        timestamp=event["timestamp"],
                    )
                    for event in events
                ]
                for future in futures:
                    results.append(future.result())
            send_elapsed = time.perf_counter() - send_started

            finished = _poll_until_done(
                db,
                run_prefix=run_prefix,
                timeout_seconds=timeout_seconds,
            )
            total_elapsed = time.perf_counter() - send_started

            db.expire_all()
            raw_total = int(
                db.scalar(
                    select(func.count())
                    .select_from(RawEvent)
                    .where(RawEvent.external_event_id.like(f"%{run_prefix}%"))
                )
                or 0
            )
            raw_terminal = int(
                db.scalar(
                    select(func.count())
                    .select_from(RawEvent)
                    .where(
                        RawEvent.external_event_id.like(f"%{run_prefix}%"),
                        RawEvent.status.in_(TERMINAL_RAW_STATUSES),
                    )
                )
                or 0
            )
            raw_failed = int(
                db.scalar(
                    select(func.count())
                    .select_from(RawEvent)
                    .where(
                        RawEvent.external_event_id.like(f"%{run_prefix}%"),
                        RawEvent.status == EventStatus.failed,
                    )
                )
                or 0
            )
            outbox_dead_rows = list(
                db.scalars(
                    select(OutboxMessage)
                    .where(
                        OutboxMessage.status == OutboxStatus.dead,
                        OutboxMessage.created_at >= started_at,
                    )
                    .order_by(OutboxMessage.created_at)
                ).all()
            )
            outbox_pending = int(
                db.scalar(
                    select(func.count())
                    .select_from(OutboxMessage)
                    .where(
                        OutboxMessage.status.in_([OutboxStatus.pending, OutboxStatus.processing])
                    )
                )
                or 0
            )
            cases_created = int(
                db.scalar(
                    select(func.count()).select_from(Case).where(Case.created_at >= started_at)
                )
                or 0
            )
            inbound_created = int(
                db.scalar(
                    select(func.count())
                    .select_from(InboundMessage)
                    .where(InboundMessage.created_at >= started_at)
                )
                or 0
            )
            send_failed = sum(1 for item in results if not item.get("ok"))
            duplicate_webhooks = sum(1 for item in results if item.get("status") == "duplicate")
            accepted = sum(1 for item in results if item.get("status") == "accepted")

            summary = {
                "status": "ok"
                if finished
                and send_failed == 0
                and raw_total == raw_terminal
                and not outbox_dead_rows
                else "failed",
                "run_id": run_id,
                "started_at": started_at.isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "params": {
                    "messages": messages,
                    "chats": effective_chats,
                    "concurrency": concurrency,
                    "mode": mode,
                    "grouping_window_seconds": grouping_window,
                    "timeout_seconds": timeout_seconds,
                },
                "events": {
                    "sent": len(results),
                    "accepted": accepted,
                    "duplicate": duplicate_webhooks,
                    "failed": send_failed,
                    "sample_errors": [item.get("error") for item in results if not item.get("ok")][
                        :5
                    ],
                },
                "database": {
                    "raw_events_total": raw_total,
                    "raw_events_terminal": raw_terminal,
                    "raw_events_non_terminal": raw_total - raw_terminal,
                    "raw_events_failed": raw_failed,
                    "inbound_messages_created": inbound_created,
                    "cases_created": cases_created,
                },
                "outbox": {
                    "pending_or_processing": outbox_pending,
                    "dead": len(outbox_dead_rows),
                    "dead_top_errors": [
                        {"topic": item.topic, "error": item.last_error}
                        for item in outbox_dead_rows[:5]
                    ],
                },
                "timing": {
                    "send_seconds": round(send_elapsed, 3),
                    "total_seconds": round(total_elapsed, 3),
                    "throughput_events_per_second": (
                        round(messages / total_elapsed, 2) if total_elapsed > 0 else None
                    ),
                    "send_throughput_events_per_second": (
                        round(messages / send_elapsed, 2) if send_elapsed > 0 else None
                    ),
                },
            }
            return summary
        finally:
            # Возвращаем настройки контура.
            db.rollback()
            company = db.scalar(select(Company).where(Company.slug == "romashka"))
            if company is not None:
                company.settings = old_company_settings
            mode_setting = db.get(SystemSetting, "default_automation_mode")
            if mode_setting is not None and old_mode is not None:
                mode_setting.value = old_mode
            db.commit()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Нагрузочный прогон через Mock Wazzup")
    parser.add_argument("--messages", type=int, default=450, help="Количество событий")
    parser.add_argument("--chats", type=int, default=300, help="Количество чатов")
    parser.add_argument("--concurrency", type=int, default=8, help="Параллельных отправителей")
    parser.add_argument("--mode", choices=["test", "manual", "auto"], default="test")
    parser.add_argument("--grouping-window", type=float, default=0.0)
    parser.add_argument("--timeout", type=float, default=180.0, help="Ожидание обработки, сек")
    parser.add_argument("--base-url", default=None)
    args = parser.parse_args(argv)
    summary = run_load_test(
        messages=args.messages,
        chats_count=args.chats,
        concurrency=args.concurrency,
        mode=args.mode,
        grouping_window=args.grouping_window,
        timeout_seconds=args.timeout,
        base_url=args.base_url,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
