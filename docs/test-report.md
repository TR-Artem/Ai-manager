# Отчёт о тестировании и критерии приёмки (ТЗ р. 23)

Дата проверки: 2026-12-24 (UTC). Контур: Docker Compose (PostgreSQL 16, Redis 7,
FastAPI, Celery worker/beat, Mock Wazzup, Mock Bitrix24), Python 3.12.

## Итоговые команды

```bash
docker compose up -d --build
docker compose exec -T api alembic upgrade head
for i in 1 2 3 4 5; do docker compose exec -T api pytest -q || exit 1; done
docker compose exec -T api ruff check .
docker compose exec -T api ruff format --check .
docker compose exec -T api python -m app.scripts.evaluate_classifier --mode stub
docker compose exec -T api python -m app.scripts.export_dictionaries --out exports
```

Результаты на финальной проверке:

- `pytest -q`: **214 тестов**, 5 прогонов подряд — exit 0, падений/флаков нет;
- `ruff check .` — `All checks passed!`;
- `ruff format --check .` — все файлы отформатированы;
- `evaluate_classifier --mode stub`: accuracy 1.0 по `message_class`, `category`,
  `subcategory`, `recommended_action` на 48 примерах;
- `export_dictionaries`: 18 файлов (9 справочников × JSON/CSV) в `exports/`;
- миграция `0003_sla_analytics`: проверены `upgrade head` и `downgrade 0002_dispatch_ui`
  с повторным `upgrade head` на чистой БД;
- E2E на живом контуре (см. ниже) — все проверки пройдены.

## Блокер нестабильных тестов (маскирование)

`mask_context` маскирует только свободный текст контекста и не изменяет
идентификаторы/коды/enum'ы/`required_data`/таймстемпы. Регрессионные тесты
(`tests/test_masking.py`, `tests/test_classifier_pipeline.py`) проверяют
`message_id="msg-3753166851"`, UUID с длинной цифровой серией, `related_case_id`,
`quote.message_id` и маскирование счёта/карты/телефона/паспорта/СНИЛС. Дополнительно
`tests/conftest.py` выполняет `drop_all` перед `create_all`, чтобы остатки прошлых
прогонов/скриптов не влияли на тесты. 5 последовательных прогонов `pytest -q`
прошли без падений.

## Критерии приёмки ТЗ р. 23 → проверки

