# Модель данных

Все первичные ключи — `UUID`, кроме `system_settings.key` (varchar). Все временные метки —
`timestamptz` (UTC). Enum-значения хранятся нативными PostgreSQL ENUM-типами.

## Таблицы

### Справочники

- **companies** — компании-клиенты (`slug` уникален, `settings` JSONB,
  `automation_enabled` bool default true).
- **chats** — чаты компании; уникальный `(channel, external_chat_id)`; индекс по
  `company_id`; `automation_enabled` bool default true.
- **departments** — отделы (`name` уникален, `head_employee_id` — отложенный FK).
- **employees** — сотрудники (`bitrix_user_id` уникален, `role`, `department_id`,
  `substitute_employee_id` self-FK, `timezone` по умолчанию `Europe/Moscow`).
- **categories / subcategories** — категории и подкатегории обращений;
  уникальный `(category_id, code)` у подкатегорий; у категории
  `automation_enabled` bool default true.
- **routing_rules** — правила маршрутизации: `(company?, category, subcategory?) →
  department → primary/backup employee`, `sla_minutes`, `priority`, `required_data`.

### Сообщения и события

- **raw_events** — входящие события; `idempotency_key` уникален; статус `EventStatus`;
  индексы по `status`, `channel`, `received_at`.
- **inbound_messages** — нормализованные входящие сообщения; уникальный
  `(channel, external_chat_id, external_message_id)`; индексы по `case_id`,
  `external_chat_id`, `(external_chat_id, processing_status)`;
  `processing_status` (`pending`, `buffered`, `classified`, `manual_review`, `filtered`).
- **message_templates** — шаблоны исходящих сообщений (`code` уникален).
- **outbound_messages** — исходящие сообщения (`idempotency_key` уникален).
- **outbox_messages** — outbox для надёжной доставки внешних вызовов;
  индекс `(status, next_attempt_at)`.

### Обращения

- **cases** — обращения; `status`, `message_class`, `category_id/subcategory_id`,
  `summary`, `required_data/missing_data`, `urgency`, `confidence` (check 0..1),
  `recommended_action`, `related_case_id`, `ai_output`, `classifier_version`,
  `bitrix_task_id` (уникален), `grouping_key`, SLA-времена; индексы по `company_id`,
  `status`, `bitrix_task_id`.
- **case_messages** — связь обращения и входящих сообщений (`message_id` уникален).
- **ai_runs** — прогоны LLM: `provider/model`, запрос (маскированный), ответ,
  распарсенный вывод, `is_valid`, `validation_errors`, `confidence`, токены, `latency_ms`.
- **manual_review_items** — очередь ручной проверки: `reason`, `status`,
  `proposed_payload`, `assigned_to/resolved_by`.

### Системное

- **system_settings** — настройки `key → value` (JSONB).
- **app_users** — пользователи веб-интерфейса: `username` (уникален),
  `password_hash` (PBKDF2), `role` (`admin`|`tracker`|`manager`), `employee_id`
  (nullable FK → employees, SET NULL), `is_active`.
- **audit_log** — журнал аудита (`actor_type`, `action`, `entity`, `details`, `ip_address`).

## ER-диаграмма

```mermaid
erDiagram
    companies ||--o{ chats : "has"
    companies ||--o{ routing_rules : "rules"
    companies ||--o{ cases : "has"
    departments ||--o{ employees : "has"
    departments ||--o{ categories : "has"
    departments ||--o{ routing_rules : "target"
    departments |o--o| employees : "head_employee"
    employees |o--o| employees : "substitute"
    categories ||--o{ subcategories : "has"
    categories ||--o{ routing_rules : "rules"
    subcategories ||--o{ routing_rules : "rules"
    employees ||--o{ routing_rules : "primary/backup"
    chats ||--o{ cases : "chat"
    categories ||--o{ cases : "classified"
    subcategories ||--o{ cases : "classified"
    cases ||--o| cases : "related"
    raw_events ||--o{ inbound_messages : "normalizes"
    cases ||--o{ inbound_messages : "groups"
    cases ||--o{ case_messages : "links"
    inbound_messages ||--o| case_messages : "message"
    raw_events ||--o{ ai_runs : "runs"
    cases ||--o{ ai_runs : "runs"
    cases ||--o{ manual_review_items : "review"
    raw_events ||--o{ manual_review_items : "review"
    employees ||--o{ manual_review_items : "assigned/resolved"
    employees ||--o{ app_users : "linked"
    cases ||--o{ outbound_messages : "sends"
```

## Ключевые ограничения

| Таблица | Ограничение |
| --- | --- |
| chats | UNIQUE (channel, external_chat_id) |
| subcategories | UNIQUE (category_id, code) |
| inbound_messages | UNIQUE (channel, external_chat_id, external_message_id) |
| raw_events / outbound_messages / outbox_messages | UNIQUE (idempotency_key) |
| cases | UNIQUE (bitrix_task_id); CHECK confidence ∈ [0,1] |
| employees | UNIQUE (bitrix_user_id) |
| categories / departments / message_templates | UNIQUE (code / name / code) |

Циклический FK `departments.head_employee_id → employees.id` и
`employees.department_id → departments.id` разрешён через `use_alter=True`
(в миграции — отложенный `op.create_foreign_key`).
