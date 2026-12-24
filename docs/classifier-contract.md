# Контракт классификатора (LLM)

Классификатор «понимает» сообщение (или пакет сообщений) клиента и возвращает строгий
JSON. Он не принимает решений о маршрутизации, не вызывает Битрикс24 и не отправляет
исходящие сообщения напрямую — он лишь создаёт кейс и (в режиме `auto`) outbox
`case.dispatch`, который исполняет action engine.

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

## Пакетный контракт (`BundleClassificationResult`)

Для пакета из N>1 сообщений одного чата LLM возвращает JSON-обёртку:

```json
{
  "requests": [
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
      "reason": "Явная просьба выставить счёт",
      "source_message_ids": ["msg_1", "msg_2"]
    }
  ]
}
```

- `requests` — непустой список; лишние поля запрещены (`extra="forbid"`).
- Каждый элемент — те же 12 полей + непустой уникальный список строк
  `source_message_ids` (external `message_id` из `current_messages`).
- Каждый `message_id` пакета входит **ровно в один** элемент; неизвестные,
  пропущенные и дублирующиеся id — ошибка валидации/repair.
- Один элемент = одно обращение (несколько сообщений одного запроса объединяются);
  несколько элементов = независимые запросы (несколько обращений/задач).
- Для одного сообщения `source_message_ids` не требуется: принимается как прежний
  одиночный объект из 12 полей, так и обёртка `{"requests":[...]}` с одним
  элементом и `source_message_ids=["<id>"]`.
- JSON Schema: `bundle_classification_json_schema()`; `OpenAICompatibleLLM`
  использует её и суффикс `BUNDLE_SYSTEM_PROMPT_SUFFIX`, когда `payload["bundle"]=true`.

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
   - обязательные данные: находится активное правило `routing_rules` по приоритету
     специфичности (компания+категория+подкатегория → компания+категория →
     глобальное+категория+подкатегория → глобальное+категория). Если правило есть —
     `required_data` как множество должен совпадать с `rule.required_data`. Если
     правила нет — `required_data` и `missing_data` должны быть `[]` (AI не выдумывает
     данные).
4. Для пакета (`validate_bundle`) дополнительно проверяется покрытие
   `source_message_ids`: все ожидаемые `message_id` покрыты ровно один раз; ошибки
   элементов префиксуются `requests[i].`. При ошибке выполняется одна repair-попытка
   с полным списком ошибок.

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
  `required_data` из активных правил (включая глобальные, или `[]`);
- последние до 10 сообщений этого чата (направление, автор, текст, цитата), не
  входящих в текущий пакет;
- до 10 обращений компании (`id`, `summary`, `status`, `category`) для `related_case_id`;
- `awaiting_case` — если в этом чате есть кейс в `awaiting_clarification`:
  `id`, `summary`, `category`, `subcategory`, `required_data`, `missing_data`,
  `urgency`, `confidence`, `recommended_action`, исходные сообщения кейса (до 10);
  при наличии цитаты на исходящее уточнение выбирается соответствующий кейс;
- `current_message` (первое/единственное сообщение для обратной совместимости) и
  `current_messages` — список сообщений пакета: `message_id`, автор, `timestamp`,
  текст, цитата, имена/типы вложений; `bundle_size`;
- `available_actions` (значения `RecommendedAction`), `available_statuses`
  (значения `CaseStatus`), `message_classes`.

## Маскирование

Перед отправкой в LLM и сохранением в `ai_runs.request_payload_masked` контекст
маскируется функцией `mask_context` (`app/services/classifier/masking.py`); исходные
сообщения в БД не изменяются. Маскируется **только свободный текст**:
`current_message.text`, текстовые поля `quote` (без `message_id`/`id`),
`current_messages[].text`, `recent_messages[].text`, `summary`/`reason` и тексты
`awaiting_case`/`related_cases`. Технические идентификаторы (`company.id`,
`message_id`, `source_message_ids`, `related_case_id`, `quote.message_id`,
`author.id`), коды категорий/подкатегорий, enum'ы, `required_data`/`missing_data` и
таймстемпы не маскируются — это предотвращает порчу ID цифровыми регулярками.
Общий рекурсивный хелпер `mask_payload` оставлен для произвольного JSON и в
классификаторе не используется.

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
  выполнена» (claim, ~0.92), спасибо/получили (informational), «как в прошлый раз»
  (ambiguous, ~0.45), дополнения/уточнения, выписка, акт, корректировочный документ,
  fallback — `task`/`prochee` (~0.8). `company_id` берётся из контекста;
  `required_data` — из правила (для `realizaciya/schet` — `amount`, `counterparty`,
  `basis`), остальные категории — пустые списки; `missing_data` вычисляется по тексту.
