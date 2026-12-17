# services/analysis-service/src/pdrd_analysis_service/transport/http/stage_batch_routes.py

"""Document-scoped VLM HTTP API для больших PDF-документов."""

import asyncio
import logging
from collections.abc import (
    Awaitable,
    Callable,
    Sequence,
)
from time import perf_counter
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
)
from pydantic import BaseModel, ValidationError

from pdrd_analysis_service.application.equipment_pipeline import equipment_search_inputs
from pdrd_analysis_service.application.normative_protocol import (
    compact_page_metrics,
    publish_independent,
)
from pdrd_analysis_service.application.performance import stage_profile
from pdrd_analysis_service.application.ports.normative_protocol import (
    NormativeProtocolUnavailable,
)
from pdrd_analysis_service.application.ports.vision_model import (
    VisionModelError,
    VisionModelOutputBudgetError,
)
from pdrd_analysis_service.application.prompt_catalog import prompt_snapshot_digest
from pdrd_analysis_service.application.stage_transport import (
    STAGE_RESPONSE_BYTES,
    archive_stage_items,
)
from pdrd_analysis_service.application.use_cases.document_context import DocumentPage
from pdrd_analysis_service.application.vision_execution import (
    AnalysisCancelledError,
    vision_execution,
)
from pdrd_analysis_service.core.container import (
    ApplicationContainer,
)
from pdrd_analysis_service.transport.http.dependencies import (
    get_container,
)
from pdrd_analysis_service.transport.http.response_budget import response_bytes
from pdrd_analysis_service.transport.http.routes import (
    _finding_draft_payload,
    check_norms_controlled,
    finalize_findings,
    understand_page_controlled,
)
from pdrd_analysis_service.transport.http.schemas import (
    CheckNormsRequest,
    CheckNormsResponse,
    FinalizeResponse,
    UnderstandPageRequest,
    UnderstandPageResponse,
)
from pdrd_analysis_service.transport.http.stage_batch_schemas import (
    CheckNormsStageItemResponse,
    CheckNormsStageRequest,
    CheckNormsStageResponse,
    CheckTechnicalAssignmentStageItemResponse,
    CheckTechnicalAssignmentStageRequest,
    CheckTechnicalAssignmentStageResponse,
    FinalizeStageItemRequest,
    FinalizeStageItemResponse,
    FinalizeStageRequest,
    FinalizeStageResponse,
    TechnicalAssignmentStagePageRequest,
    UnderstandPagesStageItemResponse,
    UnderstandPagesStageRequest,
    UnderstandPagesStageResponse,
)
from pdrd_analysis_service.transport.http.technical_assignment_routes import (
    check_technical_assignment,
)
from pdrd_analysis_service.transport.http.technical_assignment_schemas import (
    CheckTechnicalAssignmentRequest,
    CheckTechnicalAssignmentResponse,
)
from pdrd_analysis_service.transport.http.vision_execution import stage_execution

router = APIRouter()

logger = logging.getLogger(
    "uvicorn.error",
)

_UNDERSTANDING_STAGE = "understanding_sheet"
_TECHNICAL_ASSIGNMENT_STAGE = "checking_technical_assignment"
_CHECKING_STAGE = "checking_requirements"
_FINALIZATION_STAGE = "finalizing_findings"


def _provider_error(error: Exception) -> VisionModelError | None:
    """Читает исходный отказ для старых и новых HTTP-форматов этапа."""
    provider = error if isinstance(error, VisionModelError) else error.__cause__
    return provider if isinstance(provider, VisionModelError) else None


def _validate_stage_size(
    *,
    actual: int,
    maximum: int,
) -> None:
    """Не позволяет одному stage превысить configured page limit."""
    if actual <= maximum:
        return

    raise HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail=(
            "Количество страниц VLM stage "
            f"({actual}) превышает configured limit "
            f"({maximum})."
        ),
    )


async def _is_stage_cancelled(
    *,
    container: ApplicationContainer,
    document_id: UUID,
    stage: str,
    current: int,
    total: int,
) -> bool:
    """Проверяет cancellation непосредственно перед новым VLM item."""
    logger.info(
        ("vlm_stage_item_start document_id=%s stage=%s current=%s total=%s"),
        document_id,
        stage,
        current,
        total,
    )

    probe = container.analysis_progress_probe

    if probe is None:
        return False

    cancelled = await probe.is_cancelled(
        document_id=document_id,
        stage=stage,
        current=current,
        total=total,
    )

    if cancelled:
        logger.info(
            ("vlm_stage_cancelled document_id=%s stage=%s before_item=%s total=%s"),
            document_id,
            stage,
            current,
            total,
        )

    return cancelled


