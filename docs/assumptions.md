# Допущения и открытые вопросы

## Допущения практики

1. **Моки внешних систем.** Wazzup и Битрикс24 на практике заменяются локальными
   FastAPI-моками (`mocks/wazzup`, `mocks/bitrix24`). Реальные интеграции на этапе
   практики не выполняются; граница замены — интерфейсы клиентов.
2. **Синтетические данные.** Справочники (компании, сотрудники, категории) — демо-данные,
   пригодные для разработки и тестов; соответствие реальному справочнику ООО «АудитКонсалт»
   не гарантируется.
3. **LLM-провайдер.** На этапе 2 реализованы детерминированный `StubLLM` (`LLM_MODE=stub`)
   и OpenAI-compatible адаптер (`LLM_MODE=real`) с JSON Schema. Реальные ключи в
   репозиторий не коммитятся; в `.env.example` и compose только dev-заглушки.
4. **Форматы вложений.** Вложения моделируются как JSONB-массив объектов
   `{type, url, name}`; реальная загрузка/хранение файлов не реализуется, в промпт
   передаются только имена/типы вложений.
5. **Идемпотентность.** Естественный ключ события — `idempotency_key` в `raw_events`;
   дубликат внешнего события не приводит к дублированию обращений.
6. **Seed.** Естественные ключи: отдел — `name`; сотрудник — `bitrix_user_id`;
   категория — `code`; подкатегория — `(category_id, code)`; компания — `slug`;
   чат — `(channel, external_chat_id)`; шаблон — `code`; настройка — `key`.
7. **Таймзоны.** Все временные метки в БД — UTC; рабочая таймзона сотрудников по
   умолчанию `Europe/Moscow`.
8. **UUID.** Все PK — UUID v4 (клиентская генерация); в БД хранятся как `uuid`.

## Решения этапа 2

1. **SQLite у моков.** `mock-wazzup` и `mock-bitrix24` — отдельные FastAPI-приложения
   со своим SQLite-хранилищем (`MOCK_WAZZUP_DB`, `MOCK_BITRIX24_DB`), не импортируют
   `app.*` и не используют основную PostgreSQL. Инициализация БД ленивая (при первом
   запросе), поэтому импорт приложения не требует доступного каталога `/data`.
2. **HMAC без timestamp/nonce.** Подпись вебхука — HMAC-SHA256 hex от сырых байтов тела
   ключом `WEBHOOK_SECRET` в заголовке `X-Webhook-Signature`; защита от replay
   обеспечивается идемпотентностью по `(channel, chat_id, message_id)`, а не временным
   окном подписи.
3. **Неактивный чат → `company_inactive`.** Если чат неактивен или компания неактивна,
   событие уходит в `manual_review_items` с причиной `company_inactive` (отдельной
   причины для неактивного чата в enum нет).
4. **Lease через `next_attempt_at`.** Схема БД этапа 1 не менялась: lease
   outbox-элемента хранится в существующем поле `next_attempt_at`, пока статус
   `processing`; recovery возвращает в `pending` только элементы с истёкшим
   `next_attempt_at`.
5. **Идемпотентность по сообщению.** Ключ вебхука — `channel:chat_id:message_id`; тот
   же `message_id` с новым `event_id` считается дубликатом. Внутри обработки
   дополнительно проверяются уникальность `inbound_messages` и `idempotency_key`
   outbox/связей.
6. **`chat_type != group` фильтруется.** Обрабатываются только групповые чаты
   (`chat_type == "group"`); личные/иные типы создают `inbound_messages`, но не идут в
   классификацию, с аудитом `message_filtered (unsupported_chat_type)`.
7. **Режим `test` по умолчанию.** Seed задаёт `default_automation_mode="test"`:
   классификация выполняется и сохраняется (`case.status=classified`, аудит
   `classification_shadow`), но внешних действий и manual review по confidence нет.
   Пороги и режим читаются из `system_settings` с fallback на env.
8. **Stub-эвристики.** `StubLLM` детерминированно выбирает класс/категорию/действие по
   ключевым словам (счёт, УПД+«когда», акт сверки, платёж, ЭДО, налог+вопрос, претензия,
   благодарность, «как в прошлый раз», дополнение/уточнение и др.) и соблюдает правила
   `required_data`/`missing_data`; он не заменяет реальную модель и нужен для
   разработки/тестов/e2e.
