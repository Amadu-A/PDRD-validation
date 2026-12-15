# services/analysis-service/src/pdrd_analysis_service/core/container.py

"""Сборка зависимостей сервиса анализа."""

from dataclasses import dataclass

from pdrd_analysis_service.application.equipment_vision import ExtractEquipmentVision
from pdrd_analysis_service.application.independent_normative import (
    IndependentNormativeReview,
)
from pdrd_analysis_service.application.limited_vision import LimitedVisionModel
from pdrd_analysis_service.application.ports.analysis_progress import (
    AnalysisProgressProbe,
)
from pdrd_analysis_service.application.ports.normative_protocol import (
    NormativeProtocolWriter,
)
from pdrd_analysis_service.application.sheet import SheetReader
from pdrd_analysis_service.application.use_cases import (
    AugmentProjectContext,
    BuildNormativeQueries,
    BuildProjectContextQuery,
    CheckPageAgainstNorms,
    CheckReadiness,
    FinalizeFindings,
    LocalizeFindings,
    UnderstandPage,
    ValidateProjectContext,
)
from pdrd_analysis_service.application.use_cases.document_context import (
    CheckCrossPageConsistency,
    DocumentContextOptions,
)
from pdrd_analysis_service.application.use_cases.technical_assignment_validation import (
    CheckPageAgainstTechnicalAssignment,
)
from pdrd_analysis_service.core.settings import (
    Settings,
    get_settings,
)
from pdrd_analysis_service.infrastructure.analysis_progress import (
    HttpAnalysisProgressProbe,
)
from pdrd_analysis_service.infrastructure.image_cropper import PilImageCropper
from pdrd_analysis_service.infrastructure.normative_checkpoints import (
    NormativeCheckpoints,
)
from pdrd_analysis_service.infrastructure.normative_protocol import (
    HttpNormativeProtocolWriter,
)
from pdrd_analysis_service.infrastructure.normative_requirements import (
    HttpNormativeRequirementsReader,
)
from pdrd_analysis_service.infrastructure.sheet_reader import HttpSheetReader
from pdrd_analysis_service.infrastructure.vllm import (
    VllmStructuredVisionModel,
)
from pdrd_analysis_service.infrastructure.vllm_cache import (
    CachedStructuredVisionModel,
)
from pdrd_analysis_service.infrastructure.vllm_runtime import VllmRuntime


@dataclass(frozen=True, slots=True)
class ApplicationContainer:
    """Зависимости работающего сервиса анализа."""

    settings: Settings

    understand_page: UnderstandPage

    build_normative_queries: BuildNormativeQueries

    check_page_against_norms: CheckPageAgainstNorms

    check_page_against_technical_assignment: CheckPageAgainstTechnicalAssignment

    finalize_findings: FinalizeFindings
    localize_findings: LocalizeFindings

    check_readiness: CheckReadiness
    check_cross_page_consistency: CheckCrossPageConsistency | None = None

    validate_project_context: ValidateProjectContext | None = None

    build_project_context_query: BuildProjectContextQuery | None = None

    augment_project_context: AugmentProjectContext | None = None

    analysis_progress_probe: AnalysisProgressProbe | None = None
    extract_equipment_vision: ExtractEquipmentVision | None = None
    independent_normative_review: IndependentNormativeReview | None = None
    normative_protocol_writer: NormativeProtocolWriter | None = None
    vlm_runtime: VllmRuntime | None = None
    normative_checkpoints: NormativeCheckpoints | None = None
    sheet_reader: SheetReader | None = None


