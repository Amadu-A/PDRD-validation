# services/analysis-service/src/pdrd_analysis_service/application/use_cases/normative.py

"""Подготовка источников и инженерная проверка физической страницы проекта."""

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from pdrd_analysis_service.application.candidate_trace import trace_candidate
from pdrd_analysis_service.application.engineering_plan import (
    bind_candidate_assertion,
    candidate_engineering_context,
    engineering_plan,
)
from pdrd_analysis_service.application.engineering_program import (
    augment_page_findings,
    prepare_page_program,
)
from pdrd_analysis_service.application.engineering_review import engineering_questions
from pdrd_analysis_service.application.json_schemas import (
    build_normative_check_schema,
)
from pdrd_analysis_service.application.ports.vision_model import (
    StructuredVisionModel,
    VisionModelError,
    VisionModelOutputBudgetError,
)
from pdrd_analysis_service.application.prompt_catalog import base_text, instruction
from pdrd_analysis_service.application.prompts import (
    build_experience_query,
    build_normative_check_prompt,
)
from pdrd_analysis_service.application.sheet import current_sheet
from pdrd_analysis_service.application.sheet_detail import LegendReader
from pdrd_analysis_service.application.sheet_evidence import (
    cell_questions,
    check_observations,
)
from pdrd_analysis_service.application.use_cases.common import (
    ViolationCandidateSelection,
    build_basis,
    category,
    confidence,
    finding_status,
    select_violation_candidates,
    severity,
    string_tuple,
)
from pdrd_analysis_service.application.use_cases.duplicate_positions import (
    duplicate_position_id,
    recover_duplicate_positions,
)
from pdrd_analysis_service.application.use_cases.finding_visual_regions import (
    parse_finding_visual_regions,
)
from pdrd_analysis_service.domain.analysis import (
    DocumentContextSource,
    FindingDraft,
    GenerationMetrics,
    NormativeSource,
    PageFacts,
    TechnicalAssignmentConflictCandidate,
    TechnicalAssignmentSource,
    UserPackageSource,
)
from pdrd_analysis_service.domain.project_context import ProjectContextSource

logger = logging.getLogger(
    "uvicorn.error",
)

_NORMATIVE_PROBE_BATCH_SIZE = 10
_NORMATIVE_PROBE_NUM_PREDICT = 4000
_NORMATIVE_MAX_PROBE_ROUNDS = 3
_NORMATIVE_DENSE_UNIQUE_RATIO = 0.70

_HIGH_RECALL_FINDING_POLICY = base_text("normative.discovery")


def _candidate_batch_instruction(
    *,
    capacity: int,
    existing_candidates: tuple[
        dict[str, Any],
        ...,
    ],
) -> str:
    """Строит continuation instruction без semantic backend filtering."""
    if existing_candidates:
        existing_lines = [
            (
                f"{index}. "
                f"comment={str(candidate.get('comment', '')).strip()!r}; "
                f"evidence={str(candidate.get('evidence', '')).strip()!r}"
            )
            for index, candidate in enumerate(
                existing_candidates,
                start=1,
            )
        ]

        existing_text = "\n".join(
            existing_lines,
        )

    else:
        existing_text = "Список пуст: это первый candidate batch."

    return instruction(
        "normative.continuation", capacity=capacity, existing_text=existing_text
    ).strip()


def _sum_optional_ints(
    values: tuple[
        int | None,
        ...,
    ],
) -> int | None:
    """Суммирует available token counters нескольких VLM calls."""
    present = tuple(value for value in values if value is not None)

    if not present:
        return None

    return sum(
        present,
    )


def _combine_generation_metrics(
    metrics: list[GenerationMetrics,],
) -> GenerationMetrics:
    """Объединяет метрики adaptive VLM calls одного logical stage."""
    if not metrics:
        raise RuntimeError(
            "Adaptive normative discovery не выполнил ни одного VLM call.",
        )

    if len(metrics) == 1:
        return metrics[0]

    return GenerationMetrics(
        attempt=max(metric.attempt for metric in metrics),
        done_reason=metrics[-1].done_reason,
        requested_num_predict=sum(metric.requested_num_predict for metric in metrics),
        total_duration_ms=sum(metric.total_duration_ms for metric in metrics),
        load_duration_ms=sum(metric.load_duration_ms for metric in metrics),
        prompt_eval_count=_sum_optional_ints(
            tuple(metric.prompt_eval_count for metric in metrics)
        ),
        eval_count=_sum_optional_ints(tuple(metric.eval_count for metric in metrics)),
        content_length=sum(metric.content_length for metric in metrics),
        thinking_length=sum(metric.thinking_length for metric in metrics),
        slot_wait_ms=sum(metric.slot_wait_ms for metric in metrics),
    )