9. **Маскирование regex.** Счета (20 цифр), карты (16–19 цифр с разделителями),
   телефоны, паспорта и СНИЛС маскируются регулярными выражениями в копии контекста;
   исходные сообщения в БД не изменяются. Возможны ложные срабатывания на нестандартных
   форматах — для продакшена требуется уточнение форматов.
10. **Отсутствие правила → пустые `required_data`.** Если для компании и
    категории/подкатегории нет активного `routing_rules`, LLM обязана вернуть
    `required_data=[]` и `missing_data=[]` (данные не выдумываются). Проверка
    `required_data` с правилом сравнивает множества.
11. **Одна repair-попытка.** При невалидном выводе LLM выполняется ровно один повтор с
    описанием ошибок; если и он невалиден — `case(error_manual_review)` +
    `manual_review_item(invalid_ai_output)`, outbox считается обработанным (`sent`).
12. **Ошибки LLM и outbox.** Транзиентные ошибки (сеть/таймаут/429/5xx) дают
    retry/backoff до `max_attempts`, затем `dead`; `LLMPermanentError` (400/401/403/404,
    отсутствие ключа/конфигурации) — сразу `dead`. В обоих случаях для классификации
    создаётся `case(error_manual_review)` и один `manual_review_item(integration_error)`.
13. **Мок Wazzup: `GET` списков.** Списки событий/сообщений возвращаются объектами
    `{"events": [...]}` / `{"messages": [...]}`; событие в детальном ответе содержит
    историю `deliveries`.
14. **Мок Битрикс24: типы.** `id` пользователей и задач — целые числа
    (`responsibleId`, `createdBy` — int); CRM-компании — строковые `ID` (`"1"`, `"2"`),
    как в Bitrix REST. Ошибки валидации обязательных полей — `400 INVALID_ARGUMENT`,
    неизвестный пользователь — `400 USER_NOT_FOUND`, отсутствие задачи/пользователя при
    чтении — `404`.
15. **Служебные сбои моков.** Очередь сбоев мока Битрикс24 проверяется после токена и
    существования метода, поэтому неизвестный метод не расходует `fail_next`; у мока
    Wazzup счётчик `fail_next_outbound` расходуется только на `POST /mock/wazzup/messages`.

## Решения этапа 3

1. **SLA считается в wall-clock.** `sla_due_at = now + timedelta(minutes=sla_minutes)`
   в UTC без учёта рабочих часов, выходных и отпусков; рабочие часы/календарь — этап 4.
   Значения SLA и приоритета берутся только из `routing_rules`; при `NULL` — ручная
   проверка (`missing_sla` / `missing_priority`), выдуманные значения не подставляются.
2. **Urgent bypass группировки.** Немедленная обработка (`next_attempt_at=now`)
   происходит при: окне группировки `0`; ответе на уточнение (цитата на исходящее
   уточнение по `outbound_messages.external_message_id`, либо ровно один
   `awaiting_clarification`-кейс в чате и короткий ответ: длина <= 200 символов или
   наличие цифр/«сумма»/«да»/«готово»/«отправьте»). Обычное окно ограничено max-wait:
   `next_attempt_at = min(now + window, group_started_at + 2*window)`.
3. **Флаги автоматизации.** Проверяются `system_settings.automation_enabled`
   (bool/строка, default true), `companies.automation_enabled`,
   `chats.automation_enabled`, `categories.automation_enabled`. При выключении на любом
   уровне классификация логируется, но кейс уходит в `error_manual_review` +
   `manual_review_items(other, reason=automation_disabled, scope=...)` без dispatch.
   В режиме `test` внешних действий нет в любом случае. Ручное подтверждение
   (`force_action`) в action engine выполняется независимо от флагов. Отдельного
   kill switch сверх этих флагов нет.
