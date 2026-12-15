# services/api-gateway/src/pdrd_api_gateway/transport/http/routers/analyses.py

"""HTTP API асинхронных заданий анализа."""

import json
from typing import (
    Annotated,
    Any,
)
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from sqlalchemy.exc import SQLAlchemyError

from pdrd_api_gateway.application.normative_diagnostics import normative_diagnostics
from pdrd_api_gateway.application.ports.normative_catalog import (
    NormativeCatalogReadError,
)
from pdrd_api_gateway.application.ports.normative_catalog_management import (
    NormativeCatalogUnavailableError,
)
from pdrd_api_gateway.application.ports.normative_protocol import (
    NormativeProtocolError,
    NormativeProtocolNotFound,
)
from pdrd_api_gateway.application.ports.pdf_selection import (
    InvalidPdfSelectionError,
    PdfSelectionUnavailableError,
)
from pdrd_api_gateway.application.report_evidence import (
    evidence_details,
    report_summary,
)
from pdrd_api_gateway.application.use_cases.get_analysis_job import (
    GetAnalysisJob,
)
from pdrd_api_gateway.application.use_cases.get_analysis_result import (
    AnalysisResultJobNotFoundError,
    AnalysisResultNotReadyError,
    AnalysisResultUnavailableError,
    GetAnalysisResult,
)
from pdrd_api_gateway.application.use_cases.get_analysis_visualization import (
    AnalysisVisualizationJobNotFoundError,
    AnalysisVisualizationNotReadyError,
    AnalysisVisualizationUnavailableError,
    GetAnalysisVisualization,
)
from pdrd_api_gateway.application.use_cases.resolve_normative_snapshot import (
    InvalidNormativeSelectionError,
    NormativeSelectionConflictError,
    UserPackageReaderNotConfiguredError,
)
from pdrd_api_gateway.application.use_cases.submit_analysis import (
    EmptyAnalysisFileError,
    NormativeSnapshotResolverNotConfiguredError,
    SubmitAnalysis,
)
from pdrd_api_gateway.core.container import (
    ApplicationContainer,
)
from pdrd_api_gateway.domain.analysis_submission import (
    InvalidAnalysisSubmissionError,
)
from pdrd_api_gateway.domain.normative_snapshot import (
    InvalidNormativeAnalysisSnapshotError,
    NormativeAnalysisSnapshot,
)
from pdrd_api_gateway.domain.technical_assignment import (
    InvalidTechnicalAssignmentSnapshotError,
)
from pdrd_api_gateway.domain.technical_assignment_access import (
    TechnicalAssignmentCapability,
)
from pdrd_api_gateway.transport.http.dependencies import (
    get_container,
)
from pdrd_api_gateway.transport.http.routers.session_prompts import (
    snapshot_for_submission,
)
from pdrd_api_gateway.transport.http.schemas.analyses import (
    AnalysisAcceptedResponse,
    AnalysisStatusResponse,
    TechnicalAssignmentSnapshotResponse,
)

router = APIRouter(
    prefix="/api/v1/analyses",
    tags=[
        "analyses",
    ],
)


def require_submit_analysis(
    container: ApplicationContainer,
) -> SubmitAnalysis:
    """Возвращает настроенный SubmitAnalysis use case."""
    if container.submit_analysis is None:
        raise RuntimeError(
            "SubmitAnalysis is not configured.",
        )

    return container.submit_analysis


def require_get_analysis_job(
    container: ApplicationContainer,
) -> GetAnalysisJob:
    """Возвращает настроенный GetAnalysisJob use case."""
    if container.get_analysis_job is None:
        raise RuntimeError(
            "GetAnalysisJob is not configured.",
        )

    return container.get_analysis_job


def require_get_analysis_result(
    container: ApplicationContainer,
) -> GetAnalysisResult:
    """Возвращает настроенный GetAnalysisResult use case."""
    if container.get_analysis_result is None:
        raise RuntimeError(
            "GetAnalysisResult is not configured.",
        )

    return container.get_analysis_result


def require_get_analysis_visualization(
    container: ApplicationContainer,
) -> GetAnalysisVisualization:
    """Возвращает настроенный visualization use case."""
    if container.get_analysis_visualization is None:
        raise RuntimeError(
            "GetAnalysisVisualization is not configured.",
        )

    return container.get_analysis_visualization


