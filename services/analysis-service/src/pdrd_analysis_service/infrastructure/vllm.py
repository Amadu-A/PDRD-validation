# services/analysis-service/src/pdrd_analysis_service/infrastructure/vllm.py

"""OpenAI-compatible adapter shared vLLM."""

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import replace
from hashlib import sha256
from typing import Any

import httpx

from pdrd_analysis_service.application.performance import current_profile
from pdrd_analysis_service.application.ports.vision_model import (
    VisionModelError,
    VisionModelOutputBudgetError,
)
from pdrd_analysis_service.application.prompt_catalog import (
    instruction,
    prompt_snapshot_digest,
)
from pdrd_analysis_service.application.vision_execution import current_vision_execution
from pdrd_analysis_service.domain.analysis import (
    GenerationMetrics,
    GenerationResult,
)
from pdrd_analysis_service.infrastructure.input_probe import capture_response
from pdrd_analysis_service.infrastructure.vllm_diagnostics import (
    REASON_MESSAGES,
    provider_failure,
)
from pdrd_analysis_service.infrastructure.vllm_runtime import (
    VllmRuntime,
    conservative_input_tokens,
)

logger = logging.getLogger(
    "uvicorn.error",
)

_RETRYABLE_HTTP_STATUSES = frozenset(
    {
        408,
        425,
        429,
        500,
        502,
        503,
        504,
    }
)

_SCHEMA_NAME_PATTERN = re.compile(
    r"[^A-Za-z0-9_-]+",
)


def completed_specification_fields(content: str) -> dict:
    """Читает лишь целиком завершённые поля верхнего объекта без ремонта JSON.

    Незавершённая строка, массив или объект не дополняется. Результат остаётся
    неполным чтением; строки далее проходят обычную предметную валидацию.
    """
    decoder, result, seen = json.JSONDecoder(), {}, set()
    text = content.lstrip()
    if not text.startswith("{"):
        return {}
    offset = 1
    while offset < len(text):
        offset += len(text[offset:]) - len(text[offset:].lstrip())
        try:
            key, end = decoder.raw_decode(text, offset)
            if not isinstance(key, str) or key in seen:
                return {}
            seen.add(key)
            offset = end + len(text[end:]) - len(text[end:].lstrip())
            if offset >= len(text) or text[offset] != ":":
                break
            offset += 1
            offset += len(text[offset:]) - len(text[offset:].lstrip())
            value, end = decoder.raw_decode(text, offset)
        except json.JSONDecodeError:
            break
        if key in {"specification_rows", "specification_notes"} and isinstance(
            value, list
        ):
            result[key] = value
        offset = end + len(text[end:]) - len(text[end:].lstrip())
        if offset >= len(text) or text[offset] != ",":
            break
        offset += 1
    return result