4. **Dev-учётные записи.** Seed создаёт `admin/SEED_ADMIN_PASSWORD` (admin, bitrix
   900), `tracker/SEED_TRACKER_PASSWORD` (tracker, 901),
   `manager/SEED_MANAGER_PASSWORD` (manager, 103); значения по умолчанию
   `admin/tracker/manager` — **учебные**, не для продакшена. Пароли хранятся как
   PBKDF2-HMAC-SHA256 (260000 итераций, соль 16 байт), формат
   `pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>`; повторный seed не сбрасывает
   существующий пароль. Cookie сессии `ai_manager_session`: `httponly`, `samesite=lax`,
   `https_only=false` в dev (для prod — `SESSION_COOKIE_SECURE=true` и реальный
   `JWT_SECRET`).
5. **Режим `manual`.** Любая валидная классификация в `manual` уходит в
   `error_manual_review` + `manual_review_items(other)` (если автоматизация выключена —
   `automation_disabled`). В `test` — `classified` + `classification_shadow` без
   dispatch. В `auto` — при `confidence >= auto_threshold` создаётся outbox
   `case.dispatch`; иначе `low_confidence` с полосой `medium`/`low`.
6. **`no_action` в auto.** Информационные обращения с `recommended_action=no_action`
   тоже проходят через `case.dispatch` (а не закрываются прямо в классификаторе):
   action engine ставит `closed`, `result_action=no_action`, аудит
   `case_closed_informational`; задача не создаётся, клиенту ничего не отправляется.
7. **Маппинг статусов Битрикс24.** Для ответа на вопрос о статусе (`clarification` +
   `append_to_case`): `2→"новая"`, `3→"в работе"`, `4→"ожидает проверки"`,
   `5→"выполнена"`, `6→"отложена"`, иной код → `"статус <code>"`. Никаких сроков и
   обещаний в ответе нет. Используется только подтверждённый статус из
   `tasks.task.get`.
8. **`clarify_client` без `missing_data`.** Если классификатор выбрал
   `clarify_client`, но `missing_data` пуст, бессмысленный вопрос не отправляется:
   кейс переводится в `error_manual_review` + `manual_review_items(other,
   reason=missing_data_empty)`.
9. **Ключи уточнений и повторов.** Первое уточнение из action engine:
   `outbound:<case_id>:clarification`. Повторный dispatch того же уточнения не создаёт
   новое исходящее. Повторное уточнение после ответа клиента (missing_data всё ещё не
   пуст) отправляется классификатором с ключом
   `outbound:<case_id>:clarification:<inbound_message.id>`. Ручное подтверждение
   `clarify_client` после уже существующего уточнения использует
   `outbound:<case_id>:clarification:mr:<manual_review_id>`.
10. **Ответ на уточнение.** Если элемент валидации ссылается на кейс этой компании в
    `awaiting_clarification`, сообщения привязываются к родителю (новый кейс не
    создаётся). При пустом `missing_data` родитель становится `classified` +
    `recommended_action=create_task`, создаётся
    `case.dispatch(force_action=create_task, idempotency_key=case:<parent_id>:dispatch:clarify:<message_id>)`;
    иначе — повторное уточнение и аудит `clarification_still_missing`. Если awaiting-
    кейсов в чате несколько и цитата не совпала, срабатывает обычная группировка;
    LLM должен указать `related_case_id`.
11. **`append_to_case` для awaiting-родителя.** Штатно такие сообщения обрабатываются
    в классификаторе; в action engine оставлен fallback: сообщения переносятся к
    родителю, при пустом `missing_data` создаётся dispatch на задачу, иначе повторное
    уточнение, дочерний кейс закрывается с `result_action=merged_to_parent`.
12. **`inbound_messages.processing_status`.** `pending` (ждёт flush), `buffered` (в
    обработке пакета), `classified`, `manual_review`, `filtered` (outbound/system/
    system type/не групповой чат), `manual_review` для неизвестного чата/неактивной
    компании. Старый топик `inbound_message.classify` сохранён для совместимости и
    тестов, основной поток идёт через `chat.group.flush`.
13. **Ошибки интеграций и шаблоны.** `BitrixPermanentError` и `WazzupPermanentError`
    (4xx, Bitrix-ошибки вроде `USER_NOT_FOUND`/`TASK_NOT_FOUND`) сразу переводят outbox
    в `dead`; сеть/таймаут/429/5xx — retry/backoff. Отсутствие активного шаблона —
    `OutboundTemplateError`: retry → dead, аудит `outbound_template_missing` на каждой
    неудачной попытке. При dead `case.dispatch` кейс получает
    `error_manual_review` + один `integration_error`; при dead `outbound.send` —
    `outbound_messages.status=failed`, аудит `outbound_failed`, один
    `integration_error` на кейс. Для retry `outbound.send` текст ошибки сохраняется в
    `outbound_messages.error`.