async def read_upload(
    *,
    upload: UploadFile | None,
    max_upload_bytes: int,
) -> tuple[
    bytes | None,
    str | None,
]:
    """Читает upload с ограничением максимального размера."""
    if upload is None:
        return (
            None,
            None,
        )

    try:
        content = await upload.read(
            max_upload_bytes + 1,
        )

    finally:
        await upload.close()

    if (
        len(
            content,
        )
        > max_upload_bytes
    ):
        raise HTTPException(
            status_code=(status.HTTP_413_CONTENT_TOO_LARGE),
            detail=("Размер загруженного файла превышает допустимый предел."),
        )

    return (
        content,
        upload.filename,
    )


def _parse_document_ids(
    raw_value: str | None,
    *,
    field_name: str,
) -> (
    tuple[
        UUID,
        ...,
    ]
    | None
):
    """Разбирает JSON array UUID из multipart form field."""
    if raw_value is None:
        return None

    try:
        payload = json.loads(
            raw_value,
        )

    except json.JSONDecodeError as error:
        raise HTTPException(
            status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
            detail=(f"{field_name} должен быть JSON array UUID."),
        ) from error

    if not isinstance(
        payload,
        list,
    ):
        raise HTTPException(
            status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
            detail=(f"{field_name} должен быть JSON array."),
        )

    result: list[UUID] = []

    for value in payload:
        if not isinstance(
            value,
            str,
        ):
            raise HTTPException(
                status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
                detail=(f"Каждый элемент {field_name} должен быть строкой UUID."),
            )

        try:
            result.append(
                UUID(
                    value,
                )
            )

        except ValueError as error:
            raise HTTPException(
                status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
                detail=(f"Некорректный UUID в {field_name}: {value}."),
            ) from error

    return tuple(
        result,
    )


def parse_normative_document_ids(
    raw_value: str | None,
) -> (
    tuple[
        UUID,
        ...,
    ]
    | None
):
    """Разбирает normative_document_ids."""
    return _parse_document_ids(
        raw_value,
        field_name=("normative_document_ids"),
    )


def parse_user_package_document_ids(
    raw_value: str | None,
) -> (
    tuple[
        UUID,
        ...,
    ]
    | None
):
    """Разбирает user_package_document_ids."""
    return _parse_document_ids(
        raw_value,
        field_name=("user_package_document_ids"),
    )


def build_technical_assignment_response(
    snapshot: NormativeAnalysisSnapshot | None,
) -> TechnicalAssignmentSnapshotResponse | None:
    """Преобразует доменный снимок ТЗ в HTTP-схему."""
    if snapshot is None or snapshot.technical_assignment is None:
        return None

    technical_assignment = snapshot.technical_assignment

    return TechnicalAssignmentSnapshotResponse(
        technical_assignment_id=(technical_assignment.technical_assignment_id),
        analysis_document_id=(technical_assignment.analysis_document_id),
        section_id=(technical_assignment.section_id),
        source_file=(technical_assignment.source_file),
        mime_type=(technical_assignment.mime_type),
        size_bytes=(technical_assignment.size_bytes),
        sha256=technical_assignment.sha256,
    )


