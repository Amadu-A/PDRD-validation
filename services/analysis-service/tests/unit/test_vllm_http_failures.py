# services/analysis-service/tests/unit/test_vllm_http_failures.py

"""Коды отказов shared-vlm и Retry-After без раскрытия исходных документов."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pdrd_analysis_service.application.ports.vision_model import VisionModelError
from pdrd_analysis_service.infrastructure.vllm_diagnostics import provider_failure
from pdrd_analysis_service.infrastructure.vllm_runtime import RuntimeProfile

from .test_vllm_adapter import (
    FakeAsyncClient,
    _completion,
    _install_fake_client,
    _model,
)


@pytest.mark.parametrize(
    "status,code,retryable",
    [(503, "engine_unavailable", True), (400, "context_length_exceeded", False)],
)
async def test_provider_failure_carries_safe_code_and_retry_after(
    monkeypatch, status, code, retryable
):
    """Ошибка остаётся различимой, но тело с проектным текстом не попадает в сообщение."""
    _install_fake_client(monkeypatch)
    FakeAsyncClient.post_responses = [
        httpx.Response(
            status,
            request=httpx.Request("POST", "http://test"),
            json={"error": {"code": code, "message": "СЕКРЕТНЫЙ ТЕКСТ ПРОЕКТА"}},
            headers={"Retry-After": "5", "x-request-id": "req-1"},
        )
    ]
    with pytest.raises(VisionModelError) as failure:
        await _model(max_attempts=1).generate_json(
            prompt="Проект",
            schema={"type": "object"},
            num_predict=100,
            seed=1,
            stage="normative_check:4:probe1",
        )
    error = failure.value
    assert (
        error.status_code,
        error.error_code,
        error.retryable,
        error.retry_after_seconds,
    ) == (status, code, retryable, 5)
    assert "СЕКРЕТНЫЙ" not in str(error)
    assert error.metrics.attempt == 1 and error.metrics.prompt_eval_count is None


async def test_retry_after_is_honoured_and_failed_attempt_is_counted(monkeypatch):
    """Успех после временного отказа учитывает обе попытки, без реального ожидания теста."""
    _install_fake_client(monkeypatch, post_responses=[_completion(content="{}")])
    success = FakeAsyncClient.post_responses[0]
    FakeAsyncClient.post_responses = [
        httpx.Response(
            503,
            request=httpx.Request("POST", "http://test"),
            json={"error": {"code": "busy"}},
            headers={"Retry-After": "3"},
        ),
        success,
    ]
    waited = []

    async def sleep(seconds):
        """Фиксирует backoff, не замедляя мок-сценарий."""
        waited.append(seconds)

    monkeypatch.setattr(
        "pdrd_analysis_service.infrastructure.vllm.asyncio.sleep", sleep
    )
    result = await _model().generate_json(
        prompt="Проект",
        schema={"type": "object"},
        num_predict=100,
        seed=1,
        stage="check",
    )
    assert sum(waited) == 3 and result.metrics.attempt == 2
    assert result.metrics.prompt_eval_count is None


def test_provider_message_is_not_used_as_unbounded_error_code():
    """HTML proxy и сообщения с цитатами не подменяют безопасные метаданные."""
    for response in [
        httpx.Response(503, text="<html>proxy</html>"),
        httpx.Response(503, json={"error": {"code": "текст проекта"}}),
    ]:
        result = provider_failure(response)
        assert result.code == "" and result.retry_after == 0 and result.request_id == ""


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (
            "No compatible structured output backend was found. XGrammar rejected the constraint.",
            "unsupported_structured_output",
        ),
        ("Failed to transform json schema into a grammar", "invalid_json_schema"),
        ("Unsupported generation parameter temperature", "unsupported_parameter"),
        (
            "This model's maximum context length is 32768 tokens.",
            "context_length_exceeded",
        ),
        ("unrecognized detail", "provider_invalid_request"),
    ],
)
async def test_numeric_rejection_has_safe_diagnostics_without_retry(
    monkeypatch, caplog, message, reason
):
    """Числовой код не скрывает известную причину, а проектный текст не попадает в журнал."""
    _install_fake_client(monkeypatch)
    FakeAsyncClient.post_responses = [
        httpx.Response(
            400,
            request=httpx.Request("POST", "http://test"),
            json={
                "error": {
                    "code": 400,
                    "type": "BadRequestError",
                    "message": message + " ЛИЧНЫЙ-ТЕКСТ",
                }
            },
            headers={"X-Request-Id": "trace-123"},
        )
    ]
    with pytest.raises(VisionModelError) as caught:
        await _model(max_attempts=3).generate_json(
            prompt="СЕКРЕТНЫЙ ПРОМПТ",
            schema={"type": "object"},
            num_predict=128,
            seed=2,
            stage="normative_check:2:probe1",
            image_bytes=b"untrusted-image",
        )
    assert caught.value.reason_code == reason and caught.value.request_id == "trace-123"
    assert caught.value.error_code == "400" and not caught.value.retryable
    assert len(FakeAsyncClient.requests) == 1
    assert f'"reason_code":"{reason}"' in caplog.text
    assert '"page":2' in caplog.text and '"probe":1' in caplog.text
    assert '"prompt_digest":' in caplog.text and '"schema_digest":' in caplog.text
    assert all(
        value not in caplog.text + str(caught.value)
        for value in ("ЛИЧНЫЙ-ТЕКСТ", "СЕКРЕТНЫЙ ПРОМПТ", "untrusted-image")
    )


async def test_context_preflight_counts_template_image_and_output_reserve(monkeypatch):
    """Точный provider input плюс выходной резерв проверяются до генерации."""
    _install_fake_client(monkeypatch)
    model = _model()
    runtime = SimpleNamespace(
        profile=AsyncMock(return_value=RuntimeProfile("model", 100, "rev")),
        tokenize=AsyncMock(return_value=80),
    )
    model._runtime = runtime
    with pytest.raises(VisionModelError) as caught:
        await model.generate_json(
            prompt="Лист",
            schema={"type": "object"},
            num_predict=30,
            seed=1,
            stage="check",
            image_bytes=b"picture",
        )
    assert caught.value.reason_code == "context_length_exceeded"
    assert caught.value.metrics.prompt_eval_count == 80
    sent = runtime.tokenize.await_args.args[0]
    assert sent["messages"][0]["content"][1]["type"] == "image_url"
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}
    assert not FakeAsyncClient.requests
