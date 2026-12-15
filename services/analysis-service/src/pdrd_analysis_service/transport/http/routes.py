# services/analysis-service/src/pdrd_analysis_service/transport/http/routes.py

"""Внутренний HTTP API сервиса анализа."""

import base64
import binascii
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
)
from pydantic import BaseModel, Field

from pdrd_analysis_service.application.equipment_pipeline import (
    compare_equipment_stage,
)
from pdrd_analysis_service.application.normative_protocol import (
    compact_page_metrics,
    publish_independent,
)
from pdrd_analysis_service.application.ports.normative_protocol import (
    NormativeProtocolUnavailable,
)
from pdrd_analysis_service.application.ports.vision_model import (
    VisionModelError,
)
from pdrd_analysis_service.application.sheet import use_sheet
from pdrd_analysis_service.application.stage_transport import (
    STAGE_RESPONSE_BYTES,
    archive_stage_items,
)
from pdrd_analysis_service.application.use_cases.document_context import DocumentPage
from pdrd_analysis_service.application.vision_execution import (
    current_vision_execution,
)
from pdrd_analysis_service.core.container import (
    ApplicationContainer,
)
from pdrd_analysis_service.domain.analysis import (
    ExperienceSource,
    FinalFinding,
    FindingDraft,
    FindingVisualRegion,
    NormativeSource,
    PageFacts,
    TechnicalAssignmentSource,
    UserPackageSource,
)
from pdrd_analysis_service.domain.equipment_specification import (
    SpecificationCancelled,
    SpecificationContractError,
)
from pdrd_analysis_service.transport.http.dependencies import (
    get_container,
)
from pdrd_analysis_service.transport.http.response_budget import response_bytes
from pdrd_analysis_service.transport.http.schemas import (
    CheckNormsRequest,
    CheckNormsResponse,
    DocumentContextSourcePayload,
    EquipmentDocumentationSourcePayload,
    ExperienceSourcePayload,
    FinalFindingPayload,
    FinalizeRequest,
    FinalizeResponse,
    FindingBoundingBoxPayload,
    FindingDraftPayload,
    FindingLocalizationRequest,
    FindingLocalizationResponse,
    FindingLocationPayload,
    FindingVisualRegionPayload,
    LiveHealthResponse,
    NormativeQueriesRequest,
    NormativeQueriesResponse,
    NormativeSourcePayload,
    PageFactsPayload,
    ReadyHealthResponse,
    TechnicalAssignmentSourcePayload,
    UnderstandPageRequest,
    UnderstandPageResponse,
    UserPackageSourcePayload,
)
from pdrd_analysis_service.transport.http.vision_execution import page_execution_context

router = APIRouter(dependencies=[Depends(page_execution_context)])


def _decode_image(
    *,
    encoded: str,
    max_bytes: int,
) -> bytes:
    """Декодирует и проверяет base64 image."""
    try:
        content = base64.b64decode(
            encoded,
            validate=True,
        )

    except (
        binascii.Error,
        ValueError,
    ) as error:
        raise HTTPException(
            status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
            detail=("image_base64 содержит некорректный Base64."),
        ) from error

    if not content:
        raise HTTPException(
            status_code=(status.HTTP_422_UNPROCESSABLE_CONTENT),
            detail="Передано пустое изображение.",
        )

    if len(content) > max_bytes:
        raise HTTPException(
            status_code=(status.HTTP_413_CONTENT_TOO_LARGE),
            detail=("Изображение превышает допустимый размер."),
        )

    return content


def _page_facts_payload(
    facts: PageFacts,
    *,
    include_equipment: bool = False,
) -> PageFactsPayload:
    """Преобразует PageFacts в HTTP payload."""
    return PageFactsPayload(
        discipline=facts.discipline,
        page_type=facts.page_type,
        summary=facts.summary,
        objects=list(
            facts.objects,
        ),
        connections=list(
            facts.connections,
        ),
        labels=list(
            facts.labels,
        ),
        normative_queries=list(
            facts.normative_queries,
        ),
        document_facts=[asdict(fact) for fact in facts.document_facts],
        equipment_identities=(
            list(facts.equipment_identities) if include_equipment else None
        ),
        equipment_specification=facts.equipment_specification,
        visual_specification_rows=list(facts.visual_specification_rows),
        visual_specification_notes=list(facts.visual_specification_notes),
        graphical_targets=list(facts.graphical_targets),
    )


