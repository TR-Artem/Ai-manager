# Контракт классификатора (LLM)

Классификатор «понимает» сообщение клиента и возвращает строгий JSON. Он не принимает
решений о маршрутизации, не создаёт задачи в Битрикс24 и не отправляет исходящие
сообщения — это задачи следующих этапов.

> Актуальная версия промпта: `classifier_v1` (`app/services/classifier/prompts.py`).

## Строгий JSON-контракт вывода (12 полей ТЗ)

```json
{
  "message_class": "task",
  "company_id": "8f14e45f-ceea-467a-9f0b-6a1c8b2f9d10",
  "category": "realizaciya",
  "subcategory": "schet",
  "summary": "Клиент просит выставить счёт",
  "required_data": ["amount", "counterparty", "basis"],
  "missing_data": ["amount"],
  "urgency": "normal",
  "confidence": 0.93,
  "related_case_id": null,
  "recommended_action": "clarify_client",
  "reason": "Явная просьба выставить счёт, не хватает суммы"
}
```

Поля `related_case` из раннего черновика этапа 1 **удалено**: фактический контракт
использует `company_id`, `related_case_id` и `reason`.

### Поля

| Поле | Тип | Обязательное | Описание |
| --- | --- | --- | --- |
| `message_class` | enum `MessageClass` | да | класс обращения |
| `company_id` | string | да | UUID компании из контекста; должен точно совпадать со `str(company.id)` |
| `category` | string (code) | да | код активной категории из БД |
| `subcategory` | string (code) | да | код активной подкатегории выбранной категории |
| `summary` | string | да | непустая краткая выжимка обращения |
| `required_data` | string[] | да | обязательные данные; без дублей; должны совпадать с правилом (или быть `[]`) |
| `missing_data` | string[] | да | недостающие данные; без дублей; подмножество `required_data` |
| `urgency` | enum `Urgency` | да | срочность |
| `confidence` | number 0..1 | да | субъективная уверенность классификации (не `bool`, не строка) |
| `related_case_id` | string (UUID) \| null | да | `null` или id существующего `cases` той же компании |
| `recommended_action` | enum `RecommendedAction` | да | рекомендуемое действие |
| `reason` | string | да | непустое краткое обоснование для аудита |

Лишние поля запрещены (`extra="forbid"`). Все 12 полей обязательны.

### Enum-значения

- **`message_class`**: `task`, `consultation`, `clarification`, `addition`, `claim`,
  `informational`, `ambiguous`.
- **`recommended_action`**: `create_task`, `append_to_case`, `clarify_client`,
  `escalate_human`, `no_action`.
- **`urgency`**: `low`, `normal`, `high`, `critical`.

## JSON Schema для LLM