def build_container() -> ApplicationContainer:
    """Собирает concrete runtime dependencies."""
    settings = get_settings()
    thinking = (
        settings.vlm.enable_thinking if settings.vlm.send_thinking_setting else None
    )
    runtime = VllmRuntime(
        settings.vlm.base_url,
        settings.vlm.model,
        settings.vlm.runtime_namespace,
        settings.vlm.health_timeout_seconds,
        request_profile=f"{thinking}|{settings.vlm.max_retry_num_predict}",
    )

    shared_vlm = VllmStructuredVisionModel(
        base_url=settings.vlm.base_url,
        model=settings.vlm.model,
        request_timeout_seconds=(settings.vlm.request_timeout_seconds),
        connect_timeout_seconds=(settings.vlm.connect_timeout_seconds),
        health_timeout_seconds=(settings.vlm.health_timeout_seconds),
        max_attempts=(settings.vlm.max_attempts),
        retry_backoff_seconds=(settings.vlm.retry_backoff_seconds),
        max_retry_num_predict=(settings.vlm.max_retry_num_predict),
        runtime=runtime,
        enable_thinking=thinking,
    )

    vision_model = CachedStructuredVisionModel(
        delegate=LimitedVisionModel(
            shared_vlm,
            max_concurrent=settings.pipeline.vlm_stage_concurrency,
            token_budget=settings.pipeline.vlm_inflight_token_budget,
        ),
        provider_identity=(
            f"{settings.vlm.base_url.rstrip('/')}|{settings.vlm.model}|"
            f"{thinking}|{settings.vlm.max_retry_num_predict}"
        ),
        root_path=(settings.vlm.cache.root_path),
        namespace=(settings.vlm.cache.namespace),
        ttl_seconds=(settings.vlm.cache.ttl_seconds),
        enabled=(settings.vlm.cache.enabled),
        runtime_identity=runtime.cache_identity,
    )

    progress_probe = HttpAnalysisProgressProbe(
        base_url=settings.progress.base_url,
        request_timeout_seconds=(settings.progress.request_timeout_seconds),
        connect_timeout_seconds=(settings.progress.connect_timeout_seconds),
    )

    return ApplicationContainer(
        sheet_reader=HttpSheetReader(settings.document_service_url),
        settings=settings,
        vlm_runtime=runtime,
        normative_checkpoints=NormativeCheckpoints(
            settings.vlm.cache.root_path, settings.vlm.cache.ttl_seconds
        ),
        normative_protocol_writer=HttpNormativeProtocolWriter(
            settings.progress.base_url
        ),
        independent_normative_review=(
            IndependentNormativeReview(
                HttpNormativeRequirementsReader(
                    base_url=settings.normative_plan.knowledge_base_url,
                    timeout_seconds=settings.normative_plan.catalog_timeout_seconds,
                )
            )
            if settings.normative_plan.enabled
            else None
        ),
        extract_equipment_vision=ExtractEquipmentVision(vision_model),
        check_cross_page_consistency=(
            CheckCrossPageConsistency(
                vision_model=vision_model,
                options=DocumentContextOptions(
                    max_related_facts_per_page=settings.document_context.max_related_facts_per_page,
                    max_text_sources_per_page=settings.document_context.max_text_sources_per_page,
                    semantic_threshold=settings.document_context.semantic_threshold,
                    max_cross_page_candidates=settings.document_context.max_cross_page_candidates,
                    max_evidence_sources_per_finding=settings.document_context.max_evidence_sources_per_finding,
                    max_saved_evidence_sources_per_finding=settings.document_context.max_saved_evidence_sources_per_finding,
                    validation_batch_size=settings.document_context.validation_batch_size,
                    validation_num_predict=settings.document_context.validation_num_predict,
                ),
            )
            if settings.document_context.enabled
            else None
        ),
        understand_page=UnderstandPage(
            vision_model=vision_model,
            num_predict=(settings.pipeline.page_facts_num_predict),
            max_facts_per_page=settings.pipeline.max_facts_per_page,
            image_cropper=PilImageCropper(),
            max_graphical_crops=settings.pipeline.max_graphical_crops,
        ),
        build_normative_queries=BuildNormativeQueries(
            max_queries=(settings.pipeline.max_normative_queries),
            requirement_plan_enabled=settings.normative_plan.enabled,
            max_additional_queries=settings.normative_plan.max_additional_queries,
            priority_documents_by_section=settings.normative_plan.priority_documents_by_section,
        ),
        check_page_against_norms=(
            CheckPageAgainstNorms(
                vision_model=vision_model,
                num_predict=(settings.pipeline.norm_check_num_predict),
                max_issues=(settings.pipeline.max_issues),
                normative_text_limit=(settings.pipeline.normative_text_limit),
                requirement_plan_enabled=settings.normative_plan.enabled,
            )
        ),
        check_page_against_technical_assignment=(
            CheckPageAgainstTechnicalAssignment(
                vision_model=vision_model,
                num_predict=(settings.pipeline.technical_assignment_num_predict),
                batch_size=(settings.pipeline.technical_assignment_batch_size),
                requirement_text_limit=(
                    settings.pipeline.technical_assignment_requirement_text_limit
                ),
            )
        ),
        finalize_findings=FinalizeFindings(
            vision_model=vision_model,
            num_predict=(settings.pipeline.final_num_predict),
            batch_size=(settings.pipeline.final_batch_size),
            experience_context_limit=(settings.pipeline.experience_context_limit),
            experience_min_score=(settings.pipeline.experience_min_score),
        ),
        localize_findings=LocalizeFindings(
            vision_model=vision_model,
            num_predict=(settings.pipeline.finding_location_num_predict),
        ),
        check_readiness=CheckReadiness(
            vision_model=vision_model,
        ),
        validate_project_context=(
            ValidateProjectContext(
                vision_model=vision_model,
                classify_batch_size=(settings.project_context.classify_batch_size),
                classify_num_predict=(settings.project_context.classify_num_predict),
                min_text_length=(settings.project_context.min_text_length),
                reject_confidence=(settings.project_context.reject_confidence),
            )
        ),
        build_project_context_query=(
            BuildProjectContextQuery(
                source_text_limit=(settings.project_context.query_source_text_limit),
            )
        ),
        augment_project_context=(
            AugmentProjectContext(
                context_text_limit=(settings.project_context.context_text_limit),
            )
        ),
        analysis_progress_probe=(progress_probe),
    )