@dataclass(frozen=True, slots=True)
class BuildNormativeQueries:
    """Строит retrieval queries без обращения к VLM."""

    max_queries: int = 7
    requirement_plan_enabled: bool = False
    max_additional_queries: int = 4
    priority_documents_by_section: dict[str, list[str]] = field(default_factory=dict)

    def baseline_count(
        self,
        *,
        page_facts: PageFacts,
        extracted_text: str,
        project_context_texts: tuple[str, ...] = (),
    ) -> int:
        """Сохраняет границу базовых запросов для раздельных retrieval-бюджетов N и T/U."""
        return len(
            replace(self, requirement_plan_enabled=False).execute(
                page_facts=page_facts,
                extracted_text=extracted_text,
                project_context_texts=project_context_texts,
            )
        )

    def execute(
        self,
        *,
        page_facts: PageFacts,
        extracted_text: str,
        project_context_texts: tuple[
            str,
            ...,
        ] = (),
        section_id: str | None = None,
    ) -> tuple[
        str,
        ...,
    ]:
        """Строит нейтральные запросы к Knowledge Service."""
        queries = [
            query.strip() for query in page_facts.normative_queries if query.strip()
        ]

        objects = "; ".join(
            page_facts.objects[:10],
        )

        connections = "; ".join(
            page_facts.connections[:8],
        )

        labels = "; ".join(
            page_facts.labels[:10],
        )

        pz_hint = " ".join(text[:300] for text in project_context_texts[:3])
        plan = engineering_plan(page_facts, extracted_text)
        parameters = "; ".join(
            f"{item['object']}: {item['property']} {item['value']} {item['unit']}; {item['scope']}"
            for item in plan
        )

        queries.append(
            (
                "Подобрать применимые требования "
                "для проверки инженерного листа. "
                f"Дисциплина: {page_facts.discipline}. "
                f"Тип листа: {page_facts.page_type}. "
                f"Содержание: {page_facts.summary}. "
                f"Объекты: {objects}. "
                f"Связи: {connections}. "
                f"Обозначения: {labels}. "
                f"Контекст ПЗ проекта: {pz_hint}"
                f" Принятые инженерные параметры для поиска обоснования: {parameters}"
                f" Проверочные темы: {'; '.join(engineering_questions(page_facts, extracted_text))}"
            ).strip()
        )

        if not plan and page_facts.page_type.casefold() in {
            "title",
            "cover",
            "title_page",
            "contents",
            "титульный лист",
            "содержание",
        }:
            # Реквизиты титула не заменяют инженерные вопросы и не нужны в общем embedding.
            # Исходные факты, индивидуальные запросы и полный T-first feed сохраняются.
            queries[-1] = (
                f"Дисциплина: {page_facts.discipline}. Оформление титульного листа и содержания проекта: "
                "обозначение документа, наименование, состав и нумерация листов; применимые требования."
            )

        # Предметные вопросы используют те же факты и роли, что discovery и finalization.
        # Число retrieval-запросов остаётся ограниченным существующим max_queries.
        focused = [
            f"{item['object']}; {item['property']}: {item['value']} {item['unit']}; "
            f"условия {item['scope']}; {item['question']}"
            for item in plan[:3]
        ]
        queries = [*focused, *queries[:-1], queries[-1]] if focused else queries
        if len(queries) > self.max_queries:
            queries = [*queries[: max(0, self.max_queries - 1)], queries[-1]]

        if not queries and extracted_text.strip():
            queries.append(
                "Подобрать применимые нормативные требования: " + extracted_text[:1800]
            )

        result: list[str,] = []

        seen: set[str,] = set()

        for query in queries:
            normalized = re.sub(r"\s+", " ", query).strip()

            if not normalized or normalized in seen:
                continue

            seen.add(
                normalized,
            )

            result.append(
                normalized,
            )

        original = tuple(result[: self.max_queries])
        if not self.requirement_plan_enabled:
            return original
        from pdrd_analysis_service.domain.requirement_queries import (
            independent_requirement_queries,
        )

        additional = independent_requirement_queries(
            discipline=page_facts.discipline,
            text=extracted_text + " " + " ".join(project_context_texts),
            priority_documents=tuple(
                self.priority_documents_by_section.get(section_id or "", ())
            ),
            limit=self.max_additional_queries,
        )
        combined = tuple(dict.fromkeys((*original, *additional)))
        logger.info(
            "normative_plan_queries base=%s additional=%s new_vlm_calls=0",
            len(original),
            len(combined) - len(original),
        )
        return combined