@router.get("/history")
async def list_analysis_history(
    request: Request,
    container: Annotated[ApplicationContainer, Depends(get_container)],
    limit: Annotated[int, Query(ge=1, le=20)] = 20,
    offset: Annotated[int, Query(ge=0, le=100000)] = 0,
) -> dict[str, object]:
    """UUID владельца берётся только из проверенной сервером сессии."""
    owner = getattr(request.state, "identity_user_id", None)
    if not isinstance(owner, UUID):
        raise HTTPException(
            401,
            "Войдите, чтобы открыть историю проверок.",
            headers={"Cache-Control": "no-store"},
        )
    if container.list_analysis_history is None:
        raise HTTPException(503, "История проверок временно недоступна.")
    identity = getattr(request.state, "verified_identity", None)
    try:
        return await container.list_analysis_history.execute(
            owner_user_id=owner,
            limit=limit,
            offset=offset,
            can_download_reviewed_pdf="review.pdf.download"
            in getattr(identity, "permissions", ()),
        )
    except (SQLAlchemyError, OSError, TimeoutError, ValueError) as error:
        raise HTTPException(503, "История проверок временно недоступна.") from error


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=AnalysisAcceptedResponse,
)
async def create_analysis(
    request: Request,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
    pdf: Annotated[
        UploadFile | None,
        File(),
    ] = None,
    cad: Annotated[
        UploadFile | None,
        File(),
    ] = None,
    technical_assignment: Annotated[
        UploadFile | None,
        File(),
    ] = None,
    pages: Annotated[
        str | None,
        Form(),
    ] = None,
    use_document_context: Annotated[bool, Form()] = False,
    use_equipment_web_search: Annotated[bool, Form()] = False,
    allow_unverified_equipment_sources: Annotated[bool, Form()] = False,
    use_explanatory_note: Annotated[
        bool,
        Form(),
    ] = False,
    note_start_page: Annotated[
        str | None,
        Form(),
    ] = None,
    note_end_page: Annotated[
        str | None,
        Form(),
    ] = None,
    normative_section_id: Annotated[
        UUID | None,
        Form(),
    ] = None,
    normative_document_ids: Annotated[
        str | None,
        Form(),
    ] = None,
    user_package_document_ids: Annotated[
        str | None,
        Form(),
    ] = None,
    normative_prompt_override_enabled: Annotated[
        bool,
        Form(),
    ] = False,
    normative_prompt_override: Annotated[
        str,
        Form(),
    ] = "",
    technical_assignment_id: Annotated[
        UUID | None,
        Form(),
    ] = None,
    technical_assignment_analysis_document_id: Annotated[
        UUID | None,
        Form(),
    ] = None,
    technical_assignment_access_token: Annotated[
        str | None,
        Form(),
    ] = None,
) -> AnalysisAcceptedResponse:
    """Принимает документы и создаёт asynchronous analysis job."""
    parsed_user_package_document_ids = (
        parse_user_package_document_ids(
            user_package_document_ids,
        )
        or None
    )
    authorizer = request.app.state.identity_authorizer
    owner_user_id = None
    if authorizer is not None:
        owner_user_id = getattr(request.state, "identity_user_id", None)
        if owner_user_id is not None and not isinstance(owner_user_id, UUID):
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Не удалось проверить владельца анализа.",
            )
        if request.cookies.get("pdrd_session") and owner_user_id is None:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "Требуется повторный вход."
            )
        if parsed_user_package_document_ids:
            denial = await authorizer.require(request, ("user_documents.own.read",))
            if denial is not None:
                return denial
        if technical_assignment_id is not None:
            capability = TechnicalAssignmentCapability(
                container.settings.identity_proxy.technical_assignment_access_key.get_secret_value()
            )
            if not capability.verify(
                technical_assignment_id, technical_assignment_access_token
            ):
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    "Подготовленное техническое задание не найдено.",
                    headers={"Cache-Control": "no-store"},
                )
        elif technical_assignment_access_token is not None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Ключ ТЗ передан без подготовленного технического задания.",
            )

    if authorizer is not None and normative_section_id is not None:
        denial = await authorizer.require_section(request, normative_section_id)
        if denial is not None:
            return denial

    max_upload_bytes = container.settings.storage.max_upload_bytes

    (
        pdf_content,
        pdf_file_name,
    ) = await read_upload(
        upload=pdf,
        max_upload_bytes=max_upload_bytes,
    )

    (
        cad_content,
        cad_file_name,
    ) = await read_upload(
        upload=cad,
        max_upload_bytes=max_upload_bytes,
    )

    (
        technical_assignment_content,
        technical_assignment_file_name,
    ) = await read_upload(
        upload=technical_assignment,
        max_upload_bytes=(container.settings.technical_assignment.max_upload_bytes),
    )

    parsed_normative_document_ids = parse_normative_document_ids(
        normative_document_ids,
    )

    if (
        request.app.state.session_prompts is not None
        and normative_prompt_override_enabled
    ):
        raise HTTPException(
            422, "Примените изменения через сессионный редактор промптов."
        )
    if authorizer is not None and normative_prompt_override_enabled:
        denial = await authorizer.require(
            request, ("working_prompt.use", "system_prompt.manage")
        )
        if denial is not None:
            return denial

    use_case = require_submit_analysis(
        container,
    )

    execute_kwargs: dict[
        str,
        Any,
    ] = {
        "pdf_content": pdf_content,
        "pdf_file_name": pdf_file_name,
        "cad_content": cad_content,
        "cad_file_name": cad_file_name,
        "pages": pages,
        "use_explanatory_note": (use_explanatory_note),
        "use_document_context": use_document_context,
        "use_equipment_web_search": use_equipment_web_search,
        "allow_unverified_equipment_sources": allow_unverified_equipment_sources,
        "note_start_page": (note_start_page),
        "note_end_page": (note_end_page),
        "normative_section_id": (normative_section_id),
        "normative_document_ids": (parsed_normative_document_ids),
        "user_package_document_ids": (parsed_user_package_document_ids),
        "normative_prompt_override_enabled": (normative_prompt_override_enabled),
        "normative_prompt_override": (normative_prompt_override),
    }

    if authorizer is not None:
        execute_kwargs["owner_user_id"] = owner_user_id
        execute_kwargs["guest_access"] = owner_user_id is None

    if technical_assignment_content is not None:
        execute_kwargs["technical_assignment_content"] = technical_assignment_content

        execute_kwargs["technical_assignment_file_name"] = (
            technical_assignment_file_name
        )

    if technical_assignment_id is not None:
        execute_kwargs["technical_assignment_id"] = technical_assignment_id

    if technical_assignment_analysis_document_id is not None:
        execute_kwargs["technical_assignment_analysis_document_id"] = (
            technical_assignment_analysis_document_id
        )

    try:
        prompt_snapshot = await snapshot_for_submission(request)
        if prompt_snapshot is not None:
            execute_kwargs["prompt_snapshot"] = prompt_snapshot
        job = await use_case.execute(
            **execute_kwargs,
        )

    except EmptyAnalysisFileError as error:
        raise HTTPException(
            status_code=(status.HTTP_400_BAD_REQUEST),
            detail=str(
                error,
            ),
        ) from error

    except (
        InvalidAnalysisSubmissionError,
        InvalidPdfSelectionError,
        InvalidNormativeSelectionError,
        InvalidNormativeAnalysisSnapshotError,
        InvalidTechnicalAssignmentSnapshotError,
    ) as error:
        raise HTTPException(
            status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
            detail=str(
                error,
            ),
        ) from error

    except NormativeSelectionConflictError as error:
        raise HTTPException(
            status_code=(status.HTTP_409_CONFLICT),
            detail=str(
                error,
            ),
        ) from error

    except (
        PdfSelectionUnavailableError,
        NormativeCatalogReadError,
        NormativeCatalogUnavailableError,
        NormativeSnapshotResolverNotConfiguredError,
        UserPackageReaderNotConfiguredError,
    ) as error:
        raise HTTPException(
            status_code=(status.HTTP_503_SERVICE_UNAVAILABLE),
            detail=str(
                error,
            ),
        ) from error

    if job.document_id is None:
        raise RuntimeError(
            "Created analysis job has no document_id.",
        )

    snapshot = job.normative_snapshot

    return AnalysisAcceptedResponse(
        job_id=job.id,
        document_id=job.document_id,
        status=job.status,
        status_url=f"/api/v1/analyses/{job.id}",
        access_token=job.guest_access_token,
        access_expires_at=job.guest_access_expires_at,
        normative_section_id=(snapshot.section_id if snapshot is not None else None),
        normative_document_ids=(
            list(
                snapshot.document_ids,
            )
            if snapshot is not None
            else []
        ),
        user_package_document_ids=(
            list(
                snapshot.user_package_document_ids,
            )
            if snapshot is not None
            else []
        ),
        technical_assignment=(
            build_technical_assignment_response(
                snapshot,
            )
        ),
    )


