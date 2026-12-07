# services/api-gateway/src/pdrd_api_gateway/transport/http/routers/session_prompts.py

"""API сессионных инструкций и закрытая выдача снимков исполнения."""

import json
import re
from secrets import compare_digest
from time import time
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from pdrd_api_gateway.domain.prompt_snapshot import freeze_prompts, read_snapshot
from pdrd_api_gateway.infrastructure.session_prompts import (
    PromptStateUnavailable,
    SessionPrompts,
)
from pdrd_api_gateway.transport.http.dependencies import get_container

router = APIRouter(tags=["session-prompts"])
_PREFIX = "/api/v1/session/prompts"
_LIMIT = 48_000
_BODY_LIMIT = 1024 * 1024
_TOKEN = re.compile(r"[a-f0-9]{64}")


async def _session(request: Request):
    """Принимает только проверенную cookie. Роль и раздел не участвуют."""
    service = request.app.state.session_prompts
    authorizer = request.app.state.identity_authorizer
    if authorizer is None:
        raise HTTPException(401, "Требуется вход.")
    denial = await authorizer.authenticate_if_present(request)
    identity = getattr(request.state, "verified_identity", None)
    if denial is not None:
        raise HTTPException(denial.status_code, "Не удалось подтвердить сессию.")
    if identity is None:
        raise HTTPException(401, "Требуется вход.")
    if (
        service is None
        or identity.session_id is None
        or identity.session_expires_at <= time()
    ):
        raise HTTPException(503, "Сессионный редактор недоступен.")
    if request.method not in {"GET", "HEAD"}:
        csrf = request.headers.get("x-csrf-token", "")
        if (
            authorizer.origin_denial(request)
            or not identity.csrf_token
            or not compare_digest(csrf.encode(), identity.csrf_token.encode())
        ):
            raise HTTPException(403, "Проверка Origin или CSRF не пройдена.")
    return service, identity


async def snapshot_for_submission(request: Request) -> str | None:
    """Закрепляет один согласованный набор текстов перед публикацией задания."""
    service: SessionPrompts | None = request.app.state.session_prompts
    if service is None:
        return None
    identity = getattr(request.state, "verified_identity", None)
    try:
        rows = await service.catalog()
        texts = {}
        if identity is not None:
            if identity.session_id is None or identity.session_expires_at <= time():
                raise PromptStateUnavailable(
                    "Не удалось подтвердить срок действия сессии."
                )
            texts = await service.overrides(
                identity.session_id, identity.session_expires_at
            )
        return freeze_prompts(rows, texts)
    except PromptStateUnavailable as error:
        raise HTTPException(503, str(error)) from error


def _view(rows: list[dict], texts: dict[str, str]) -> JSONResponse:
    """Отдаёт исходные и текущие тексты только без HTTP-кеширования."""
    return JSONResponse(
        {
            "max_length": _LIMIT,
            "prompts": [
                {
                    **row,
                    "text": texts.get(row["id"], row["base_text"]),
                    "modified": texts.get(row["id"], row["base_text"])
                    != row["base_text"],
                }
                for row in rows
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(_PREFIX)
async def list_prompts(request: Request) -> JSONResponse:
    """Загружает тексты и статус собственной сессии."""
    service, identity = await _session(request)
    return _view(
        await service.catalog(),
        await service.overrides(identity.session_id, identity.session_expires_at),
    )


@router.put(_PREFIX)
async def update_prompts(request: Request) -> JSONResponse:
    """Применяет части черновика атомарно, восстанавливая базу для null."""
    service, identity = await _session(request)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > _BODY_LIMIT:
            raise HTTPException(413, "Слишком много текста в одной операции.")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise HTTPException(422, "Ожидается JSON с объектом overrides.") from error
    if (
        not isinstance(data, dict)
        or set(data) != {"overrides"}
        or not isinstance(data["overrides"], dict)
    ):
        raise HTTPException(422, "Ожидается JSON с объектом overrides.")
    rows = await service.catalog()
    base = {row["id"]: row["base_text"] for row in rows}
    updates = {}
    for key, text in data["overrides"].items():
        if key not in base:
            raise HTTPException(422, "Неизвестный идентификатор промпта.")
        if text is not None:
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text) > _LIMIT
                or "\x00" in text
            ):
                raise HTTPException(422, "Недопустимый текст промпта.")
            try:
                text.encode()
            except UnicodeError as error:
                raise HTTPException(422, "Недопустимая кодировка промпта.") from error
        updates[key] = None if text == base[key] else text
    return _view(
        rows,
        await service.overrides(
            identity.session_id,
            identity.session_expires_at,
            updates,
            owner=identity.user_id,
        ),
    )


@router.delete(_PREFIX + "/{prompt_id}/override")
async def restore_prompt(prompt_id: str, request: Request) -> JSONResponse:
    """Возвращает выбранному промпту точный текст из кода."""
    service, identity = await _session(request)
    rows = await service.catalog()
    if all(row["id"] != prompt_id for row in rows):
        raise HTTPException(404, "Промпт не найден.")
    return _view(
        rows,
        await service.overrides(
            identity.session_id, identity.session_expires_at, {prompt_id: None}
        ),
    )


@router.get("/api/v1/analyses/{job_id}/prompt-snapshot")
async def job_prompt_snapshot(job_id: UUID, request: Request):
    """Использует существующий контроль доступа к заданию."""
    container = get_container(request)
    if (
        getattr(request.state, "verified_identity", None) is None
        or container.get_analysis_job is None
    ):
        raise HTTPException(404, "Снимок не найден.")
    job = await container.get_analysis_job.execute(job_id=job_id)
    store = container.artifact_store
    saved = await store.load_prompt_snapshot(job.document_id) if job and store else None
    if saved is None:
        raise HTTPException(404, "Снимок не найден.")
    return read_snapshot(saved[1])


@router.get("/internal/v1/prompt-snapshots/{document_id}")
async def internal_snapshot(document_id: UUID, request: Request):
    """Выдаёт инструкции сервису только по capability данного документа."""
    token = request.headers.get("x-pdrd-prompt-token", "")
    equipment_key = request.headers.get("x-pdrd-equipment-prompt-key", "")
    container = get_container(request)
    expected = container.settings.equipment_search.internal_key.get_secret_value()
    equipment = bool(
        expected
        and equipment_key
        and compare_digest(equipment_key.encode(), expected.encode())
    )
    if not equipment and not _TOKEN.fullmatch(token):
        raise HTTPException(404, "Снимок не найден.")
    store = container.artifact_store
    saved = await store.load_prompt_snapshot(document_id) if store else None
    if equipment and saved is None:
        return {"texts": {}}
    if saved is None:
        service = request.app.state.session_prompts
        temporary = await service.overrides(document_id, None) if service else {}
        if "preflight_snapshot" in temporary:
            saved = temporary["preflight_token"], temporary["preflight_snapshot"]
    if saved is None or (not equipment and not compare_digest(token, saved[0])):
        raise HTTPException(404, "Снимок не найден.")
    snapshot = read_snapshot(saved[1])
    return JSONResponse(
        {
            "digest": snapshot["digest"],
            "texts": {
                key: row["text"]
                for key, row in snapshot["entries"].items()
                if not equipment
                or key.startswith("equipment.")
                or key == "system.retry"
            },
        },
        headers={"Cache-Control": "no-store"},
    )