`app/schemas/classifier.py::classification_json_schema()` формирует схему для
`response_format`:

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": [
    "message_class", "company_id", "category", "subcategory", "summary",
    "required_data", "missing_data", "urgency", "confidence",
    "related_case_id", "recommended_action", "reason"
  ],
  "properties": {
    "message_class": {"type": "string", "enum": ["task", "consultation", "clarification", "addition", "claim", "informational", "ambiguous"]},
    "company_id": {"type": "string"},
    "category": {"type": "string"},
    "subcategory": {"type": "string"},
    "summary": {"type": "string"},
    "required_data": {"type": "array", "items": {"type": "string"}},
    "missing_data": {"type": "array", "items": {"type": "string"}},
    "urgency": {"type": "string", "enum": ["low", "normal", "high", "critical"]},
    "confidence": {"type": "number"},
    "related_case_id": {"type": ["string", "null"]},
    "recommended_action": {"type": "string", "enum": ["create_task", "append_to_case", "clarify_client", "escalate_human", "no_action"]},
    "reason": {"type": "string"}
  }
}
```

## Валидация (`app/services/classifier/validator.py`)

1. Сырой текст парсится как JSON-объект; иначе ошибка `invalid_json`.
2. Pydantic-модель `ClassificationResult`: все поля обязательны, `extra="forbid"`,
   enum-значения, `confidence` — конечное число (не `bool`) в `[0, 1]`, `summary` и
   `reason` непустые, массивы — списки строк без дублей, `missing_data ⊆ required_data`.
3. Бизнес-валидация по БД и компании сообщения:
   - `company_id == str(company.id)`;
   - `category` — активная категория; `subcategory` — активная подкатегория именно этой
     категории;
   - `related_case_id` (если не `null`) — существующий `cases` **той же** компании;
   - соответствие `message_class → recommended_action` (таблица ниже);
   - обязательные данные: находится активное правило `routing_rules` компании и
     категории: сначала точное совпадение `subcategory_id`, затем правило с
     `subcategory_id IS NULL`. Если правило есть — `required_data` как множество должен
     совпадать с `rule.required_data`. Если правила нет — `required_data` и
     `missing_data` должны быть `[]` (AI не выдумывает данные).

## Классы → действия

| `message_class` | Допустимые `recommended_action` |
| --- | --- |
| `task` | `create_task`, `clarify_client`, `escalate_human` |
| `consultation` | `create_task`, `clarify_client`, `escalate_human` |
| `clarification` | `append_to_case`, `escalate_human` |
| `addition` | `append_to_case`, `clarify_client`, `escalate_human` |
| `claim` | только `escalate_human` |
| `informational` | только `no_action` |
| `ambiguous` | `clarify_client`, `escalate_human` |

## Промпт и контекст

Системный промпт (`prompts.py`, `PROMPT_VERSION = "classifier_v1"`) задаёт роль
диспетчера и правила: не выполнять бухгалтерские операции и не давать налоговых или
бухгалтерских заключений, не придумывать категории/подкатегории/данные/SLA/сотрудников,
выбирать только из справочников, возвращать **только JSON** по схеме, для консультаций
не давать рекомендаций, высокорисковые темы и претензии → `claim` / `escalate_human`.

Пользовательский контекст (`app/services/classifier/context.py`) содержит:

- компанию (`id`, название, `slug`);
- справочник активных категорий/подкатегорий (`code`, `name`) и допустимые
  `required_data` из активных правил компании (или `[]`);
- последние до 10 сообщений этого чата (направление, автор, текст, цитата);
- до 10 обращений компании (`id`, `summary`, `status`, `category`) для `related_case_id`;
- текущее сообщение: автор, `timestamp`, текст, цитата, имена/типы вложений.

## Маскирование

Перед отправкой в LLM и сохранением в `ai_runs.request_payload_masked` строки
контекста маскируются (`app/services/classifier/masking.py`); исходные сообщения в БД
не изменяются:

| Данные | Маркер |
| --- | --- |
| банковский счёт (20 цифр) | `[MASKED_ACCOUNT]` |
| карта (16–19 цифр с пробелами/дефисами) | `[MASKED_CARD]` |
| телефон (`+7`/`7`/`8`, разделители) | `[MASKED_PHONE]` |
| паспорт (серия 4 + номер 6) | `[MASKED_PASSPORT]` |
| СНИЛС (`123-456-789 00`) | `[MASKED_SNILS]` |

## Адаптеры LLM и repair

Интерфейс `ClassifierLLM.classify(payload) -> LLMResponse` (сырой текст, usage, токены,
латентность):

- `OpenAICompatibleLLM` — `POST {LLM_BASE_URL}/chat/completions`,
  `Authorization: Bearer {LLM_API_KEY}`, `model=LLM_MODEL`, `temperature=LLM_TEMPERATURE`,
  `max_tokens=LLM_MAX_OUTPUT_TOKENS`, `messages=[system, user]`, `response_format` с
  JSON Schema (`strict: true`). Ошибки сети/таймаут/429/5xx → `LLMTransientError`;
  400/401/403/404 и отсутствие ключа/конфигурации → `LLMPermanentError`.
- `StubLLM` (`LLM_MODE=stub`, по умолчанию) — детерминированный, без сети, сценарии по
  ключевым словам: счёт/счет, УПД + «когда» (clarification), акт сверки, платёж/платеж,
  ЭДО/подписание документа, налог + вопрос (consultation), претензия/«почему не
  выполнена» (claim), спасибо/получили (informational), «как в прошлый раз» (ambiguous,
  ~0.45), дополнения/уточнения, выписка, акт, корректировочный документ, fallback —
  `task`/`prochee` (~0.8). `company_id` берётся из контекста; `required_data` — из
  правила (для `realizaciya/schet` — `amount`, `counterparty`, `basis`), остальные
  категории — пустые списки; `missing_data` вычисляется по тексту.
- `get_classifier_llm(settings)` выбирает адаптер по `LLM_MODE`.

При невалидном ответе (JSON/схема/бизнес-правила) выполняется **одна** repair-попытка:
LLM повторно вызывается с переданными ошибками валидации и требованием вернуть только
исправленный JSON. Каждый вызов пишется отдельной строкой в `ai_runs`.

Если после repair результат невалиден — создаётся `case(status=error_manual_review)`,
связываются `case_messages`/`inbound_message.case_id`, создаётся
`manual_review_item(reason=invalid_ai_output)` с `proposed_payload={errors, raw_output}`,
`raw_event.status=manual_review`, аудит `classification_invalid`; исключение не
пробрасывается (это не transient-ошибка, outbox помечается `sent`).

Транзиентные ошибки LLM пробрасываются — outbox делает retry/backoff, затем `dead` с
`case(error_manual_review)` и `manual_review_item(reason=integration_error)`.
`LLMPermanentError` сразу переводит outbox в `dead` с тем же `integration_error`.

## `ai_runs`

Каждый вызов LLM (включая repair) сохраняет:

`raw_event_id`, `case_id` (заполняется при создании case), `provider`, `model`,
`prompt_version`, `request_payload_masked`, `response_raw`, `parsed_output`, `is_valid`,
`validation_errors`, `confidence`, `latency_ms`, `input_tokens`, `output_tokens`.

## Режимы и пороги

Читаются из `system_settings` (при отсутствии — из конфигурации/`test`):

- `default_automation_mode`: `test` | `manual` | `auto` (по умолчанию `test`);
- `confidence_auto_threshold`: default `0.90` (`CONFIDENCE_AUTO_THRESHOLD`);
- `confidence_manual_threshold`: default `0.70` (`CONFIDENCE_MANUAL_THRESHOLD`).

| Режим | Поведение |
| --- | --- |
| `test` | `case.status = classified`, аудит `classification_shadow`, manual review по confidence не создаётся, внешних действий нет |
| `manual` | `case.status = error_manual_review`, `manual_review_item(reason=other)` с `proposed_payload` (mode, message_class, category, subcategory, confidence, recommended_action, reason) |
| `auto` | `confidence >= confidence_auto_threshold` → `classified`; иначе `error_manual_review` + `manual_review_item(reason=low_confidence)` с `confidence_band`: `medium` если `>= confidence_manual_threshold`, иначе `low` |

Для manual-review-кейсов `raw_event.status = manual_review`; для `classified` остаётся
`processed`. Создание задач в Битрикс24 и исходящие сообщения на этом этапе не
выполняются.

## Тестовая выборка и оценка

- `tests/fixtures/classification_samples.jsonl` — 48 синтетических примеров с полями
  `id`, `text`, `expected` (`message_class`, `category`, `subcategory`,
  `recommended_action`, опционально `missing_required`).
- `python -m app.scripts.evaluate_classifier --mode stub|real`: использует демо-компанию
  `romashka`, БД-справочники, не создаёт кейсы/сообщения; печатает JSON-отчёт
  (accuracy по 4 полям, матрицы ошибок, калибровочные корзины `<0.70`, `0.70-0.90`,
  `>=0.90`, ошибки). Для `stub` требует accuracy ≥ 0.90 по классу и категории, иначе
  exit code 1. Для `real` нужны `LLM_API_KEY` и `LLM_MODEL`, иначе понятная ошибка.

## Причины ручной проверки (`ManualReviewReason`)

`low_confidence`, `invalid_ai_output`, `chat_not_found`, `company_inactive`,
`ambiguous_company`, `no_assignee`, `unclear_link`, `claim_high_risk`,
`integration_error`, `other`.