def _normative_source_payload(
    source: NormativeSource,
) -> NormativeSourcePayload:
    """Преобразует managed normative source в HTTP payload."""
    return NormativeSourcePayload(
        source_id=source.source_id,
        point_id=source.point_id,
        score=source.score,
        document_id=source.document_id,
        section_id=source.section_id,
        category_id=source.category_id,
        source_sha256=source.source_sha256,
        atomic_requirement=source.atomic_requirement,
        source_file=source.source_file,
        source_path=source.source_path,
        page=source.page,
        chunk_index=source.chunk_index,
        text=source.text,
    )


def _technical_assignment_source_payload(
    source: TechnicalAssignmentSource,
) -> TechnicalAssignmentSourcePayload:
    """Преобразует T-source в HTTP payload."""
    return TechnicalAssignmentSourcePayload(
        source_id=source.source_id,
        point_id=source.point_id,
        score=source.score,
        technical_assignment_id=(source.technical_assignment_id),
        analysis_document_id=(source.analysis_document_id),
        section_id=source.section_id,
        source_sha256=source.source_sha256,
        source_file=source.source_file,
        page=source.page,
        text=source.text,
        normative_refs=list(
            source.normative_refs,
        ),
    )


def _user_package_source_payload(
    source: UserPackageSource,
) -> UserPackageSourcePayload:
    """Преобразует user-package source в HTTP payload."""
    return UserPackageSourcePayload(
        source_id=source.source_id,
        point_id=source.point_id,
        score=source.score,
        document_id=source.document_id,
        section_id=source.section_id,
        category_id=source.category_id,
        source_sha256=source.source_sha256,
        source_file=source.source_file,
        source_path=source.source_path,
        page=source.page,
        chunk_index=source.chunk_index,
        text=source.text,
    )


def _experience_source_payload(
    source: ExperienceSource,
) -> ExperienceSourcePayload:
    """Преобразует ExperienceSource в HTTP payload."""
    return ExperienceSourcePayload(
        source_id=source.source_id,
        point_id=source.point_id,
        score=source.score,
        project_id=source.project_id,
        issue_id=source.issue_id,
        issue_text=source.issue_text,
        status=source.status,
        verified_fixed=source.verified_fixed,
        before_page=source.before_page,
        after_page=source.after_page,
        before_context=source.before_context,
        after_context=source.after_context,
        example_id=source.example_id,
        example_revision=source.example_revision,
        tag=source.tag,
        decision=source.decision,
        learning_use=source.learning_use,
        negative_target=source.negative_target,
    )


def _visual_region_payload(
    region: FindingVisualRegion,
) -> FindingVisualRegionPayload:
    """Преобразует domain visual region в HTTP payload."""
    return FindingVisualRegionPayload(
        x_min=region.x_min,
        y_min=region.y_min,
        x_max=region.x_max,
        y_max=region.y_max,
        confidence=region.confidence,
        label=region.label,
    )