| № | Критерий | Тесты / проверки | Результат |
| --- | --- | --- | --- |
| 1 | Приём вебхуков Wazzup: HMAC, валидация, идемпотентность | `tests/test_webhook.py`, `tests/test_ingestion.py`; E2E POST `/mock/wazzup/events` | Выполнено |
| 2 | Классификатор: строгий JSON, валидация, repair, stub/real, маскирование без порчи ID | `tests/test_classifier_validation.py`, `tests/test_classifier_pipeline.py`, `tests/test_bundle_classification.py`, `tests/test_masking.py`, `evaluate_classifier --mode stub` | Выполнено (accuracy stub 1.0) |
| 3 | Группировка сообщений и пакетная классификация (несколько запросов/один запрос) | `tests/test_grouping.py`, `tests/test_bundle_classification.py`, пилот S03/S04 | Выполнено |
| 4 | Детерминированная маршрутизация (правила, основной/заместитель/резервный, SLA, приоритет, ручные исключения) | `tests/test_routing.py`, `tests/test_action_engine.py`, пилот S24/S26 | Выполнено |
| 5 | Создание задач и комментариев в Mock Bitrix24, идемпотентность `UF_AI_CASE_ID` | `tests/test_action_engine.py`, `tests/test_mocks.py`, E2E создание/обновление задачи | Выполнено |
| 6 | Шаблонные исходящие сообщения Wazzup, без дублей, подтверждение только после задачи | `tests/test_outbound.py`, `tests/test_action_engine.py`, E2E mock Wazzup messages | Выполнено |
| 7 | Уточнения клиенту, ответ на уточнение, повторное уточнение | `tests/test_grouping.py`, `tests/test_bundle_classification.py`, пилот S02/S22/S23 | Выполнено |
| 8 | Ручная проверка трекера, confirm/correct, override исполнителя, роли/CSRF | `tests/test_manual_review.py`, `tests/test_auth_admin.py`, E2E UI | Выполнено |
| 9 | Админка справочников/правил/шаблонов/настроек/пользователей | `tests/test_auth_admin.py` | Выполнено |
| 10 | SLA с рабочими часами (будни/выходные/праздники/вне окна) | `tests/test_sla.py`, E2E `sla_due_at` = 2026-12-25 08:00 UTC (11:00 МСК) | Выполнено |
| 11 | Напоминания `reminder_not_started`, `sla_approaching`, `sla_violated`, `manager_escalation` без дублей | `tests/test_sla.py`, E2E сдвиг времени + повторный прогон | Выполнено |
| 12 | Синхронизация статусов Bitrix24: `3→in_progress`, `5` + проверка `UF_RESULT_ACTION`, `UF_RESULT_SENT_TO_CLIENT` → `closed` | `tests/test_sla.py`, E2E цикл 3 → 5(без действия) → 5(prepared) → sent=true | Выполнено |
| 13 | Контроль качества: claim → `claim_high_risk` + `quality_control`; повторный вопрос → `repeat_question` | `tests/test_sla.py`, E2E claim | Выполнено |
| 14 | Kill switch: блокировка авто-действий, manual review `automation_disabled`, ручной `force_action`, баннер | `tests/test_sla.py`, `tests/test_security.py`, E2E выключение/включение | Выполнено |
| 15 | Аналитика: метрики, фильтры (период/компания/канал/отдел/категория/сотрудник), роли | `tests/test_analytics.py`, E2E `/analytics` с фильтром | Выполнено |
| 16 | Выгрузка CSV/XLSX, имена файлов, валидность XLSX | `tests/test_analytics.py`, E2E скачивание и открытие openpyxl | Выполнено |
| 17 | Security headers | `tests/test_security.py`, E2E проверка заголовков `/analytics` | Выполнено |
| 18 | Экспорт справочников без секретов | `tests/test_security.py`, `export_dictionaries --out exports` | Выполнено |
| 19 | Backup/restore PostgreSQL | `scripts/backup_db.sh` (файл 126K), восстановление в отдельную БД, проверка ошибок `restore_db.sh` | Выполнено |
| 20 | Retention, безопасность LLM-потока, мониторинг, аварийный режим, внешние сервисы | `docs/security.md`, `docs/monitoring.md`, `docs/emergency-manual.md`, `docs/external-services.md` | Выполнено |
| 21 | Нагрузочный прогон | `load_test.py` (450 событий, 300 чатов, concurrency 8): 0 потерянных raw_events, 0 dead, 60.9 событий/с | Выполнено (`docs/load-test-report.md`) |
| 22 | Имитация пилота 20–30 клиентов | `pilot_simulation.py`: 26 сценариев / 27 ожидаемых кейсов; classification 100%, routing 100%, typical auto 88.2%, дублей 0 | Выполнено (`docs/pilot-report.md`) |
| 23 | Документация, README, демо-сценарий | README, docs/*, `docs/demo-script.md` | Выполнено |

## E2E на живом контуре (фактические проверки)

1. **Задача из события**: `POST /mock/wazzup/events` («счёт, сумма 250000, контрагент
   ООО Ромашка, договор 12») → `cases.status=transferred_to_crm`,
   `bitrix_task_id=1000`, `assignee_employee_id` = сотрудник 101, `department_id` =
   «Реализация», `sla_due_at=2026-12-25 08:00:00+00` (11:00 МСК при старте вне
   рабочих часов), `notifications(kind=assignee_notified)`, аудит `task_created` /
   `assignee_notified`.
2. **Статусы задачи**: `tasks.task.update STATUS=3` → `in_progress`, аудит
   `task_status_synced`; `STATUS=5` без `UF_RESULT_ACTION` → остаётся `in_progress`
   + `notifications(result_validation_failed)` + аудит; `UF_RESULT_ACTION=prepared`,
   `STATUS=5` → `done`, `completed_at`, `result_action=prepared`,
   `result_awaits_sending`; `UF_RESULT_SENT_TO_CLIENT=true` → `closed`,
   `result_sent_to_client_at`, `closed_at`, аудит `result_sent_to_client_recorded`.
3. **SLA-эмуляция** (новая задача 1001, сдвиг `transferred_at`/`sla_due_at` через
   psql): `reminder_not_started` (один), затем `sla_approaching` (один), затем
   `sla_violated` + `manager_escalation` руководителю (103) — по одному, повторный
   запуск: `notifications_created=0`, дублей уведомлений нет.
4. **Claim**: претензия → `manual_review_items(claim_high_risk)` +
   `notifications(quality_control, payload.reason=claim)` + аудит
   `quality_control_created`.
5. **Kill switch**: `automation_enabled=false` → новое сообщение: кейс
   `error_manual_review`, manual review `other` (`reason=automation_disabled`,
   `scope=global`), число задач Bitrix осталось 2; после включения обратно
   автоматизация работает.
6. **Аналитика**: вход `admin/admin`, `/analytics?channel=telegram&date_from=...`
   открывается (200), заголовки безопасности присутствуют, CSV (BOM, `;`) и XLSX
   (листы «Сводка», «Нагрузка», «Ошибки») скачаны, XLSX открыт `openpyxl`.
7. **Экспорт справочников**: 18 файлов в `exports/`.
8. **Backup/restore**: `./scripts/backup_db.sh` создал
   `backups/ai_manager_20261225_031141.sql` (129452 байт); дамп восстановлен в
   отдельную БД (`cases=4`, `notifications=9`, `message_templates=4`);
   `restore_db.sh` на отсутствующий файл вернул понятную ошибку и exit 1.
9. **Логи** `api`/`worker`/`beat` после прогонов — без необработанных traceback.

## Замечания и ограничения

- Wazzup/Битрикс24/LLM — моки/`StubLLM`; реальные интеграции не проверялись.
- Пилот и `evaluate_classifier` на `stub` дают высокую точность на синтетике и не
  заменяют проверку на реальной выборке заказчика с `LLM_MODE=real`.
- Нагрузочный прогон выполнен на одном локальном контуре (один uvicorn worker,
  StubLLM); реальные сетевые задержки и лимиты внешних API не моделировались.
- Retention-политика описана регламентом; автоматический purge не реализован.