@router.get(
    "/{job_id}/result",
    response_model=dict[
        str,
        Any,
    ],
)
async def get_analysis_result(
    job_id: UUID,
    request: Request,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
    report_view: Annotated[str, Header(alias="X-PDRD-Report-View")] = "",
    evidence_index: Annotated[int | None, Query(ge=0)] = None,
) -> dict[
    str,
    Any,
]:
    """Возвращает JSON-результат завершённого анализа."""
    use_case = require_get_analysis_result(
        container,
    )

    try:
        result = await use_case.execute(job_id=job_id)
        if evidence_index is not None:
            rows = result.get("findings") or []
            if evidence_index >= len(rows) or not isinstance(
                rows[evidence_index], dict
            ):
                raise HTTPException(404, "Замечание не найдено.")
            return evidence_details(rows[evidence_index])
        if report_view == "compact":
            return report_summary(
                result,
                can_link=request.app.state.identity_authorizer is None
                or getattr(request.state, "verified_identity", None) is not None,
            )
        return result

    except AnalysisResultJobNotFoundError as error:
        raise HTTPException(
            status_code=(status.HTTP_404_NOT_FOUND),
            detail=str(
                error,
            ),
        ) from error

    except AnalysisResultNotReadyError as error:
        raise HTTPException(
            status_code=(status.HTTP_409_CONFLICT),
            detail={
                "message": str(
                    error,
                ),
                "status": error.status.value,
            },
        ) from error

    except AnalysisResultUnavailableError as error:
        raise HTTPException(
            status_code=(status.HTTP_500_INTERNAL_SERVER_ERROR),
            detail=str(
                error,
            ),
        ) from error


