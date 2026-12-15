# services/analysis-service/src/pdrd_analysis_service/application/prompts.py

"""Промпты этапов анализа со структурированными ответами визуальной модели."""

import json
import re
from dataclasses import asdict

from pdrd_analysis_service.application.engineering_plan import (
    engineering_plan,
    engineering_plan_for_prompt,
    quantity_checks,
)
from pdrd_analysis_service.application.engineering_review import (
    engineering_questions,
)
from pdrd_analysis_service.application.prompt_catalog import (
    base_text,
    has_prompt_snapshot,
    instruction,
)
from pdrd_analysis_service.application.sheet import (
    current_sheet,
    page_input,
    reading_instruction,
)
from pdrd_analysis_service.domain.analysis import (
    DocumentContextSource,
    ExperienceSource,
    FindingDraft,
    NormativeSource,
    PageFacts,
    TechnicalAssignmentConflictCandidate,
    TechnicalAssignmentSource,
    UserPackageSource,
)
from pdrd_analysis_service.domain.project_context import ProjectContextSource

_COMBINED_PDF_MARKER = "[PDF_TEXT]"
_COMBINED_CAD_MARKER = "[CAD_MACHINE_CONTEXT]"


def _native_text_for_prompt(text: str) -> str:
    """Убирает PDF-отступы, сохраняя все строки; геометрия передаётся отдельными полями."""
    return "\n".join(
        re.sub(r"[ \t]+", " ", line).strip()
        for line in page_input(text).splitlines()
        if line.strip()
    )


def _compact_context(value):
    """Убирает пустые атрибуты только из представления для модели, сохраняя 0 и False."""
    if isinstance(value, dict):
        result = {key: _compact_context(part) for key, part in value.items()}
        return {
            key: part
            for key, part in result.items()
            if part is not None and part != "" and part != [] and part != {}
        }
    if isinstance(value, (list, tuple)):
        return [_compact_context(part) for part in value]
    return value


def _document_context_payload(source: DocumentContextSource) -> dict:
    """Передаёт совпавшие дословные text/evidence_text один раз, сохраняя ID, условия и области."""
    payload = asdict(source)
    if source.text and source.text == source.evidence_text:
        payload.pop("text")
        payload["text_same_as_evidence"] = True
    return _compact_context(payload)


COMBINED_MODE_SEMANTICS = base_text("system.combined")


def _combined_mode_instruction(
    extracted_text: str,
) -> str:
    """Возвращает semantics только для combined PDF+CAD context."""
    if (
        _COMBINED_PDF_MARKER in extracted_text
        and _COMBINED_CAD_MARKER in extracted_text
    ):
        return instruction("system.combined")

    return ""


NORMATIVE_SUPER_SYSTEM_PROMPT = base_text("normative.system")

LEGACY_SECTION_SYSTEM_PROMPT = base_text("normative.section")


def build_page_understanding_prompt(
    *,
    page_number: int,
    heuristic_page_type: str,
    extracted_text: str,
    max_facts: int = 12,
    max_equipment: int = 0,
    max_graphical_targets: int = 0,
) -> str:
    """Добавляет инструкции D и EQ только при включённых режимах."""
    combined_mode = _combined_mode_instruction(
        extracted_text,
    )

    document_instruction = (
        instruction("understanding.facts", max_facts=max_facts) if max_facts > 0 else ""
    )

    equipment_instruction = (
        instruction("understanding.equipment", max_equipment=max_equipment)
        if max_equipment > 0
        else ""
    )

    graphical_instruction = (
        instruction(
            "understanding.graphics", max_graphical_targets=max_graphical_targets
        )
        if max_graphical_targets > 0
        else ""
    )

    return (
        instruction(
            "understanding.page",
            page_number=page_number,
            heuristic_page_type=heuristic_page_type,
            combined_mode=combined_mode,
            page_text=_native_text_for_prompt(extracted_text),
            document_instruction=document_instruction,
            equipment_instruction=equipment_instruction,
            graphical_instruction=graphical_instruction,
        ).strip()
        + reading_instruction()
    )