14. **Идемпотентность исходящих.** Уникальный `outbound_messages.idempotency_key`
    передаётся в Mock Wazzup; повтор с тем же ключом возвращает `200 duplicate` с тем
    же `message_id`. Уже отправленное (`status=sent`) повторно не отправляется.
    Подтверждение клиенту создаётся в той же транзакции, что и привязка задачи, и
    только после успешного `tasks.task.add`/поиска существующей задачи.
15. **Ручная проверка без кейса.** Элементы `chat_not_found`/`company_inactive`
    (создаются из `raw_event` без `cases`) можно закрыть решением трекера без
    `case.dispatch`; для `invalid_ai_output` и других кейсов без классификации
    обязательны поля формы (класс, активные категория/подкатегория, допустимое
    действие). Повторное решение по `resolved`-элементу не создаёт новый outbox.
16. **Удаление в админке.** Если на запись есть ссылки, запись с `is_active`
    деактивируется; `departments` (без `is_active`) при ссылках не удаляется;
    `subcategories` при ссылках деактивируется. Для `routing_rules` проверяются
    положительный `sla_minutes`, допустимый `priority`, существование категории,
    принадлежность подкатегории категории и уникальность комбинации
    `(company_id, category_id, subcategory_id)`.
17. **Stub claim confidence.** Для явной претензии `StubLLM` возвращает `claim` с
    confidence `0.92`, чтобы в `auto` решение `escalate_human` дошло до action engine
    и попало в `manual_review_items(claim_high_risk)` (без задачи и без сообщения
    клиенту). Неоднозначные просьбы остаются с confidence `0.45` → `low_confidence`.
18. **`bitrix_crm_company_id`.** Seed добавляет демо-компании `romashka` в `settings`
    ключ `bitrix_crm_company_id="1"`, если он не задан; при создании задачи
    `UF_CRM_TASK=["CO:1"]`. Если ключ убрать — поле не передаётся.
19. **Назначение `claim_high_risk`.** Руководитель берётся из
    `departments.head_employee_id` отдела правила; если правила/руководителя нет —
    первый активный сотрудник с ролью `manager` (приоритет `bitrix_user_id=103`).
20. **Порог `confidence` в пакете.** Для `ai_runs` пакетного вызова сохраняется
    среднее confidence валидных элементов (или `None`, если их нет); режим/порог
    применяется к каждому элементу отдельно.

## Решения этапа 4

1. **SLA по рабочим часам.** `working_hours` хранится в `system_settings` (по
   умолчанию Europe/Moscow, пн–пт 09:00–18:00, `holidays=[]`); `add_working_minutes`
   переносит остаток на следующий рабочий интервал, старт вне окна/в выходной/
   праздник начинает отсчёт с ближайшего рабочего окна. `get_working_hours` при
   битом значении логирует предупреждение и возвращает дефолт.
2. **SLA-настройки.** `sla_not_started_reminder_minutes=30`,
   `sla_approaching_percent=80` (system_settings с fallback на
   `TASK_NOT_STARTED_REMINDER_MINUTES`/`SLA_APPROACHING_PERCENT`); интервал beat —
   `SLA_CHECK_INTERVAL_SECONDS=60`.
3. **Подтверждение результата.** Допустимые коды `UF_RESULT_ACTION`:
   `prepared`, `sent`, `signed`, `provided` (русские подписи — только в UI/описании,
   в поле — фиксированные коды). Без валидного кода кейс остаётся `in_progress` +
   `result_validation_failed`; с валидным — `done`; с истинным
   `UF_RESULT_SENT_TO_CLIENT` — `closed` и `result_sent_to_client_at`; без флага —
   `done` + одно `result_awaits_sending`.
4. **Напоминания.** `sla_approaching` отправляется только пока срок не нарушен
   (`now <= sla_due_at`), чтобы после нарушения не дублировать его вместе с
   `sla_violated`. Все уведомления дедуплицируются по `(case_id, kind)`; повторный
   SLA-прогон не создаёт новых уведомлений и не повторяет аудит переходов.
