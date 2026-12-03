# services/auth-service/src/pdrd_auth_service/transport/http/routers/internal.py

"""Закрытая проверка сессии для административного сервиса."""

import secrets
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Header, HTTPException

from pdrd_auth_service.transport.http.dependencies import Runtime
from pdrd_auth_service.transport.http.schemas import IntrospectRequest
from pdrd_auth_service.transport.http.security import csrf_token

router = APIRouter(prefix="/internal/v1/auth", tags=["internal-auth"])


def _require_service(runtime: Runtime, authorization: str | None) -> None:
    """Проверяет действующий ключ закрытого контура авторизации."""
    expected = f"Bearer {runtime.settings.http.internal_key.get_secret_value()}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(403, "Доступ запрещён")


@router.post("/introspect")
async def introspect(
    command: IntrospectRequest,
    runtime: Runtime,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    """Доверяет только сервисному ключу и возвращает текущие права из user-service."""
    _require_service(runtime, authorization)
    current = await runtime.current.execute(command.token)
    return {
        "user_id": str(current.profile.user_id),
        "session_id": str(current.session.session_id),
        "session_expires_at": current.session.absolute_expires_at.timestamp(),
        "permissions": list(current.permissions.permissions),
        "csrf_token": csrf_token(command.token, runtime.settings.http),
    }


@router.post("/active-session-ids")
async def active_session_ids(
    owners: Annotated[list[UUID], Body(max_length=100)],
    runtime: Runtime,
    authorization: str | None = Header(default=None),
) -> list[UUID]:
    """Помогает Gateway очистить временные правки просроченных и отозванных сессий."""
    _require_service(runtime, authorization)
    active = []
    for owner in dict.fromkeys(owners):
        active.extend(
            item.session_id for item in await runtime.sessions.list_user(owner)
        )
    return active
