# services/analysis-service/src/pdrd_analysis_service/infrastructure/vllm_diagnostics.py

"""Классификация отказа без публикации полученного от провайдера текста."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import isfinite

import httpx

REASON_MESSAGES = {
    "context_length_exceeded": "Запрос и резерв ответа превышают контекстное окно модели.",
    "unsupported_structured_output": "Провайдер не поддерживает ограничения структурированного ответа.",
    "invalid_json_schema": "Провайдер отклонил JSON Schema структурированного ответа.",
    "chat_template_error": "Провайдер не смог применить шаблон диалога модели.",
    "multimodal_input_error": "Провайдер отклонил мультимодальный вход.",
    "unsupported_parameter": "Провайдер отклонил параметр генерации.",
    "model_not_found": "Запрошенный alias модели недоступен у провайдера.",
    "provider_overloaded": "Очередь провайдера переполнена.",
    "provider_unavailable": "Провайдер временно недоступен.",
    "provider_invalid_request": "Провайдер отклонил запрос.",
    "provider_unknown_error": "Провайдер вернул ошибку без распознанной причины.",
}
_PROVIDER_TERMS = re.compile(
    r"(?:[1-5][0-9]{2}|BadRequestError|NotFoundError|InternalServerError|"
    r"ValidationError|ServiceUnavailableError|RateLimitError|"
    r"context_length_exceeded|invalid_request(?:_error)?|engine_unavailable|busy|model_not_found)"
)


@dataclass(frozen=True, slots=True)
class ProviderFailure:
    """Служебные поля ответа и безопасная причина из закрытого словаря."""

    code: str
    provider_type: str
    request_id: str
    retry_after: float
    reason: str


def provider_failure(response: httpx.Response) -> ProviderFailure:
    """Читает сообщение только для классификации, сохраняя известные метаданные."""
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    error = payload.get("error", payload) if isinstance(payload, dict) else {}
    error = error if isinstance(error, dict) else {}
    code = str(error.get("code") or error.get("type") or "")
    provider_type = str(error.get("type") or "")
    request_id = response.headers.get("x-request-id", "")
    raw_delay = response.headers.get("Retry-After", "")
    try:
        delay = float(raw_delay)
    except ValueError:
        try:
            delay = (
                parsedate_to_datetime(raw_delay) - datetime.now(UTC)
            ).total_seconds()
        except (ValueError, TypeError, OverflowError):
            delay = 0.0
    reason = _reason(
        response.status_code,
        code,
        str(error.get("message", error.get("detail", "")))[:2048],
    )
    return ProviderFailure(
        code if _PROVIDER_TERMS.fullmatch(code) else "",
        provider_type if _PROVIDER_TERMS.fullmatch(provider_type) else "",
        request_id if re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", request_id) else "",
        max(0.0, min(60.0, delay)) if isfinite(delay) else 0.0,
        reason,
    )


def _reason(status: int, code: str, message: str) -> str:
    """Различает стабильные формулировки текущих OpenAI-compatible runtime."""
    text = message.lower()
    if code == "context_length_exceeded" or re.search(
        r"maximum context length|context (?:window|length).{0,45}exceed|"
        r"prompt.{0,50}(?:too long|longer than)|max_tokens.{0,32}too large",
        text,
    ):
        return "context_length_exceeded"
    if re.search(
        r"compatible structured output backend|features not supported by xgrammar|unsupported structured output",
        text,
    ):
        return "unsupported_structured_output"
    if re.search(r"json schema|json grammar|transform.+into a grammar", text):
        return "invalid_json_schema"
    if re.search(r"chat template|chat_template|jinja", text):
        return "chat_template_error"
    if re.search(
        r"multimodal|image[_ -]url|invalid image|image.{0,40}(?:token|size|limit)", text
    ):
        return "multimodal_input_error"
    if code == "model_not_found" or re.search(
        r"model.{0,80}(?:does not exist|not found)", text
    ):
        return "model_not_found"
    if re.search(
        r"unsupported (?:sampling |generation )?parameter|extra inputs are not permitted|unknown parameter",
        text,
    ):
        return "unsupported_parameter"
    if code in {"invalid_request_error", "invalid_request"}:
        return "provider_invalid_request"
    if status == 429:
        return "provider_overloaded"
    if status in {408, 425} or status >= 500:
        return "provider_unavailable"
    return (
        "provider_invalid_request" if 400 <= status < 500 else "provider_unknown_error"
    )