async def _run_stage_items[ItemT, ResultT](
    *,
    container: ApplicationContainer,
    document_id: UUID,
    stage: str,
    items: Sequence[ItemT],
    process: Callable[
        [ItemT],
        Awaitable[ResultT],
    ],
    continue_on_page_failure: bool = False,
) -> list[ResultT] | None:
    """Выполняет stage bounded-concurrently, сохраняя исходный порядок.

    Cancellation не прерывает уже запущенные inference.
    Новые items после обнаружения cancellation больше не стартуют.
    None означает штатную отмену всего этапа; частичный список не возвращается.
    """
    total = len(
        items,
    )

    if total == 0:
        return []

    concurrency = min(
        container.settings.pipeline.vlm_stage_concurrency,
        total,
    )

    results: list[ResultT | None] = [None] * total

    next_index = 0

    stop_event = asyncio.Event()

    state_lock = asyncio.Lock()

    first_error: Exception | None = None
    first_error_page = 0

    cancelled_before: int | None = None

    async def claim_next() -> tuple[int, ItemT] | None:
        nonlocal next_index

        async with state_lock:
            if stop_event.is_set() or next_index >= total:
                return None

            index = next_index

            next_index += 1

            return (
                index,
                items[index],
            )

    async def process_with_retry(item: ItemT, current: int) -> ResultT:
        """Сохраняет измерение всей страницы, включая завершившиеся и неудачные повторы."""
        with stage_profile(
            document_id=str(document_id),
            stage=stage,
            page=getattr(item, "page_number", current),
        ) as profile:
            result = await process_with_retry_inner(item, current)
            if isinstance(result, BaseModel) and isinstance(
                getattr(result, "metrics", None), dict
            ):
                result = result.model_copy(
                    update={
                        "metrics": {
                            **result.metrics,
                            "execution_profile": profile.result(),
                        }
                    }
                )
            return result

    async def process_with_retry_inner(item: ItemT, current: int) -> ResultT:
        """Повторяет только временно недоступную страницу, освободив слот провайдера.

        Успешные соседние страницы остаются в results. Неизвестная программная
        ошибка, неверный контекст и исчерпанный бюджет не скрываются повтором.
        """
        settings = container.settings.pipeline
        failures = []
        waited_ms = 0.0
        for attempt in range(settings.vlm_stage_transient_retries + 1):
            try:
                result = await process(item)
                if (
                    failures
                    and isinstance(result, BaseModel)
                    and isinstance(getattr(result, "metrics", None), dict)
                ):
                    result = result.model_copy(
                        update={
                            "metrics": {
                                **result.metrics,
                                "stage_retry": {
                                    "attempts": attempt + 1,
                                    "backoff_ms": waited_ms,
                                    "failed_attempts": failures,
                                },
                            }
                        }
                    )
                return result
            except (HTTPException, VisionModelError) as error:
                provider = _provider_error(error)
                if (
                    provider is None
                    or not provider.retryable
                    or attempt >= settings.vlm_stage_transient_retries
                ):
                    raise
                delay = min(
                    60.0,
                    max(
                        settings.vlm_stage_retry_delay_seconds * (attempt + 1),
                        provider.retry_after_seconds,
                    ),
                )
                failures.append(
                    {
                        "status": provider.status_code,
                        "code": provider.error_code,
                        "reason": provider.reason_code,
                        "metrics": provider.metrics.as_dict()
                        if provider.metrics
                        else None,
                    }
                )
                logger.warning(
                    "vlm_stage_item_retry document_id=%s stage=%s current=%s total=%s attempt=%s status=%s delay=%.2f",
                    document_id,
                    stage,
                    current,
                    total,
                    attempt + 1,
                    provider.status_code,
                    delay,
                )
                started_wait = perf_counter()
                while True:
                    if await _is_stage_cancelled(
                        container=container,
                        document_id=document_id,
                        stage=stage,
                        current=current,
                        total=total,
                    ):
                        raise AnalysisCancelledError(
                            "Анализ отменён во время ожидания провайдера."
                        ) from error
                    if stop_event.is_set():
                        raise AnalysisCancelledError(
                            "Этап остановлен после ошибки другой страницы."
                        ) from error
                    if delay <= 0:
                        break
                    interval = min(1.0, delay)
                    await asyncio.sleep(interval)
                    delay -= interval
                waited_ms += round((perf_counter() - started_wait) * 1000, 2)
        raise RuntimeError("Не выполнена ни одна попытка страницы.")

    async def worker() -> None:
        nonlocal first_error, first_error_page
        nonlocal cancelled_before

        while True:
            claimed = await claim_next()

            if claimed is None:
                return

            index, item = claimed

            current = index + 1

            if await _is_stage_cancelled(
                container=container,
                document_id=document_id,
                stage=stage,
                current=current,
                total=total,
            ):
                async with state_lock:
                    if cancelled_before is None:
                        cancelled_before = current

                    stop_event.set()

                return

            try:
                with vision_execution(
                    stage_execution(
                        container.analysis_progress_probe,
                        document_id=document_id,
                        stage=stage,
                        current=current,
                        total=total,
                    )
                ):
                    result = await process_with_retry(item, current)

            except asyncio.CancelledError:
                raise

            except Exception as error:
                provider = _provider_error(error)
                page = getattr(item, "page_number", current)
                independent_failure = (
                    continue_on_page_failure
                    and provider is not None
                    and (
                        isinstance(provider, VisionModelOutputBudgetError)
                        or provider.reason_code
                        in {"context_length_exceeded", "multimodal_input_error"}
                    )
                )
                async with state_lock:
                    if first_error is None or (
                        _is_cancellation_error(first_error)
                        and not _is_cancellation_error(error)
                    ):
                        first_error = error
                        first_error_page = page

                    if not independent_failure:
                        stop_event.set()

                if not independent_failure:
                    return
                logger.warning(
                    "check_norms_page_incomplete document_id=%s page=%s reason=%s",
                    document_id,
                    page,
                    provider.reason_code or "output_budget_exhausted",
                )
                continue

            results[index] = result

            logger.info(
                ("vlm_stage_item_complete document_id=%s stage=%s current=%s total=%s"),
                document_id,
                stage,
                current,
                total,
            )

    await asyncio.gather(
        *(
            worker()
            for _ in range(
                concurrency,
            )
        )
    )

    if first_error is not None:
        if _is_cancellation_error(first_error):
            return None
        provider = _provider_error(first_error)
        reporter = getattr(container.analysis_progress_probe, "report_failure", None)
        if reporter is not None and provider is not None:
            reason = provider.reason_code or (
                "output_budget_exhausted"
                if isinstance(provider, VisionModelOutputBudgetError)
                else "provider_unknown_error"
            )
            await reporter(
                document_id=document_id,
                stage=stage,
                reason=reason,
                page=first_error_page,
            )
        raise first_error

    if cancelled_before is not None:
        return None

    if any(item is None for item in results):
        raise RuntimeError(
            "VLM stage завершился без части результатов.",
        )

    return [item for item in results if item is not None]


