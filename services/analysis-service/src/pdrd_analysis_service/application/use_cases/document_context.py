# services/analysis-service/src/pdrd_analysis_service/application/use_cases/document_context.py

"""Ограниченный D-контекст страницы и проверка противоречий PDF."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from typing import Any

from pdrd_analysis_service.application.candidate_trace import trace_candidate
from pdrd_analysis_service.application.decision_protocol import (
    attach_decision_protocols,
)
from pdrd_analysis_service.application.engineering_program import (
    EngineeringReport,
    audit_engineering_candidates,
    finalize_arithmetic_candidate,
    program_findings,
    run_engineering_program,
    verified_programmatic_check,
)
from pdrd_analysis_service.application.evidence_audit import (
    audit_findings_evidence,
    evidence_audit,
)
from pdrd_analysis_service.application.native_document_context import (
    native_identifier_sources,
)
from pdrd_analysis_service.application.origin_history import compact_origin_history
from pdrd_analysis_service.application.ports.vision_model import StructuredVisionModel
from pdrd_analysis_service.application.prompt_catalog import instruction
from pdrd_analysis_service.domain.analysis import (
    DocumentContextSource,
    FindingDraft,
    FindingVisualRegion,
)
from pdrd_analysis_service.domain.claim_identity import same_engineering_claim
from pdrd_analysis_service.domain.design_decisions import build_decision_registry
from pdrd_analysis_service.domain.document_context import (
    ConflictGroup,
    DocumentFact,
    LocatedDocumentFact,
    discover_conflicts,
    fact_search_text,
    native_evidence_text,
    normalize_label,
    normalized_value,
    property_key,
    scope_key,
    subject_key,
)
from pdrd_analysis_service.domain.document_quality import (
    document_quality_facts,
    resolved_edition_pair,
)
from pdrd_analysis_service.domain.engineering_assertion import (
    assertion_from_facts,
    assertion_subsumes,
    deterministic_unit_mismatch,
    engineering_object_key,
    merge_assertions,
    read_assertion,
    same_assertion,
)
from pdrd_analysis_service.domain.engineering_claims import REVIEW_REASON_CODES
from pdrd_analysis_service.domain.evidence_audit import (
    audit_assertion,
    deterministic_purpose_mismatch,
    deterministic_table_discrepancy,
)
from pdrd_analysis_service.domain.physical_identity import (
    PdfLineIndex,
    bind_graphical_fact,
    pdf_label_facts,
)
from pdrd_analysis_service.domain.project_dependencies import (
    explicit_project_dependencies,
    normative_reference_continuations,
)
from pdrd_analysis_service.domain.signal_connections import build_signal_graph

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DocumentPage:
    """Данные одной физической страницы после VLM understanding."""

    page: int
    text: str
    summary: str
    facts: tuple[DocumentFact, ...]
    text_words: tuple[dict[str, Any], ...] = ()
    graphic_lines: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class DocumentContextOptions:
    """Границы выдачи D-sources и проверки документа."""

    max_related_facts_per_page: int
    max_text_sources_per_page: int
    semantic_threshold: float
    max_cross_page_candidates: int
    max_evidence_sources_per_finding: int
    validation_batch_size: int
    validation_num_predict: int
    max_saved_evidence_sources_per_finding: int = 2400


def _located(
    pages: tuple[DocumentPage, ...], *, link_continuations: bool = True
) -> tuple[LocatedDocumentFact, ...]:
    """Присваивает фактам физические provenance ID."""
    continuations = (
        normative_reference_continuations({page.page: page.text for page in pages})
        if link_continuations
        else ()
    )
    geometries = {page.page: PdfLineIndex(page.graphic_lines) for page in pages}
    native = {
        page.page: tuple(
            fact
            for fact in pdf_label_facts(
                page.text_words, page=page.page, page_text=page.text
            )
            if not any(
                old.source_item_id == fact.source_item_id
                and old.property_name == fact.property_name
                and old.value_raw == fact.value_raw
                and old.evidence_text == fact.evidence_text
                for old in page.facts
            )
        )
        for page in pages
    }
    return tuple(
        LocatedDocumentFact(
            page=page.page,
            index=index,
            fact=bind_graphical_fact(
                fact,
                page=page.page,
                text_words=page.text_words,
                graphic_lines=page.graphic_lines,
                line_index=geometries[page.page],
            ),
        )
        for page in pages
        for index, fact in enumerate(
            (
                *page.facts,
                *native[page.page],
                *(fact for number, fact in continuations if number == page.page),
            ),
            start=1,
        )
    )


def document_engineering_report(
    pages: tuple[DocumentPage, ...], document_id: str, *, enabled: bool = True
) -> EngineeringReport:
    """Строит единый программный протокол документа после Understanding, без изменения prompt."""
    from pdrd_analysis_service.domain.calculation_tables import (
        calculation_tables_by_page,
    )
    from pdrd_analysis_service.domain.engineering_facts import (
        merge_text_engineering_facts,
    )
    from pdrd_analysis_service.domain.inventory_description import (
        inventory_description_facts,
    )

    pages = tuple(
        replace(
            page, facts=merge_text_engineering_facts(page.facts, page.text, page.page)
        )
        for page in pages
    )

    tables = calculation_tables_by_page(
        tuple((page.page, page.text_words) for page in pages),
        link_continuations=enabled,
    )
    located = _located(pages, link_continuations=enabled)
    inventory = (
        inventory_description_facts(pages)
        if enabled
        else {
            page.page: inventory_description_facts((page,))[page.page] for page in pages
        }
    )
    quality = (
        document_quality_facts(
            tuple((page.page, page.text, page.text_words) for page in pages)
        )
        if enabled
        else {
            page.page: document_quality_facts(
                ((page.page, page.text, page.text_words),)
            )[page.page]
            for page in pages
        }
    )

    facts = tuple(
        LocatedDocumentFact(page.page, index, fact)
        for page in pages
        for index, fact in enumerate(
            (
                *(item.fact for item in located if item.page == page.page),
                *explicit_project_dependencies(page.text, page.page),
                *tables[page.page],
                *quality[page.page],
                *inventory[page.page],
            ),
            1,
        )
    )
    registry = build_decision_registry(
        document_id=document_id,
        facts=facts,
        page_texts={page.page: page.text for page in pages},
        document_context_enabled=enabled,
    )
    return run_engineering_program(
        registry, page_texts={page.page: page.text for page in pages}
    )


def _page_continuation(finding: FindingDraft, texts: dict[int, str]) -> FindingDraft:
    """Проверяет раскрытие ссылки и продолжение фразы в пределах одного документа."""
    if (
        finding.basis_sources
        or finding.technical_assignment_basis_sources
        or finding.user_package_basis_sources
        or finding.equipment_documentation_basis_sources
    ):
        return finding
    if (
        finding.status == "needs_review"
        and not finding.normative_source_ids
        and re.search(r"редакци", finding.comment, re.I)
        and (pair := resolved_edition_pair(finding.comment, finding.page, texts))
    ):
        return replace(
            finding,
            status="hypothesis",
            origin_assertions=(
                *finding.origin_assertions,
                {
                    "origin": "page_continuation",
                    "reason": "same_clause_edition_supplied",
                    "pages": list(pair),
                },
            ),
        )
    if not re.search(
        r"обрыв|обрезан|незаверш[её]н|не заверш|без завершения|unfinished",
        finding.comment,
        re.I,
    ) or not re.search(
        r"предложени|фраз|абзац|полуслов|текст|примечани", finding.comment, re.I
    ):
        return finding
    page = finding.page
    current = native_evidence_text(texts.get(page, "")).split("[Рамка листа]")[0]
    following = native_evidence_text(texts.get(page + 1, "")).split("[Рамка листа]")[0]
    # Служебные строки пропускаются только в начале листа.
    lines = [line.strip() for line in following.splitlines() if line.strip()]
    header = re.compile(
        r"(?:стр(?:аница)?\.?|лист)?\s*\d+(?:\s+из\s+\d+)?|(?:изм\.|стадия\s+лист|лист\s+№док|инв\.|подп\.|взам\.).*|[\w./-]+\d-[\w./-]+",
        re.I,
    )
    while lines and header.fullmatch(lines[0]):
        lines.pop(0)
    following = " ".join(" ".join(lines).split())
    current = " ".join(current.split())
    for quote in re.findall(
        r"[«‘'\"“]([^»’'\"”]{10,300})[»’'\"”]", finding.comment + " " + finding.evidence
    ):
        quote = " ".join(quote.split()).rstrip("…").strip()
        if len(quote.split()) < 4 or not quote[-1].isalpha() or quote not in current:
            continue
        tail = current.rpartition(quote)[2].strip()
        if tail and not (
            re.fullmatch(
                r"Лист\s+[\w./-]+-[\w./-]+\s+\d+\s+Изм\..{0,65}Подп\.?\s+Дата",
                tail,
                re.I,
            )
            or (
                re.match(r"[\w./-]+-[\w./-]+(?:\s|$)", tail)
                and re.search(r"\b(?:Разработал|Разраб\.|Проверил|Стадия)\b", tail)
                and re.search(r"\bЛист\b", tail)
            )
        ):
            continue
        more = re.match(
            r"[а-яё]{2,}\s+[а-яё]{2,}\s+[^!?]{3,400}?[.!?](?:\s|$)", following
        )
        # При повторе строки на листе берём последнюю только если полный вариант
        # из доказательства дословно восстанавливается на границе таблицы.
        if len(quote) < 20 or current.count(quote) > 1:
            continuations = [
                s[len(quote) + 1 :]
                for s in re.findall(
                    r"""[«‘'"“]([^»’'"”]{15,240})[»’'"”]""", finding.evidence
                )
                if s.startswith(quote + " ")
                and len(s.split()) >= len(quote.split()) + 2
            ]
            more = next(
                (
                    m
                    for s in continuations
                    if (m := re.match(re.escape(s) + r"(?:\s|$)", following))
                ),
                None,
            )
        if more:
            return replace(
                finding,
                status="hypothesis",
                origin_assertions=(
                    *finding.origin_assertions,
                    {
                        "origin": "page_continuation",
                        "reason": "sentence_continues_on_next_page",
                        "pages": [page, page + 1],
                        "quote": quote,
                        "continuation": more[0].strip(),
                    },
                ),
            )
        if not following and (
            finding.status == "confirmed"
            or re.search(r"unfinished", finding.comment, re.I)
        ):
            return replace(
                finding,
                status="needs_review",
                comment=f"Проверить продолжение фразы «{quote}». Следующая страница не проверена.",
                recommendation_draft="Сверить окончание абзаца на соседнем листе.",
            )
    return finding


def audit_document_findings(
    page_findings: dict[int, tuple[FindingDraft, ...]],
    report: EngineeringReport,
    *,
    page_texts: dict[int, str] | None = None,
) -> dict[int, tuple[FindingDraft, ...]]:
    """Применяет полные табличные контрдоказательства к локальным кандидатам."""
    return {
        page: attach_decision_protocols(
            audit_findings_evidence(
                tuple(
                    _page_continuation(item, page_texts)
                    for item in audit_engineering_candidates(findings, report)
                ),
                page_texts=page_texts or {},
                stage="document_evidence_audit",
                located_facts=tuple(
                    item.observation for item in report.registry.evidence
                ),
            )
            if page_texts is not None
            else audit_engineering_candidates(findings, report),
            report.registry,
            checks=report.checks,
        )
        for page, findings in page_findings.items()
    }


def build_page_document_context(
    *,
    pages: tuple[DocumentPage, ...],
    semantic_by_page: dict[int, tuple[dict[str, Any], ...]],
    options: DocumentContextOptions,
) -> dict[int, tuple[DocumentContextSource, ...]]:
    """Соединяет соседние страницы, точные теги и bounded semantic retrieval."""
    by_number = {page.page: page for page in pages}
    by_subject: dict[str, list[LocatedDocumentFact]] = {}
    by_table: dict[str, list[LocatedDocumentFact]] = {}
    located = _located(pages)
    for fact in located:
        key = subject_key(fact.fact)
        if key:
            by_subject.setdefault(key, []).append(fact)
        table_key = normalize_label(fact.fact.table_id)
        if table_key:
            by_table.setdefault(table_key, []).append(fact)

    result: dict[int, tuple[DocumentContextSource, ...]] = {}
    identity_pages = tuple(
        page
        for page in pages
        if page.page <= 2
        and re.search(
            r"проектная\s+документация|рабочая\s+документация|шифр\s+объекта",
            page.text,
            re.I,
        )
    )[:1]
    native_sources = native_identifier_sources(pages)
    for page in pages:
        sources: list[dict[str, Any]] = []
        seen: set[str] = set()
        for native_source in native_sources[page.page]:
            seen.add(native_source["source_id"])
            sources.append(native_source)
        for identity in identity_pages:
            if identity.page == page.page:
                continue
            source_id = f"D-p{identity.page:04d}-identity"
            text = "\n".join(
                re.sub(r"[ \t]+", " ", line).strip()
                for line in identity.text.splitlines()
                if line.strip()
            )[:1600]
            seen.add(source_id)
            sources.append(
                {
                    "source_id": source_id,
                    "page": identity.page,
                    "match_type": "document_identity",
                    "score": 1.0,
                    "fact_id": None,
                    "subject": "Проверяемый проект",
                    "property": "Назначение и реквизиты",
                    "scope": "",
                    "text": text,
                    "evidence_text": text,
                    "visual_regions": [],
                }
            )
        for item in located:
            if (
                item.fact.continuation_marker != "adjacent_page_literal"
                or page.page not in item.fact.source_pages
            ):
                continue
            for part in item.fact.source_fragments:
                source_id = f"D-p{part['page']:04d}-continuation-{item.fact_id}"
                seen.add(source_id)
                sources.append(
                    {
                        "source_id": source_id,
                        "page": part["page"],
                        "match_type": "reference_continuation",
                        "score": 1.0,
                        "fact_id": item.fact_id,
                        "subject": item.fact.identifier,
                        "property": item.fact.property_name,
                        "scope": "",
                        "text": item.fact.evidence_text,
                        "evidence_text": part["text"],
                        "visual_regions": [],
                    }
                )
        for neighbor in (page.page - 1, page.page + 1):
            adjacent = by_number.get(neighbor)
            if adjacent is None:
                continue
            source_id = f"D-p{neighbor:04d}-adj"
            seen.add(source_id)
            sources.append(
                {
                    "source_id": source_id,
                    "page": neighbor,
                    "match_type": "adjacent",
                    "score": 1.0,
                    "fact_id": None,
                    "subject": "",
                    "property": "",
                    "scope": "",
                    "text": f"{adjacent.summary}\n"
                    + (
                        adjacent.text
                        if any(fact.table_id for fact in page.facts)
                        or re.search(r"таблиц|м[³3]/(?:сут|час)", page.text, re.I)
                        else adjacent.text[:600]
                    ),
                    "evidence_text": adjacent.text[:300],
                    "visual_regions": [],
                }
            )

        related: list[tuple[LocatedDocumentFact, str]] = []
        related_keys: set[tuple[str, str]] = set()
        for current in page.facts:
            key = subject_key(current)
            if key and ("subject", key) not in related_keys:
                related_keys.add(("subject", key))
                related.extend(
                    (item, "exact_identifier") for item in by_subject.get(key, [])
                )
            table_key = normalize_label(current.table_id)
            if table_key and ("table", table_key) not in related_keys:
                related_keys.add(("table", table_key))
                related.extend(
                    (item, "table_identifier") for item in by_table.get(table_key, [])
                )
        for fact, match_type in related:
            if fact.page == page.page:
                continue
            source_id = f"D-{fact.fact_id}"
            if source_id in seen:
                continue
            seen.add(source_id)
            sources.append(
                {
                    "source_id": source_id,
                    "page": fact.page,
                    "match_type": match_type,
                    "score": 1.0,
                    "fact_id": fact.fact_id,
                    "subject": fact.fact.subject_name,
                    "property": fact.fact.property_name,
                    "scope": "; ".join(
                        (
                            fact.fact.scope_system,
                            fact.fact.scope_location,
                            fact.fact.scope_segment,
                            fact.fact.scope_operating_mode,
                            fact.fact.scope_condition,
                        )
                    ),
                    "text": fact_search_text(fact),
                    "evidence_text": fact.fact.evidence_text,
                    "visual_regions": _evidence_region(fact, by_number),
                }
            )
            if sum(
                item["match_type"] in {"exact_identifier", "table_identifier"}
                for item in sources
            ) >= (options.max_related_facts_per_page):
                break

        text_count = 0
        for semantic in semantic_by_page.get(page.page, ()):
            source_page = semantic.get("page")
            score = float(semantic.get("score", 0.0) or 0.0)
            if source_page is None or int(source_page) == page.page:
                continue
            if score < options.semantic_threshold:
                continue
            chunk = semantic.get("chunk_index")
            if not isinstance(chunk, int) or isinstance(chunk, bool) or chunk < 0:
                continue
            source_id = f"D-p{int(source_page):04d}-c{chunk}"
            if source_id in seen:
                continue
            seen.add(source_id)
            sources.append(
                {
                    "source_id": source_id,
                    "page": int(source_page),
                    "match_type": "semantic",
                    "score": score,
                    "fact_id": None,
                    "chunk_index": int(chunk),
                    "subject": "",
                    "property": "",
                    "scope": "",
                    "text": str(semantic.get("text", ""))[:900],
                    "evidence_text": str(semantic.get("text", ""))[:300],
                    "visual_regions": [],
                }
            )
            text_count += 1
            if text_count >= options.max_text_sources_per_page:
                break
        result[page.page] = tuple(
            DocumentContextSource(
                **{
                    key: value
                    for key, value in source.items()
                    if key != "visual_regions"
                },
                visual_regions=tuple(
                    FindingVisualRegion(**region) for region in source["visual_regions"]
                ),
            )
            for source in sources
        )
        logger.info(
            "document_context_retrieval page=%s exact_fact_matches=%s "
            "table_matches=%s semantic_text_matches=%s adjacent_sources=%s",
            page.page,
            sum(item["match_type"] == "exact_identifier" for item in sources),
            sum(item["match_type"] == "table_identifier" for item in sources),
            text_count,
            sum(item["match_type"] == "adjacent" for item in sources),
        )
    return result


def _evidence_region(
    fact: LocatedDocumentFact,
    pages_by_number: dict[int, DocumentPage],
) -> list[dict[str, Any]]:
    """Уточняет область факта по точному PDF-слову, если VLM её не указала."""
    if fact.fact.visual_regions:
        return list(fact.fact.visual_regions)
    page = pages_by_number[fact.page]
    quote_tokens = re.findall(
        r"\w+", fact.fact.evidence_text.casefold().replace(",", ".")
    )
    word_tokens = [
        re.findall(r"\w+", str(word.get("text", "")).casefold().replace(",", "."))
        for word in page.text_words
    ]
    for start in range(len(page.text_words)):
        tokens = []
        selected = []
        for offset in range(
            start, min(len(page.text_words), start + len(quote_tokens) + 2)
        ):
            tokens.extend(word_tokens[offset])
            selected.append(page.text_words[offset])
            if tokens == quote_tokens and tokens:
                boxes = [word.get("bbox") for word in selected]
                if all(
                    isinstance(box, dict)
                    and all(
                        isinstance(box.get(key), (int, float))
                        for key in ("x_min", "y_min", "x_max", "y_max")
                    )
                    for box in boxes
                ):
                    region = {
                        key: int(
                            (min if key.endswith("min") else max)(
                                box[key] for box in boxes
                            )
                        )
                        for key in ("x_min", "y_min", "x_max", "y_max")
                    }
                    if (
                        0 <= region["x_min"] < region["x_max"] <= 1000
                        and 0 <= region["y_min"] < region["y_max"] <= 1000
                    ):
                        return [{**region, "confidence": 0.9}]
                break
            if tokens != quote_tokens[: len(tokens)]:
                break
    needle = fact.fact.value_raw.strip().casefold().replace(",", ".")
    if not needle:
        return []
    matching_words = [
        word
        for word in page.text_words
        if str(word.get("text", "")).strip().casefold().replace(",", ".") == needle
    ]
    if len(matching_words) != 1:
        return []
    for word in matching_words:
        token = str(word.get("text", "")).strip().casefold().replace(",", ".")
        if token != needle:
            continue
        box = word.get("bbox")
        if not isinstance(box, dict):
            continue
        try:
            result = {
                key: int(box[key]) for key in ("x_min", "y_min", "x_max", "y_max")
            }
        except (KeyError, TypeError, ValueError):
            continue
        if (
            0 <= result["x_min"] < result["x_max"] <= 1000
            and 0 <= result["y_min"] < result["y_max"] <= 1000
        ):
            return [{**result, "confidence": 0.9}]
    return []


def _representative_facts(
    group: ConflictGroup,
    limit: int,
) -> tuple[LocatedDocumentFact, ...]:
    """Сохраняет сначала доказательство каждого различного значения, затем других страниц."""
    if group.mismatch_type == "inventory_composition":
        seen = set()
        selected = []
        for fact in group.facts:
            identity = (fact.fact.kind, normalize_label(fact.fact.identifier))
            if identity not in seen:
                seen.add(identity)
                selected.append(fact)
        return tuple(selected[:limit])
    chosen: list[LocatedDocumentFact] = []
    seen_values: set[tuple[str, str] | None] = set()
    for fact in group.facts:
        value = normalized_value(fact.fact)
        if value not in seen_values:
            chosen.append(fact)
            seen_values.add(value)
            if len(chosen) >= limit:
                return tuple(chosen)
    seen_pages = {fact.page for fact in chosen}
    for fact in group.facts:
        if fact.page not in seen_pages:
            chosen.append(fact)
            seen_pages.add(fact.page)
            if len(chosen) >= limit:
                break
    return tuple(chosen)


def _localize_programmatic_findings(findings, pages):
    """Локализует только новые программные findings по прежнему поиску PDF-слов."""
    by_number = {page.page: page for page in pages}
    result = []
    for finding in findings:
        assertion = read_assertion(finding.origin_assertions)
        if assertion is None:
            result.append(finding)
            continue
        regions = {
            item.fact_id: tuple(
                FindingVisualRegion(**region)
                for region in _evidence_region(item, by_number)
            )
            for item in assertion.observations
        }
        sources = tuple(
            replace(
                source,
                visual_regions=regions.get(source.fact_id, source.visual_regions),
            )
            for source in finding.document_context_basis_sources
        )
        locations = tuple(
            {
                **location,
                "visual_regions": [
                    region.as_dict()
                    for region in regions.get(location.get("fact_id"), ())
                ],
            }
            for location in finding.evidence_locations
        )
        primary = tuple(
            region
            for item in assertion.observations
            if item.page == finding.page
            for region in regions[item.fact_id]
        )
        result.append(
            replace(
                finding,
                visual_regions=primary,
                document_context_basis_sources=sources,
                evidence_locations=locations,
            )
        )
    return tuple(result)


class CrossPageCancelled(Exception):
    """Проверка отменена между пакетами валидации."""


def _purpose_evidence(
    group: ConflictGroup, page_texts: dict[int, str]
) -> ConflictGroup:
    """Отделяет подписи без кода сети от уже доказанного противоречия.

    Полная группа остаётся в протоколе обнаружения. Для вывода используем только
    привязанные наблюдения, если они покрывают все назначения и проходят тот же аудит.
    """
    if group.property_key != "relationship:system_purpose" or len(group.facts) < 3:
        return group
    assertion = assertion_from_facts(group.facts, include_related=True)
    if not assertion:
        return group
    audit = audit_assertion(assertion, page_texts=page_texts)
    if audit.disposition == "supported":
        return group
    supported = {item.fact_id for item in audit.bindings if item.status == "supported"}
    direct = tuple(item for item in group.facts if item.fact_id in supported)
    if len(direct) < 2 or {normalized_value(i.fact) for i in direct} != {
        normalized_value(i.fact) for i in group.facts
    }:
        return group
    proof = assertion_from_facts(direct, include_related=True)
    if not deterministic_purpose_mismatch(proof, page_texts=page_texts):
        return group
    return replace(group, facts=direct)


def _candidate_payload(index: int, group: ConflictGroup, limit: int) -> dict[str, Any]:
    """Ограничивает VLM prompt только одной сопоставимой группой."""
    return {
        "candidate_id": f"C{index}",
        "mismatch_type": group.mismatch_type,
        "subject": group.subject_key,
        "property": group.property_key,
        **(
            {
                "declared_count": group.facts[0].fact.value_raw,
                "observed_unique_count": len(
                    {
                        normalize_label(fact.fact.identifier)
                        for fact in group.facts
                        if fact.fact.relation == "member_of"
                    }
                ),
            }
            if group.mismatch_type == "inventory_composition"
            else {}
        ),
        "facts": [
            {
                "page": fact.page,
                "fact_id": fact.fact_id,
                "identifier": fact.fact.identifier,
                "subject_type": fact.fact.subject_type,
                "property": fact.fact.property_name,
                "relation": fact.fact.relation,
                "value": fact.fact.value_raw,
                "unit": fact.fact.unit_raw,
                "scope": {
                    "system": fact.fact.scope_system,
                    "location": fact.fact.scope_location,
                    "segment": fact.fact.scope_segment,
                    "operating_mode": fact.fact.scope_operating_mode,
                    "condition": fact.fact.scope_condition,
                },
                "evidence": fact.fact.evidence_text,
            }
            for fact in _representative_facts(group, limit)
        ],
    }


@dataclass(frozen=True, slots=True)
class CheckCrossPageConsistency:
    """Подтверждает только ограниченные группы конфликтов одним VLM batch."""

    vision_model: StructuredVisionModel
    options: DocumentContextOptions

    async def execute(
        self,
        *,
        pages: tuple[DocumentPage, ...],
        cancel_check: Callable[[], Awaitable[bool]] | None = None,
        document_id: str = "current-document",
        engineering_report: EngineeringReport | None = None,
        diagnostics: dict | None = None,
    ) -> tuple[FindingDraft, ...]:
        """Сохраняет подтверждённые группы и конкретные подозрения с обеими сторонами evidence."""
        if cancel_check is not None and await cancel_check():
            raise CrossPageCancelled
        report = engineering_report or await asyncio.to_thread(
            document_engineering_report, pages, document_id
        )
        if cancel_check is not None and await cancel_check():
            raise CrossPageCancelled
        registry = report.registry
        facts = tuple(item.observation for item in registry.evidence)
        if registry.document_id != document_id:
            raise ValueError("Программный протокол относится к другому документу.")
        graph = build_signal_graph(registry)
        deterministic_findings = _localize_programmatic_findings(
            program_findings(report), pages
        )
        logger.info(
            "design_decision_registry document=%s decisions=%s facts=%s "
            "unassigned=%s connections=%s unresolved_connections=%s new_vlm_calls=0",
            document_id,
            len(registry.decisions),
            len(registry.evidence),
            len(registry.unassigned_evidence_ids),
            len(graph.connections),
            len(graph.unresolved_evidence_ids),
        )
        discovery_exclusions = []
        discovered = discover_conflicts(
            facts,
            require_physical_identity=True,
            diagnostics=discovery_exclusions,
        )
        groups = discovered[: max(0, self.options.max_cross_page_candidates)]
        by_number = {page.page: page for page in pages}
        records = [
            {
                "candidate_id": f"C{index}",
                "subject": group.subject_key,
                "property": group.property_key,
                "mismatch_type": group.mismatch_type,
                "facts": [
                    {
                        **asdict(item),
                        "fact_id": item.fact_id,
                        "evidence_regions": _evidence_region(item, by_number),
                    }
                    for item in group.facts
                ],
                "disposition": "unassessed" if index <= len(groups) else "deferred",
                "reason": "missing_decision"
                if index <= len(groups)
                else "validation_budget_exhausted",
            }
            for index, group in enumerate(discovered, 1)
        ]

        def save_diagnostics():
            """Возвращает полные записи отдельно от пользовательских замечаний."""
            if diagnostics is not None:
                counts = Counter(record["disposition"] for record in records)
                diagnostics.update(
                    {
                        "candidates": records,
                        "discovery_exclusions": discovery_exclusions,
                        "counts": {
                            "discovered": len(discovered),
                            "checked": len(groups),
                            **{
                                key: counts[key]
                                for key in (
                                    "deferred",
                                    "refuted",
                                    "saved",
                                    "unassessed",
                                )
                            },
                        },
                    }
                )

        save_diagnostics()
        for index, group in enumerate(discovered, 1):
            trace_candidate(
                "cross_page_hypothesis",
                f"C{index}",
                decision="candidate" if index <= len(groups) else "deferred",
                reason=group.mismatch_type
                if index <= len(groups)
                else "validation_budget_exhausted",
                facts=len(group.facts),
                pages=len({fact.page for fact in group.facts}),
            )
        if not groups:
            logger.info(
                "cross_page_candidates generated=0 confirmed=0 rejected=0 needs_review=0"
            )
            return attach_decision_protocols(
                deterministic_findings, registry, checks=report.checks
            )
        decisions: dict[str, str] = {}
        reasons: dict[str, str] = {}
        reason_codes: dict[str, str] = {}
        raw_decisions: dict[str, dict] = {}
        page_texts = {page.page: page.text for page in pages}
        groups = tuple(_purpose_evidence(group, page_texts) for group in groups)
        for record, group in zip(records, groups, strict=False):
            if group.property_key == "relationship:system_purpose":
                record["comparison_fact_ids"] = [item.fact_id for item in group.facts]
        assertions = {
            f"C{index}": assertion_from_facts(group.facts, include_related=True)
            for index, group in enumerate(groups, 1)
        }
        for key, assertion in assertions.items():
            if deterministic_table_discrepancy(assertion, page_texts=page_texts):
                audit = audit_assertion(assertion, page_texts=page_texts)
                decisions[key] = (
                    "confirmed" if audit.disposition == "supported" else "needs_review"
                )
                reasons[key] = (
                    "Проверены ячейки одного потребителя, единица и одинаковый расчётный режим."
                    if audit.disposition == "supported"
                    else "Обе ячейки прочитаны; требуется уточнить назначение показателя и область учёта."
                )
                reason_codes[key] = "explicit_table_discrepancy"
                continue
            if deterministic_purpose_mismatch(assertion, page_texts=page_texts):
                decisions[key] = "confirmed"
                reasons[key] = (
                    "В исходных цитатах одной системы прямо указаны взаимоисключающие назначения."
                )
                reason_codes[key] = "explicit_system_purpose"
                continue
            if (
                assertion is not None
                and deterministic_unit_mismatch(assertion)
                and all(
                    item.fact.extraction_method in {"pdf_text", "pdf_table"}
                    for item in assertion.observations
                )
            ):
                decisions[key] = "confirmed"
                reasons[key] = (
                    "Программно проверен пересчёт одной строки с учётом округления."
                )
                reason_codes[key] = "false_arithmetic"
        batch_size = self.options.validation_batch_size
        for start in range(0, len(groups), batch_size):
            if cancel_check is not None and await cancel_check():
                raise CrossPageCancelled
            subset = groups[start : start + batch_size]
            candidates = [
                _candidate_payload(
                    start + index + 1,
                    group,
                    self.options.max_evidence_sources_per_finding,
                )
                for index, group in enumerate(subset)
                if f"C{start + index + 1}" not in decisions
            ]
            if not candidates:
                continue
            prompt = instruction("document.consistency") + json.dumps(
                candidates, ensure_ascii=False
            )
            schema = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "decisions": {
                        "type": "array",
                        "maxItems": len(candidates),
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "candidate_id": {
                                    "type": "string",
                                    "enum": [
                                        item["candidate_id"] for item in candidates
                                    ],
                                },
                                "status": {
                                    "type": "string",
                                    "enum": ["confirmed", "rejected", "needs_review"],
                                },
                                "reason": {"type": "string", "maxLength": 300},
                                "reason_code": {
                                    "type": "string",
                                    "enum": list(REVIEW_REASON_CODES),
                                },
                            },
                            "required": [
                                "candidate_id",
                                "status",
                                "reason",
                                "reason_code",
                            ],
                        },
                    },
                },
                "required": ["decisions"],
            }
            generated = await self.vision_model.generate_json(
                prompt=prompt,
                schema=schema,
                num_predict=self.options.validation_num_predict,
                seed=700 + start,
                stage="cross_page_consistency",
            )
            raw = (
                generated.payload.get("decisions")
                if isinstance(generated.payload, dict)
                else None
            )
            allowed = {item["candidate_id"] for item in candidates}
            rows = (
                [row for row in raw if isinstance(row, dict)]
                if isinstance(raw, list)
                else []
            )
            occurrences = Counter(str(row.get("candidate_id", "")) for row in rows)
            for decision in rows:
                key = str(decision.get("candidate_id", ""))
                status = decision.get("status")
                reason = decision.get("reason")
                if (
                    key not in allowed
                    or occurrences[key] != 1
                    or not isinstance(status, str)
                    or status not in {"confirmed", "rejected", "needs_review"}
                    or not isinstance(reason, str)
                    or not reason.strip()
                ):
                    continue
                decisions[key], reasons[key] = status, reason.strip()
                raw_decisions[key] = dict(decision)
                code = decision.get("reason_code")
                if code in REVIEW_REASON_CODES:
                    reason_codes[key] = code

        findings: list[FindingDraft] = []
        for index, group in enumerate(groups, start=1):
            decision = decisions.get(f"C{index}")
            record = records[index - 1]
            if decision:
                record.update(
                    {
                        "decision": raw_decisions.get(
                            f"C{index}",
                            {
                                "status": decision,
                                "reason": reasons.get(f"C{index}", ""),
                            },
                        ),
                        "reason": reasons.get(f"C{index}", ""),
                        "disposition": "refuted"
                        if decision == "rejected"
                        else "unassessed",
                    }
                )
            trace_candidate(
                "cross_page_verification",
                f"C{index}",
                decision=decision
                if decision in {"confirmed", "needs_review", "rejected"}
                else "unassessed",
                reason=reason_codes.get(f"C{index}", "model_decision")
                if decision
                else "missing_decision",
            )
            if decision not in {"confirmed", "needs_review"}:
                continue
            if decision == "needs_review" and not reasons.get(f"C{index}"):
                continue
            selected = group.facts[
                : self.options.max_saved_evidence_sources_per_finding
            ]
            evidence_locations = tuple(
                {
                    "source_id": f"D-{fact.fact_id}",
                    "page": fact.page,
                    "fact_id": fact.fact_id,
                    "text": fact.fact.evidence_text,
                    "value_raw": fact.fact.value_raw,
                    "unit_raw": fact.fact.unit_raw,
                    "visual_regions": _evidence_region(fact, by_number),
                }
                for fact in selected
            )
            locations = "; ".join(
                f"стр. {fact.page}: {fact.fact.value_raw} {fact.fact.unit_raw}".strip()
                for fact in _representative_facts(
                    group, self.options.max_evidence_sources_per_finding
                )
            )
            first = selected[0]
            assertion = assertions[f"C{index}"]
            rule = reason_codes.get(f"C{index}")
            if assertion is not None:
                deterministic = rule in {
                    "false_arithmetic",
                    "explicit_system_purpose",
                    "explicit_table_discrepancy",
                }
                assertion = replace(
                    assertion,
                    verification="deterministic" if deterministic else "semantic",
                    verification_rule="unit_equivalence"
                    if rule == "false_arithmetic"
                    else "explicit_system_purpose"
                    if rule == "explicit_system_purpose"
                    else "explicit_table_discrepancy"
                    if rule == "explicit_table_discrepancy"
                    else "cross_page_comparability",
                )
            subject = first.fact.subject_name or first.fact.identifier
            prop = first.fact.property_name
            description = (
                "В документации обнаружено противоречие"
                if decision == "confirmed"
                else "Требует проверки возможное расхождение"
            )
            review_reason = (
                f" Причина проверки: {reasons[f'C{index}']}"
                if decision == "needs_review"
                else ""
            )
            comment = (
                f"{description} для {subject} по параметру «{prop}»: {locations}. "
                "Требуется определить корректное значение и привести документацию к единому значению."
                + review_reason
            )
            recommendation = "Сопоставить исходные данные и привести значения на указанных страницах к единому решению."
            if rule == "explicit_system_purpose":
                locations = "; ".join(
                    f"стр. {fact.page} — «{fact.fact.evidence_text.strip()}»"
                    for fact in _representative_facts(
                        group, self.options.max_evidence_sources_per_finding
                    )
                )
                comment = (
                    f"В описаниях системы {first.fact.identifier} расходится назначение. "
                    f"{locations}. Проверьте наименование сети и согласуйте его в тексте проекта."
                )
                recommendation = "Сверить название сети с её назначением в проекте."
            elif group.mismatch_type == "inventory_composition":
                tags = tuple(
                    dict.fromkeys(
                        fact.fact.identifier
                        for fact in group.facts
                        if fact.fact.relation == "member_of"
                    )
                )
                comment = (
                    f"{description} состава группы {first.fact.identifier}: заявлено {first.fact.value_raw}, "
                    f"в связанных материалах указаны {len(tags)} уникальных элементов: {', '.join(tags)}. "
                    "Требуется сверить состав и условия учёта элементов."
                    + review_reason
                )
                recommendation = (
                    "Сверить заявленное количество с перечнем той же группы, "
                    "исключив смешение существующих и проектируемых элементов."
                )
            elif group.mismatch_type == "sheet_sequence":
                comment = (
                    f"{description} в последовательности печатных номеров документа {first.fact.identifier}: "
                    f"{locations}. Сверить порядок листов, раздельные части и продолжения чертежа."
                    + review_reason
                )
                recommendation = (
                    "Проверить печатную нумерацию по перечню листов "
                    "и при подтверждении скорректировать последовательность."
                )
            findings.append(
                FindingDraft(
                    finding_id=f"cross-page-{index:04d}",
                    page=first.page,
                    page_type="document",
                    category="document_consistency",
                    severity="warning",
                    status="confirmed" if decision == "confirmed" else "needs_review",
                    comment=comment,
                    evidence=locations,
                    recommendation_draft=recommendation,
                    confidence=0.85 if decision == "confirmed" else 0.65,
                    normative_source_ids=(),
                    basis="",
                    basis_sources=(),
                    experience_query="",
                    visual_regions=(),
                    evidence_locations=evidence_locations,
                    document_context_source_ids=tuple(
                        item["source_id"] for item in evidence_locations
                    ),
                    document_context_basis_sources=tuple(
                        DocumentContextSource(
                            source_id=f"D-{fact.fact_id}",
                            page=fact.page,
                            fact_id=fact.fact_id,
                            text=fact_search_text(fact),
                            evidence_text=fact.fact.evidence_text,
                            score=1.0,
                            match_type="conflict",
                            subject=fact.fact.subject_name,
                            property=fact.fact.property_name,
                            scope="; ".join(
                                (
                                    fact.fact.scope_system,
                                    fact.fact.scope_location,
                                    fact.fact.scope_segment,
                                    fact.fact.scope_operating_mode,
                                    fact.fact.scope_condition,
                                )
                            ),
                            visual_regions=tuple(
                                FindingVisualRegion(**region)
                                for region in _evidence_region(fact, by_number)
                            ),
                        )
                        for fact in selected
                    ),
                    object_ref=first.fact.identifier,
                    origin_assertions=(
                        {
                            "origin": "cross_page_validation",
                            "candidate_id": f"C{index}",
                            "reason_code": reason_codes.get(
                                f"C{index}", "model_decision"
                            ),
                            "comparability_checked": True,
                        },
                        *((assertion.as_origin(),) if assertion else ()),
                    ),
                )
            )
        logger.info(
            "cross_page_candidates generated=%s confirmed=%s rejected=%s needs_review=%s",
            len(groups),
            sum(finding.status == "confirmed" for finding in findings),
            sum(value == "rejected" for value in decisions.values()),
            sum(value == "needs_review" for value in decisions.values()),
        )
        by_id = {
            finding.finding_id: finding
            for finding in (*findings, *deterministic_findings)
        }
        result = attach_decision_protocols(
            audit_findings_evidence(
                tuple(by_id.values()),
                page_texts={page.page: page.text for page in pages},
                stage="cross_page_evidence_audit",
            ),
            registry,
            checks=report.checks,
        )
        kept_ids = {finding.finding_id for finding in result}
        for index, record in enumerate(records[: len(groups)], 1):
            finding_id = f"cross-page-{index:04d}"
            if finding_id in kept_ids:
                finding = next(item for item in result if item.finding_id == finding_id)
                audit = evidence_audit(finding) or {}
                record.update(
                    {
                        "finding_id": finding_id,
                        "disposition": "unassessed"
                        if audit.get("disposition") == "diagnostic"
                        else "saved",
                        "reason_code": audit.get(
                            "reason_code",
                            reason_codes.get(f"C{index}", "model_decision"),
                        ),
                        "evidence_audit": audit,
                    }
                )
            elif record["disposition"] == "unassessed" and f"C{index}" in decisions:
                record["reason"] = "evidence_audit_not_satisfied"
        save_diagnostics()
        return result


def _same_requirement_claim(program, candidate):
    """Объединяет маршруты только по точному положению и тому же утверждению проекта."""
    check = next(
        (
            origin.get("check", {})
            for origin in program.origin_assertions
            if origin.get("origin") == "programmatic_engineering_check"
        ),
        {},
    )
    if (
        check.get("rule") != "requirement_plan"
        or (check.get("calculation") or {}).get("rule") != "numeric_bound"
    ):
        return False
    if any(
        origin.get("origin") == "programmatic_engineering_check"
        for origin in candidate.origin_assertions
    ):
        return False
    assertion = read_assertion(candidate.origin_assertions)
    if assertion is None or assertion.claim_type != "contradiction":
        return False
    calculation = check["calculation"]
    from pdrd_analysis_service.domain.evidence_audit import literal_contains

    if not literal_contains(
        candidate.comment + " " + candidate.evidence, calculation["quote"]
    ):
        return False
    sources = (
        *program.basis_sources,
        *program.technical_assignment_basis_sources,
        *program.user_package_basis_sources,
    )
    other_sources = (
        *candidate.basis_sources,
        *candidate.technical_assignment_basis_sources,
        *candidate.user_package_basis_sources,
    )
    # Совпадение локального N1 без совпадения фактического фрагмента ничего не доказывает.
    if not any(
        source in other_sources
        and source.source_id in check["source_ids"]
        and literal_contains(source.text, calculation["quote"])
        for source in sources
    ):
        return False
    observed = read_assertion(program.origin_assertions).observations

    def identity(item):
        """Определяет предмет претензии без сравнения близости свободного текста."""
        return (
            engineering_object_key(item.fact),
            property_key(item.fact),
            scope_key(item.fact),
            normalized_value(item.fact),
        )

    if {identity(item) for item in assertion.observations} != {
        identity(item) for item in observed
    }:
        return False
    return verified_programmatic_check(program)


def _merge_keys(finding):
    """Строит ключи предварительного отбора. Решение о слиянии всегда проверяется отдельно."""
    assertion = read_assertion(finding.origin_assertions)
    if assertion:
        yield "assertion", assertion.identity
        if assertion.claim_type == "contradiction":
            yield "comparison", assertion.object_key, assertion.conditions
        for item in assertion.observations:
            if assertion.claim_type == "contradiction":
                yield "equipment", normalize_label(item.fact.identifier)
            if (
                assertion.claim_type == "missing_justification"
                or assertion.property_key.startswith("program:")
            ):
                yield (
                    "basis",
                    assertion.object_key,
                    property_key(item.fact),
                    scope_key(item.fact),
                    item.page,
                    item.index,
                )
    details = finding.equipment_details or {}
    if details.get("object_ref"):
        yield "equipment", normalize_label(details["object_ref"])
    for source in (
        *finding.basis_sources,
        *finding.technical_assignment_basis_sources,
        *finding.user_package_basis_sources,
    ):
        yield "source", source.source_id, source.text
    if finding.document_context_source_ids:
        yield (
            "literal",
            normalize_label(finding.object_ref),
            normalize_label(finding.comment),
            normalize_label(finding.evidence),
        )


def _same_basis_question(program, candidate):
    """Только общий вопрос о расчёте той же величины, уже раскрытый программной проверкой."""
    if (
        program.status != "needs_review"
        or candidate.status != "needs_review"
        or not program.normative_query
        or not any(
            o.get("origin") == "checked_scope_wording"
            for o in candidate.origin_assertions
        )
        or candidate.basis_sources
        or candidate.technical_assignment_basis_sources
        or candidate.user_package_basis_sources
    ):
        return False
    left = read_assertion(program.origin_assertions)
    right = read_assertion(candidate.origin_assertions)
    return bool(
        left
        and right
        and left.object_key == right.object_key
        and left.property_key == "program:fire_flow_basis"
        and right.claim_type == "missing_justification"
        and right.observations == left.observations[:1]
        and verified_programmatic_check(program)
    )


def merge_cross_page_findings(
    *,
    page_findings: dict[int, tuple[FindingDraft, ...]],
    cross_findings: tuple[FindingDraft, ...],
    stage: str = "document_deduplication",
) -> dict[int, tuple[FindingDraft, ...]]:
    """Объединяет повтор одного доказанного противоречия, сохраняя все типы оснований."""
    structured = tuple(
        finding
        for findings in page_findings.values()
        for finding in findings
        if read_assertion(finding.origin_assertions) is not None
    )
    result = {
        page: [
            finding
            for finding in findings
            if read_assertion(finding.origin_assertions) is None
        ]
        for page, findings in page_findings.items()
    }

    # Полный вывод обрабатывается последним и сохраняет собственный статус/текст.
    def strength(finding):
        """Сохраняет статус и текст более полного инженерного сравнения."""
        assertion = read_assertion(finding.origin_assertions)
        audit = evidence_audit(finding) or {}
        return (
            any(
                origin.get("origin") == "programmatic_engineering_check"
                for origin in finding.origin_assertions
            ),
            len({normalized_value(item.fact) for item in assertion.observations})
            if assertion
            else 0,
            audit.get("disposition") == "supported",
        )

    index = defaultdict(dict)

    def register(finding):
        for key in _merge_keys(finding):
            index[key][id(finding)] = finding

    for rows in result.values():
        for row in rows:
            register(row)
    primary = {id(row) for row in cross_findings}
    seen_inputs = {}
    for cross in sorted(
        (*structured, *cross_findings),
        key=lambda x: (*strength(x), id(x) in primary, -x.page, x.finding_id),
    ):
        key = (cross.page, cross.finding_id)
        if seen_inputs.get(key) == cross:
            continue
        seen_inputs[key] = cross
        source_ids = set(cross.document_context_source_ids)
        pages = {source.page for source in cross.document_context_basis_sources}
        duplicates = []
        merge_reasons = {}
        candidates = {}
        for match_key in _merge_keys(cross):
            candidates.update(index.get(match_key, {}))
        for finding in candidates.values():
            selected = set(finding.document_context_source_ids)
            left = read_assertion(finding.origin_assertions)
            right = read_assertion(cross.origin_assertions)
            structured_duplicate = (
                left is not None and right is not None and same_assertion(left, right)
            )
            subsumed = (
                left is not None
                and right is not None
                and (evidence_audit(cross) or {}).get("disposition") == "supported"
                and assertion_subsumes(right, left)
            )
            requirement_duplicate = _same_requirement_claim(cross, finding)
            route_duplicate = same_engineering_claim(
                cross, finding
            ) or _same_basis_question(cross, finding)
            # Внутренняя диагностика не поглощает полезный вопрос или подтверждённую запись.
            if (finding.status == "hypothesis") != (
                cross.status == "hypothesis"
            ) and not subsumed:
                continue
            if (
                structured_duplicate
                or route_duplicate
                or requirement_duplicate
                or subsumed
                or (
                    finding.category == "document_consistency"
                    and finding.page in pages
                    and selected
                    and selected <= source_ids
                    and normalize_label(finding.object_ref)
                    == normalize_label(cross.object_ref)
                    and normalize_label(finding.comment)
                    == normalize_label(cross.comment)
                    and normalize_label(finding.evidence)
                    == normalize_label(cross.evidence)
                )
            ):
                duplicates.append(finding)
                merge_reasons[finding.finding_id] = (
                    "subsumed_by_supported_comparison"
                    if subsumed
                    else "same_cross_route_engineering_claim"
                    if route_duplicate
                    else "same_verified_requirement_claim"
                    if requirement_duplicate
                    else "same_table_total_rule"
                    if right is not None
                    and right.verification_rule == "table_total_question"
                    else "same_engineering_assertion"
                )
                result[finding.page].remove(finding)
                for match_key in _merge_keys(finding):
                    index[match_key].pop(id(finding), None)
        if not duplicates:
            # Одиночная запись не получает новые области или изменённый origin при дедупликации.
            register(cross)
            result.setdefault(cross.page, []).append(cross)
            continue
        updates = {}
        for field, id_field in (
            ("basis_sources", "normative_source_ids"),
            ("technical_assignment_basis_sources", "technical_assignment_source_ids"),
            ("user_package_basis_sources", "user_package_source_ids"),
            ("document_context_basis_sources", "document_context_source_ids"),
            (
                "equipment_documentation_basis_sources",
                "equipment_documentation_source_ids",
            ),
        ):
            sources = list(getattr(cross, field))
            for finding in duplicates:
                for source in getattr(finding, field):
                    if source in sources:
                        continue
                    existing = next(
                        (
                            item
                            for item in sources
                            if item.source_id == source.source_id
                        ),
                        None,
                    )
                    if (
                        field == "document_context_basis_sources"
                        and existing is not None
                        and all(
                            getattr(existing, name) == getattr(source, name)
                            for name in (
                                "page",
                                "fact_id",
                                "evidence_text",
                                "text",
                                "subject",
                                "property",
                                "scope",
                            )
                        )
                    ):
                        regions = list(existing.visual_regions)
                        regions.extend(
                            region
                            for region in source.visual_regions
                            if region not in regions
                        )
                        sources[sources.index(existing)] = replace(
                            existing,
                            visual_regions=tuple(regions),
                            score=max(existing.score, source.score),
                        )
                        continue
                    # N/T/U ID могут быть локальны для страницы; устраняем только коллизию ID.
                    if any(item.source_id == source.source_id for item in sources):
                        source = replace(
                            source,
                            source_id=f"{source.source_id}-p{finding.page}-m{len(sources)}",
                        )
                    sources.append(source)
            updates[field] = tuple(sources)
            updates[id_field] = tuple(
                dict.fromkeys(
                    (
                        *(source.source_id for source in sources),
                        *getattr(cross, id_field),
                        *(
                            source_id
                            for finding in duplicates
                            for source_id in getattr(finding, id_field)
                        ),
                    )
                )
            )
        origins = (
            *cross.origin_assertions,
            *(origin for finding in duplicates for origin in finding.origin_assertions),
            *(
                {
                    "origin": "merged_finding",
                    "stage": stage,
                    "reason_code": merge_reasons[item.finding_id],
                    "merged_into": cross.finding_id,
                    "finding_id": item.finding_id,
                    "page": item.page,
                    "comment": item.comment,
                    "evidence": item.evidence,
                    "recommendation_draft": item.recommendation_draft,
                    "equipment_details": item.equipment_details,
                    "status": item.status,
                    "confidence": item.confidence,
                    "origin_assertions": item.origin_assertions,
                    "source_ids": {
                        field: getattr(item, field)
                        for field in (
                            "normative_source_ids",
                            "technical_assignment_source_ids",
                            "user_package_source_ids",
                            "document_context_source_ids",
                            "equipment_documentation_source_ids",
                        )
                    },
                }
                for item in duplicates
            ),
        )
        locations = {}
        for item in (cross, *duplicates):
            for location in item.evidence_locations:
                # Полная идентичность включает редакцию, знак, единицы, якорь и геометрию.
                address = json.dumps(location, sort_keys=True, ensure_ascii=False)
                locations.setdefault(address, location)
            if item.visual_regions:
                # Сводный текст карточки не является физической цитатой.
                pointer = {
                    "page": item.page,
                    "source_id": item.finding_id,
                    "text": "",
                    "visual_regions": [
                        region.as_dict() for region in item.visual_regions
                    ],
                }
                locations.setdefault(
                    json.dumps(pointer, sort_keys=True, ensure_ascii=False), pointer
                )
        evidence = tuple(
            sorted(
                locations.values(),
                key=lambda row: (
                    row.get("page") != cross.page,
                    row.get("page") or 0,
                    str(row.get("source_id", "")),
                ),
            )
        )
        merged = replace(
            cross,
            **updates,
            origin_assertions=origins,
            evidence_locations=evidence,
        )
        logging.getLogger(__name__).info(
            "evidence_merge finding_id=%s page=%d inputs=%d locations=%d pages=%d "
            "quotes=%d basis_bytes=%d evidence_bytes=%d",
            cross.finding_id,
            cross.page,
            len(duplicates) + 1,
            len(evidence),
            len({row.get("page") for row in evidence}),
            len({row.get("text") for row in evidence if row.get("text")}),
            len(merged.basis.encode()),
            len(merged.evidence.encode()),
        )
        assertion = read_assertion(cross.origin_assertions)
        for duplicate in duplicates:
            other = read_assertion(duplicate.origin_assertions)
            if (
                assertion is not None
                and other is not None
                and (
                    same_assertion(assertion, other)
                    or assertion_subsumes(assertion, other)
                )
            ):
                if same_assertion(assertion, other):
                    assertion = merge_assertions(assertion, other)
                else:
                    assertion = replace(
                        assertion,
                        observations=tuple(
                            list(assertion.observations)
                            + [
                                item
                                for item in other.observations
                                if item not in assertion.observations
                            ]
                        ),
                    )
        if assertion is not None:
            merged = replace(
                merged,
                origin_assertions=(
                    assertion.as_origin(),
                    *(
                        origin
                        for origin in origins
                        if origin.get("origin") != "engineering_assertion"
                    ),
                    *(
                        {**origin, "origin": "engineering_assertion_history"}
                        for origin in origins
                        if origin.get("origin") == "engineering_assertion"
                        and origin != assertion.as_origin()
                    ),
                ),
            )
        if (
            duplicates
            and assertion is not None
            and assertion.verification_rule == "table_total_question"
        ):
            merged = finalize_arithmetic_candidate(merged)
        for duplicate in duplicates:
            trace_candidate(
                stage,
                duplicate.finding_id,
                page=duplicate.page,
                decision="merge",
                reason=merge_reasons[duplicate.finding_id],
                merged_into=merged.finding_id,
            )
        merged = replace(
            merged, origin_assertions=compact_origin_history(merged.origin_assertions)
        )
        register(merged)
        result.setdefault(cross.page, []).append(merged)
    return {page: tuple(findings) for page, findings in result.items()}