def _finding_draft_payload(
    finding: FindingDraft,
) -> FindingDraftPayload:
    """Преобразует FindingDraft в HTTP payload."""
    return FindingDraftPayload(
        finding_id=finding.finding_id,
        page=finding.page,
        page_type=finding.page_type,
        category=finding.category,
        severity=finding.severity,
        status=finding.status,
        comment=finding.comment,
        evidence=finding.evidence,
        recommendation_draft=(finding.recommendation_draft),
        confidence=finding.confidence,
        normative_source_ids=list(
            finding.normative_source_ids,
        ),
        basis=finding.basis,
        basis_sources=[
            _normative_source_payload(
                source,
            )
            for source in finding.basis_sources
        ],
        experience_query=(finding.experience_query),
        normative_query=finding.normative_query,
        technical_assignment_source_ids=list(
            finding.technical_assignment_source_ids,
        ),
        technical_assignment_basis_sources=[
            _technical_assignment_source_payload(
                source,
            )
            for source in finding.technical_assignment_basis_sources
        ],
        user_package_source_ids=list(
            finding.user_package_source_ids,
        ),
        user_package_basis_sources=[
            _user_package_source_payload(
                source,
            )
            for source in finding.user_package_basis_sources
        ],
        visual_regions=[
            _visual_region_payload(
                region,
            )
            for region in finding.visual_regions
        ],
        origin_assertions=list(finding.origin_assertions),
        object_ref=finding.object_ref,
        evidence_locations=list(finding.evidence_locations),
        document_context_source_ids=list(finding.document_context_source_ids),
        document_context_basis_sources=[
            DocumentContextSourcePayload.model_validate(asdict(source))
            for source in finding.document_context_basis_sources
        ],
        equipment_documentation_source_ids=list(
            finding.equipment_documentation_source_ids,
        ),
        equipment_documentation_basis_sources=[
            EquipmentDocumentationSourcePayload.model_validate(asdict(source))
            for source in finding.equipment_documentation_basis_sources
        ],
        equipment_details=dict(finding.equipment_details),
    )


def _final_finding_payload(
    finding: FinalFinding,
    *,
    visual_regions: tuple[
        FindingVisualRegion,
        ...,
    ] = (),
) -> FinalFindingPayload:
    """Преобразует final finding и сохраняет исходный visual provenance."""
    return FinalFindingPayload(
        finding_id=finding.finding_id,
        page=finding.page,
        page_type=finding.page_type,
        category=finding.category,
        severity=finding.severity,
        status=finding.status,
        comment=finding.comment,
        evidence=finding.evidence,
        recommendation=finding.recommendation,
        confidence=finding.confidence,
        basis=finding.basis,
        basis_sources=[
            _normative_source_payload(
                source,
            )
            for source in finding.basis_sources
        ],
        experience_sources=[
            _experience_source_payload(
                source,
            )
            for source in finding.experience_sources
        ],
        technical_assignment_basis_sources=[
            _technical_assignment_source_payload(
                source,
            )
            for source in finding.technical_assignment_basis_sources
        ],
        user_package_basis_sources=[
            _user_package_source_payload(
                source,
            )
            for source in finding.user_package_basis_sources
        ],
        visual_regions=[
            _visual_region_payload(
                region,
            )
            for region in visual_regions
        ],
        origin_assertions=list(finding.origin_assertions),
        object_ref=finding.object_ref,
        evidence_locations=list(finding.evidence_locations),
        document_context_source_ids=list(finding.document_context_source_ids),
        document_context_basis_sources=[
            DocumentContextSourcePayload.model_validate(asdict(source))
            for source in finding.document_context_basis_sources
        ],
        equipment_documentation_source_ids=list(
            finding.equipment_documentation_source_ids,
        ),
        equipment_documentation_basis_sources=[
            EquipmentDocumentationSourcePayload.model_validate(asdict(source))
            for source in finding.equipment_documentation_basis_sources
        ],
        equipment_details=dict(finding.equipment_details),
    )


