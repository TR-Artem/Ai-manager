# Отчёт о нагрузочном тестировании

Дата: 2026-12-24 (UTC). Скрипт: `app/scripts/load_test.py` (httpx, запуск внутри
`api`-контейнера). Контур: локальный Docker Compose на ноутбуке (PostgreSQL 16,
Redis 7, FastAPI/Uvicorn — один процесс, Celery worker, Celery beat, Mock Wazzup,
Mock Bitrix24); `LLM_MODE=stub`; активна фоновая beat-задача `dispatch-outbox`
(каждые 2 сек) и SLA-планировщик.

## Команда и параметры

```bash
docker compose exec -T api python -m app.scripts.load_test \
  --messages 450 --chats 300 --concurrency 8 --mode test --grouping-window 0 --timeout 240
```

- 450 событий через `POST http://mock-wazzup:8001/mock/wazzup/events` на 300 чатов
  (150 Telegram + 150 MAX) компании `romashka`; тексты — 6 типовых шаблонов
  (счёт, акт сверки, благодарность, консультация по налогам, уточнение, налоговое
  требование).
- Режим `test` (классификация и запись кейсов без внешних задач/исходящих),
  окно группировки `0` для ускорения; после прогона скрипт восстановил настройки
  режима/окна.
- После отправки скрипт ожидает, пока все `raw_events` прогона перейдут в
  терминальный статус и в outbox не останется `pending`/`processing`.

## Фактические результаты

| Показатель | Значение |
| --- | --- |
| Отправлено событий | 450 |
| Принято API (`accepted`) | 450 |
| Дубликатов вебхука | 0 |
| Ошибок отправки/доставки | 0 |
| Время отправки | 6.374 с (70.6 событий/с) |
| Полное время до обработки | 7.389 с (60.9 событий/с) |
| `raw_events` всего / терминальных / нетерминальных / failed | 450 / 450 / 0 / 0 |
| `inbound_messages` создано | 450 |
| `cases` создано | 450 |
| Outbox `pending`/`processing` после прогона | 0 |
| Outbox `dead` | 0 |
| Отчёт скрипта | `status: ok`, exit 0 |

Фрагмент JSON-отчёта (сохранён в выводе скрипта):

```json
{
  "status": "ok",
  "params": {"messages": 450, "chats": 300, "concurrency": 8, "mode": "test", "grouping_window_seconds": 0.0},
  "events": {"sent": 450, "accepted": 450, "duplicate": 0, "failed": 0},
  "database": {"raw_events_total": 450, "raw_events_terminal": 450, "raw_events_non_terminal": 0, "raw_events_failed": 0, "inbound_messages_created": 450, "cases_created": 450},
  "outbox": {"pending_or_processing": 0, "dead": 0, "dead_top_errors": []},
  "timing": {"send_seconds": 6.374, "total_seconds": 7.389, "throughput_events_per_second": 60.9}
}
```

## Выводы

- Потерь событий нет: все 450 `raw_events` дошли до терминального статуса, dead
  outbox и failed raw_events отсутствуют.
- Локальный контур на StubLLM обрабатывает поток ~60 событий/с; узкое место при
  больших объёмах — частота `dispatch-outbox`/`OUTBOX_DISPATCH_BATCH_SIZE` и
  реальные внешние API.
- **Ограничения**: режим `test` не создаёт задачи Bitrix24 и исходящие Wazzup;
  StubLLM не имеет сетевых задержек; один uvicorn worker и локальный ноутбук;
  моки синхронно доставляют вебхук в API, задержки/лимиты реальных Wazzup,
  Битрикс24 и LLM не моделировались. Для продакшена нужен повторный прогон с
  `LLM_MODE=real`, реальными моками задержек/ошибок и горизонтальным
  масштабированием worker'ов; ориентир по batch/интервалам — `OUTBOX_*` и
  `SLA_CHECK_INTERVAL_SECONDS`.
