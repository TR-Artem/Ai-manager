"""Адаптеры LLM-классификатора: интерфейс, OpenAI-compatible и stub."""

from __future__ import annotations

import json
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import Settings
from app.schemas.classifier import (
    bundle_classification_json_schema,
    classification_json_schema,
)
from app.services.classifier.prompts import (
    BUNDLE_SYSTEM_PROMPT_SUFFIX,
    SYSTEM_PROMPT,
    build_user_prompt,
)

logger = logging.getLogger("app.classifier.llm")


class LLMTransientError(Exception):
    """Временная ошибка LLM: сеть, таймаут, 429, 5xx."""


class LLMPermanentError(Exception):
    """Постоянная ошибка LLM: 400/401/403/404, отсутствие ключа/конфигурации."""


@dataclass
class LLMResponse:
    text: str
    raw: dict[str, Any] | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int | None = None


class ClassifierLLM(ABC):
    """Интерфейс LLM-адаптера."""

    provider: str
    model: str

    @abstractmethod
    def classify(self, payload: dict[str, Any]) -> LLMResponse:
        """Классифицировать сообщение и вернуть сырой текст ответа + метаданные."""


class OpenAICompatibleLLM(ClassifierLLM):
    """Адаптер OpenAI-compatible Chat Completions API с JSON Schema."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.provider = settings.LLM_PROVIDER
        self.model = settings.LLM_MODEL
        self.base_url = settings.LLM_BASE_URL
        self.api_key = settings.LLM_API_KEY
        self.timeout = settings.LLM_TIMEOUT_SECONDS
        self.temperature = settings.LLM_TEMPERATURE
        self.max_tokens = settings.LLM_MAX_OUTPUT_TOKENS

    def _validate_config(self) -> None:
        if not self.api_key or not self.api_key.strip():
            raise LLMPermanentError("LLM_API_KEY не задан для режима real")
        if not self.model or not self.model.strip():
            raise LLMPermanentError("LLM_MODEL не задан для режима real")
        if not self.base_url or not self.base_url.strip():
            raise LLMPermanentError("LLM_BASE_URL не задан для режима real")

    def classify(self, payload: dict[str, Any]) -> LLMResponse:
        self._validate_config()
        context = payload.get("context") or {}
        validation_errors = payload.get("validation_errors") or payload.get("repair_errors")
        bundle = bool(payload.get("bundle"))
        system_prompt = payload.get("system") or SYSTEM_PROMPT
        if bundle:
            system_prompt = f"{system_prompt}{BUNDLE_SYSTEM_PROMPT_SUFFIX}"
        user_prompt = build_user_prompt(context, validation_errors, bundle=bundle)
        schema = bundle_classification_json_schema() if bundle else classification_json_schema()
        schema_name = "bundle_classification_result" if bundle else "classification_result"
        request_body = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        started = time.perf_counter()
        try:
            response = httpx.post(
                url,
                json=request_body,
                headers=headers,
                timeout=self.timeout,
            )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            raise LLMTransientError(f"LLM временно недоступна: {exc}") from exc
        latency_ms = int(round((time.perf_counter() - started) * 1000))

        if response.status_code == 429 or response.status_code >= 500:
            raise LLMTransientError(f"LLM временно недоступна: HTTP {response.status_code}")
        if response.status_code >= 400:
            raise LLMPermanentError(f"LLM отклонила запрос: HTTP {response.status_code}")

        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMPermanentError("Некорректный формат ответа LLM") from exc
        if content is None:
            content = ""
        usage = data.get("usage") or {}
        return LLMResponse(
            text=str(content),
            raw=data,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            latency_ms=latency_ms,
        )


def _normalize_text(text: str) -> str:
    return text.lower().replace("ё", "е")


def _lookup_directory(
    context: dict[str, Any], category_code: str, subcategory_code: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    for category in context.get("categories") or []:
        if category.get("code") == category_code:
            for subcategory in category.get("subcategories") or []:
                if subcategory.get("code") == subcategory_code:
                    return category, subcategory
            return category, None
    return None, None


def _fallback_directory(context: dict[str, Any]) -> tuple[str, str]:
    categories = context.get("categories") or []
    for category in categories:
        if category.get("code") == "prochee":
            subcategories = category.get("subcategories") or []
            if subcategories:
                return "prochee", subcategories[0]["code"]
    if categories:
        category = categories[0]
        subcategories = category.get("subcategories") or []
        if subcategories:
            return category["code"], subcategories[0]["code"]
    return "prochee", "nestandartnye_obrashcheniya"


def _field_present(field_name: str, text_low: str, raw_text: str) -> bool:
    name = field_name.lower()
    if "amount" in name or "сумм" in name:
        return bool(re.search(r"\d", raw_text))
    if "counterparty" in name or "контрагент" in name:
        return any(
            marker in text_low
            for marker in ("ооо", "ип ", "ао ", "пао ", "контрагент", "покупател")
        )
    if "basis" in name or "основани" in name:
        return any(marker in text_low for marker in ("договор", "основани", "заказ", "соглашен"))
    return name in text_low


def _is_claim_text(low: str) -> bool:
    return any(
        marker in low
        for marker in ("претензи", "почему не выполн", "почему не сдела", "штраф", "жалоб")
    )


def _is_new_request_marker(low: str) -> bool:
    return any(
        marker in low
        for marker in (
            "также",
            "и еще",
            "отдельно",
            "второй вопрос",
            "нужен еще",
            "нужно еще",
            "еще один",
        )
    )


def _is_continuation_text(low: str, raw_text: str) -> bool:
    stripped = low.strip()
    starts = (
        "сумма",
        "на ",
        "за ",
        "по договору",
        "договор",
        "дополнительно",
        "уточняю",
        "контрагент",
        "основание",
        "итого",
        "№",
        "счет ",
        "счет,",
        "счет ",
        "счёт ",
    )
    if any(stripped.startswith(marker) for marker in starts):
        return True
    if re.fullmatch(r"[\d\s.,;:№\-()+]+", raw_text.strip()):
        return True
    if len(raw_text) <= 150 and re.search(r"\d", raw_text):
        markers = (
            "сумма",
            "контрагент",
            "договор",
            "ооо",
            "ип ",
            "основание",
            "№",
            "руб",
            "₽",
        )
        if any(marker in low for marker in markers):
            return True
    return False


class StubLLM(ClassifierLLM):
    """Детерминированная заглушка LLM без сетевых вызовов."""

    provider = "stub"
    model = "stub-deterministic-v1"

    def classify(self, payload: dict[str, Any]) -> LLMResponse:
        context = payload.get("context") or {}
        current = context.get("current_message") or {}
        messages = list(context.get("current_messages") or [current])
        if not messages:
            messages = [current]
        company_id = str((context.get("company") or {}).get("id") or "")

        if len(messages) == 1:
            result = self._classify_single(context, messages[0], company_id)
            data: dict[str, Any] = result
        else:
            data = {"requests": self._classify_bundle(context, messages, company_id)}
        text = json.dumps(data, ensure_ascii=False)
        return LLMResponse(
            text=text,
            raw={"content": text, "provider": self.provider, "model": self.model},
            input_tokens=max(1, len(json.dumps(context, ensure_ascii=False)) // 4),
            output_tokens=max(1, len(text) // 4),
            latency_ms=1,
        )

    def _classify_single(
        self,
        context: dict[str, Any],
        message: dict[str, Any],
        company_id: str,
    ) -> dict[str, Any]:
        raw_text = str(message.get("text") or "")
        low = _normalize_text(raw_text)
        awaiting = context.get("awaiting_case")
        if awaiting and not _is_claim_text(low):
            return self._classify_awaiting(context, awaiting, [message], company_id)
        return self._classify_text(context, raw_text, company_id)

    def _classify_bundle(
        self,
        context: dict[str, Any],
        messages: list[dict[str, Any]],
        company_id: str,
    ) -> list[dict[str, Any]]:
        awaiting = context.get("awaiting_case")
        combined_all = " ".join(str(message.get("text") or "") for message in messages)
        combined_all_low = _normalize_text(combined_all)
        has_new_request = any(
            _is_new_request_marker(_normalize_text(str(message.get("text") or "")))
            for message in messages
        )
        if awaiting and not _is_claim_text(combined_all_low) and not has_new_request:
            result = self._classify_awaiting(context, awaiting, messages, company_id)
            result["source_message_ids"] = [
                self._message_id(message, index) for index, message in enumerate(messages)
            ]
            return [result]

        groups: list[list[dict[str, Any]]] = []
        for message in messages:
            raw_text = str(message.get("text") or "")
            low = _normalize_text(raw_text).strip()
            if not groups:
                groups.append([message])
                continue
            if _is_new_request_marker(low):
                groups.append([message])
                continue
            if _is_continuation_text(low, raw_text):
                groups[-1].append(message)
            else:
                groups.append([message])

        requests: list[dict[str, Any]] = []
        for group in groups:
            combined_text = " ".join(str(message.get("text") or "") for message in group)
            result = self._classify_text(context, combined_text, company_id)
            result["source_message_ids"] = [
                self._message_id(message, index) for index, message in enumerate(group)
            ]
            requests.append(result)
        return requests

    @staticmethod
    def _message_id(message: dict[str, Any], index: int) -> str:
        value = message.get("message_id")
        if value is None or not str(value).strip():
            return f"msg_{index}"
        return str(value)

    def _classify_awaiting(
        self,
        context: dict[str, Any],
        awaiting: dict[str, Any],
        messages: list[dict[str, Any]],
        company_id: str,
    ) -> dict[str, Any]:
        texts: list[str] = []
        for source_message in awaiting.get("messages") or []:
            if isinstance(source_message, dict) and source_message.get("text"):
                texts.append(str(source_message["text"]))
        for message in messages:
            if message.get("text"):
                texts.append(str(message["text"]))
        for recent in context.get("recent_messages") or []:
            if isinstance(recent, dict) and recent.get("text"):
                texts.append(str(recent["text"]))
        combined_text = " \n ".join(texts)
        low = _normalize_text(combined_text)
        required_data = list(awaiting.get("required_data") or [])
        missing_data = [
            item for item in required_data if not _field_present(item, low, combined_text)
        ]
        category_code = awaiting.get("category")
        subcategory_code = awaiting.get("subcategory")
        category, subcategory = _lookup_directory(
            context, str(category_code or ""), str(subcategory_code or "")
        )
        if category is None or subcategory is None:
            category_code, subcategory_code = _fallback_directory(context)
            _, subcategory = _lookup_directory(context, category_code, subcategory_code)
        if not required_data and subcategory:
            required_data = list(subcategory.get("required_data") or [])
            missing_data = [
                item for item in required_data if not _field_present(item, low, combined_text)
            ]
        new_text = " ".join(str(message.get("text") or "") for message in messages).strip()
        short_new = new_text[:80]
        return {
            "message_class": "addition",
            "company_id": company_id,
            "category": category_code,
            "subcategory": subcategory_code,
            "summary": awaiting.get("summary") or "Ответ клиента на уточнение",
            "required_data": required_data,
            "missing_data": missing_data,
            "urgency": awaiting.get("urgency") or "normal",
            "confidence": 0.9,
            "related_case_id": awaiting.get("id"),
            "recommended_action": "append_to_case",
            "reason": f"Клиент ответил на уточнение: {short_new}",
        }

    def _classify_text(
        self,
        context: dict[str, Any],
        raw_text: str,
        company_id: str,
    ) -> dict[str, Any]:
        low = _normalize_text(raw_text)
        (
            message_class,
            category_code,
            subcategory_code,
            action,
            confidence,
            summary,
            reason,
            urgency,
        ) = self._decide(low, raw_text)

        category, subcategory = _lookup_directory(context, category_code, subcategory_code)
        if category is None or subcategory is None:
            category_code, subcategory_code = _fallback_directory(context)
            _, subcategory = _lookup_directory(context, category_code, subcategory_code)
        required_data = list((subcategory or {}).get("required_data") or [])
        missing_data = [item for item in required_data if not _field_present(item, low, raw_text)]
        if category_code == "realizaciya" and subcategory_code == "schet":
            if not required_data:
                required_data = ["amount", "counterparty", "basis"]
                missing_data = [
                    item for item in required_data if not _field_present(item, low, raw_text)
                ]
            if missing_data and action == "create_task":
                action = "clarify_client"
            summary = summary or "Клиент просит выставить счёт"
            reason = reason or "Явная просьба выставить счёт"

        return {
            "message_class": message_class,
            "company_id": company_id,
            "category": category_code,
            "subcategory": subcategory_code,
            "summary": summary,
            "required_data": required_data,
            "missing_data": missing_data,
            "urgency": urgency,
            "confidence": confidence,
            "related_case_id": None,
            "recommended_action": action,
            "reason": reason,
        }

    @staticmethod
    def _decide(low: str, raw_text: str) -> tuple[str, str, str, str, float, str, str, str]:
        # 1. Претензии и высокорисковые обращения.
        if any(
            marker in low
            for marker in ("претензи", "почему не выполн", "почему не сдела", "штраф", "жалоб")
        ):
            return (
                "claim",
                "prochee",
                "nestandartnye_obrashcheniya",
                "escalate_human",
                0.92,
                "Клиент предъявляет претензию",
                "Претензия или высокий риск — требуется ручная эскалация",
                "high",
            )

        # 2. Неоднозначные просьбы со ссылкой на прошлый опыт.
        if any(
            marker in low
            for marker in (
                "как в прошл",
                "как обычно",
                "как раньше",
                "как в прошлом",
                "сделайте как",
                "оформите как",
            )
        ):
            return (
                "ambiguous",
                "prochee",
                "nestandartnye_obrashcheniya",
                "escalate_human",
                0.45,
                "Неоднозначная просьба без достаточного контекста",
                "Ссылка на неизвестный контекст «как в прошлый раз»",
                "normal",
            )

        # 3. Уточнение по УПД.
        if "упд" in low and any(marker in low for marker in ("когда", "где", "статус", "что с")):
            return (
                "clarification",
                "realizaciya",
                "upd",
                "append_to_case",
                0.78,
                "Клиент уточняет статус УПД",
                "Уточняющий вопрос по УПД",
                "normal",
            )

        # 4. Дополнения к обращению.
        if any(
            marker in low for marker in ("дополнительно", "в дополнение", "дополняю", "добавьте к")
        ):
            return (
                "addition",
                "prochee",
                "nestandartnye_obrashcheniya",
                "append_to_case",
                0.80,
                "Дополнение к обращению",
                "Клиент дополняет ранее переданное обращение",
                "normal",
            )

        # 5. Уточнения по обращению.
        if any(marker in low for marker in ("уточняю", "уточнение")):
            return (
                "clarification",
                "prochee",
                "nestandartnye_obrashcheniya",
                "append_to_case",
                0.80,
                "Уточнение по обращению",
                "Клиент уточняет детали обращения",
                "normal",
            )

        # 6. Акты сверки.
        if "акт сверк" in low or "сверк" in low:
            if any(marker in low for marker in ("запрос", "запроси")):
                subcategory = "zapros"
                summary = "Клиент запрашивает акт сверки"
            elif "отправ" in low:
                subcategory = "otpravka"
                summary = "Клиент просит отправить акт сверки"
            elif "корректир" in low:
                subcategory = "korrektirovka"
                summary = "Клиент просит скорректировать акт сверки"
            else:
                subcategory = "podgotovka"
                summary = "Клиент запрашивает подготовку акта сверки"
            return (
                "task",
                "akty_sverki",
                subcategory,
                "create_task",
                0.90,
                summary,
                "Запрос акта сверки",
                "normal",
            )

        # 7. Банковские выписки.
        if "выписк" in low:
            return (
                "task",
                "kaznacheystvo",
                "vypiska",
                "create_task",
                0.90,
                "Клиент запрашивает банковскую выписку",
                "Запрос выписки по счёту",
                "normal",
            )

        # 8. Счета на оплату.
        if re.search(r"\bсчет\b", low):
            return (
                "task",
                "realizaciya",
                "schet",
                "create_task",
                0.93,
                "Клиент просит выставить счёт",
                "Явная просьба выставить счёт",
                "normal",
            )

        # 9. Платежи.
        if "платеж" in low:
            if "налог" in low:
                subcategory = "nalogovyy_platezh"
                summary = "Клиент просит подготовить налоговый платёж"
            elif "проверк" in low and "оплат" in low:
                subcategory = "proverka_oplaty"
                summary = "Клиент просит проверить оплату"
            else:
                subcategory = "platezh"
                summary = "Клиент просит подготовить платёж"
            return (
                "task",
                "kaznacheystvo",
                subcategory,
                "create_task",
                0.90,
                summary,
                "Запрос платежа",
                "normal",
            )

        # 10. ЭДО и подписание документов.
        is_signing = "подпис" in low or "подпиш" in low
        if "эдо" in low or (is_signing and "документ" in low):
            if "ошибк" in low:
                subcategory = "oshibka_dokumentooborota"
                summary = "Клиент сообщает об ошибке в ЭДО"
            elif is_signing:
                subcategory = "podpisanie"
                summary = "Клиент просит подписать документ в ЭДО"
            elif "получ" in low:
                subcategory = "poluchenie"
                summary = "Клиент просит получить документ в ЭДО"
            else:
                subcategory = "otpravka"
                summary = "Клиент просит отправить документы по ЭДО"
            return (
                "task",
                "edo",
                subcategory,
                "create_task",
                0.92,
                summary,
                "Обращение по электронному документообороту",
                "normal",
            )

        # 11. Прочие документы реализации.
        if re.search(r"\bакт\b", low):
            return (
                "task",
                "realizaciya",
                "akt",
                "create_task",
                0.90,
                "Клиент запрашивает акт",
                "Запрос акта реализации",
                "normal",
            )
        if "корректировочн" in low:
            return (
                "task",
                "realizaciya",
                "korrektirovochny_dokument",
                "create_task",
                0.90,
                "Клиент запрашивает корректировочный документ",
                "Запрос корректировочного документа",
                "normal",
            )

        # 12. Налоги: требования и консультации.
        if "налог" in low:
            if "требовани" in low:
                return (
                    "task",
                    "nalogi",
                    "trebovanie",
                    "create_task",
                    0.90,
                    "Пришло налоговое требование",
                    "Требование налогового органа",
                    "high",
                )
            if "декларац" in low:
                return (
                    "task",
                    "nalogi",
                    "deklaraciya",
                    "create_task",
                    0.88,
                    "Клиент просит подготовить налоговую декларацию",
                    "Запрос по налоговой декларации",
                    "normal",
                )
            if "?" in raw_text or any(
                marker in low
                for marker in (
                    "как ",
                    "какой",
                    "какая",
                    "какие",
                    "можно ли",
                    "нужно ли",
                    "подскаж",
                    "вопрос",
                    "разъясн",
                )
            ):
                return (
                    "consultation",
                    "konsultacii",
                    "nalogovye",
                    "create_task",
                    0.82,
                    "Клиент задаёт вопрос по налогам",
                    "Консультационный вопрос по налогам без рекомендаций",
                    "normal",
                )
            return (
                "task",
                "nalogi",
                "raschet",
                "create_task",
                0.85,
                "Налоговое обращение клиента",
                "Обращение по налогам",
                "normal",
            )

        # 13. Прочие консультации.
        if "консультац" in low:
            if "кадр" in low:
                subcategory = "kadrovye"
            elif "бухгалт" in low:
                subcategory = "buhgalterskie"
            elif "операц" in low:
                subcategory = "operacionnye"
            else:
                subcategory = "buhgalterskie"
            return (
                "consultation",
                "konsultacii",
                subcategory,
                "create_task",
                0.82,
                "Клиент просит консультацию",
                "Консультационный запрос",
                "normal",
            )

        # 14. Информационные сообщения и благодарности.
        greeting_only = re.sub(r"[^а-яa-z\s]", "", low).strip()
        if any(
            marker in low for marker in ("спасибо", "благодар", "получили", "принято", "понял")
        ) or greeting_only in {
            "здравствуйте",
            "привет",
            "добрый день",
            "доброе утро",
            "добрый вечер",
        }:
            return (
                "informational",
                "prochee",
                "nestandartnye_obrashcheniya",
                "no_action",
                0.95,
                "Информационное сообщение или благодарность",
                "Сообщение не требует действия",
                "low",
            )

        # 15. Fallback: прочее.
        return (
            "task",
            "prochee",
            "nestandartnye_obrashcheniya",
            "create_task",
            0.80,
            "Прочее обращение клиента",
            "Сообщение не подошло под типовые сценарии, отнесено в «Прочее»",
            "normal",
        )


def get_classifier_llm(settings: Settings) -> ClassifierLLM:
    """Фабрика LLM-адаптера по настройкам."""
    mode = (settings.LLM_MODE or "stub").strip().lower()
    if mode == "stub":
        return StubLLM()
    if mode == "real":
        return OpenAICompatibleLLM(settings)
    raise LLMPermanentError(f"Неизвестный LLM_MODE: {settings.LLM_MODE!r}")
