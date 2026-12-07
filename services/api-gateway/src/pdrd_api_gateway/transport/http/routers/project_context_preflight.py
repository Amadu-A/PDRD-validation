# services/api-gateway/src/pdrd_api_gateway/transport/http/routers/project_context_preflight.py

"""Public HTTP API preflight-проверки Project Context / ПЗ."""

from secrets import token_hex
from time import time
from typing import Annotated
from uuid import uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)

from pdrd_api_gateway.application.ports.project_context_preflight import (
    InvalidProjectContextPreflightError,
    ProjectContextPreflightUnavailableError,
)
from pdrd_api_gateway.core.container import (
    ApplicationContainer,
)
from pdrd_api_gateway.domain.prompt_snapshot import project_context_prompt_version
from pdrd_api_gateway.infrastructure.orchestration.project_context import (
    read_project_context_runtime,
)
from pdrd_api_gateway.transport.http.dependencies import (
    get_container,
)
from pdrd_api_gateway.transport.http.routers.session_prompts import (
    snapshot_for_submission,
)
from pdrd_api_gateway.transport.http.schemas.project_context_preflight import (
    ProjectContextPreflightResponse,
    ProjectContextPreflightWarningResponse,
)

router = APIRouter(
    prefix="/api/v1/analyses/project-context",
    tags=[
        "analyses",
    ],
)


@router.post(
    "/preflight",
    response_model=ProjectContextPreflightResponse,
)
async def preflight_project_context(
    request: Request,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
    pdf: Annotated[
        UploadFile,
        File(
            ...,
        ),
    ],
    note_start_page: Annotated[
        int,
        Form(
            ...,
        ),
    ],
    note_end_page: Annotated[
        int,
        Form(
            ...,
        ),
    ],
) -> ProjectContextPreflightResponse:
    """Проверяет диапазон ПЗ и заранее готовит reusable cache."""
    coordinator = container.project_context_preflight

    if coordinator is None:
        raise HTTPException(
            status_code=(status.HTTP_503_SERVICE_UNAVAILABLE),
            detail=("Project Context preflight не настроен."),
        )

    if note_start_page < 1 or note_end_page <= note_start_page:
        raise HTTPException(
            status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
            detail=(
                "Начальная страница ПЗ должна быть "
                "положительной, а конечная — больше начальной."
            ),
        )

    max_upload_bytes = container.settings.storage.max_upload_bytes

    try:
        pdf_content = await pdf.read(
            max_upload_bytes + 1,
        )

    finally:
        await pdf.close()

    if not pdf_content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Загруженный PDF-файл пуст.",
        )

    if (
        len(
            pdf_content,
        )
        > max_upload_bytes
    ):
        raise HTTPException(
            status_code=(status.HTTP_413_CONTENT_TOO_LARGE),
            detail=("Размер PDF превышает допустимый предел."),
        )

    service = request.app.state.session_prompts
    snapshot = await snapshot_for_submission(request)
    temporary_id = uuid4() if snapshot is not None else None
    options = {}
    if temporary_id is not None:
        token = token_hex(32)
        await service.overrides(
            temporary_id,
            time() + 1800,
            {
                "preflight_token": token,
                "preflight_snapshot": snapshot,
            },
        )
        options = {
            "prompt_version": project_context_prompt_version(
                snapshot, await read_project_context_runtime(service.analysis_url)
            ),
            "prompt_snapshot_ref": f"{temporary_id}.{token}",
        }
    try:
        result = await coordinator.execute(
            pdf_content=pdf_content,
            file_name=(pdf.filename or "document.pdf"),
            start_page=note_start_page,
            end_page=note_end_page,
            **options,
        )

    except InvalidProjectContextPreflightError as error:
        raise HTTPException(
            status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
            detail=str(
                error,
            ),
        ) from error

    except ProjectContextPreflightUnavailableError as error:
        raise HTTPException(
            status_code=(status.HTTP_503_SERVICE_UNAVAILABLE),
            detail=str(
                error,
            ),
        ) from error
    finally:
        if temporary_id is not None:
            await service.overrides(temporary_id, None, clear=True)

    return ProjectContextPreflightResponse(
        cache_hit=result.cache_hit,
        cache_built=result.cache_built,
        pages_count=result.pages_count,
        requires_confirmation=(result.requires_confirmation),
        warnings=[
            ProjectContextPreflightWarningResponse(
                page_number=warning.page_number,
                kind=warning.kind,
                confidence=warning.confidence,
                reason=warning.reason,
            )
            for warning in result.warnings
        ],
    )