- **Пакет в StubLLM**: сообщения, похожие на продолжение предыдущего (начинаются с
  «сумма», «на », «за », «по договору», «договор», «дополнительно», «уточняю»,
  реквизиты/цифры), объединяются в предыдущий элемент; явные признаки нового запроса
  («также», «и ещё», «отдельно», «второй вопрос», «нужен ещё») дают отдельный элемент;
  для N>1 возвращается `{"requests": [...]}` с `source_message_ids`.
- **Ответ на уточнение (`awaiting_case`)**: `related_case_id` = id ожидающего кейса,
  `category/subcategory/required_data` из него, `missing_data` пересчитывается по
  совокупному тексту (исходные сообщения кейса + новые сообщения + `recent_messages`),
  `message_class=addition`, `confidence≈0.9`, `recommended_action=append_to_case`.
  Претензия/жалоба в awaiting-кейсе обрабатывается как `claim` (новая эскалация).
  Решение «missing_data пуст → создавать задачу» принимает сервис классификации, а не
  LLM.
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
| `test` | `case.status = classified`, аудит `classification_shadow`, manual review по confidence не создаётся, `case.dispatch` **не создаётся** (внешних действий нет) |
| `manual` | `case.status = error_manual_review`, `manual_review_item(reason=other)` с `proposed_payload` (mode, message_class, category, subcategory, confidence, recommended_action, classifier_reason); при выключенной автоматизации — `reason=automation_disabled`, `scope` (`global`/`company`/`chat`/`category`) |
| `auto` | автоматизация выключена → `error_manual_review` + `other` (`automation_disabled`, `scope`); иначе `confidence >= confidence_auto_threshold` → `classified` + outbox `case.dispatch` (`force_action=None`, `idempotency_key=case:<case_id>:dispatch`); иначе `error_manual_review` + `manual_review_item(reason=low_confidence)` с `confidence_band`: `medium` если `>= confidence_manual_threshold`, иначе `low` |

В `auto` при высоком confidence в `case.dispatch` отправляются любые действия,
включая `no_action` (action engine закроет информационный кейс аудитом
`case_closed_informational`, без задачи и без сообщения) и `escalate_human`
(например, `claim` уходит в `claim_high_risk` без задачи и без сообщения клиенту).

Для manual-review-кейсов `raw_event.status = manual_review`; для `classified` остаётся
`processed`. `inbound_messages.processing_status`: `classified` для классифицированных
сообщений и `manual_review` для попавших в ручную проверку.

### Ответ на уточнение и невалидный пакет

- Если элемент валидного пакета имеет `related_case_id`, указывающий на кейс этой
  компании в `awaiting_clarification`, новый кейс не создаётся: сообщения
  привязываются к родителю, обновляются его поля. При пустом `missing_data` создаётся
  `case.dispatch(force_action=create_task, idempotency_key=case:<parent_id>:dispatch:clarify:<message_id>)`
  и аудит `clarification_resolved`; иначе родитель остаётся
  `awaiting_clarification`, отправляется повторное уточнение с ключом
  `outbound:<parent_id>:clarification:<message_id>` и аудит
  `clarification_still_missing`.
- Если пакет невалиден после repair: один `case(error_manual_review, ai_output,
  classifier_version, first_message_at)`, к нему привязываются **все** сообщения
  пакета (`case_messages`, `inbound_message.case_id`, `processing_status=manual_review`),
  `manual_review_item(reason=invalid_ai_output)` с ошибками и `raw_output`, аудит
  `classification_invalid`.
- Для пакета один LLM-вызов (и одна repair-попытка) пишет `ai_runs` с
  `raw_event_id` первого сообщения; `case_id` заполняется первым созданным/обновлённым
  кейсом.

## Тестовая выборка и оценка

- `tests/fixtures/classification_samples.jsonl` — 48 синтетических примеров с полями
  `id`, `text`, `expected` (`message_class`, `category`, `subcategory`,
  `recommended_action`, опционально `missing_required`).
- `python -m app.scripts.evaluate_classifier --mode stub|real`: использует демо-компанию
  `romashka`, БД-справочники, `mask_context`, не создаёт кейсы/сообщения; печатает JSON-отчёт
  (accuracy по 4 полям, матрицы ошибок, калибровочные корзины `<0.70`, `0.70-0.90`,
  `>=0.90`, ошибки). Для `stub` требует accuracy ≥ 0.90 по классу и категории, иначе
  exit code 1. Для `real` нужны `LLM_API_KEY` и `LLM_MODEL`, иначе понятная ошибка.

## Причины ручной проверки (`ManualReviewReason`)

`low_confidence`, `invalid_ai_output`, `chat_not_found`, `company_inactive`,
`ambiguous_company`, `no_assignee`, `unclear_link`, `claim_high_risk`,
`integration_error`, `other`.
