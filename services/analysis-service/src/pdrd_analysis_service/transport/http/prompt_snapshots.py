# services/analysis-service/src/pdrd_analysis_service/transport/http/prompt_snapshots.py

"""Привязка внутреннего stage-запроса к снимку Gateway."""

from uuid import UUID

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from pdrd_analysis_service.application.prompt_catalog import (
    PROMPTS,
    catalog,
    use_prompt_snapshot,
)
from pdrd_analysis_service.infrastructure.vllm_runtime import VllmRuntime


def mount_prompt_snapshots(
    app: FastAPI, gateway_url: str, runtime: VllmRuntime | None
) -> None:
    """Добавляет внутренний каталог и ограниченный HTTP-загрузчик снимков."""

    @app.get("/internal/v1/prompt-catalog")
    async def prompt_catalog():
        """Отдаёт только версионированные инструкции из кода."""
        return catalog()

    @app.get("/internal/v1/vlm-runtime")
    async def vlm_runtime():
        """Сообщает Gateway fingerprint для внешнего кэша валидации ПЗ."""
        return {"identity": await runtime.cache_identity() if runtime else None}

    @app.middleware("http")
    async def stage_prompt_snapshot(request: Request, call_next):
        """Охватывает батчи, дочерние задачи, retry и ленивую локализацию."""
        reference = request.headers.get("x-pdrd-prompt-snapshot")
        eq_key = request.headers.get("x-pdrd-equipment-prompt-key")
        equipment = (
            eq_key
            and request.url.path == "/internal/v1/stages/equipment-document-vision"
        )
        if not reference and not equipment:
            return await call_next(request)
        try:
            if equipment:
                document_id = UUID(request.headers["x-pdrd-equipment-job"])
                headers = {"X-PDRD-Equipment-Prompt-Key": eq_key}
                required = {
                    key
                    for key in PROMPTS
                    if key.startswith("equipment.") or key == "system.retry"
                }
            else:
                document, token = reference.split(".", 1)
                document_id = UUID(document)
                headers = {"X-PDRD-Prompt-Token": token}
                # Архивные снимки предшествуют появлению читателя легенды.
                required = set(PROMPTS) - {"graphics.legend"}
            async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
                response = await client.get(
                    f"{gateway_url.rstrip('/')}/internal/v1/prompt-snapshots/{document_id}",
                    headers=headers,
                )
            payload = response.raise_for_status().json()
            texts = payload["texts"]
            digest = payload.get("digest")
            if not isinstance(texts, dict) or (
                (texts or not equipment)
                and (
                    not required.issubset(texts)
                    or (
                        "graphics.legend" in texts
                        and not isinstance(texts["graphics.legend"], str)
                    )
                    or any(not isinstance(texts[key], str) for key in required)
                )
            ):
                raise ValueError("Неполный снимок.")
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return JSONResponse(
                {
                    "detail": "Снимок промптов задания недоступен.",
                    "code": "prompt_snapshot_unavailable",
                },
                status_code=503,
            )
        if not texts:
            return await call_next(request)
        with use_prompt_snapshot(texts, digest=digest):
            return await call_next(request)