@router.get(
    "/health/live",
    response_model=LiveHealthResponse,
)
async def health_live(
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> LiveHealthResponse:
    """Возвращает liveness."""
    return LiveHealthResponse(
        status="ok",
        service=container.settings.service_name,
        version=container.settings.service_version,
    )


@router.get(
    "/health/ready",
    response_model=ReadyHealthResponse,
)
async def health_ready(
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> ReadyHealthResponse:
    """Проверяет configured VLM."""
    report = await container.check_readiness.execute()

    dependencies = {
        "vision_model": report.vision_model,
    }

    if not report.ready:
        raise HTTPException(
            status_code=(status.HTTP_503_SERVICE_UNAVAILABLE),
            detail={
                "status": "not_ready",
                "dependencies": dependencies,
            },
        )

    return ReadyHealthResponse(
        status="ready",
        service=container.settings.service_name,
        version=container.settings.service_version,
        dependencies=dependencies,
    )


@router.post(
    "/internal/v1/pages/understand",
    response_model=UnderstandPageResponse,
    response_model_exclude_none=True,
)
async def understand_page(
    request: UnderstandPageRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> UnderstandPageResponse:
    """Получает объективные факты листа."""
    return await understand_page_controlled(request=request, container=container)


async def understand_page_controlled(
    *,
    request: UnderstandPageRequest,
    container: ApplicationContainer,
    should_stop: Callable[[], Awaitable[bool]] | None = None,
) -> UnderstandPageResponse:
    """Общий transport mapping позволяет stage проверять отмену между уточнениями строк."""
    image = _decode_image(
        encoded=request.image_base64,
        max_bytes=(container.settings.pipeline.max_image_bytes),
    )

    try:
        async with use_sheet(
            getattr(container, "sheet_reader", None), image, request.page_number
        ):
            facts, metrics = await container.understand_page.execute(
                use_document_context=request.use_document_context,
                use_equipment_web_search=request.use_equipment_web_search,
                page_number=request.page_number,
                heuristic_page_type=(request.heuristic_page_type),
                extracted_text=(request.extracted_text),
                **(
                    {"equipment_specification": request.equipment_specification}
                    if request.equipment_specification is not None
                    else {}
                ),
                **({"should_stop": should_stop} if should_stop is not None else {}),
                image_bytes=image,
            )

    except SpecificationCancelled as error:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "analysis_cancelled",
                "message": "Анализ отменён между уточнениями спецификации.",
            },
        ) from error
    except SpecificationContractError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except VisionModelError as error:
        raise HTTPException(
            status_code=(status.HTTP_503_SERVICE_UNAVAILABLE),
            detail=str(
                error,
            ),
        ) from error

    return UnderstandPageResponse(
        facts=_page_facts_payload(
            facts,
            include_equipment=request.use_equipment_web_search,
        ),
        metrics=metrics.as_dict(),
    )


@router.post(
    "/internal/v1/pages/normative-queries",
    response_model=NormativeQueriesResponse,
    response_model_exclude_none=True,
)
async def normative_queries(
    request: NormativeQueriesRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> NormativeQueriesResponse:
    """Строит retrieval queries Knowledge Service."""
    queries = container.build_normative_queries.execute(
        page_facts=(request.page_facts.to_domain()),
        extracted_text=(request.extracted_text),
        section_id=request.section_id,
        project_context_texts=tuple(
            request.project_context_texts,
        ),
    )

    return NormativeQueriesResponse(
        queries=list(
            queries,
        ),
        protected_query_count=(
            container.build_normative_queries.baseline_count(
                page_facts=request.page_facts.to_domain(),
                extracted_text=request.extracted_text,
                project_context_texts=tuple(request.project_context_texts),
            )
            if container.build_normative_queries.requirement_plan_enabled
            else None
        ),
    )


@router.post(
    "/internal/v1/pages/check-norms",
    response_model=CheckNormsResponse,
)
async def check_norms(
    request: CheckNormsRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> CheckNormsResponse:
    """Проверяет лист по N/T/U sources."""
    response = await check_norms_controlled(request=request, container=container)
    return await _bounded_single_response(
        response, request, container, request.page_number
    )


async def _bounded_single_response(response, request, container, page):
    """Сохраняет тот же бюджет одиночных CAD-операций и больших страниц финализации."""
    if await response_bytes(response) <= STAGE_RESPONSE_BYTES:
        return response

    async def check_cancellation():
        """Использует существующий контекст отмены страницы без новых GPU-вызовов."""
        context = current_vision_execution.get()
        if context is not None:
            await context.checkpoint()

    try:
        ref = await archive_stage_items(
            items=[{"page_number": page, "result": response.model_dump(mode="json")}],
            document_id=request.document_id,
            scope=request.normative_corpus,
            writer=container.normative_protocol_writer,
            check_cancellation=check_cancellation,
        )
    except NormativeProtocolUnavailable as error:
        raise HTTPException(503, str(error)) from error
    return type(response)(
        summary=response.summary, findings=[], metrics={}, results_reference=ref
    )


async def check_norms_controlled(
    *,
    request: CheckNormsRequest,
    container: ApplicationContainer,
    check_cancellation: Callable[[], Awaitable[None]] | None = None,
) -> CheckNormsResponse:
    """Передаёт проверку отмены между порциями без нового HTTP-контракта."""
    image = _decode_image(
        encoded=request.image_base64,
        max_bytes=(container.settings.pipeline.max_image_bytes),
    )

    independent = None
    review = getattr(container, "independent_normative_review", None)
    if review is not None and request.normative_corpus is not None:
        if request.document_id is None:
            raise HTTPException(422, "Независимая проверка требует ID задания.")

        async def catalog_cancellation() -> None:
            """Использует ту же проверку отмены, что и обычный Check Norms."""
            if check_cancellation is not None:
                await check_cancellation()

        scope = request.normative_corpus
        independent = await review.execute(
            document_id=str(request.document_id),
            section_id=str(scope.section_id),
            document_ids=tuple(str(value) for value in scope.document_ids),
            generation_ids={
                str(key): str(value) for key, value in scope.generation_ids.items()
            },
            assessed_on=scope.assessed_on.isoformat() if scope.assessed_on else None,
            pages=(
                DocumentPage(
                    request.page_number,
                    request.extracted_text,
                    "",
                    request.page_facts.to_domain().document_facts,
                ),
            ),
            check_cancellation=catalog_cancellation,
        )

    try:
        async with use_sheet(
            getattr(container, "sheet_reader", None), image, request.page_number
        ):
            (
                summary,
                findings,
                metrics,
            ) = await container.check_page_against_norms.execute(
                page_number=request.page_number,
                extracted_text=(request.extracted_text),
                page_facts=(request.page_facts.to_domain()),
                normative_sources=tuple(
                    source.to_domain() for source in request.normative_sources
                ),
                technical_assignment_sources=tuple(
                    source.to_domain()
                    for source in request.technical_assignment_sources
                ),
                conflict_candidates=tuple(
                    candidate.to_domain() for candidate in request.conflict_candidates
                ),
                user_package_sources=tuple(
                    source.to_domain() for source in request.user_package_sources
                ),
                document_context_sources=tuple(
                    source.to_domain() for source in request.document_context_sources
                ),
                **(
                    {
                        "project_context_sources": tuple(
                            source.to_domain()
                            for source in request.project_context_sources
                        )
                    }
                    if request.project_context_sources
                    else {}
                ),
                image_bytes=image,
                normative_system_prompt=(request.normative_system_prompt),
                **(
                    {"check_cancellation": check_cancellation}
                    if check_cancellation is not None
                    else {}
                ),
            )

    except VisionModelError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE
            if error.status_code is None or error.retryable
            else status.HTTP_502_BAD_GATEWAY,
            detail=str(error),
        ) from error

    response = CheckNormsResponse(
        summary=summary,
        findings=[
            _finding_draft_payload(
                finding,
            )
            for finding in findings
        ],
        metrics=metrics.as_dict(),
    )
    if independent is not None:
        response.findings.extend(
            _finding_draft_payload(finding) for finding in independent.findings
        )
        try:
            projected = await publish_independent(
                writer=container.normative_protocol_writer,
                result=independent,
                document_id=request.document_id,
                scope=request.normative_corpus,
                page_metrics=(
                    {"page_number": request.page_number, "metrics": response.metrics},
                ),
                check_cancellation=catalog_cancellation,
            )
        except NormativeProtocolUnavailable as error:
            raise HTTPException(503, str(error)) from error
        compact_page_metrics(
            response.metrics, projected["requirement_plan"]["protocol"]
        )
        response.metrics["independent_normative"] = projected
    return response


@router.post(
    "/internal/v1/findings/localize",
    response_model=FindingLocalizationResponse,
)
async def localize_findings(
    request: FindingLocalizationRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> FindingLocalizationResponse:
    """Legacy fallback: локализует finding без сохранённого visual provenance."""
    image = _decode_image(
        encoded=request.image_base64,
        max_bytes=(container.settings.pipeline.max_image_bytes),
    )

    try:
        locations, metrics = await container.localize_findings.execute(
            page_number=request.page_number,
            extracted_text=(request.extracted_text),
            image_bytes=image,
            findings=tuple(finding.to_domain() for finding in request.findings),
        )

    except VisionModelError as error:
        raise HTTPException(
            status_code=(status.HTTP_503_SERVICE_UNAVAILABLE),
            detail=str(
                error,
            ),
        ) from error

    return FindingLocalizationResponse(
        locations=[
            FindingLocationPayload(
                finding_id=location.finding_id,
                status=location.status,
                bbox=(
                    FindingBoundingBoxPayload(
                        **location.bbox.as_dict(),
                    )
                    if location.bbox is not None
                    else None
                ),
                confidence=location.confidence,
            )
            for location in locations
        ],
        metrics=metrics,
    )


@router.post(
    "/internal/v1/findings/finalize",
    response_model=FinalizeResponse,
)
async def finalize_findings(
    request: FinalizeRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> FinalizeResponse:
    """Финализирует findings, не теряя их исходный visual provenance."""
    visual_regions_by_finding_id = {
        finding.finding_id: tuple(
            region.to_domain() for region in finding.visual_regions
        )
        for finding in request.findings
    }

    try:
        summary, findings, metrics = await container.finalize_findings.execute(
            findings=tuple(finding.to_domain() for finding in request.findings),
            experience_by_finding={
                finding_id: tuple(source.to_domain() for source in sources)
                for finding_id, sources in request.experience_by_finding.items()
            },
            normative_candidates=tuple(
                source.to_domain() for source in request.normative_candidates
            ),
            normative_candidates_by_finding={
                finding_id: tuple(source.to_domain() for source in sources)
                for finding_id, sources in request.normative_candidates_by_finding.items()
            },
            **(
                {"normative_scope": request.normative_corpus.model_dump(mode="json")}
                if request.normative_corpus
                else {}
            ),
        )
    except VisionModelError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(error)
        ) from error

    response = FinalizeResponse(
        summary=summary,
        findings=[
            _final_finding_payload(
                finding,
                visual_regions=(
                    visual_regions_by_finding_id.get(
                        finding.finding_id,
                        (),
                    )
                ),
            )
            for finding in findings
        ],
        metrics=metrics,
    )
    if request.document_id is not None:
        return await _bounded_single_response(
            response,
            request,
            container,
            request.findings[0].page if request.findings else 1,
        )
    return response


@router.post("/internal/v1/stages/compare-equipment")
async def compare_equipment_http(payload: dict[str, Any]) -> dict[str, Any]:
    """Готовит EQ-кандидатов из сохранённых фактов производителя."""
    pages = payload.get("pages", [])
    search = payload.get("search", {})
    if not isinstance(pages, list) or not isinstance(search, dict):
        raise HTTPException(422, "Некорректный EQ payload.")
    return compare_equipment_stage(pages, search)


class EquipmentVisionRequest(BaseModel):
    """Одна ограниченная страница PDF производителя для адресного VLM."""

    manufacturer: str = Field(default="", max_length=200)
    model: str = Field(min_length=1, max_length=200)
    variant: str = Field(default="", max_length=200)
    article: str = Field(default="", max_length=200)
    manufacturer_aliases: tuple[str, ...] = Field(default_factory=tuple, max_length=20)
    properties: tuple[str, ...] = Field(default_factory=tuple, max_length=8)
    page: int = Field(ge=1, le=40)
    image_base64: str = Field(max_length=27_000_000)


@router.post("/internal/v1/stages/equipment-document-vision")
async def equipment_document_vision(
    request: EquipmentVisionRequest,
    container: Annotated[ApplicationContainer, Depends(get_container)],
) -> dict[str, Any]:
    """Проверяет точную маркировку и читает не более восьми свойств скана."""
    image = _decode_image(
        encoded=request.image_base64,
        max_bytes=container.settings.pipeline.max_image_bytes,
    )
    if not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(422, "Ожидается PNG страницы документации.")
    use_case = container.extract_equipment_vision
    if use_case is None:
        raise HTTPException(503, "EQ VLM не настроена.")
    try:
        return await use_case.execute(
            manufacturer=request.manufacturer,
            model=request.model,
            variant=request.variant,
            properties=request.properties,
            page=request.page,
            image_bytes=image,
            article=request.article,
            manufacturer_aliases=request.manufacturer_aliases,
        )
    except VisionModelError as error:
        raise HTTPException(503, "Адресная VLM-проверка недоступна.") from error