@dataclass(frozen=True, slots=True)
class CheckPageAgainstNorms:
    """Выполняет инженерную и N/T/U проверку одного листа."""

    vision_model: StructuredVisionModel

    num_predict: int

    max_issues: int

    normative_text_limit: int
    requirement_plan_enabled: bool = False

    async def _discover_candidates(
        self,
        *,
        page_number: int,
        prompt: str,
        normative_source_ids: tuple[str, ...],
        technical_assignment_source_ids: tuple[str, ...],
        user_package_source_ids: tuple[str, ...],
        image_bytes: bytes,
        document_context_source_ids: tuple[str, ...] = (),
        check_cancellation: Callable[[], Awaitable[None]] | None = None,
        observed_candidates: list[dict[str, Any]] | None = None,
    ) -> tuple[str, ViolationCandidateSelection, GenerationMetrics]:
        """Продолжает полные порции; исчерпанный ответ заменяет меньшим заданием."""
        raw_candidates: list[dict[str, Any]] = []
        cells_checked = False
        all_metrics: list[GenerationMetrics] = []
        summary = ""
        selection = select_violation_candidates([], page_number=page_number)
        mode, probe_round, bulk_round, call_index = "probe", 0, 0, 0
        # На насыщенных расчётных таблицах повтор по length заново генерировал
        # первые 4000 токенов. Сразу допускаем штатный второй предел без изменения числа задач.
        sheet = current_sheet.get()
        dense = (
            sheet
            and sum(
                bool(
                    r.get("row_id")
                    and re.fullmatch(r"\d+[.,]\d+", r.get("text", "").strip())
                )
                for r in sheet.addresses.values()
            )
            >= 24
        )
        probe_limit = _NORMATIVE_PROBE_NUM_PREDICT * (2 if dense else 1)
        capacity_limit = _NORMATIVE_PROBE_BATCH_SIZE
        sparse_bulk_rounds = 0
        while selection.consolidated_count < self.max_issues:
            capacity = min(
                capacity_limit, self.max_issues - selection.consolidated_count
            )
            num_predict = (
                self.num_predict
                if mode == "bulk"
                else min(probe_limit, self.num_predict)
            )
            suffix = (
                ("bulk" if bulk_round == 0 else f"bulk{bulk_round + 1}")
                if mode == "bulk"
                else f"probe{probe_round + 1}"
            )
            if capacity_limit < _NORMATIVE_PROBE_BATCH_SIZE:
                suffix += f":split{capacity_limit}"
            if call_index and check_cancellation is not None:
                await check_cancellation()
            batch_instruction = _candidate_batch_instruction(
                capacity=capacity, existing_candidates=selection.candidates
            )
            batch_prompt = f"{prompt}\n\n{instruction('normative.discovery')}\n\n{batch_instruction}"
            try:
                generation = await self.vision_model.generate_json(
                    prompt=batch_prompt,
                    schema=build_normative_check_schema(
                        source_ids=normative_source_ids,
                        technical_assignment_source_ids=technical_assignment_source_ids,
                        user_package_source_ids=user_package_source_ids,
                        document_context_source_ids=document_context_source_ids,
                        max_issues=capacity,
                    ),
                    num_predict=num_predict,
                    seed=200 + call_index,
                    stage=f"normative_check:{page_number}:{suffix}",
                    image_bytes=image_bytes,
                )
            except VisionModelOutputBudgetError as error:
                call_index += 1
                if error.metrics is not None:
                    all_metrics.append(error.metrics)
                if capacity <= 1:
                    raise
                capacity_limit = max(1, capacity // 2)
                logger.warning(
                    "normative_batch_reduced page=%s previous_capacity=%s next_capacity=%s retained=%s",
                    page_number,
                    capacity,
                    capacity_limit,
                    selection.consolidated_count,
                )
                continue
            call_index += 1
            if mode == "probe":
                probe_round += 1
            else:
                bulk_round += 1
            all_metrics.append(generation.metrics)
            if not summary:
                summary = str(generation.payload.get("summary", "")).strip()
            violations = generation.payload.get("violations", [])
            if not isinstance(violations, list):
                raise ValueError("Поле violations должно быть JSON array.")
            if not cells_checked and (sheet := current_sheet.get()):
                cells_checked = True
                violations = [*violations, *cell_questions(sheet)]
            round_selection = select_violation_candidates(
                violations, page_number=page_number
            )
            before_unique = selection.consolidated_count
            raw_candidates.extend(dict(candidate) for candidate in violations)
            if observed_candidates is not None:
                observed_candidates.extend(violations)
            selection = select_violation_candidates(
                raw_candidates, page_number=page_number
            )
            new_unique = selection.consolidated_count - before_unique
            generated = round_selection.generated_count
            unique_ratio = new_unique / generated if generated else 0.0
            logger.info(
                "normative_discovery_round page=%s mode=%s round=%s capacity=%s "
                "num_predict=%s generated=%s round_distinct=%s new_unique=%s "
                "total_unique=%s unique_ratio=%.3f duplicate_ratio=%.3f",
                page_number,
                mode,
                call_index,
                capacity,
                num_predict,
                generated,
                round_selection.consolidated_count,
                new_unique,
                selection.consolidated_count,
                unique_ratio,
                1 - unique_ratio if generated else 0.0,
            )
            reason = ""
            if selection.consolidated_count >= self.max_issues:
                reason = "max_issues"
            elif generation.metrics.done_reason == "length":
                # Полный JSON, даже пустой, на границе токенов не доказывает полноту проверки.
                if capacity <= 1:
                    raise VisionModelOutputBudgetError(
                        f"shared-vlm исчерпал output budget единичной порции normative_check:{page_number}.",
                        metrics=generation.metrics,
                    )
                capacity_limit = max(1, capacity // 2)
                mode = "bulk"
                continue
            elif generated < capacity:
                reason = "batch_not_full"
            elif new_unique == 0:
                reason = "no_new_distinct"
            if reason:
                logger.info(
                    "normative_discovery_stop page=%s reason=%s unique=%s raw=%s",
                    page_number,
                    reason,
                    selection.consolidated_count,
                    len(raw_candidates),
                )
                break
            if mode == "bulk":
                sparse_bulk_rounds = (
                    sparse_bulk_rounds + 1
                    if unique_ratio < _NORMATIVE_DENSE_UNIQUE_RATIO
                    else 0
                )
                if sparse_bulk_rounds >= _NORMATIVE_MAX_PROBE_ROUNDS:
                    logger.info(
                        "normative_discovery_stop page=%s reason=duplicate_saturation unique=%s raw=%s",
                        page_number,
                        selection.consolidated_count,
                        len(raw_candidates),
                    )
                    break
                continue
            if unique_ratio >= _NORMATIVE_DENSE_UNIQUE_RATIO:
                mode = "bulk"
                logger.info(
                    "normative_discovery_expand page=%s reason=dense_probe unique_ratio=%.3f unique=%s",
                    page_number,
                    unique_ratio,
                    selection.consolidated_count,
                )
                continue
            if probe_round >= _NORMATIVE_MAX_PROBE_ROUNDS:
                logger.info(
                    "normative_discovery_stop page=%s reason=duplicate_saturation probe_rounds=%s unique=%s raw=%s",
                    page_number,
                    probe_round,
                    selection.consolidated_count,
                    len(raw_candidates),
                )
                break
        return summary, selection, _combine_generation_metrics(all_metrics)

    async def execute(
        self,
        *,
        page_number: int,
        extracted_text: str,
        page_facts: PageFacts,
        normative_sources: tuple[
            NormativeSource,
            ...,
        ],
        image_bytes: bytes,
        normative_system_prompt: str | None = None,
        technical_assignment_sources: tuple[
            TechnicalAssignmentSource,
            ...,
        ] = (),
        conflict_candidates: tuple[
            TechnicalAssignmentConflictCandidate,
            ...,
        ] = (),
        user_package_sources: tuple[
            UserPackageSource,
            ...,
        ] = (),
        document_context_sources: tuple[DocumentContextSource, ...] = (),
        check_cancellation: Callable[[], Awaitable[None]] | None = None,
        project_context_sources: tuple[ProjectContextSource, ...] = (),
    ) -> tuple[
        str,
        tuple[
            FindingDraft,
            ...,
        ],
        GenerationMetrics,
    ]:
        """Проверяет сам лист и сопоставляет его с N/T/U evidence."""
        if self.requirement_plan_enabled and check_cancellation is not None:
            await check_cancellation()
        await LegendReader(self.vision_model).clarify(check_cancellation)
        program = prepare_page_program(
            page_number=page_number,
            page_facts=page_facts,
            extracted_text=extracted_text,
            normative=normative_sources,
            technical=technical_assignment_sources,
            user=user_package_sources,
            requirement_plan_enabled=self.requirement_plan_enabled,
        )
        technical_assignment_source_ids = tuple(
            source.source_id
            for source in technical_assignment_sources
            if source.source_id
        )

        user_package_source_ids = tuple(
            source.source_id for source in user_package_sources if source.source_id
        )

        document_context_by_id = {
            source.source_id: source for source in document_context_sources
        }
        document_context_source_ids = tuple(document_context_by_id)

        plan = engineering_plan(
            page_facts,
            extracted_text,
            document_context_sources,
            page_number=page_number,
        )
        allowed_hypotheses = {item["hypothesis_id"] for item in plan}
        for hypothesis in plan:
            trace_candidate(
                "hypothesis_retrieval",
                hypothesis["hypothesis_id"],
                page=page_number,
                decision="planned",
                facts=len(page_facts.document_facts),
                related_sources=len(hypothesis["related_sources"]),
                normative_sources=len(normative_sources),
                technical_assignment_sources=len(technical_assignment_sources),
                user_sources=len(user_package_sources),
                assertion_id=(hypothesis.get("assertion") or {}).get("assertion_id"),
            )

        async def discover(sources, *, observed=None):
            """Проверяет страницу с конкретным набором нормативных источников."""
            prompt = build_normative_check_prompt(
                page_number=page_number,
                extracted_text=extracted_text,
                page_facts=page_facts,
                normative_sources=sources,
                technical_assignment_sources=technical_assignment_sources,
                conflict_candidates=conflict_candidates,
                user_package_sources=user_package_sources,
                document_context_sources=document_context_sources,
                normative_text_limit=self.normative_text_limit,
                normative_system_prompt=normative_system_prompt,
                project_context_sources=project_context_sources,
            )
            return await self._discover_candidates(
                page_number=page_number,
                prompt=prompt,
                normative_source_ids=tuple(
                    row.source_id for row in sources if row.source_id
                ),
                technical_assignment_source_ids=technical_assignment_source_ids,
                user_package_source_ids=user_package_source_ids,
                image_bytes=image_bytes,
                document_context_source_ids=document_context_source_ids,
                check_cancellation=check_cancellation,
                observed_candidates=observed,
            )

        observed: list[dict[str, Any]] = []
        try:
            summary, candidate_selection, metrics = await discover(
                normative_sources, observed=observed
            )
        except VisionModelError as error:
            if error.reason_code != "context_length_exceeded":
                raise
            protected = {
                source_id
                for conflict in conflict_candidates
                for source_id in conflict.normative_source_ids
            }
            shared = tuple(
                row for row in normative_sources if row.source_id in protected
            )
            partitionable = tuple(
                row for row in normative_sources if row.source_id not in protected
            )
            if len(partitionable) <= 1:
                raise
            # Связанные с конфликтом фрагменты остаются вместе с ТЗ в каждой порции.
            ordered = sorted(partitionable, key=lambda source: source.document_id or "")
            middle = len(ordered) // 2
            batches = [tuple(ordered[middle:]), tuple(ordered[:middle])]
            summaries, batch_metrics = [], [error.metrics] if error.metrics else []
            while batches:
                chunk = batches.pop()
                if check_cancellation is not None:
                    await check_cancellation()
                try:
                    summary, _, batch_metric = await discover(
                        (*shared, *chunk), observed=observed
                    )
                except VisionModelError as failure:
                    if (
                        failure.reason_code != "context_length_exceeded"
                        or len(chunk) <= 1
                    ):
                        raise
                    if failure.metrics is not None:
                        batch_metrics.append(failure.metrics)
                    middle = len(chunk) // 2
                    batches.extend((chunk[middle:], chunk[:middle]))
                    continue
                summaries.append(summary)
                batch_metrics.append(batch_metric)
                logger.info(
                    "normative_context_batch_complete page=%s sources=%s pending=%s",
                    page_number,
                    len(shared) + len(chunk),
                    len(batches),
                )
            summary = " ".join(dict.fromkeys(value for value in summaries if value))
            candidate_selection = select_violation_candidates(
                observed, page_number=page_number
            )
            metrics = _combine_generation_metrics(batch_metrics)

        # Восстановление факта повторения маркировки не зависит от того,
        # заметила ли модель обозначение в конкретном VLM batch.
        # Проверяются только отдельные строки исходного текста PDF-страницы.
        recovered = recover_duplicate_positions(
            selection=candidate_selection,
            extracted_text=extracted_text,
            page_type=page_facts.page_type,
            page_number=page_number,
        )
        candidate_selection = recovered.selection
        logger.info(
            "normative_duplicate_recovery page=%s tags=%s synthetic=%s normalized=%s",
            page_number,
            recovered.tags,
            recovered.synthetic_count,
            recovered.normalized_count,
        )

        source_by_id = {source.source_id: source for source in normative_sources}

        technical_assignment_by_id = {
            source.source_id: source for source in technical_assignment_sources
        }

        user_package_by_id = {
            source.source_id: source for source in user_package_sources
        }

        provenance_lossless = candidate_selection.represented_count == (
            candidate_selection.generated_count - candidate_selection.rejected_count
        )

        logger.info(
            (
                "normative_candidate_selection "
                "page=%s generated=%s "
                "consolidated=%s "
                "duplicates=%s represented=%s "
                "rejected=%s "
                "rejection_reasons=%s "
                "provenance_lossless=%s"
            ),
            page_number,
            candidate_selection.generated_count,
            candidate_selection.consolidated_count,
            candidate_selection.duplicate_count,
            candidate_selection.represented_count,
            candidate_selection.rejected_count,
            candidate_selection.rejection_counts,
            provenance_lossless,
        )

        findings: list[FindingDraft,] = []
        outcomes = [dict(record) for record in candidate_selection.candidate_outcomes]

        origin_groups = candidate_selection.origin_assertions_by_candidate or tuple(
            () for _ in candidate_selection.candidates
        )

        for (
            violation,
            source_indexes,
            origin_assertions,
        ) in zip(
            candidate_selection.candidates,
            candidate_selection.source_indexes_by_candidate,
            origin_groups,
            strict=True,
        ):
            if reason := check_observations(dict(violation)):
                for record in outcomes:
                    if record.get("raw_index") in source_indexes:
                        record.update(disposition="refuted", reason=reason)
                trace_candidate(
                    "post_merge",
                    f"p{page_number}-f{source_indexes[0]}",
                    page=page_number,
                    decision="reject",
                    reason=reason,
                )
                continue
            representative_index = source_indexes[0]

            finding_id = f"p{page_number}-f{representative_index}"
            is_hypothesis = bool(violation.get("__hypothesis_reason"))
            if is_hypothesis:
                finding_id = f"p{page_number}-h{representative_index}"
            repeated_tag = violation.get("__duplicate_position_tag")
            if isinstance(repeated_tag, str) and repeated_tag in recovered.tags:
                # Стабильная идентичность проверенного факта не зависит от
                # случайного порядка выдачи кандидатных замечаний моделью.
                finding_id = duplicate_position_id(page_number, repeated_tag)
            for record in outcomes:
                if record.get("raw_index") in source_indexes:
                    record["finding_id"] = finding_id
                    if record["disposition"] == "retained":
                        record["disposition"] = "saved"

            if (
                len(
                    source_indexes,
                )
                > 1
            ):
                logger.info(
                    (
                        "normative_candidate_"
                        "exact_duplicates_"
                        "consolidated "
                        "page=%s finding_id=%s "
                        "raw_candidate_indexes=%s "
                        "raw_candidate_count=%s"
                    ),
                    page_number,
                    finding_id,
                    source_indexes,
                    len(
                        source_indexes,
                    ),
                )

            requested_normative_ids = string_tuple(
                violation.get(
                    "normative_source_ids",
                ),
                limit=3,
            )

            requested_technical_assignment_ids = string_tuple(
                violation.get(
                    "technical_assignment_source_ids",
                ),
                limit=3,
            )

            requested_user_package_ids = string_tuple(
                violation.get(
                    "user_package_source_ids",
                ),
                limit=3,
            )

            selected_normative_sources = tuple(
                source_by_id[source_id]
                for source_id in requested_normative_ids
                if source_id in source_by_id
            )

            selected_technical_assignment_sources = tuple(
                technical_assignment_by_id[source_id]
                for source_id in requested_technical_assignment_ids
                if source_id in technical_assignment_by_id
            )

            selected_user_package_sources = tuple(
                user_package_by_id[source_id]
                for source_id in requested_user_package_ids
                if source_id in user_package_by_id
            )

            selected_document_context_sources = tuple(
                document_context_by_id[source_id]
                for source_id in string_tuple(
                    violation.get("document_context_source_ids"), limit=2400
                )
                if source_id in document_context_by_id
            )

            if is_hypothesis:
                selected_document_context_sources = ()
                # Исходные запрошенные IDs остаются в origin_assertions, но
                # тематический документ не подтверждает сам факт повтора.
                selected_normative_sources = ()
                selected_technical_assignment_sources = ()
                selected_user_package_sources = ()

            detached_normative_ids = tuple(
                source_id
                for source_id in requested_normative_ids
                if source_id not in source_by_id
            )

            detached_technical_assignment_ids = tuple(
                source_id
                for source_id in requested_technical_assignment_ids
                if source_id not in technical_assignment_by_id
            )

            detached_user_package_ids = tuple(
                source_id
                for source_id in requested_user_package_ids
                if source_id not in user_package_by_id
            )

            if (
                detached_normative_ids
                or detached_technical_assignment_ids
                or detached_user_package_ids
            ):
                logger.info(
                    (
                        "normative_candidate_"
                        "source_ids_detached "
                        "page=%s finding_id=%s "
                        "raw_candidate_indexes=%s "
                        "normative=%s "
                        "technical_assignment=%s "
                        "user_package=%s"
                    ),
                    page_number,
                    finding_id,
                    source_indexes,
                    detached_normative_ids,
                    detached_technical_assignment_ids,
                    detached_user_package_ids,
                )

            selected_any_source = bool(
                selected_normative_sources
                or selected_technical_assignment_sources
                or selected_user_package_sources
                or selected_document_context_sources
            )

            comment = str(
                violation.get(
                    "comment",
                    "",
                )
            ).strip()

            evidence = str(
                violation.get(
                    "evidence",
                    "",
                )
            ).strip()
            if evidence and (
                evidence in extracted_text
                or any(
                    evidence in source.evidence_text
                    for source in selected_document_context_sources
                )
            ):
                origin_assertions = (
                    *origin_assertions,
                    {
                        "origin": "engineering_verification",
                        "evidence_grounded": True,
                        "conclusion_verified": False,
                    },
                )

            recommendation_draft = str(
                violation.get(
                    "recommendation_draft",
                    "",
                )
            ).strip()
            context = candidate_engineering_context(page_facts, violation, page_number)
            assertion = bind_candidate_assertion(
                plan, violation, page_number, selected_document_context_sources
            )
            if assertion is not None:
                origin_assertions = (*origin_assertions, assertion)
                trace_candidate(
                    "assertion_binding",
                    assertion["assertion_id"],
                    page=page_number,
                    decision="bound",
                    finding_id=finding_id,
                    observations=len(assertion["observations"]),
                )
            if context["facts"]:
                origin_assertions = (
                    *origin_assertions,
                    {"origin": "engineering_context", "context": context},
                )

            finding_category = category(
                violation.get(
                    "category",
                )
            )

            if (
                not selected_normative_sources
                and (
                    selected_technical_assignment_sources
                    or selected_user_package_sources
                )
                and finding_category == "normative_control"
            ):
                finding_category = "customer_requirements"

            if (
                not selected_normative_sources
                and not selected_technical_assignment_sources
                and not selected_user_package_sources
                and finding_category in {"normative_control", "customer_requirements"}
            ):
                finding_category = "other"

            normalized_status = finding_status(
                violation.get(
                    "status",
                )
            )

            if not selected_any_source:
                normalized_status = "needs_review"
            if violation.get("claim_type") == "missing_justification":
                normalized_status = "needs_review"

            if is_hypothesis:
                normalized_status = "hypothesis"

            findings.append(
                FindingDraft(
                    finding_id=finding_id,
                    page=page_number,
                    page_type=page_facts.page_type,
                    category=finding_category,
                    severity=severity(
                        violation.get(
                            "severity",
                        )
                    ),
                    status=normalized_status,
                    comment=comment,
                    evidence=evidence,
                    recommendation_draft=(recommendation_draft),
                    confidence=confidence(
                        violation.get(
                            "confidence",
                        )
                    ),
                    normative_source_ids=tuple(
                        source.source_id for source in selected_normative_sources
                    ),
                    basis=build_basis(
                        selected_normative_sources,
                    ),
                    basis_sources=(selected_normative_sources),
                    experience_query=(
                        build_experience_query(
                            category=finding_category,
                            comment=comment,
                            evidence=evidence,
                            recommendation_draft=(recommendation_draft),
                        )
                    ),
                    technical_assignment_source_ids=tuple(
                        source.source_id
                        for source in selected_technical_assignment_sources
                    ),
                    technical_assignment_basis_sources=(
                        selected_technical_assignment_sources
                    ),
                    user_package_source_ids=tuple(
                        source.source_id for source in selected_user_package_sources
                    ),
                    user_package_basis_sources=(selected_user_package_sources),
                    visual_regions=(
                        parse_finding_visual_regions(
                            violation.get(
                                "visual_regions",
                            )
                        )
                    ),
                    document_context_source_ids=tuple(
                        source.source_id for source in selected_document_context_sources
                    ),
                    document_context_basis_sources=selected_document_context_sources,
                    evidence_locations=tuple(
                        {
                            "source_id": source.source_id,
                            "page": source.page,
                            "fact_id": source.fact_id,
                            "text": source.evidence_text,
                            "visual_regions": [
                                region.as_dict() for region in source.visual_regions
                            ],
                        }
                        for source in selected_document_context_sources
                    ),
                    origin_assertions=origin_assertions,
                    object_ref=str(violation.get("object_ref", "")).strip()[:80],
                )
            )
            for origin in origin_assertions:
                if origin.get("candidate_id"):
                    trace_candidate(
                        "source_binding",
                        origin["candidate_id"],
                        page=page_number,
                        decision="candidate",
                        reason="evidence_is_not_conclusion",
                        finding_id=finding_id,
                        hypothesis_ids=tuple(
                            identifier
                            for identifier in origin.get("hypothesis_ids", [])
                            if identifier in allowed_hypotheses
                        ),
                        normative=len(selected_normative_sources),
                        technical_assignment=len(selected_technical_assignment_sources),
                        user=len(selected_user_package_sources),
                        document=len(selected_document_context_sources),
                    )

        logger.info(
            (
                "normative_findings_consolidated "
                "page=%s raw_candidates=%s "
                "findings=%s "
                "duplicates=%s represented=%s "
                "provenance_lossless=%s"
            ),
            page_number,
            candidate_selection.generated_count,
            len(
                findings,
            ),
            candidate_selection.duplicate_count,
            candidate_selection.represented_count,
            provenance_lossless,
        )
        augmented = augment_page_findings(
            report=program,
            findings=tuple(findings),
            page_number=page_number,
            page_facts=page_facts,
            extracted_text=extracted_text,
            normative=normative_sources,
            technical=technical_assignment_sources,
            user=user_package_sources,
        )
        kept_ids = {finding.finding_id for finding in augmented}
        for record in outcomes:
            if record.get("finding_id") and record["finding_id"] not in kept_ids:
                record.update(
                    disposition="unassessed", reason="evidence_audit_not_satisfied"
                )
        metrics = replace(metrics, candidate_outcomes=tuple(outcomes))
        if self.requirement_plan_enabled:
            metrics = replace(metrics, requirement_plan=program.requirement_plan)

        return (
            summary,
            augmented,
            metrics,
        )