@router.get("/{job_id}/diagnostics/normative")
async def get_normative_diagnostics(
    job_id: UUID,
    container: Annotated[ApplicationContainer, Depends(get_container)],
) -> dict:
    """Возвращает короткую сводку сохранённого результата с теми же правами владельца задания."""
    result = await get_analysis_result(job_id, container)
    if container.normative_protocol is not None:
        try:
            result = await container.normative_protocol.hydrate_metrics(job_id, result)
        except (NormativeProtocolError, NormativeProtocolNotFound) as error:
            raise HTTPException(
                503,
                "Полный нормативный протокол недоступен; счётчики не подменены нулём.",
            ) from error
    return normative_diagnostics(result, job_id=str(job_id))


@router.get(
    "/{job_id}/visualization",
    response_model=dict[
        str,
        Any,
    ],
)
async def get_analysis_visualization(
    job_id: UUID,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> dict[
    str,
    Any,
]:
    """Возвращает rendered PDF pages и lazy bbox locations."""
    use_case = require_get_analysis_visualization(
        container,
    )

    try:
        return await use_case.execute(
            job_id=job_id,
        )

    except AnalysisVisualizationJobNotFoundError as error:
        raise HTTPException(
            status_code=(status.HTTP_404_NOT_FOUND),
            detail=str(
                error,
            ),
        ) from error

    except AnalysisVisualizationNotReadyError as error:
        raise HTTPException(
            status_code=(status.HTTP_409_CONFLICT),
            detail=str(
                error,
            ),
        ) from error

    except AnalysisVisualizationUnavailableError as error:
        raise HTTPException(
            status_code=(status.HTTP_502_BAD_GATEWAY),
            detail=str(
                error,
            ),
        ) from error


@router.get(
    "/{job_id}",
    response_model=AnalysisStatusResponse,
)
async def get_analysis(
    job_id: UUID,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> AnalysisStatusResponse:
    """Возвращает актуальное состояние задания."""
    use_case = require_get_analysis_job(
        container,
    )

    job = await use_case.execute(
        job_id=job_id,
    )

    if job is None:
        raise HTTPException(
            status_code=(status.HTTP_404_NOT_FOUND),
            detail="Analysis job not found.",
        )

    snapshot = job.normative_snapshot

    return AnalysisStatusResponse(
        job_id=job.id,
        document_id=job.document_id,
        status=job.status,
        attempt_count=job.attempt_count,
        error_code=job.error_code,
        error_message=job.error_message,
        normative_section_id=(snapshot.section_id if snapshot is not None else None),
        normative_document_ids=(
            list(
                snapshot.document_ids,
            )
            if snapshot is not None
            else []
        ),
        user_package_document_ids=(
            list(
                snapshot.user_package_document_ids,
            )
            if snapshot is not None
            else []
        ),
        technical_assignment=(
            build_technical_assignment_response(
                snapshot,
            )
        ),
        created_at=job.created_at,
        updated_at=job.updated_at,
    )