def build_normative_check_prompt(
    *,
    page_number: int,
    extracted_text: str,
    page_facts: PageFacts,
    normative_sources: tuple[
        NormativeSource,
        ...,
    ],
    normative_text_limit: int,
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
    project_context_sources: tuple[ProjectContextSource, ...] = (),
) -> str:
    """Формирует промпт инженерной проверки N/T/U, добавляя переданный D-контекст."""
    facts_payload = {
        "discipline": page_facts.discipline,
        "page_type": page_facts.page_type,
        "summary": page_facts.summary,
        "objects": list(
            page_facts.objects,
        ),
        "connections": list(
            page_facts.connections,
        ),
        "labels": list(
            page_facts.labels,
        ),
    }
    if page_facts.document_facts:
        facts_payload["engineering_facts"] = [
            {"fact_id": f"p{page_number:04d}-f{index:04d}", **asdict(fact)}
            for index, fact in enumerate(page_facts.document_facts, 1)
        ]
        facts_payload["quantity_checks"] = quantity_checks(page_facts)
    if page_facts.graphical_targets:
        facts_payload["graphical_targets"] = list(page_facts.graphical_targets)
    hypotheses = engineering_plan(
        page_facts, extracted_text, document_context_sources, page_number=page_number
    )

    normative_payload = [
        {
            "source_id": source.source_id,
            "score": source.score,
            "document_id": source.document_id,
            "section_id": source.section_id,
            "source_sha256": source.source_sha256,
            "source_file": source.source_file,
            "page": source.page,
            "chunk_index": source.chunk_index,
            "text": source.text[:normative_text_limit],
        }
        for source in normative_sources
    ]

    technical_assignment_payload = [
        {
            "source_id": source.source_id,
            "score": source.score,
            "technical_assignment_id": (source.technical_assignment_id),
            "analysis_document_id": (source.analysis_document_id),
            "section_id": source.section_id,
            "source_sha256": source.source_sha256,
            "source_file": source.source_file,
            "page": source.page,
            "normative_refs": list(
                source.normative_refs,
            ),
            "text": source.text[:normative_text_limit],
        }
        for source in technical_assignment_sources
    ]

    user_package_payload = [
        {
            "source_id": source.source_id,
            "score": source.score,
            "document_id": source.document_id,
            "section_id": source.section_id,
            "category_id": source.category_id,
            "source_sha256": source.source_sha256,
            "source_file": source.source_file,
            "page": source.page,
            "chunk_index": source.chunk_index,
            "text": source.text[:normative_text_limit],
        }
        for source in user_package_sources
    ]

    conflict_payload = [
        {
            "technical_assignment_source_id": (
                candidate.technical_assignment_source_id
            ),
            "normative_source_ids": list(
                candidate.normative_source_ids,
            ),
            "reason": candidate.reason,
        }
        for candidate in conflict_candidates
    ]

    if current_sheet.get():
        for fact in facts_payload.get("engineering_facts", []):
            if fact.get("visual_regions"):
                fact.pop("source_regions", None)
            if fact.get("row_label") == fact.get("subject_name"):
                fact.pop("row_label", None)
    facts_json = json.dumps(
        _compact_context(facts_payload),
        ensure_ascii=False,
        separators=(
            ",",
            ":",
        ),
    )

    if current_sheet.get():
        sheet = current_sheet.get()
        for source in (
            *normative_sources,
            *technical_assignment_sources,
            *user_package_sources,
        ):
            if len(source.text) > normative_text_limit:
                sheet.omitted[source.source_id] = {
                    "original": len(source.text),
                    "sent": normative_text_limit,
                    "reason": "normative_text_limit",
                }
        # Полная карточка источника остаётся на сервере. Ссылка только на дословно равный текст.
        by_text = {}
        for row in normative_payload:
            for field in (
                "document_id",
                "section_id",
                "source_sha256",
                "chunk_index",
                "score",
            ):
                row.pop(field, None)
            text = row["text"]
            if text in by_text:
                row["text"] = "Тот же текст, что у " + by_text[text]
            else:
                by_text[text] = row["source_id"]
    normative_json = json.dumps(
        normative_payload,
        ensure_ascii=False,
        separators=(
            ",",
            ":",
        ),
    )

    technical_assignment_json = json.dumps(
        technical_assignment_payload,
        ensure_ascii=False,
        separators=(
            ",",
            ":",
        ),
    )

    user_package_json = json.dumps(
        user_package_payload,
        ensure_ascii=False,
        separators=(
            ",",
            ":",
        ),
    )

    document_instruction = ""
    if document_context_sources:
        document_json = json.dumps(
            [_document_context_payload(source) for source in document_context_sources],
            ensure_ascii=False,
            default=list,
            separators=(",", ":"),
        )
        document_instruction = instruction(
            "normative.document", document_json=document_json
        )

    conflict_json = json.dumps(
        conflict_payload,
        ensure_ascii=False,
        separators=(
            ",",
            ":",
        ),
    )

    active_section_prompt = (
        normative_system_prompt
        if normative_system_prompt is not None and not has_prompt_snapshot()
        else instruction("normative.section")
    )

    combined_mode = _combined_mode_instruction(
        extracted_text,
    )

    plan_rows = _compact_context(
        engineering_plan_for_prompt(hypotheses, page_facts, page_number)
    )
    if current_sheet.get():
        questions = {}
        facts_by_id = {
            f["fact_id"]: f for f in facts_payload.get("engineering_facts", [])
        }
        for row in plan_rows:
            question = row.get("question")
            if question and question in questions:
                del row["question"]
                row["question_ref"] = questions[question]
            elif question:
                questions[question] = row["hypothesis_id"]
            assertion = row.get("assertion", {})
            refs = assertion.get("observations", [])
            if len(refs) == 1 and (linked := facts_by_id.get(refs[0].get("fact_id"))):
                for key, source in (
                    ("evidence", "evidence_text"),
                    ("value", "value_raw"),
                    ("unit", "unit_raw"),
                ):
                    if key in row and row[key] == linked.get(source):
                        del row[key]
    hypotheses_json = json.dumps(
        plan_rows,
        ensure_ascii=False,
        default=list,
        separators=(",", ":"),
    )
    project_json = json.dumps(
        _compact_context([asdict(source) for source in project_context_sources]),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return instruction(
        "normative.check",
        normative_super_system_prompt=instruction("normative.system"),
        engineering_evidence_rules=instruction("normative.evidence"),
        engineering_questions_text=chr(10).join(
            engineering_questions(page_facts, extracted_text)
        ),
        hypotheses_json=hypotheses_json,
        combined_mode=combined_mode,
        active_section_prompt=active_section_prompt,
        page_number=page_number,
        facts_json=facts_json,
        page_text=_native_text_for_prompt(extracted_text),
        project_json=project_json,
        technical_assignment_json=technical_assignment_json,
        conflict_json=conflict_json,
        user_package_json=user_package_json,
        document_instruction=document_instruction,
        normative_json=normative_json,
    ).strip() + reading_instruction(check=True)


def build_experience_query(
    *,
    category: str,
    comment: str,
    evidence: str,
    recommendation_draft: str,
) -> str:
    """Формирует запрос поиска похожего опыта."""
    return "\n".join(
        [
            f"Категория: {category}",
            f"Замечание: {comment}",
            f"Факт на листе: {evidence}",
            (f"Черновая рекомендация: {recommendation_draft}"),
        ]
    ).strip()


def build_finalization_prompt(
    *,
    findings: tuple[
        FindingDraft,
        ...,
    ],
    experience_by_finding: dict[
        str,
        tuple[
            ExperienceSource,
            ...,
        ],
    ],
    experience_context_limit: int,
    normative_candidates: tuple[
        NormativeSource,
        ...,
    ] = (),
) -> str:
    """Формирует промпт финальной проверки кандидатов и обогащения нормативными основаниями."""
    findings_payload: list[
        dict[
            str,
            object,
        ]
    ] = []

    for finding in findings:
        experience_examples = [
            {
                "source_id": source.source_id,
                "score": source.score,
                "project_id": source.project_id,
                "issue_id": source.issue_id,
                "issue_text": source.issue_text,
                "verified_fixed": source.verified_fixed,
                "example_id": source.example_id,
                "example_revision": source.example_revision,
                "tag": source.tag,
                "decision": source.decision,
                "learning_use": source.learning_use,
                "negative_target": source.negative_target,
                "before_page": source.before_page,
                "after_page": source.after_page,
                "before_context": (source.before_context[:experience_context_limit]),
                "after_context": (source.after_context[:experience_context_limit]),
            }
            for source in experience_by_finding.get(
                finding.finding_id,
                (),
            )
        ]

        normative_basis = [
            {
                "source_id": source.source_id,
                "score": source.score,
                "source_file": source.source_file,
                "page": source.page,
                "chunk_index": source.chunk_index,
                "text": source.text[:experience_context_limit],
            }
            for source in finding.basis_sources
        ]

        technical_assignment_basis = [
            {
                "source_id": source.source_id,
                "technical_assignment_id": (source.technical_assignment_id),
                "source_file": source.source_file,
                "page": source.page,
                "text": source.text[:experience_context_limit],
            }
            for source in (finding.technical_assignment_basis_sources)
        ]

        user_package_basis = [
            {
                "source_id": source.source_id,
                "source_file": source.source_file,
                "page": source.page,
                "text": source.text[:experience_context_limit],
            }
            for source in finding.user_package_basis_sources
        ]

        findings_payload.append(
            {
                "finding": {
                    "finding_id": finding.finding_id,
                    "physical_pdf_page": finding.page,
                    "page_type": finding.page_type,
                    "category": finding.category,
                    "severity": finding.severity,
                    "status": finding.status,
                    "comment": finding.comment,
                    "evidence": finding.evidence,
                    "object_ref": finding.object_ref,
                    "engineering_assertion": next(
                        (
                            origin
                            for origin in finding.origin_assertions
                            if origin.get("origin") == "engineering_assertion"
                        ),
                        None,
                    ),
                    "engineering_context": [
                        origin["context"]
                        for origin in finding.origin_assertions
                        if origin.get("origin") == "engineering_context"
                        and isinstance(origin.get("context"), dict)
                    ],
                    "recommendation_draft": (finding.recommendation_draft),
                    "confidence": finding.confidence,
                    "normative_basis": normative_basis,
                    "technical_assignment_basis": (technical_assignment_basis),
                    "user_package_basis": user_package_basis,
                    **(
                        {
                            "document_context_basis_sources": [
                                asdict(source)
                                for source in finding.document_context_basis_sources[:8]
                            ]
                        }
                        if finding.document_context_basis_sources
                        else {}
                    ),
                },
                "experience_examples": experience_examples,
            }
        )

    normative_candidates_payload = [
        {
            "source_id": source.source_id,
            "score": source.score,
            "document_id": source.document_id,
            "section_id": source.section_id,
            "source_sha256": source.source_sha256,
            "source_file": source.source_file,
            "page": source.page,
            "chunk_index": source.chunk_index,
            "text": source.text[:experience_context_limit],
        }
        for source in normative_candidates
    ]

    data_json = json.dumps(
        {
            "findings": findings_payload,
            "normative_candidates": (normative_candidates_payload),
        },
        ensure_ascii=False,
        separators=(
            ",",
            ":",
        ),
    )

    return instruction("finalization.findings", data_json=data_json).strip()