class VllmStructuredVisionModel:
    """Structured VLM client для shared resident vLLM."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        request_timeout_seconds: float,
        connect_timeout_seconds: float,
        health_timeout_seconds: float,
        max_attempts: int,
        retry_backoff_seconds: float,
        max_retry_num_predict: int,
        runtime: VllmRuntime | None = None,
        enable_thinking: bool | None = False,
    ) -> None:
        """Сохраняет stable logical vLLM contract."""
        self._base_url = base_url.rstrip(
            "/",
        )

        self._model = model

        self._request_timeout_seconds = request_timeout_seconds

        self._connect_timeout_seconds = connect_timeout_seconds

        self._health_timeout_seconds = health_timeout_seconds

        self._max_attempts = max_attempts

        self._retry_backoff_seconds = retry_backoff_seconds

        self._max_retry_num_predict = max_retry_num_predict
        self._max_model_len: int | None = None
        self._runtime = runtime
        self._enable_thinking = enable_thinking

    async def generate_json(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        num_predict: int,
        seed: int,
        stage: str,
        image_bytes: bytes | None = None,
    ) -> GenerationResult:
        """Вызывает OpenAI-compatible structured chat completion."""
        attempt_num_predict = min(
            num_predict,
            self._max_retry_num_predict,
        )

        last_content = ""
        attempt_metrics: list[GenerationMetrics] = []
        runtime = await self._runtime.profile() if self._runtime is not None else None
        context_limit = (
            runtime.context_limit if runtime is not None else self._max_model_len
        )

        for attempt in range(
            1,
            self._max_attempts + 1,
        ):
            attempt_prompt = self._attempt_prompt(
                prompt=prompt,
                attempt=attempt,
            )

            request_payload = self._request_payload(
                prompt=attempt_prompt,
                schema=schema,
                num_predict=attempt_num_predict,
                seed=seed + attempt,
                stage=stage,
                image_bytes=image_bytes,
            )

            request_bytes = len(
                json.dumps(
                    request_payload, ensure_ascii=False, separators=(",", ":")
                ).encode()
            )
            estimated_tokens = conservative_input_tokens(attempt_prompt, image_bytes)
            input_tokens = None
            if (
                self._runtime is not None
                and context_limit is not None
                and (
                    estimated_tokens >= 32768
                    or estimated_tokens + attempt_num_predict > context_limit
                )
            ):
                input_tokens = await self._runtime.tokenize(request_payload)
            checked_tokens = estimated_tokens if input_tokens is None else input_tokens
            logger.info(
                (
                    "[VLM:%s] START provider=vllm attempt=%s max_tokens=%s image=%s prompt_chars=%s request_bytes=%s"
                ),
                stage,
                attempt,
                attempt_num_predict,
                image_bytes is not None,
                len(attempt_prompt),
                request_bytes,
            )

            started_at = time.perf_counter()

            def record_failure(
                reason: str,
                attempt=attempt,
                budget=attempt_num_predict,
                started=started_at,
                input_tokens=input_tokens,
                *,
                sent: bool = True,
            ) -> GenerationMetrics:
                """Учитывает время и запрос; неизвестный расход GPU остаётся неизвестным."""
                attempt_metrics.append(
                    GenerationMetrics(
                        attempt if sent else attempt - 1,
                        reason,
                        budget,
                        round((time.perf_counter() - started) * 1000, 2),
                        0.0,
                        input_tokens,
                        None,
                        0,
                        0,
                    )
                )
                return self._combined_metrics(attempt_metrics)

            def log_failure(
                reason,
                status_code,
                *,
                provider=None,
                budget=attempt_num_predict,
                prompt_text=attempt_prompt,
                byte_count=request_bytes,
                token_count=checked_tokens,
                exact=input_tokens is not None,
            ):
                """Публикует идентификаторы и размеры, исключая содержание материалов."""
                profile = current_profile.get()
                execution = current_vision_execution.get()
                page = re.match(r"^[^:]+:(\d+)(?=:|$)", stage)
                probe = re.search(r":probe(\d+)", stage)
                logger.warning(
                    "vlm_failure %s",
                    json.dumps(
                        {
                            "document_id": profile.document_id
                            if profile
                            else execution.job_key
                            if execution
                            else None,
                            "job_id": None,
                            "stage": stage,
                            "page": profile.page
                            if profile
                            else int(page[1])
                            if page
                            else None,
                            "probe": int(probe[1]) if probe else None,
                            "model_alias": self._model,
                            "physical_model": runtime.physical_model
                            if runtime
                            else None,
                            "status": status_code,
                            "reason_code": reason,
                            "provider_type": provider.provider_type
                            if provider
                            else None,
                            "provider_code": provider.code if provider else None,
                            "request_id": provider.request_id if provider else None,
                            "request_bytes": byte_count,
                            "input_tokens": token_count,
                            "token_count_method": "provider"
                            if exact
                            else "conservative_estimate",
                            "model_context": context_limit,
                            "reserved_output_tokens": budget,
                            "image_count": int(image_bytes is not None),
                            "image_bytes": len(image_bytes or b""),
                            "prompt_digest": sha256(prompt_text.encode()).hexdigest(),
                            "schema_digest": sha256(
                                json.dumps(
                                    schema, ensure_ascii=False, sort_keys=True
                                ).encode()
                            ).hexdigest(),
                            "snapshot_digest": prompt_snapshot_digest(),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )

            if (
                context_limit is not None
                and checked_tokens + attempt_num_predict > context_limit
            ):
                reason = "context_length_exceeded"
                log_failure(reason, 400)
                raise VisionModelError(
                    f"{REASON_MESSAGES[reason]} {checked_tokens} + {attempt_num_predict} > {context_limit}."
                    + (
                        " Подсчёт входа приблизительный."
                        if input_tokens is None
                        else ""
                    ),
                    metrics=record_failure(reason, sent=False),
                    status_code=400,
                    error_code=reason,
                    reason_code=reason,
                )

            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(
                        self._request_timeout_seconds,
                        connect=(self._connect_timeout_seconds),
                    ),
                ) as client:
                    response = await client.post(
                        (f"{self._base_url}/chat/completions"),
                        json=request_payload,
                    )

                    capture_response(
                        response,
                        stage=stage,
                        attempt=attempt,
                        estimate=estimated_tokens,
                        counted=input_tokens,
                        limit=context_limit,
                    )
                    response.raise_for_status()

            except httpx.HTTPStatusError as error:
                failure = provider_failure(error.response)
                status_code = error.response.status_code
                log_failure(failure.reason, status_code, provider=failure)
                provider_error = VisionModelError(
                    f"{REASON_MESSAGES[failure.reason]} Этап {stage}, HTTP {status_code}."
                    + (f" Запрос {failure.request_id}." if failure.request_id else ""),
                    metrics=record_failure(failure.reason),
                    status_code=status_code,
                    error_code=failure.code or failure.reason,
                    reason_code=failure.reason,
                    request_id=failure.request_id,
                    retry_after_seconds=failure.retry_after,
                )
                if provider_error.retryable and self._can_retry_transport_error(
                    attempt=attempt,
                    status_code=(error.response.status_code),
                ):
                    logger.warning(
                        (
                            "[VLM:%s] RETRY "
                            "provider=vllm attempt=%s "
                            "reason=http_status status=%s"
                        ),
                        stage,
                        attempt,
                        error.response.status_code,
                    )

                    await self._retry_delay(
                        attempt=attempt,
                        retry_after_seconds=failure.retry_after,
                    )

                    continue

                raise provider_error from None

            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
            ) as error:
                log_failure("provider_unavailable", None)
                failure_metrics = record_failure("provider_unavailable")
                if attempt < self._max_attempts:
                    logger.warning(
                        (
                            "[VLM:%s] RETRY "
                            "provider=vllm attempt=%s "
                            "reason=transport "
                            "error_type=%s"
                        ),
                        stage,
                        attempt,
                        type(
                            error,
                        ).__name__,
                    )

                    await self._retry_delay(
                        attempt=attempt,
                    )

                    continue

                raise VisionModelError(
                    (
                        f"Не удалось обратиться к shared-vlm на этапе {stage}: {type(error).__name__}"
                    ),
                    metrics=failure_metrics,
                    status_code=503,
                    reason_code="provider_unavailable",
                ) from None

            except httpx.HTTPError as error:
                log_failure("provider_unknown_error", None)
                failure_metrics = record_failure("provider_unknown_error")
                raise VisionModelError(
                    (
                        f"Не удалось обратиться к shared-vlm на этапе {stage}: {type(error).__name__}"
                    ),
                    metrics=failure_metrics,
                    reason_code="provider_unknown_error",
                ) from None

            total_duration_ms = round(
                (time.perf_counter() - started_at) * 1000,
                2,
            )

            try:
                response_payload = response.json()

            except ValueError as error:
                failure_metrics = record_failure("invalid_http_json")
                if attempt < self._max_attempts:
                    logger.warning(
                        (
                            "[VLM:%s] RETRY "
                            "provider=vllm attempt=%s "
                            "reason=invalid_http_json"
                        ),
                        stage,
                        attempt,
                    )

                    await self._retry_delay(
                        attempt=attempt,
                    )

                    continue

                raise VisionModelError(
                    (f"shared-vlm вернул не-JSON HTTP-ответ на этапе {stage}."),
                    metrics=failure_metrics,
                ) from error

            try:
                (
                    last_content,
                    finish_reason,
                    thinking,
                    prompt_tokens,
                    completion_tokens,
                ) = self._parse_completion(
                    response_payload,
                )

            except ValueError as error:
                failure_metrics = record_failure("invalid_completion_payload")
                if attempt < self._max_attempts:
                    logger.warning(
                        (
                            "[VLM:%s] RETRY "
                            "provider=vllm attempt=%s "
                            "reason="
                            "invalid_completion_payload"
                        ),
                        stage,
                        attempt,
                    )

                    await self._retry_delay(
                        attempt=attempt,
                    )

                    continue

                raise VisionModelError(
                    (
                        "shared-vlm вернул "
                        "некорректный completion payload "
                        f"на этапе {stage}."
                    ),
                    metrics=failure_metrics,
                ) from error

            metrics = GenerationMetrics(
                attempt=attempt,
                done_reason=finish_reason,
                requested_num_predict=(attempt_num_predict),
                total_duration_ms=(total_duration_ms),
                load_duration_ms=0.0,
                prompt_eval_count=(prompt_tokens),
                eval_count=(completion_tokens),
                content_length=len(
                    last_content,
                ),
                thinking_length=len(
                    thinking,
                ),
            )
            attempt_metrics.append(metrics)

            logger.info(
                (
                    "[VLM:%s] DONE "
                    "provider=vllm attempt=%s "
                    "reason=%s prompt_tokens=%s "
                    "output_tokens=%s "
                    "content_chars=%s "
                    "thinking_chars=%s "
                    "total_ms=%s"
                ),
                stage,
                attempt,
                metrics.done_reason,
                metrics.prompt_eval_count,
                metrics.eval_count,
                metrics.content_length,
                metrics.thinking_length,
                metrics.total_duration_ms,
            )

            try:
                if finish_reason == "length":
                    raise json.JSONDecodeError(
                        "Ответ достиг предела вывода", last_content, len(last_content)
                    )
                parsed = json.loads(
                    last_content,
                )

            except json.JSONDecodeError as error:
                if finish_reason == "length":
                    retry_limit = self._max_retry_num_predict
                    if context_limit is not None and prompt_tokens is not None:
                        retry_limit = min(
                            retry_limit,
                            max(0, context_limit - prompt_tokens - 512),
                        )
                    next_num_predict = min(
                        attempt_num_predict * 2,
                        retry_limit,
                    )

                    if (
                        attempt >= self._max_attempts
                        or next_num_predict <= attempt_num_predict
                        or (
                            stage.startswith("page_understanding:")
                            and ":recovery:" not in stage
                            and "document_facts" in schema.get("properties", {})
                            and "equipment_identities" in schema.get("properties", {})
                        )
                    ):
                        raise VisionModelOutputBudgetError(
                            (
                                "shared-vlm исчерпал "
                                "output budget "
                                f"на этапе {stage}: "
                                "max_tokens="
                                f"{attempt_num_predict}, "
                                "prompt_tokens="
                                f"{prompt_tokens}, "
                                "output_tokens="
                                f"{completion_tokens}. "
                                "Повтор с тем же output "
                                "budget запрещён."
                            ),
                            metrics=self._combined_metrics(attempt_metrics),
                            completed_fields=completed_specification_fields(
                                last_content
                            )
                            if stage.startswith("page_understanding:")
                            and "specification_rows" in schema.get("properties", {})
                            else None,
                        ) from error

                    logger.warning(
                        (
                            "[VLM:%s] RETRY "
                            "provider=vllm attempt=%s "
                            "reason=output_limit "
                            "current_max_tokens=%s "
                            "next_max_tokens=%s"
                        ),
                        stage,
                        attempt,
                        attempt_num_predict,
                        next_num_predict,
                    )

                    attempt_num_predict = next_num_predict

                    await self._retry_delay(
                        attempt=attempt,
                    )

                    continue

                if attempt < self._max_attempts:
                    logger.warning(
                        (
                            "[VLM:%s] RETRY "
                            "provider=vllm attempt=%s "
                            "reason=malformed_json"
                        ),
                        stage,
                        attempt,
                    )

                    await self._retry_delay(
                        attempt=attempt,
                    )

                    continue

                raise VisionModelError(
                    (f"shared-vlm не сформировал корректный JSON на этапе {stage}. "),
                    metrics=self._combined_metrics(attempt_metrics),
                ) from error

            if not isinstance(
                parsed,
                dict,
            ):
                raise VisionModelError(
                    ("Structured shared-vlm вернул JSON не объектного типа."),
                    metrics=self._combined_metrics(attempt_metrics),
                )

            return GenerationResult(
                payload=parsed,
                metrics=self._combined_metrics(attempt_metrics),
            )

        raise VisionModelError(
            (f"Не удалось получить structured JSON от shared-vlm на этапе {stage}."),
        )

    async def is_ready(
        self,
    ) -> bool:
        """Проверяет health и наличие stable logical model alias."""
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(
                    self._health_timeout_seconds,
                    connect=(self._health_timeout_seconds),
                ),
            ) as client:
                health_response = await client.get(
                    self._health_url(),
                )

                health_response.raise_for_status()

                models_response = await client.get(
                    (f"{self._base_url}/models"),
                )

                models_response.raise_for_status()

        except httpx.HTTPError:
            return False

        try:
            payload = models_response.json()

        except ValueError:
            return False

        self._max_model_len = None
        models = payload.get(
            "data",
            [],
        )

        if not isinstance(
            models,
            list,
        ):
            return False

        for item in models:
            if isinstance(item, dict) and str(item.get("id", "")) == self._model:
                length = self._optional_int(item.get("max_model_len"))
                self._max_model_len = (
                    length if length is not None and length > 0 else None
                )
        return any(
            (
                isinstance(
                    item,
                    dict,
                )
                and str(
                    item.get(
                        "id",
                        "",
                    )
                )
                == self._model
            )
            for item in models
        )

    @staticmethod
    def _combined_metrics(attempts: list[GenerationMetrics]) -> GenerationMetrics:
        """Считает затраты всех полученных ответов, включая неудачные JSON/length попытки."""

        def total(field):
            """Не подменяет неизвестный token usage нулём."""
            values = [getattr(item, field) for item in attempts]
            return None if any(value is None for value in values) else sum(values)

        return replace(
            attempts[-1],
            requested_num_predict=total("requested_num_predict"),
            total_duration_ms=total("total_duration_ms"),
            load_duration_ms=total("load_duration_ms"),
            prompt_eval_count=total("prompt_eval_count"),
            eval_count=total("eval_count"),
            content_length=total("content_length"),
            thinking_length=total("thinking_length"),
        )

    def _request_payload(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        num_predict: int,
        seed: int,
        stage: str,
        image_bytes: bytes | None,
    ) -> dict[str, Any]:
        """Строит OpenAI-compatible request без physical GPU details."""
        content: (
            str
            | list[
                dict[
                    str,
                    Any,
                ]
            ]
        )

        if image_bytes is None:
            content = prompt

        else:
            content = [
                {
                    "type": "text",
                    "text": prompt,
                },
                {
                    "type": "image_url",
                    "image_url": {
                        "url": (
                            self._image_data_url(
                                image_bytes,
                            )
                        ),
                    },
                },
            ]

        return {
            "model": self._model,
            "messages": [
                {
                    "role": "user",
                    "content": content,
                }
            ],
            "temperature": 0.0,
            "seed": seed,
            "max_tokens": num_predict,
            "stream": False,
            **(
                {"chat_template_kwargs": {"enable_thinking": self._enable_thinking}}
                if self._enable_thinking is not None
                else {}
            ),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": (
                        self._schema_name(
                            stage,
                        )
                    ),
                    "strict": True,
                    "schema": schema,
                },
            },
        }

    @staticmethod
    def _attempt_prompt(
        *,
        prompt: str,
        attempt: int,
    ) -> str:
        """Добавляет corrective instruction только для retry."""
        if attempt <= 1:
            return prompt

        return prompt + instruction("system.retry")

    @staticmethod
    def _parse_completion(
        payload: Any,
    ) -> tuple[
        str,
        str | None,
        str,
        int | None,
        int | None,
    ]:
        """Извлекает content и usage из OpenAI-compatible response."""
        if not isinstance(
            payload,
            dict,
        ):
            raise ValueError(
                ("response payload должен быть object"),
            )

        choices = payload.get(
            "choices",
        )

        if (
            not isinstance(
                choices,
                list,
            )
            or not choices
        ):
            raise ValueError(
                ("response не содержит choices"),
            )

        choice = choices[0]

        if not isinstance(
            choice,
            dict,
        ):
            raise ValueError(
                "choice должен быть object",
            )

        message = choice.get(
            "message",
        )

        if not isinstance(
            message,
            dict,
        ):
            raise ValueError(
                ("choice.message должен быть object"),
            )

        content = message.get(
            "content",
        )

        if not isinstance(
            content,
            str,
        ):
            raise ValueError(
                ("choice.message.content должен быть string"),
            )

        reasoning = message.get(
            "reasoning",
        )

        thinking = (
            reasoning
            if isinstance(
                reasoning,
                str,
            )
            else ""
        )

        usage = payload.get(
            "usage",
        )

        if not isinstance(
            usage,
            dict,
        ):
            usage = {}

        return (
            content,
            (
                str(
                    choice.get(
                        "finish_reason",
                    )
                )
                if choice.get(
                    "finish_reason",
                )
                is not None
                else None
            ),
            thinking,
            VllmStructuredVisionModel._optional_int(
                usage.get(
                    "prompt_tokens",
                )
            ),
            VllmStructuredVisionModel._optional_int(
                usage.get(
                    "completion_tokens",
                )
            ),
        )

    def _can_retry_transport_error(
        self,
        *,
        attempt: int,
        status_code: int,
    ) -> bool:
        """Разрешает bounded retry только transient HTTP ошибок."""
        return attempt < self._max_attempts and status_code in _RETRYABLE_HTTP_STATUSES

    async def _retry_delay(
        self,
        *,
        attempt: int,
        retry_after_seconds: float = 0,
    ) -> None:
        """Даёт shared queue короткое bounded окно для освобождения."""
        remaining = min(
            60.0, max(self._retry_backoff_seconds * attempt, retry_after_seconds)
        )
        while remaining > 0:
            execution = current_vision_execution.get()
            if execution is not None:
                await execution.checkpoint()
            interval = min(1.0, remaining)
            await asyncio.sleep(interval)
            remaining -= interval
        execution = current_vision_execution.get()
        if execution is not None:
            await execution.checkpoint()

    def _health_url(
        self,
    ) -> str:
        """Строит root /health из stable /v1 endpoint."""
        if self._base_url.endswith(
            "/v1",
        ):
            return self._base_url[:-3] + "/health"

        return self._base_url + "/health"

    @staticmethod
    def _schema_name(
        stage: str,
    ) -> str:
        """Формирует допустимое имя response_format schema."""
        suffix = _SCHEMA_NAME_PATTERN.sub(
            "_",
            stage,
        ).strip(
            "_",
        )

        if not suffix:
            suffix = "generation"

        return (f"pdrd_{suffix}")[:64]

    @staticmethod
    def _image_data_url(
        image_bytes: bytes,
    ) -> str:
        """Кодирует supported image как data URI."""
        mime_type = "image/png"

        if image_bytes.startswith(
            b"\xff\xd8\xff",
        ):
            mime_type = "image/jpeg"

        elif (
            image_bytes.startswith(
                b"RIFF",
            )
            and image_bytes[8:12] == b"WEBP"
        ):
            mime_type = "image/webp"

        encoded = base64.b64encode(
            image_bytes,
        ).decode(
            "ascii",
        )

        return f"data:{mime_type};base64,{encoded}"

    @staticmethod
    def _optional_int(
        value: Any,
    ) -> int | None:
        """Нормализует token counters."""
        if isinstance(
            value,
            bool,
        ):
            return None

        try:
            return int(
                value,
            )

        except (
            TypeError,
            ValueError,
        ):
            return None