5. **Получатели уведомлений.** Исполнитель берётся из `cases.assignee_employee_id`,
   при отсутствии — по `responsibleId` задачи Bitrix24 или основному/резервному из
   правила; иначе событие только пишется в аудит. Руководитель для
   `manager_escalation`/`quality_control`: `department.head_employee_id` отдела
   кейса/правила, fallback — активный сотрудник `role=manager` (приоритет 103).
6. **Аналитика: трактовки метрик.** `recognized_cases` исключает
   `message_class=informational` и `recommended_action=no_action`;
   `auto_processed` — recognized-кейсы в `transferred_to_crm/in_progress/done/closed`
   без каких-либо `manual_review_items`; `transferred_to_tracker` — recognized-кейсы
   с хотя бы одним `manual_review_items`; `duplicates_created` считает лишние задачи
   сверх одной на `UF_AI_CASE_ID` (норма 0), при недоступности Bitrix — `null` с
   пометкой; `time_to_task` — секунды от `first_message_at` до `transferred_at`.
   Прокси точности по manual review — вспомогательные (не замена
   `evaluate_classifier`). Период по умолчанию — последние 30 календарных дней
   включительно (UTC).
7. **Фильтры аналитики.** Отдел кейса трактуется как
   `coalesce(cases.department_id, assignee.department_id)`; даты кейсов — по
   `coalesce(first_message_at, created_at)`, сообщений — по `created_at`; для
   входящих сообщений компания/канал определяются через чат/кейс.
8. **Дубли и аудит.** Для аналитики `duplicates_prevented` добавлены аудиты
   `task_duplicate_prevented`, `comment_duplicate_prevented`,
   `outbound_duplicate_prevented` (в дополнение к существующему
   `webhook_duplicate`); повторные проверки идемпотентности не создают дублей
   сущностей.
9. **Kill switch.** Глобальный `system_settings.automation_enabled=false` действует
   на классификатор и `dispatch_case` без `force_action`; ручное подтверждение
   трекера (`force_action`) исполняется. В UI на дашборде и в `/admin/settings`
   показывается баннер. SLA-синхронизация и внутренние уведомления продолжают
   работать (внешних действий не выполняют).
10. **Безопасность.** `mask_context` маскирует только свободный текст контекста,
    не затрагивая ID/коды/enum'ы/таймстемпы; security headers выставляются всем
    ответам; экспорт справочников не включает `app_users` и секретные ключи;
    retention/бэкапы/инциденты описаны в `docs/security.md`.
11. **Нагрузка и пилот.** Нагрузочный прогон выполняется в режиме `test` с окном
    группировки 0 через Mock Wazzup; пилот — in-process на тестовой БД с fake
    Bitrix24/Wazzup и `StubLLM` (воспроизводимо, не заменяет реальный пилот).

## Открытые вопросы из ТЗ

1. **Дубль «ЭДО».** В ТЗ подкатегория «ЭДО: Отправка» (`edo.otpravka`) пересекается с
   категорией «ЭДО»; аналогично «Акты сверки: Отправка». Решение: коды уникальны в рамках
   своей категории (см. `unique (category_id, code)`), полная уникальность кода категории
   не требуется. Требует подтверждения заказчика при уточнении справочника.
2. **Численность 43 сотрудника.** В ТЗ упомянуто ~43 сотрудника; в seed добавлены 5
   демо-сотрудников. Полный справочник загружается на этапе 3 (или из Битрикс24).
3. **Реальные лимиты API.** Лимиты/квоты Wazzup и Битрикс24 не учитываются; на практике
   используется мок без ограничений.
4. **`system_settings.value`** может хранить скалярные JSON-значения (`0.90`, `"test"`,
   `true`), поэтому типизирован как произвольный JSON, а не объект.
5. **Корзины калибровки.** В отчёте оценки «фактическая точность» корзины считается как
   доля примеров, где совпали все четыре поля (`message_class`, `category`,
   `subcategory`, `recommended_action`); пороговая логика: `<0.70`, `0.70–0.90`,
   `>=0.90`.
