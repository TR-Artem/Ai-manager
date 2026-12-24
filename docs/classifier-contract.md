# Контракт классификатора (LLM)

> Код LLM на этапе 1 не реализуется — здесь фиксируется строгий JSON-контракт,
> по которому будет работать точка расширения классификатора.

## Вход

Текст сообщения + (опционально) контекст чата, цитируемое сообщение, имя автора.
Классификатор не принимает решений о маршрутизации — только «понимает» сообщение.

## Строгий JSON-контракт вывода

```json
{
  "message_class": "task",
  "category": "realizaciya",
  "subcategory": "schet",
  "confidence": 0.94,
  "required_data": ["amount", "counterparty", "basis"],
  "missing_data": ["amount"],
  "related_case": null,
  "recommended_action": "clarify_client",
  "summary": "Просят выставить счёт по договору №12"
}
```

## Поля

| Поле | Тип | Обязательное | Описание |
| --- | --- | --- | --- |
| `message_class` | enum `MessageClass` | да | класс обращения |
| `category` | string (code) | да | код категории |
| `subcategory` | string (code) | да | код подкатегории |
| `confidence` | float 0..1 | да | уверенность классификации |
| `required_data` | string[] | да | обязательные данные для категории |
| `missing_data` | string[] | да | недостающие данные |
| `related_case` | string \| null | да | ссылка на связанное обращение (внешний ID) |
| `recommended_action` | enum `RecommendedAction` | да | рекомендуемое действие |
| `summary` | string | да | краткая выжимка обращения |

## Enum-значения

- **`message_class`**: `task`, `consultation`, `clarification`, `addition`, `claim`,
  `informational`, `ambiguous`.
- **`recommended_action`**: `create_task`, `append_to_case`, `clarify_client`,
  `escalate_human`, `no_action`.

## Правила валидации

1. Все обязательные поля присутствуют и типизированы строго.
2. `confidence` — число в диапазоне `[0, 1]`.
3. `category` и `subcategory` должны существовать в справочнике (иначе → ручная проверка,
   причина `invalid_ai_output`).
4. Массивы `required_data`/`missing_data` — списки строк без дублей.
5. Некорректный/непарсируемый вывод → `ai_runs.is_valid = false`, обращение в ручную проверку.

## Классы → действия (по умолчанию)

| Класс | Действие |
| --- | --- |
| `task` | `create_task` (либо `clarify_client`, если не хватает данных) |
| `consultation` | `create_task` с пометкой консультации |
| `clarification` / `addition` | `append_to_case` (дополнить обращение) |
| `claim` | `escalate_human` (высокий риск) |
| `informational` | `no_action` |
| `ambiguous` | `escalate_human` |

## Пороги confidence и режимы

| Режим | Порог | Поведение |
| --- | --- | --- |
| `test` | — | всё логируется, ничего не создаётся (наблюдение) |
| `manual` | `confidence >= 0.70` | ниже порога → ручная проверка |
| `auto` | `confidence >= 0.90` | `0.70 ≤ c < 0.90` → ручная проверка; ниже 0.70 → ручная проверка |

Пороги берутся из `system_settings` / env (`CONFIDENCE_AUTO_THRESHOLD=0.90`,
`CONFIDENCE_MANUAL_THRESHOLD=0.70`).

## Причины ручной проверки (`ManualReviewReason`)

`low_confidence`, `invalid_ai_output`, `chat_not_found`, `company_inactive`,
`ambiguous_company`, `no_assignee`, `unclear_link`, `claim_high_risk`,
`integration_error`, `other`.
