# services/api-gateway/src/pdrd_api_gateway/transport/http/routers/auth_proxy.py

"""Браузерные маршруты входа и профиля через тот же origin API Gateway."""

import logging
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response, status

from pdrd_api_gateway.infrastructure.identity_proxy import IdentityProxy
from pdrd_api_gateway.infrastructure.session_prompts import PromptStateUnavailable
from pdrd_api_gateway.transport.http.dependencies import get_container
from pdrd_api_gateway.transport.http.identity_proxy import forward_identity_request

router = APIRouter(prefix="/api/v1", tags=["identity-proxy"])


def _proxy(request: Request) -> IdentityProxy:
    """Отклоняет обращение до подключения защищённого контура."""
    proxy = get_container(request).identity_proxy
    if proxy is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Сервис недоступен.",
            headers={"Cache-Control": "no-store"},
        )
    return proxy


@router.api_route("/auth/{path:path}", methods=["GET", "POST", "PATCH", "DELETE"])
async def auth_route(request: Request, path: str) -> Response:
    """Передаёт Auth Service cookie и Origin без служебных заголовков."""
    store = request.app.state.session_prompts
    authorizer = request.app.state.identity_authorizer
    ending = request.method == "POST" and path in {"logout", "logout-all"}
    revoking = request.method == "DELETE" and path.startswith("sessions/")
    identity = None
    if ending and authorizer and store:
        await authorizer.authenticate_if_present(request)
        identity = getattr(request.state, "verified_identity", None)
    response = await forward_identity_request(
        request, _proxy(request), service="auth", path=f"/api/v1/auth/{path}"
    )
    if store and 200 <= response.status_code < 300:
        try:
            if identity and identity.session_id:
                await store.overrides(
                    identity.session_id,
                    None,
                    clear=True,
                    owner=identity.user_id,
                    clear_owner=path == "logout-all",
                )
            elif revoking:
                await store.overrides(
                    UUID(path.removeprefix("sessions/")), None, clear=True
                )
        except (PromptStateUnavailable, ValueError):
            logging.getLogger(__name__).warning("session_prompt_cleanup_unavailable")
    return response


@router.api_route("/users/me", methods=["GET"])
async def my_profile_route(request: Request) -> Response:
    """Читает свой профиль только через действующую сессию Auth Service."""
    return await forward_identity_request(
        request, _proxy(request), service="auth", path="/api/v1/users/me"
    )