def _is_cancellation_error(error: Exception) -> bool:
    """Отличает штатную отмену от настоящей ошибки, которую отмена не должна скрыть."""
    return isinstance(error, AnalysisCancelledError) or (
        isinstance(error, HTTPException)
        and error.status_code == 409
        and isinstance(error.detail, dict)
        and error.detail.get("code") == "analysis_cancelled"
    )


@router.post(
    "/internal/v1/stages/understand-pages",
    response_model=UnderstandPagesStageResponse,
)
async def understand_pages_stage(
    request: UnderstandPagesStageRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> UnderstandPagesStageResponse:
    """Понимает страницы с bounded concurrency shared-vlm."""
    _validate_stage_size(
        actual=len(
            request.items,
        ),
        maximum=container.settings.pipeline.max_stage_pages,
    )

    async def process(
        item: UnderstandPageRequest,
    ) -> UnderstandPageResponse:
        async def should_stop() -> bool:
            """Не запускает следующую порцию строк после отмены владельцем задания."""
            return await _is_stage_cancelled(
                container=container,
                document_id=request.document_id,
                stage=_UNDERSTANDING_STAGE,
                current=request.items.index(item) + 1,
                total=len(request.items),
            )

        return await understand_page_controlled(
            request=item,
            container=container,
            should_stop=should_stop
            if container.analysis_progress_probe is not None
            else None,
        )

    responses = await _run_stage_items(
        container=container,
        document_id=request.document_id,
        stage=_UNDERSTANDING_STAGE,
        items=request.items,
        process=process,
    )

    if responses is None:
        return UnderstandPagesStageResponse(items=[], cancelled=True)

    result = [
        UnderstandPagesStageItemResponse(
            page_number=item.page_number,
            result=response,
        )
        for item, response in zip(
            request.items,
            responses,
            strict=True,
        )
    ]

    logger.info(
        ("vlm_stage_complete document_id=%s stage=%s pages=%s concurrency=%s"),
        request.document_id,
        _UNDERSTANDING_STAGE,
        len(
            request.items,
        ),
        container.settings.pipeline.vlm_stage_concurrency,
    )

    identities = equipment_search_inputs(
        [
            {
                "page_number": item.page_number,
                "facts": item.result.facts.model_dump(mode="json"),
            }
            for item, source in zip(result, request.items, strict=True)
            if source.use_equipment_web_search
        ]
    )
    logger.info(
        "eq_search_plan job=%s pages=%d products=%d",
        request.document_id,
        len(result),
        len(identities),
    )
    return UnderstandPagesStageResponse(
        items=result, equipment_search_identities=identities
    )


@router.post(
    "/internal/v1/stages/check-technical-assignment",
    response_model=CheckTechnicalAssignmentStageResponse,
)
async def check_technical_assignment_stage(
    request: CheckTechnicalAssignmentStageRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> CheckTechnicalAssignmentStageResponse:
    """Выполняет T-first с bounded concurrency shared-vlm."""
    _validate_stage_size(
        actual=len(
            request.items,
        ),
        maximum=container.settings.pipeline.max_stage_pages,
    )

    async def process(
        item: TechnicalAssignmentStagePageRequest,
    ) -> CheckTechnicalAssignmentResponse:
        return await check_technical_assignment(
            request=CheckTechnicalAssignmentRequest(
                page_number=item.page_number,
                extracted_text=item.extracted_text,
                page_facts=item.page_facts,
                image_base64=item.image_base64,
                technical_assignment_id=(request.technical_assignment_id),
                analysis_document_id=(request.analysis_document_id),
                section_id=request.section_id,
                source_file=request.source_file,
                source_sha256=request.source_sha256,
                requirements=request.requirements,
            ),
            container=container,
        )

    responses = await _run_stage_items(
        container=container,
        document_id=request.document_id,
        stage=_TECHNICAL_ASSIGNMENT_STAGE,
        items=request.items,
        process=process,
    )

    if responses is None:
        return CheckTechnicalAssignmentStageResponse(items=[], cancelled=True)

    result = [
        CheckTechnicalAssignmentStageItemResponse(
            page_number=item.page_number,
            result=response,
        )
        for item, response in zip(
            request.items,
            responses,
            strict=True,
        )
    ]

    logger.info(
        ("vlm_stage_complete document_id=%s stage=%s pages=%s concurrency=%s"),
        request.document_id,
        _TECHNICAL_ASSIGNMENT_STAGE,
        len(
            request.items,
        ),
        container.settings.pipeline.vlm_stage_concurrency,
    )

    return CheckTechnicalAssignmentStageResponse(
        items=result,
    )


@router.post(
    "/internal/v1/stages/check-norms",
    response_model=CheckNormsStageResponse,
)
async def check_norms_stage(
    request: CheckNormsStageRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> CheckNormsStageResponse:
    """Проверяет N/T/U с bounded concurrency shared-vlm."""
    _validate_stage_size(
        actual=len(
            request.items,
        ),
        maximum=container.settings.pipeline.max_stage_pages,
    )

    independent = None
    catalog_current = 0
    review = getattr(container, "independent_normative_review", None)
    if review is not None and request.normative_corpus is not None:

        async def check_catalog_cancellation() -> None:
            """Отмена чтения корпуса не попадает в n8n как программная ошибка."""
            if await _is_stage_cancelled(
                container=container,
                document_id=request.document_id,
                stage=_CHECKING_STAGE,
                current=catalog_current,
                total=len(request.items),
            ):
                raise AnalysisCancelledError(
                    "Нормативная проверка отменена при чтении корпуса."
                )

        scope = request.normative_corpus
        try:
            independent = await review.execute(
                document_id=str(request.document_id),
                section_id=str(scope.section_id),
                document_ids=tuple(str(value) for value in scope.document_ids),
                generation_ids={
                    str(key): str(value) for key, value in scope.generation_ids.items()
                },
                assessed_on=scope.assessed_on.isoformat()
                if scope.assessed_on
                else None,
                pages=tuple(
                    DocumentPage(
                        item.page_number,
                        item.extracted_text,
                        "",
                        item.page_facts.to_domain().document_facts,
                    )
                    for item in request.items
                ),
                check_cancellation=check_catalog_cancellation,
            )
        except AnalysisCancelledError:
            return CheckNormsStageResponse(items=[], cancelled=True)

    checkpoints = getattr(container, "normative_checkpoints", None)
    runtime = getattr(container, "vlm_runtime", None)
    snapshot = prompt_snapshot_digest()
    checkpoint_settings = (
        (
            container.settings.pipeline.model_dump_json(),
            container.settings.vlm.model_dump_json(exclude={"cache"}),
        )
        if checkpoints and snapshot
        else None
    )

    async def process(
        item: CheckNormsRequest,
    ) -> CheckNormsResponse:
        async def check_cancellation() -> None:
            """Отмена перед продолжением не запускает следующую GPU-порцию листа."""
            if await _is_stage_cancelled(
                container=container,
                document_id=request.document_id,
                stage=_CHECKING_STAGE,
                current=request.items.index(item) + 1,
                total=len(request.items),
            ):
                raise HTTPException(
                    409,
                    detail={
                        "code": "analysis_cancelled",
                        "message": "Анализ отменён между порциями нормативной проверки.",
                    },
                )

        key = None
        identity = (
            await runtime.cache_identity() if checkpoint_settings and runtime else None
        )
        if identity is not None:
            key = checkpoints.key(
                str(request.document_id),
                snapshot,
                identity,
                *checkpoint_settings,
                item.model_dump_json(),
            )
            cached = await checkpoints.load(key)
            if cached is not None:
                try:
                    restored = CheckNormsResponse.model_validate_json(cached)
                except ValidationError:
                    logger.warning(
                        "normative_checkpoint_invalid document_id=%s page=%s",
                        request.document_id,
                        item.page_number,
                    )
                else:
                    restored.metrics["page_checkpoint_reused"] = True
                    return restored

        result = await check_norms_controlled(
            request=item,
            container=container,
            check_cancellation=check_cancellation
            if container.analysis_progress_probe is not None
            else None,
        )
        if key is not None and await runtime.cache_identity() == identity:
            await checkpoints.save(key, result.model_dump_json())
        return result

    responses = await _run_stage_items(
        container=container,
        document_id=request.document_id,
        stage=_CHECKING_STAGE,
        items=request.items,
        process=process,
        continue_on_page_failure=True,
    )

    if responses is None:
        return CheckNormsStageResponse(items=[], cancelled=True)

    if independent is not None:
        catalog_current = len(request.items)
        by_page = {
            item.page_number: response
            for item, response in zip(request.items, responses, strict=True)
        }
        for finding in independent.findings:
            by_page[finding.page].findings.append(_finding_draft_payload(finding))
        try:
            projected = await publish_independent(
                writer=container.normative_protocol_writer,
                result=independent,
                document_id=request.document_id,
                scope=request.normative_corpus,
                page_metrics=tuple(
                    {"page_number": item.page_number, "metrics": response.metrics}
                    for item, response in zip(request.items, responses, strict=True)
                ),
                check_cancellation=check_catalog_cancellation,
            )
        except AnalysisCancelledError:
            return CheckNormsStageResponse(items=[], cancelled=True)
        except NormativeProtocolUnavailable as error:
            raise HTTPException(503, str(error)) from error
        reference = projected["requirement_plan"]["protocol"]
        for response in responses:
            compact_page_metrics(response.metrics, reference)
        responses[0].metrics["independent_normative"] = projected
    else:
        responses[0].metrics["independent_normative"] = {
            "mode": "corpus_scope_missing"
            if request.normative_corpus is None
            else "review_not_configured",
            "corpus_received": request.normative_corpus is not None,
            "corpus_state": "not_prepared",
            "requirements": 0,
            "source_complete": False,
            "normative_coverage": "incomplete",
            "normative_atomic_check": "unavailable",
            "reason": "Опубликованный workflow не передал выбранный нормативный корпус."
            if request.normative_corpus is None
            else "Независимая проверка корпуса не настроена в сервисе.",
        }

    result = [
        CheckNormsStageItemResponse(
            page_number=item.page_number,
            result=response,
        )
        for item, response in zip(
            request.items,
            responses,
            strict=True,
        )
    ]

    logger.info(
        ("vlm_stage_complete document_id=%s stage=%s pages=%s concurrency=%s"),
        request.document_id,
        _CHECKING_STAGE,
        len(
            request.items,
        ),
        container.settings.pipeline.vlm_stage_concurrency,
    )

    response = CheckNormsStageResponse(items=result)
    payload_bytes = await response_bytes(response)
    logger.info(
        "check_norms_transport document_id=%s pages=%s bytes_or_lower_bound=%s protocol_id=%s",
        request.document_id,
        len(result),
        payload_bytes,
        reference["protocol_id"] if independent else "none",
    )
    if payload_bytes > STAGE_RESPONSE_BYTES:

        async def check_result_cancellation():
            """Отмена проверяется и при выгрузке обязательных findings."""
            if await _is_stage_cancelled(
                container=container,
                document_id=request.document_id,
                stage=_CHECKING_STAGE,
                current=len(result),
                total=len(result),
            ):
                raise AnalysisCancelledError(
                    "Анализ отменён перед публикацией результатов."
                )

        try:
            ref = await archive_stage_items(
                items=[item.model_dump(mode="json") for item in result],
                document_id=request.document_id,
                scope=request.normative_corpus,
                writer=container.normative_protocol_writer,
                check_cancellation=check_result_cancellation,
            )
        except AnalysisCancelledError:
            return CheckNormsStageResponse(items=[], cancelled=True)
        except NormativeProtocolUnavailable as error:
            raise HTTPException(503, str(error)) from error
        response = CheckNormsStageResponse(items=[], results_reference=ref)
    return response


@router.post(
    "/internal/v1/stages/finalize",
    response_model=FinalizeStageResponse,
)
async def finalize_stage(
    request: FinalizeStageRequest,
    container: Annotated[
        ApplicationContainer,
        Depends(
            get_container,
        ),
    ],
) -> FinalizeStageResponse:
    """Финализирует страницы с bounded concurrency shared-vlm."""
    _validate_stage_size(
        actual=len(
            request.items,
        ),
        maximum=container.settings.pipeline.max_stage_pages,
    )

    async def process(
        item: FinalizeStageItemRequest,
    ) -> FinalizeResponse:
        return await finalize_findings(
            request=item.request.model_copy(
                update={"normative_corpus": request.normative_corpus}
            )
            if request.normative_corpus
            else item.request,
            container=container,
        )

    responses = await _run_stage_items(
        container=container,
        document_id=request.document_id,
        stage=_FINALIZATION_STAGE,
        items=request.items,
        process=process,
    )

    if responses is None:
        return FinalizeStageResponse(items=[], cancelled=True)

    result = [
        FinalizeStageItemResponse(
            page_number=item.page_number,
            result=response,
        )
        for item, response in zip(
            request.items,
            responses,
            strict=True,
        )
    ]

    logger.info(
        ("vlm_stage_complete document_id=%s stage=%s pages=%s concurrency=%s"),
        request.document_id,
        _FINALIZATION_STAGE,
        len(
            request.items,
        ),
        container.settings.pipeline.vlm_stage_concurrency,
    )

    response = FinalizeStageResponse(items=result)
    if await response_bytes(response) > STAGE_RESPONSE_BYTES:

        async def check_final_result_cancellation():
            """Не публикует большой результат отменённой финализации."""
            if await _is_stage_cancelled(
                container=container,
                document_id=request.document_id,
                stage=_FINALIZATION_STAGE,
                current=len(result),
                total=len(result),
            ):
                raise AnalysisCancelledError(
                    "Финализация отменена перед публикацией результатов."
                )

        try:
            reference = await archive_stage_items(
                items=[item.model_dump(mode="json") for item in result],
                document_id=request.document_id,
                scope=request.normative_corpus,
                writer=container.normative_protocol_writer,
                check_cancellation=check_final_result_cancellation,
            )
        except AnalysisCancelledError:
            return FinalizeStageResponse(items=[], cancelled=True)
        except NormativeProtocolUnavailable as error:
            raise HTTPException(503, str(error)) from error
        response = FinalizeStageResponse(items=[], results_reference=reference)
    return response
